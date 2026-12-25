"""More than one reply to one message: the feature tour, and the welcome for a new handset.

Everywhere else in this project one message is answered with one transmission. Two kinds of
message are answered with up to five:

- TOUR. Its reply introduces the station, and the tour's messages follow by themselves.
- The first message from a handset that has not had its welcome. It is answered as usual and
  the same messages follow. A greeting, which would get no answer, gets the introduction.

What keeps that bounded is held in code, here and at the station:

- The station plugin grants the follow-ups (deploy/live/pilot_requests.py): four at most,
  for that one message, for five minutes. It withdraws them when the person sends anything
  new, and it admits one only while the repeater has transmit time to spare for forwarding.
- One at a time. The next message is sent only after the one before it was acknowledged,
  and no sooner than GAP_SECONDS later. An acknowledgement that does not come ends the tour:
  nothing more is sent to a handset that may not be hearing.
- The first reply is a reply like any other, so it can go out a second time, as a flood,
  when its first transmission got no receipt (mesh_edge/governor.py). The tour waits for
  both. The receipt of either will do, and so will one that comes after its time was up.
  A tour message itself goes out once.
- A message from the person ends the tour, and so does a disconnect, the stop switch and
  re-arming. Whatever a person is waiting for goes first: the tour steps aside for a reply
  that is being decided or held for another try.
- Every message goes through the governor like any other reply: the same limits per person
  and per station, the same airtime budget, the same ledger.
- Nothing is kept on disk except that the welcome was given. LEAVE removes that too, so
  the station then knows nothing about the person, and their next message is a first one.
"""

from hashlib import sha256

# The station plugin holds the same two numbers and the same id function
# (deploy/live/pilot_requests.py). Tests keep them equal.
FOLLOW_UPS = 4
FOLLOW_UP_SECONDS = 300
# Seconds between the acknowledgement of one message and the next one.
GAP_SECONDS = 10
# Seconds before a message the radio could not take yet is offered again.
RETRY_SECONDS = 2
# The whole tour ends this long after its message arrived, a little before the station's
# follow-up opportunities do.
TOUR_SECONDS = FOLLOW_UP_SECONDS - 20
# What the governor answers when a follow-up cannot go out yet and may be offered again.
WAIT = "WAIT"


def follow_up_id(request_id, n):
    """The request id of the n-th follow-up reply to a message. It names no other message."""
    return sha256(f"{request_id}:follow-up:{n}".encode("ascii")).hexdigest()


class FollowUps:
    """The follow-ups to one message. In memory only, and run on the session thread."""

    def __init__(self, governor, transport, companion_key):
        self.governor, self.transport, self.companion_key = governor, transport, companion_key
        self.run = None
        self.counts = {"started": 0, "completed": 0, "stopped": 0, "messages": 0}
        self.last_end = None

    def begin(self, event, pages, *, welcome=False, introduced=False):
        """Start after the first reply to EVENT was handed to the radio. True when started.

        welcome: this handset is owed its welcome, which this run gives. introduced: the first
        reply was the introduction itself, so the welcome counts as given from this moment.
        Otherwise it counts once the first follow-up has been handed over.
        """
        from .governor import request_digest

        granted, key, origin = event.get("follow_ups"), event.get("public_key"), event.get("request_id")
        governor = self.governor
        if (type(granted) is not int or not 1 <= granted <= FOLLOW_UPS or key not in governor.config.users
                or not isinstance(origin, str) or not isinstance(pages, (list, tuple))):
            return False
        pages = [text for text in pages[:granted] if isinstance(text, str) and text]
        self.cancel("superseded by a newer request")
        if not pages:
            return False
        self.run = dict(key=key, origin=origin, pages=pages, sent=0, due=None, welcome=bool(welcome),
                        # What the tour waits for: the first reply, in whichever of its transmissions
                        # (Governor.reply_state), and then each message in the ledger under its own request.
                        waiting=request_digest(key, origin), heard=False, started=governor.clock(),
                        generation=governor.tx_generation)
        self.counts["started"] += 1
        if welcome and introduced:
            self._welcomed()
        return True

    def _welcomed(self):
        if self.run is not None and self.run["welcome"]:
            self.run["welcome"] = False
            self.governor.mark_welcomed()

    def heard(self, request):
        """A receipt came after its time was up, for the transmission in the ledger as REQUEST.

        When that is the first reply, the person has it, and the tour goes on. The receipt of
        a tour message that comes this late finds the tour ended.
        """
        run = self.run
        if (run is not None and not run["sent"] and run["waiting"] is not None
                and request in self.governor.reply_requests(run["key"], run["origin"])):
            run["heard"] = True

    def cancel(self, reason):
        """Send nothing more. Returns True when a tour was under way."""
        if self.run is None:
            return False
        self.run = None
        self.counts["stopped"] += 1
        self.last_end = reason
        return True

    def _finish(self):
        self.run = None
        self.counts["completed"] += 1
        self.last_end = "completed"

    def step(self):
        """Send the next message when it is due. Returns the governor's decision when one was tried."""
        from .governor import request_digest

        run = self.run
        if run is None:
            return None
        governor = self.governor
        now = governor.clock()
        if governor.tx_generation != run["generation"] or not governor.help_armed(self.companion_key):
            self.cancel("kill switch")
            return None
        if not 0 <= now - run["started"] <= TOUR_SECONDS:
            self.cancel("out of time")
            return None
        if run["waiting"] is not None:
            if run["sent"]:
                state = governor.delivery_state(run["waiting"])
            else:
                # The first reply. It may be on its way a second time, or kept to be sent again.
                state = "ACKNOWLEDGED" if run["heard"] else governor.reply_state(run["key"], run["origin"])
            if state == "IN_FLIGHT":
                return None
            if state != "ACKNOWLEDGED":
                # Lost, uncertain, or deleted with the person's data.
                self.cancel("not acknowledged")
                return None
            run["waiting"] = None
            if run["sent"] == len(run["pages"]):
                self._finish()
                return None
            run["due"] = now + GAP_SECONDS
        if now < run["due"]:
            return None
        number = run["sent"] + 1
        decision = governor.send_follow_up(run["key"], run["origin"], number, run["pages"][number - 1],
                                           self.companion_key, self.transport)
        if self.run is not run:
            return decision
        if decision == WAIT:
            run["due"] = now + RETRY_SECONDS
        elif decision in ("IN_FLIGHT", "ACKNOWLEDGED"):
            run["sent"] = number
            run["waiting"] = request_digest(run["key"], follow_up_id(run["origin"], number))
            self.counts["messages"] += 1
            self._welcomed()
        else:
            self.cancel(decision if isinstance(decision, str) else "not sent")
        return decision

    def status(self):
        run = self.run
        return {"active": run is not None,
                "sent": run["sent"] if run else None, "of": len(run["pages"]) if run else None,
                "welcome_owed": self.governor.welcome_owed(), "last_end": self.last_end, **self.counts}
