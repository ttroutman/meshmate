"""One-contact pilot responder. The governor owns each transport handoff."""

import hashlib
import math
import re

from .commands import WELCOME_AFTER, parse_command
from .storage import immediate
from .tour import FollowUps

HELP_TEXT = "G3-Console pilot. HELP is the only live command. Link reports, mesh health and held replies are offline."
HEX_KEY = re.compile(r"[0-9a-f]{64}")
# How long one reply may wait for its ACK. Until then no other reply is sent, so a
# lost ACK must not hold the station for long. 20 s covers routes of up to four or five
# hops. A longer route gets the firmware's own timeout for it (ack_wait), up to the maximum.
ACK_WINDOW = 20
ACK_WINDOW_MAX = 120
BUSY = "queue busy or unsupported radio mode"
# The worker's own guard found the board short of memory, warm or loaded before it asked the
# station for a quote (OpenHopPilot.quote in mesh_edge/live_openhop.py). Such a moment passes,
# so the reply waits for it like it waits for a busy radio.
STRAINED = "board under load"
PING_FALLBACK_REPLY = "Pong."
PING_FLOOD_SECONDS = 600


def ping_fallback_id(request_id):
    """The same single-use opportunity as on the radio, separate from the directed send."""
    return hashlib.sha256(f"{request_id}:ping-fallback".encode("ascii")).hexdigest()


def ping_flood_allowed(db, now):
    """One shared cooldown, including after a worker restart. A backwards clock keeps it closed."""
    row = db.execute("SELECT value FROM settings WHERE key='last_ping_flood'").fetchone()
    if row is None:
        return True
    try:
        last = float(row[0])
    except (ValueError, TypeError):
        return False
    return math.isfinite(last) and now - last >= PING_FLOOD_SECONDS


def mark_ping_flood(db, now):
    """Write only a timestamp in the same transaction as the transmission debit."""
    db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('last_ping_flood',?)", (str(now),))


def binding(config, companion_key):
    if (
        (config.mode != "PILOT" and not (
            config.mode == "ENABLED" and config.live_commands and config.deployment_review.strip()
        ))
        or config.operator_approved is not True
        or config.live_help is not True
        or config.pilot_companion_key != companion_key
        or len(config.users) != 1
        or not isinstance(companion_key, str)
        or not HEX_KEY.fullmatch(companion_key)
        or companion_key in config.users
    ):
        return None
    key = next(iter(config.users))
    if not isinstance(key, str) or not HEX_KEY.fullmatch(key):
        return None
    scope = [config.mode, companion_key, key]
    if config.mode == "ENABLED":
        scope.append(config.deployment_review)
    return hashlib.sha256("\0".join(scope).encode()).hexdigest()


def authorized_command(config, companion_key, event):
    if not binding(config, companion_key) or not isinstance(event, dict):
        return False
    key = event.get("public_key")
    text = event.get("text")
    request = event.get("request_id")
    return (
        event.get("type") == "dm"
        and event.get("verified") is True
        and event.get("recipient_key") == companion_key
        and isinstance(key, str)
        and key in config.users
        and (
            parse_command(text) is not None
            if config.live_commands
            else parse_command(text) == "HELP"
        )
        and isinstance(request, str)
        and bool(HEX_KEY.fullmatch(request))
    )


def ack_wait(quote):
    """Seconds to wait for a reply's ACK before its slot is released.

    The station's quote carries the firmware's own direct-send timeout for the
    route, which grows by about three seconds a hop for a full reply. A fixed
    20 s would call an ACK over six or more hops lost while it was still on
    its way: a consent question would then never count as delivered. Never
    less than ACK_WINDOW, never more than ACK_WINDOW_MAX.
    """
    timeout = quote.get("timeout_ms") if isinstance(quote, dict) else None
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        return ACK_WINDOW
    return min(ACK_WINDOW_MAX, max(ACK_WINDOW, timeout / 1000))


def fresh(value, now, max_age):
    return type(value) in (int, float) and now - max_age <= value <= now


def valid_tag(value):
    return type(value) is int and 0 <= value <= 0xFFFFFFFF


def quote_reason(quote, config, now, *, repath=False, ping_fallback=False):
    if isinstance(quote, dict) and "refusal" in quote:
        # Keep aggregate suppression reasons bounded and free of untrusted text.
        refusal = quote["refusal"]
        known = (
            "unknown contact",
            "unknown route",
            "PING ACK pending",
            "direct route available",
            "PING fallback unavailable",
            "inconsistent contact route",
            "single radio required",
            "radio unavailable",
            BUSY,
            STRAINED,
            "radio and airtime profile differ",
            "airtime budget",
            "invalid local airtime",
            "companion identity mismatch",
            "single attempt unavailable",
            "authenticated command unavailable",
            "authenticated command consumed or expired",
            "packet or ACK ambiguity",
        )
        return refusal if refusal in known else "transport declined quote"
    flood = repath or ping_fallback
    if (not isinstance(quote, dict) or (repath and ping_fallback)
            or quote.get("learned_directed") is not (not flood)
            or quote.get("is_flood", False) is not flood or quote.get("repath", False) is not repath
            or quote.get("ping_fallback", False) is not ping_fallback):
        return "unknown outbound route"
    reason = load_reason(quote, config, now)
    if reason:
        return reason
    if not valid_tag(quote.get("expected_ack")):
        return "unknown ACK tag"


def send_reason(result):
    """A bounded label for a send that was not confirmed, for the operator's counters."""
    if not isinstance(result, dict) or result.get("sent") is not False:
        return "handoff uncertain"
    known = (
        "declined before transmit",
        "local airtime changed",
        BUSY,
        "handoff unconfirmed",
        "quote expired",
        "quote changed",
        "radio unavailable",
        "airtime budget",
    )
    reason = result.get("reason")
    return reason if reason in known else "transport declined send"


def load_reason(quote, config, now):
    if not fresh(quote.get("observed_at"), now, 30):
        return "stale local telemetry"
    if quote.get("resources_ok") is not True or quote.get("queue_clear") is not True:
        return "pressure or unknown resources"
    cost = quote.get("estimated_ms")
    if type(cost) not in (int, float) or not math.isfinite(cost) or cost <= 0:
        return "unknown airtime"
    busy = quote.get("local_tx_pct")
    if type(busy) not in (int, float) or not 0 <= busy < config.busy_tx_pct:
        return "congestion or unknown load"


class LiveHelp:
    """Use one stream consumer per service. Call arm only on operator instruction."""

    def __init__(self, governor, transport, companion_key, mesh_summary=None):
        self.governor = governor
        self.transport = transport
        self.companion_key = companion_key
        self.mesh_summary = mesh_summary
        self.follow = FollowUps(governor, transport, companion_key)

    def follow_up(self, event, first_text=None):
        """Start the follow-ups to a message whose first reply was just handed to the radio.

        The station marked the message: it granted the follow-ups. They are used for TOUR, and
        for the first message of a handset that is owed its welcome. first_text is the reply
        that went out, when the caller knows it.
        """
        governor = self.governor
        if not governor.config.live_commands or type(event.get("follow_ups")) is not int:
            return False
        commands = governor.commands
        tour = event.get("type") == "dm" and parse_command(event.get("text")) == "TOUR"
        owed = governor.welcome_owed()
        if not tour and not (owed and (event.get("type") == "linktest_live"
                                       or parse_command(event.get("text")) in WELCOME_AFTER)):
            return False
        # The first reply was the introduction itself, or an ordinary answer that the tour follows.
        introduced = tour or (first_text is not None and first_text == commands.tour_intro())
        return self.follow.begin(event, commands.tour_pages(welcome=not introduced), welcome=owed,
                                 introduced=introduced)

    def arm(self):
        self.governor.arm_help(self.companion_key)

    def armed(self):
        return self.governor.help_armed(self.companion_key)

    def handle(self, event, *, local_only=False):
        return self.governor.send_live_help(
            event, self.companion_key, self.transport, self.mesh_summary, local_only=local_only
        )

    def resume(self):
        """Retry a reply the radio could not take a moment ago. See Governor.resume."""
        return self.governor.resume()

    def acknowledge(self, tag):
        if not valid_tag(tag):
            return False
        self.governor.cancel_ping_fallback(tag=tag)
        db, now = self.governor.db, self.governor.clock()
        with immediate(db):
            row = db.execute(
                """SELECT t.* FROM live_help_receipts r JOIN delivery_transactions t USING(token)
                   WHERE r.ack_tag=? AND t.state='IN_FLIGHT'""",
                (tag,),
            ).fetchone()
            if row is None:
                return False
            wait = self.governor.ack_waits.get(row["token"], ACK_WINDOW)
            ok = fresh(row["created"], now, wait) and now < row["created"] + wait
            self.governor._settle(row, ok)
            return ok

    def disconnected(self):
        db = self.governor.db
        # Request grants belong to the subscription that issued them.
        self.governor.drop_deferred("disconnected before reply")
        self.follow.cancel("disconnected")
        with immediate(db):
            for row in db.execute(
                """SELECT t.* FROM live_help_receipts r JOIN delivery_transactions t USING(token)
                   WHERE t.state='IN_FLIGHT'"""
            ).fetchall():
                self.governor._settle(row, False)

    def status(self):
        db, now = self.governor.db, self.governor.clock()
        rows = db.execute(
            """SELECT state,estimated_ms FROM live_help_receipts r
               JOIN delivery_transactions t USING(token) WHERE created>?
               ORDER BY created DESC""",
            (now - 86400,),
        ).fetchall()
        return {
            "armed": self.armed(),
            "attempts_24h": len(rows),
            "reply_budget": self.governor.reply_budget(),
            "acknowledged_24h": sum(r["state"] == "ACKNOWLEDGED" for r in rows),
            "last_delivery_state": rows[0]["state"] if rows else None,
            "last_estimated_local_ms": rows[0]["estimated_ms"] if rows else None,
            # Since this process started: replies held for a busy radio or a spacing
            # slot, how many of those were then sent, and how many ran out of time.
            "reply_retries": dict(self.governor.retries),
            # The tour and the welcome (mesh_edge/tour.py): whether one is under way, how far
            # it is, how many were started, finished or stopped since this process started.
            "tour": self.follow.status(),
        }
