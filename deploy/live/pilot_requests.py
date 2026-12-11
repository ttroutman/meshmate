"""One expiring reply opportunity per authenticated inbound command on a live stream.

Two kinds of message may be answered with more than one reply: the TOUR command, and the
first message of a handset the worker has not welcomed yet. For those the station adds up
to four follow-up opportunities, each for one reply, so one message is answered with five
transmissions at most. Any newer message from the same person withdraws the ones that are
still open.
"""

import hashlib
import re
import time


# How long one authenticated command may be answered. The worker holds a reply for up
# to 75 s (DEFER_SECONDS in mesh_edge/governor.py) when the sender's spacing or a busy
# radio delays it, and then needs one quote and one send.
GRANT_SECONDS = 90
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


class RequestGrants:
    """All mutating calls run on the openHop daemon loop. No payload is retained."""

    def __init__(self):
        self.entries = {}
        self.follow_ups = set()

    def offer(self, request_id):
        if not valid_request(request_id):
            return False
        now = time.monotonic()
        self.entries = {key: grant for key, grant in self.entries.items() if grant[0] > now}
        self.follow_ups.intersection_update(self.entries)
        if request_id in self.entries or len(self.entries) >= 128:
            return False
        self.entries[request_id] = (now + GRANT_SECONDS, False)
        return True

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
        if entry is None or entry[0] <= now:
            return 0
        added = 0
        for n in range(1, count + 1):
            derived = follow_up_id(request_id, n)
            if derived in self.entries or len(self.entries) >= 128:
                break
            self.entries[derived] = (now + FOLLOW_UP_SECONDS, False)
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
        deadline, claimed = entry
        if claimed or deadline <= time.monotonic():
            return None
        return deadline

    def claim(self, request_id):
        deadline = self.available(request_id)
        if deadline is not None:
            self.entries[request_id] = (deadline, True)
        return deadline

    def claimed(self, request_id):
        """True while this opportunity is taken by a quote and has not been withdrawn or expired."""
        entry = self.entries.get(request_id) if valid_request(request_id) else None
        return entry is not None and entry[1] is True and entry[0] > time.monotonic()

    def open(self):
        """True while any opportunity here is unexpired, taken or not."""
        now = time.monotonic()
        return any(grant[0] > now for grant in self.entries.values())

    def release(self, request_id):
        """Reopen a spent grant whose reply never reached the radio. Its deadline is unchanged."""
        entry = self.entries.get(request_id) if valid_request(request_id) else None
        if entry is None or not entry[1] or entry[0] <= time.monotonic():
            return False
        self.entries[request_id] = (entry[0], False)
        return True
