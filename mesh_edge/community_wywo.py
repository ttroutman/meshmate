"""Mentions for self-enrolled contacts. No visitor ever enters the approved handset list.

The same single writer, subscriptions, per-recipient limits, expiry and deduplication
serve both kinds of inbox. Only registrations marked here belong to the visitor desk.
A REG question lives in memory for ten minutes. On disk the public key and contact
name are kept only after YES to an acknowledged question.
"""

import re
import secrets
from contextlib import contextmanager
from dataclasses import dataclass

from .wywo import Reply, printable
from .wywo_channels import channel_command, valid_alias


MAX_MEMBERS = 64
PROMPT_SECONDS = 600
COMMANDS = frozenset(("REG", "YES", "?", "M", "PAUSE", "RESUME", "CLEAR", "HELP WYWO",
                      "HELP WYWO MORE", "HELP WYWO MODE", "HELP WYWO CHANNELS"))
UNREGISTERED = "You have no WYWO inbox. Send REG to sign up for public mentions."
UNAVAILABLE = ("WYWO needs a unique name. Advertise and retry REG. Own the approved radio too? "
               "Send WYWO PAIR from that radio.")
PAIR_INVALID = "Pairing unavailable or expired. Ask your approved radio for a new WYWO PAIR code."
FULL = "WYWO sign-up is full. Please try again later."
NO_PUBLIC = "The built-in Public channel is unavailable. Please ask the operator before signing up."
HELP = ("WYWO saves public mentions of you. REG asks first. ? reads, M continues. "
        "Send HELP WYWO CHANNELS or HELP WYWO MORE.")
HELP_MORE = ("PAUSE stops saving, RESUME starts again. CLEAR erases held mentions. "
             "LEAVE deletes your registration and inbox.")
HELP_CHANNELS = "WYWO CHANNELS lists your watches. WYWO ADD #name adds one, WYWO DEL #name removes one."


def pairing_text(text):
    """Only the exact pairing verbs are actionable. Keep typos out of chat too."""
    if not isinstance(text, str):
        return None
    command = " ".join(text.upper().split())
    if not command.startswith(("WYWO PAIR", "WYWO UNPAIR")):
        return None
    if text.isascii() and re.fullmatch(r"WYWO (?:UNPAIR|PAIR(?: [0-9A-F]{12})?)", command):
        return command
    return "INVALID"


def _eligible(config, key):
    return (config.visitor_wywo and config.live_commands and config.mode in ("PILOT", "ENABLED")
            and isinstance(key, str) and re.fullmatch(r"[0-9a-f]{64}", key) is not None
            and key != config.pilot_companion_key and key not in config.users
            and (config.visitors == "open" or (config.visitors == "named" and key in config.visitor_keys)))


def _usable(config, alias):
    return (valid_alias(alias)
            and alias.casefold() != config.pilot_companion_name.casefold()
            and all(alias.casefold() != approved.casefold() for approved in config.users.values()))


def purge_unlisted(wywo, config):
    """Follow the commissioned policy on startup, independently of a temporary pause."""
    db = wywo.db
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='community_wywo'").fetchone():
        return
    with db:
        rows = db.execute("SELECT public_key,station FROM community_wywo").fetchall()
        for key, station in rows:
            if station != config.pilot_companion_key or not _eligible(config, key):
                wywo.leave(key)


@dataclass
class Question:
    terms: tuple
    created: float
    consent: tuple
    delivered: float | None = None
    owner: str | None = None


class CommunityWYWO:
    def __init__(self, wywo):
        self.wywo, self.db = wywo, wywo.db
        self.pending = {}
        self.invite = None
        self.db.execute("""CREATE TABLE IF NOT EXISTS community_wywo(
            public_key TEXT PRIMARY KEY REFERENCES registrations(public_key) ON DELETE CASCADE,
            station TEXT NOT NULL) WITHOUT ROWID""")
        # Both keys must remain registered. Removing either link never moves
        # or deletes the other radio's held messages or channel choices.
        self.db.execute("""CREATE TABLE IF NOT EXISTS wywo_pairs(
            owner TEXT PRIMARY KEY REFERENCES registrations(public_key) ON DELETE CASCADE,
            partner TEXT NOT NULL UNIQUE REFERENCES community_wywo(public_key) ON DELETE CASCADE,
            CHECK(owner<>partner)) WITHOUT ROWID""")

    @property
    def config(self):
        return self.wywo.config

    @contextmanager
    def _atomic(self):
        # Also used inside the visitor ledger's delivery and deletion transactions.
        self.db.execute("SAVEPOINT community_mail")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK TO community_mail")
            raise
        finally:
            self.db.execute("RELEASE community_mail")

    @staticmethod
    def handles(command):
        """Pure routing check. LEAVE always goes through the desk's general deletion path."""
        return isinstance(command, str) and (
            command in COMMANDS or command == "WYWO PAIR" or channel_command(command) == command)

    def _member(self, key):
        return self.db.execute(
            "SELECT 1 FROM community_wywo WHERE public_key=? AND station=?",
            (key, self.config.pilot_companion_key)).fetchone() is not None

    def leave(self, key):
        self.pending.pop(key, None)
        self._cancel_invites(key)
        if key not in self.config.users and self._member(key):
            with self._atomic():
                self.wywo.leave(key)

    def prune(self, now):
        if self.invite and not 0 <= now - self.invite[0] < PROMPT_SECONDS:
            self.invite = None
        for key, question in list(self.pending.items()):
            if not 0 <= now - question.created < PROMPT_SECONDS:
                del self.pending[key]

    def _cancel_invites(self, owner):
        if self.invite and self.invite[1] == owner:
            self.invite = None
        for key, question in list(self.pending.items()):
            if question.owner == owner:
                del self.pending[key]

    def _owner_alias(self, owner):
        """Only the current approved radio may share its mention address."""
        alias = self.config.users.get(owner)
        if not valid_alias(alias) or len(self.config.users) != 1:
            return None
        row = self.db.execute("SELECT alias FROM registrations WHERE public_key=?", (owner,)).fetchone()
        return alias if row and row[0] == alias else None

    def pair_command(self, owner, command, now):
        self._cancel_invites(owner)
        if command == "WYWO UNPAIR":
            with self._atomic():
                self.db.execute("DELETE FROM wywo_pairs WHERE owner=?", (owner,))
            return "Pairing stopped. Existing posts stay in each inbox until read, cleared or expired."
        alias = self._owner_alias(owner)
        if not alias:
            return "Register this radio with REG before inviting a second radio."
        if self.db.execute("SELECT 1 FROM wywo_pairs WHERE owner=?", (owner,)).fetchone():
            return "Already paired. WYWO UNPAIR stops future copies before you invite another radio."
        code = secrets.token_hex(6).upper()
        self.invite = (now, owner, alias, self.config.pilot_companion_key, code)
        return (f"On your second radio DM me WYWO PAIR {code} within 10 min. "
                "Keep it private. Future mentions only.")

    def _claim(self, key, event, now):
        """Possession of the code binds the offer to one key. It isn't consent."""
        invite = self.invite
        if not invite or not secrets.compare_digest(event.get("pair_code", ""), invite[4]):
            return Reply(PAIR_INVALID)
        issued, owner, alias, station, _ = invite
        received = event.get("received_at")
        if (station != self.config.pilot_companion_key or type(received) not in (int, float)
                or not issued <= received <= now or self._owner_alias(owner) != alias):
            return Reply(PAIR_INVALID)
        blocked = self._blocked(key, alias, owner)
        if blocked:
            return Reply(blocked)
        if key not in self.pending and len(self.pending) >= MAX_MEMBERS:
            return Reply(FULL)
        terms = self._terms(key, alias)
        where = "Public" if terms[-1] is None else "your channels"
        rule = "!hold " if self.config.hold_policy == "EXPLICIT_HOLD" else ""
        prompt = (f"Pair @[{alias}]? Keys until LEAVE. 20 {rule}mentions on {where}, "
                  f"{terms[3]}h. Names unverified. YES in 10m.")
        if not printable(prompt, 150):
            return Reply("Pairing terms too long. Contact the operator.")
        self.invite = None
        question = Question(terms, now, ("visitor_wywo", secrets.token_hex(16)), owner=owner)
        self.pending[key] = question
        return Reply(prompt, consent=question.consent)

    def _signup_channels(self):
        # Regional channels are opt-in, even when the approved handset watches them.
        if "Public" in self.config.channels and "Public" in self.wywo.catalog():
            return ("Public",)
        return ()

    def _terms(self, key, alias):
        config = self.config
        return (alias, config.pilot_companion_key, config.hold_policy, config.retention_hours,
                self._signup_channels(), self.wywo.saved_channels(key))

    def _blocked(self, key, alias, owner=None):
        config = self.config
        if owner is not None:
            if (not alias or alias != self._owner_alias(owner)
                    or self.db.execute("SELECT 1 FROM wywo_pairs WHERE owner=? OR partner=?", (owner, key)).fetchone()):
                return PAIR_INVALID
            if self.db.execute("SELECT 1 FROM registrations WHERE public_key=? AND alias<>?", (key, alias)).fetchone():
                return "You already have an inbox. LEAVE deletes it before pairing."
        elif not _usable(config, alias):
            return UNAVAILABLE
        if not config.wywo or config.hold_policy == "DISABLED":
            return "WYWO saving is switched off."
        # The companion also checks all its current contacts. A stale registration,
        # even one whose contact was evicted, cannot be claimed by a different key.
        if owner is None:
            names = self.db.execute("SELECT alias FROM registrations WHERE public_key<>?", (key,))
            if any(name.casefold() == alias.casefold() for (name,) in names):
                return UNAVAILABLE
        if not self._member(key):
            if (self.wywo.saved_channels(key) is not None or self.db.execute(
                    "SELECT 1 FROM held_messages WHERE public_key=?", (key,)).fetchone()):
                return UNAVAILABLE  # Existing data for a different role never joins a new inbox.
            if not self._signup_channels():
                return NO_PUBLIC
            if self.db.execute("SELECT count(*) FROM community_wywo").fetchone()[0] >= MAX_MEMBERS:
                return FULL
        return None

    def _ask(self, key, alias, now):
        if self.db.execute("SELECT 1 FROM wywo_pairs WHERE partner=?", (key,)).fetchone():
            return Reply("Already paired. Send ? to read mentions. LEAVE deletes this radio's own inbox.")
        blocked = self._blocked(key, alias)
        if blocked:
            self.pending.pop(key, None)
            return Reply(blocked)
        terms = self._terms(key, alias)
        _, _, policy, hours, defaults, selected = terms
        where = ",".join(defaults) if selected is None else "your WYWO channels"
        what = "!hold mentions" if policy == "EXPLICIT_HOLD" else "@mentions"
        prompt = (f"Keep key/name until LEAVE. Save 20 public {what} on {where} up to {hours}h? "
                  "Names unverified. CLEAR deletes posts. YES in 10 min.")
        if not printable(prompt, 150):
            self.pending.pop(key, None)
            return Reply("The sign-up terms are too long. Please ask the operator.")
        if key not in self.pending and len(self.pending) >= MAX_MEMBERS:
            return Reply(FULL)
        question = self.pending.get(key)
        if not question or question.terms != terms:
            question = Question(terms, now, ("visitor_wywo", secrets.token_hex(16)))
            self.pending[key] = question
        else:
            question.created = now
        return Reply(prompt, consent=question.consent)

    def _confirm(self, key, alias, received, now):
        question = self.pending.pop(key, None)
        owner = question.owner if question else None
        if owner:
            alias = self._owner_alias(owner)
        if (not question or question.delivered is None or type(received) not in (float, int)
                or not max(question.created, question.delivered) <= received <= now
                or question.terms != self._terms(key, alias)):
            return Reply("No confirmed WYWO question is open. Send REG, wait for the terms, then reply YES within 10 min.")
        blocked = self._blocked(key, alias, owner)
        if blocked:
            return Reply(blocked)
        _, _, _, _, defaults, selected = question.terms
        self.wywo.register_mentions(key, alias, now, initial_channels=defaults)
        self.db.execute("INSERT OR IGNORE INTO community_wywo VALUES(?,?)", (key, self.config.pilot_companion_key))
        if owner:
            self.db.execute("INSERT INTO wywo_pairs VALUES(?,?)", (owner, key))
            scope = "Watching Public only." if selected is None else "Kept your watches."
            return Reply(f"Paired for future mentions. {scope} WYWO ADD #name adds a channel. ? reads, M continues.")
        if selected is None:
            return Reply("Signed up for mentions only. Watching Public. WYWO ADD #name adds a channel. "
                         "WYWO CHANNELS lists watches. ? reads, M continues.")
        return Reply("Signed up for mentions only. ? reads, M continues. WYWO CHANNELS lists watches. HELP WYWO MORE explains how to stop.")

    def handle(self, event, now):
        """Process one canonical authenticated DM. The visitor desk handles RF admission."""
        key, command = event.get("public_key"), event.get("text")
        if (not self.handles(command) or not _eligible(self.config, key)
                or event.get("type") != "visitor" or event.get("verified") is not True
                or event.get("recipient_key") != self.config.pilot_companion_key or event.get("shadow")):
            return None
        self.prune(now)
        with self._atomic():
            if command == "WYWO PAIR":
                return self._claim(key, event, now)
            if command == "REG":
                return self._ask(key, event.get("alias"), now)
            if command == "YES":
                return self._confirm(key, event.get("alias"), event.get("received_at"), now)
            if command == "HELP WYWO":
                return Reply(HELP)
            if command == "HELP WYWO MORE":
                return Reply(HELP_MORE)
            if command == "HELP WYWO CHANNELS":
                return Reply(HELP_CHANNELS)
            if (command in ("CLEAR", "PAUSE", "RESUME", "WYWO ALL", "WYWO MENTIONS")
                    or command.startswith(("WYWO ADD ", "WYWO DEL "))):
                self.pending.pop(key, None)
            if command in ("WYWO ALL", "WYWO MENTIONS", "HELP WYWO MODE"):
                return Reply("Community WYWO saves only public mentions addressed to you. !nohold skips a post.")
            if not self._member(key):
                if command in ("WYWO CHANNELS", "WYWO CHANNELS 1"):
                    if not self._signup_channels():
                        return Reply(NO_PUBLIC)
                    return Reply("New inboxes start with Public only. Send REG to sign up, then WYWO ADD #name to watch another channel.")
                return Reply(UNREGISTERED)
            if command == "CLEAR":
                self.wywo.clear(key)
                self.db.execute("UPDATE registrations SET collect_since=? WHERE public_key=?", (now, key))
                return Reply("Held mentions cleared.")
            if command == "PAUSE":
                self.db.execute("UPDATE registrations SET paused=1 WHERE public_key=?", (key,))
                return Reply("Paused. No new mentions will be saved. RESUME starts again.")
            if command.startswith("WYWO DEL "):
                return self.wywo.change_channel(key, command.split()[2], add=False, now=now)
            if not self.config.wywo:
                return Reply("WYWO is switched off.")
            if command == "RESUME":
                if self.config.hold_policy == "DISABLED":
                    return Reply("WYWO saving is switched off.")
                self.db.execute("UPDATE registrations SET paused=0,collect_since=? WHERE public_key=?", (now, key))
                return Reply("Resumed saving new mentions on your WYWO channels.")
            if command.startswith("WYWO ADD "):
                return self.wywo.change_channel(key, command.split()[2], add=True, now=now)
            if command.startswith("WYWO CHANNELS"):
                return self.wywo.list_channels(key, int(command.split()[2]) if command.count(" ") == 2 else 1)
            if command in ("?", "M"):
                return self.wywo.retrieve(key, now)
        return None

    def valid(self, key, reply, now):
        """Recheck just before sending. Another ACK, CLEAR, LEAVE or expiry may have intervened."""
        if not _eligible(self.config, key):
            return False
        if reply.consent is not None:
            question = self.pending.get(key)
            return (question is not None and question.consent == reply.consent
                    and (not question.owner or self._owner_alias(question.owner) == question.terms[0])
                    and 0 <= now - question.created < PROMPT_SECONDS
                    and self.config.wywo and question.terms == self._terms(key, question.terms[0]))
        if reply.held_id is None:
            return True
        if not self.config.wywo or not self._member(key):
            return False
        row = self.db.execute(
            "SELECT quote_offset FROM held_messages WHERE id=? AND public_key=? AND expires>? "
            "AND state='HELD' AND all_post=0 AND channel_trial=0",
            (reply.held_id, key, now)).fetchone()
        return row is not None and row[0] == reply.held_offset

    def ack(self, key, reply, now):
        """Only the matching, positively acknowledged visitor transmission advances an inbox."""
        if not self.valid(key, reply, now):
            return False
        if reply.consent is not None:
            question = self.pending[key]
            if question.delivered is None:
                question.delivered = now
        elif reply.held_id is not None:
            with self._atomic():
                if reply.next_offset is None:
                    self.db.execute("DELETE FROM held_messages WHERE public_key=? AND id=?", (key, reply.held_id))
                else:
                    self.db.execute("UPDATE held_messages SET quote_offset=? WHERE public_key=? AND id=?",
                                    (reply.next_offset, key, reply.held_id))
        return True

    def watches(self):
        """Only current, unpaused visitor subscriptions for verified public channel slots."""
        config = self.config
        if not config.wywo or config.hold_policy == "DISABLED":
            return {}
        catalog = self.wywo.catalog()
        watches = {}
        rows = self.db.execute(
            "SELECT public_key,alias,channel FROM community_wywo JOIN registrations USING(public_key) "
            "JOIN subscriptions USING(public_key) WHERE station=? AND paused=0 ORDER BY public_key,channel",
            (config.pilot_companion_key,))
        for key, alias, channel in rows:
            if channel in catalog and _eligible(config, key) and _usable(config, alias):
                watches.setdefault(key, []).append(channel)
        return watches

    def paired(self):
        """The approved address is captured once. The partner has independent watches."""
        config = self.config
        if not config.wywo or config.hold_policy == "DISABLED" or len(config.users) != 1:
            return None
        owner, alias = next(iter(config.users.items()))
        row = self.db.execute("""
            SELECT p.partner FROM wywo_pairs p
            JOIN registrations a ON a.public_key=p.owner
            JOIN registrations b ON b.public_key=p.partner
            JOIN community_wywo c ON c.public_key=p.partner
            WHERE p.owner=? AND a.alias=? AND b.alias=a.alias AND c.station=? AND b.paused=0
        """, (owner, alias, config.pilot_companion_key)).fetchone()
        if row and _eligible(config, row[0]):
            return owner, alias, row[0]

    def partner(self):
        """The one radio the approved handset paired with WYWO PAIR, or None.

        Unlike paired(), this does not depend on whether that radio's mentions are paused:
        it says whose radio it is, for the reply limits.
        """
        config = self.config
        if len(config.users) != 1:
            return None
        row = self.db.execute("SELECT partner FROM wywo_pairs WHERE owner=?", (next(iter(config.users)),)).fetchone()
        return row[0] if row and _eligible(config, row[0]) else None

    def collect_paired(self, event, now, pair):
        owner, alias, partner = pair
        if (event.get("type") != "channel" or event.get("shadow")
                or any(k in event for k in ("trial_token", "visitor_key", "visitor_alias"))):
            return "invalid paired scope"
        if "all_posts" in event or "watch_owner" in event:
            if event.get("all_posts") is not True or event.get("watch_owner") != owner:
                return "invalid paired scope"
            # A packet from the approved radio's all-post feed still needs
            # to pass every ordinary single-mention check for the partner.
            event = {k: v for k, v in event.items() if k not in ("all_posts", "watch_owner")}
        return self.wywo.collect(event, now, visitor=(partner, alias))

    def collect(self, event, now):
        key, alias = event.get("visitor_key"), event.get("visitor_alias")
        if (not self.config.wywo or not _eligible(self.config, key) or not self._member(key)
                or not _usable(self.config, alias) or event.get("shadow")):
            return "no active visitor scope"
        with self._atomic():
            return self.wywo.collect(event, now, visitor=(key, alias))
