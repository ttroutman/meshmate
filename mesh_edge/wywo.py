"""Collect public posts within each recipient's consented watches."""

import hashlib
import re
from dataclasses import dataclass

from .wywo_channels import MAX_CHANNELS, all_post_text

PAYLOAD_BYTES = 120
# This reserved label cannot be configured as a MeshCore channel.
PRACTICE_SOURCE = "Local practice"
PRACTICE_SECONDS = 15 * 60
MENTION = re.compile(r"^@\[([^\[\]\r\n]{1,48})\](?=$|[\s,:;.!?])")
# Accept a control at a message boundary; punctuation inside a quote, URL, or
# code fragment does not make the incidental string an instruction.
HOLD = re.compile(r"^[\s,:;.!?-]*!hold(?=$|[\s,:;.!?-])|(?<=\s)!hold[.!]?\s*$", re.I)
NEGATED_TRAILING_HOLD = re.compile(r"(?:\bdo not|\bdon['’]t|\bnever|\bno)\s+!hold[.!]?\s*$", re.I)
NOHOLD = re.compile(r"!nohold(?!\w)", re.I)


@dataclass(frozen=True)
class Reply:
    text: str
    held_id: int | None = None
    next_offset: int | None = None
    opens_channel_trial: bool = False
    # Set only on a consent question: (feature, terms). No other reply can make YES count.
    consent: tuple | None = None
    # A queued quote can become stale if a previous page's ACK arrives while it waits.
    held_offset: int = 0


def pack(text, limit=PAYLOAD_BYTES):
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    return encoded[: limit - 3].decode("utf-8", "ignore") + "…"


def printable(value, max_bytes):
    if not isinstance(value, str) or not value or not value.isprintable():
        return False
    try:
        return len(value.encode("utf-8")) <= max_bytes
    except UnicodeEncodeError:
        return False


SCHEMA = """
CREATE TABLE IF NOT EXISTS registrations (
    public_key TEXT PRIMARY KEY, alias TEXT NOT NULL, paused INTEGER NOT NULL,
    hold_policy TEXT NOT NULL, retention_hours INTEGER NOT NULL, collect_since REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS subscriptions (
    public_key TEXT NOT NULL, channel TEXT NOT NULL, PRIMARY KEY(public_key, channel)
);
CREATE TABLE IF NOT EXISTS wywo_all_posts (
    public_key TEXT PRIMARY KEY REFERENCES registrations(public_key) ON DELETE CASCADE,
    since REAL NOT NULL
) WITHOUT ROWID;
-- Separate metadata keeps the original subscription rows writable on rollback.
CREATE TABLE IF NOT EXISTS subscription_starts (
    public_key TEXT NOT NULL, channel TEXT NOT NULL, since REAL NOT NULL,
    PRIMARY KEY(public_key,channel)
) WITHOUT ROWID;
CREATE TRIGGER IF NOT EXISTS remove_subscription_start AFTER DELETE ON subscriptions
BEGIN
    DELETE FROM subscription_starts WHERE public_key=OLD.public_key AND channel=OLD.channel;
END;
CREATE TABLE IF NOT EXISTS held_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT, public_key TEXT NOT NULL, state TEXT NOT NULL,
    expires INTEGER NOT NULL, created INTEGER NOT NULL, channel TEXT NOT NULL,
    sender TEXT NOT NULL, body TEXT NOT NULL, quote_offset INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS held_by_recipient ON held_messages(public_key, created);
CREATE TABLE IF NOT EXISTS held_seen (
    public_key TEXT NOT NULL, digest BLOB NOT NULL, expires INTEGER NOT NULL,
    PRIMARY KEY(public_key,digest)
);
-- Retain the original three-column ledger so earlier releases can still write
-- or clear it during rollback. Its age metadata follows every deletion.
CREATE TABLE IF NOT EXISTS held_seen_age (
    public_key TEXT NOT NULL, digest BLOB NOT NULL, created INTEGER NOT NULL,
    PRIMARY KEY(public_key,digest)
) WITHOUT ROWID;
CREATE TRIGGER IF NOT EXISTS remove_held_seen_age AFTER DELETE ON held_seen
BEGIN
    DELETE FROM held_seen_age WHERE public_key=OLD.public_key AND digest=OLD.digest;
END;
CREATE TABLE IF NOT EXISTS channel_trial_grants (
    public_key TEXT PRIMARY KEY, request_id TEXT NOT NULL,
    token TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL
);
"""


class WYWO:
    def __init__(self, db, config):
        self.db = db
        self.config = config
        self.available_channels = None
        self.all_posts_available = None
        db.executescript(SCHEMA)
        # Existing stations already have retained replies. Default those rows
        # to ordinary collection when installing support for a one-post trial.
        if "channel_trial" not in {row[1] for row in db.execute("PRAGMA table_info(held_messages)")}:
            db.execute("ALTER TABLE held_messages ADD COLUMN channel_trial INTEGER NOT NULL DEFAULT 0")
        if "all_post" not in {row[1] for row in db.execute("PRAGMA table_info(held_messages)")}:
            db.execute("ALTER TABLE held_messages ADD COLUMN all_post INTEGER NOT NULL DEFAULT 0")
        # Earlier writers stored only absolute expiry on a dedup entry. If the
        # entire group of entries at one recipient/expiry is still held, the
        # earliest retained body's creation time safely covers every hash in
        # the group. Delivered or ambiguous entries use the earliest possible
        # creation time under the 48-hour cap those writers had. Never invent a newer time.
        with db:
            db.execute("""
                WITH ledger AS (
                    SELECT public_key, expires, count(*) AS n FROM held_seen GROUP BY public_key, expires
                ), inbox AS (
                    SELECT public_key, expires, count(*) AS n, min(created) AS first_created
                    FROM held_messages GROUP BY public_key, expires
                )
                INSERT OR IGNORE INTO held_seen_age(public_key,digest,created)
                SELECT s.public_key, s.digest,
                       CASE WHEN inbox.n=ledger.n THEN inbox.first_created ELSE s.expires-48*3600 END
                FROM held_seen s JOIN ledger USING(public_key,expires) LEFT JOIN inbox USING(public_key,expires)
                WHERE NOT EXISTS (
                    SELECT 1 FROM held_seen_age a WHERE a.public_key=s.public_key AND a.digest=s.digest
                )
            """)

    def catalog(self):
        if self.available_channels is not None:
            return self.available_channels
        return set(self.config.channels) | ({self.config.trial_channel} if self.config.trial_channel else set())

    def saved_channels(self, key):
        if not self.db.execute("SELECT 1 FROM registrations WHERE public_key=?", (key,)).fetchone():
            return None
        return tuple(row[0] for row in self.db.execute(
            "SELECT channel FROM subscriptions WHERE public_key=? ORDER BY channel COLLATE NOCASE, channel", (key,)
        ))

    def active_watches(self, key):
        if not self.config.wywo or self.config.hold_policy == "DISABLED":
            return ()
        catalog = self.catalog()
        rows = self.db.execute(
            "SELECT s.channel FROM subscriptions s JOIN registrations r USING(public_key) "
            "WHERE s.public_key=? AND r.paused=0 ORDER BY s.channel", (key,)
        )
        return tuple(row[0] for row in rows if row[0] in catalog)

    def all_post_consent(self, key):
        return self.db.execute("SELECT since FROM wywo_all_posts WHERE public_key=?", (key,)).fetchone()

    def active_all_post_watches(self, key):
        row = self.db.execute("SELECT r.alias FROM registrations r JOIN wywo_all_posts a USING(public_key) "
                              "WHERE r.public_key=?", (key,)).fetchone()
        if not row or key not in self.config.users or row[0].casefold() != self.config.users[key].casefold():
            return ()
        return self.active_watches(key)

    def set_all_posts(self, key, enabled, now):
        if enabled:
            self.db.execute("INSERT OR IGNORE INTO wywo_all_posts VALUES(?,?)", (key, now))
        else:
            self.db.execute("DELETE FROM wywo_all_posts WHERE public_key=?", (key,))
        self.db.execute("DELETE FROM pending_consent WHERE public_key=? AND feature='wywo'", (key,))

    def list_channels(self, key, page):
        saved = self.saved_channels(key)
        if saved is None:
            return Reply("You have no WYWO watches. DM REG then YES to sign up.")
        if not saved:
            return Reply("Your WYWO channel list is empty. DM WYWO ADD #testing to watch a channel.")
        registration = self.db.execute(
            "SELECT paused,hold_policy,retention_hours FROM registrations WHERE public_key=?", (key,)
        ).fetchone()
        all_posts = bool(self.all_post_consent(key))
        title = "Your all-post watches" if all_posts else "Your watches"
        if self.config.hold_policy == "DISABLED":
            title = "Saving is off. " + title
        elif registration["paused"]:
            title = "Saving is paused. " + title
        catalog = self.catalog()
        names = [name if name in catalog else f"{name} (unavailable)" for name in saved]
        single = f"{title} include {', '.join(names)}."
        if len(single.encode()) <= PAYLOAD_BYTES:
            if page != 1:
                return Reply("There is one page. DM WYWO CHANNELS.")
            hours = min(registration["retention_hours"], self.config.retention_hours)
            explicit = "EXPLICIT_HOLD" in (registration["hold_policy"], self.config.hold_policy)
            rule = "Addressed replies need !hold." if explicit else "No !hold needed."
            if all_posts:
                rule = "All posts except !nohold."
            details = f"{single} {rule} Saved for up to {hours}h."
            return Reply(details if len(details.encode()) <= PAYLOAD_BYTES and self.config.hold_policy != "DISABLED" else single)
        # Reserve space for both page numbers and the next command before packing channel names.
        pages = [[]]
        for name in names:
            proposed = ", ".join(pages[-1] + [name])
            if pages[-1] and len(f"{title} (99/99) {proposed}. DM WYWO CHANNELS 99".encode()) > PAYLOAD_BYTES:
                pages.append([])
            pages[-1].append(name)
        if not 1 <= page <= len(pages):
            return Reply(f"There are {len(pages)} pages. DM WYWO CHANNELS to start.")
        suffix = f". DM WYWO CHANNELS {page + 1}" if page < len(pages) else "."
        return Reply(f"{title} ({page}/{len(pages)}) {', '.join(pages[page - 1])}{suffix}")

    def change_channel(self, key, requested, *, add, now):
        saved = self.saved_channels(key)
        if saved is None:
            return Reply("You have no WYWO watches. DM REG then YES to sign up.")
        choices = self.catalog() if add else saved
        matches = [name for name in choices if name.casefold() == requested.casefold()]
        if not matches:
            if add:
                return Reply(f"{requested} is unavailable. Choose a public channel installed on this station.")
            return Reply(f"{requested} was already off your WYWO list.")
        if len(matches) != 1:
            return Reply("That name matches multiple radio channels. Ask the operator to distinguish them.")
        name = matches[0]
        if add:
            if self.config.hold_policy == "DISABLED":
                return Reply("WYWO collection is switched off.")
            if name in saved:
                return Reply(f"{name} is already on your WYWO list.")
            if len(saved) >= MAX_CHANNELS:
                return Reply(f"Your list holds {MAX_CHANNELS} channels. Remove one with WYWO DEL before adding another.")
            self.db.execute("INSERT INTO subscriptions VALUES(?,?)", (key, name))
            self.db.execute("INSERT INTO subscription_starts VALUES(?,?,?)", (key, name, now))
            policy = self.db.execute("SELECT hold_policy, paused FROM registrations WHERE public_key=?", (key,)).fetchone()
            # The operator decides whether mentions need the marker. A channel the person adds follows the same rule.
            marker = "EXPLICIT_HOLD" in (policy[0], self.config.hold_policy)
            condition = "Addressed replies need !hold." if marker else "WYWO saves mentions addressed to you."
            if self.all_post_consent(key):
                condition = "WYWO saves all posts except !nohold."
            message = f"Added {name}. {condition}"
            if policy[1]:
                message += " Paused. DM RESUME to start."
        else:
            self.db.execute("DELETE FROM subscriptions WHERE public_key=? AND channel=?", (key, name))
            message = f"Removed {name}. Previously held replies are still available with ?."
        self.db.execute("DELETE FROM pending_consent WHERE public_key=? AND feature='wywo'", (key,))
        return Reply(message)

    def register(self, key, now):
        self.register_mentions(key, self.config.users[key], now, initial_channels=self.config.channels)

    def register_mentions(self, key, alias, now, *, initial_channels):
        """Install the terms accepted by one recipient, preserving any personal channel list."""
        first_signup = self.saved_channels(key) is None
        self.db.execute(
            "INSERT INTO registrations VALUES(?,?,0,?,?,?) ON CONFLICT(public_key) DO UPDATE SET "
            "alias=excluded.alias, paused=0, hold_policy=excluded.hold_policy, "
            "retention_hours=excluded.retention_hours, collect_since=excluded.collect_since",
            (
                key,
                alias,
                self.config.hold_policy,
                self.config.retention_hours,
                now,
            ),
        )
        if first_signup:
            self.db.executemany(
                "INSERT INTO subscriptions VALUES(?,?)",
                [(key, name) for name in set(initial_channels)],
            )

    def _address(self, text, recipients=None):
        if NOHOLD.search(text):
            return None, "", "sender opted out"
        match = MENTION.match(text)
        if not match or "@[" in text[match.end() :]:
            return None, "", "single explicit addressee required"
        alias = match[1].casefold()
        recipients = self.config.users if recipients is None else recipients
        keys = [key for key, name in recipients.items() if name.casefold() == alias]
        if len(keys) != 1:
            return None, "", "unknown or ambiguous addressee"
        return keys[0], text[match.end() :], None

    def collect(self, event, now, *, visitor=None):
        channel = event.get("channel")
        trial = self.config.trial_channel is not None and channel == self.config.trial_channel
        if (
            event.get("type") != "channel"
            or event.get("public_channel") is not True
            or not printable(channel, 40)
            or channel == PRACTICE_SOURCE
            # Earlier stations negotiate the one-use trial separately from their
            # catalog of channels that can be watched continuously.
            or (channel not in self.catalog() and not (trial and "trial_token" in event))
        ):
            return "channel outside collection policy"
        text = event.get("text")
        sender = event.get("sender")
        packet = event.get("packet_id")
        valid_text = all_post_text(text) if event.get("all_posts") is True else printable(text, 512)
        if not valid_text or not printable(sender, 48) or not printable(packet, 128):
            return "missing or invalid message fields"
        if NOHOLD.search(text):
            return "sender opted out"
        # The visitor desk supplies a single verified contact. Never combine it
        # with the approved handset's trial or all-post authority.
        if visitor is not None:
            if (any(name in event for name in ("trial_token", "watch_owner", "all_posts"))
                    or "timestamp" not in event
                    or (channel == "#testing" and re.match(r"^@\[[^\]]+\]\s+WYWO\s+[a-f0-9]{16}(?!\w)", text, re.I))):
                return "invalid visitor scope"
            recipient, alias = visitor
            key, body, reason = self._address(text, {recipient: alias})
            if reason:
                return reason
            return self.collect_for(event, key, body, now, all_post=False, alias=alias)
        key, body, reason = self._address(text)
        if trial and ("trial_token" in event or re.match(r"^@\[[^\]]+\]\s+WYWO\s+[a-f0-9]{16}(?!\w)", text, re.I)):
            if reason or "all_posts" in event or "watch_owner" in event:
                return "no matching channel trial"
            return self.collect_trial(event, key, body, now)
        if "trial_token" in event:
            return "no matching channel trial"
        owner = event.get("watch_owner")
        if "all_posts" in event or "watch_owner" in event:
            if (event.get("all_posts") is not True or not isinstance(owner, str) or owner not in self.config.users
                    or not re.fullmatch(r"[0-9a-f]{64}", owner)):
                return "invalid all-post scope"
            all_result = self.collect_for(event, owner, text, now, all_post=True)
            if reason or key == owner:
                return all_result
            # A second registered recipient can independently qualify for an addressed reply.
            addressed = self.collect_for(event, key, body, now, all_post=False)
            return "held" if all_result == "held" else addressed
        if reason:
            return reason
        return self.collect_for(event, key, body, now, all_post=False)

    def collect_for(self, event, key, body, now, *, all_post, alias=None):
        channel = event["channel"]
        row = self.db.execute(
            """
            SELECT r.*, max(r.collect_since, coalesce(t.since, r.collect_since)) AS earliest, a.since AS all_since
            FROM registrations r JOIN subscriptions s USING(public_key)
            LEFT JOIN subscription_starts t USING(public_key,channel)
            LEFT JOIN wywo_all_posts a ON a.public_key=r.public_key
            WHERE r.public_key=? AND s.channel=? AND r.paused=0
        """,
            (key, channel),
        ).fetchone()
        if alias is None:
            alias = self.config.users.get(key)
        if not row or not alias or row["alias"].casefold() != alias.casefold():
            return "no active recipient consent for channel"
        policies = {row["hold_policy"], self.config.hold_policy}
        if not policies <= {"EXPLICIT_HOLD", "APPROVED_MENTIONS"}:
            return "collection disabled"
        # A normalized event may carry an older verified observation time in a replay.
        if all_post and row["all_since"] is None:
            return "no all-post consent"
        earliest = max(row["earliest"], row["all_since"]) if all_post else row["earliest"]
        created = event.get("timestamp", None if all_post else now)
        if type(created) not in (int, float) or not earliest <= created <= now:
            return "invalid reception time"
        hours = min(row["retention_hours"], self.config.retention_hours, 72)
        expires = int(created) + 3600 * hours
        if expires <= now:
            return "expired observation"
        return self._hold(key, channel, event["sender"], event["text"], body, event["packet_id"], created, expires,
                          require_marker=not all_post and "EXPLICIT_HOLD" in policies,
                          all_post=all_post)

    def trial_prompt(self, event):
        key, token = event["public_key"], event.get("trial_token")
        if (self.config.mode != "PILOT" or self.config.trial_channel != "#testing"
                or event.get("recipient_key") != self.config.pilot_companion_key
                or not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{16}", token)):
            return None
        self.db.execute("DELETE FROM channel_trial_grants WHERE public_key=?", (key,))
        if self.db.execute("SELECT 1 FROM held_messages WHERE public_key=?", (key,)).fetchone():
            return Reply("Test skipped: read your held replies first (send ?).")
        alias = self.config.users[key]
        if not printable(alias, 48):
            return Reply("This trial needs a sender label within 48 UTF-8 bytes. Ask the operator to check your alias.")
        return Reply(f"Post in #testing within 10 min, then DM ?: @[{alias}] WYWO {token}",
                     opens_channel_trial=True)

    def trial_handoff(self, event):
        self.db.execute(
            "INSERT OR REPLACE INTO channel_trial_grants VALUES(?,?,?,?,?)",
            (event["public_key"], event["request_id"], event["trial_token"],
             event["received_at"], event["received_at"] + 600),
        )

    def collect_trial(self, event, key, body, now):
        token, created = event.get("trial_token"), event.get("timestamp")
        grant = self.db.execute(
            "SELECT * FROM channel_trial_grants WHERE public_key=?", (key,)
        ).fetchone()
        if (self.config.mode != "PILOT" or event.get("public_key") != key
                or event.get("recipient_key") != self.config.pilot_companion_key
                or not grant or token != grant["token"]
                or type(created) not in (int, float) or not grant["created"] <= created <= now < grant["expires"]
                or event["sender"] != self.config.users[key]
                or event["text"] != f"@[{self.config.users[key]}] WYWO {token}"
                or not re.fullmatch(r"[0-9a-f]{64}", event["packet_id"])):
            return "no matching channel trial"
        self.db.execute("DELETE FROM channel_trial_grants WHERE public_key=?", (key,))
        return self._hold(key, event["channel"], event["sender"], event["text"], body,
                          event["packet_id"], created, int(created) + PRACTICE_SECONDS,
                          require_marker=False, trial=True)

    def practice(self, key, request_id, now):
        """The one-handset command supplies only a verified key and request identifier."""
        spacing = self.config.effective_dm_cooldown
        if min(self.config.user_per_10m, self.config.global_per_10m) == 1:
            spacing = max(spacing, 600)
        if spacing >= PRACTICE_SECONDS or self.config.global_per_day == 1:
            return Reply("Practice needs two replies within 15 minutes. Current RF limits would expire the sample first.")
        rows = self.db.execute("SELECT channel FROM held_messages WHERE public_key=?", (key,))
        sources = {row["channel"] for row in rows}
        if sources - {PRACTICE_SOURCE}:
            return Reply("Practice skipped: you already have held replies. Send ? to read them.")
        if sources:
            return Reply("Your practice reply is already waiting. Send ? to read it.")
        text = f"@[{self.config.users[key]}] OK"
        target, body, reason = self._address(text)
        if reason or target != key:
            return None
        result = self._hold(key, PRACTICE_SOURCE, "G3", text, body, request_id, now,
                            int(now) + PRACTICE_SECONDS, require_marker=False)
        if result != "held":
            return None
        when = f" after {spacing}s" if spacing else ""
        return Reply(f"Practice: I am holding a sample reply for you for 15 min. Send ?{when} to read it. "
                     "Nothing was posted or signed up.")

    def _hold(self, key, channel, sender, text, body, packet, created, expires, *, require_marker, trial=False,
              all_post=False):
        if NEGATED_TRAILING_HOLD.search(body):
            return "sender opted out"
        if require_marker and not HOLD.search(body):
            return "affirmative hold marker required"
        if not body.strip() or (not all_post and not any(c.isalnum() for c in HOLD.sub("", body))):
            return "empty addressed reply"
        digest = hashlib.sha256((channel + "\0" + packet).encode()).digest()
        if self.db.execute(
            "SELECT 1 FROM held_seen WHERE public_key=? AND digest=?", (key, digest)
        ).fetchone():
            return "duplicate reception"
        count = self.db.execute(
            "SELECT count(*) FROM held_messages WHERE public_key=?", (key,)
        ).fetchone()[0]
        if count >= 20:
            return "recipient item limit reached"
        self.db.execute("INSERT INTO held_seen VALUES(?,?,?)", (key, digest, expires))
        self.db.execute("INSERT INTO held_seen_age VALUES(?,?,?)", (key, digest, int(created)))
        self.db.execute(
            """
            INSERT INTO held_messages(public_key,state,created,expires,channel,sender,body,channel_trial,all_post)
            VALUES(?,'HELD',?,?,?,?,?,?,?)
        """,
            (key, int(created), expires, channel, sender, text, int(trial), int(all_post)),
        )
        return "held"

    def waiting(self, key, now):
        """(registered, replies ready to read) for one person, by the rule retrieve() uses. Changes nothing."""
        registered = self.db.execute("SELECT 1 FROM registrations WHERE public_key=?", (key,)).fetchone()
        rows = self.db.execute(
            """
            SELECT state FROM held_messages WHERE public_key=? AND expires>?
            AND (channel=? OR channel_trial=1 OR ?)
            ORDER BY channel_trial DESC,(channel=?) DESC,created,id LIMIT 20
        """,
            (key, now, PRACTICE_SOURCE, bool(registered), PRACTICE_SOURCE),
        ).fetchall()
        return bool(registered), sum(row["state"] in ("HELD", "UNKNOWN_DELIVERY") for row in rows)

    def retrieve(self, key, now):
        registered = self.db.execute("SELECT 1 FROM registrations WHERE public_key=?", (key,)).fetchone()
        rows = self.db.execute(
            """
            SELECT * FROM held_messages WHERE public_key=? AND expires>?
            AND (channel=? OR channel_trial=1 OR ?)
            ORDER BY channel_trial DESC,(channel=?) DESC,created,id LIMIT 20
        """,
            (key, now, PRACTICE_SOURCE, bool(registered), PRACTICE_SOURCE),
        ).fetchall()
        if not rows and not registered:
            return Reply("You are not signed up for held replies. REG signs you up (it asks first). "
                         "HELP WYWO explains.")
        if any(row["state"] in ("SELECTED", "IN_FLIGHT") for row in rows):
            return None
        available = [row for row in rows if row["state"] in ("HELD", "UNKNOWN_DELIVERY")]
        if not available:
            return Reply("No held replies.")
        row = available[0]
        offset = row["quote_offset"]
        header = f"{len(available)} held. {row['channel']} {row['sender']}? “"
        if row["all_post"]:
            header = f"{len(available)} held. {row['channel']} post ({row['sender']}) “"
        footer = "”" + (" More: M" if len(available) > 1 else "")
        if row["channel"] == PRACTICE_SOURCE:
            header, footer = "Local test “", "”"
        body = row["body"][offset:]
        if row["all_post"]:
            # Radio replies are one printable line. Keep a 1:1 character mapping for pagination.
            body = body.translate(str.maketrans("\r\n\t\u200d", "    "))
        if len((header + body + footer).encode()) <= PAYLOAD_BYTES:
            return Reply(header + body + footer, row["id"], held_offset=offset)
        footer = "…” M"
        room = PAYLOAD_BYTES - len((header + footer).encode())
        chunk = body.encode()[:room].decode("utf-8", "ignore")
        return Reply(header + chunk + footer, row["id"], offset + len(chunk), held_offset=offset)

    def clear(self, key):
        self.db.execute("DELETE FROM channel_trial_grants WHERE public_key=?", (key,))
        self.db.execute("DELETE FROM held_messages WHERE public_key=?", (key,))
        self.db.execute("DELETE FROM held_seen WHERE public_key=?", (key,))

    def leave(self, key):
        self.clear(key)
        self.db.execute("DELETE FROM wywo_all_posts WHERE public_key=?", (key,))
        self.db.execute("DELETE FROM subscriptions WHERE public_key=?", (key,))
        self.db.execute("DELETE FROM registrations WHERE public_key=?", (key,))
