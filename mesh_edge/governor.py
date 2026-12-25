"""Shared RF budgets, durable reservations, simulation and directed pilot egress."""

import hmac
import http.client
import math
import re
import secrets
import time
from hashlib import sha256

from .commands import is_privacy_command, parse_command
from .diagnostics import MESH_UNAVAILABLE
from .live_help import (
    ACK_WINDOW,
    BUSY,
    HELP_TEXT,
    STRAINED,
    ack_wait,
    authorized_command,
    binding,
    fresh,
    load_reason,
    mark_reply_flood,
    flood_fallback_id,
    flood_retry_id,
    reply_flood_allowed,
    quote_reason,
    release_reply_flood,
    send_reason,
    valid_tag,
)
from .openhop import airtime_ms
from .storage import immediate
from . import features
from .tour import FOLLOW_UPS, WAIT, follow_up_id
from .transports import FakeTransport, ReplayTransport
from .wywo import PAYLOAD_BYTES, Reply, printable


# A reply that cannot go out right now is kept and tried again, not dropped: once a
# second, or when the sender's spacing ends, until this long after its request
# arrived. The window is longer than the usual one-minute spacing, so a second
# command sent within the minute is answered when the minute is up. Only a refusal
# the station vouches came before any radio call is retried. A private reply has
# separate, time-limited opportunities to go out as a flood: after a directed reply
# that got no receipt, or in place of the directed reply, and then, to a radio six or
# more relays away, once more if that flood got no receipt. Each must be asked for
# inside this window. The station's
# request grant (GRANT_SECONDS in deploy/live/pilot_requests.py) outlasts this window
# and one quote, and holds the same number as WORKER_HOLD.
DEFER_SECONDS = 75.0
RETRY_SECONDS = 1.0
# A request first handled later than this after it arrived is dropped as stale.
FRESH_SECONDS = 30
# A held reply is dropped as stale once its own time and one last try are over.
STALE_SECONDS = DEFER_SECONDS + RETRY_SECONDS + 4
DEFERRED = "DEFERRED"
# What the station answers to a quote when the reply would take the repeater's
# transmitter past its own limit for the minute (openHop's duty cycle, which
# forwarding shares). It checks this before it spends the request, like a busy radio.
AIRTIME = "airtime budget"


def request_digest(identity, request_id):
    return sha256((identity + ":" + request_id).encode("ascii")).hexdigest()


class Governor:
    def __init__(self, db, config, commands, clock=time.time):
        self.db, self.config, self.commands, self.clock = db, config, commands, clock
        # Bind operator consent to this running service. Reading an old ledger
        # during startup must never reactivate the previous process's permission.
        self._arm_nonce = secrets.token_hex(16)
        self.tx_generation = 0
        # At most one reply waits for a clear radio or its spacing slot. It holds
        # no ledger row and lives in memory only.
        self.deferred = None
        # The reply just handed to the radio, kept to be flooded once if no receipt comes.
        # What was handed over is a directed reply, or a flood that went out in its place.
        # It is no reply in waiting: a newer request, a receipt or a disconnect simply ends it.
        self.standby = None
        self.retries = {"deferred": 0, "sent_after_wait": 0, "gave_up": 0}
        # Seconds to wait for the ACK of the reply in flight, by token. In memory only:
        # a restart settles every reply in flight as unconfirmed.
        self.ack_waits = {}
        # The one approved handset may have one open question. An ACK drained
        # ahead of queued DMs cannot authorize a YES that arrived before it.
        self.prompt_ack_at = self.clock()
        with immediate(db):
            db.execute("DELETE FROM channel_trial_grants")
            db.execute(
                """CREATE TABLE IF NOT EXISTS live_help_receipts(
                    token TEXT PRIMARY KEY REFERENCES delivery_transactions(token) ON DELETE CASCADE,
                    ack_tag INTEGER NOT NULL UNIQUE)"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS live_help_seen(
                    request TEXT PRIMARY KEY, public_key TEXT NOT NULL, created REAL NOT NULL)"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS manual_advert_receipts(
                   token TEXT PRIMARY KEY REFERENCES delivery_transactions(token) ON DELETE CASCADE)"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS reply_budget_credits(
                   token TEXT PRIMARY KEY REFERENCES delivery_transactions(token) ON DELETE CASCADE)"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS linktest_channel_receipts(
                   token TEXT PRIMARY KEY REFERENCES delivery_transactions(token) ON DELETE CASCADE)"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS linktest_rations(
                   token TEXT PRIMARY KEY REFERENCES delivery_transactions(token) ON DELETE CASCADE,
                   kind TEXT NOT NULL)"""
            )
            # HMAC the unverified public alias for short-term rate accounting.
            # A station-local key keeps aliases out of SQLite and the logs.
            db.execute("INSERT OR IGNORE INTO settings VALUES('linktest_rate_key',?)", (secrets.token_hex(32),))
            self._linktest_rate_key = bytes.fromhex(db.execute(
                "SELECT value FROM settings WHERE key='linktest_rate_key'").fetchone()[0])
            db.execute(
                """CREATE TABLE IF NOT EXISTS live_consent_prompts(
                    public_key TEXT PRIMARY KEY REFERENCES pending_consent(public_key) ON DELETE CASCADE,
                    token TEXT NOT NULL REFERENCES live_help_receipts(token) ON DELETE CASCADE)"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS live_verified_handoffs(
                    token TEXT PRIMARY KEY REFERENCES live_help_receipts(token) ON DELETE CASCADE)"""
            )
            for row in db.execute(
                "SELECT * FROM delivery_transactions WHERE state IN ('IN_FLIGHT','SELECTED')"
            ).fetchall():
                self._settle(row, False)

    def discard_reply_for(self, key):
        """Drop the held reply if it is for this person.

        Called from inside the deleting transaction, where suppress() would commit
        the caller's work early. The savepoint joins that transaction, and when no
        transaction is open it commits on its own and leaves none open.
        """
        if self.standby is not None and self.standby["event"].get("public_key") == key:
            self.standby = None
        if self.deferred is None or self.deferred["event"].get("public_key") != key:
            return False
        self.deferred = None
        self.db.execute("SAVEPOINT held_reply_discarded")
        try:
            self.db.execute("""INSERT INTO suppression_counts VALUES('deleted before reply',1)
                               ON CONFLICT(reason) DO UPDATE SET n=n+1""")
        finally:
            self.db.execute("RELEASE held_reply_discarded")
        return True

    def forget(self, key):
        # Nothing still waiting to be said to this person is said after their data is gone.
        self.discard_reply_for(key)
        self.db.execute("DELETE FROM live_help_seen WHERE public_key=?", (key,))
        # That they were welcomed is a record about them too. Their next message is a first one.
        self.db.execute("DELETE FROM settings WHERE key='welcomed'")
        # Keep anonymous debits until the global rolling window closes.
        self.db.execute(
            "UPDATE delivery_transactions SET public_key=NULL, request=NULL,held_id=NULL,next_offset=NULL WHERE public_key=?",
            (key,),
        )

    def _welcome_mark(self):
        """What is stored once the commissioned handset has had its welcome: a digest, no key."""
        users, companion = self.config.users, self.config.pilot_companion_key
        if len(users) != 1 or not isinstance(companion, str) or not self.config.live_commands:
            return None
        return sha256(f"welcome:{companion}:{next(iter(users))}".encode()).hexdigest()

    def welcome_owed(self):
        """True until the commissioned handset has had its welcome. See mesh_edge/tour.py.

        Never true where this station has no tour to give (features.tour_room).
        """
        mark = self._welcome_mark()
        if mark is None or not features.tour_pages(self.config):
            return False
        row = self.db.execute("SELECT value FROM settings WHERE key='welcomed'").fetchone()
        return row is None or row[0] != mark

    def mark_welcomed(self):
        mark = self._welcome_mark()
        if mark is not None:
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO settings VALUES('welcomed',?)", (mark,))

    def delivery_state(self, request):
        """The ledger state of the reply to a request, or None when there is none."""
        row = self.db.execute("SELECT state FROM delivery_transactions WHERE request=?", (request,)).fetchone()
        return row[0] if row else None

    def reply_requests(self, key, origin):
        """The ledger names a reply to a message can go out under: its own, the flood that
        follows it or takes its place, and the one flood more that can follow that flood
        (_queue_flood_fallback, _queue_flood_retry)."""
        return [request_digest(key, ident) for ident in (origin, flood_fallback_id(origin), flood_retry_id(origin))]

    def reply_state(self, key, origin):
        """How the reply to a message stands, over every transmission of it.

        A reply goes out twice at most, each time under a name of its own. ACKNOWLEDGED when
        either transmission got its receipt. IN_FLIGHT while one waits for its receipt, and
        while the second one is kept to be sent. Otherwise the state of the last one that
        went out, or None when none did.
        """
        requests = self.reply_requests(key, origin)
        states = [self.delivery_state(request) for request in requests]
        if "ACKNOWLEDGED" in states:
            return "ACKNOWLEDGED"
        if "IN_FLIGHT" in states or any(
                job is not None and job["request"] in requests for job in (self.deferred, self.standby)):
            return "IN_FLIGHT"
        return next((state for state in reversed(states) if state is not None), None)

    def killed(self):
        row = self.db.execute("SELECT value FROM settings WHERE key='tx_kill'").fetchone()
        if row is None or row[0] != "false":
            return True
        return self.config.live_help and not self._arm_matches(self.config.pilot_companion_key)

    def kill(self):
        self.tx_generation += 1
        with self.db:
            self.db.execute("DELETE FROM channel_trial_grants")
            self.db.execute("INSERT OR REPLACE INTO settings VALUES('tx_kill','true')")
            self.db.execute("DELETE FROM settings WHERE key IN ('live_help_binding','linktest_boot_approval')")

    def _arm_matches(self, companion_key):
        proof = binding(self.config, companion_key)
        if not proof:
            return False
        row = self.db.execute("SELECT value FROM settings WHERE key='live_help_binding'").fetchone()
        return row is not None and row[0] == proof + ":" + self._arm_nonce

    def arm_help(self, companion_key):
        proof = binding(self.config, companion_key)
        if not proof:
            raise ValueError("arming requires an approved single-contact PILOT and companion key")
        with immediate(self.db):
            self.db.executemany(
                "INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)",
                [("live_help_binding", proof + ":" + self._arm_nonce), ("tx_kill", "false")],
            )
        self.tx_generation += 1

    def help_armed(self, companion_key):
        return (
            companion_key == self.config.pilot_companion_key
            and self.config.live_help
            and not self.killed()
        )

    def _settle(self, row, success):
        self.ack_waits.pop(row["token"], None)
        state = "ACKNOWLEDGED" if success else "UNKNOWN_DELIVERY"
        self.db.execute(
            "UPDATE delivery_transactions SET state=? WHERE token=?",
            (state, row["token"]),
        )
        if row["held_id"] is not None:
            where = " WHERE id=? AND public_key=? AND state IN ('IN_FLIGHT','SELECTED')"
            args = (row["held_id"], row["public_key"])
            if success and row["next_offset"] is None:
                self.db.execute("DELETE FROM held_messages" + where, args)
            elif success:
                self.db.execute(
                    "UPDATE held_messages SET state='HELD',quote_offset=?" + where,
                    (row["next_offset"], *args),
                )
            else:
                self.db.execute("UPDATE held_messages SET state='UNKNOWN_DELIVERY'" + where, args)
        if (row["public_key"] and row["public_key"] != "operator-advert"
                and not row["public_key"].startswith("channel:") and row["state"] == "IN_FLIGHT"):
            # Keep uncertain handoffs in the RF budget, but only include known
            # attempts in personal service ACK statistics.
            unknown_handoff = (
                not success
                and self.db.execute(
                    """SELECT 1 FROM live_help_receipts r LEFT JOIN live_verified_handoffs h USING(token)
                   WHERE r.token=? AND h.token IS NULL""",
                    (row["token"],),
                ).fetchone()
            )
            if not unknown_handoff:
                self.commands.record_ack(row["public_key"], success, row["created"])

    def settle(self, token, success):
        with immediate(self.db):
            row = self.db.execute(
                "SELECT * FROM delivery_transactions WHERE token=? AND state='IN_FLIGHT'",
                (token,),
            ).fetchone()
            if row:
                self._settle(row, success)
            return bool(row)

    def _station_usage(self, now):
        return self.db.execute(
            """SELECT count(*) - count(c.token), count(CASE WHEN t.created>? THEN 1 END),
                      coalesce(sum(t.estimated_ms),0), max(t.created)
               FROM delivery_transactions t LEFT JOIN reply_budget_credits c USING(token)
               WHERE t.created>?""", (now - 600, now - 86400)
        ).fetchone()

    def reply_budget(self):
        used = self._station_usage(self.clock())[0]
        limit = self.config.global_per_day
        return {"used": used, "remaining": max(0, limit - used), "limit": limit}

    def reset_reply_budget(self):
        # Credit existing reservations by ID. The next reservation is charged
        # even if its timestamp is identical to the reset or the service restarts.
        with immediate(self.db):
            now = self.clock()
            if self.db.execute("SELECT 1 FROM delivery_transactions WHERE created>? LIMIT 1", (now,)).fetchone():
                raise ValueError("station clock precedes a recorded transmission")
            self.db.execute(
                """INSERT OR IGNORE INTO reply_budget_credits(token)
                   SELECT token FROM delivery_transactions WHERE created>?""", (now - 86400,)
            )
            return self.reply_budget()

    def _reason(self, event, reply, now, cost, request, *, ration=None, spaced=True):
        db = self.db
        key = event["public_key"]
        if self.killed():
            return "kill switch"
        if db.execute("SELECT 1 FROM delivery_transactions WHERE request=?", (request,)).fetchone():
            return "duplicate request"
        if db.execute(
            "SELECT 1 FROM delivery_transactions WHERE state IN ('IN_FLIGHT','SELECTED')"
        ).fetchone():
            return "delivery pending"
        global_day, global_short, total_ms, last = self._station_usage(now)
        if last is not None and now < last:
            return "clock rollback"
        private_request = event.get("type") == "dm" or (
            event.get("type") == "linktest_live" and event.get("via") == "dm")
        cooldown = self.config.effective_dm_cooldown if private_request else self.config.cooldown_seconds
        user_short, user_last = db.execute(
            """SELECT count(CASE WHEN created>? THEN 1 END),max(created)
               FROM delivery_transactions WHERE (public_key=? OR public_key IS NULL) AND created>?""",
            (now - 600, key, now - max(600, cooldown)),
        ).fetchone()
        if spaced and user_last is not None and now - user_last < cooldown:
            return "user cooldown"
        if (user_short >= self.config.user_per_10m
                or global_short >= self.config.global_per_10m
                or global_day >= self.config.global_per_day):
            return "response quota"
        if ration:
            # REPATH spends the station's one route check for ten minutes, even
            # if the sender leaves and their debit becomes anonymous.
            if db.execute(
                """SELECT 1 FROM linktest_rations r JOIN delivery_transactions t USING(token)
                   WHERE r.kind=? AND t.created>? AND (t.public_key=? OR r.kind='repath'
                   OR (r.kind='public help' AND t.created>?)) LIMIT 1""",
                (ration, now - 600, key, now - 60),
            ).fetchone():
                return "command cooldown"
        if total_ms + cost > self.config.airtime_budget_ms:
            return "airtime budget"
        if reply.held_id is not None:
            row = db.execute(
                """SELECT 1 FROM held_messages WHERE id=? AND public_key=? AND expires>?
                AND state IN ('HELD','UNKNOWN_DELIVERY')""",
                (reply.held_id, key, now),
            ).fetchone()
            if not row:
                return "held reply unavailable"

    def suppress(self, reason):
        with self.db:
            self.db.execute(
                """INSERT INTO suppression_counts VALUES(?,1) ON CONFLICT(reason)
                         DO UPDATE SET n=n+1""",
                (reason,),
            )
        return reason

    def _spacing_ends(self, key, now):
        cooldown = self.config.effective_dm_cooldown
        last = self.db.execute(
            """SELECT max(created) FROM delivery_transactions
               WHERE (public_key=? OR public_key IS NULL) AND created>?""",
            (key, now - max(600, cooldown)),
        ).fetchone()[0]
        return now if last is None else last + cooldown

    def _defer(self, job, cause, now, due=None):
        """Keep one refused reply for another try, or count it as dropped once time is up."""
        # A missing-route PING has not gone out yet. Prefer a directed quote
        # again after a wait. A PING already handed off has no such option.
        job = job.get("initial_ping", job)
        if job.get("follow_up"):
            # A tour message keeps its own place (mesh_edge/tour.py) and is offered again from
            # there. It never takes the one slot in which a person's reply may be waiting.
            return WAIT
        due = now + RETRY_SECONDS if due is None else max(due, now)
        if due > job["event"]["received_at"] + DEFER_SECONDS:
            if job["tries"] > 1:
                self.retries["gave_up"] += 1
            return self.suppress(cause)
        if job["tries"] == 1:
            self.retries["deferred"] += 1
        job["due"], job["cause"] = due, cause
        self.deferred = job
        return DEFERRED

    def resume(self):
        """Try the deferred reply again once it is due. Returns (job, decision) when it was tried.

        The command was dispatched when it arrived. Only the handoff is repeated.
        """
        job = self.deferred
        if job is None and self.standby is not None and self.clock() >= self.standby["due"]:
            job, self.standby = self.standby, None
        if job is None or self.clock() < job["due"]:
            return None
        self.deferred = None
        if job["generation"] != self.tx_generation:
            # Stopped or re-armed while it waited. Arming again does not revive it.
            return job, self.suppress("kill switch")
        if self.clock() > job["event"]["received_at"] + DEFER_SECONDS + RETRY_SECONDS:
            # It stood aside for a newer request until its own time ran out.
            self.retries["gave_up"] += 1
            return job, self.suppress(job["cause"])
        return job, self._attempt(job)

    def drop_deferred(self, reason):
        job, self.deferred, self.standby = self.deferred, None, None
        if job is not None:
            self.suppress(reason)
        return job

    def cancel_flood_fallback(self, *, tag=None):
        """A newer DM ends the pending flood. So does an ACK, even a late one, of the
        transmission it follows."""
        for slot in ("deferred", "standby"):
            job = getattr(self, slot)
            if job and job.get("flood_fallback") and (tag is None or tag == job["follows"]):
                setattr(self, slot, None)

    def _queue_flood_fallback(self, job, due, tag=None, stamp=None):
        """Keep the same reply in the deferred slot, to be flooded as a companion floods a DM.

        With no tag nothing was handed to the radio: the station holds no route, and the
        reply is flooded once the PATH exchange has had its time. With a tag the directed
        reply went out, and it is sent again, same words and timestamp, if no receipt comes.
        """
        event = job["event"]
        if (due > event["received_at"] + DEFER_SECONDS or job["generation"] != self.tx_generation
                or not reply_flood_allowed(self.db, self.clock())):
            return False
        ident = flood_fallback_id(event["request_id"])
        # The flood is one more transmission, never the start of another tour.
        retry = {k: v for k, v in event.items() if k != "follow_ups"}
        retry["request_id"] = ident
        # follows: the receipt tag of the transmission this flood comes after. None when it
        # is the reply's first transmission.
        flood = dict(job, event=retry, request=request_digest(event["public_key"], ident),
                     flood_fallback=True, follows=tag, stamp=stamp,
                     due=due, cause="flood fallback expired", tries=0)
        if tag is None:
            # No radio handoff yet. A PATH can still arrive before the fallback quote.
            flood["initial_ping"] = job
            self.deferred = flood
        else:
            self.standby = flood
        return True

    def _queue_flood_retry(self, job, due, tag, stamp):
        """Keep a reply that was flooded in place of a directed packet to a far radio, to be
        flooded once more if no receipt comes.

        job is the flood that went out, with this tag and timestamp. Only a flood that was
        the reply's first transmission is followed by another: one that followed a directed
        reply, or another flood, is the second transmission already, and a reply goes out
        twice at most. The station keeps one only for a radio six or more relays away, and
        its quote says so (flood_again). The second flood carries the same words and
        timestamp under its own request id. Like every transmission it is one more row for
        the spacing and the limits. It is sent when its time comes or not at all: where the
        spacing between replies to one radio is still running then, none is kept. A flood
        held back for the spacing would keep every other reply waiting behind it, and where
        a reply is not held to the spacing, a second flood would still take one more of the
        person's few replies there for the same words.
        """
        event, first = job["event"], job.get("initial_ping")
        # A rationed reply's own ration refuses every further transmission of it.
        if (first is None or job["ration"] or due > event["received_at"] + DEFER_SECONDS
                or job["generation"] != self.tx_generation or not reply_flood_allowed(self.db, self.clock())
                or self._spacing_ends(event["public_key"], due) > due):
            return False
        ident = flood_retry_id(first["event"]["request_id"])
        # It is the same reply again, never the first one: nothing to return to and no tour to start.
        again = {k: v for k, v in job.items() if k != "initial_ping"}
        again.update(event=dict(event, request_id=ident), request=request_digest(event["public_key"], ident),
                     flood_retry=True, follows=tag, stamp=stamp, due=due, cause="flood fallback expired", tries=0)
        self.standby = again
        return True

    def manual_advert(self, companion_key, transport, request_id, flood=False):
        """Debit one operator-requested advert before handing off: zero-hop, or flooded. No ACK or retry."""
        if (not self.config.allow_manual_advert or not self.help_armed(companion_key)
                or not isinstance(request_id, str) or not re.fullmatch(r"[a-f0-9]{32}", request_id)):
            return "manual discovery disabled or disarmed"
        request = "advert:" + request_id
        # This ledger tag identifies an operator action, never a mesh participant.
        event = {"public_key": "operator-advert"}
        self.prune()
        reason = self._reason(event, Reply(""), self.clock(), 0, request)
        if reason:
            return self.suppress(reason)
        try:
            quote = transport.manual_discovery("quote", flood=flood)
        except (http.client.HTTPException, OSError, ValueError, RuntimeError):
            return self.suppress("discovery quote unavailable")
        if (not isinstance(quote, dict) or quote.get("zero_hop") is not (not flood)
                or quote.get("sender_public_key") != companion_key
                or not isinstance(quote.get("quote_token"), str)
                or not re.fullmatch(r"[a-f0-9]{32}", quote["quote_token"])):
            return self.suppress("unverified discovery quote")
        now = self.clock()
        reason = load_reason(quote, self.config, now)
        if reason:
            return self.suppress(reason)
        token = secrets.token_hex(16)
        with immediate(self.db):
            reason = self._reason(event, Reply(""), now, quote["estimated_ms"], request)
            if not reason:
                self.db.execute(
                    """INSERT INTO delivery_transactions VALUES(?,?,?,?,'IN_FLIGHT',NULL,NULL,?)""",
                    (token, request, event["public_key"], now, quote["estimated_ms"]),
                )
                self.db.execute("INSERT INTO manual_advert_receipts VALUES(?)", (token,))
        if reason:
            return self.suppress(reason)
        # Both ledger rows have committed. The native HTTP bearer can ask for
        # a quote, but only this worker can authorize use of a specific debit.
        if not self.help_armed(companion_key):
            with self.db:
                self.db.execute("UPDATE delivery_transactions SET state='SUPPRESSED',estimated_ms=0 WHERE token=?",
                                (token,))
            return self.suppress("kill switch")
        expires_ms = int(self.clock() * 1000) + 5000
        statement = f"mesh-edge/advert/v1|{companion_key}|{quote['quote_token']}|{token}|{expires_ms}"
        signature = hmac.digest(bytes.fromhex(self.config.manual_advert_key), statement.encode("ascii"),
                                "sha256").hex()
        try:
            result = transport.manual_discovery("send", quote, proof={"statement": statement, "signature": signature},
                                                flood=flood)
        except (http.client.HTTPException, OSError, ValueError, RuntimeError):
            result = None
        if isinstance(result, dict) and result.get("sent") is False and result.get("untransmitted") is True:
            # Only positive proof that nothing reached the radio permits a refund.
            with immediate(self.db):
                self.db.execute("DELETE FROM delivery_transactions WHERE token=? AND state='IN_FLIGHT'", (token,))
            return self.suppress("declined before transmit")
        sent = (isinstance(result, dict) and result.get("sent") is True
                and result.get("zero_hop") is (not flood) and result.get("sender_public_key") == companion_key)
        with self.db:
            self.db.execute("UPDATE delivery_transactions SET state=? WHERE token=?",
                            ("SUBMITTED" if sent else "UNKNOWN_DELIVERY", token))
        if not sent:
            return "handoff uncertain"
        return "submitted single flood advert" if flood else "submitted single local advert"

    def send_live_help(self, event, companion_key, transport, mesh_summary=None, *, local_only=False):
        if not authorized_command(self.config, companion_key, event):
            return "ignored"
        now = self.clock()
        if not fresh(event.get("received_at"), now, 30):
            return self.suppress("stale request")
        key = event["public_key"]
        request = request_digest(key, event["request_id"])
        command = parse_command(event["text"])
        full = self.config.live_commands
        forget_sender = full and command == "LEAVE"
        local_privacy = full and is_privacy_command(command)
        if local_privacy:
            # An opt-out is final for anything still waiting to be said.
            self.drop_deferred("superseded by a newer request")

        # Consume each newly received command once, even when policy rejects it.
        # A duplicate reception must never release a suppressed or uncertain send.
        self.prune()
        with immediate(self.db):
            if self.db.execute(
                "SELECT 1 FROM live_help_seen WHERE request=?", (request,)
            ).fetchone():
                return "duplicate request"
            ledger_full = (
                self.db.execute("SELECT count(*) FROM live_help_seen").fetchone()[0] >= 2048
            )
            if not ledger_full:
                # LEAVE must remain idempotent after all key-indexed records are purged.
                self.db.execute(
                    "INSERT INTO live_help_seen VALUES(?,?,?)",
                    (request, "" if forget_sender else key, now),
                )
        if ledger_full and not local_privacy:
            return self.suppress("request ledger full")
        if not local_privacy and not self.help_armed(companion_key):
            return self.suppress("kill switch")
        if full:
            # Consent cannot be confirmed using a suppressed, failed or simulated prompt.
            # A YES that arrives before the prompt's ACK never gains authority from it later.
            if command == "YES" and not self._prompt_acknowledged(key, event["received_at"]):
                # Nothing is confirmed. The sender is told why. An answer to a question
                # this station did send is not held to the spacing, as with a confirmed YES.
                # That question is withdrawn, so it cannot be answered twice. A question
                # that never left (suppressed or dropped) earns no such exception, or
                # REG then YES would be a way around the spacing. Read this before the
                # withdrawal below removes the link.
                handed_off = self.db.execute(
                    "SELECT 1 FROM live_consent_prompts WHERE public_key=?", (key,)).fetchone() is not None
                reply, asked = self.commands.unanswered_yes(key, now)
                if reply is None:
                    return "no acknowledged consent prompt"
                spaced = not (asked and handed_off)
            else:
                # The prompt asked for this answer. Holding its confirmation to the
                # spacing rule would hide it from anyone who answers within a minute.
                # Every other limit still applies, and one prompt allows one answer.
                spaced = command != "YES"
                summary = mesh_summary() if command == "MESH" and mesh_summary else MESH_UNAVAILABLE
                reply = self.commands.dispatch(event, summary)
                if reply is None:
                    return "ignored"
        else:
            reply, spaced = Reply(HELP_TEXT), True
        if local_only:
            return self.suppress("superseded during request grace")
        if len(reply.text.encode("utf8")) > PAYLOAD_BYTES:
            return self.suppress("payload limit")
        if ledger_full:
            return self.suppress("request ledger full")
        return self._directed_reply(event, companion_key, transport, reply, request,
                                    command=command, forget_sender=forget_sender, spaced=spaced)

    def send_follow_up(self, key, origin, number, text, companion_key, transport):
        """Hand over one of the follow-up replies to a message. See mesh_edge/tour.py.

        The station granted these when the message arrived and takes each once. Here it is an
        ordinary reply: the same stop switch, limits, airtime budget and ledger. It is never
        held in the deferred slot. WAIT means it could not go out yet and may be offered again.
        """
        if (not self.config.live_commands or not binding(self.config, companion_key)
                or key not in self.config.users or type(number) is not int or not 1 <= number <= FOLLOW_UPS
                or not isinstance(origin, str) or not re.fullmatch(r"[a-f0-9]{64}", origin)):
            return "ignored"
        if not printable(text, PAYLOAD_BYTES):
            return self.suppress("payload limit")
        if not self.help_armed(companion_key):
            return self.suppress("kill switch")
        if self.deferred is not None:
            return WAIT
        self.prune()
        request_id = follow_up_id(origin, number)
        event = dict(type="dm", verified=True, public_key=key, recipient_key=companion_key,
                     request_id=request_id, received_at=self.clock(), follow_up=number)
        return self._attempt(dict(
            event=event, companion_key=companion_key, transport=transport, reply=Reply(text),
            request=request_digest(key, request_id), command="", forget_sender=False, linktest=False,
            ration=None, spaced=True, generation=self.tx_generation, tries=0, follow_up=True))

    def _prompt_acknowledged(self, key, received_at):
        if received_at < self.prompt_ack_at:
            return False
        return self.db.execute(
            """SELECT 1 FROM live_consent_prompts p JOIN delivery_transactions t USING(token)
               JOIN live_verified_handoffs h USING(token)
               WHERE p.public_key=? AND t.state='ACKNOWLEDGED'""",
            (key,),
        ).fetchone() is not None

    def _directed_reply(self, event, companion_key, transport, reply, request, *,
                        command="", forget_sender=False, linktest=False, ration=None, spaced=True):
        # One reply at a time. The newer request is the one its sender is waiting on.
        self.drop_deferred("superseded by a newer request")
        return self._attempt(dict(
            event=event, companion_key=companion_key, transport=transport, reply=reply, request=request,
            command=command, forget_sender=forget_sender, linktest=linktest, ration=ration, spaced=spaced,
            generation=self.tx_generation, tries=0))

    def _ack_tag_taken(self, tag):
        if self.db.execute("SELECT 1 FROM live_help_receipts WHERE ack_tag=?", (tag,)).fetchone():
            return True
        # Visitor records only exist on a station with a visitor desk.
        if not self.db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='visitor_replies'").fetchone():
            return False
        return self.db.execute(
            "SELECT 1 FROM visitor_replies WHERE ack_tag=? AND state='IN_FLIGHT'", (tag,)
        ).fetchone() is not None

    def _attempt(self, job):
        event, companion_key, transport, reply, request, command, forget_sender, linktest, ration = (
            job[k] for k in ("event", "companion_key", "transport", "reply", "request", "command",
                             "forget_sender", "linktest", "ration"))
        now, key, full = self.clock(), event["public_key"], self.config.live_commands
        fallback = job.get("flood_fallback", False)
        # Any private reply may be flooded once after it went out as a directed packet, and
        # one that was flooded in its place to a far radio once more (_queue_flood_retry). A
        # tour message, a route check and a public reply may not: the first follows a reply
        # that arrived, and the others are floods.
        ping = (full and not fallback and ration != "repath" and not job.get("follow_up")
                and event.get("via", "dm") == "dm"
                and not any(k in event for k in ("visitor", "shadow", "channel", "public_channel")))
        if linktest and not transport.accepts_linktest(event):
            return self.suppress("disconnected before reply")
        if fallback and not reply_flood_allowed(self.db, now):
            return self.suppress("command cooldown")
        job["tries"] += 1
        # The first try keeps the 30 s rule. Only a reply that was held may be older.
        max_age = STALE_SECONDS if job["tries"] > 1 else FRESH_SECONDS
        if fallback or job.get("requote"):
            max_age = DEFER_SECONDS
        if job["tries"] > 1 or fallback:
            if not fresh(event["received_at"], now, max_age):
                return self.suppress("stale request")
            self.prune()
            if full and reply.consent:
                feature, terms = reply.consent
                if not self.db.execute(
                        "SELECT 1 FROM pending_consent WHERE public_key=? AND feature=? AND terms=?",
                        (key, feature, terms)).fetchone():
                    # The question was withdrawn or replaced while it waited. It is not
                    # asked now, because no answer to it could count.
                    return self.suppress("superseded by a newer request")
                config = self.commands.config
                if (key not in config.users or not getattr(config, feature)
                        or self.commands.terms(key, self.commands.consent_scope(feature, terms)) != terms):
                    # An operator changed what it asks, or switched the service off, while
                    # it waited. A YES to the old wording would be refused.
                    return self.suppress("consent terms changed")
        reason = self._reason(event, reply, now, 0, request, ration=ration, spaced=job["spaced"])
        if reason == "delivery pending":
            # An earlier reply is still waiting for its ACK.
            return self._defer(job, reason, now)
        if reason == "user cooldown":
            if job.get("flood_retry"):
                # A second flood is sent when its time comes or not at all (_queue_flood_retry).
                return self.suppress(reason)
            # Answer when the spacing ends if that is soon enough, instead of never.
            return self._defer(job, reason, now, self._spacing_ends(key, now))
        if reason:
            return self.suppress(reason)
        # A resend carries the timestamp of the transmission it follows, as the phone app's retry does.
        timestamp = job["stamp"] if fallback and job.get("stamp") else int(now)
        scope = {"request_id": event["request_id"]} if full else {}
        if linktest:
            scope["linktest"] = True
        repath = linktest and ration == "repath"
        if repath:
            scope["repath"] = True
        if fallback:
            scope["flood_fallback"] = True
        try:
            quote = transport.quote(key, reply.text, timestamp, **scope)
        except (http.client.HTTPException, OSError, ValueError, RuntimeError):
            return self.suppress("quote unavailable")
        now = self.clock()
        if not fresh(event["received_at"], now, max_age):
            return self.suppress("stale request")
        reason = quote_reason(quote, self.config, now, repath=repath, flood_fallback=fallback)
        if reason == "unknown route" and full and not (fallback or repath or job.get("follow_up")):
            # Wait for this contact's route on the original authenticated grant, and
            # stand by to flood the reply if the PATH exchange brings none.
            job["requote"] = True
            if ping and self._queue_flood_fallback(job, now):
                return DEFERRED
            return self._defer(job, reason, now)
        if (fallback and "initial_ping" in job
                and reason in ("direct route available", "flood fallback unavailable")):
            # A route arrived, or this radio has had its floods for now. The reply goes back
            # to waiting for a route, as it did before a flood was possible.
            return self._defer(job, "unknown route" if reason == "flood fallback unavailable" else reason, now)
        if reason in (BUSY, AIRTIME, STRAINED) or (fallback and reason == "receipt pending"):
            # The station issued no quote and left the request open. A busy radio clears
            # in a moment. The repeater's own transmit limit clears as its rolling minute
            # moves on, so the reply waits for that too. A board that is short of memory,
            # warm or loaded was asked for no quote at all, and that passes as well.
            return self._defer(job, reason, now)
        if reason:
            return self.suppress(reason)
        cost, tag = quote["estimated_ms"], quote["expected_ack"]
        token = secrets.token_hex(16)
        held_state = None
        with immediate(self.db):
            reason = self._reason(event, reply, now, cost, request, ration=ration, spaced=job["spaced"])
            if not self.help_armed(companion_key) or job["generation"] != self.tx_generation:
                reason = "kill switch"
            elif linktest and not transport.accepts_linktest(event):
                reason = "disconnected before reply"
            elif fallback and not reply_flood_allowed(self.db, now):
                reason = "command cooldown"
            elif self._ack_tag_taken(tag):
                reason = "ambiguous ACK tag"
            if not reason:
                self.db.execute(
                    "INSERT INTO delivery_transactions VALUES(?,?,?,?,'IN_FLIGHT',?,?,?)",
                    (
                        token,
                        None if forget_sender else request,
                        None if forget_sender else key,
                        now,
                        reply.held_id,
                        reply.next_offset,
                        cost,
                    ),
                )
                if reply.held_id is not None:
                    held_state = self.db.execute(
                        "SELECT state FROM held_messages WHERE id=? AND public_key=?", (reply.held_id, key)
                    ).fetchone()
                    self.db.execute(
                        "UPDATE held_messages SET state='IN_FLIGHT' WHERE id=? AND public_key=?",
                        (reply.held_id, key),
                    )
                self.db.execute("INSERT INTO live_help_receipts VALUES(?,?)", (token, tag))
                if fallback:
                    mark_reply_flood(self.db, now, token)
                if ration:
                    self.db.execute("INSERT INTO linktest_rations VALUES(?,?)", (token, ration))
                if full and reply.consent:
                    # Only the question itself is linked, and only to the pending row it put.
                    # A copy of a question whose delivery is already acknowledged leaves that
                    # record alone, so losing the ACK of the copy does not undo it.
                    self.db.execute(
                        """INSERT OR REPLACE INTO live_consent_prompts(public_key,token)
                           SELECT public_key,? FROM pending_consent
                           WHERE public_key=? AND feature=? AND terms=? AND NOT EXISTS(
                               SELECT 1 FROM live_consent_prompts p JOIN delivery_transactions t USING(token)
                               WHERE p.public_key=pending_consent.public_key AND t.state='ACKNOWLEDGED')""",
                        (token, key, *reply.consent),
                    )
        if reason:
            return self.suppress(reason)
        self.ack_waits[token] = ack_wait(quote)
        # The SSE subscriber is established before any request can reach this
        # point. Its ACK tag and the budget debit are durable before handoff.
        # An ambiguous POST consumes the debit and is never repeated.
        stopped = not self.help_armed(companion_key) or job["generation"] != self.tx_generation
        if stopped:
            result = {"sent": False, "untransmitted": True}
        else:
            try:
                result = transport.send_directed(key, reply.text, timestamp, quote, **scope)
            except (http.client.HTTPException, OSError, ValueError, RuntimeError):
                result = None
        if (
            isinstance(result, dict)
            and result.get("sent") is True
            and result.get("is_flood") is (repath or fallback)
            and result.get("repath", False) is repath
            and result.get("flood_fallback", False) is fallback
            and valid_tag(result.get("expected_ack"))
            and result["expected_ack"] == tag
        ):
            # Keep the pre-handoff ledger timestamp and allow the whole route
            # timeout from handoff. A synchronous ACK may already have settled it.
            if token in self.ack_waits:
                due = self.clock() + self.ack_waits[token]
                self.ack_waits[token] = due - now
                if ping:
                    self._queue_flood_fallback(job, due, tag, timestamp)
                elif fallback and quote.get("flood_again") is True:
                    self._queue_flood_retry(job, due, tag, timestamp)
            with self.db:
                self.db.execute("INSERT INTO live_verified_handoffs VALUES(?)", (token,))
                if reply.opens_channel_trial and job.get("follows") is None:
                    # Only the reply's first transmission opens the practice trial. A copy of
                    # the reply that follows it must not open a trial that was used meanwhile.
                    self.commands.wywo.trial_handoff(event)
            if job["tries"] > 1:
                self.retries["sent_after_wait"] += 1
        elif isinstance(result, dict) and result.get("sent") is False and result.get("untransmitted") is True:
            # Only positive proof that nothing reached the radio permits a refund.
            # Never undo a settlement that arrived during handoff.
            self.ack_waits.pop(token, None)
            with immediate(self.db):
                refunded = self.db.execute(
                    "DELETE FROM delivery_transactions WHERE token=? AND state='IN_FLIGHT'", (token,)
                ).rowcount
                if refunded and fallback:
                    release_reply_flood(self.db, token)
                if refunded and held_state is not None:
                    self.db.execute(
                        "UPDATE held_messages SET state=? WHERE id=? AND public_key=? AND state='IN_FLIGHT'",
                        (held_state[0], reply.held_id, key),
                    )
            if refunded:
                if stopped:
                    return self.suppress("kill switch")
                job["requote"] = True
                return self._defer(job, send_reason(result), self.clock())
        else:
            # Uncertain. The debit stands and nothing is repeated.
            self.settle(token, False)
            self.suppress(send_reason(result))
        return self.db.execute(
            "SELECT state FROM delivery_transactions WHERE token=?", (token,)
        ).fetchone()[0]

    def send_linktest(self, event, companion_key, transport, text):
        """Debit one already authenticated request against the station's existing RF budget."""
        if (self.config.linktest_live not in ("dm", "#bot") or not self.config.live_commands
                or not binding(self.config, companion_key)
                or event.get("type") != "linktest_live" or event.get("recipient_key") != companion_key
                or not printable(event.get("request_id"), 64)
                or not re.fullmatch(r"[a-f0-9]{64}", event["request_id"]) or not transport.accepts_linktest(event)):
            return "ignored"
        if not printable(text, 150):
            return self.suppress("payload limit")
        repath = event.get("text") == "LLM REPATH"
        if repath:
            from .linktest_live import REPATH_REPLY
            if (event.get("via") != "dm" or text != REPATH_REPLY or any(
                    k in event for k in ("visitor", "shadow", "channel", "public_channel", "question", "follow_ups"))):
                return "ignored"
        channel = event.get("via") == "channel"
        if channel:
            sender = event.get("sender")
            if (self.config.linktest_live != "#bot" or event.get("channel") != "#bot"
                    or event.get("public_channel") is not True
                    or event.get("public_key") is not None or not printable(sender, 48)
                    or any(c in sender for c in "[]|") or sender != sender.strip()
                    or sender.casefold() == self.config.pilot_companion_name.casefold()
                    or not text.startswith(f"@[{sender}] ") or
                    len(f"{self.config.pilot_companion_name}: {text}".encode()) > 150):
                return "ignored"
            key = "channel:" + hmac.digest(self._linktest_rate_key, sender.casefold().encode(), "sha256").hex()
        elif (event.get("via") == "dm" and event.get("verified") is True and
              isinstance(event.get("public_key"), str) and event["public_key"] in self.config.users):
            key = event["public_key"]
        else:
            return "ignored"
        now = self.clock()
        if not fresh(event.get("received_at"), now, 30):
            return self.suppress("stale request")
        request = request_digest(key, event["request_id"])
        self.prune()
        with immediate(self.db):
            if self.db.execute("SELECT 1 FROM live_help_seen WHERE request=?", (request,)).fetchone():
                return "duplicate request"
            if self.db.execute("SELECT count(*) FROM live_help_seen").fetchone()[0] >= 2048:
                return "request ledger full"
            self.db.execute("INSERT INTO live_help_seen VALUES(?,?,?)", (request, "" if channel else key, now))
        if not channel:
            from meshdiag_prompt import is_pointer
            # A message that could not be placed gets a pointer once in ten minutes, then nothing.
            ration = "ask fallback" if event.get("text") == "LLM ASK" and is_pointer(text) else None
            if repath:
                ration = "repath"
            return self._directed_reply(event, companion_key, transport, Reply(text), request,
                                        linktest=True, ration=ration)
        ration = "public help" if event.get("text") in ("LLM HELP", "LLM ABOUT", "LLM ALIVE") else None
        debit = {"public_key": key}
        reason = self._reason(debit, Reply(text), now, 0, request, ration=ration)
        if reason:
            return self.suppress(reason)
        timestamp = int(now)
        try:
            quote = transport.quote_channel(event, text, timestamp)
        except (http.client.HTTPException, OSError, ValueError, RuntimeError):
            return self.suppress("channel quote unavailable")
        if isinstance(quote, dict) and "refusal" in quote:
            # Only fixed labels can reach the operator counters. The native
            # radio's rolling airtime budget is separate from the edge daily cap.
            refusal = quote["refusal"]
            if refusal == "airtime budget":
                return self.suppress("openHop airtime budget")
            if refusal == "queue busy or unsupported radio mode":
                return self.suppress("openHop queue busy or unsupported radio mode")
            return self.suppress("channel quote unavailable")
        now = self.clock()
        if (not isinstance(quote, dict) or quote.get("sent") is not False
                or quote.get("request_id") != event["request_id"] or quote.get("channel") != "#bot"
                or quote.get("is_flood") is not True or quote.get("sender_public_key") != companion_key
                or not fresh(event.get("received_at"), now, 30)):
            return self.suppress("unverified channel quote")
        reason = load_reason(quote, self.config, now)
        if reason:
            return self.suppress(reason)
        token, cost = secrets.token_hex(16), quote["estimated_ms"]
        with immediate(self.db):
            reason = self._reason(debit, Reply(text), now, cost, request, ration=ration)
            if not reason:
                self.db.execute("INSERT INTO delivery_transactions VALUES(?,?,?,?,'IN_FLIGHT',NULL,NULL,?)",
                                (token, request, key, now, cost))
                self.db.execute("INSERT INTO linktest_channel_receipts VALUES(?)", (token,))
                if ration:
                    self.db.execute("INSERT INTO linktest_rations VALUES(?,?)", (token, ration))
        if reason:
            return self.suppress(reason)
        if not self.help_armed(companion_key):
            with self.db:
                self.db.execute("UPDATE delivery_transactions SET state='SUPPRESSED',estimated_ms=0 WHERE token=?",
                                (token,))
            return self.suppress("kill switch")
        try:
            result = transport.send_channel(event, text, timestamp, quote)
        except (http.client.HTTPException, OSError, ValueError, RuntimeError):
            result = None
        sent = (isinstance(result, dict) and result.get("sent") is True and result.get("channel") == "#bot"
                and result.get("request_id") == event["request_id"] and result.get("is_flood") is True
                and result.get("sender_public_key") == companion_key)
        state = "SUBMITTED" if sent else "UNKNOWN_DELIVERY"
        with self.db:
            self.db.execute("UPDATE delivery_transactions SET state=? WHERE token=?", (state, token))
        return state

    def simulate(self, event, reply, transport):
        key = event.get("public_key")
        if (
            type(transport) not in (FakeTransport, ReplayTransport)
            or self.config.mode != "SHADOW"
            or event.get("type") != "dm"
            or event.get("verified") is not True
            or not isinstance(key, str)
            or key not in self.config.users
        ):
            return "unauthorized"
        if not isinstance(event.get("request_id"), str) or not 1 <= len(event["request_id"]) <= 128:
            return "request identifier missing"
        if len(reply.text.encode("utf8")) > 120:
            return self.suppress("payload limit")
        context = event.get("simulation", {})
        if not isinstance(context, dict) or context.get("learned_directed") is not True:
            return self.suppress("unknown outbound route")
        if context.get("resources_ok") is not True or context.get("queue_clear") is not True:
            return self.suppress("pressure or unknown resources")
        cost = (
            airtime_ms(context.get("radio"))
            if "radio" in context
            else context.get("estimated_local_ms")
        )
        busy = context.get("local_tx_pct")
        if type(cost) not in (int, float) or not math.isfinite(cost) or cost <= 0:
            return self.suppress("unknown airtime")
        if type(busy) not in (int, float) or not 0 <= busy < self.config.busy_tx_pct:
            return self.suppress("congestion or unknown load")
        now = self.clock()
        request = sha256((key + ":" + event["request_id"]).encode()).hexdigest()
        token = secrets.token_hex(16)
        with immediate(self.db):
            reason = self._reason(event, reply, now, cost, request)
            if reason:
                self.db.execute(
                    """INSERT INTO suppression_counts VALUES(?,1) ON CONFLICT(reason)
                    DO UPDATE SET n=n+1""",
                    (reason,),
                )
                return reason
            self.db.execute(
                "INSERT INTO delivery_transactions VALUES(?,?,?,?,?,?,?,?)",
                (
                    token,
                    request,
                    key,
                    now,
                    "SELECTED",
                    reply.held_id,
                    reply.next_offset,
                    cost,
                ),
            )
            if reply.held_id is not None:
                self.db.execute(
                    "UPDATE held_messages SET state='SELECTED' WHERE id=?",
                    (reply.held_id,),
                )
        with immediate(self.db):
            if self.killed():
                self.db.execute("DELETE FROM delivery_transactions WHERE token=?", (token,))
                if reply.held_id is not None:
                    self.db.execute(
                        "UPDATE held_messages SET state='HELD' WHERE id=? AND state='SELECTED'",
                        (reply.held_id,),
                    )
                return "kill switch"
            self.db.execute(
                "UPDATE delivery_transactions SET state='IN_FLIGHT' WHERE token=?",
                (token,),
            )
            if reply.held_id is not None:
                self.db.execute(
                    "UPDATE held_messages SET state='IN_FLIGHT' WHERE id=?",
                    (reply.held_id,),
                )
        # Callback installed before handoff. A synchronous ACK is valid.
        try:
            transport.simulate(token, reply.text, lambda received: self.settle(received, True))
        except OSError:
            self.settle(token, False)
        if transport.outcome == "timeout":
            self.settle(token, False)
        return self.db.execute(
            "SELECT state FROM delivery_transactions WHERE token=?", (token,)
        ).fetchone()[0]

    def prune(self):
        with self.db:
            self.db.execute("DELETE FROM live_help_seen WHERE created<=?", (self.clock() - 86400,))
            self.db.execute(
                """UPDATE delivery_transactions SET public_key='channel:expired'
                   WHERE created<=? AND public_key LIKE 'channel:%' AND public_key!='channel:expired'""",
                (self.clock() - max(600, self.config.cooldown_seconds),),
            )
            # Missing ACKs release the one in-flight slot without resending. A reply over
            # a long route gets the time the firmware itself would wait for its ACK.
            now = self.clock()
            for row in self.db.execute(
                "SELECT * FROM delivery_transactions WHERE state='IN_FLIGHT' AND created<=?",
                (now - ACK_WINDOW,),
            ).fetchall():
                if now >= row["created"] + self.ack_waits.get(row["token"], ACK_WINDOW):
                    self._settle(row, False)
            self.db.execute(
                "DELETE FROM delivery_transactions WHERE created<=? AND state NOT IN ('SELECTED','IN_FLIGHT')",
                (self.clock() - 86400,),
            )
