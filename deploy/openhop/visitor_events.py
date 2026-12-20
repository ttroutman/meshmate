"""Direct messages from people the station has not approved ("visitors"), on openHop's event loop.

The station answers one approved handset (pilot_events.py). This module is the narrow second
path for everyone else, and it is off unless the station's policy file names a stage and the
worker asks for that same stage when it connects (LIVE_HELP.md):

  count   one number goes to the worker: how many such messages arrived. No key, no text.
  shadow  each message goes to the worker marked as shadow, with no reply opportunity. The
          worker works out what it would have said and transmits nothing.
  named   the keys listed in the policy are answered. Every other key stays in shadow.
  open    any contact is answered.

What holds in every stage:

- Only a message that openHop's own handler decrypted and authenticated for this companion
  arrives here, so the sender's key is the one whose shared secret opened it.
- A reply opportunity is kept under the key whose message opened it. The reply endpoint
  looks it up by the key the reply is addressed to (directed_reply.py), so a reply can go to
  the person who wrote and to nobody else.
- This side has a limit of its own, looser than the worker's, so that a flood of messages
  never reaches the worker. Over it a message is counted and dropped.
- A visitor's message never ends the worker's connection and never takes the place of the
  approved handset's commands: it is passed only while the queue to the worker is nearly
  empty.
- Nothing is written to disk. The table of recent senders lives in memory for ten minutes.
"""

from collections import OrderedDict
import hashlib
import math
import queue
import re
import threading
import time

if __package__ == "repeater.web":
    from .bot_events import command as plain_command
    from .pilot_requests import VISITOR_FOLLOW_UPS, Messages, RequestGrants, ReturnPath, message_id, saved_route
    from .wywo_channels import channel_command, valid_alias
else:
    from deploy.openhop.bot_events import command as plain_command
    from deploy.live.pilot_requests import VISITOR_FOLLOW_UPS, Messages, RequestGrants, ReturnPath, message_id, saved_route
    from mesh_edge.wywo_channels import channel_command, valid_alias


STAGES = ("count", "shadow", "named", "open")
KEY = re.compile(r"[a-f0-9]{64}")
WINDOW = 600
# Messages passed to the worker in ten minutes: from one key, and from all visitors. The
# worker's own limits (mesh_edge/visitors.py) are tighter and decide what is answered.
PER_KEY = 24
ALL_KEYS = 3 * PER_KEY
# Separate bound on how many senders can have a live entry at once.
MAX_KEYS = 64
# Messages an hour that may be given follow-up opportunities, for the welcome and TOUR.
# The worker starts far fewer (welcomes_per_hour in mesh_edge/config.py, four at most).
FOLLOW_UP_GRANTS = 16
# One key is given follow-ups at most this often.
FOLLOW_UP_EVERY = 600
# The commands after which a welcome may follow, and TOUR itself. Nothing that deletes,
# stores or asks for consent starts more transmissions. A plain message may carry one too.
WELCOME_AFTER = frozenset(("HELP", "HELP PING", "HELP MESH", "MESH", "TOUR"))


def scope(stage, keys):
    """What the worker and the station must both name at connect, or None for a policy that names nothing usable.

    The stage, and for the named stage a digest of the listed keys with it, so that two ends
    with different lists agree on nothing. mesh_edge/live_openhop.py holds the same function.
    """
    if stage != "named":
        return stage if stage in STAGES else None
    if not isinstance(keys, (list, tuple, frozenset)) or not all(isinstance(key, str) for key in keys):
        return None
    return "named:" + hashlib.sha256(",".join(sorted(keys)).encode("utf-8")).hexdigest()


class VisitorIngress:
    """One per worker connection. Every mutating call runs on the openHop daemon loop."""

    def __init__(self, sub, stage, keys, canonical):
        if stage not in STAGES:
            raise ValueError("invalid visitor stage")
        if (not isinstance(keys, list) or len(keys) > 4 or len(set(keys)) != len(keys)
                or not all(isinstance(key, str) and KEY.fullmatch(key) for key in keys)
                or any(key in (sub.station, sub.peer) for key in keys)
                or (stage == "named") != bool(keys)):
            raise ValueError("invalid visitor keys")
        self.sub = sub
        self.stage = stage
        self.keys = frozenset(keys)
        self.canonical = canonical
        # Packet hash -> (expiry, sender's grants or None). A flooded message
        # arrives once per route, and each copy is published. It is counted and passed once.
        self.recent = OrderedDict()
        # Sender key -> what the limit and the reply need. In memory only.
        self.people = OrderedDict()
        self.passed = []
        self.follow_ups = []
        self.lock = threading.Lock()
        self.tally = {"seen": 0, "passed": 0, "limited": 0}
        # Later attempts of a message that already has its reply opportunity. Told to the
        # worker with the other numbers, and only when there were any.
        self.repeats = 0

    @property
    def replies(self):
        """True in the stages where somebody other than the approved handset is answered."""
        return self.stage in ("named", "open")

    def listed(self, key):
        return self.stage == "open" or (self.stage == "named" and key in self.keys)

    def _owner(self, alias):
        """Resolve a single current contact, even if a collision is with a nonparticipant.

        Public mentions have no key. Recheck the companion's live roster each time so a
        renamed, evicted or newly ambiguous contact cannot inherit someone's watch.
        """
        sub = self.sub
        if not sub.visitor_wywo or not valid_alias(alias):
            return None
        folded = alias.casefold()
        if any(not isinstance(reserved, str) or folded == reserved.casefold() for reserved in (sub.alias, sub.name)):
            return None
        found = None
        for contact in sub.bridge.contacts.get_all():
            if not isinstance(contact.name, str) or contact.name.casefold() != folded:
                continue
            if found is not None or not valid_alias(contact.name):
                return None
            key = contact.public_key
            if (not isinstance(key, bytes) or len(key) != 32 or key.hex() in (sub.peer, sub.station)
                    or not self.listed(key.hex())):
                return None
            found = (key.hex(), contact.name)
        return found

    def on_mention(self, frame, alias):
        """Only a visitor's own watched channel may carry a mention to their inbox."""
        sub = self.sub
        if sub.queue.qsize() >= 4 or sub.overflow.is_set():
            return
        owner = self._owner(alias)
        if owner is None or frame["channel"] not in sub.visitor_watches.get(owner[0], ()):
            return
        try:
            sub.queue.put_nowait(dict(frame, visitor_key=owner[0], visitor_alias=owner[1]))
        except queue.Full:
            pass  # A visitor mention cannot end the worker's connection.

    def _count(self, name):
        with self.lock:
            self.tally[name] += 1

    def take(self):
        """The counts since the last call, for the worker. None when there is nothing to tell."""
        with self.lock:
            if not any(self.tally.values()) and not self.repeats:
                return None
            taken, self.tally = self.tally, dict.fromkeys(self.tally, 0)
            if self.repeats:
                taken["repeats"], self.repeats = self.repeats, 0
        return taken

    def accepted(self, digest):
        """True when this message was given a reply opportunity. Its later copies need no second answer."""
        entry = self.recent.get(digest)
        return entry is not None and entry[1] is not None and entry[0] > time.monotonic()

    def observe_copy(self, digest, observation):
        if self.accepted(digest):
            self.recent[digest][1].observe_copy(digest, observation)

    def grants_for(self, key):
        """The reply opportunities opened by this key's own messages, or None."""
        if not self.listed(key):
            return None
        person = self.people.get(key)
        return person["grants"] if person else None

    def acknowledge_recovery(self, tag):
        for person in self.people.values():
            person["grants"].acknowledge_recovery(tag)

    def heard_exchange(self, prefix):
        """A flooded copy of a DM exchange with a key that begins with this byte was heard."""
        for key, person in self.people.items():
            if key[:2] == prefix:
                person["grants"].heard_exchange()

    def recent_path(self, key):
        """The way back of the matching visitor's latest flooded DM, until it expires. Reading
        it never refreshes it."""
        person = self.people.get(key) if self.listed(key) else None
        recent = person and person.get("last_flood")
        now = time.monotonic()
        if recent and 0 <= now - recent[0] < 60 and now < recent[1].expires:
            return recent[1].path
        return ()

    def expire_paths(self, now):
        for person in self.people.values():
            person["grants"].routes.prune(now)
            recent = person.get("last_flood")
            if recent and not 0 <= now - recent[0] < 60:
                del person["last_flood"]

    def _prune(self, now):
        while self.recent and next(iter(self.recent.values()))[0] <= now:
            self.recent.popitem(last=False)
        self.passed = [stamp for stamp in self.passed if stamp > now - WINDOW]
        self.follow_ups = [stamp for stamp in self.follow_ups if stamp > now - 3600]
        for key in [key for key, person in self.people.items()
                    if not person["grants"].open() and not any(stamp > now - WINDOW for stamp in person["times"])]:
            del self.people[key]

    def on_dm(self, event, capture):
        """A typed MessageEvent from a key other than the approved handset's."""
        sub = self.sub
        key = event.sender_key
        if (not isinstance(key, bytes) or len(key) != 32 or type(event.txt_type) is not int
                or event.txt_type != 0 or event.sender_prefix or not isinstance(event.text, str)):
            return
        sender = key.hex()
        if sender in (sub.station, sub.peer):
            return
        packet_hash = event.packet_hash
        if not isinstance(packet_hash, str) or not KEY.fullmatch(packet_hash.lower()):
            return
        digest = packet_hash.lower()
        now = time.monotonic()
        self._prune(now)
        if digest in self.recent:
            return
        if len(self.recent) >= 256:
            self._count("limited")
            return
        self.recent[digest] = (now + 60, None)
        self._count("seen")
        if self.stage == "count":
            return
        text = event.text
        person = self.people.get(sender)
        observation = None
        if capture and capture[0] is sub and capture[1] == digest and isinstance(capture[2], dict):
            observation = dict(capture[2])
        physical = observation is not None and len(capture) == 5
        ident = message_id(sender, getattr(event, "timestamp", None), text)
        first = person["messages"].repeat_of(ident, now, person["grants"]) if person else None
        if first is not None:
            # The same message again. The person's radio got no receipt for an earlier attempt
            # and sent it with the next attempt number, which makes it another packet. The
            # companion has acknowledged this attempt too. It is still the one request: nothing
            # is opened for it, and the reply and the reply's recovery stay as they are.
            self.recent[digest] = (now + 60, person["grants"])
            if physical and not capture[3]:
                grants = person["grants"]
                grants.repeated(first, digest, observation, observed_at=capture[4])
                # A flooded attempt supersedes an older path, as a new flood does (below), and
                # its own way back is the one kept for the person's next directed DMs. Not a
                # retry of LEAVE, which cleared it.
                entry = grants.entries.get(first)
                if entry is not None and getattr(entry.route, "packet", None) == digest:
                    route = entry.route  # repeated() moved the first attempt's way back to this one.
                else:
                    route = ReturnPath(observation, capture[4], capture[4] + 60)
                if route.path and not (entry is not None and getattr(entry.route, "leaving", False)):
                    person["last_flood"] = (capture[4], route)
                else:
                    person.pop("last_flood", None)
            with self.lock:
                self.repeats += 1
            return
        if person:
            person["grants"].drop_recovery()
        # Even an unanswered flood supersedes an older path. Directed packets
        # carry no relay history and cannot refresh the original timestamp.
        if person and physical and not capture[3]:
            person.pop("last_flood", None)
        if len(text) > 255 or text.strip().upper() == "REPATH":
            return
        if len(text) <= 32:
            command = self.canonical(text)
        elif sub.visitor_wywo and self.listed(sender) and text == " ".join(text.split()):
            command = channel_command(text)
        else:
            command = None
        fields = {"text": command}
        if command is None:
            # A plain message: a link test by name, or a question for the keyword table. It
            # is answered from the reception of this very message, so that must be known.
            fields = plain_command(text, sub.name, "dm") if observation is not None else None
            if not fields:
                return
        recent_path = self.recent_path(sender) if physical and capture[3] else ()
        path_until = (person["last_flood"][0] + 60 if recent_path else
                      capture[4] + 60 if physical else None)
        if person and command == "LEAVE":
            person.pop("last_flood", None)
            person["grants"].routes.clear()
        times = [stamp for stamp in person["times"] if stamp > now - WINDOW] if person else []
        if (len(times) >= PER_KEY or len(self.passed) >= ALL_KEYS
                or (person is None and len(self.people) >= MAX_KEYS)
                or sub.queue.qsize() >= 4 or sub.overflow.is_set()):
            # Over this side's limit, or the approved handset's traffic needs the queue.
            self._count("limited")
            return
        if person is None:
            person = self.people[sender] = {"times": [], "grants": RequestGrants(), "follow": None,
                                            "messages": Messages()}
        person["times"] = times + [now]
        self.passed.append(now)
        live = self.replies and self.listed(sender)
        dm = dict(type="visitor", verified=True, recipient_key=sub.station, public_key=sender,
                  request_id=digest, received_at=time.time(), **fields)
        if live:
            grants = person["grants"]
            # Anything new from a person withdraws what was left of their welcome.
            grants.drop_follow_ups()
            if not grants.offer(digest, observation, recent_path=recent_path, path_until=path_until,
                                leaving=command == "LEAVE", observed_at=capture[4] if physical else None,
                                ping=physical and fields.get("text") == "LLM PING",
                                saved=saved_route(sub.bridge, key)):
                return
            # Warn on the last admitted request only. Both rolling windows
            # must have room before this radio's next request can pass.
            full = [stamps[0] for stamps, cap in ((person["times"], PER_KEY), (self.passed, ALL_KEYS))
                    if len(stamps) == cap]
            if full:
                dm["request_retry_after"] = min(WINDOW, max(1, math.ceil(WINDOW - (now - max(full)))))
            self.recent[digest] = (now + 60, grants)
            if physical and not capture[3] and command != "LEAVE" and grants.return_path(digest):
                person["last_flood"] = (capture[4], grants.entries[digest].route)
            if sub.visitor_wywo:
                # Use only the contact found by the authenticated full key. Never
                # take the name from the DM text, its prefix, or an unverified label.
                contact = sub.bridge.contacts.get_by_key(key)
                owner = self._owner(contact.name) if contact is not None else None
                if owner is not None and owner[0] == sender:
                    dm["alias"] = owner[1]
            if ((command is None or command in WELCOME_AFTER) and len(self.follow_ups) < FOLLOW_UP_GRANTS
                    and (person["follow"] is None or now - person["follow"] >= FOLLOW_UP_EVERY)):
                count = grants.offer_follow_ups(digest, count=VISITOR_FOLLOW_UPS)
                if count:
                    person["follow"] = now
                    self.follow_ups.append(now)
                    dm["follow_ups"] = count
        else:
            dm["shadow"] = True
        if observation is not None:
            if command is not None:
                observation.pop("path_hashes", None)
            dm.update(packet_id=digest, reception_id=observation["reception_id"])
            dm["observation"] = dict(**observation, public_key=sender, packet_id=digest, request_id=digest,
                                     verified=True, source="sx1262_rx")
        try:
            sub.queue.put_nowait(dm)
        except queue.Full:
            # Never the overflow flag: a visitor's message must not end the worker's connection.
            self._count("limited")
            return
        self._count("passed")
        if live:
            # Remembered only once it has its opportunity and is on its way to the worker.
            person["messages"].remember(ident, digest, now)

    def close(self):
        self.people.clear()
        self.recent.clear()
