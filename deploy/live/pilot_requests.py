"""One expiring reply opportunity per authenticated inbound command on a live stream.

TOUR and a first welcome can get up to four follow-ups. An authenticated DM PING
can get one fixed flood reply when a directed route is unavailable or a sent reply
goes unacknowledged. A newer message from that key withdraws these opportunities.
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
REPATH_REPLY = "Route check. Send PING."
REPATH_SECONDS = 600
PING_FALLBACK_REPLY = "Pong."
PING_FALLBACK_SECONDS = 600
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


def ping_fallback_id(request_id):
    return hashlib.sha256(f"{request_id}:ping-fallback".encode("ascii")).hexdigest()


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
        self.until = now + 3  # Same collection window as openHop's return-path teacher.
        self.expires = path_until if path_until is not None else now + 60

    @staticmethod
    def _rank(path, observation):
        # The receiver measures only the last link. Avoid repeated relay IDs,
        # then minimize hops. Prefer the clearer last hop between equal routes.
        snr, rssi = observation.get("snr_db"), observation.get("rssi_dbm")
        return (len(set(path)) == len(path), -len(path),
                snr if type(snr) in (int, float) else -129,
                rssi if type(rssi) in (int, float) else -256)

    def observe(self, observation):
        if not self.path or time.monotonic() >= self.until:
            return
        path = reverse_path(observation)
        if not path or len(path[0]) != len(self.path[0]):
            return
        rank = self._rank(path, observation)
        if rank > self.rank:
            self.path, self.rank = path, rank


class Grant(NamedTuple):
    deadline: float
    claimed: bool
    route: ReturnPath
    repath: bool = False


@dataclass
class Ping:
    source: str
    fallback: str
    ack: int | None = None
    ready: float = 0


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
        deadline = now + min(120, max(20, timeout_ms / 1000))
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
        self.ping = None

    def offer(self, request_id, observation=None, *, repath=False, recent_path=(), path_until=None, ping=False,
              leaving=False, observed_at=None):
        if not valid_request(request_id):
            return False
        now = time.monotonic()
        self.entries = {key: grant for key, grant in self.entries.items() if grant.deadline > now}
        self.follow_ups.intersection_update(self.entries)
        if request_id in self.entries or len(self.entries) >= 128:
            return False
        self.drop_ping()
        if repath and now < self.repath_until:
            return False
        # MULTI collects copies for six seconds. A receipt window that
        # closed during collection had not yet elapsed when this DM arrived.
        route = ReturnPath(observation, now if observed_at is None else observed_at, path_until)
        route.leaving = leaving
        if recent_path and not route.path:
            route.path, route.until = recent_path, 0
        self.entries[request_id] = Grant(now + GRANT_SECONDS, False, route, repath)
        if ping and not repath:
            self.ping = Ping(request_id, ping_fallback_id(request_id))
        return True

    def drop_ping(self):
        if self.ping:
            self.entries.pop(self.ping.fallback, None)
            self.ping = None

    def acknowledge_ping(self, tag):
        if self.ping and self.ping.ack == tag:
            self.drop_ping()

    def is_ping(self, request_id):
        return self.ping is not None and self.ping.source == request_id

    def is_ping_fallback(self, request_id):
        return self.ping is not None and self.ping.fallback == request_id

    def offer_ping_fallback(self, request_id, *, timeout_ms=None):
        """Only after a missing route or a confirmed handoff. Retain the original expiry."""
        if not self.is_ping(request_id) or len(self.entries) >= 128:
            return
        source = self.entries.get(request_id)
        now = time.monotonic()
        if source is None or source.deadline <= now or self.ping.fallback in self.entries:
            return
        if timeout_ms is None:
            if source.claimed or self.return_path(request_id):
                return
            self.ping.ready = now
        else:
            if not source.claimed or self.ping.ack is None:
                return
            # Same ACK window as mesh_edge.live_help.ack_wait, from actual handoff.
            self.ping.ready = now + min(120, max(20, timeout_ms / 1000))
        self.entries[self.ping.fallback] = source._replace(claimed=False)

    def is_repath(self, request_id):
        entry = self.entries.get(request_id)
        return entry is not None and entry.repath and entry.deadline > time.monotonic()

    def observe_copy(self, request_id, observation):
        # A later reception can refine an existing route. It cannot open a
        # reply opportunity or supply a path for an initially direct message.
        entry = self.entries.get(request_id)
        if entry is not None and request_id not in self.follow_ups:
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
        if entry is None or entry.repath or entry.deadline <= now or accepted.is_ping_fallback(request_id):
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
        if self.is_ping_fallback(request_id) and now < self.ping.ready:
            return None
        if entry.claimed or entry.deadline <= now or (entry.repath and now < self.repath_until):
            return None
        return entry.deadline

    def claim(self, request_id):
        deadline = self.available(request_id)
        if deadline is not None:
            if self.entries[request_id].repath:
                self.repath_until = time.monotonic() + REPATH_SECONDS
            if self.is_ping(request_id):
                # A route arrived after the initial refusal. Try it before any flood.
                self.entries.pop(self.ping.fallback, None)
                self.ping.ack = None
            elif self.is_ping_fallback(request_id):
                original = self.ping.source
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
        if self.is_ping_fallback(request_id) and self.ping.ack is None:
            original = self.ping.source
            self.entries[original] = self.entries[original]._replace(claimed=False)
        self.entries[request_id] = entry._replace(claimed=False)
        return True
