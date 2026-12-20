"""One expiring reply opportunity per authenticated inbound command on a live stream.

TOUR and a first welcome can get up to four follow-ups. Any reply can be sent once as a
flood, as a companion radio sends it, when the station holds no route to the person or a
directed reply got no receipt. A newer message from that key withdraws these opportunities.
"""

import hashlib
import re
import time
from dataclasses import dataclass
from typing import NamedTuple


# How long one authenticated command may be answered. The worker holds a reply for up
# to 75 s (DEFER_SECONDS in mesh_edge/governor.py) when the sender's spacing or a busy
# radio delays it, and then needs one quote and one send.
GRANT_SECONDS = 90
# A companion that gets no receipt sends its message again with the next attempt number, so
# every attempt is another packet with another hash (BaseChatMesh::composeMsgPacket). All
# attempts of one message share its sender, its timestamp and its words. A later attempt is
# the same request, and opens nothing, for this long after the first one. After that it is
# the same request only while the reply is still to be sent or its flood still to come.
# Otherwise it is answered again, as a message is that somebody still sends: a radio still
# trying after the reply and its flood have gone out got neither, and its last attempt is
# usually the flood that teaches a route.
MESSAGE_SECONDS = 30
# The attempts of one message span about 45 s: on December 14 a radio's four came at 0, 23,
# 35 and 46 s, the last of them flooded. A later flooded attempt holds the reply, or the
# flood that follows a directed one, only within this span of the first attempt, so that a
# radio that never stops flooding the same message cannot hold its own reply back.
RETRY_SPAN = 45
MESSAGES = 32
REPATH_REPLY = "Route check. Send PING."
REPATH_SECONDS = 600
# A companion floods a DM when it has no route, and floods it again when a directed send gets
# no receipt. The peer answers a flood with a PATH, which is how either end learns a route.
# The station does the same for its replies, inside these bounds: floods are repeated by every
# repeater in range, so one person can draw only a few in ten minutes, and so can everyone.
FLOOD_WINDOW = 600
FLOODS_PER_PEER = 6
FLOODS_ALL = 12
# A directed reply waits this long for its receipt, or the firmware's own timeout for the
# route when that is longer, before the same words are flooded. The firmware's timeout for
# two hops is about six seconds. mesh_edge/live_help.py holds the same number (ACK_WINDOW).
ACK_FLOOR = 10
# A relay heard this clearly or better is a sound first hop for a reply. One heard more
# weakly counts as one hop longer, so a strong neighbour that adds a hop is preferred to it:
# a directed packet is sent once and no relay repeats a hop that failed.
SOLID_SNR_DB = 8
# After a flooded DM the two radios exchange PATHs within a few seconds. A reply that has
# no route yet waits this long from the message's arrival before it is flooded.
ROUTE_GRACE = 6
# A companion floods a DM to a contact only when it holds no working route to it: on first
# contact, or after its directed attempts went unanswered. Every repeater in range repeats
# such a DM, and then the station's PATH return, for some seconds. The reply's first
# transmission waits until none of that has been heard for SETTLE_QUIET seconds, never less
# than SETTLE_MIN after the DM's first copy and never more than SETTLE_MAX. (December 14:
# copies of one exchange were heard for 2 to 4 s on a calm channel and for 10 s and more on
# a busy one, and a reply sent 4 to 5 s after the DM was not acknowledged once in six.)
SETTLE_MIN = 4
SETTLE_QUIET = 1.5
SETTLE_MAX = 10
# The reply then goes out once as a directed packet when this DM showed a way to send one:
# along the reversed relay path of its best copy, or with no relay when its first copy was
# heard clearly and the saved route is zero hops. One flood follows if no receipt comes
# (ACK_FLOOR). With no such way the reply is flooded, as the DM was, while the flood limits
# have room. It is also flooded first when the last directed reply to this key was left
# without a receipt less than this long ago.
ESCALATE_SECONDS = 60
# If the worker has not taken that flood this long after it became possible (its own count of
# floods can be full when the station's is not, after a repeater restart), the reply is
# quoted along the saved route after all, so that the message is not left unanswered.
MIRROR_PATIENCE = 8
# How many more replies one message may get, and for how long. The worker sends them one
# at a time, each after the last was acknowledged, and the station admits one only while
# the repeater has transmit time to spare (FOLLOW_UP_SHARE in directed_reply.py), so a
# tour can take a few minutes on a busy mesh. mesh_edge/tour.py holds the same two
# numbers and the same id function. Tests keep them equal.
FOLLOW_UPS = 4
FOLLOW_UP_SECONDS = 300
# A person the station has not approved gets a shorter welcome: two follow-ups
# (deploy/openhop/visitor_events.py). mesh_edge/visitors.py holds the same number.
VISITOR_FOLLOW_UPS = 2


def valid_request(request_id):
    return isinstance(request_id, str) and bool(re.fullmatch(r"[a-f0-9]{64}", request_id))


def follow_up_id(request_id, n):
    """The request id of the n-th follow-up reply to a message. It names no other message."""
    return hashlib.sha256(f"{request_id}:follow-up:{n}".encode("ascii")).hexdigest()


def flood_fallback_id(request_id):
    return hashlib.sha256(f"{request_id}:flood-fallback".encode("ascii")).hexdigest()


def reply_digest(text, timestamp):
    """What a resend must match: the same words with the same sender timestamp."""
    return hashlib.sha256(f"{timestamp}:".encode("ascii") + text.encode("utf-8")).digest()


def message_id(sender, timestamp, text):
    """What every attempt of one DM shares, or None when the event does not carry it."""
    if (not isinstance(sender, str) or type(timestamp) is not int or not 0 <= timestamp <= 0xffffffff
            or not isinstance(text, str)):
        return None
    return hashlib.sha256(f"{sender}:{timestamp}:".encode("ascii")
                          + text.encode("utf-8", "surrogatepass")).hexdigest()


class Messages:
    """The packet that first carried each recent message of one sender. No words are kept."""

    def __init__(self):
        self.first = {}

    def repeat_of(self, ident, now, *tables):
        """The request this attempt belongs to, or None when it is a request of its own.

        tables: the RequestGrants that may hold the first attempt's opportunity.
        """
        self.first = {key: entry for key, entry in self.first.items() if now < entry[0] + GRANT_SECONDS}
        entry = self.first.get(ident) if ident else None
        if entry is None:
            return None
        if now < entry[0] + MESSAGE_SECONDS or any(table.unsettled(entry[1]) for table in tables):
            return entry[1]
        # The reply went out and its flood too, and that was a while ago. Whoever still
        # sends this message has it answered again, as any message is.
        return None

    def remember(self, ident, request_id, now):
        if ident and (ident in self.first or len(self.first) < MESSAGES):
            self.first[ident] = (now, request_id)

    def forget(self, request_id):
        """The message that request_id first carried was given no reply opportunity after all."""
        self.first = {key: entry for key, entry in self.first.items() if entry[1] != request_id}


def saved_route(bridge, key):
    """The contact's saved route (out_path_len, out_path) as it is now, or None without one to read."""
    try:
        contact = bridge.contacts.get_by_key(key)
        return (contact.out_path_len, bytes(contact.out_path or b"")) if contact is not None else None
    except Exception:
        return None


def reverse_path(observation):
    """Reverse complete relay hashes from this DM's physical flood reception only."""
    if not isinstance(observation, dict) or observation.get("route") != "relayed":
        return ()
    hops = observation.get("hops")
    hashes = observation.get("path_hashes")
    if (type(hops) is not int or not 1 <= hops <= 63
            or not isinstance(hashes, list) or len(hashes) != hops):
        return ()
    # Each relay contributes one 1-, 2- or 3-byte hash. The wire path holds 64 bytes.
    digits = len(hashes[0]) if isinstance(hashes[0], str) else 0
    if (digits not in (2, 4, 6) or hops * (digits // 2) > 64
            or any(not isinstance(h, str) or len(h) != digits or not re.fullmatch(r"[0-9a-fA-F]+", h)
                   for h in hashes)):
        return ()
    return tuple(bytes.fromhex(h) for h in reversed(hashes))


class ReturnPath:
    """A DM and its pages share the same route and original observation expiry."""

    def __init__(self, observation, now, path_until=None):
        self.path = reverse_path(observation)
        self.observed = now if self.path else None  # Borrowed paths cannot challenge a saved route.
        self.rank = self._rank(self.path, observation) if self.path else None
        # Copies are collected until the reply is quoted (claim). A flooded DM's reply is
        # not quoted before SETTLE_MIN.
        self.until = now + SETTLE_MAX
        self.expires = path_until if path_until is not None else now + 60
        # When the first copy was heard, and the last copy of the DM or of the station's own
        # flood to this key (settle_wait).
        self.first = self.heard = now
        # The first copy of the attempt the wait counts from: the latest flooded one (again).
        self.settle = now
        snr = observation.get("snr_db") if isinstance(observation, dict) else None
        self.zero_hop = isinstance(observation, dict) and observation.get("route") == "direct"
        self.solid = self.zero_hop and type(snr) in (int, float) and snr >= SOLID_SNR_DB

    def again(self, observation, now):
        """A later attempt of the same message came by flood. Its reception is the newer
        evidence of the way back, and the repeaters are repeating it now."""
        newer = ReturnPath(observation, now, None)
        self.path, self.observed, self.rank = newer.path, newer.observed, newer.rank
        self.zero_hop, self.solid = newer.zero_hop, newer.solid
        self.until, self.expires = newer.until, newer.expires
        self.settle = min(now, self.first + RETRY_SPAN)
        self.heard = max(self.heard, now)

    @staticmethod
    def _rank(path, observation):
        # The receiver measures only the last link, which is the reply's first hop. Avoid
        # repeated relay IDs, then minimize hops, counting a weakly heard first hop as one
        # more. Prefer the clearer last hop between equal routes.
        snr, rssi = observation.get("snr_db"), observation.get("rssi_dbm")
        solid = type(snr) in (int, float) and snr >= SOLID_SNR_DB
        return (len(set(path)) == len(path), -len(path) - (not solid),
                snr if type(snr) in (int, float) else -129,
                rssi if type(rssi) in (int, float) else -256)

    def observe(self, observation):
        now = time.monotonic()
        self.heard = max(self.heard, now)
        if now >= self.until:
            return
        path = reverse_path(observation)
        if not path:
            return
        if self.path:
            if len(path[0]) != len(self.path[0]):
                return
        elif not self.zero_hop or self.solid:
            # A later copy supplies a relay path only for a flood whose first copy was heard
            # weakly with no relay between: a handset at the edge of direct range.
            return
        rank = self._rank(path, observation)
        if self.rank is None or rank > self.rank:
            self.path, self.rank = path, rank
            if self.observed is None:
                self.observed = self.settle


class Grant(NamedTuple):
    deadline: float
    claimed: bool
    route: ReturnPath
    repath: bool = False


@dataclass
class Recovery:
    """The one flood a request's reply may get. ack, sent and handed are set by a directed handoff."""
    source: str
    fallback: str
    ack: int | None = None
    ready: float = 0
    sent: bytes | None = None
    mirror: bool = False
    handed: float = 0
    # When a later flooded attempt of the same message arrived while the flood was still to come.
    hold: float | None = None


class SavedRoute:
    """Two recent directed handoffs, scoped to one key on one subscription.

    Keep a fingerprint of the saved contact route and the two receipt slots.
    The slots contain only an expiry and an ACK flag. A fast or late native
    ACK is evidence of a working path, even if the worker missed the event.
    """

    def __init__(self):
        self.clear()

    def clear(self):
        self.fingerprint = None
        self.attempts = []

    def prune(self, now):
        self.attempts = [item for item in self.attempts if 0 <= now - item[0] < 600]
        if not self.attempts:
            self.fingerprint = None

    def select(self, n, path):
        fingerprint = hashlib.sha256(bytes([n]) + path).digest() if path else None
        if self.fingerprint != fingerprint:
            self.clear()
            self.fingerprint = fingerprint

    def sent(self, n, path, slot, timeout_ms):
        self.select(n, path)
        now = time.monotonic()
        deadline = now + min(120, max(ACK_FLOOR, timeout_ms / 1000))
        self.attempts = self.attempts[-1:] + [(now, deadline, slot)]

    def missed_twice(self, observed):
        now = time.monotonic()
        return (observed is not None and len(self.attempts) == 2
                and all(not slot.acknowledged and deadline <= observed and 0 <= now - sent < 600
                        for sent, deadline, slot in self.attempts))


class RequestGrants:
    """All mutating calls run on the openHop daemon loop. No payload is retained."""

    def __init__(self, routes=None):
        self.routes = routes if routes is not None else SavedRoute()
        self.entries = {}
        self.follow_ups = set()
        self.repath_until = 0
        self.recovery = None
        # (when it was handed to the radio, tag) of the last directed reply left without its receipt.
        self.missed = None
        # The packet of a later attempt -> the request its message belongs to (repeated).
        self.aliases = {}

    def offer(self, request_id, observation=None, *, repath=False, recent_path=(), path_until=None, ping=False,
              leaving=False, observed_at=None, saved=None):
        if not valid_request(request_id):
            return False
        now = time.monotonic()
        self.entries = {key: grant for key, grant in self.entries.items() if grant.deadline > now}
        self.follow_ups.intersection_update(self.entries)
        self.aliases = {packet: source for packet, source in self.aliases.items() if source in self.entries}
        if request_id in self.entries or len(self.entries) >= 128:
            return False
        self.drop_recovery()
        if repath and now < self.repath_until:
            return False
        # MULTI collects copies for six seconds. A receipt window that
        # closed during collection had not yet elapsed when this DM arrived.
        route = ReturnPath(observation, now if observed_at is None else observed_at, path_until)
        route.leaving = leaving
        # pilot_events.py names a route only for a packet that was itself a flood.
        route.flooded = isinstance(observation, dict) and observation.get("route") in ("direct", "relayed")
        # The contact's saved route (out_path_len, out_path) when the DM arrived, if the caller knows it.
        route.saved = saved
        if recent_path and not route.path:
            route.path, route.until = recent_path, 0
        self.entries[request_id] = Grant(now + GRANT_SECONDS, False, route, repath)
        if not repath:
            # Every reply has the companion's own recovery. REPATH is itself a flood.
            self.recovery = Recovery(request_id, flood_fallback_id(request_id))
        return True

    def drop_recovery(self):
        if self.recovery:
            if self.recovery.ack is not None:
                # Its directed reply went out and no receipt has come (acknowledge_recovery).
                self.missed = (self.recovery.handed, self.recovery.ack)
            self.entries.pop(self.recovery.fallback, None)
            self.recovery = None

    def acknowledge_recovery(self, tag):
        """A receipt. True when it is the one this table's directed reply waits for."""
        if self.missed and self.missed[1] == tag:
            self.missed = None  # A late receipt: that directed route works.
        if self.recovery and self.recovery.ack == tag:
            self.recovery.ack = None
            # The last directed reply to this radio got its receipt. One that missed before
            # it says nothing about the route now (directed_first).
            self.missed = None
            self.drop_recovery()
            return True
        return False

    def unsettled(self, request_id):
        """True while this request's reply has not been quoted, or the one flood of its recovery is still to come."""
        entry = self.entries.get(request_id)
        if entry is None or entry.deadline <= time.monotonic():
            return False
        if not entry.claimed:
            return True
        flood = self.entries.get(self.recovery.fallback) if self.recoverable(request_id) else None
        return flood is not None and not flood.claimed

    def repeated(self, request_id, packet, observation=None, *, observed_at=None):
        """A later attempt of this request's message arrived: the same words in another packet.

        It opens nothing and withdraws nothing. When it came by flood, the repeaters are
        repeating it now, and what is still to be sent waits for them as it waited for the
        first attempt's: the reply itself, which then goes back the way this attempt came,
        or the one flood that follows a directed reply. A reply that has gone out with
        nothing to follow is left as it is. The saved route is still compared with the one
        held when the first attempt arrived: whatever changed it since is the radio's own
        PATH (directed_first).
        """
        entry = self.entries.get(request_id)
        now = time.monotonic()
        if (entry is None or entry.deadline <= now or entry.repath or request_id in self.follow_ups
                or not self.recoverable(request_id)
                or not (isinstance(observation, dict) and observation.get("route") in ("direct", "relayed"))):
            return
        at = now if observed_at is None else observed_at
        if not entry.claimed:
            route = entry.route
            route.again(observation, at)
            route.flooded = True
            # Later copies of this attempt refine the path, and the first attempt's no longer do.
            route.packet = packet
            self.aliases[packet] = request_id
            return
        flood = self.entries.get(self.recovery.fallback)
        if flood is not None and not flood.claimed and self.recovery.ack is not None:
            at = min(at, entry.route.first + RETRY_SPAN)
            self.recovery.hold = at
            self.recovery.ready = max(self.recovery.ready, at + SETTLE_MIN)

    def recoverable(self, request_id):
        return self.recovery is not None and self.recovery.source == request_id

    def is_flood_fallback(self, request_id):
        return self.recovery is not None and self.recovery.fallback == request_id

    def mirrors_flood(self, request_id):
        """True while this message came by flood and its own reply has not been quoted."""
        entry = self.entries.get(request_id)
        if not (self.recoverable(request_id) and entry is not None and not entry.claimed
                and self.recovery.ack is None and getattr(entry.route, "flooded", False)):
            return False
        return not (self.recovery.mirror and time.monotonic() > self.recovery.ready + MIRROR_PATIENCE)

    def settle_wait(self, request_id):
        """Seconds until a flooded DM's own reply may first be quoted. 0 for any other request."""
        entry = self.entries.get(request_id)
        if entry is None or entry.claimed or not getattr(entry.route, "flooded", False):
            return 0
        route = entry.route
        ready = min(max(route.settle + SETTLE_MIN, route.heard + SETTLE_QUIET), route.settle + SETTLE_MAX)
        return max(0, ready - time.monotonic())

    def heard_exchange(self):
        """A flooded copy of this key's DM exchange was heard: the DM, the station's PATH return, or a clone."""
        entry = self.entries.get(self.recovery.source) if self.recovery else None
        if entry is None:
            return
        now = time.monotonic()
        if not entry.claimed:
            entry.route.heard = max(entry.route.heard, now)
        elif self.recovery.hold is not None:
            # The flood that follows a directed reply waits out a later attempt's repeaters too.
            flood = self.entries.get(self.recovery.fallback)
            if flood is not None and not flood.claimed:
                self.recovery.ready = max(self.recovery.ready,
                                          min(now + SETTLE_QUIET, self.recovery.hold + SETTLE_MAX))

    def directed_first(self, request_id, n, path):
        """True when a flooded DM's reply goes out as a directed packet before any flood.

        n and path are the contact's saved route as it is now.
        """
        entry = self.entries.get(request_id)
        if entry is None:
            return False
        route, known = entry.route, n not in (-1, 255)
        if self.taught(request_id, n, path):
            # The radio's own PATH taught this route after the DM arrived.
            return True
        if self.missed and 0 <= time.monotonic() - self.missed[0] < ESCALATE_SECONDS:
            return False
        if path:
            # A route with relays from before this DM. The flood says it no longer works,
            # so the reply takes the way this DM came (fresh_path), or is flooded.
            return self.fresh_path(request_id, n, path)
        if self.return_path(request_id):
            return True
        return bool(known and route.solid)

    def taught(self, request_id, n, path):
        """True when the saved route (n, path, as it is now) is not the one held when this
        request's message arrived. Only the radio's own PATH changes it, and that PATH came
        back along the station's PATH return: the reply follows it, with no relay borrowed."""
        entry = self.entries.get(request_id)
        saved = getattr(entry.route, "saved", None) if entry is not None else None
        return n not in (-1, 255) and saved is not None and (n, path) != saved

    def fresh_path(self, request_id, n, path):
        """True when a flooded DM's reply takes the reversed relay path of that DM's own best copy
        and not the relay route saved before the DM arrived.

        A radio floods a DM when the route it held has stopped working, and the station's saved
        route to it is as old as that one. n and path are the contact's saved route as it is now:
        once the radio's own PATH has replaced it, the saved route is the newer evidence. The
        pages that follow the reply share its way back (offer_follow_ups), and take it too.
        """
        entry = self.entries.get(request_id)
        if entry is None or not path:
            return False
        route = entry.route
        # observed is set only for a path read from this DM's own copies, never for a borrowed one.
        return bool(getattr(route, "flooded", False) and route.observed is not None
                    and getattr(route, "saved", None) == (n, path) and self.return_path(request_id))

    def offer_flood_fallback(self, request_id, *, timeout_ms=None, mirror=False):
        """Only after a missing route, a flooded DM or a confirmed handoff. Retain the original expiry."""
        if not self.recoverable(request_id) or len(self.entries) >= 128:
            return
        source = self.entries.get(request_id)
        now = time.monotonic()
        if source is None or source.deadline <= now or self.recovery.fallback in self.entries:
            return
        if mirror:
            if source.claimed:
                return
            self.recovery.mirror = True
            # Asked for only once the exchange has settled (settle_wait).
            self.recovery.ready = now
        elif timeout_ms is None:
            if source.claimed or self.return_path(request_id):
                return
            # The grant began when the message arrived. Give the PATH exchange its time.
            self.recovery.ready = max(now, source.deadline - GRANT_SECONDS + ROUTE_GRACE)
        else:
            if not source.claimed or self.recovery.ack is None:
                return
            # Same ACK window as mesh_edge.live_help.ack_wait, from actual handoff.
            self.recovery.ready = now + min(120, max(ACK_FLOOR, timeout_ms / 1000))
        self.entries[self.recovery.fallback] = source._replace(claimed=False)

    def is_repath(self, request_id):
        entry = self.entries.get(request_id)
        return entry is not None and entry.repath and entry.deadline > time.monotonic()

    def observe_copy(self, request_id, observation):
        # A later reception can refine an existing route. It cannot open a
        # reply opportunity or supply a path for an initially direct message.
        source = self.aliases.get(request_id, request_id)
        entry = self.entries.get(source)
        if (entry is not None and source not in self.follow_ups
                and getattr(entry.route, "packet", source) == request_id):
            entry.route.observe(observation)

    def return_path(self, request_id):
        entry = self.entries.get(request_id)
        # A queued reply or tour page may outlive the relays it borrowed.
        # Both the quote and the final transmit guard check this deadline.
        return entry.route.path if entry and time.monotonic() < min(entry.deadline, entry.route.expires) else ()

    def alternate(self, request_id, n, path):
        """One different directed route, only from this fresh relayed DM."""
        self.routes.select(n, path)
        relays = self.return_path(request_id)
        return bool(path and relays and not self.is_follow_up(request_id)
                    and len(set(relays)) == len(relays)
                    and (len(relays) != (n & 63) or b"".join(relays) != path)
                    and self.routes.missed_twice(self.entries[request_id].route.observed))

    def offer_follow_ups(self, request_id, accepted_by=None, count=FOLLOW_UPS):
        """Add the follow-up opportunities for a message that has just been accepted.

        The message's own opportunity must be open in this table, or in the table given
        (a plain DM's is held with the link tests). Returns how many were added: count
        (FOLLOW_UPS at most), or fewer when the table is full. Earlier follow-ups are
        withdrawn first, so only one message has them at any time.
        """
        self.drop_follow_ups()
        if type(count) is not int or not 1 <= count <= FOLLOW_UPS:
            return 0
        accepted = self if accepted_by is None else accepted_by
        entry = accepted.entries.get(request_id) if valid_request(request_id) else None
        now = time.monotonic()
        if entry is None or entry.repath or entry.deadline <= now or accepted.is_flood_fallback(request_id):
            return 0
        added = 0
        for n in range(1, count + 1):
            derived = follow_up_id(request_id, n)
            if derived in self.entries or len(self.entries) >= 128:
                break
            self.entries[derived] = Grant(now + FOLLOW_UP_SECONDS, False, entry.route)
            self.follow_ups.add(derived)
            added += 1
        return added

    def drop_follow_ups(self):
        """Withdraw every follow-up. Called when the person sends anything new."""
        for derived in self.follow_ups:
            self.entries.pop(derived, None)
        self.follow_ups = set()

    def is_follow_up(self, request_id):
        return request_id in self.follow_ups

    def available(self, request_id):
        """Return the deadline of an unspent, unexpired grant without spending it."""
        if not valid_request(request_id):
            return None
        entry = self.entries.get(request_id)
        if entry is None:
            return None
        now = time.monotonic()
        if self.is_flood_fallback(request_id) and now < self.recovery.ready:
            return None
        if entry.claimed or entry.deadline <= now or (entry.repath and now < self.repath_until):
            return None
        return entry.deadline

    def claim(self, request_id):
        deadline = self.available(request_id)
        if deadline is not None:
            if self.entries[request_id].repath:
                self.repath_until = time.monotonic() + REPATH_SECONDS
            if self.recoverable(request_id):
                # A route arrived after the initial refusal. Try it before any flood.
                self.entries.pop(self.recovery.fallback, None)
                self.recovery.ack = None
            elif self.is_flood_fallback(request_id):
                original = self.recovery.source
                self.entries[original] = self.entries[original]._replace(claimed=True)
            self.entries[request_id].route.until = 0
            self.entries[request_id] = self.entries[request_id]._replace(claimed=True)
        return deadline

    def claimed(self, request_id):
        """True while this opportunity is taken by a quote and has not been withdrawn or expired."""
        entry = self.entries.get(request_id) if valid_request(request_id) else None
        return entry is not None and entry.claimed is True and entry.deadline > time.monotonic()

    def open(self):
        """True while any opportunity here is unexpired, taken or not."""
        now = time.monotonic()
        return any(grant.deadline > now for grant in self.entries.values())

    def release(self, request_id):
        """Reopen a spent grant whose reply never reached the radio. Its deadline is unchanged."""
        entry = self.entries.get(request_id) if valid_request(request_id) else None
        if entry is None or not entry.claimed or entry.deadline <= time.monotonic():
            return False
        if entry.repath:
            self.repath_until = 0
        if self.is_flood_fallback(request_id) and self.recovery.ack is None:
            original = self.recovery.source
            self.entries[original] = self.entries[original]._replace(claimed=False)
        self.entries[request_id] = entry._replace(claimed=False)
        return True
