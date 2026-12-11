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
UNAVAILABLE = "WYWO needs a unique contact name. Check your name, send your advert and try REG again."
FULL = "WYWO sign-up is full. Please try again later."
NO_PUBLIC = "The built-in Public channel is unavailable. Please ask the operator before signing up."
HELP = ("WYWO saves public mentions of you. REG asks first. ? reads, M continues. "
        "Send HELP WYWO CHANNELS or HELP WYWO MORE.")
HELP_MORE = ("PAUSE stops saving, RESUME starts again. CLEAR erases held mentions. "
             "LEAVE deletes your registration and inbox.")
HELP_CHANNELS = "WYWO CHANNELS lists your watches. WYWO ADD #name adds one, WYWO DEL #name removes one."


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


class CommunityWYWO:
    def __init__(self, wywo):
        self.wywo, self.db = wywo, wywo.db
        self.pending = {}
        self.db.execute("""CREATE TABLE IF NOT EXISTS community_wywo(
            public_key TEXT PRIMARY KEY REFERENCES registrations(public_key) ON DELETE CASCADE,
            station TEXT NOT NULL) WITHOUT ROWID""")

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
        return isinstance(command, str) and (command in COMMANDS or channel_command(command) == command)

    def _member(self, key):
        return self.db.execute(
            "SELECT 1 FROM community_wywo WHERE public_key=? AND station=?",
            (key, self.config.pilot_companion_key)).fetchone() is not None

    def leave(self, key):
        self.pending.pop(key, None)
        if key not in self.config.users and self._member(key):
            with self._atomic():
                self.wywo.leave(key)

    def prune(self, now):
        for key, question in list(self.pending.items()):
            if not 0 <= now - question.created < PROMPT_SECONDS:
                del self.pending[key]

    def _signup_channels(self):
        # Regional channels are opt-in, even when the approved handset watches them.
        if "Public" in self.config.channels and "Public" in self.wywo.catalog():
            return ("Public",)
        return ()

    def _terms(self, key, alias):
        config = self.config
        return (alias, config.pilot_companion_key, config.hold_policy, config.retention_hours,
                self._signup_channels(), self.wywo.saved_channels(key))

    def _blocked(self, key, alias):
        config = self.config
        if not _usable(config, alias):
            return UNAVAILABLE
        if not config.wywo or config.hold_policy == "DISABLED":
            return "WYWO saving is switched off."
        # The companion also checks all its current contacts. A stale registration,
        # even one whose contact was evicted, cannot be claimed by a different key.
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
        if (not question or question.delivered is None or type(received) not in (float, int)
                or not max(question.created, question.delivered) <= received <= now
                or question.terms != self._terms(key, alias)):
            return Reply("No confirmed WYWO question is open. Send REG, wait for the terms, then reply YES within 10 min.")
        blocked = self._blocked(key, alias)
        if blocked:
            return Reply(blocked)
        _, _, _, _, defaults, selected = question.terms
        self.wywo.register_mentions(key, alias, now, initial_channels=defaults)
        self.db.execute("INSERT OR IGNORE INTO community_wywo VALUES(?,?)", (key, self.config.pilot_companion_key))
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

    def collect(self, event, now):
        key, alias = event.get("visitor_key"), event.get("visitor_alias")
        if (not self.config.wywo or not _eligible(self.config, key) or not self._member(key)
                or not _usable(self.config, alias) or event.get("shadow")):
            return "no active visitor scope"
        with self._atomic():
            return self.wywo.collect(event, now, visitor=(key, alias))
