"""One-contact pilot responder. The governor owns each transport handoff."""

import hashlib
import json
import math
import re

from .commands import WELCOME_AFTER, parse_command
from .storage import immediate
from .tour import FollowUps

HELP_TEXT = "G3-Console pilot. HELP is the only live command. Link reports, mesh health and held replies are offline."
HEX_KEY = re.compile(r"[0-9a-f]{64}")
# How long one reply may wait for its ACK. Until then no other reply is sent, so a
# lost ACK must not hold the station for long, and a reply that got no receipt is flooded
# when this time is up. 10 s covers routes of up to two hops. A longer route gets the
# firmware's own timeout for it, and a flooded reply a time that grows with the relays
# between the two radios (flood_wait_ms in deploy/live/pilot_requests.py). The station's
# quote carries either one (ack_wait), up to the maximum.
ACK_WINDOW = 10
ACK_WINDOW_MAX = 120
BUSY = "queue busy or unsupported radio mode"
# The worker's own guard found the board short of memory, warm or loaded before it asked the
# station for a quote (OpenHopPilot.quote in mesh_edge/live_openhop.py). Such a moment passes,
# so the reply waits for it like it waits for a busy radio.
STRAINED = "board under load"
# A reply is flooded the way a companion radio floods a DM: when the station holds no route to
# the person or the person is six or more relays away, and when a directed reply got no
# receipt. A reply flooded first to a person that far away and left without a receipt is
# flooded once more, so a reply goes out twice at most. The station decides each case and
# enforces the limits. deploy/live/pilot_requests.py holds the same numbers and the same id
# functions. The worker checks first so that it debits nothing for a flood the station
# would refuse.
FLOOD_WINDOW = 600
FLOODS_ALL = 12


def flood_fallback_id(request_id):
    """The same single-use opportunity as on the radio, separate from the directed send."""
    return hashlib.sha256(f"{request_id}:flood-fallback".encode("ascii")).hexdigest()


def flood_retry_id(request_id):
    """The second flood of a reply that was flooded first and got no receipt. Single use, like the first."""
    return hashlib.sha256(f"{request_id}:flood-retry".encode("ascii")).hexdigest()


def _floods(db, now):
    """[(time, token)] of the flooded replies in the last ten minutes. A damaged record closes the limit."""
    row = db.execute("SELECT value FROM settings WHERE key='reply_floods'").fetchone()
    if row is None:
        return []
    try:
        kept = [(float(at), str(token)) for at, token in json.loads(row[0])]
    except (ValueError, TypeError):
        return None
    if not all(math.isfinite(at) for at, _ in kept):
        return None
    # A clock that went backwards keeps an entry until its own window has passed.
    return [(at, token) for at, token in kept if now - at < FLOOD_WINDOW]


def reply_flood_allowed(db, now):
    """The station-wide limit, kept across a worker restart."""
    kept = _floods(db, now)
    return kept is not None and len(kept) < FLOODS_ALL


def mark_reply_flood(db, now, token):
    """Count one flood in the same transaction as its transmission debit."""
    kept = (_floods(db, now) or [])[-FLOODS_ALL:] + [(now, token)]
    db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('reply_floods',?)", (json.dumps(kept),))


def release_reply_flood(db, token):
    """Take back only the matching unsent attempt, in the transaction that removes its debit."""
    row = db.execute("SELECT value FROM settings WHERE key='reply_floods'").fetchone()
    try:
        kept = json.loads(row[0]) if row else []
        left = [entry for entry in kept if entry[1] != token]
    except (ValueError, TypeError, IndexError):
        return False
    if len(left) == len(kept):
        return False
    db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('reply_floods',?)", (json.dumps(left),))
    return True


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
    10 s would call an ACK over three or more hops lost while it was still on
    its way: a consent question would then never count as delivered. For a
    flooded reply the quote carries a time that grows with the relays between
    the two radios. Never less than ACK_WINDOW, never more than ACK_WINDOW_MAX.
    """
    timeout = quote.get("timeout_ms") if isinstance(quote, dict) else None
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        return ACK_WINDOW
    return min(ACK_WINDOW_MAX, max(ACK_WINDOW, timeout / 1000))


def fresh(value, now, max_age):
    return type(value) in (int, float) and now - max_age <= value <= now


def valid_tag(value):
    return type(value) is int and 0 <= value <= 0xFFFFFFFF


def ack_received_in_time(received_at, now, created, deadline):
    """An early ACK may arrive during handoff. A queued ACK keeps its original arrival time."""
    arrived = now if received_at is None else received_at
    return type(arrived) in (int, float) and created <= arrived <= now and arrived < deadline


def quote_reason(quote, config, now, *, repath=False, flood_fallback=False):
    if isinstance(quote, dict) and "refusal" in quote:
        # Keep aggregate suppression reasons bounded and free of untrusted text.
        refusal = quote["refusal"]
        known = (
            "unknown contact",
            "unknown route",
            "receipt pending",
            "direct route available",
            "flood fallback unavailable",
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
    flood = repath or flood_fallback
    if (not isinstance(quote, dict) or (repath and flood_fallback)
            or quote.get("learned_directed") is not (not flood)
            or quote.get("is_flood", False) is not flood or quote.get("repath", False) is not repath
            or quote.get("flood_fallback", False) is not flood_fallback):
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
        STRAINED,
        "handoff unconfirmed",
        "quote expired",
        "quote changed",
        "direct route available",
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

    def acknowledge(self, tag, received_at=None):
        if not valid_tag(tag):
            return False
        db, now = self.governor.db, self.governor.clock()
        with immediate(db):
            row = db.execute(
                """SELECT t.*,p.token AS prompt FROM live_help_receipts r
                   JOIN delivery_transactions t USING(token)
                   LEFT JOIN live_consent_prompts p USING(token) WHERE r.ack_tag=?""",
                (tag,),
            ).fetchone()
            if row is None or not ack_received_in_time(received_at, now, row["created"], math.inf):
                return False
            # A matching late ACK still stops a waiting recovery Pong, even after expiry.
            self.governor.cancel_flood_fallback(tag=tag)
            if row["state"] != "IN_FLIGHT":
                # And it tells a tour that its first reply arrived (mesh_edge/tour.py).
                self.follow.heard(row["request"])
                return False
            wait = self.governor.ack_waits.get(row["token"], ACK_WINDOW)
            ok = ack_received_in_time(received_at, now, row["created"], row["created"] + wait)
            self.governor._settle(row, ok)
            if not ok:
                self.follow.heard(row["request"])
            if ok and row["prompt"]:
                self.governor.prompt_ack_at = now if received_at is None else received_at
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
