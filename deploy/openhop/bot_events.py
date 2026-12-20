"""Live link-test ingress for one commissioned companion on openHop's event loop."""

import asyncio
from collections import OrderedDict
import hashlib
import re
import time


BOT_KEY = hashlib.sha256(b"#bot").digest()[:16]
BOT_TAG = hashlib.sha256(BOT_KEY).digest()[0]
PUBLIC_VERBS = {"ping", "path", "multi", "alive", "help", "about"}
DM_VERBS = PUBLIC_VERBS | {"trace", "health"}


def command(text, bot, via):
    if not isinstance(text, str) or not isinstance(bot, str):
        return None
    rest = " ".join(text.split()).removeprefix("!").lstrip()
    mention, close, tail = rest.partition("]")
    addressed = bool(close and (mention + close).casefold() == f"@[{bot}]".casefold())
    if addressed:
        rest = tail.lstrip(" ,:")
    head, _, tail = rest.partition(" ")
    if head.casefold().rstrip(",:") == "llm":
        addressed = True
        rest = tail.strip()
    if via == "channel" and not addressed:
        return None
    verb = rest.partition(" ")[0].casefold().strip("?!.,:")
    verbs = PUBLIC_VERBS if via == "channel" else DM_VERBS
    if verb in verbs:
        return {"text": "LLM " + verb.upper()}
    if via == "dm" and rest:
        question = " ".join("".join(c if 32 <= ord(c) < 127 else " " for c in rest).split())[:80]
        if question:
            return {"text": "LLM ASK", "question": question}
    return {"text": "LLM HELP"}


def public_command(payload, bot, muted):
    # The hash is a prefilter only. Authenticate exactly the canonical public
    # hashtag key, independent of all private or occupied channel slots.
    if not (19 <= len(payload) <= 184 and payload[0] == BOT_TAG and (len(payload) - 3) % 16 == 0):
        return None
    from openhop_core.protocol.crypto import CryptoUtils
    try:
        plain = CryptoUtils.mac_then_decrypt(BOT_KEY, BOT_KEY.ljust(32, b"\0"), bytes(payload[1:]))
        if len(plain) < 5 or plain[4] >> 2:
            return None
        sender, sep, text = plain[5:].rstrip(b"\0").decode("utf8").partition(": ")
        if (not sep or not sender or len(sender.encode()) > 48 or sender.strip() != sender
                or not sender.isprintable() or any(c in sender for c in "[]|")
                or sender.casefold() in muted or not text.isprintable()):
            return None
        verb = command(text, bot, "channel")
        if verb:
            return dict(**verb, sender=sender, via="channel", channel="#bot", public_channel=True)
    except (ValueError, UnicodeError):
        pass
    return None


class BotIngress:
    def __init__(self, sub, scope, muted):
        self.sub = sub
        self.scope = scope
        self.muted = {s.casefold() for s in muted if isinstance(s, str)}
        self.muted.add(sub.name.casefold())
        self.pending = {}
        self.recent = OrderedDict()
        self.grants = {}

    def close(self):
        for _, timer, _ in self.pending.values():
            timer.cancel()
        self.pending.clear()
        self.grants.clear()
        self.recent.clear()

    def observe_copy(self, digest, obs):
        item = self.pending.get(digest)
        if item is None:
            return
        event, _, deadline = item
        if time.monotonic() >= deadline:
            return
        paths = obs.get("path_hashes", [])
        route = obs.get("route")
        if route == "unknown" or (route == "relayed" and not paths):
            event["multi_complete"] = False
            return
        row = dict(route=route, hops=obs["hops"])
        if paths:
            row["path_hashes"] = list(paths)
        routes = event["routes"]
        if row not in routes:
            if len(routes) < 16 and sum(sum(map(len, r.get("path_hashes", ()))) for r in routes) + sum(map(len, paths)) <= 1024:
                routes.append(row)
            else:
                event["multi_complete"] = False

    def begin(self, digest, obs, fields):
        now = time.monotonic()
        while self.recent and next(iter(self.recent.values())) <= now:
            self.recent.popitem(last=False)
        if digest in self.recent or len(self.recent) >= 128:
            return
        self.recent[digest] = now + 30
        evidence = dict(obs, source="sx1262_rx", verified=True, packet_id=digest, request_id=digest)
        ev = dict(type="linktest_live", received_at=time.time(), packet_id=digest,
                  request_id=digest, reception_id=obs["reception_id"], observation=evidence,
                  recipient_key=self.sub.station, **fields)
        if ev["via"] == "dm":
            ev.update(public_key=self.sub.peer, verified=True)
            evidence["public_key"] = self.sub.peer
        if ev["text"] == "LLM MULTI":
            if len(self.pending) == 8:
                return
            ev.update(routes=[], multi_complete=True)
            timer = asyncio.get_running_loop().call_later(6, self.finish, digest)
            self.pending[digest] = ev, timer, now + 6
            self.observe_copy(digest, obs)
        else:
            self.publish(ev)

    def finish(self, digest):
        item = self.pending.pop(digest, None)
        if item and self.sub.active():
            self.publish(item[0])
        if item and item[0].get("via") == "dm" and digest not in self.sub.bot_dm_grants.entries:
            # Remembered while its copies came in (pilot_events.on_dm), and given nothing after
            # all: a retry of it is a request of its own.
            self.sub.messages.forget(digest)

    def publish(self, event):
        # Give the existing pilot's control and privacy commands priority. A
        # dropped live request has no send grant and cannot be flushed later.
        if self.sub.queue.qsize() >= 4 or self.sub.overflow.is_set():
            return
        if event["via"] == "dm":
            repath = event["text"] == "LLM REPATH"
            if not self.sub.offer_dm(self.sub.bot_dm_grants, event["request_id"], event["observation"],
                                     repath=repath, ping=event["text"] == "LLM PING"):
                return
            # A directed PING has no incoming relay list. Tell the formatter
            # only whether a recent relay path is available for this reply.
            if (event["text"] == "LLM PING" and event["observation"].get("route") == "unknown"
                    and self.sub.bot_dm_grants.return_path(event["request_id"])):
                event["short_ping"] = True
            # A plain DM ends a tour under way, and may be the one that starts the welcome.
            self.sub.follow_ups(event, "REPATH" if repath else None, accepted_by=self.sub.bot_dm_grants)
        else:
            now = time.monotonic()
            self.grants = {k: v for k, v in self.grants.items() if v[1] > now}
            if len(self.grants) >= 128:
                return
            self.grants[event["request_id"]] = (f"@[{event['sender']}] ", now + 24)
        self.sub.put(event)

    def claim_channel(self, request_id, text):
        grant = self.grants.pop(request_id, None)
        if grant and grant[1] > time.monotonic() and text.startswith(grant[0]) and len(text) > len(grant[0]):
            return grant[1]
        return None
