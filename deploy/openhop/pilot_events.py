"""Scoped command, channel and ACK subscription for the installed openHop companion bridge."""

import base64
from collections import OrderedDict, deque
import contextvars
import hashlib
import hmac
import json
import math
import secrets
import queue
import re
import threading
import time
from dataclasses import dataclass


if __package__ == "repeater.web":
    from .wywo_channels import MAX_CHANNELS, all_post_text, channel_command, public_channel_name
    from .pilot_requests import REPATH_SECONDS, Messages, RequestGrants, ReturnPath, message_id, saved_route
    from .bot_events import BOT_TAG, BotIngress, command as bot_command, public_command
    from .visitor_events import VisitorIngress, scope as visitor_scope
else:
    from mesh_edge.wywo_channels import MAX_CHANNELS, all_post_text, channel_command, public_channel_name
    from deploy.live.pilot_requests import REPATH_SECONDS, Messages, RequestGrants, ReturnPath, message_id, saved_route
    from deploy.openhop.bot_events import BOT_TAG, BotIngress, command as bot_command, public_command
    from deploy.openhop.visitor_events import VisitorIngress, scope as visitor_scope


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
        "HELP WYWO",
        "HELP WYWO CHANNELS",
        "HELP WYWO MODE",
        "HELP WYWO MORE",
        "HELP WYWO TRIAL",
        "HELP MESH",
        "HELP PING",
        "HELP CHAT",
        "TOUR",
    )
)
# What people type for a command that exists. Looked up once, after case, spacing
# and closing punctuation are set aside and before anything is read as a question.
# The worker holds the same table (mesh_edge/commands.py). Tests keep the two equal.
# Verbs that deliver or delete stored messages have no aliases, and "ok" is not
# consent: it is what people say to end a conversation.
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
# for consent starts four more transmissions. The worker holds the same set.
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


_receiving = contextvars.ContextVar("pilot_rf_received", default=None)
_sessions = {}
_lock = threading.Lock()
ACK_SLOTS = 16  # per role, including matching receipts waiting to leave the station
ACK_SECONDS = 180
_ack_counts = {"ack_registration_failures": 0, "ack_drops": 0}
KEY = re.compile(r"[a-f0-9]{64}")
MENTION = re.compile(r"^@\[([^\[\]\r\n]{1,48})\](?=$|[\s,:;.!?])")
HOLD = re.compile(r"^[\s,:;.!?-]*!hold(?=$|[\s,:;.!?-])|(?<=\s)!hold[.!]?\s*$", re.I)


def _approved_channel(name):
    return isinstance(name, str) and (name == "Public" or re.fullmatch(r"#[\w-]{1,24}", name))


def _public_key(name):
    # Installed MeshCore DEFAULT_PUBLIC_CHANNEL_SECRET and hashtag key derivation.
    if name == "Public":
        return base64.b64decode("izOH6cXN6mrJ5e26oRXNcg==")
    return hashlib.sha256(name.encode("utf8")).digest()[:16]


def _shadow_command(text, name):
    """Release only the verb. No free text or other DM is part of the shadow feed."""
    if not text.isascii() or not text.isprintable() or len(text) > 128:
        return None
    rest = " ".join(text.casefold().split()).removeprefix("!").lstrip()
    mention, end, tail = rest.partition("]")
    if end and isinstance(name, str) and mention + end == f"@[{name.casefold()}]":
        rest = tail.lstrip(" ,:")
    head, _, tail = rest.partition(" ")
    if head.rstrip(",:") == "llm":
        rest = tail
    return {"ping": "LLM PING", "path": "LLM PATH"}.get(rest.strip("?!.,:"))


def measurement(value, low, high):
    return (
        value
        if type(value) in (int, float) and math.isfinite(value) and low <= value <= high
        else None
    )


def radio_profile(dispatcher):
    """One label for the receiver and modulation a reading was taken with, or None.

    An operator's SNR reference names this label. A reference measured for one
    modulation is then never applied to a reading taken with another, and a
    reading with no label is never graded.

    These are the settings the driver reports. Its two single-value setters store a
    new value before the chip accepts it, so after a failed change the label can be
    ahead of the radio. The label is optional: nothing here may stop a reception.
    """
    try:
        radio = getattr(dispatcher, "radio", None)
        sf, bw, cr = (getattr(radio, name, None) for name in ("spreading_factor", "bandwidth", "coding_rate"))
    except Exception:
        return None
    if type(sf) is not int or type(cr) is not int or type(bw) not in (int, float):
        return None
    if 1 <= cr <= 4:
        cr += 4  # the driver also accepts the older index form of 4/5 to 4/8
    if not (5 <= sf <= 12 and 5 <= cr <= 8 and math.isfinite(bw) and 1000 <= bw <= 1000000 and bw == int(bw)):
        return None
    return f"sx1262:sf{sf}:bw{int(bw)}:cr{cr}"


@dataclass
class ReceiptSlot:
    expires: float
    acknowledged: bool = False


class FrameQueue(queue.Queue):
    """Prioritize matched receipts without borrowing places from commands or the other role."""

    def __init__(self, commands):
        super().__init__(maxsize=commands + 2 * ACK_SLOTS)
        self.commands = commands
        self.acks = deque()
        self.queued = {False: 0, True: 0}

    def pending_acks(self, visitor):
        with self.mutex:
            return self.queued[visitor]

    # Queue holds its mutex for these three hooks.
    def _qsize(self):
        return len(self.queue) + len(self.acks)

    def _put(self, event):
        if event.get("type") == "ack":
            visitor = event.get("visitor") is True
            if self.queued[visitor] >= ACK_SLOTS:
                raise queue.Full
            self.queued[visitor] += 1
            self.acks.append(event)
        elif len(self.queue) >= self.commands:
            raise queue.Full
        else:
            self.queue.append(event)

    def _get(self):
        if not self.acks:
            return self.queue.popleft()
        event = self.acks.popleft()
        self.queued[event.get("visitor") is True] -= 1
        return event


class Subscription:
    def __init__(self, bridge, peer, station, active, dispatcher=None, policy=None, *, linktest_shadow=False,
                 linktest_live=None, wywo_watches=False, wywo_all_posts=False, welcome=False, visitors=None,
                 visitor_wywo=False):
        self.active = active
        self.bridge = bridge
        self.peer = peer
        self.station = station
        self.overflow = threading.Event()
        self.tags = {}
        # The same for replies to visitors, in a table of their own: however many of them
        # wait for an acknowledgement, the approved handset's replies keep every place above.
        self.visitor_tags = {}
        self.grants = RequestGrants()
        self.messages = Messages()
        self.last_relayed_dm = None
        self._ack_hook = None
        self.receptions = OrderedDict()
        self.answered = OrderedDict()
        # The same for a visitor's message, in a table of its own so that no number of
        # visitors' messages can push out what is kept for the approved handset.
        self.others = OrderedDict()
        self.dispatcher = dispatcher
        policy = policy or {}
        self.full = policy.get("live_commands") is True and policy.get("mode") == "commands-v1"
        # The worker says at connect that this handset has not had its welcome. The first
        # message it then sends that may carry one gets the follow-ups, once per connection.
        self.welcome = self.full and welcome is True
        self.shadow = self.full and linktest_shadow is True
        self.name = policy.get("name")
        allowed = policy.get("linktest_live")
        self.bot = None
        self.bot_dm_grants = RequestGrants(self.grants.routes)
        if (self.full and isinstance(self.name, str) and self.name and
                (linktest_live == "dm" and allowed in ("dm", "#bot") or
                 linktest_live == "#bot" and allowed == "#bot")):
            self.bot = BotIngress(self, linktest_live, policy.get("linktest_other_bots", []))
        self.shadow_pending = threading.Event()
        self.queue = FrameQueue(16 + int(self.shadow))
        self.service_mode = policy.get("service_mode", "PILOT")
        self.deployment_digest = None
        if self.service_mode == "ENABLED":
            record = policy.get("deployment_review")
            if not self.full or not isinstance(record, str) or not record.strip():
                raise ValueError("reviewed deployment record required")
            self.deployment_digest = hashlib.sha256(record.encode()).hexdigest()
        elif self.service_mode != "PILOT":
            raise ValueError("invalid credential mode")
        hold_policy = policy.get("hold_policy", "EXPLICIT_HOLD")
        review = policy.get("community_review")
        self.automatic_mentions = (
            self.full
            and hold_policy == "APPROVED_MENTIONS"
            and isinstance(review, str)
            and bool(review.strip())
        )
        names = policy.get("channels", [])
        if (
            not isinstance(names, list)
            or len(names) > 4
            or not all(_approved_channel(n) for n in names)
        ):
            raise ValueError("invalid pilot channels")
        self.holds_enabled = self.full and hold_policy in ("EXPLICIT_HOLD", "APPROVED_MENTIONS")
        self.channel_keys = (
            {n: _public_key(n) for n in names}
            if self.holds_enabled
            else {}
        )
        self.trial_channel = policy.get("trial_channel")
        self.trial = None
        if self.trial_channel is not None:
            if not self.full or self.trial_channel != "#testing" or self.trial_channel in names:
                raise ValueError("invalid pilot trial channel")
            self.channel_keys[self.trial_channel] = _public_key(self.trial_channel)
        self.default_channels = tuple(names)
        self.watch_session = secrets.token_hex(16) if self.full and wywo_watches else None
        self.all_posts_negotiated = bool(self.watch_session and wywo_all_posts)
        self.watching = frozenset()
        self.all_post_watching = frozenset()
        if self.watch_session:
            self.channel_keys = ({self.trial_channel: _public_key(self.trial_channel)}
                                 if self.trial_channel else {})
        self.channel_hashes = {hashlib.sha256(k).digest()[0] for k in self.channel_keys.values()}
        self.alias = policy.get("alias")
        # People the station has not approved (visitor_events.py). On only when the policy
        # file names a stage and the worker asked for exactly that stage at connect, so a
        # worker and a station that disagree answer nobody new.
        self.visitors = None
        stage = policy.get("visitors", "off")
        listed = policy.get("visitor_keys", [])
        if (self.full and stage != "off" and isinstance(visitors, str)
                and visitors == visitor_scope(stage, listed)):
            self.visitors = VisitorIngress(self, stage, listed, canonical)
        # A visitor stage by itself grants no access to contacts' names or channel posts.
        self.visitor_wywo = bool(self.watch_session and self.holds_enabled and self.visitors
                                 and self.visitors.replies and policy.get("visitor_wywo") is True
                                 and visitor_wywo is True)
        self.visitor_watches = {}
        self.visitor_channels = frozenset()

    def on_raw(self, packet, data, analysis):
        # Only SX1262 frames marked at physical reception have this attribute.
        # No message lookup by timing/hash or fallback to cached radio readings.
        metrics = getattr(data, "edge_rx_metrics", None)
        if not isinstance(metrics, tuple) or len(metrics) != 2:
            return
        kind = packet.get_payload_type()
        payload = packet.get_payload()
        if kind in (2, 8) and packet.is_route_flood() and len(payload) >= 2:
            # A flooded copy of a DM exchange between this companion and one key, in either
            # direction: the DM, the PATH return that answered it, or a repeater's altered copy
            # of either. The first reply to a flooded DM waits until these have stopped
            # (pilot_requests.py, SETTLE_MIN).
            station, pair = bytes.fromhex(self.station[:2]), bytes(payload[:2])
            other = pair[1:] if pair[:1] == station else pair[:1] if pair[1:] == station else None
            if other == bytes.fromhex(self.peer[:2]):
                self.grants.heard_exchange()
                self.bot_dm_grants.heard_exchange()
            elif other is not None and self.visitors is not None:
                self.visitors.heard_exchange(other.hex())
        dm = kind == 2 and payload[:2] == bytes.fromhex(self.station[:2] + self.peer[:2])
        # A DM to this companion from another sender. Its reception is kept for five seconds
        # like the approved handset's, and only where a visitor's message is passed on.
        other = (not dm and self.visitors is not None and self.visitors.stage != "count"
                 and kind == 2 and payload[:1] == bytes.fromhex(self.station[:2]))
        bot_channel = self.bot and self.bot.scope == "#bot" and kind == 5 and payload and payload[0] == BOT_TAG
        if dm or other or bot_channel:
            route, hops = "unknown", None
            path_hashes = None
            if packet.is_route_flood():
                count = packet.get_path_hash_count()
                size = packet.get_path_hash_size()
                if size in (1, 2, 3) and len(packet.path) == count * size <= 64:
                    route, hops = ("direct" if count == 0 else "relayed"), count
                    if count:
                        path_hashes = [entry.hex() for entry in packet.get_path_hashes()]
            observation = dict(
                route=route,
                hops=hops,
                snr_db=measurement(metrics[1], -128, 127),
                rssi_dbm=measurement(metrics[0], -255, 0),
                reception_id=secrets.token_hex(16),
            )
            if path_hashes:
                observation["path_hashes"] = path_hashes
            profile = radio_profile(self.dispatcher)
            if profile:
                observation["profile"] = profile
            digest = packet.calculate_packet_hash().hex()
            if dm or other:
                # Raw copies arrive before deduplication. Match their complete
                # packet digest to the grant from the authenticated first DM.
                self.grants.observe_copy(digest, observation)
                self.bot_dm_grants.observe_copy(digest, observation)
                if self.visitors is not None:
                    self.visitors.observe_copy(digest, observation)
            if self.bot:
                self.bot.observe_copy(digest, observation)
                if bot_channel:
                    fields = public_command(payload, self.name, self.bot.muted)
                    if fields:
                        self.bot.begin(digest, observation, fields)
            if dm or other:
                self.remember(packet, observation)
        if kind == 5 and self.channel_keys and payload and payload[0] in self.channel_hashes:
            # The native group handler authenticates candidate PSKs. Record only
            # a matching *approved public* key, without decrypting any content.
            if len(payload) < 19 or (len(payload) - 3) % 16:
                return
            matched = [
                n
                for n, k in self.channel_keys.items()
                if (n != self.trial_channel or n in self.watching or n in self.visitor_channels or self.active_trial())
                and hashlib.sha256(k).digest()[0] == payload[0]
                and hmac.compare_digest(hmac.digest(k, payload[3:], "sha256")[:2], payload[1:3])
            ]
            if len(matched) == 1:
                self.remember(packet, matched[0])

    def remember(self, packet, observation):
        # Native Packet has fixed slots. read_from allocates an independent
        # bytearray path for every physical reception, including empty paths.
        # Pin this small object only; discarded frames must not retain payloads.
        now = time.monotonic()
        self.prune_receptions(now)
        if len(self.receptions) >= 64:
            self.receptions.popitem(last=False)
        self.receptions[id(packet)] = (
            now,
            packet.path,
            packet.calculate_packet_hash().hex(),
            observation,
        )

    def prune_receptions(self, now):
        self.grants.routes.prune(now)
        while self.receptions and next(iter(self.receptions.values()))[0] < now - 5:
            self.receptions.popitem(last=False)
        if self.last_relayed_dm:
            stamp, _, lifetime = self.last_relayed_dm
            if not 0 <= now - stamp < lifetime:
                self.last_relayed_dm = None

    def peer_dm(self, packet):
        payload = packet.get_payload()
        return (packet.get_payload_type() == 2
                and payload[:2] == bytes.fromhex(self.station[:2] + self.peer[:2]))

    async def receive(self, packet):
        saved = self.receptions.pop(id(packet), None)
        capture = None
        if saved and saved[1] is packet.path and 0 <= time.monotonic() - saved[0] <= 5:
            capture = (self, saved[2], saved[3], packet.is_route_direct(), saved[0])
        mine = self.peer_dm(packet)
        # In the stages where a visitor is answered, a later copy of a visitor's message that
        # was given its reply is set aside the same way. Where nobody new is answered, what
        # the companion does with a stranger's message stays exactly as it was.
        theirs = (not mine and self.visitors is not None and self.visitors.replies
                  and packet.get_payload_type() == 2
                  and packet.get_payload()[:1] == bytes.fromhex(self.station[:2]))
        digest = packet.calculate_packet_hash() if mine or theirs else None
        now = time.monotonic()
        while self.answered and next(iter(self.answered.values()))[0] <= now:
            self.answered.popitem(last=False)
        while self.others and next(iter(self.others.values()))[0] <= now:
            self.others.popitem(last=False)
        if mine and digest in self.answered:
            # A later copy of a DM this companion has already answered. MeshCore
            # nodes answer the first copy only. Answering each copy of a flood
            # sends one path return per copy, and the sender keeps the last,
            # which is the slowest route. The raw observer still sees every copy.
            return self.answered[digest][1]
        if theirs and digest in self.others and self.visitors.accepted(digest.hex()):
            # The text handler publishes a message on a task of its own, so whether a
            # visitor's message was given its reply is known only after the first copy has
            # returned. It is asked here, when a later copy arrives.
            return self.others[digest][1]
        token = _receiving.set(capture)
        try:
            result = await self.bridge.process_received_packet(packet)
        finally:
            _receiving.reset(token)
        if digest is not None and getattr(result, "authenticated", False) is True:
            table = self.answered if mine else self.others
            if digest not in table:
                if len(table) >= 64:
                    table.popitem(last=False)
                # Later copies are still consumed here, never forwarded, as before.
                table[digest] = (now + 60, type(result).consumed())
        return result

    def channel_slot(self, name):
        # Multiple identically named slots cannot disambiguate the native group callback.
        slots = []
        for i in range(self.bridge.channels.max_channels):
            ch = self.bridge.get_channel(i)
            if ch and ch.name == name:
                slots.append((i, ch.secret))
        if len(slots) != 1:
            return None
        idx, secret = slots[0]
        expected = _public_key(name)
        if (idx == 0) != (name == "Public") or secret not in (expected, expected.ljust(32, b"\0")):
            return None
        return idx

    async def channel_names(self):
        return [n for n in self.default_channels if self.channel_slot(n) is not None]

    def installed_public_channels(self):
        if not self.holds_enabled:
            return []
        names = set()
        for i in range(self.bridge.channels.max_channels):
            ch = self.bridge.get_channel(i)
            if ch and public_channel_name(ch.name) and self.channel_slot(ch.name) == i:
                names.add(ch.name)
        return sorted(names)[:MAX_CHANNELS]

    async def available_channels(self):
        return self.installed_public_channels()

    async def update_watches(self, session, names, all_posts=None, visitor_watches=None):
        if not self.watch_session or session != self.watch_session or not await self.registered():
            raise ValueError("stale WYWO session")
        if (not isinstance(names, list) or len(names) > MAX_CHANNELS
                or not all(public_channel_name(n) for n in names) or len(set(names)) != len(names)):
            raise ValueError("invalid WYWO channel list")
        if all_posts is None:
            all_posts = []
        if (not isinstance(all_posts, list) or len(all_posts) > len(names)
                or not all(public_channel_name(n) for n in all_posts)
                or len(set(all_posts)) != len(all_posts) or not set(all_posts).issubset(names)
                or (all_posts and not self.all_posts_negotiated)):
            raise ValueError("invalid all-post watch scope")
        if visitor_watches is not None:
            if not self.visitor_wywo or not isinstance(visitor_watches, dict) or len(visitor_watches) > 64:
                raise ValueError("invalid visitor watch scope")
            for key, channels in visitor_watches.items():
                if (not isinstance(key, str) or not KEY.fullmatch(key) or key in (self.peer, self.station)
                        or not self.visitors.listed(key) or not isinstance(channels, list)
                        or len(channels) > MAX_CHANNELS or not all(public_channel_name(n) for n in channels)
                        or len(set(channels)) != len(channels)):
                    raise ValueError("invalid visitor watch")
        available = self.installed_public_channels()
        self.watching = frozenset(names).intersection(available)
        self.all_post_watching = self.watching.intersection(all_posts)
        self.visitor_watches = {key: frozenset(channels).intersection(available)
                                for key, channels in (visitor_watches or {}).items()}
        self.visitor_channels = frozenset().union(*self.visitor_watches.values())
        capture = set(self.watching).union(self.visitor_channels)
        if self.trial_channel:
            capture.add(self.trial_channel)
        self.channel_keys = {n: _public_key(n) for n in capture}
        self.channel_hashes = {hashlib.sha256(k).digest()[0] for k in self.channel_keys.values()}
        result = {"available_channels": available, "watching": sorted(self.watching)}
        if self.all_posts_negotiated:
            result["all_posts"] = sorted(self.all_post_watching)
        if self.visitor_wywo:
            result["visitor_watches"] = {key: sorted(channels) for key, channels in self.visitor_watches.items()}
        return result

    async def verified_trial_channel(self):
        if self.trial_channel and self.channel_slot(self.trial_channel) is not None:
            return self.trial_channel
        return None

    def active_trial(self):
        if self.trial and time.monotonic() >= self.trial[1]:
            self.trial = None
        return self.trial

    def on_channel(self, event):
        name = event.channel_name
        if name not in self.channel_keys:
            return
        capture = _receiving.get()
        if (
            not capture
            or capture[0] is not self
            or capture[2] != name
            or not isinstance(event.packet_hash, str)
            or capture[1] != event.packet_hash.lower()
        ):
            return
        if self.channel_slot(name) != event.channel_idx or type(event.channel_idx) is not int:
            return
        sender, content = event.sender_name, event.text
        if (
            not isinstance(sender, str)
            or not sender.isprintable()
            or not 0 < len(sender.encode()) <= 48
        ):
            return
        if not isinstance(content, str) or not content.startswith(sender + ": "):
            return
        text = content[len(sender) + 2 :]
        if not isinstance(self.alias, str):
            return
        if name in self.all_post_watching:
            if not all_post_text(text):
                return
        elif not text.isprintable() or len(text.encode()) > 512:
            return
        trial_fields = {}
        if name == "#testing":
            trial = self.active_trial() if name == self.trial_channel else None
            if trial and sender == self.alias and text == f"@[{self.alias}] WYWO {trial[0]}":
                trial_fields = {"trial_token": trial[0]}
            elif ((name not in self.watching and name not in self.visitor_channels) or
                    re.match(r"^@\[[^\]]+\]\s+WYWO\s+[a-f0-9]{16}(?!\w)", text, re.I)):
                return
        if (not text.strip() or re.search(r"!nohold(?!\w)", text, re.I)
                or re.search(r"(?:\bdo not|\bdon['’]t|\bnever|\bno)\s+!hold[.!]?\s*$", text, re.I)):
            return
        frame = dict(type="channel", public_channel=True, channel=name, text=text, sender=sender,
                     packet_id=capture[1], timestamp=time.time(), public_key=self.peer, recipient_key=self.station)
        # The approved handset's all-post grant covers only its own copy. A second
        # copy can qualify independently as a single addressed visitor mention.
        all_posts = not trial_fields and name in self.all_post_watching
        if all_posts:
            self.put(dict(frame, all_posts=True))
            if name not in self.visitor_channels or not text.isprintable():
                return
        mention = MENTION.match(text)
        if not mention or "@[" in text[mention.end():]:
            return
        tail = text[mention.end():]
        if not trial_fields and not self.automatic_mentions and not HOLD.search(tail):
            return
        if not any(c.isalnum() for c in HOLD.sub("", tail)):
            return
        if mention[1].casefold() == self.alias.casefold():
            if trial_fields:
                self.trial = None
            if not all_posts and (trial_fields or not self.watch_session or name in self.watching):
                self.put(dict(frame, **trial_fields))
        elif not trial_fields and name in self.visitor_channels:
            self.visitors.on_mention(frame, mention[1])

    def put(self, event):
        try:
            self.queue.put_nowait(event)
        except queue.Full:
            self.overflow.set()

    def follow_ups(self, event, command=None, accepted_by=None):
        """Mark a message that may be answered with more than one reply. See pilot_requests.py.

        Called once for each DM handed to the worker, after its own reply opportunity was
        granted. Any such message ends a tour that is under way. TOUR starts one, and so does
        the first message of a handset that is owed its welcome: a plain message (command is
        None) or one of the commands in WELCOME_AFTER.
        """
        self.grants.drop_follow_ups()
        if command == "TOUR" or (self.welcome and (command is None or command in WELCOME_AFTER)):
            self.welcome = False
            count = self.grants.offer_follow_ups(event["request_id"], accepted_by)
            if count:
                event["follow_ups"] = count

    def offer_dm(self, grants, digest, observation, *, repath=False, ping=False, leaving=False):
        """Only for the approved key on this stream, after native authentication."""
        capture = _receiving.get()
        matching = (capture and len(capture) == 5 and capture[0] is self and capture[1] == digest
                    and observation is not None)
        recent_path, path_until = (), None
        lifetime = REPATH_SECONDS if repath else 60
        if matching and capture[3]:
            # A directed packet consumes its hops in transit. The phone can
            # have learned a route even when its reciprocal PATH never arrived.
            self.prune_receptions(time.monotonic())
            if self.last_relayed_dm:
                stamp, route, duration = self.last_relayed_dm
                recent_path, path_until = route.path, stamp + duration
        elif matching:
            path_until = capture[4] + lifetime
        if not grants.offer(digest, observation, repath=repath, recent_path=recent_path, path_until=path_until,
                            ping=ping and matching, leaving=leaving, observed_at=capture[4] if matching else None,
                            saved=saved_route(self.bridge, bytes.fromhex(self.peer))):
            return False
        if matching and not capture[3]:
            # A queued REPATH and the handset's next DM can be minutes apart.
            # Keep just the observed route independently of the send grant.
            # A newer flood replaces it. Directed messages never renew it.
            route = grants.entries[digest].route
            self.last_relayed_dm = (capture[4], route, lifetime) if route.path else None
        return True

    def on_dm(self, event):
        # Core's authenticated TXT handler resolves the peer with the successful
        # shared-secret MAC/decrypt before publishing this typed MessageEvent.
        if event.sender_key != bytes.fromhex(self.peer):
            # Anyone else. Dropped here, as before, unless a visitor stage is on.
            if self.visitors is not None:
                self.visitors.on_dm(event, _receiving.get())
            return
        if (
            type(event.txt_type) is not int
            or event.txt_type != 0
            or event.sender_prefix
            or not isinstance(event.text, str)
            or len(event.text) > (255 if self.bot else 128 if self.shadow else 60)
            or (not self.bot and not event.text.isascii())
        ):
            return
        packet_hash = event.packet_hash
        if not isinstance(packet_hash, str) or not KEY.fullmatch(packet_hash.lower()):
            return
        digest = packet_hash.lower()
        ident = message_id(self.peer, getattr(event, "timestamp", None), event.text)
        now = time.monotonic()
        first = self.messages.repeat_of(ident, now, self.grants, self.bot_dm_grants)
        if first is not None:
            # The handset's retry of a message that has its reply opportunity already: the
            # same words and timestamp under the next attempt number. The companion has
            # acknowledged it. Nothing is opened for it and nothing is withdrawn.
            capture = _receiving.get()
            if (capture and len(capture) == 5 and capture[0] is self and capture[1] == digest
                    and isinstance(capture[2], dict) and not capture[3]):
                for table in (self.grants, self.bot_dm_grants):
                    table.repeated(first, digest, capture[2], observed_at=capture[4])
                # A flooded attempt is newer evidence of the way back than the flood before it.
                # As a new flooded DM does (offer_dm), it replaces the relay path kept for the
                # handset's next directed DMs, or clears it when it came with no repeater. A
                # REPATH's path is kept as long as its own. LEAVE cleared it, and so does its retry.
                entry = self.grants.entries.get(first) or self.bot_dm_grants.entries.get(first)
                lifetime = REPATH_SECONDS if entry is not None and entry.repath else 60
                if entry is not None and getattr(entry.route, "packet", None) == digest:
                    route = entry.route  # repeated() moved the first attempt's way back to this one.
                else:
                    route = ReturnPath(capture[2], capture[4], capture[4] + lifetime)
                leaving = entry is not None and getattr(entry.route, "leaving", False)
                self.last_relayed_dm = (capture[4], route, lifetime) if route.path and not leaving else None
            return
        # Anything new from the handset withdraws the recovery of an older reply, whichever
        # of the two tables held it. A later copy of the same message leaves it alone.
        for table in (self.grants, self.bot_dm_grants):
            if not table.recoverable(digest):
                table.drop_recovery()
        # A directed reply left without its receipt counts for the handset, whichever table held it.
        self.grants.missed = self.bot_dm_grants.missed = max(
            (table.missed for table in (self.grants, self.bot_dm_grants) if table.missed), default=None)
        capture = _receiving.get()
        observation = None
        if capture and capture[0] is self and capture[1] == digest and isinstance(capture[2], dict):
            observation = capture[2]
        if len(event.text) <= 32:
            command = canonical(event.text)
        else:
            # The wider frame is only needed for a real public channel name.
            command = channel_command(event.text) if event.text == " ".join(event.text.split()) else None
        shadow = False
        if command is None or (not self.full and command != "HELP"):
            if self.bot:
                if observation is not None:
                    # Only a literal command from the authenticated approved key
                    # can request a route check. Never infer it from a question.
                    if event.text.strip().upper() == "REPATH":
                        fields = {"text": "LLM REPATH"}
                    else:
                        fields = bot_command(event.text, self.name, "dm")
                    if fields:
                        self.bot.begin(digest, observation, dict(via="dm", **fields))
                        # Remembered only once it has its reply opportunity (a MULTI gets its
                        # own when its copies are in), so that a retry of a message given
                        # nothing is a new request.
                        if digest in self.bot_dm_grants.entries or digest in self.bot.pending:
                            self.messages.remember(ident, digest, now)
                return
            command = _shadow_command(event.text, self.name) if self.shadow else None
            if command is None or self.shadow_pending.is_set():
                return
            shadow = True
        if self.full and not shadow and not self.offer_dm(self.grants, digest, observation, leaving=command == "LEAVE"):
            return
        if self.full and not shadow:
            self.messages.remember(ident, digest, now)
        if command == "LEAVE":
            self.last_relayed_dm = None
            self.grants.routes.clear()
        dm = dict(
            type="linktest_shadow" if shadow else "dm",
            verified=True,
            recipient_key=self.station,
            public_key=self.peer,
            request_id=digest,
            text=command,
            received_at=time.time(),
        )
        if dm["text"] == "WYWO TEST #TESTING":
            if self.trial_channel is None or self.channel_slot(self.trial_channel) is None:
                return
            token = secrets.token_hex(8)
            self.trial = token, time.monotonic() + 600
            dm["trial_token"] = token
        elif dm["text"] in {"CLEAR", "PAUSE", "LEAVE"}:
            self.trial = None
        if self.full and not shadow:
            self.follow_ups(dm, command)
        if self.full and observation is not None:
            obs = dict(observation)
            if not shadow and dm["text"] != "LINK PATH":
                obs.pop("path_hashes", None)
            dm.update(packet_id=digest, reception_id=obs["reception_id"])
            dm["observation"] = dict(
                **obs,
                public_key=self.peer,
                packet_id=digest,
                request_id=digest,
                verified=True,
                source="sx1262_rx",
            )
        if shadow:
            if "observation" in dm:
                # One spare slot. A burst of shadow events can never consume the
                # sixteen places reserved for pilot DMs and ACKs or close the stream.
                self.shadow_pending.set()
                try:
                    self.queue.put_nowait(dm)
                except queue.Full:
                    self.shadow_pending.clear()
            return
        self.put(dm)

    def on_ack(self, tag, trip_ms=0):
        if type(tag) is not int or not 0 < tag <= 0xFFFFFFFF:
            return
        received_at = time.time()
        now = time.monotonic()
        # Even if the worker queue is full, a matching ACK cancels route recovery.
        if any([self.grants.acknowledge_recovery(tag), self.bot_dm_grants.acknowledge_recovery(tag)]):
            # The last directed reply to the handset got its receipt, whichever table held it.
            self.grants.missed = self.bot_dm_grants.missed = None
        if self.visitors is not None:
            self.visitors.acknowledge_recovery(tag)
        with _lock:
            slot = self.tags.pop(tag, None)
            visitor = slot is None
            if visitor:
                slot = self.visitor_tags.pop(tag, None)
            if slot is None:
                return
            if slot.expires <= now or self.overflow.is_set():
                _ack_counts["ack_drops"] += 1
                return
            slot.acknowledged = True  # A working path stays preferred even if a queue fills.
            event = {"type": "ack", "tag": tag, "received_at": received_at}
            if visitor:
                event["visitor"] = True
            try:
                self.queue.put_nowait(event)
            except queue.Full:
                _ack_counts["ack_drops"] += 1

    def _ack_path(self, packet, pubkey, matched_contact, ack_hash, **_):
        # The pinned native TXT handler checks the MAC and its ACK policy before
        # building receipts, but publishes on_dm afterwards. Only plain DMs have
        # a six-byte ACK. A one-byte sender hash alone cannot identify the peer.
        capture = _receiving.get()
        if (not capture or capture[0] is not self
                or not capture[3] or not packet.is_route_direct() or len(ack_hash) != 6
                or packet.calculate_packet_hash().hex() != capture[1]
                or self.overflow.is_set() or not self.active() or self.bridge.get_public_key().hex() != self.station):
            return ()
        # All three encoded zero-hop widths and both unknown markers are valid.
        # A saved nonempty route keeps its native behavior.
        n = matched_contact.out_path_len
        if type(n) is not int or n not in (-1, 0, 64, 128, 255) or matched_contact.out_path:
            return ()
        if pubkey.hex() != self.peer:
            return self.visitors.recent_path(pubkey.hex()) if self.visitors is not None else ()
        self.prune_receptions(time.monotonic())
        return self.last_relayed_dm[1].path if self.last_relayed_dm else ()

    def _install_ack_hook(self):
        from openhop_core.protocol import PacketBuilder, PathUtils

        handler = self.bridge._get_text_handler()
        if "_build_ack_responses" in vars(handler):
            return  # Leave another owner's hook alone.
        native = handler._build_ack_responses

        def build(**params):
            scheduled = native(**params)
            try:
                relays = self._ack_path(**params)
                if relays:
                    encoded = PathUtils.encode_path_len(len(relays[0]), len(relays))
                    path = b"".join(relays)
                    if len(scheduled) == 1 and scheduled[0][0].is_route_flood():
                        # Unknown contact route. Merely attaching hashes to the
                        # native flood ACK would still put a flood on the air.
                        directed = PacketBuilder.create_ack_from_bytes(
                            params["ack_hash"], path=path, path_len_encoded=encoded)
                        return [(directed, scheduled[0][1])]
                    for packet, _ in scheduled:
                        packet.set_path(path, encoded)
            except Exception:
                return scheduled  # An optional route must never suppress an ACK.
            return scheduled

        # Only this subscription's companion. Keep the native count, hashes,
        # timing and multi-ACK preference, without changing any saved contact.
        handler._build_ack_responses = build
        self._ack_hook = handler, build

    async def registered(self):
        now = time.monotonic()
        self.prune_receptions(now)
        if self.visitors is not None:
            self.visitors.expire_paths(now)
        return self.active() and self.bridge.get_public_key().hex() == self.station

    async def attach(self):
        if not await self.registered():
            raise ValueError("pilot bridge unavailable")
        try:
            self.bridge.add_push_callback("message_event", self.on_dm)
            self.bridge.add_push_callback("send_confirmed", self.on_ack)
            if self.channel_keys or self.watch_session:
                self.bridge.add_push_callback("channel_message_event", self.on_channel)
            if self.full and self.dispatcher:
                if getattr(self.bridge, "_edge_pilot_receiver", None) is not None:
                    raise ValueError("pilot observation receiver already active")
                self.bridge._edge_pilot_receiver = self.receive
                self.dispatcher.add_raw_packet_subscriber(self.on_raw)
                self._install_ack_hook()
                # openHop reads a DM only from a saved contact, so a full list must replace its oldest
                # contact (1) and keep saving handsets (2). openHop stores these rules in its database
                # only. Set them for this run, so that losing them cannot shut people out.
                self.bridge.prefs.autoadd_config |= 3
        except Exception:
            await self.detach()
            raise

    async def detach(self):
        self.last_relayed_dm = None
        if self._ack_hook:
            handler, build = self._ack_hook
            if handler._build_ack_responses is build:
                del handler._build_ack_responses
            self._ack_hook = None
        if self.bot:
            self.bot.close()
        if self.visitors is not None:
            self.visitors.close()
        self.bridge.remove_push_callback("message_event", self.on_dm)
        self.bridge.remove_push_callback("send_confirmed", self.on_ack)
        if self.channel_keys or self.watch_session:
            self.bridge.remove_push_callback("channel_message_event", self.on_channel)
        if self.full and self.dispatcher:
            self.dispatcher.remove_raw_packet_subscriber(self.on_raw)
            if getattr(self.bridge, "_edge_pilot_receiver", None) == self.receive:
                del self.bridge._edge_pilot_receiver
            self.receptions.clear()


def request_grants(bridge, peer_key_hex, *, linktest=False):
    with _lock:
        sub = _sessions.get((id(bridge), peer_key_hex))
        if sub and sub.bridge is bridge and sub.full and not sub.overflow.is_set():
            return (sub.bot_dm_grants if sub.bot else None) if linktest else sub.grants
    return None


def _visitor_session(bridge, key_hex):
    # Call with _lock held. The connection of this bridge whose visitor table holds this key.
    for (owner, _), sub in _sessions.items():
        if (owner == id(bridge) and sub.bridge is bridge and sub.visitors is not None
                and not sub.overflow.is_set() and sub.visitors.grants_for(key_hex) is not None):
            return sub
    return None


def visitor_grants(bridge, key_hex):
    """The reply opportunities that this key's own messages opened, or None.

    A reply to a person the station has not approved is looked up here by the key it is
    addressed to. Nobody's message opens an opportunity under another person's key.
    """
    with _lock:
        sub = _visitor_session(bridge, key_hex)
        return sub.visitors.grants_for(key_hex) if sub else None


async def configure_watches(bridge, peer, session, names, all_posts=None, visitor_watches=None):
    with _lock:
        sub = _sessions.get((id(bridge), peer))
    if sub is None:
        raise ValueError("unknown WYWO session")
    return await sub.update_watches(session, names, all_posts, visitor_watches)


def bot_channel_grants(bridge, peer_key_hex):
    with _lock:
        sub = _sessions.get((id(bridge), peer_key_hex))
        if sub and sub.bridge is bridge and sub.bot and sub.bot.scope == "#bot" and not sub.overflow.is_set():
            return sub.bot
    return None


def ack_counts():
    """Process totals only. No peer, session, packet or receipt identifiers."""
    with _lock:
        return dict(_ack_counts)


def track_quote(bridge, peer_key_hex, ack_tag, *, visitor=None):
    """Reserve one scoped receipt slot at handoff. Return a release handle or None."""
    with _lock:
        active = _sessions.get((id(bridge), peer_key_hex)) if visitor is not True else None
        if active is None and visitor is not False:
            active = _visitor_session(bridge, peer_key_hex)
            visitor = True
        if (active is not None and active.bridge is bridge and not active.overflow.is_set()
                and type(ack_tag) is int and 0 < ack_tag <= 0xFFFFFFFF):
            now = time.monotonic()
            for table in (active.tags, active.visitor_tags):
                for tag in [tag for tag, slot in table.items() if slot.expires <= now]:
                    del table[tag]
            tags = active.visitor_tags if visitor else active.tags
            if (ack_tag not in active.tags and ack_tag not in active.visitor_tags
                    and len(tags) + active.queue.pending_acks(bool(visitor)) < ACK_SLOTS):
                slot = ReceiptSlot(now + ACK_SECONDS)
                tags[ack_tag] = slot
                return active, tags, ack_tag, slot
        _ack_counts["ack_registration_failures"] += 1
        return None


def release_ack(reservation):
    """Only a definitive pre-radio cancellation can return a slot early."""
    _, tags, tag, slot = reservation
    with _lock:
        if tags.get(tag) is slot:
            del tags[tag]


def activate_ack(reservation):
    """At final admission, protect both the worker slot and the bridge's pending table."""
    from openhop_core.companion.constants import MAX_PENDING_ACK_CRCS

    sub, tags, tag, slot = reservation
    bridge = sub.bridge
    pending = bridge._pending_ack_crcs
    with _lock:
        now = time.monotonic()
        # The pinned bridge evicts its oldest registration when full. It is
        # safe to replace a stale one, never one inside the receipt window.
        if (_sessions.get((id(bridge), sub.peer)) is not sub or sub.overflow.is_set()
                or tags.get(tag) is not slot or slot.expires <= now or tag in pending
                or (len(pending) >= MAX_PENDING_ACK_CRCS and next(iter(pending.values())) > now - ACK_SECONDS)):
            _ack_counts["ack_registration_failures"] += 1
            return False
        bridge._track_pending_ack(tag)
        return True


def frames(bridge, station, peer, run_async, active, dispatcher=None, policy=None, *, linktest_shadow=False,
           linktest_live=None, wywo_watches=False, wywo_all_posts=False, welcome=False, visitors=None,
           visitor_wywo=False):
    sub = Subscription(bridge, peer, station, active, dispatcher, policy, linktest_shadow=linktest_shadow,
                       linktest_live=linktest_live, wywo_watches=wywo_watches, wywo_all_posts=wywo_all_posts,
                       welcome=welcome, visitors=visitors, visitor_wywo=visitor_wywo)
    slot = (id(bridge), peer)
    with _lock:
        if slot in _sessions or len(_sessions) >= 4:
            return
        _sessions[slot] = sub
    try:
        run_async(sub.attach())
        greeting = {"type": "connected", "recipient_key": station, "public_key": peer}
        if sub.full:
            greeting["verified_channels"] = run_async(sub.channel_names())
            if sub.watch_session:
                greeting.update(wywo_session=sub.watch_session, available_channels=run_async(sub.available_channels()))
                if sub.all_posts_negotiated:
                    greeting["wywo_all_posts"] = True
            if sub.shadow:
                greeting["linktest_shadow"] = True
            if sub.bot:
                greeting["linktest_live"] = sub.bot.scope
            if sub.deployment_digest:
                greeting.update(service_mode="ENABLED", deployment_digest=sub.deployment_digest)
            if sub.trial_channel:
                greeting["verified_trial_channel"] = run_async(sub.verified_trial_channel())
            if sub.welcome:
                greeting["welcome"] = True
            if sub.visitors is not None:
                greeting["visitors"] = sub.visitors.stage
            if sub.visitor_wywo:
                greeting["visitor_wywo"] = True
        yield _frame(greeting)
        while not sub.overflow.is_set():
            try:
                event = sub.queue.get(timeout=5)
            except queue.Empty:
                event = None
            if sub.overflow.is_set() or not run_async(sub.registered()):
                return
            if sub.visitors is not None:
                # How many messages from other people arrived: numbers only, on their own
                # frame, never through the queue that carries the approved handset's commands.
                counted = sub.visitors.take()
                if counted:
                    yield _frame({"type": "visitors", **counted})
            if event and event["type"] == "linktest_shadow":
                sub.shadow_pending.clear()
            if event and event["type"] == "channel" and sub.watch_session and not event.get("trial_token"):
                watching = (sub.visitor_watches.get(event["visitor_key"], ()) if "visitor_key" in event
                            else sub.watching)
                if (event["channel"] not in watching or
                        (event.get("all_posts") and event["channel"] not in sub.all_post_watching)):
                    continue
            yield ": keepalive\n\n" if event is None else _frame(event)
    finally:
        try:
            run_async(sub.detach())
        finally:
            with _lock:
                _sessions.pop(slot, None)


def _frame(event):
    return "data: " + json.dumps(event, separators=(",", ":")) + "\n\n"
