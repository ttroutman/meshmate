"""Application decisions only. The caller owns delivery and transport authorization."""

import contextlib
import hashlib
import json
import re
import time
from collections import OrderedDict

from . import features
from .diagnostics import MESH_UNAVAILABLE
from .linkiq import LinkIQ, assess, correlate, span
from .wywo_channels import channel_command
from .wywo import PAYLOAD_BYTES, WYWO, Reply, pack, printable

COMMANDS = frozenset(
    (
        "?",
        "M",
        "REG",
        "WYWO TEST",
        "WYWO TEST #TESTING",
        "YES",
        "PAUSE",
        "RESUME",
        "CLEAR",
        "LEAVE",
        "LINK",
        "LINK HIST",
        "LINK PATH",
        "LINK ADVICE",
        "LINK ON",
        "LINK OFF",
        "MESH",
        "HELP",
        "HELP LINK",
        "HELP MESH",
        "HELP WYWO",
        "HELP WYWO CHANNELS",
        "HELP WYWO MODE",
        "HELP WYWO MORE",
        "HELP WYWO TRIAL",
        "HELP PING",
        "HELP CHAT",
        "TOUR",
    )
)
MODES = {"SHADOW", "PILOT", "ENABLED"}
PRIVACY_COMMANDS = {"CLEAR", "LEAVE", "PAUSE", "LINK OFF", "WYWO MENTIONS"}
CONSENT_COMMANDS = {"wywo": "REG", "wywo_all": "WYWO ALL", "linkiq": "LINK ON"}
# What people type for a command that exists. Looked up once, after case, spacing
# and closing punctuation are set aside and before anything is read as a question.
# The station plugin holds the same table (deploy/openhop/pilot_events.py). Tests
# keep the two equal. Verbs that deliver or delete stored messages have no aliases,
# and "ok" is not consent: it is what people say to end a conversation.
ALIASES = {
    "Y": "YES",
    "YEP": "YES",
    "YEAH": "YES",
    "YES PLEASE": "YES",
    "AGREE": "YES",
    "I AGREE": "YES",
    "H": "HELP",
    "HELP ME": "HELP",
    "COMMANDS": "HELP",
    "INFO": "HELP",
    "MENU": "HELP",
    "LINK HELP": "HELP LINK",
    "MESH HELP": "HELP MESH",
    "WYWO HELP": "HELP WYWO",
    "WYWO": "HELP WYWO",
    "WYWO INFO": "HELP WYWO",
    "LINK HISTORY": "LINK HIST",
    "LINK STATUS": "LINK",
    "LINK INFO": "LINK",
    "LINK ROUTE": "LINK PATH",
    "LINK TIPS": "LINK ADVICE",
    "MESH STATUS": "MESH",
    "MESH INFO": "MESH",
    "MESH HEALTH": "MESH",
    "PING HELP": "HELP PING",
    "HELP PATH": "HELP PING",
    "HELP MULTI": "HELP PING",
    "HELP HEALTH": "HELP PING",
    "HELP TEST": "HELP PING",
    "CHAT HELP": "HELP CHAT",
    "HELP AI": "HELP CHAT",
    "FEATURES": "TOUR",
    "INTRO": "TOUR",
    "START": "TOUR",
}
# A line that ends in a question mark never gives consent and never deletes or pauses.
NOT_A_QUESTION = frozenset(("YES", "CLEAR", "LEAVE", "LINK OFF", "PAUSE"))
# The commands after which a handset's welcome may follow (mesh_edge/tour.py): the ones
# that only read or explain. Nothing that stores, deletes, delivers a held reply or asks
# for consent starts four more transmissions. The station plugin holds the same set.
WELCOME_AFTER = frozenset((
    "HELP", "HELP LINK", "HELP MESH", "HELP PING", "HELP CHAT", "HELP WYWO", "HELP WYWO CHANNELS",
    "HELP WYWO MODE", "HELP WYWO MORE", "HELP WYWO TRIAL", "LINK", "LINK PATH", "LINK ADVICE", "LINK HIST",
    "MESH",
))


def canonical(text):
    """The command a typed line means, or None. `HELP?`, ` link  hist ` and `Y` all count."""
    if not isinstance(text, str) or not text.isascii() or not text.isprintable():
        return None
    personal = channel_command(text)
    if personal is not None:
        return personal
    command = " ".join(text.upper().split())
    if command in COMMANDS:
        return command
    bare = command.rstrip("?!.,:;")
    asked = "?" in command[len(bare):]
    bare = bare.rstrip()
    command = ALIASES.get(bare, bare)
    if command not in COMMANDS or (asked and command in NOT_A_QUESTION):
        return None
    return command


def is_privacy_command(command):
    return command in PRIVACY_COMMANDS or (isinstance(command, str) and command.startswith("WYWO DEL "))


def parse_command(text):
    if not printable(text, 60):
        return None
    return canonical(text)


def fit(*candidates, limit=PAYLOAD_BYTES):
    """The first wording that fits one reply. Longer, clearer wordings are listed first."""
    for text in candidates:
        if len(text.encode()) <= limit:
            return text
    return pack(candidates[-1], limit)


def limit_phrase(config):
    """The reply limit that really applies, in the fewest words."""
    gap = config.effective_dm_cooldown
    cap = min(config.user_per_10m, config.global_per_10m)
    every = ("1 reply/min" if gap == 60 else f"1 reply per {gap // 60} min" if gap and gap % 60 == 0
             else f"1 reply per {gap}s")
    if gap >= 600 or (gap and cap * gap >= 600):
        # The spacing alone already keeps a sender under the 10-minute cap.
        return every
    if cap == 1:
        return "1 reply per 10 min"
    return f"{every}, {cap} per 10 min" if gap else f"{cap} replies per 10 min"


# The reply to a YES that answers no open question, for a person who has chat on (mesh_edge/chat.py).
YES_IN_CHAT = "YES is my consent word, and no question is open. If it was for the AI, say it another way, like: sure."


class Commands:
    def __init__(self, db, config, clock=time.time, on_leave=None):
        self.db, self.config, self.clock, self.on_leave = db, config, clock, on_leave
        # Set by the service where chat is offered: does this person have chat on?
        self.chatting = None
        self.wywo = WYWO(db, config)
        self.link = LinkIQ(db, config)
        self.seen = OrderedDict()
        db.executescript("""
            CREATE TABLE IF NOT EXISTS pending_consent(
                public_key TEXT PRIMARY KEY, feature TEXT NOT NULL, terms TEXT NOT NULL,
                created REAL NOT NULL, expires REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS wywo_expirations (
                id INTEGER PRIMARY KEY CHECK(id=1), count INTEGER NOT NULL
            );
        """)

    @contextlib.contextmanager
    def atomic(self):
        # A savepoint works inside a governor/admin transaction and in autocommit.
        self.db.execute("SAVEPOINT command_decision")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK TO command_decision")
            raise
        finally:
            self.db.execute("RELEASE command_decision")

    def prune(self):
        now = self.clock()
        duration = self.config.retention_hours * 3600
        with self.atomic():
            # Shortening an operator limit also shortens existing rows. A later
            # increase may apply to new receipts only, including after rollback.
            self.db.execute("""
                UPDATE held_messages SET expires=created+? WHERE expires>created+?
            """, (duration, duration))
            self.db.execute("""
                UPDATE held_seen AS s SET expires=a.created+? FROM held_seen_age AS a
                WHERE a.public_key=s.public_key AND a.digest=s.digest AND s.expires>a.created+?
            """, (duration, duration))
            count = self.db.execute(
                """
                DELETE FROM held_messages WHERE expires<=? OR created>?
            """,
                (now, now),
            ).rowcount
            if count:
                self.db.execute(
                    """
                    INSERT INTO wywo_expirations VALUES(1,?)
                    ON CONFLICT(id) DO UPDATE SET count=count+excluded.count
                """,
                    (count,),
                )
            self.db.execute("""
                DELETE FROM held_seen WHERE expires<=? OR EXISTS (
                    SELECT 1 FROM held_seen_age a
                    WHERE a.public_key=held_seen.public_key AND a.digest=held_seen.digest
                      AND a.created>?
                )
            """, (now, now))
            self.db.execute("DELETE FROM channel_trial_grants WHERE created>? OR expires<=?", (now, now))
            self.db.execute("DELETE FROM pending_consent WHERE expires<=? OR created>?", (now, now))
            self.link.prune(now)

    def delete_user(self, key):
        if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{64}", key):
            raise ValueError("full public key required")
        with self.atomic():
            self.wywo.leave(key)
            self.link.disable(key)
            self.db.execute("DELETE FROM pending_consent WHERE public_key=?", (key,))
            for identity in [item for item in self.seen if item[0] == key]:
                del self.seen[identity]
            if self.on_leave:
                self.on_leave(key)

    def record_ack(self, public_key, acknowledged, attempted_at=None):
        """Called once per attempted service transmission after settlement."""
        if type(acknowledged) is not bool or public_key not in self.config.users:
            return
        with self.atomic():
            self.link.record_ack(public_key, acknowledged, self.clock(), attempted_at)

    def collect(self, event):
        if self.config.mode not in MODES or not self.config.wywo:
            return "collection disabled"
        self.prune()
        with self.atomic():
            return self.wywo.collect(event, self.clock())

    def terms(self, key, feature):
        if feature in ("wywo", "wywo_all"):
            fields = [
                self.config.users[key],
                sorted(self.config.channels),
                self.config.hold_policy,
                self.config.retention_hours,
            ]
            selected = self.wywo.saved_channels(key)
            if selected is not None and set(selected) != set(self.config.channels):
                fields.append(sorted(selected))
            if feature == "wywo_all":
                fields.extend([selected is not None, self._all_retention(key)])
                # Older workers safely reject a pending all-post question on rollback.
                return "all:" + hashlib.sha256(json.dumps(fields).encode()).hexdigest()
            if self.wywo.all_post_consent(key):
                fields.append("ALL_MESSAGES")
        else:
            fields = [self.config.link_hours]
        return hashlib.sha256(json.dumps(fields).encode()).hexdigest()

    @staticmethod
    def consent_scope(feature, terms):
        return "wywo_all" if feature == "wywo" and terms.startswith("all:") else feature

    def _all_retention(self, key):
        row = self.db.execute("SELECT retention_hours FROM registrations WHERE public_key=?", (key,)).fetchone()
        return min(self.config.retention_hours, row[0]) if row else self.config.retention_hours

    def set_wywo_all_posts(self, key, enabled):
        """Apply an existing participant's explicit local instruction within the worker transaction."""
        if type(enabled) is not bool or not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{64}", key):
            raise ValueError("Expected a full participant key and a boolean mode")
        with self.atomic():
            row = self.db.execute("SELECT alias FROM registrations WHERE public_key=?", (key,)).fetchone()
            if not row or key not in self.config.users or self.config.users[key].casefold() != row[0].casefold():
                raise ValueError("The participant is not approved and registered under this identity")
            if enabled and (self.config.mode not in MODES or not self.config.wywo or self.config.hold_policy == "DISABLED"):
                raise ValueError("WYWO collection is disabled")
            self.wywo.set_all_posts(key, enabled, self.clock())

    def request_consent(self, key, feature, now):
        pending = self.db.execute(
            "SELECT * FROM pending_consent WHERE public_key=?", (key,)
        ).fetchone()
        # The same question, still open, stands as it is. Asking again must not throw away
        # the record that it was already delivered, or a YES to the copy the person has
        # would count for nothing. Any other request starts from an empty slate.
        pending_scope = self.consent_scope(pending["feature"], pending["terms"]) if pending else None
        standing = bool(pending and pending_scope == feature
                        and pending["created"] <= now < pending["expires"]
                        and pending["terms"] == self.terms(key, feature))
        if not standing:
            self.db.execute("DELETE FROM pending_consent WHERE public_key=?", (key,))
        if pending and pending_scope != feature:
            asked, now_asked = CONSENT_COMMANDS[pending_scope], CONSENT_COMMANDS[feature]
            return Reply(f"One question at a time: your open {asked} question and this {now_asked} are both "
                         "cancelled. Send the one you want again.")
        if feature == "wywo_all" or (feature == "wywo" and self.wywo.all_post_consent(key)):
            saved = self.wywo.saved_channels(key)
            if feature == "wywo_all" and self.wywo.all_posts_available is False:
                self.db.execute("DELETE FROM pending_consent WHERE public_key=?", (key,))
                return Reply("All-post saving is unavailable on this receiver. Your current watches are unchanged.")
            if self.config.hold_policy == "DISABLED" or (saved is None and not self.config.channels):
                self.db.execute("DELETE FROM pending_consent WHERE public_key=?", (key,))
                return Reply("WYWO collection is off or has no default channels.")
            if feature == "wywo_all" and self.wywo.all_post_consent(key):
                return Reply("All-post mode is already set for your WYWO channels. WYWO MENTIONS returns to addressed replies.")
            hours = self._all_retention(key) if feature == "wywo_all" else self.config.retention_hours
            prompt = (f"Save all posts I hear on your WYWO channels for up to {hours}h? !nohold skips. "
                      "Names unverified. CLEAR erases. Reply YES.")
        elif feature == "wywo":
            if not self.config.channels or self.config.hold_policy == "DISABLED":
                # A refusal leaves no question open, whatever stood before.
                self.db.execute("DELETE FROM pending_consent WHERE public_key=?", (key,))
                return Reply(
                    "Held replies are not being saved at this station: its operator has not set up a channel for it."
                )
            channels = ",".join(sorted(self.config.channels))
            explicit = self.config.hold_policy == "EXPLICIT_HOLD"
            policy_text = "Save !hold mentions" if explicit else "Auto-save @mentions"
            what = "!hold mentions" if explicit else "every @mention"
            kept = f"{self.config.retention_hours}h"
            # The same terms in three lengths. The plainest that fits one reply is sent:
            # what is saved, where, for how long, that some are missed, that sender names
            # are not checked, and the two commands that delete. A question is never cut
            # short: when even the shortest does not fit, it is refused below.
            wordings = (
                f"Save {what} of you on {channels} for {kept}? I may miss some. Names are unverified. "
                "CLEAR deletes, LEAVE quits. YES?",
                f"{policy_text} on {channels} {kept}? I may miss some. Names unverified. CLEAR deletes, LEAVE quits. YES?",
                f"{policy_text} on {channels} {kept}? Partial RX. Names unverified. CLEAR deletes, LEAVE exits. YES?",
            )
            selected = self.wywo.saved_channels(key)
            if selected is not None and set(selected) != set(self.config.channels):
                policy = f"save !hold mentions {kept}?" if explicit else f"save @mentions {kept}?"
                wordings = (f"WYWO CHANNELS: {policy} May miss some. Names unverified. CLEAR erases. LEAVE exits. YES?",)
            prompt = next((text for text in wordings if len(text.encode()) <= PAYLOAD_BYTES), wordings[-1])
        else:
            hours = self.config.link_hours
            prompt = (
                f"Save counts of your msgs, signal ranges and reply ACKs for up to {span(hours)}? "
                "LINK OFF deletes. Reply YES within 10 min."
            )
            consent = self.link.consent(key)
            if consent and hours > consent["hours"]:
                prompt = (f"Clear old history and save msg counts, signal ranges and reply ACKs "
                          f"up to {span(hours)}? LINK OFF deletes. YES within 10 min.")
        if len(prompt.encode()) > PAYLOAD_BYTES:
            self.db.execute("DELETE FROM pending_consent WHERE public_key=?", (key,))
            return Reply(
                "This sign-up question does not fit in one message. Ask the operator to shorten the list of channels."
            )
        terms = self.terms(key, feature)
        stored_feature = "wywo" if feature == "wywo_all" else feature
        if standing:
            # Asking again restarts the ten minutes, as it always has.
            self.db.execute("UPDATE pending_consent SET expires=? WHERE public_key=?", (now + 600, key))
        else:
            self.db.execute(
                "INSERT INTO pending_consent VALUES(?,?,?,?,?)",
                (key, stored_feature, terms, now, now + 600),
            )
        # The reply says what it asks. Only this reply, once delivered, lets YES count,
        # and only for the question as it was put. "Switched off" and other answers to
        # REG or LINK ON ask nothing.
        return Reply(prompt, consent=(stored_feature, terms))

    def confirm(self, key, now):
        row = self.db.execute("SELECT * FROM pending_consent WHERE public_key=?", (key,)).fetchone()
        if not row:
            return None
        self.db.execute("DELETE FROM pending_consent WHERE public_key=?", (key,))
        feature = self.consent_scope(row["feature"], row["terms"])
        if (
            not row["created"] <= now < row["expires"]
            or self.terms(key, feature) != row["terms"]
            or not getattr(self.config, row["feature"])
        ):
            return None
        if feature == "wywo_all":
            if self.wywo.all_posts_available is False:
                return Reply("The receiver cannot save all posts right now. Ask again with WYWO ALL.")
            if self.wywo.saved_channels(key) is None:
                self.wywo.register(key, now)
            self.wywo.set_all_posts(key, True, now)
            if self.db.execute("SELECT paused FROM registrations WHERE public_key=?", (key,)).fetchone()[0]:
                return Reply("All posts are on for your WYWO channels. Saving stays paused. RESUME starts. WYWO MENTIONS switches back.")
            return Reply("All posts are on for your WYWO channels. !nohold skips. ? reads. WYWO MENTIONS switches back. PAUSE stops saving.")
        if feature == "wywo":
            self.wywo.register(key, now)
            if self.wywo.all_post_consent(key):
                return Reply("Your all-post registration is renewed. ? reads, PAUSE stops saving, and WYWO MENTIONS switches to mentions.")
            return Reply(
                "You are signed up. ? reads held replies. PAUSE stops saving new ones, CLEAR deletes them, "
                "LEAVE signs you out."
            )
        self.link.enable(key, now)
        return Reply("Link history is on. LINK HIST shows it, LINK OFF deletes it.")

    def unanswered_yes(self, key, now):
        """What to say to a YES that cannot be accepted, so it is not met with silence.

        Nothing is confirmed, enabled or stored here. A question whose delivery
        was never confirmed stays unconfirmed.
        """
        row = self.db.execute(
            "SELECT feature,terms FROM pending_consent WHERE public_key=? AND created<=? AND expires>?",
            (key, now, now),
        ).fetchone()
        if row and getattr(self.config, row["feature"]):
            # The question is withdrawn with this answer, so one question gets one
            # answer whichever way it goes. Asking again starts a fresh one.
            with self.atomic():
                self.db.execute("DELETE FROM pending_consent WHERE public_key=?", (key,))
            again = CONSENT_COMMANDS[self.consent_scope(row["feature"], row["terms"])]
            return Reply(f"Your YES came before I knew my question had reached you, so it does not count. "
                         f"Send {again} again and answer that one."), True
        if self.chatting is not None and self.chatting(key):
            # Someone who is chatting with the on-board model most likely answered it. Every
            # spelling of YES is the consent word and never reaches the model.
            return Reply(YES_IN_CHAT), False
        asks = " or ".join(text for text, enabled in (("LINK ON (link history)", self.config.linkiq),
                                                      ("REG (held channel replies)", self.config.wywo)) if enabled)
        if not asks:
            return None, False
        return Reply(fit(f"No question is open for your YES (they lapse after 10 min). Send {asks}.",
                         f"No question is open for your YES. Send {asks}.")), False

    def help_text(self):
        config = self.config
        # A limit this tight decides what a person can do next, so it is stated before
        # the topics are described when both do not fit one reply.
        tight = config.effective_dm_cooldown >= 30 or min(config.user_per_10m, config.global_per_10m) <= 6
        return features.help_menu(config, limit_phrase(config), tight)

    def tour_intro(self):
        """The first message of the tour, or None where this station has no tour (features.tour_room)."""
        return features.tour_intro(self.config, limit_phrase(self.config))

    def tour_pages(self, welcome=False):
        """The tour's messages after the introduction. See mesh_edge/tour.py for how they are sent."""
        return features.tour_pages(self.config, limit_phrase(self.config), welcome)

    def dispatch(self, event, mesh_summary=MESH_UNAVAILABLE):
        if (
            self.config.mode not in MODES
            or event.get("type") != "dm"
            or event.get("verified") is not True
        ):
            return None
        key = event.get("public_key")
        if (
            not isinstance(key, str)
            or not re.fullmatch(r"[0-9a-f]{64}", key)
            or key not in self.config.users
            or not printable(event.get("request_id"), 128)
        ):
            return None
        command = parse_command(event.get("text"))
        if command is None:
            return None
        now = self.clock()
        identity = key, event["request_id"]
        if identity in self.seen:
            return None
        self.prune()
        with self.atomic():
            reply = self._command(command, key, event, mesh_summary, now)
        if command != "LEAVE":
            self.seen[identity] = True
            if len(self.seen) > 1024:
                self.seen.popitem(last=False)
        return reply

    def _command(self, command, key, event, mesh_summary, now):
        if command == "LEAVE":
            self.delete_user(key)
            return Reply("You are signed out. Everything I kept about you is deleted: registration, "
                         "held replies, link history.")
        if command.startswith("WYWO DEL "):
            return self.wywo.change_channel(key, command.split()[2], add=False, now=now)
        if command == "WYWO MENTIONS":
            self.wywo.set_all_posts(key, False, now)
            return Reply("All-post saving is off. Your previous mention rules apply. Previously held posts remain available with ?.")
        if command == "CLEAR":
            self.wywo.clear(key)
            self.db.execute(
                "UPDATE registrations SET collect_since=? WHERE public_key=?",
                (now, key),
            )
            return Reply("Held replies cleared.")
        if command == "LINK OFF":
            self.link.disable(key)
            self.db.execute(
                "DELETE FROM pending_consent WHERE public_key=? AND feature='linkiq'",
                (key,),
            )
            return Reply("Link history disabled and deleted.")
        if command == "PAUSE":
            self.db.execute("DELETE FROM channel_trial_grants WHERE public_key=?", (key,))
            self.db.execute(
                "DELETE FROM pending_consent WHERE public_key=? AND feature='wywo'",
                (key,),
            )
            paused = self.db.execute(
                "UPDATE registrations SET paused=1 WHERE public_key=?", (key,)).rowcount
            return Reply("Paused: no new replies will be saved for you. RESUME turns saving back on." if paused
                         else "You are not signed up for held replies, so nothing is being saved for you.")
        if command == "YES":
            return self.confirm(key, now)
        # Include the physical reception of a recognized help request when the
        # sender previously opted in. Revoke/delete paths above never add data.
        obs = correlate(event) if self.config.linkiq else None
        if obs is not None:
            self.link.observe(event, obs, now)
        if command == "HELP":
            return Reply(self.help_text())
        if command == "TOUR":
            # The introduction. The messages that follow are sent by mesh_edge/tour.py. Where
            # the reply limits leave no room for a tour, the HELP line is the whole answer.
            return Reply(self.tour_intro() or self.help_text())
        if command == "HELP LINK" and self.config.linkiq:
            return Reply(features.HELP_LINK)
        if command == "HELP WYWO" or command.startswith("HELP WYWO "):
            return Reply(self.wywo_help(command)) if self.config.wywo else self.off("WYWO")
        if command == "HELP MESH" and self.config.meshdiag:
            return Reply(features.HELP_MESH)
        if command == "HELP PING" and self.config.linktest_live in ("dm", "#bot"):
            return Reply(features.HELP_PING)
        if command == "HELP CHAT":
            return Reply(features.HELP_CHAT if features.services(self.config)["chat"] else features.HELP_CHAT_OFF)
        if command.startswith("HELP "):
            return self.off(command.removeprefix("HELP "))
        if command == "MESH":
            return Reply(pack(mesh_summary)) if self.config.meshdiag else self.off("MESH")
        if command.startswith("LINK"):
            if not self.config.linkiq:
                return self.off("LINK")
            if command == "LINK ON":
                return self.request_consent(key, "linkiq", now)
            if command == "LINK HIST":
                return Reply(pack(self.link.history(key, now)))
            if command == "LINK ADVICE":
                return Reply(pack(self.link.advice(key, obs)))
            return Reply(pack(assess(command, obs, getattr(self.config, "snr_reference", None))))
        if not self.config.wywo:
            return self.off("WYWO")
        if command == "WYWO ALL":
            return self.request_consent(key, "wywo_all", now)
        if command.startswith("WYWO ADD "):
            return self.wywo.change_channel(key, command.split()[2], add=True, now=now)
        if command == "WYWO CHANNELS" or command.startswith("WYWO CHANNELS "):
            page = int(command.split()[2]) if command.count(" ") == 2 else 1
            return self.wywo.list_channels(key, page)
        if command == "WYWO TEST #TESTING":
            return self.wywo.trial_prompt(event)
        if command == "WYWO TEST":
            if not self._practice_enabled():
                return None
            if self.config.mode == "PILOT" and event.get("recipient_key") != self.config.pilot_companion_key:
                return None
            return self.wywo.practice(key, event["request_id"], now)
        if command == "REG":
            return self.request_consent(key, "wywo", now)
        if command == "RESUME":
            changed = self.db.execute(
                "UPDATE registrations SET paused=0, collect_since=? WHERE public_key=?",
                (now, key),
            ).rowcount
            if changed and self.wywo.all_post_consent(key):
                return Reply("Resumed all-post saving on your WYWO channels. !nohold still skips a post.")
            return Reply("Resumed: channel replies to you are being saved again." if changed
                         else "You are not signed up for held replies. REG signs you up (it asks first).")
        return self.wywo.retrieve(key, now)

    def held_summary(self, key):
        """What a plain question about messages is told: how many replies wait and how to read them.

        Nothing is read out, delivered or changed here. `?` does that.
        """
        config = self.config
        registered, waiting = self.wywo.waiting(key, self.clock())
        if waiting:
            return f"Messages: {waiting} held for you. Send ? to read {'it' if waiting == 1 else 'the first'}."
        if registered:
            return "Messages: none held for you right now."
        if config.hold_policy == "DISABLED" or not (config.channels or config.trial_channel):
            return "Messages: none. Held replies are not being saved at this station right now."
        return ("Messages: none. You are not signed up for held replies: REG signs you up (it asks first). "
                "HELP WYWO explains.")

    def wywo_help(self, command="HELP WYWO"):
        config = self.config
        explicit = config.hold_policy == "EXPLICIT_HOLD"
        if command == "HELP WYWO MODE":
            if config.hold_policy == "DISABLED":
                return "WYWO saving is off. WYWO MENTIONS switches back to mentions. ? reads previously held posts."
            return (
                "WYWO ALL then YES saves watched posts I hear, including unaddressed posts. "
                "!nohold skips. WYWO MENTIONS switches back."
            )
        if command == "HELP WYWO CHANNELS":
            # Where replies are held from, and the word a sender uses to change that.
            marker = "Replies need !hold." if explicit else "!nohold in a reply skips it."
            return fit(
                f"WYWO CHANNELS lists watched channels. WYWO ADD #name adds one, WYWO DEL #name removes one. {marker}",
                "WYWO CHANNELS lists watched channels. WYWO ADD #name adds one, WYWO DEL #name removes one.")
        if command == "HELP WYWO MORE":
            return ("? reads a held reply, M reads the rest. PAUSE/RESUME saving. CLEAR deletes them. "
                    "LEAVE deletes all I keep about you.")
        practice = self._practice_enabled()
        if command == "HELP WYWO TRIAL":
            if practice and config.trial_channel:
                return ("Practice: WYWO TEST, then ?. On air: WYWO TEST #testing gives a line. "
                        "Post it in #testing within 10 min, then send ?.")
            if config.trial_channel:
                return "WYWO TEST #testing gives you a line. Post it in #testing within 10 min, then send ? to read it back."
            if practice:
                return "Send WYWO TEST for a private practice reply. When my answer arrives, send ? to read it."
            return "WYWO practice is off on this station."

        # Each further page is named by the whole command that opens it.
        pages = "HELP WYWO MORE, HELP WYWO MODE, HELP WYWO CHANNELS" + (
            ", HELP WYWO TRIAL" if practice or config.trial_channel else "")
        if config.hold_policy == "DISABLED" or not (config.channels or config.trial_channel):
            intros = ("While You Were Out is not saving at this station. ? reads what was held.",
                      "WYWO is not saving at this station. ? reads what was held.",
                      "WYWO is not saving here. ? reads what was held.")
        elif explicit:
            intros = ("While You Were Out: I hold channel replies that @mention you with !hold. REG signs up, ? reads.",
                      "WYWO holds channel replies that @mention you with !hold. REG signs up, ? reads.",
                      "WYWO holds replies that @mention you with !hold. REG, then ?.",
                      "WYWO holds !hold replies to you. REG, then ?.")
        else:
            intros = ("While You Were Out: I hold channel replies that @mention you. REG signs up, ? reads.",
                      "WYWO holds channel replies that @mention you. REG signs up, ? reads.",
                      "WYWO holds replies that @mention you. REG, then ?.")
        return fit(*(f"{intro} {pages}" for intro in intros))

    @staticmethod
    def off(family):
        """A command for a feature this station has switched off gets an answer, not silence."""
        subject = {"LINK": "LINK (link reports) is", "MESH": "MESH (network report) is",
                   "WYWO": "Held replies (WYWO) are", "PING": "PING (link tests) is"}[family]
        return Reply(f"{subject} switched off on this station. HELP lists what is on.")

    def _practice_enabled(self):
        config = self.config
        return len(config.users) == 1 and (
            config.mode == "SHADOW"
            or (config.mode == "PILOT" and config.live_commands and config.operator_approved)
        )

    def aggregates(self):
        self.prune()
        db = self.db
        oldest = db.execute("SELECT min(created) FROM held_messages").fetchone()[0]
        return {
            "registrations": db.execute("SELECT count(*) FROM registrations").fetchone()[0],
            "held": db.execute("SELECT count(*) FROM held_messages").fetchone()[0],
            "oldest_held_hours": round((self.clock() - oldest) / 3600, 2)
            if oldest is not None
            else None,
            "expired": db.execute("SELECT coalesce(sum(count),0) FROM wywo_expirations").fetchone()[
                0
            ],
            "link_opt_ins": db.execute("SELECT count(*) FROM link_consent").fetchone()[0],
            "link_counts": {"direct": 0, "relayed": 0, "unknown": 0}
            | dict(
                db.execute("""
                SELECT metric,sum(n) FROM link_metric_buckets
                WHERE metric IN ('direct','relayed','unknown') GROUP BY metric
            """)
            ),
            "link_distributions": [
                dict(row)
                for row in db.execute("""
                SELECT metric,bin,sum(n) AS n FROM link_metric_buckets
                WHERE metric IN ('snr','rssi','hops','ack') GROUP BY metric,bin ORDER BY metric,bin
            """)
            ],
        }
