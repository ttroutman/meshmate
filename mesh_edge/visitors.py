"""Answering people the station has not approved ("visitors"). See LIVE_HELP.md.

The station answers one approved handset. This is the second, narrower path for everyone
else, and it is off unless the operator commissions a stage (`visitors` in mesh_edge/config.py):

  count   the station counts messages from other people. The worker keeps the daily number.
  shadow  each message arrives here, and the worker works out what it would reply and whether
          a limit would refuse it. Nothing is transmitted and nothing about the sender is
          written to disk: the shadow's own records live in memory.
  named   the listed keys are answered. Every other key stays in shadow.
  open    any contact is answered.

What a visitor can use: HELP and its topics, TOUR, PING, PATH, MESH, and the plain questions
the keyword table recognizes. A separately commissioned option allows personal WYWO
registration by DM and saving public mentions. CHAT ON starts a separate, in-memory
conversation for this radio when the station has AI enabled.

What bounds it, all in code:

- The approved handset comes first. A visitor's reply is offered to the radio only while
  the approved handset is waiting for nothing (mesh_edge/pilot.py). Each has its own
  reply limits. A reply with no route, to a radio six or more relays away, or with no
  receipt, is flooded, as a companion radio floods a DM. A reply flooded first to a radio
  that far away and left without a receipt is flooded once more, so a reply goes out twice
  at most. Flooded replies share a rolling limit across everyone.
- The limits (VISITOR_LIMITS in mesh_edge/config.py): per visitor in ten minutes and a day,
  all visitors together in ten minutes and a day, people answered for the first time in an
  hour and a day, welcomes started in an hour and a day. The last directed reply can give
  the wait time. Over a limit there is no extra transmission.
- The station leaves at least a quarter of the repeater's transmit allowance unused for an
  initial reply and half for follow-ups (deploy/live/directed_reply.py). A relayed DM
  can supply its own return path. A welcome's follow-ups are never flooded.
- One reply waits per visitor, and one is in flight per visitor. A reply that cannot go out
  yet is tried again for WAIT_SECONDS and then dropped.
- The stop switch, re-arming and a disconnect end everything that waits. `visitors pause`
  ends it without touching the approved handset.

What is stored, on disk, about a visitor who was answered:

- visitor_replies: when a reply was sent, its airtime, whether it was acknowledged. 24 hours.
- visitor_known: that this person was answered in the last 24 hours.
- visitor_welcomes: that this person had the welcome, and when. 30 days.

Each of the three names the person by a keyed hash of their public key, made with a secret
that never leaves this station (`visitor_ref_key` in settings). These tables contain no
keys or text. Consenting WYWO members also have a key, name, subscriptions and held
public mentions (community_wywo.py). LEAVE erases those, deletes the second and third and removes the
hash from the first, which keeps only its times so that the limit for all visitors holds.
It does so before anything else is asked about the message: paused, in shadow, late or over
a limit, the records go. For ten minutes the worker then remembers in memory, never on disk,
that this hash left and when it was last replied to, so that LEAVE does not reset a person's
ten-minute limit. Their daily limit and their welcome do start again: what those are counted
from is what LEAVE deletes. The limits for all visitors hold whatever one person does.
visitor_marks holds bare times, and visitor_counts holds daily numbers for the operator.
visitor_owner_rows holds the random tokens of the replies sent to the approved handset's paired
second radio, which keep them outside the limits for all visitors after LEAVE or unpairing too.
"""

import hmac
import http.client
import re
import secrets
import sqlite3
import time
from collections import OrderedDict
from hashlib import sha256
from typing import NamedTuple

import meshdiag_prompt as prompt

from . import features
from .chat import GuestChat, UNAVAILABLE, control_action
from .commands import is_privacy_command
from .community_wywo import PROMPT_SECONDS, CommunityWYWO, pairing_text
from .linkiq import correlate
from .linktest_facts import COMPACT_LIMIT, delivery
from .live_help import (
    ACK_WINDOW, BUSY, STRAINED, ack_received_in_time, ack_wait, fresh, mark_reply_flood,
    flood_fallback_id, flood_retry_id, reply_flood_allowed, quote_reason, release_reply_flood, send_reason,
    valid_tag,
)
from .storage import immediate
from .tour import GAP_SECONDS, TOUR_SECONDS, follow_up_id
from .wywo import pack, printable

# The station grants a visitor two follow-ups (deploy/live/pilot_requests.py holds the same
# number), so a visitor's message is answered with three transmissions at most.
VISITOR_FOLLOW_UPS = 2
# The companion's own acknowledgement of the visitor's message goes out first.
GRACE_SECONDS = 1.0
# How long a reply may wait for a clear radio, for transmit time to spare, or for the route
# back to become known, before it is dropped. A first message usually arrives flooded, and
# the two radios then exchange their paths. The station's opportunity lasts 90 s.
WAIT_SECONDS = 75
RETRY_SECONDS = 2
# Visitors with a reply waiting, and welcomes under way, at one time.
MAX_WAITING = 4
MAX_RUNS = 2
# Keep a digest for each command the station can admit within ten minutes.
MAX_INBOX_REQUESTS = 72
# A welcome can run for four minutes after the first reply. A delayed start also
# has to respect the station's follow-up grant, which runs from the inbound DM.
RUN_SECONDS = 240
WELCOME_DAYS = 30
COUNT_DAYS = 14
# The station's refusal when the reply would exceed its share of transmit time.
AIRTIME = "airtime budget"
NO_ROUTE = "unknown route"
# Two replies with the same text and the same second expect the same acknowledgement, whoever
# they go to. The station refuses the second before it spends anything, and the next second
# gives it another.
AMBIGUOUS = "packet or ACK ambiguity"
WAIT = "WAIT"
_ASK_MODEL = object()
_THINKING = object()
# The commands a visitor's welcome may follow. Any plain message may carry one too. The
# station plugin holds the same set (deploy/openhop/visitor_events.py). Tests keep them equal.
WELCOME_AFTER = frozenset(("HELP", "HELP PING", "HELP MESH", "MESH", "TOUR"))
# What a visitor may ask of the link-test bot by name. Any other of its commands needs approval.
OPEN_VERBS = frozenset(("LLM PING", "LLM PATH", "LLM ALIVE", "LLM HELP", "LLM ABOUT", "LLM ASK"))
# The keyword table's topics that are answered from the message itself or from the station.
OPEN_TOPICS = frozenset(("signal", "route", "station", "mesh"))

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS visitor_replies(
        token TEXT PRIMARY KEY, ref TEXT, request TEXT UNIQUE, created REAL NOT NULL, state TEXT NOT NULL,
        estimated_ms REAL NOT NULL, ack_tag INTEGER, kind TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS visitor_replies_created ON visitor_replies(created)",
    "CREATE TABLE IF NOT EXISTS visitor_known(ref TEXT PRIMARY KEY, seen REAL NOT NULL)",
    "CREATE TABLE IF NOT EXISTS visitor_welcomes(ref TEXT PRIMARY KEY, given REAL NOT NULL)",
    "CREATE TABLE IF NOT EXISTS visitor_marks(at REAL NOT NULL, name TEXT NOT NULL)",
    """CREATE TABLE IF NOT EXISTS visitor_counts(
        day TEXT NOT NULL, name TEXT NOT NULL, n INTEGER NOT NULL, PRIMARY KEY(day, name))""",
    # The transmissions sent under the limits of the approved handset's second radio
    # (Caps.owner), by token alone. They stay outside the limits for all visitors for as long
    # as they are kept, whatever happens to the pairing later.
    "CREATE TABLE IF NOT EXISTS visitor_owner_rows(token TEXT PRIMARY KEY)",
)


def purge(db, now):
    """No stage that answers anybody is commissioned: delete what was kept about visitors, and
    the secret their hashes were made with.

    Daily numbers name nobody and stay for COUNT_DAYS. The operator's pause stays too.
    """
    tables = {row[0] for row in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'visitor!_%' ESCAPE '!'")}
    with db:
        for table in ("visitor_replies", "visitor_owner_rows", "visitor_known", "visitor_welcomes", "visitor_marks"):
            if table in tables:
                db.execute(f"DELETE FROM {table}")
        if "visitor_counts" in tables:
            db.execute("DELETE FROM visitor_counts WHERE day<?",
                       (time.strftime("%Y-%m-%d", time.gmtime(now - COUNT_DAYS * 86400)),))
        db.execute("DELETE FROM settings WHERE key='visitor_ref_key'")


def scope(stage, keys):
    """What the worker asks of the station at connect: the stage, and for the named stage a
    digest of the listed keys with it, so that two ends with different lists agree on nothing.
    deploy/openhop/visitor_events.py holds the same function. Tests keep them equal."""
    if stage != "named":
        return stage
    return "named:" + sha256(",".join(sorted(keys)).encode("utf-8")).hexdigest()


def expire(db, now):
    """Expiry of what is kept about visitors while no desk runs, as in a passive mode."""
    with db:
        Ledger(db).prune(now)


def forget(db, key):
    """The operator's deletion of one person while no desk runs. True when the key could be one."""
    if not isinstance(key, str) or len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
        return False
    row = db.execute("SELECT value FROM settings WHERE key='visitor_ref_key'").fetchone()
    if row is not None:
        with db:
            Ledger(db).forget(hmac.digest(bytes.fromhex(row[0]), bytes.fromhex(key), "sha256").hex())
    return True


def request_digest(ref, request_id):
    return sha256((ref + ":" + request_id).encode("ascii")).hexdigest()


def _chat_control(event):
    if event["text"] == "HELP CHAT":
        return "HELP CHAT"
    if event["text"] == "LLM ASK" and control_action(event.get("question")):
        return event["question"]


class Caps(NamedTuple):
    """The limits one radio's replies are held to.

    A guest: its own messages answered in ten minutes and in a day, and every transmission
    inside the limits for all visitors. The radio the approved handset paired is that person's
    own second radio (owner): the approved handset's numbers, counted on its own, so that a
    drive test with it can neither be stopped by the guests' limits nor use them up. What is
    sent under these numbers is marked so (visitor_owner_rows) and stays out of the guests'
    count after the pairing ends.
    """
    per_10m: int
    per_day: int | None
    all_per_10m: int
    all_per_day: int
    owner: bool = False


def guest_caps(config):
    return Caps(config.visitor_limit("per_10m"), config.visitor_limit("per_day"),
                config.visitor_limit("all_per_10m"), config.visitor_limit("all_per_day"))


def owner_caps(config):
    return Caps(config.user_per_10m, None, config.global_per_10m, config.global_per_day, True)


class Ledger:
    """The records the limits are read from.

    There are two: one in the service's database for replies that were sent, and one in
    memory for the replies a shadow stage only worked out. No method commits. The caller does.
    """

    def __init__(self, db):
        self.db = db
        for statement in SCHEMA:
            db.execute(statement)

    def known(self, ref, now):
        return self.db.execute("SELECT 1 FROM visitor_known WHERE ref=? AND seen>?", (ref, now - 86400)).fetchone() is not None

    def see(self, ref, now):
        self.db.execute("INSERT INTO visitor_known VALUES(?,?) ON CONFLICT(ref) DO UPDATE SET seen=excluded.seen",
                        (ref, now))

    def marks(self, name, now, seconds):
        return self.db.execute("SELECT count(*) FROM visitor_marks WHERE name=? AND at>?",
                               (name, now - seconds)).fetchone()[0]

    def mark(self, name, now):
        self.db.execute("INSERT INTO visitor_marks VALUES(?,?)", (now, name))

    def welcomed(self, ref):
        row = self.db.execute("SELECT given FROM visitor_welcomes WHERE ref=?", (ref,)).fetchone()
        return row[0] if row else None

    def welcome(self, ref, now):
        self.db.execute("INSERT OR REPLACE INTO visitor_welcomes VALUES(?,?)", (ref, now))

    def pool(self, now):
        """Replies to all visitors: in ten minutes, in a day, their airtime in a day, the latest.

        What was sent under the owner's limits (visitor_owner_rows) is outside the two counts
        and inside the airtime.
        """
        return tuple(self.db.execute(
            """SELECT count(CASE WHEN r.created>? AND o.token IS NULL THEN 1 END),
                      count(CASE WHEN o.token IS NULL THEN 1 END),
                      coalesce(sum(r.estimated_ms),0), max(r.created)
               FROM visitor_replies r LEFT JOIN visitor_owner_rows o ON o.token=r.token
               WHERE r.created>?""", (now - 600, now - 86400)).fetchone())

    def sent(self, ref, now):
        """Every transmission to one radio, in ten minutes and in a day: replies, resends and the rest."""
        return tuple(self.db.execute(
            """SELECT count(CASE WHEN created>? THEN 1 END), count(*) FROM visitor_replies
               WHERE ref=? AND created>?""", (now - 600, ref, now - 86400)).fetchone())

    def own(self, ref, now):
        """Replies to one visitor: in ten minutes every answer and every time one was sent again
        (kinds 'reply' and 'resend'), in a day the answers alone. The welcome's messages are not
        counted here."""
        return tuple(self.db.execute(
            """SELECT count(CASE WHEN created>? THEN 1 END), count(CASE WHEN kind='reply' THEN 1 END)
               FROM visitor_replies WHERE ref=? AND kind IN ('reply','resend') AND created>?""",
            (now - 600, ref, now - 86400)).fetchone())

    def resent(self, ref, now):
        """Answers sent a second time to one visitor (kind 'resend') in ten minutes and in a day."""
        return tuple(self.db.execute(
            """SELECT count(CASE WHEN created>? THEN 1 END), count(*) FROM visitor_replies
               WHERE ref=? AND kind='resend' AND created>?""", (now - 600, ref, now - 86400)).fetchone())

    def in_flight(self, ref):
        return self.db.execute("SELECT 1 FROM visitor_replies WHERE ref=? AND state='IN_FLIGHT'",
                               (ref,)).fetchone() is not None

    def state(self, token):
        row = self.db.execute("SELECT state FROM visitor_replies WHERE token=?", (token,)).fetchone()
        return row[0] if row else None

    def record(self, token, ref, request, now, state, cost, tag, kind, owner=False):
        """owner: sent under the limits of the owner's second radio (Caps.owner)."""
        self.db.execute("INSERT INTO visitor_replies VALUES(?,?,?,?,?,?,?,?)",
                        (token, ref, request, now, state, cost, tag, kind))
        if owner:
            self.db.execute("INSERT OR IGNORE INTO visitor_owner_rows VALUES(?)", (token,))

    def recent(self, ref, now):
        """When this visitor was replied to in the last ten minutes, answers sent again included."""
        return [row[0] for row in self.db.execute(
            "SELECT created FROM visitor_replies WHERE ref=? AND kind IN ('reply','resend') AND created>?",
            (ref, now - 600))]

    def limit_wait(self, ref, kind, now, config, carried, request_until, caps=None):
        """Which window will reopen last if this directed packet goes out now?

        Count actual transmissions including this one, never queue reservations.
        In a rolling window the Nth newest transmission must expire for slot N
        to be free, even if the operator has just lowered a cap.
        caps: as in refusal.
        """
        caps = caps or guest_caps(config)
        rows = self.db.execute(
            """SELECT r.created, r.ref, r.kind, o.token IS NOT NULL
               FROM visitor_replies r LEFT JOIN visitor_owner_rows o ON o.token=r.token
               WHERE r.created>? ORDER BY r.created DESC""", (now - 86400,))
        shared, own, answered, sent = [now], [now], [now], [now]
        for stamp, who, row_kind, owners in rows:
            if not owners:
                shared.append(stamp)
            if who == ref:
                sent.append(stamp)
                if row_kind in ("reply", "resend"):
                    own.append(stamp)
                    if row_kind == "reply":
                        answered.append(stamp)
        # The owner's radio is counted on its own: every transmission to it, and no one else's.
        every = sent if caps.owner else shared
        windows = [(every, caps.all_per_10m, 600, "Reply" if caps.owner else "Shared reply"),
                   (every, caps.all_per_day, 86400, "Daily reply" if caps.owner else "Shared daily")]
        if kind == "reply":
            # LEAVE erases the daily history but carries ten-minute usage in memory.
            short = sorted(own + list(carried), reverse=True) if carried else own
            windows.extend(((short, caps.per_10m, 600, "Reply"), (answered, caps.per_day, 86400, "Daily reply")))
        until, reason = request_until, "Request"
        for times, cap, duration, name in windows:
            if cap is not None and len(times) >= cap and times[cap - 1] + duration >= until:
                until, reason = times[cap - 1] + duration, name
        if until > now:
            return reason, features.visitor_wait_seconds(until - now)

    def refusal(self, ref, kind, now, config, *, request=None, cost=0, approved_ms=0, planned=1, carried=0,
                caps=None):
        """Why one more reply may not be sent, or None.

        planned: how many transmissions it stands for, with those already promised to others.
        carried: replies to this visitor in the last ten minutes that a LEAVE took off the disk.
        caps: this radio's limits (Caps). A guest's when none are given.
        A radio's ten-minute limit counts every answer and every time one is sent again (kind
        'resend'), so a radio whose receipts never come back takes no more of what all
        visitors share than before. Its daily limit counts the answers alone, so that a weak
        way back does not halve a day's answers. A guest gets at most half as many resends
        in a day as its daily limit allows.
        """
        caps = caps or guest_caps(config)
        if request is not None and self.db.execute(
                "SELECT 1 FROM visitor_replies WHERE request=?", (request,)).fetchone():
            return "duplicate request"
        short, day, spent, last = self.pool(now)
        if last is not None and now < last:
            return "clock rollback"
        if kind in ("reply", "resend") and ref is not None:
            own_short, own_day = self.own(ref, now)
            if own_short + carried >= caps.per_10m or (
                    kind == "reply" and caps.per_day is not None and own_day >= caps.per_day):
                return "visitor limit"
        if kind == "resend" and ref is not None and not caps.owner and caps.per_day is not None:
            if self.resent(ref, now)[1] >= max(1, caps.per_day // 2):
                return "visitor limit"
        if caps.owner and ref is not None:
            short, day = self.sent(ref, now)
            if short + 1 > caps.all_per_10m or day + 1 > caps.all_per_day:
                return "owner limit"
        elif short + planned > caps.all_per_10m or day + planned > caps.all_per_day:
            return "all visitors limit"
        if approved_ms + spent + cost > config.airtime_budget_ms:
            return AIRTIME

    def forget(self, ref):
        self.db.execute("DELETE FROM visitor_known WHERE ref=?", (ref,))
        self.db.execute("DELETE FROM visitor_welcomes WHERE ref=?", (ref,))
        # The times stay, without the person, until the day's limit for all visitors has passed.
        self.db.execute("UPDATE visitor_replies SET ref=NULL, request=NULL WHERE ref=?", (ref,))

    def prune(self, now):
        self.db.execute("DELETE FROM visitor_replies WHERE created<=? AND state!='IN_FLIGHT'", (now - 86400,))
        self.db.execute("DELETE FROM visitor_owner_rows WHERE token NOT IN (SELECT token FROM visitor_replies)")
        self.db.execute("DELETE FROM visitor_known WHERE seen<=?", (now - 86400,))
        self.db.execute("DELETE FROM visitor_welcomes WHERE given<=?", (now - WELCOME_DAYS * 86400,))
        self.db.execute("DELETE FROM visitor_marks WHERE at<=?", (now - 86400,))


class VisitorDesk:
    """Decides and hands over the replies to visitors. Runs on the session thread, like the governor."""

    def __init__(self, governor, transport, companion_key, *, linktest=None, context=None, mesh_summary=None,
                 reference=None, visitor_wywo=None, chat=None):
        # linktest: a LinkTest of the visitors' own (mesh_edge/linktest.py), so that their hint
        # and pointer rations never touch the approved handset's. context(ts) gives the station
        # facts a reading is set against. mesh_summary() gives the MESH line. reference() gives
        # the commissioned SNR reference. None of them reads anything kept about a person.
        self.governor, self.transport, self.companion_key = governor, transport, companion_key
        self.db, self.clock = governor.db, governor.clock
        self.linktest, self.context, self.mesh_summary, self.reference = linktest, context, mesh_summary, reference
        self.chat = GuestChat(chat) if chat is not None else None
        self.jobs = OrderedDict()       # visitor key -> the one reply waiting for them
        self.fallbacks = {}                # confirmed first handoffs that one flood may follow
        self.runs = OrderedDict()       # visitor key -> their welcome under way
        if visitor_wywo is None:
            visitor_wywo = self.config.visitor_wywo
        self.community = CommunityWYWO(governor.commands.wywo) if visitor_wywo else None
        self.watch_revision = 0
        self.inbox_requests = OrderedDict()
        self.receipts = {}             # token -> (key, WYWO reply), only until ACK or timeout
        self.waits = {}                 # token -> seconds to wait for that reply's acknowledgement
        # keyed hash -> a LEAVE of the last ten minutes: when it came, when it was confirmed, and
        # when that person was replied to in the ten minutes before. In memory only.
        self.left = OrderedDict()
        self.tallies = {}
        self.maintained = None
        self.last = None
        self.ledger = Ledger(self.db)
        memory = sqlite3.connect(":memory:")
        memory.row_factory = sqlite3.Row
        self.shadow = Ledger(memory)
        with immediate(self.db):
            self.db.execute("INSERT OR IGNORE INTO settings VALUES('visitor_ref_key',?)", (secrets.token_hex(32),))
            self._ref_key = bytes.fromhex(self.db.execute(
                "SELECT value FROM settings WHERE key='visitor_ref_key'").fetchone()[0])
            # A restart settles every reply in flight as unconfirmed.
            self.db.execute("UPDATE visitor_replies SET state='UNKNOWN_DELIVERY' WHERE state='IN_FLIGHT'")
            self.paused = self.db.execute(
                "SELECT 1 FROM settings WHERE key='visitors_paused' AND value='true'").fetchone() is not None

    @property
    def config(self):
        return self.governor.config

    def _ref(self, key):
        """The name a visitor has in the tables: a keyed hash, useless off this station."""
        return hmac.digest(self._ref_key, bytes.fromhex(key), "sha256").hex()

    def wywo_ready(self):
        return self.community is not None and getattr(self.transport, "visitor_wywo_negotiated", False) is True

    def watches(self):
        if self.paused or not self.wywo_ready() or not self.config.wywo:
            return {}
        return self.community.watches()

    def pair_command(self, event):
        """Only a verified DM from the approved key can issue or cancel an invite."""
        owner = event.get("public_key")
        command = pairing_text(event.get("question"))
        now = self.clock()
        if (not self.wywo_ready() or not self.config.visitor_wywo or event.get("verified") is not True
                or event.get("type") != "linktest_live" or event.get("via") != "dm" or event.get("shadow")
                or event.get("text") != "LLM ASK" or command not in ("WYWO PAIR", "WYWO UNPAIR")
                or owner not in self.config.users or event.get("recipient_key") != self.companion_key
                or not fresh(event.get("received_at"), now, 30)
                or self._repeat_inbox_request(dict(event, text="WYWO PAIR"))):
            return None
        if command == "WYWO PAIR" and (self.paused or not self.config.wywo or self.config.hold_policy == "DISABLED"):
            return "WYWO pairing is unavailable."
        self.watch_revision += 1
        return self.community.pair_command(owner, command, now)

    def _paired(self):
        if self.paused or not self.wywo_ready():
            return None
        pair = self.community.paired()
        if pair and self.transport.answers_visitor(pair[2]):
            return pair

    def _owner_radio(self):
        """The approved handset's paired second radio, or None. It is still answered as a visitor."""
        key = self.community.partner() if self.community is not None else None
        return key if key and self.transport.answers_visitor(key) else None

    def _caps(self, key):
        """The limits this radio's replies are held to (Caps)."""
        return owner_caps(self.config) if key is not None and key == self._owner_radio() else guest_caps(self.config)

    def _apart(self):
        """The owner's second radio as the tables name it, or None."""
        key = self._owner_radio()
        return self._ref(key) if key else None

    def paired_channels(self):
        pair = self._paired()
        return self.community.wywo.active_watches(pair[2]) if pair else ()

    def collect_paired(self, event):
        pair = self._paired()
        if not pair:
            return "collection disabled"
        with immediate(self.db):
            result = self.community.collect_paired(event, self.clock(), pair)
        if result == "held":
            self._count("mentions_held")
        return result

    def collect(self, event):
        if (self.paused or not self.wywo_ready() or not self.config.wywo
                or not self.transport.answers_visitor(event.get("visitor_key"))):
            return "collection disabled"
        with immediate(self.db):
            result = self.community.collect(event, self.clock())
        if result == "held":
            self._count("mentions_held")
        return result

    def revoke_wywo(self, key):
        """Cancel pending consent and replies, including anything already awaiting an ACK."""
        if self.community is None:
            return
        self.community.leave(key)
        self.watch_revision += 1
        if self.jobs.get(key, {}).get("wywo"):
            self.jobs.pop(key)
        for token, (recipient, _) in list(self.receipts.items()):
            if recipient == key:
                del self.receipts[token]

    # ------------------------------------------------------------------ the operator's numbers

    def _count(self, name, n=1):
        self.tallies[name] = self.tallies.get(name, 0) + n

    def _note(self, name, shadow=False):
        self._count(("would_" if shadow else "") + name)
        self.last = name
        return name

    def _refused(self, reason, shadow=False):
        self._count(("would_refuse:" if shadow else "refused:") + reason)
        self.last = reason
        return reason

    def flush(self):
        """Write the counts gathered since the last call: daily numbers, nothing about anyone."""
        if not self.tallies:
            return
        tallies, self.tallies = self.tallies, {}
        day = time.strftime("%Y-%m-%d", time.gmtime(self.clock()))
        with self.db:
            self.db.executemany(
                """INSERT INTO visitor_counts VALUES(?,?,?)
                   ON CONFLICT(day,name) DO UPDATE SET n=n+excluded.n""",
                [(day, name, n) for name, n in tallies.items()])

    def count(self, frame):
        """The station's own numbers: messages from other people seen, passed on and held back."""
        for name, label in (("seen", "seen"), ("passed", "passed"), ("limited", "station_limited"),
                            ("repeats", "repeats")):
            if frame.get(name):
                self._count(label, frame[name])
        self.flush()

    def _repeat_inbox_request(self, event):
        # A second copy can arrive after the native packet cache has expired.
        # Some commands change storage even if no reply can be sent. Remember
        # the digest independently of the RF ledger, including after LEAVE.
        if event.get("shadow"):
            return False
        command = event["text"]
        changes_inbox = self.community and (command == "LEAVE" or self.community.handles(command))
        changes_chat = self.chat and (command == "LEAVE" or _chat_control(event) or
                                      (command == "LLM ASK" and self.chat.on(self._ref(event["public_key"]))))
        if not (changes_inbox or changes_chat):
            return False
        now = self.clock()
        self._expire_requests(now)
        digest = request_digest(self._ref(event["public_key"]), event["request_id"])
        if digest in self.inbox_requests:
            return True
        if len(self.inbox_requests) >= MAX_INBOX_REQUESTS:
            self.inbox_requests.popitem(last=False)
        self.inbox_requests[digest] = now
        return False

    def _expire_requests(self, now):
        while self.inbox_requests and next(iter(self.inbox_requests.values())) <= now - 600:
            self.inbox_requests.popitem(last=False)

    def stale(self, event=None):
        """A message the main loop reached too late to answer. A LEAVE among them still deletes."""
        try:
            if event is not None and self._repeat_inbox_request(event):
                return self._refused("duplicate request")
            if event is not None and event.get("text") == "LEAVE":
                self._forget(event["public_key"], self._ref(event["public_key"]), self.clock())
            elif event and self.chat and not event.get("shadow") and control_action(_chat_control(event)) == "off":
                self._stop_chat(event["public_key"])
            elif (event is not None and self.community is not None and is_privacy_command(event.get("text"))
                  and self.community.handles(event["text"])):
                self.community.handle(event, self.clock())
                self.watch_revision += 1
            self._count("refused:stale before handling")
        finally:
            self.flush()

    # ------------------------------------------------------------------ a message arrives

    def offer(self, event):
        """Decide what a visitor's message gets. The transport has checked the frame."""
        try:
            if event.get("text") == "LLM ASK" and not event.get("shadow") and self.wywo_ready():
                pairing = pairing_text(event.get("question"))
                if pairing is not None:
                    # Invitation claims never start an automatic welcome sequence.
                    event = dict(event, text="WYWO PAIR", pair_code=pairing.removeprefix("WYWO PAIR "))
                    event.pop("question", None)
                    event.pop("follow_ups", None)
            if self._repeat_inbox_request(event):
                return self._refused("duplicate request")
            return self._offer(event)
        finally:
            self.flush()

    def _offer(self, event):
        config, now = self.config, self.clock()
        key, command = event["public_key"], event["text"]
        shadow = event.get("shadow") is True
        ref = self._ref(key)
        control = _chat_control(event)
        if not shadow and control_action(control) == "off" and self.chat:
            # As with LEAVE, stopping does not depend on room for a reply.
            self._stop_chat(key)
        personal = (not shadow and self.wywo_ready() and self.transport.answers_visitor(key)
                    and self.community.handles(command))
        reply = None
        if personal:
            self.watch_revision += 1
        if personal and is_privacy_command(command):
            # Erasing data or stopping a watch never depends on spare airtime.
            reply = self.community.handle(event, now)
        if command == "LEAVE":
            # Before anything else is asked. Paused, in shadow, late or over a limit: what is
            # kept about this person goes now. Only the confirmation depends on the rest.
            self._forget(key, ref, now)
        if self.paused:
            return self._note("paused")
        if self.linktest is None:
            return self._note("off")
        if not fresh(event.get("received_at"), now, 30):
            return self._refused("stale request", shadow)
        ledger = self.shadow if shadow else self.ledger
        self._sweep(now)
        if not shadow:
            # Anything new from a person takes the place of what waited for them and ends
            # their welcome. The station has withdrawn the welcome's opportunities already.
            self.fallbacks.pop(key, None)
            if self._drop_job(key):
                self._count("refused:superseded by a newer message")
            self._end_run(key)
        if command == "LEAVE":
            return self._leave(event, key, ref, shadow, now)
        chat_dm = (not shadow and (control or command == "LLM ASK") and self.chat is not None
                   and event.get("verified") is True and event.get("recipient_key") == self.companion_key
                   and self.transport.answers_visitor(key))
        chatting = bool(chat_dm and self.chat.on(ref))
        tour = command == "TOUR"
        welcome = not (control or chatting) and self._welcome_due(event, ref, ledger, now, tour, shadow)
        # Defer opt-in, new watches and reading mail until the request has
        # passed the visitor budgets, duplicate filter and operator switch.
        if control:
            # CHAT ON is applied only after checking the original request, quotas and arm switch.
            text = UNAVAILABLE
        else:
            text = None if personal else self._compose(event, ref, welcome=welcome, chatting=chatting)
        if welcome and text:
            # The welcome that follows says where the help is. No pointer to it on this reply.
            text = text.removesuffix(prompt.DM_HINT)
        pages = []
        if tour:
            text = features.visitor_intro(config) if welcome else features.visitor_overview(config)
            pages = features.visitor_pages(config) if welcome else []
        elif welcome and (text is None or prompt.is_pointer(text)):
            # A first message that would get no answer, or only the pointer, gets the introduction.
            text, pages = features.visitor_intro(config), features.visitor_pages(config)
        elif welcome:
            pages = features.visitor_pages(config, welcome=True)
        request_until = event["received_at"] + event.get("request_retry_after", 0)
        if not personal and not text and request_until <= now:
            return self._note("no_reply", shadow)
        if not personal and text and text is not _ASK_MODEL and not printable(text, 150):
            return self._refused("payload limit", shadow)
        request = request_digest(ref, event["request_id"])
        reason = ledger.refusal(ref, "reply", now, config, request=request, approved_ms=self._approved_ms(now),
                                planned=1 + (0 if shadow else self._promised(self._owner_radio())),
                                carried=0 if shadow else self._carried(ref, now),
                                caps=None if shadow else self._caps(key))
        if reason:
            return self._refused(reason, shadow)
        new = not ledger.known(ref, now)
        if new and (ledger.marks("new", now, 3600) >= config.visitor_limit("new_per_hour")
                    or ledger.marks("new", now, 86400) >= config.visitor_limit("new_per_day")):
            return self._refused("new people limit", shadow)
        if shadow:
            with ledger.db:
                if new:
                    ledger.mark("new", now)
                ledger.see(ref, now)
                ledger.record(secrets.token_hex(16), ref, request, now, "SHADOW", 0, None, "reply")
                if pages:
                    ledger.mark("welcome", now)
                    ledger.welcome(ref, now)
                    for _ in pages:
                        ledger.record(secrets.token_hex(16), ref, None, now, "SHADOW", 0, None, "welcome")
            self._admitted(ref, text)
            self._count("would_answer")
            if pages:
                self._count("would_welcome")
            self.last = "SHADOW"
            return "SHADOW"
        if not self.governor.help_armed(self.companion_key):
            return self._refused("kill switch")
        if len(self.jobs) >= MAX_WAITING:
            return self._refused("visitor queue full")
        if control and chat_dm:
            text = self.chat.control(ref, control)
        elif personal:
            if reply is None:
                reply = self.community.handle(event, now)
            if reply is None:
                return self._note("no_reply")
            text = reply.text
            if not printable(text, 150):
                return self._refused("payload limit")
        with self.db:
            if new:
                ledger.mark("new", now)
            ledger.see(ref, now)
        self.jobs[key] = dict(key=key, ref=ref, request_id=event["request_id"], received_at=event["received_at"],
                              text=text, kind="reply", pages=pages, anonymous=False, wywo=reply,
                              request_until=request_until,
                              recover=True,
                              due=max(now, event["received_at"] + GRACE_SECONDS),
                              generation=self.governor.tx_generation)
        if text is _ASK_MODEL:
            self.jobs[key]["question"] = event["question"]
        if control:
            self.jobs[key]["chat_control"] = True
        self.last = "QUEUED"
        return "QUEUED"

    def _drop_job(self, key):
        job = self.jobs.pop(key, None)
        if job and "inference" in job:
            job["inference"][0].cancel()
        return job

    def _stop_chat(self, key):
        self.chat.forget(self._ref(key))
        job = self.jobs.get(key, {})
        if "question" in job or job.get("chat_control"):
            self._drop_job(key)

    def stop_chats(self):
        """Switching off local AI ends guest opt-ins and withdraws their queued chat replies."""
        if self.chat:
            self.chat.clear()
            for key in list(self.jobs):
                self._stop_chat(key)

    def _forget(self, key, ref, now):
        """Delete what is kept about one person, and drop what waits for them.

        On disk and in the shadow's memory alike, so that a LEAVE is honoured whichever stage
        the person was answered in. What stays is in memory for ten minutes: that this hash
        left, and when it was replied to in the ten minutes before, so that the ten-minute
        limit holds across a LEAVE.
        """
        while self.left and next(iter(self.left.values()))["at"] <= now - 600:
            self.left.popitem(last=False)
        entry = self.left.pop(ref, None)
        times = self.ledger.recent(ref, now) + (entry["replies"] if entry else [])
        with immediate(self.db):
            self.ledger.forget(ref)
            self.revoke_wywo(key)
        with self.shadow.db:
            self.shadow.forget(ref)
        self.fallbacks.pop(key, None)
        if self.chat:
            self.chat.forget(ref)
        if self._drop_job(key):
            self._count("refused:superseded by a newer message")
        self._end_run(key)
        if self.linktest is not None:
            self.linktest.router._known.discard("dm:" + ref)
        if entry is not None or len(self.left) < 64:
            self.left[ref] = dict(at=now, confirmed=entry["confirmed"] if entry else None,
                                  replies=[at for at in times if at > now - 600])
        self._count("forgotten")

    def forget(self, key):
        """The operator's deletion of one person by their key. True when the key could be one."""
        if not isinstance(key, str) or len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
            return False
        try:
            self._forget(key, self._ref(key), self.clock())
        finally:
            self.flush()
        return True

    def _carried(self, ref, now):
        """Replies to this person in the last ten minutes that a LEAVE took off the disk."""
        entry = self.left.get(ref)
        return sum(1 for at in entry["replies"] if at > now - 600) if entry else 0

    def _promised(self, owner=None):
        """Transmissions the limit for all visitors must still carry: replies that wait and
        the messages of welcomes not yet finished. A new reply is planned with these, so
        that a welcome once begun is not cut short by that limit. owner: the owner's second
        radio, whose transmissions that limit does not carry."""
        return (sum(1 + len(job["pages"]) for key, job in self.jobs.items() if owner is None or key != owner)
                + sum(len(run["pages"]) - run["sent"] for key, run in self.runs.items()
                      if owner is None or key != owner))

    def _leave(self, event, key, ref, shadow, now):
        """The line that confirms a LEAVE. The deletion itself is done (_forget) and depends on none of this."""
        if shadow:
            return self._note("answer", shadow)
        entry = self.left.get(ref)
        if entry is None:
            return self._refused("visitor queue full")
        if entry["confirmed"] is not None and entry["confirmed"] > now - 600:
            # Confirmed a moment ago. A repeated LEAVE deletes again and is not confirmed again.
            return self._note("no_reply")
        reason = self.ledger.refusal(None, "leave", now, self.config, approved_ms=self._approved_ms(now),
                                     planned=1 + self._promised(self._owner_radio()))
        if reason:
            return self._refused(reason)
        if not self.governor.help_armed(self.companion_key):
            return self._refused("kill switch")
        if len(self.jobs) >= MAX_WAITING:
            return self._refused("visitor queue full")
        entry["confirmed"] = now
        # The confirmation is recorded without the person: a time and its airtime.
        self.jobs[key] = dict(key=key, ref=ref, request_id=event["request_id"], received_at=event["received_at"],
                              text=features.VISITOR_LEFT, kind="leave", pages=[], anonymous=True, recover=True,
                              request_until=event["received_at"] + event.get("request_retry_after", 0),
                              due=max(now, event["received_at"] + GRACE_SECONDS),
                              generation=self.governor.tx_generation)
        self.last = "QUEUED"
        return "QUEUED"

    def _welcome_due(self, event, ref, ledger, now, tour, shadow):
        """Whether this message is followed by the visitor's welcome, or TOUR by its two messages."""
        config, command = self.config, event["text"]
        if not (command in WELCOME_AFTER or command.startswith("LLM ")) or not features.visitor_pages(config):
            return False
        # A welcome counts against the caps from its first message (_advance). One that waits
        # behind its answer, or has sent no message yet, is counted as about to, so that
        # several people writing in the same second cannot start more than the caps allow.
        # One that its own person stops before the first message costs the station nothing.
        waiting = 0 if shadow else sum(1 for job in self.jobs.values() if job["pages"])
        pending = waiting + (0 if shadow else sum(1 for run in self.runs.values() if not run["marked"]))
        if not shadow and (event.get("follow_ups") != VISITOR_FOLLOW_UPS or len(self.runs) + waiting >= MAX_RUNS):
            # The station grants the follow-ups. Without them there is nothing to send with.
            return False
        given = ledger.welcomed(ref)
        if given is not None and now - given < (86400 if tour else WELCOME_DAYS * 86400):
            return False
        if (ledger.marks("welcome", now, 3600) + pending >= config.visitor_limit("welcomes_per_hour")
                or ledger.marks("welcome", now, 86400) + pending >= config.visitor_limit("welcomes_per_day")):
            return False
        # Room for the answer and the welcome together, beside what is already promised to
        # others, so that a welcome is never cut short by the limit for all visitors.
        return ledger.refusal(None, "welcome", now, config, approved_ms=self._approved_ms(now),
                              planned=1 + features.VISITOR_PAGES + (
                                  0 if shadow else self._promised(self._owner_radio()))) is None

    def _approved_ms(self, now):
        """Airtime of the replies to the approved handset in the last day. Visitors come after it."""
        return self.db.execute("SELECT coalesce(sum(estimated_ms),0) FROM delivery_transactions WHERE created>?",
                               (now - 86400,)).fetchone()[0]

    # ------------------------------------------------------------------ what to say

    def _compose(self, event, ref, *, welcome, chatting=False):
        """The reply to a visitor's message, or None when there is nothing to say. Stores nothing.

        The formatter knows the person by the keyed hash, as the tables do, so the worker
        holds a visitor's key only while a reply to it waits.
        """
        config, command = self.config, event["text"]
        if command in ("HELP", "LLM HELP"):
            return features.visitor_help(config, tour=config.visitor_limit("welcomes_per_hour") > 0
                                         and config.visitor_limit("welcomes_per_day") > 0)
        if command == "HELP PING":
            return features.VISITOR_HELP_PING
        if command == "HELP MESH" and config.meshdiag:
            return features.HELP_MESH
        if command in ("MESH", "HELP MESH"):
            if config.meshdiag and self.mesh_summary:
                return pack(self.mesh_summary())
            return "MESH (network report) is switched off on this station. HELP lists what is on."
        if command == "LLM ALIVE":
            return features.visitor_alive(config)
        if command not in OPEN_VERBS:
            return features.visitor_approval(config)
        identity = "dm:" + ref
        router = self.linktest.router
        if command != "LLM ASK":
            return self._preview(event, ref, command)
        question = event.get("question")
        if not isinstance(question, str) or prompt.small_talk(question):
            return None
        if question.casefold().strip(" ?!.,:") in ("hi", "high"):
            return features.visitor_greeting(welcome=welcome)
        # Pairing codes, including one pasted on its own, never enter a model prompt.
        if pairing_text(question) is not None or re.fullmatch(r"[a-fA-F0-9]{12}", question.strip()):
            return ("Send WYWO PAIR followed by the code on your second radio."
                    if self.wywo_ready() else features.visitor_approval(config))
        explained = prompt.explain(question)
        if explained == prompt.DM_HELP:
            return features.VISITOR_HELP_PING
        placed = None if explained else prompt.topic(question)
        if chatting and placed and not prompt.pointed(question):
            placed = None
        if explained or placed in OPEN_TOPICS:
            answers = {}
            if placed == "mesh" and config.meshdiag and self.mesh_summary:
                answers = {"mesh": pack(self.mesh_summary())}
            text = self._preview(event, ref, "LLM ASK", dm_question=question, answers=answers)
            if text and not prompt.is_pointer(text):
                return text
        elif placed == "messages" and self.wywo_ready() and config.wywo and not event.get("shadow"):
            # No private count or contents in a conversational answer. Only ? and M read mail.
            return features.visitor_describe(question, config, placed)[1] or (
                "Send ? to read your saved mentions. Send REG to sign up first.")
        elif placed in ("advice", "history", "messages"):
            return features.visitor_approval(config)
        _, text = features.visitor_describe(question, config, placed)
        if text:
            return text
        if chatting:
            return _ASK_MODEL
        # Without an active chat, give one pointer in ten minutes.
        return features.visitor_pointer(config) if router.fallback(identity, commit=False) else None

    def _preview(self, event, ref, text, **more):
        """A measured answer, built from the reception of this very message."""
        obs = correlate(event)
        if obs is None:
            return None
        context = dict(self.context(event["received_at"])) if self.context else {}
        if self.reference:
            context["snr_reference"] = self.reference()
        # How long the reading may be follows how replies to this radio fared (linktest_facts.py).
        result = self.linktest.preview(text, via="dm", sender="visitor", public_key=ref, observation=obs,
                                       context=context, live=True, commit=False, limit_bytes=150,
                                       delivery=delivery(self.db, "visitor_replies", "ref", ref, self.clock()),
                                       **more)
        return result.text if result.action == "preview" and result.text else None

    def _admitted(self, ref, text):
        """A reply was handed over, or would have been. Count it against the visitor's own rations."""
        router, identity = self.linktest.router, "dm:" + ref
        if prompt.is_pointer(text):
            router.fallback(identity)
        router.with_hint(identity, router.help, 150)

    # ------------------------------------------------------------------ handing over

    def busy(self):
        return bool(self.jobs or self.runs or self.fallbacks)

    def step(self):
        """Hand over at most one reply that is due. Called while the approved handset waits for nothing."""
        try:
            return self._step()
        finally:
            self.flush()

    def _step(self):
        now = self.clock()
        self._maintain(now)
        self._sweep(now)
        for key in list(self.jobs):
            job = self.jobs[key]
            if now < job["due"]:
                continue
            decision = self._attempt(job, now)
            if decision is _THINKING:
                # A pending model call cannot hold up another radio's ordinary reply.
                continue
            if decision == WAIT:
                job["due"] = now + RETRY_SECONDS
                self.jobs.move_to_end(key)
            else:
                self._drop_job(key)
            self.last = decision
            return decision
        # Give fresh requests priority. Receipts and newer requests have
        # already cancelled their own pending fallbacks.
        for key, ping in list(self.fallbacks.items()):
            if now < ping["due"]:
                continue
            if self.ledger.state(ping["token"]) != "UNKNOWN_DELIVERY":
                self.fallbacks.pop(key)
                continue
            self._end_run(key)
            decision = self._attempt(ping, now)
            if decision == WAIT:
                ping["due"] = now + RETRY_SECONDS
            else:
                self.fallbacks.pop(key)
            self.last = decision
            return decision
        for key in list(self.runs):
            decision = self._advance(key, self.runs[key], now)
            if decision is not None:
                self.last = decision
                return decision
        return None

    def _chat_reply(self, job, now):
        """Poll a single model job without blocking radio receipts or repeating inference on a retry."""
        ref = job["ref"]
        if not self.chat.on(ref):
            return None
        if "inference" not in job:
            question = job["question"]
            result = self.chat.answer(ref, question, about_bot=prompt.steering(question))
            if not isinstance(result, tuple):
                return result
            future, finish = result
            job["inference"] = future, finish, now + finish.patience
        future, finish, deadline = job["inference"]
        raw = None
        if now < deadline:
            if not future.done():
                return _THINKING
            try:
                raw = future.result()
            except Exception:
                pass  # The chat formatter supplies the fixed timeout message.
        else:
            future.cancel()
        del job["inference"]
        return finish(raw)

    def _attempt(self, job, now):
        if job["generation"] != self.governor.tx_generation:
            # Stopped or re-armed while it waited. Arming again does not revive it.
            return self._refused("kill switch")
        if not job["received_at"] - 5 <= now <= job["received_at"] + WAIT_SECONDS:
            return self._refused(job.get("cause") or "expired before reply")
        reply = job.get("wywo")
        if reply and (not self.wywo_ready() or not self.community.valid(job["key"], reply, now)):
            return self._refused("WYWO reply expired")
        decision, token = self._send(job["key"], None if job["anonymous"] else job["ref"], job["request_id"],
                                     job["text"], job["kind"], now, job)
        if (decision == WAIT and job.get("recover") and job.get("cause") == NO_ROUTE
                and reply_flood_allowed(self.db, now)):
            # The station holds no route to this person. Offer the same reply as a flood, as a
            # companion sends a DM it has no route for. The station refuses it until the PATH
            # exchange has had its time, and from then on only while there is still no route.
            job["flood_fallback"] = True
            try:
                decision, token = self._send(job["key"], None if job["anonymous"] else job["ref"],
                                             flood_fallback_id(job["request_id"]), job["text"], job["kind"],
                                             self.clock(), job)
            finally:
                job["flood_fallback"] = False
        if decision == "IN_FLIGHT" and "token" in job:
            # The same reply again. Only its receipt is new.
            if reply and (reply.consent or reply.held_id is not None):
                self.receipts[token] = (job["key"], reply)
        elif decision == "IN_FLIGHT":
            if job.get("deferred_consent"):
                self.community.pending.pop(job["key"], None)
            elif reply and (reply.consent or reply.held_id is not None):
                self.receipts[token] = (job["key"], reply)
            if job["text"]:
                self._admitted(job["ref"], job["text"])
            if job["pages"]:
                deadline = min(now + RUN_SECONDS, job["received_at"] + TOUR_SECONDS)
                self.runs[job["key"]] = dict(ref=job["ref"], origin=job["request_id"], pages=list(job["pages"]),
                                             sent=0, waiting=token, due=None, started=now, deadline=deadline, marked=False,
                                             generation=job["generation"])
                self._count("welcomes")
        return decision

    @staticmethod
    def _resend_job(job, due, text, stamp, retry=False):
        """The reply just handed off, to be flooded with the same words and timestamp if no receipt comes.

        retry: what was handed off was a flood, sent in place of the directed reply. This is
        the one more flood that may follow it.
        """
        resend = {k: v for k, v in job.items() if k not in ("inference", "question", "deferred_consent")}
        ident = (flood_retry_id if retry else flood_fallback_id)(job["request_id"])
        resend.update(request_id=ident, due=due, text=text, stamp=stamp, pages=[],
                      recover=False, flood_fallback=True, cause=None)
        return resend

    def _with_limit_notice(self, ref, kind, now, holder, text, caps=None):
        """Recompute before each quote. Never clip mail or a consent question."""
        carried = self.left.get(ref, {}).get("replies", ())
        wait = self.ledger.limit_wait(ref, kind, now, self.config, carried, holder.get("request_until", 0), caps)
        holder["deferred_consent"] = False
        if not wait:
            return text
        if not text:
            return features.visitor_limit_notice(*wait)
        text = text.removesuffix(prompt.DM_HINT)
        notice = features.visitor_limit_notice(*wait, room=149 - len(text.encode()))
        reply = holder.get("wywo")
        if reply and reply.consent:
            # An ACK for a notice must never enable YES. Pairing codes are single-use.
            question = self.community.pending[holder["key"]]
            if not notice or now + wait[1] >= question.created + PROMPT_SECONDS:
                holder["deferred_consent"] = True
                resume = "Ask for a new pairing code." if question.owner else "Then send REG again."
                return f"{features.visitor_limit_notice(*wait)} {resume}"
        if not (reply and (reply.consent or reply.held_id is not None)) and delivery(
                self.db, "visitor_replies", "ref", ref, now) == "missed":
            # A reply to this radio went unconfirmed in the last ten minutes, and its link-test
            # replies are kept short (LINKTEST.md). The warning goes only within that length: a
            # reply it makes long again is lost on the same hop, reading and warning together.
            # A signup question or an inbox page keeps its wait: without it, a YES or M sent
            # at once would meet the limit with no word back.
            short = features.visitor_limit_notice(*wait, room=COMPACT_LIMIT - 1 - len(text.encode()))
            return f"{text} {short}" if short else text
        if not notice:
            # Inbox pages fit 120 bytes. Long link reports can lose optional detail.
            notice = features.visitor_limit_notice(*wait, room=29)
            text = pack(text, 149 - len(notice))
        return f"{text} {notice}"

    def _send(self, key, ref, request_id, text, kind, now, holder):
        """One reply through the limits, the station's quote and the ledger. Returns (decision, token)."""
        governor, transport, config, db = self.governor, self.transport, self.config, self.db
        if not governor.help_armed(self.companion_key):
            return self._refused("kill switch"), None
        if not transport.answers_visitor(key):
            return self._refused("disconnected before reply"), None
        if ref is not None and self.ledger.in_flight(ref):
            # One unacknowledged reply per person. Another visitor's is not held up by it.
            holder["cause"] = "delivery pending"
            return WAIT, None
        request = request_digest(ref, request_id) if ref is not None else None
        approved = self._approved_ms(now)
        carried = self._carried(ref, now) if ref is not None else 0
        caps = self._caps(key) if ref is not None else None
        fallback = holder.get("flood_fallback") is True
        resend = fallback and "token" in holder
        # The same answer sent again. It is one more transmission for the limits for all
        # visitors, the airtime, the flood limits and the person's ten minutes, and no second
        # answer for the person's day.
        counted = "resend" if resend and kind == "reply" else kind
        reason = self.ledger.refusal(ref, counted, now, config, request=request, approved_ms=approved,
                                     carried=carried, caps=caps)
        if reason:
            return self._refused(reason), None
        if "question" in holder:
            if text is _ASK_MODEL:
                text = self._chat_reply(holder, now)
                if text is _THINKING:
                    return _THINKING, None
                if not text or not printable(text, 150):
                    return self._refused("chat ended"), None
                holder["text"] = text
            elif not self.chat.on(ref):
                return self._refused("chat ended"), None
        scope = dict(request_id=request_id, visitor=True)
        if fallback:
            if not reply_flood_allowed(db, now):
                return (self._refused("flood limit"), None) if resend else (WAIT, None)
            scope["flood_fallback"] = True
        if not resend:
            text = self._with_limit_notice(ref, kind, now, holder, text, caps)
            if not text:
                return self._note("no_reply"), None
        # A resend keeps the timestamp of the transmission it follows, as the phone app's retry does.
        timestamp = holder["stamp"] if resend else int(now)
        try:
            quote = transport.quote(key, text, timestamp, **scope)
        except (http.client.HTTPException, OSError, ValueError, RuntimeError):
            return self._refused("quote unavailable"), None
        now = self.clock()
        # A fresh quote can itself take the request past its original deadline.
        if self.paused or holder["generation"] != governor.tx_generation:
            return self._refused("kill switch"), None
        if kind == "welcome":
            start, deadline = holder["started"], holder["deadline"]
        else:
            start, deadline = holder["received_at"], holder["received_at"] + WAIT_SECONDS
        if not start <= now <= deadline:
            return self._refused("expired before reply"), None
        reason = quote_reason(quote, config, now, flood_fallback=fallback)
        if fallback and not resend and reason in ("direct route available", "flood fallback unavailable"):
            # A route arrived, or the station's flood limit is full. The directed reply is tried again.
            return WAIT, None
        if reason in (BUSY, AIRTIME, STRAINED, NO_ROUTE, AMBIGUOUS) or (fallback and reason == "receipt pending"):
            # The station issued no quote and left the request open. Each of these passes:
            # a busy radio, a full transmit minute, a board under load, a route not learned yet,
            # and the same line due to two people in the same second.
            holder["cause"] = reason
            return WAIT, None
        if reason:
            return self._refused(reason), None
        cost, tag = quote["estimated_ms"], quote["expected_ack"]
        token = secrets.token_hex(16)
        with immediate(db):
            reason = self.ledger.refusal(ref, counted, now, config, request=request, cost=cost, approved_ms=approved,
                                         carried=carried, caps=caps)
            if not reason and not governor.help_armed(self.companion_key):
                reason = "kill switch"
            reply = holder.get("wywo")
            if not reason and reply and not self.community.valid(key, reply, now):
                reason = "WYWO reply expired"
            if not reason and db.execute(
                    """SELECT 1 FROM visitor_replies WHERE ack_tag=? AND state='IN_FLIGHT' UNION ALL
                       SELECT 1 FROM live_help_receipts r JOIN delivery_transactions t USING(token)
                       WHERE r.ack_tag=? AND t.state='IN_FLIGHT'""", (tag, tag)).fetchone():
                reason = "ambiguous ACK tag"
            if not reason and fallback:
                if not reply_flood_allowed(db, now):
                    reason = "flood limit"
                else:
                    mark_reply_flood(db, now, token)
            if not reason:
                self.ledger.record(token, ref, request, now, "IN_FLIGHT", cost, tag, counted,
                                   owner=caps is not None and caps.owner)
        if reason:
            return self._refused(reason), None
        self.waits[token] = ack_wait(quote)
        # The record and its airtime are on disk before the handoff. An uncertain handoff
        # keeps them and is never repeated.
        try:
            result = transport.send_directed(key, text, timestamp, quote, **scope)
        except (http.client.HTTPException, OSError, ValueError, RuntimeError):
            result = None
        if (isinstance(result, dict) and result.get("sent") is True and result.get("is_flood") is fallback
                and result.get("repath", False) is False
                and result.get("flood_fallback", False) is fallback
                and valid_tag(result.get("expected_ack")) and result["expected_ack"] == tag):
            if token in self.waits:
                # Keep the original ledger time for accounting. Allow a full
                # route-dependent ACK interval after the confirmed handoff.
                handed = self.clock()
                due = handed + self.waits[token]
                self.waits[token] = due - now
                # A reply goes out twice at most. The first time it is a directed packet, or
                # a flood in its place. The second time it is a flood, if no receipt comes: after
                # a directed packet always, after a flood where the station keeps one, which is
                # for a radio six or more relays away (flood_again in its quote). A flood that
                # is itself the second time carries the first one's token.
                if fallback:
                    again = "token" not in holder and quote.get("flood_again") is True
                else:
                    again = bool(holder.get("recover"))
                if again and due <= deadline and reply_flood_allowed(db, handed):
                    self.fallbacks[key] = dict(self._resend_job(holder, due, text, timestamp, retry=fallback),
                                               token=token, tag=tag, reserved_at=now)
            if fallback:
                self._count("reply_floods")
            self._count("welcome_messages" if kind == "welcome" else "answered")
            return "IN_FLIGHT", token
        self.waits.pop(token, None)
        if isinstance(result, dict) and result.get("sent") is False and result.get("untransmitted") is True:
            # Undo only this attempt. A missing-route PING retains its original
            # job, so a route learned in the meantime wins over another flood.
            with immediate(db):
                released = db.execute("DELETE FROM visitor_replies WHERE token=? AND state='IN_FLIGHT'",
                                      (token,)).rowcount
                db.execute("DELETE FROM visitor_owner_rows WHERE token=?", (token,))
                if released and fallback:
                    release_reply_flood(db, token)
            if released:
                holder["cause"] = send_reason(result)
                return WAIT, None
        with db:
            db.execute("UPDATE visitor_replies SET state='UNKNOWN_DELIVERY' WHERE token=? AND state='IN_FLIGHT'",
                       (token,))
        self._count("refused:" + send_reason(result))
        return "UNKNOWN_DELIVERY", None

    # ------------------------------------------------------------------ the welcome

    def _end_run(self, key):
        """A welcome is over: completed when every message of it was acknowledged, stopped otherwise."""
        run = self.runs.pop(key, None)
        if run is None:
            return
        done = run["sent"] == len(run["pages"]) and (
            run["waiting"] is None or self.ledger.state(run["waiting"]) == "ACKNOWLEDGED")
        self._count("welcomes_completed" if done else "welcomes_stopped")

    def _sweep(self, now):
        """End the welcomes that can send nothing more: out of time, or stopped or re-armed since they began."""
        for key, ping in list(self.fallbacks.items()):
            if ping["generation"] != self.governor.tx_generation or not fresh(ping["received_at"], now, WAIT_SECONDS):
                self.fallbacks.pop(key)
        for key in list(self.runs):
            run = self.runs[key]
            if run["generation"] != self.governor.tx_generation or not run["started"] <= now <= run["deadline"]:
                self._end_run(key)

    def _advance(self, key, run, now):
        """Send a welcome's next message when it is due: after the last was acknowledged, and a gap."""
        governor = self.governor
        if run["generation"] != governor.tx_generation or not governor.help_armed(self.companion_key):
            return self._end_run(key)
        if not run["started"] <= now <= run["deadline"]:
            return self._end_run(key)
        if run["waiting"] is not None:
            state = self.ledger.state(run["waiting"])
            if state == "IN_FLIGHT":
                return None
            if state != "ACKNOWLEDGED":
                # Nothing more is sent to a handset that may not be hearing.
                return self._end_run(key)
            run["waiting"] = None
            if run["sent"] == len(run["pages"]):
                return self._end_run(key)
            run["due"] = now + GAP_SECONDS
        if now < run["due"]:
            return None
        number = run["sent"] + 1
        decision, token = self._send(key, run["ref"], follow_up_id(run["origin"], number),
                                     run["pages"][number - 1], "welcome", now, run)
        if decision == WAIT:
            run["due"] = now + RETRY_SECONDS
        elif decision == "IN_FLIGHT":
            run["sent"], run["waiting"] = number, token
            if not run["marked"]:
                # The welcome counts as given, for the person and against the station's caps,
                # once its first message was handed over.
                run["marked"] = True
                with self.db:
                    self.ledger.mark("welcome", now)
                    self.ledger.welcome(run["ref"], now)
        else:
            self._end_run(key)
        return decision

    # ------------------------------------------------------------------ acknowledgements and upkeep

    def acknowledge(self, tag, received_at=None):
        """Settle the visitor reply this acknowledgement belongs to. True when there was one in time."""
        if not valid_tag(tag):
            return False
        now = self.clock()
        arrived = now if received_at is None else received_at
        # A late ACK can cancel a pending recovery. An old copy of the
        # same tag received before this reservation cannot.
        for key, ping in list(self.fallbacks.items()):
            if ping["tag"] == tag and ack_received_in_time(arrived, now, ping["reserved_at"], float("inf")):
                self.fallbacks.pop(key)
        with immediate(self.db):
            row = self.db.execute("SELECT token,created FROM visitor_replies WHERE ack_tag=? AND state='IN_FLIGHT'",
                                  (tag,)).fetchone()
            if row is None or not ack_received_in_time(arrived, now, row["created"], float("inf")):
                return False
            wait = self.waits.pop(row["token"], ACK_WINDOW)
            ok = arrived < row["created"] + wait
            self.db.execute("UPDATE visitor_replies SET state=? WHERE token=?",
                            ("ACKNOWLEDGED" if ok else "UNKNOWN_DELIVERY", row["token"]))
            receipt = self.receipts.pop(row["token"], None)
            if ok and receipt and self.community.valid(*receipt, now):
                # Consent depends on when the ACK arrived relative to YES.
                # Check that the prompt or page is still current at processing.
                self.community.ack(*receipt, arrived)
        if ok:
            self._count("acknowledged")
            self.flush()
        return ok

    def _maintain(self, now):
        """Release replies whose acknowledgement did not come, and once a minute delete what is old."""
        overdue = [row["token"] for row in self.db.execute(
            "SELECT token,created FROM visitor_replies WHERE state='IN_FLIGHT' AND created<=?", (now - ACK_WINDOW,))
            if row["created"] <= now - self.waits.get(row["token"], ACK_WINDOW)]
        if overdue:
            with self.db:
                self.db.executemany("UPDATE visitor_replies SET state='UNKNOWN_DELIVERY' WHERE token=?",
                                    [(token,) for token in overdue])
            for token in overdue:
                self.waits.pop(token, None)
                self.receipts.pop(token, None)
        if self.maintained is None or not 0 <= now - self.maintained < 60:
            if self.community is not None:
                self.community.prune(now)
            if self.chat:
                self.chat.prune()
            self._expire_requests(now)
            self.maintained = now
            day = time.strftime("%Y-%m-%d", time.gmtime(now - COUNT_DAYS * 86400))
            with self.db:
                self.ledger.prune(now)
                self.db.execute("DELETE FROM visitor_counts WHERE day<?", (day,))
            with self.shadow.db:
                self.shadow.prune(now)

    def prune(self):
        self._maintain(self.clock())

    def disconnected(self):
        """The connection that issued the reply opportunities is gone. Nothing waits past it."""
        if self.chat:
            self.chat.clear()
        if self.jobs:
            self._count("refused:disconnected before reply", len(self.jobs))
            for key in list(self.jobs):
                self._drop_job(key)
        for key in list(self.runs):
            self._end_run(key)
        with immediate(self.db):
            self.db.execute("UPDATE visitor_replies SET state='UNKNOWN_DELIVERY' WHERE state='IN_FLIGHT'")
        self.waits.clear()
        self.fallbacks.clear()
        self.receipts.clear()
        if self.community is not None:
            self.community.pending.clear()
            self.community.invite = None
        self.flush()

    def pause(self, paused):
        """The operator's switch: no visitor is answered or worked out while it is on. It survives a restart."""
        with self.db:
            if paused:
                self.db.execute("INSERT OR REPLACE INTO settings VALUES('visitors_paused','true')")
            else:
                self.db.execute("DELETE FROM settings WHERE key='visitors_paused'")
        self.paused = bool(paused)
        if self.paused:
            self.fallbacks.clear()
            if self.chat:
                self.chat.clear()
            if self.community is not None:
                self.community.pending.clear()
                self.community.invite = None
            if self.jobs:
                self._count("refused:paused", len(self.jobs))
                for key in list(self.jobs):
                    self._drop_job(key)
            for key in list(self.runs):
                self._end_run(key)
        self.flush()
        return {"paused": self.paused}

    def status(self):
        """What the operator sees: the stage, the limits, and numbers. No key, no hash, no text."""
        from .config import VISITOR_LIMITS

        self.flush()
        now, config = self.clock(), self.config
        today = time.strftime("%Y-%m-%d", time.gmtime(now))
        week = time.strftime("%Y-%m-%d", time.gmtime(now - 6 * 86400))
        short, day, spent, _ = self.ledger.pool(now)
        apart = self._apart()
        # The second radio's transmissions, which the two counts above leave out.
        second = self.ledger.sent(apart, now) if apart else (None, None)
        return {
            "stage": config.visitors,
            "negotiated": getattr(self.transport, "visitors_negotiated", None),
            "wywo_negotiated": self.wywo_ready(),
            "chat": self.chat.status() if self.chat else None,
            "paused": self.paused,
            "limits": {name: config.visitor_limit(name) for name in VISITOR_LIMITS},
            "waiting": len(self.jobs),
            "welcomes_under_way": len(self.runs),
            "replies_10m": short,
            "replies_24h": day,
            "second_radio_10m": second[0],
            "second_radio_24h": second[1],
            "estimated_ms_24h": spent,
            "people_24h": self.db.execute("SELECT count(*) FROM visitor_known WHERE seen>?",
                                          (now - 86400,)).fetchone()[0],
            "last_decision": self.last,
            "today": dict(self.db.execute("SELECT name,n FROM visitor_counts WHERE day=?", (today,)).fetchall()),
            "last_7_days": dict(self.db.execute(
                "SELECT name,sum(n) FROM visitor_counts WHERE day>=? GROUP BY name", (week,)).fetchall()),
        }
