"""Loopback transport for the one-contact edge pilot.

One approved handset is its whole scope. Where the station's policy names a visitor stage
(mesh_edge/visitors.py), the same connection also carries messages from people the station
has not approved, each with the sender's full key, and a reply to one of them is addressed
to that key and marked as a visitor's. The station can grant a fixed encrypted flood
for an explicit operator REPATH or a PING that needs a return route.
"""

import http.client
import hashlib
import json
import os
import re
import socket
import stat
import threading
import time
from pathlib import Path

from .telemetry import host_values, number
from .commands import COMMANDS, WELCOME_AFTER
from .live_help import STRAINED
from .tour import FOLLOW_UPS
from .visitors import VISITOR_FOLLOW_UPS, scope as visitor_scope
from .wywo_channels import MAX_CHANNELS, all_post_text, channel_command, public_channel_name, valid_alias
from .linkiq import correlate, observation_fields
from .wywo import printable
from .community_wywo import MAX_MEMBERS


KEY = re.compile(r"[0-9a-f]{64}")
UINT32_MAX = 0xFFFFFFFF
EVENTS = "/api/companion/pilot_events"
DIRECTED = "/api/companion/directed_text"
BOT_REPLY = "/api/companion/bot_reply"
ADVERT = "/api/companion/manual_advert"
CHANNEL_COMMANDS = frozenset(f"LLM {cmd}" for cmd in ("ALIVE", "PING", "PATH", "MULTI", "HELP", "ABOUT"))
DM_COMMANDS = CHANNEL_COMMANDS | {"LLM ASK", "LLM HEALTH", "LLM TRACE"}


def radio_profile(value):
    """The station's label for a reading's receiver and modulation, if it is one.

    A reading keeps its label only in this form. Without one it is never graded.
    """
    return value if isinstance(value, str) and re.fullmatch(r"[a-z0-9]{1,16}(?::[a-z0-9]{1,16}){1,5}", value) else None


def _uint32(value):
    return type(value) is int and 0 < value <= UINT32_MAX


def _auth(path):
    with path.open("rb") as credential:
        info = os.fstat(credential.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o027:
            raise PermissionError("insecure pilot credential file")
        raw = credential.read(4097)
    if len(raw) > 4096:
        raise ValueError("invalid pilot credential")
    token = raw.decode("ascii").strip()
    if KEY.fullmatch(token):
        return {"X-API-Key": token}
    raise ValueError("invalid pilot credential")


def _resources_ok():
    sample = host_values()
    # These are pilot guard thresholds. The stock A7Z kernel has no PSI file.
    return (
        sample.get("mem_available_mib", 0) >= 384
        and sample.get("disk_free_mib", 0) >= 64
        and -40 <= sample.get("cpu_temp_c", 151) < 60
        and 0 <= sample.get("cpu_load", 99) < 2
        and sample.get("memory_psi_some_pct", 0) < 1
    )


class OpenHopPilot:
    def __init__(
        self,
        token_file,
        companion_name,
        companion_key,
        tester_key,
        *,
        live_commands=False,
        channels=(),
        trial_channel=None,
        deployment_review=None,
        linktest_shadow=False,
        linktest_live=None,
        visitors="off",
        visitor_keys=(),
        visitor_wywo=False,
    ):
        if not all(
            isinstance(key, str) and KEY.fullmatch(key) for key in (companion_key, tester_key)
        ):
            raise ValueError("full pilot keys required")
        if (
            companion_key == tester_key
            or not isinstance(companion_name, str)
            or not re.fullmatch(r"[\w .-]{1,48}", companion_name, re.ASCII)
        ):
            raise ValueError("invalid pilot companion")
        if (
            type(live_commands) is not bool
            or not isinstance(channels, (list, tuple))
            or len(channels) > 4
        ):
            raise ValueError("invalid pilot scope")
        if any(
            not isinstance(n, str) or not (n == "Public" or re.fullmatch(r"#[\w-]{1,24}", n))
            for n in channels
        ):
            raise ValueError("invalid pilot channel")
        self.full = live_commands
        self.linktest_shadow = live_commands and linktest_shadow is True
        self.shadow_negotiated = False
        if linktest_live not in (None, "dm", "#bot") or (linktest_live and not self.full):
            raise ValueError("invalid live link-test scope")
        self.linktest_live = linktest_live
        self.live_negotiated = None
        # The visitor stage asked of the station at connect, and the one it agreed to.
        if (visitors not in ("off", "count", "shadow", "named", "open") or (visitors != "off" and not self.full)
                or not isinstance(visitor_keys, (list, tuple))
                or any(not isinstance(key, str) or not KEY.fullmatch(key) or key in (companion_key, tester_key)
                       for key in visitor_keys)
                or (visitors == "named") != bool(visitor_keys)):
            raise ValueError("invalid visitor scope")
        self.visitors = visitors
        self.visitor_keys = frozenset(visitor_keys)
        self.visitors_negotiated = None
        if type(visitor_wywo) is not bool or (visitor_wywo and visitors not in ("named", "open")):
            raise ValueError("invalid visitor WYWO scope")
        self.visitor_wywo = visitor_wywo
        self.visitor_wywo_negotiated = False
        self.visitor_watches = {}
        # Set by the session when the handset has not had its welcome (mesh_edge/tour.py).
        # It is read when the stream connects, and the station answers whether it agreed.
        self.welcome = False
        self._welcome_asked = self.welcome_negotiated = False
        self.channels = frozenset(channels) if self.full else frozenset()
        if trial_channel is not None and (
            trial_channel != "#testing" or not self.full or trial_channel in self.channels
        ):
            raise ValueError("invalid pilot trial channel")
        self.trial_channel = trial_channel
        self.deployment_digest = (hashlib.sha256(deployment_review.encode()).hexdigest()
                                  if deployment_review else None)
        self.token_file = Path(token_file)
        self.name = companion_name
        self.station = companion_key
        self.peer = tester_key
        self._session = None
        self.wywo_session = None
        self.wywo_available = frozenset()
        self.wywo_watching = frozenset()
        self.wywo_all_posts_negotiated = False
        self.wywo_all_post_watching = frozenset()
        self._last_event = 0.0
        self._issued = None
        self._channel_quote = None
        self._stream_lock = threading.Lock()
        self._stream_socket = None
        self._closed = False

    def close_stream(self):
        """Wake a listener blocked in HTTP headers or an SSE frame."""
        with self._stream_lock:
            self._closed = True
            if self._stream_socket is not None:
                try:
                    self._stream_socket.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def _event(self, raw):
        if not isinstance(raw, dict):
            raise ValueError("invalid pilot frame")
        kind = raw.get("type")
        if kind == "ack" and self._session and _uint32(raw.get("tag")):
            event = {"type": "ack", "tag": raw["tag"]}
            if "received_at" in raw:
                if not number(raw["received_at"]) or raw["received_at"] < 0:
                    raise ValueError("invalid ACK receipt time")
                event["received_at"] = raw["received_at"]
            if raw.get("visitor") is True and self.visitors_negotiated in ("named", "open"):
                # Of a reply to a visitor. The session keeps these apart, so that they never
                # take the room of the approved handset's events.
                event["type"] = "visitor_ack"
            return event
        if kind == "linktest_live":
            return self._live_event(raw)
        if kind == "visitors":
            return self._visitor_count(raw)
        if kind == "visitor":
            return self._visitor_event(raw)
        if raw.get("recipient_key") != self.station or raw.get("public_key") != self.peer:
            raise ValueError("unscoped pilot stream")
        if kind == "connected" and self._session is None:
            if (raw.get("service_mode", "PILOT") != ("ENABLED" if self.deployment_digest else "PILOT")
                    or raw.get("deployment_digest") != self.deployment_digest):
                raise ValueError("station deployment review mismatch")
            greeting = {"type": "connected"}
            if self.full:
                channels = raw.get("verified_channels")
                if (
                    not isinstance(channels, list)
                    or len(channels) > 4
                    or any(not isinstance(n, str) or n not in self.channels for n in channels)
                ):
                    raise ValueError("invalid verified channel list")
                greeting["verified_channels"] = channels
                session = raw.get("wywo_session")
                if session is not None:
                    if not isinstance(session, str) or not re.fullmatch(r"[0-9a-f]{32}", session):
                        raise ValueError("invalid WYWO session")
                    self.wywo_available = self._channel_set(raw.get("available_channels"))
                    self.wywo_session = session
                    self.wywo_watching = frozenset()
                    self.wywo_all_posts_negotiated = raw.get("wywo_all_posts") is True
                    self.wywo_all_post_watching = frozenset()
                    greeting["available_channels"] = sorted(self.wywo_available)
                if self.linktest_live and raw.get("linktest_live") == self.linktest_live:
                    self.live_negotiated = self.linktest_live
                    greeting["linktest_live"] = self.live_negotiated
                self.shadow_negotiated = self.linktest_shadow and raw.get("linktest_shadow") is True
                if self.shadow_negotiated:
                    greeting["linktest_shadow"] = True
                trial = raw.get("verified_trial_channel")
                if trial is not None:
                    if trial != self.trial_channel:
                        raise ValueError("invalid verified trial channel")
                    greeting["verified_trial_channel"] = trial
                if raw.get("welcome") is True:
                    if not self._welcome_asked:
                        raise ValueError("unrequested welcome")
                    self.welcome_negotiated = True
                    greeting["welcome"] = True
                stage = raw.get("visitors")
                if stage is not None:
                    # The station names the stage of its own policy, and only when it was
                    # asked for that one. Any other answer ends the connection.
                    if self.visitors == "off" or stage != self.visitors:
                        raise ValueError("unrequested visitor stage")
                    self.visitors_negotiated = stage
                    greeting["visitors"] = stage
                if "visitor_wywo" in raw:
                    if (raw["visitor_wywo"] is not True or not self.visitor_wywo or not self.wywo_session
                            or stage not in ("named", "open")):
                        raise ValueError("unrequested visitor WYWO")
                    self.visitor_wywo_negotiated = True
                    greeting["visitor_wywo"] = True
            elif "welcome" in raw or "visitors" in raw or "visitor_wywo" in raw:
                raise ValueError("unrequested welcome")
            self._session = object()
            return greeting
        if kind == "channel" and self._session and self.full:
            trial_token = raw.get("trial_token")
            name = raw.get("channel")
            trial = trial_token is not None and name == self.trial_channel and self.trial_channel is not None
            allowed = self.wywo_available if self.wywo_session else self.channels
            all_posts = raw.get("all_posts") is True
            if (
                raw.get("public_channel") is not True
                or (not trial and (trial_token is not None or not isinstance(name, str) or name not in allowed))
                or (trial and (not isinstance(trial_token, str) or not re.fullmatch(r"[0-9a-f]{16}", trial_token)))
                or not isinstance(raw.get("packet_id"), str)
                or not KEY.fullmatch(raw["packet_id"])
                or not number(raw.get("timestamp"))
                or not isinstance(raw.get("sender"), str)
                or not raw["sender"].isprintable()
                or not 0 < len(raw["sender"].encode()) <= 48
                or not isinstance(raw.get("text"), str)
                or not (all_post_text(raw["text"]) if all_posts else
                        raw["text"].isprintable() and 0 < len(raw["text"].encode()) <= 512)
            ):
                raise ValueError("invalid authorized channel frame")
            visitor = "visitor_key" in raw or "visitor_alias" in raw
            if "watch_owner" in raw or ("all_posts" in raw and (not all_posts or trial or visitor)):
                raise ValueError("invalid all-post frame")
            if all_posts and (not self.wywo_all_posts_negotiated or name not in self.wywo_all_post_watching):
                return None  # Ignore in-flight events after narrowing a watch.
            if visitor:
                key = raw.get("visitor_key")
                if (not self.visitor_wywo_negotiated or not self.answers_visitor(key)
                        or "trial_token" in raw or not valid_alias(raw.get("visitor_alias"))):
                    raise ValueError("invalid visitor mention scope")
                if name not in self.visitor_watches.get(key, ()):
                    return None
            elif self.wywo_session and not trial and name not in self.wywo_watching:
                return None  # In-flight frame from an old subscription.
            event = {
                k: raw[k]
                for k in (
                    "type",
                    "channel",
                    "public_channel",
                    "packet_id",
                    "timestamp",
                    "sender",
                    "text",
                )
            }
            if all_posts:
                event.update(all_posts=True, watch_owner=self.peer)
            if trial:
                event.update(trial_token=trial_token, public_key=self.peer, recipient_key=self.station)
            if visitor:
                event.update(visitor_key=key, visitor_alias=raw["visitor_alias"])
            return event
        request = raw.get("request_id")
        shadow = kind == "linktest_shadow" and self.shadow_negotiated
        commands = COMMANDS if self.full else {"HELP"}
        if shadow:
            commands = {"LLM PING", "LLM PATH"}
        if (
            (kind == "dm" or shadow)
            and self._session
            and raw.get("verified") is True
            and isinstance(raw.get("text"), str)
            and (raw["text"] in commands or self.full and not shadow and channel_command(raw["text"]) == raw["text"])
            and isinstance(request, str)
            and KEY.fullmatch(request)
            and number(raw.get("received_at"))
        ):
            dm = {
                k: raw[k]
                for k in (
                    "type",
                    "verified",
                    "public_key",
                    "recipient_key",
                    "request_id",
                    "text",
                    "received_at",
                )
            }
            if dm["text"] == "WYWO TEST #TESTING":
                token = raw.get("trial_token")
                if not self.trial_channel or not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{16}", token):
                    raise ValueError("invalid pilot trial challenge")
                dm["trial_token"] = token
            if "follow_ups" in raw:
                dm["follow_ups"] = self._follow_ups(raw, shadow, dm["text"])
            obs = raw.get("observation")
            if (
                self.full
                and isinstance(obs, dict)
                and obs.get("source") == "sx1262_rx"
                and obs.get("verified") is True
            ):
                received = raw.get("reception_id")
                if (
                    isinstance(received, str)
                    and re.fullmatch(r"[a-f0-9]{32}", received)
                    and obs.get("reception_id") == received
                    and obs.get("request_id") == request
                    and obs.get("public_key") == self.peer
                    and obs.get("packet_id") == raw.get("packet_id") == request
                ):
                    dm.update(packet_id=request, reception_id=received)
                    dm["observation"] = {
                        k: obs.get(k)
                        for k in (
                            "verified",
                            "source",
                            "request_id",
                            "public_key",
                            "packet_id",
                            "reception_id",
                            "route",
                            "hops",
                            "snr_db",
                            "rssi_dbm",
                        )
                    }
                    if (shadow or dm["text"] == "LINK PATH") and "path_hashes" in obs:
                        dm["observation"]["path_hashes"] = obs["path_hashes"]
                    if radio_profile(obs.get("profile")):
                        dm["observation"]["profile"] = obs["profile"]
            if shadow and correlate(dm) is None:
                return {"type": "heartbeat"}
            return dm
        raise ValueError("invalid scoped pilot event")

    def _visitor_count(self, raw):
        """How many messages from other people the station saw: numbers, nothing else."""
        if (self._session is None or self.visitors_negotiated is None
                or set(raw) - {"type", "seen", "passed", "limited", "repeats"}):
            raise ValueError("unrequested visitor count")
        counts = {name: raw.get(name, 0) for name in ("seen", "passed", "limited")}
        if "repeats" in raw:
            # Later attempts of messages that were given their reply already: the same request.
            counts["repeats"] = raw["repeats"]
        if any(type(value) is not int or not 0 <= value <= 100000 for value in counts.values()):
            raise ValueError("invalid visitor count")
        return {"type": "visitors", **counts}

    def _visitor_event(self, raw):
        """A message from a person the station has not approved. See mesh_edge/visitors.py."""
        stage = self.visitors_negotiated
        key, request, command = (raw.get(k) for k in ("public_key", "request_id", "text"))
        shadow = raw.get("shadow", False)
        if (self._session is None or stage not in ("shadow", "named", "open")
                or raw.get("recipient_key") != self.station or raw.get("verified") is not True
                or not isinstance(key, str) or not KEY.fullmatch(key) or key in (self.station, self.peer)
                or not isinstance(request, str) or not KEY.fullmatch(request)
                or not number(raw.get("received_at")) or type(shadow) is not bool
                # Whether a message may be answered follows from the stage and the listed
                # keys. A frame that says otherwise is not from this station's policy.
                or shadow is not (stage == "shadow" or (stage == "named" and key not in self.visitor_keys))
                or not isinstance(command, str)
                or not (command in COMMANDS or command in DM_COMMANDS or channel_command(command) == command)):
            raise ValueError("invalid visitor event")
        event = {"type": "visitor", "verified": True, "public_key": key, "recipient_key": self.station,
                 "request_id": request, "text": command, "received_at": raw["received_at"]}
        if shadow:
            event["shadow"] = True
        if "request_retry_after" in raw:
            seconds = raw["request_retry_after"]
            if shadow or type(seconds) is not int or not 1 <= seconds <= 600:
                raise ValueError("invalid visitor request wait")
            event["request_retry_after"] = seconds
        if "alias" in raw:
            if not self.visitor_wywo_negotiated or shadow or not valid_alias(raw["alias"]):
                raise ValueError("unrequested visitor contact name")
            event["alias"] = raw["alias"]
        if command == "LLM ASK":
            question = raw.get("question")
            if not printable(question, 80) or not question.isascii():
                raise ValueError("invalid visitor question")
            event["question"] = question
        elif "question" in raw:
            raise ValueError("invalid visitor question")
        if "follow_ups" in raw:
            count = raw["follow_ups"]
            if shadow or type(count) is not int or not 1 <= count <= VISITOR_FOLLOW_UPS:
                raise ValueError("invalid visitor follow-up grant")
            event["follow_ups"] = count
        obs, received = raw.get("observation"), raw.get("reception_id")
        if (isinstance(obs, dict) and obs.get("verified") is True and obs.get("source") == "sx1262_rx"
                and isinstance(received, str) and re.fullmatch(r"[a-f0-9]{32}", received)
                and obs.get("reception_id") == received and obs.get("request_id") == request
                and obs.get("public_key") == key and obs.get("packet_id") == raw.get("packet_id") == request
                and observation_fields(obs) is not None):
            event.update(packet_id=request, reception_id=received)
            event["observation"] = {k: obs[k] for k in (
                "verified", "source", "request_id", "packet_id", "reception_id", "public_key", "route", "hops",
                "path_hashes", "snr_db", "rssi_dbm") if k in obs}
            if radio_profile(obs.get("profile")):
                event["observation"]["profile"] = obs["profile"]
        elif command in DM_COMMANDS:
            # A link test or a plain question is answered from its own reception.
            return {"type": "heartbeat"}
        return event

    def _follow_ups(self, raw, shadow, command=None):
        """How many more replies the station granted to this message. See mesh_edge/tour.py.

        Only TOUR has them, and one message per connection when the welcome was agreed.
        """
        count = raw.get("follow_ups")
        tour = command == "TOUR"
        if (type(count) is not int or not 1 <= count <= FOLLOW_UPS or not self.full or shadow
                or not (tour or (self.welcome_negotiated and (command is None or command in WELCOME_AFTER)))):
            raise ValueError("invalid follow-up grant")
        # The station gives a welcome once per connection, and TOUR uses it up as well.
        self.welcome_negotiated = False
        return count

    def _live_event(self, raw):
        via, command, request = (raw.get(k) for k in ("via", "text", "request_id"))
        if (self._session is None or self.live_negotiated is None or raw.get("recipient_key") != self.station
                or not isinstance(command, str)
                or not printable(request, 64) or not KEY.fullmatch(request)
                or raw.get("packet_id") != request or not number(raw.get("received_at"))
                or not printable(raw.get("reception_id"), 32)
                or not re.fullmatch(r"[a-f0-9]{32}", raw["reception_id"])):
            raise ValueError("unbound live link-test request")
        base = {k: raw[k] for k in ("type", "via", "text", "recipient_key", "request_id", "received_at",
                                     "packet_id", "reception_id")}
        if via == "channel":
            sender = raw.get("sender")
            if (self.live_negotiated != "#bot" or raw.get("public_channel") is not True
                    or raw.get("channel") != "#bot" or raw.get("public_key") is not None
                    or not printable(sender, 48) or sender != sender.strip()
                    or any(c in sender for c in "[]|") or sender.casefold() == self.name.casefold()
                    or command not in CHANNEL_COMMANDS):
                raise ValueError("invalid public bot request")
            base.update(channel="#bot", public_channel=True, sender=sender)
        elif (via == "dm" and raw.get("verified") is True and raw.get("public_key") == self.peer
              and (command in DM_COMMANDS or command == "LLM REPATH")):
            # DM_COMMANDS is also available to visitors. REPATH is private to the approved key.
            if command == "LLM REPATH" and any(
                    k in raw for k in ("visitor", "shadow", "channel", "public_channel", "question", "follow_ups")):
                raise ValueError("invalid route check scope")
            base.update(public_key=self.peer, verified=True)
            if "follow_ups" in raw:
                base["follow_ups"] = self._follow_ups(raw, False)
            if command == "LLM ASK":
                question = raw.get("question")
                if not printable(question, 80) or not question.isascii():
                    raise ValueError("invalid link question")
                base["question"] = question
        else:
            raise ValueError("invalid live link-test identity or verb")
        obs = raw.get("observation")
        if (not isinstance(obs, dict) or obs.get("verified") is not True or obs.get("source") != "sx1262_rx"
                or any(obs.get(k) != base[k] for k in ("request_id", "packet_id", "reception_id"))
                or obs.get("public_key") != base.get("public_key") or observation_fields(obs) is None):
            return {"type": "heartbeat"}
        base["observation"] = {k: obs[k] for k in ("verified", "source", "request_id", "packet_id",
            "reception_id", "public_key", "route", "hops", "path_hashes", "snr_db", "rssi_dbm") if k in obs}
        if radio_profile(obs.get("profile")):
            base["observation"]["profile"] = obs["profile"]
        if (via == "dm" and command == "LLM PING" and obs.get("route") == "unknown"
                and raw.get("short_ping") is True):
            base["short_ping"] = True
        if command == "LLM MULTI":
            routes = raw.get("routes")
            if (not isinstance(routes, list) or len(routes) > 16 or
                    (not routes and raw.get("multi_complete") is not False) or
                    not all(isinstance(r, dict) and set(r) <= {"route", "hops", "path_hashes"}
                            and observation_fields(r) is not None for r in routes)):
                raise ValueError("invalid multi-route evidence")
            base.update(routes=routes, multi_complete=raw.get("multi_complete") is True)
        base["_linktest_session"] = self._session
        return base

    def accepts_linktest(self, event):
        return (self._session is not None and event.get("_linktest_session") is self._session
                and self.live_negotiated in ("dm", "#bot")
                and (event.get("via") == "dm" or self.live_negotiated == "#bot"))

    def events(self):
        """Consume a newly registered ACK/DM stream. Reconnect is the caller's decision."""
        if self._session is not None:
            raise RuntimeError("pilot stream already connected")
        headers = _auth(self.token_file) | {
            "Accept": "text/event-stream",
            "X-Edge-Station": self.station,
            "X-Edge-Peer": self.peer,
            "X-Edge-Companion": self.name,
        }
        if self.full:
            headers["X-Edge-WYWO-Watches"] = "1"
            headers["X-Edge-WYWO-All-Posts"] = "1"
        if self.linktest_shadow:
            headers["X-Edge-Linktest-Shadow"] = "1"
        if self.linktest_live:
            headers["X-Edge-Linktest-Live"] = self.linktest_live
        self._welcome_asked = bool(self.full and self.welcome)
        if self._welcome_asked:
            headers["X-Edge-Welcome"] = "1"
        if self.visitors != "off":
            headers["X-Edge-Visitors"] = visitor_scope(self.visitors, self.visitor_keys)
        if self.visitor_wywo:
            headers["X-Edge-Visitor-WYWO"] = "1"
        conn = http.client.HTTPConnection("127.0.0.1", 8000, timeout=15)
        try:
            with self._stream_lock:
                if self._closed:
                    return
            conn.connect()
            with self._stream_lock:
                if self._closed:
                    return
                self._stream_socket = conn.sock
            conn.request("GET", EVENTS, headers=headers)
            response = conn.getresponse()
            media = response.getheader("Content-Type", "").split(";", 1)[0]
            if response.status != 200 or media != "text/event-stream":
                raise OSError(f"pilot stream unavailable (HTTP {response.status})")
            while True:
                frame_limit = 8192 if self.linktest_live or (self.full and self._session is None) else 2048
                if self.wywo_all_posts_negotiated:
                    frame_limit = max(frame_limit, 4096)
                line = response.readline(frame_limit + 1)
                if not line:
                    raise ConnectionError("pilot stream disconnected")
                if (
                    len(line) > frame_limit
                    or not line.endswith(b"\n")
                    or response.readline(3) not in (b"\n", b"\r\n")
                ):
                    raise ValueError("invalid pilot framing")
                line = line.rstrip(b"\r\n")
                if line == b": keepalive" and self._session is not None:
                    event = {"type": "heartbeat"}
                elif line.startswith(b"data: "):
                    event = self._event(json.loads(line[6:]))
                else:
                    raise ValueError("invalid pilot stream frame")
                self._last_event = time.monotonic()
                if event is not None:
                    yield event
        finally:
            with self._stream_lock:
                self._stream_socket = None
            self._session = None
            self.wywo_session = None
            self.wywo_available = frozenset()
            self.wywo_watching = frozenset()
            self.wywo_all_posts_negotiated = False
            self.wywo_all_post_watching = frozenset()
            self.shadow_negotiated = False
            self.live_negotiated = None
            self.welcome_negotiated = False
            self.visitors_negotiated = None
            self.visitor_wywo_negotiated = False
            self.visitor_watches = {}
            self._issued = None
            self._channel_quote = None
            conn.close()

    @staticmethod
    def _channel_set(names):
        if (not isinstance(names, list) or len(names) > MAX_CHANNELS
                or not all(public_channel_name(name) for name in names) or len(names) != len(set(names))):
            raise ValueError("invalid installed public channels")
        return frozenset(names)

    def _visitor_watches(self, watches):
        if (not isinstance(watches, dict) or len(watches) > MAX_MEMBERS
                or not all(self.answers_visitor(key) for key in watches)):
            raise ValueError("invalid visitor WYWO watches")
        return {key: self._channel_set(names) for key, names in watches.items()}

    def sync_wywo(self, names, all_posts=(), *, visitor_watches=None):
        session = self.wywo_session
        if not session:
            return
        desired = frozenset(names)
        personal = frozenset(all_posts) if self.wywo_all_posts_negotiated else frozenset()
        self.wywo_watching = self.wywo_watching.intersection(desired)
        self.wywo_all_post_watching = self.wywo_all_post_watching.intersection(desired, personal)
        try:
            if not personal.issubset(desired):
                raise ValueError("invalid WYWO all-post scope")
            body = {"station": self.station, "peer": self.peer, "companion": self.name,
                    "session": session, "channels": sorted(desired)}
            if self.wywo_all_posts_negotiated:
                body["all_posts"] = sorted(personal)
            expected, accepted = {}, {}
            if self.visitor_wywo_negotiated:
                requested = {key: sorted(names) for key, names in (visitor_watches or {}).items()}
                expected = self._visitor_watches(requested)
                # Stop accepting removed channels before contacting the bridge.
                self.visitor_watches = {key: names & self.visitor_watches.get(key, frozenset())
                                        for key, names in expected.items()}
                body["visitor_watches"] = requested
            elif visitor_watches:
                raise ValueError("visitor WYWO was not negotiated")
            data = self._post(body, "/api/companion/wywo_watches")
            available = self._channel_set(data.get("available_channels"))
            watching = self._channel_set(data.get("watching"))
            approved = self._channel_set(data.get("all_posts")) if self.wywo_all_posts_negotiated else frozenset()
            if watching != desired.intersection(available) or approved != personal.intersection(watching):
                raise ValueError("WYWO watch scope mismatch")
            if self.visitor_wywo_negotiated:
                accepted = self._visitor_watches(data.get("visitor_watches"))
                if accepted != {key: names & available for key, names in expected.items()}:
                    raise ValueError("visitor WYWO watch scope mismatch")
            elif "visitor_watches" in data:
                raise ValueError("unrequested visitor watches")
            if session == self.wywo_session:
                self.wywo_available = available
                self.wywo_watching = watching
                self.wywo_all_post_watching = approved
                self.visitor_watches = accepted
        except (OSError, ValueError):
            # A revoked filter must not survive an unreachable control request.
            with self._stream_lock:
                if session == self.wywo_session:
                    self.wywo_watching = frozenset()
                    self.wywo_all_post_watching = frozenset()
                    self.visitor_watches = {}
                    if self._stream_socket is not None:
                        try:
                            self._stream_socket.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass
            raise

    def _post(self, body, endpoint=DIRECTED):
        # A busy channel can delay the single radio write past four seconds.
        # A directed send and an operator's advert wait on that write. Never repeat a lost POST.
        sending = endpoint == DIRECTED and body.get("operation") == "send"
        waits = sending or (endpoint == ADVERT and body.get("operation") == "send")
        conn = http.client.HTTPConnection("127.0.0.1", 8000, timeout=12 if waits else 4)
        try:
            try:
                headers = _auth(self.token_file) | {"Content-Type": "application/json"}
                if sending:
                    conn.connect()
            except (OSError, ValueError):
                if sending:
                    # No bytes of this POST could have reached the station.
                    return {"sent": False, "untransmitted": True, "reason": "radio unavailable"}
                raise
            conn.request(
                "POST",
                endpoint,
                body=json.dumps(body).encode("ascii"),
                headers=headers,
            )
            response = conn.getresponse()
            if response.status != 200:
                raise OSError(f"pilot directed endpoint unavailable (HTTP {response.status})")
            limit = 8192 if endpoint == "/api/companion/wywo_watches" else 4096
            if self.visitor_wywo_negotiated and endpoint == "/api/companion/wywo_watches":
                limit = 192 * 1024  # 64 keys with up to 64 public channel names each.
            raw = response.read(limit + 1)
            if len(raw) > limit:
                raise ValueError("oversize pilot response")
            doc = json.loads(raw)
            if (
                not isinstance(doc, dict)
                or doc.get("success") is not True
                or not isinstance(doc.get("data"), dict)
            ):
                raise ValueError("invalid pilot response")
            return doc["data"]
        finally:
            conn.close()

    def answers_visitor(self, key):
        """True while the station agreed to a stage in which this key is answered."""
        return (isinstance(key, str) and bool(KEY.fullmatch(key)) and key not in (self.station, self.peer)
                and self._session is not None
                and (self.visitors_negotiated == "open"
                     or (self.visitors_negotiated == "named" and key in self.visitor_keys)))

    def _body(self, key, text, timestamp, request_id=None, *, linktest=False, visitor=False, repath=False,
              flood_fallback=False):
        # The native grant decides how to route the packet. Never ask for a flood over HTTP.
        if flood_fallback is not False:
            if flood_fallback is not True or repath is not False or not self.full:
                raise ValueError("invalid flood fallback")
        if repath is not False:
            from .linktest_live import REPATH_REPLY
            if (repath is not True or linktest is not True or visitor is not False
                    or not self.full or self.live_negotiated not in ("dm", "#bot") or text != REPATH_REPLY):
                raise ValueError("invalid route check reply")
        if (
            self._session is None
            or not 0 <= time.monotonic() - self._last_event <= 15
            or (not self.answers_visitor(key) if visitor else key != self.peer)
            or (visitor and linktest)
            or not _uint32(timestamp)
            or not isinstance(text, str)
            or not 1 <= len(text.encode("utf8")) <= (150 if linktest or visitor else 120)
            or ((linktest or visitor) and not text.isprintable())
            or (linktest and not self.live_negotiated)
        ):
            raise ValueError("invalid pilot handoff or disconnected stream")
        fields = {}
        if visitor:
            fields["visitor"] = True
        if linktest:
            fields["linktest"] = True
        if self.full:
            if not isinstance(request_id, str) or not KEY.fullmatch(request_id):
                raise ValueError("verified request id required")
            fields["request_id"] = request_id
        return dict(
            **fields,
            companion_name=self.name,
            sender_public_key=self.station,
            pub_key=key,
            text=text,
            timestamp=timestamp,
        )

    def manual_discovery(self, operation, quote=None, *, proof=None, flood=False):
        """One local operator action. Uses a separate capability in the station policy.

        The advert reaches direct neighbors only, or the mesh when `flood` is true.
        """
        session = self._session
        if session is None or not 0 <= time.monotonic() - self._last_event <= 15 or not _resources_ok():
            raise ValueError("resources or connection unavailable")
        body = {"operation": operation}
        if (operation == "send" and isinstance(quote, dict) and quote.get("session") is session
                and isinstance(proof, dict) and set(proof) == {"statement", "signature"}):
            body["quote_token"] = quote["quote_token"]
            body["proof"] = proof
        elif operation != "quote":
            raise ValueError("invalid operator discovery quote")
        elif flood:
            body["flood"] = True
        result = self._post(body, ADVERT)
        if (session is not self._session or result.get("sender_public_key") != self.station
                or result.get("zero_hop") is not (not flood)):
            # The station must name the route that was asked for, on the quote and on the send.
            raise ValueError("unverified operator discovery")
        if operation == "quote":
            if (result.get("sent") is not False or not isinstance(result.get("quote_token"), str)
                    or not re.fullmatch(r"[a-f0-9]{32}", result["quote_token"])):
                raise ValueError("invalid discovery quote")
            result = result | {"resources_ok": True, "session": session}
        return result

    def _matches(self, fields, key=None, *, repath=False, flood_fallback=False):
        return (
            fields.get("sender_public_key") == self.station
            and fields.get("recipient_public_key") == (self.peer if key is None else key)
            and fields.get("is_flood") is (repath or flood_fallback)
            and fields.get("flood_fallback", False) is flood_fallback
            and fields.get("repath", False) is repath
            and _uint32(fields.get("expected_ack"))
        )

    def _channel_body(self, event, text, timestamp):
        if (not self.accepts_linktest(event) or event.get("via") != "channel" or event.get("channel") != "#bot"
                or not printable(event.get("sender"), 48) or not printable(text, 150)
                or not text.startswith(f"@[{event['sender']}] ")
                or len(f"{self.name}: {text}".encode()) > 150):
            raise ValueError("not an addressed public bot reply")
        # pub_key scopes the API credential to its commissioned pair. The
        # packet itself is a #bot group frame; the channel alias has no key.
        body = self._body(self.peer, text, timestamp, event["request_id"], linktest=True)
        body.pop("linktest")
        return body

    def _matches_channel(self, result, event):
        return (result.get("channel") == "#bot" and result.get("is_flood") is True
                and result.get("repath", False) is False
                and result.get("flood_fallback", False) is False
                and result.get("request_id") == event["request_id"]
                and result.get("sender_public_key") == self.station)

    def quote_channel(self, event, text, timestamp):
        self._channel_quote = None
        body = self._channel_body(event, text, timestamp)
        result = self._post(body | {"operation": "quote"}, BOT_REPLY)
        if result.get("sent") is False and "reason" in result:
            return {"refusal": result["reason"]}
        token = result.get("quote_token")
        if (result.get("sent") is not False or not self._matches_channel(result, event)
                or not isinstance(token, str) or not re.fullmatch(r"[a-f0-9]{32}", token)
                or not self.accepts_linktest(event)
                or type(result.get("wire_bytes")) is not int or not 1 <= result["wire_bytes"] <= 255
                or not number(result.get("observed_at")) or not 0 <= time.time() - result["observed_at"] <= 5):
            raise ValueError("unverified public bot quote")
        ok = _resources_ok()
        if ok:
            self._channel_quote = (self._session, body, token, time.monotonic())
        return result | {"resources_ok": ok}

    def send_channel(self, event, text, timestamp, quote):
        issued, self._channel_quote = self._channel_quote, None
        body = self._channel_body(event, text, timestamp)
        if (not issued or issued[0] is not self._session or issued[1] != body
                or issued[2] != quote.get("quote_token") or not 0 <= time.monotonic() - issued[3] <= 5
                or not _resources_ok()):
            raise ValueError("public bot quote unavailable")
        result = self._post(body | {"operation": "send", "quote_token": issued[2]}, BOT_REPLY)
        if result.get("sent") is True and not self._matches_channel(result, event):
            raise ValueError("uncertain public bot handoff")
        return result

    def quote(self, public_key, text, timestamp, *, request_id=None, linktest=False, visitor=False, repath=False,
              flood_fallback=False):
        self._issued = None
        if self._session is not None and not _resources_ok():
            # Ask the station for nothing while the board is short of memory, warm or loaded.
            # A quote would use up the one reply this request may get, and the station gives
            # no second quote for it. Refused here, the request stays open at the station and
            # the governor tries again in a moment. Measured on the Station G3 on 2026-12-10:
            # the admin panel worked in bursts 7 to 78 s apart, one to four seconds of a full
            # core with 190 to 370 MiB more memory, and this guard refused for about 15 s of
            # 360 s. A reply that came due in such a moment got no quote it could use and was
            # dropped, and the person heard nothing.
            return {"learned_directed": False, "refusal": STRAINED}
        body = self._body(public_key, text, timestamp, request_id, linktest=linktest, visitor=visitor,
                          repath=repath, flood_fallback=flood_fallback)
        session = self._session
        quote = self._post(body | {"operation": "quote"})
        if quote.get("reason") and quote.get("sent") is False:
            return {"learned_directed": False, "refusal": quote["reason"]}
        cost, busy, observed = (
            quote.get(k) for k in ("estimated_ms", "local_tx_pct", "observed_at")
        )
        token = quote.get("quote_token")
        if (
            session is not self._session
            or quote.get("sent") is not False
            or not self._matches(quote, public_key, repath=repath, flood_fallback=flood_fallback)
            or quote.get("queue_clear") is not True
            or not number(cost)
            or cost <= 0
            or not number(busy)
            or not 0 <= busy <= 100
            or not number(observed)
            or not 0 <= time.time() - observed <= 5
            or not isinstance(token, str)
            or not re.fullmatch(r"[A-Za-z0-9._=-]{1,256}", token)
        ):
            raise ValueError("unusable directed quote")
        quote = quote | {"learned_directed": not (repath or flood_fallback), "resources_ok": _resources_ok()}
        self._issued = (
            (session, body, token, quote["expected_ack"], time.monotonic(), repath, flood_fallback)
            if quote["resources_ok"]
            else None
        )
        return quote

    def send_directed(self, public_key, text, timestamp, quote, *, request_id=None, linktest=False,
                      visitor=False, repath=False, flood_fallback=False):
        issued, self._issued = self._issued, None
        body = self._body(public_key, text, timestamp, request_id, linktest=linktest, visitor=visitor,
                          repath=repath, flood_fallback=flood_fallback)
        if (
            not issued
            or not isinstance(quote, dict)
            or issued[0] is not self._session
            or issued[1] != body
            or issued[2] != quote.get("quote_token")
            or issued[3] != quote.get("expected_ack")
            or issued[5] is not repath
            or issued[6] is not flood_fallback
            or not self._matches(quote, public_key, repath=repath, flood_fallback=flood_fallback)
        ):
            raise ValueError("directed quote unavailable")
        # The bound quote was consumed locally and no send was posted. Once
        # the HTTP request starts, only the station can prove it didn't transmit.
        if not 0 <= time.monotonic() - issued[4] <= 5:
            return {"sent": False, "untransmitted": True, "reason": "quote expired"}
        if not _resources_ok():
            return {"sent": False, "untransmitted": True, "reason": STRAINED}
        result = self._post(body | {"operation": "send", "quote_token": issued[2]})
        if result.get("sent") is False:
            # "untransmitted" is the station's word that nothing reached the radio
            # and that it reopened this request. Anything else stays uncertain.
            reason = result.get("reason")
            return {"sent": False, "untransmitted": result.get("untransmitted") is True,
                    "reason": reason if isinstance(reason, str) else None}
        if (
            result.get("sent") is not True
            or not self._matches(result, public_key, repath=repath, flood_fallback=flood_fallback)
            or result["expected_ack"] != issued[3]
        ):
            raise ValueError("uncertain directed handoff")
        receipt = {"sent": True, "is_flood": repath or flood_fallback, "expected_ack": result["expected_ack"]}
        if repath:
            receipt["repath"] = True
        if flood_fallback:
            receipt["flood_fallback"] = True
        return receipt
