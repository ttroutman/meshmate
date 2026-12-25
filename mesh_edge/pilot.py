"""Run the one-user command pilot inside the ordinary single-writer edge service."""

import json
import os
import queue
import re
import socket
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass

from .commands import is_privacy_command, parse_command
from .governor import DEFERRED, request_digest
from .tour import FollowUps

# The installed openHop TXT handler schedules its native ACK at 200 ms
# (a second ACK at 500 ms if multi-ACK is enabled), independently of the
# authenticated DM event. Give it the first opportunity to use the radio.
REQUEST_GRACE_SECONDS = 1.0
# Seconds a link-test reply waits for the model before it is sent without it.
LINKTEST_PATIENCE = 7


@dataclass
class PendingLinkTest:
    generation: int
    arm_generation: int
    arrival: float
    event: dict
    result: object


class PilotSession:
    def __init__(self, transport, responder, collect=None, *, linktest_shadow=None, linktest_live=None,
                 linktest_admitted=None, wywo=None, visitors=None):
        self.wywo = wywo
        # People the station has not approved (mesh_edge/visitors.py), or None. Their messages
        # have a queue of their own, so that they can never fill the approved handset's, and
        # one that is dropped from when it is full instead of ending the connection.
        self.visitors = visitors
        self.visitor_events = queue.Queue(maxsize=8)
        # Each audience gets its own receipt queue, independent of the request backlog.
        self.acks = queue.Queue(maxsize=16)
        self.visitor_acks = queue.Queue(maxsize=16)
        self.ack_drops = {"approved": 0, "visitor": 0}
        self.visitor_counts = {}
        self.last_visitor_error = None
        self.watch_state = None
        self.visitor_watch_state = None
        self.visitor_watches = {}
        self.paired_channels = ()
        self.watch_refresh = 0
        self.available_channels = []
        self.collect = collect
        self.linktest_shadow = linktest_shadow
        self.linktest_live = linktest_live
        self.linktest_admitted = linktest_admitted
        self.transport = transport
        self.responder = responder
        self.events = queue.Queue(maxsize=16 + int(linktest_shadow is not None or linktest_live is not None))
        self.shadow_pending = threading.Event()
        self.last_shadow_error = None
        self.shadow_negotiated = False
        self.live_negotiated = None
        self.pending_linktest = None
        self.last_linktest_error = self.last_linktest_decision = None
        self.last_linktest_request = None
        self.rx_profile = None
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.generation = 0
        self.connected = False
        self.active_generation = 0
        self.pending_dm = None
        self.retrying = False
        self.welcome_refresh = 0
        self.verified_channels = []
        self.verified_trial_channel = None
        self.last_decision = None
        self.last_error = None
        self.thread = threading.Thread(target=self._listen, daemon=True, name="openhop-pilot-events")

    def _listen(self):
        while not self.stop.is_set():
            try:
                for event in self.transport.events():
                    if self.stop.is_set():
                        return
                    kind = event["type"]
                    if kind == "connected":
                        with self.lock:
                            self.generation += 1
                            self.connected = True
                            self.verified_channels = event.get("verified_channels", [])
                            self.verified_trial_channel = event.get("verified_trial_channel")
                            self.available_channels = event.get("available_channels", self.verified_channels)
                            self.shadow_negotiated = event.get("linktest_shadow") is True
                            self.live_negotiated = event.get("linktest_live")
                            self.last_error = None
                    elif kind == "channel" and "visitor_key" in event:
                        # Keep the primary queue free and reserve visitor slots for DMs.
                        if self.visitors is not None and self.visitor_events.qsize() < 4:
                            self.visitor_events.put_nowait((self.generation, time.monotonic(), event))
                    elif kind in ("ack", "visitor_ack"):
                        self.queue_receipt(event)
                    elif kind in ("dm", "channel"):
                        # Never back up a radio send behind a backlog of old requests.
                        self.events.put_nowait((self.generation, time.monotonic(), event))
                    elif ((kind == "linktest_shadow" and self.linktest_shadow or
                           kind == "linktest_live" and self.linktest_live) and not self.shadow_pending.is_set()):
                        self.shadow_pending.set()
                        try:
                            self.events.put_nowait((self.generation, time.monotonic(), event))
                        except queue.Full:
                            self.shadow_pending.clear()
                    elif kind == "visitor" and self.visitors is not None:
                        try:
                            self.visitor_events.put_nowait((self.generation, time.monotonic(), event))
                        except queue.Full:
                            with self.lock:
                                self.visitor_counts["limited"] = self.visitor_counts.get("limited", 0) + 1
                    elif kind == "visitors" and self.visitors is not None:
                        # Numbers only. This thread never touches the database.
                        with self.lock:
                            for name in ("seen", "passed", "limited"):
                                self.visitor_counts[name] = self.visitor_counts.get(name, 0) + event[name]
                            if event.get("repeats"):
                                self.visitor_counts["repeats"] = (self.visitor_counts.get("repeats", 0)
                                                                  + event["repeats"])
                    elif kind == "heartbeat":
                        continue
            except Exception as exc:
                # Avoid logging HTTP bodies, contact information or message text.
                status = re.search(r"\(HTTP (\d{3})\)$", str(exc))
                self.last_error = f"HTTP {status[1]}" if status else type(exc).__name__
            finally:
                with self.lock:
                    self.connected = False
            self.stop.wait(3)

    def queue_receipt(self, event):
        """Listener thread. A full receipt queue must never disconnect the session."""
        visitor = event["type"] == "visitor_ack"
        target = self.visitor_acks if visitor else self.acks
        try:
            target.put_nowait((self.generation, event))
        except queue.Full:
            self.ack_drops["visitor" if visitor else "approved"] += 1

    def _receipt(self, event):
        tag, received = event["tag"], event.get("received_at")
        if event["type"] == "ack":
            if self.responder.acknowledge(tag, received):
                return
            # Older station streams can lack both an audience and a time.
            if received is not None:
                return
        if self.visitors is not None:
            self._visitors(self.visitors.acknowledge, tag, received)

    def drain_receipts(self):
        """Settle matching receipts before expiring transactions or starting a send."""
        for target in (self.acks, self.visitor_acks):
            for _ in range(target.maxsize):
                try:
                    epoch, event = target.get_nowait()
                except queue.Empty:
                    break
                with self.lock:
                    valid = self.connected and epoch == self.generation == self.active_generation
                if valid:
                    self._receipt(event)

    def close(self):
        """End this subscription and discard outbound work from its generation."""
        self.stop.set()
        self.transport.close_stream()
        if self.thread.is_alive():
            self.thread.join(16)
        self.pending_dm = None
        self._discard_linktest()
        while not self.visitor_events.empty():
            epoch, _, event = self.visitor_events.get_nowait()
            if (self.visitors is not None and epoch == self.generation and event["type"] == "visitor"
                    and is_privacy_command(event.get("text"))):
                self._visitors(self.visitors.stale, event)
        for target in (self.acks, self.visitor_acks):
            while not target.empty():
                target.get_nowait()
        if self.visitors is not None:
            self._visitors(self.visitors.disconnected)
        while not self.events.empty():
            epoch, arrived, event = self.events.get_nowait()
            # The frame was authenticated while the subscription was open.
            # Honor fresh opt-outs received before the mode change, locally.
            if (epoch == self.generation and 0 <= time.monotonic() - arrived <= 5
                    and event["type"] == "dm" and is_privacy_command(parse_command(event.get("text")))):
                self.responder.handle(event, local_only=True)
        self.responder.disconnected()
        if self.wywo is not None:
            self.wywo.available_channels = frozenset()

    def _discard_linktest(self):
        pending, self.pending_linktest = self.pending_linktest, None
        if pending is not None and isinstance(pending.result, tuple):
            pending.result[0].cancel()

    def discard_linktest_for(self, key):
        """Drop an answer worked out for this person and not yet sent.

        The text was built when the question arrived, and may quote what an operator has
        deleted since.
        """
        pending = self.pending_linktest
        if pending is None or pending.event.get("public_key") != key:
            return False
        self._discard_linktest()
        self.last_linktest_decision = self.responder.governor.suppress("deleted before reply")
        return True

    def _start_linktest(self, epoch, arrived, event):
        if self.pending_linktest or self.pending_dm or not self.linktest_live:
            return
        if not self.responder.armed() or not self.transport.accepts_linktest(event):
            self.last_linktest_decision = "disarmed or disconnected"
            return
        try:
            arm_generation = self.responder.governor.tx_generation
            value = self.linktest_live(event)
            if value is None:
                self.last_linktest_decision = "silent"
                return
            if not isinstance(value, str) and not (
                    isinstance(value, tuple) and len(value) == 2
                    and isinstance(value[0], Future) and callable(value[1])):
                raise ValueError("invalid link-test result")
            self.pending_linktest = PendingLinkTest(
                epoch, arm_generation, arrived, event, value)
            self.last_linktest_error = None
        except Exception as exc:
            self.last_linktest_error = type(exc).__name__

    def _finish_linktest(self):
        pending = self.pending_linktest
        if pending is None:
            return
        age = time.monotonic() - pending.arrival
        governor = self.responder.governor
        value = pending.result
        # How long the answer may be waited for. A topic label gets 7 s. A chat answer says
        # how long it may take (mesh_edge/chat.py). The reply must still leave within 30 s
        # of the request (Governor.send_linktest), so the wait is capped well short of that.
        patience = LINKTEST_PATIENCE
        if isinstance(value, tuple):
            asked = getattr(value[1], "patience", LINKTEST_PATIENCE)
            if type(asked) in (int, float) and LINKTEST_PATIENCE <= asked <= 20:
                patience = asked
        with self.lock:
            connected = self.connected and self.generation == pending.generation
        if (not connected or self.pending_dm or not 0 <= age < patience + 3
                or governor.tx_generation != pending.arm_generation or not self.responder.armed()
                or not self.transport.accepts_linktest(pending.event)):
            self._discard_linktest()
            self.last_linktest_decision = governor.suppress("link test expired or interrupted")
            return
        # A regular DM ACK or normal forwarding of the incoming public flood
        # gets the first opportunity to use the radio.
        if age < REQUEST_GRACE_SECONDS:
            return
        if isinstance(value, tuple) and not value[0].done() and age < patience:
            return
        self.pending_linktest = None
        try:
            if isinstance(value, tuple):
                future, finalize = value
                note = None
                if age < patience and future.done():
                    try:
                        note = future.result()
                    except Exception:
                        pass  # The deterministic formatter still runs on this thread.
                else:
                    future.cancel()
                value = finalize(note)
            self.drain_receipts()
            self._linktest_decided(pending.event, value, (
                governor.send_linktest(pending.event, self.responder.companion_key, self.transport, value)
                if value else "silent"))
        except Exception as exc:
            self.last_linktest_error = type(exc).__name__

    def _decided(self, decision):
        # The governor kept this reply for another try. Ask it again on later passes.
        self.retrying = self.retrying or decision == DEFERRED
        return decision

    def _follow(self, event, decision, text=None):
        """A first reply was handed to the radio. Start what the station said may follow it."""
        if decision == "IN_FLIGHT" and event.get("follow_ups") and hasattr(self.responder, "follow_up"):
            self.responder.follow_up(event, text)
            self.welcome_refresh = 0

    def _linktest_decided(self, event, value, decision):
        self.last_linktest_decision = self._decided(decision)
        self._follow(event, decision, value)
        if self.linktest_admitted and decision in (
                "SUBMITTED", "IN_FLIGHT", "ACKNOWLEDGED", "UNKNOWN_DELIVERY"):
            self.linktest_admitted(event, value)
        if decision == "IN_FLIGHT":
            self.last_linktest_request = request_digest(event["public_key"], event["request_id"])
            # A directed PING may have an ACK deadline in the deferred slot.
            self.retrying = self.responder.governor.deferred is not None

    def _resume(self):
        """Give a reply the radio refused a moment ago its next try."""
        # A reply handed to the radio can leave its one flood standing by for the receipt.
        if not self.retrying and not isinstance(getattr(getattr(self.responder, "governor", None), "standby", None), dict):
            return
        outcome = self.responder.resume()
        if outcome is None:
            # Not due yet, or dropped for a newer request or a disconnect.
            self.retrying = self.responder.governor.deferred is not None
            return
        job, decision = outcome
        self.retrying = decision == DEFERRED
        # A reply flooded in place of the directed one is still the first reply to its message.
        # What follows it waits for the receipt of whichever transmission arrives (mesh_edge/tour.py).
        first = job.get("initial_ping", job)["event"]
        if not job["linktest"]:
            self.last_decision = decision
            self._follow(first, decision)
            return
        if job.get("flood_fallback") and "initial_ping" not in job:
            # The same reply again as a flood, never another welcome or command.
            self.last_linktest_decision = decision
            self.last_linktest_request = job["request"]
            return
        try:
            self._linktest_decided(first, job["reply"].text, decision)
            if decision == "IN_FLIGHT" and job.get("flood_fallback"):
                # The ledger holds a flooded reply under the flood's own request.
                self.last_linktest_request = job["request"]
        except Exception as exc:
            self.last_linktest_error = type(exc).__name__

    def _finish_pending(self, *, interrupted=False):
        if self.pending_dm is None:
            return
        epoch, arrived, event = self.pending_dm
        age = time.monotonic() - arrived
        with self.lock:
            current = self.connected and self.generation == epoch
        if not current or not 0 <= age <= 5:
            self.pending_dm = None
            if current:
                self.last_decision = self.responder.governor.suppress("stale before handling")
            return
        if age < REQUEST_GRACE_SECONDS and self.responder.armed() and not interrupted:
            return
        self.pending_dm = None
        # An intervening DM or channel event must see earlier local consent
        # changes in order. Consume an interrupted request once, locally.
        local_only = interrupted and age < REQUEST_GRACE_SECONDS
        self.drain_receipts()
        self.last_decision = self._decided(self.responder.handle(event, local_only=local_only))
        self._follow(event, self.last_decision)

    def _visitors(self, call, *args):
        """Run one step of the visitor desk. Nothing it raises may stop the approved handset's service.

        The fault is named in the status until the desk next handles a message without one.
        """
        try:
            result = call(*args)
            if call == self.visitors.offer:
                self.last_visitor_error = None
            return result
        except Exception as exc:
            try:
                self.responder.governor.db.rollback()
            except Exception:
                pass
            self.last_visitor_error = type(exc).__name__
            return None

    def _drain_visitors(self, generation, paired=()):
        desk = self.visitors
        with self.lock:
            counts, self.visitor_counts = self.visitor_counts, {}
        if counts:
            self._visitors(desk.count, counts)
        # An approved-name mention and the paired radio's PAUSE or DEL can arrive
        # on separate queues in one pass. Keep their arrival order without using
        # any of the queue slots reserved for visitor DMs.
        pending = []
        for _ in range(self.visitor_events.maxsize):
            try:
                pending.append(self.visitor_events.get_nowait())
            except queue.Empty:
                break
        if paired:
            pending.extend(paired)
            pending.sort(key=lambda item: item[1])
        # Take the DM batch first so receipts queued ahead of its YES commands
        # are visible even if they arrived while we were gathering the batch.
        self.drain_receipts()
        for epoch, arrived, event in pending:
            with self.lock:
                valid = self.connected and epoch == self.generation == generation
            if not valid:
                if event["type"] == "visitor" and is_privacy_command(event.get("text")):
                    self._visitors(desk.stale, event)
                continue
            if event["type"] == "channel":
                if time.monotonic() - arrived <= 5:
                    collect = desk.collect if "visitor_key" in event else desk.collect_paired
                    self._visitors(collect, event)
                continue
            if time.monotonic() - arrived > 5:
                self._visitors(desk.stale, event)
                continue
            self._visitors(desk.offer, event)
        # The approved handset comes first in everything. A visitor's reply is offered to the
        # radio only while nothing of the approved handset's is being decided, held for another
        # try or waiting for its acknowledgement, and while no tour or welcome of its own is
        # under way. A visitor's reply could use up the airtime the next page needs.
        follow = getattr(self.responder, "follow", None)
        touring = isinstance(follow, FollowUps) and follow.run is not None
        governor = self.responder.governor
        if touring and generation and desk.busy():
            # The tour may be waiting for a receipt whose time is over: it waits for its first
            # reply in whichever transmission (mesh_edge/tour.py), so it is still under way while
            # the second one waits. Settle that now, as the next tick would (_approved_in_flight),
            # so that the tour ends in the session's next turn and a visitor is not held up to
            # one more interval behind it, which can be longer than the visitor's reply may wait.
            self._approved_in_flight(governor)
        if (generation and desk.busy() and self.pending_dm is None and self.pending_linktest is None
                and not touring and not self.retrying
                # The flood that may follow a reply stands by until the receipt time runs out.
                and not isinstance(getattr(governor, "standby", None), dict)
                and not self._approved_in_flight(governor)):
            # step() expires outstanding replies before sending the next one.
            self.drain_receipts()
            self._visitors(desk.step)

    @staticmethod
    def _approved_in_flight(governor):
        """An approved reply still waits for its receipt.

        One whose receipt time has run out is settled now, as the next tick would settle it
        (service.py), so that visitors are not held up to one more interval after it.
        """
        query = "SELECT 1 FROM delivery_transactions WHERE state='IN_FLIGHT' LIMIT 1"
        if governor.db.execute(query).fetchone() is None:
            return False
        governor.prune()
        return governor.db.execute(query).fetchone() is not None

    def _sync_wywo(self):
        self.paired_channels = ()
        if self.wywo is None:
            return
        with self.lock:
            epoch = self.generation if self.connected else 0
            available = self.available_channels if epoch else ()
        if not epoch:
            self.wywo.all_posts_available = False
            self.wywo.available_channels = frozenset()
            self.watch_state = None
            return
        session = self.transport.wywo_session
        if not session:
            self.wywo.all_posts_available = False
            self.wywo.available_channels = frozenset(available)
            return
        self.wywo.all_posts_available = self.transport.wywo_all_posts_negotiated is True
        self.wywo.available_channels = self.transport.wywo_available
        wanted = self.wywo.active_watches(self.transport.peer)
        all_posts = tuple(sorted(self.wywo.active_all_post_watches(self.transport.peer)))
        # Rebuild the larger per-contact map only after a change or a refresh.
        desk = self.visitors
        community = desk is not None and desk.wywo_ready()
        if community:
            # openHop routes this alias only on the approved stream. A paired
            # inbox can watch other channels even when the primary is paused.
            # Only the primary's own watches can ever request all posts.
            if not desk.paused and self.wywo.config.wywo:
                self.paired_channels = self._visitors(desk.paired_channels) or ()
            current = (epoch, session, self.wywo.available_channels, self.wywo.config.wywo,
                       desk.paused, desk.watch_revision)
            if current != self.visitor_watch_state or time.monotonic() >= self.watch_refresh:
                self.visitor_watches = self._visitors(desk.watches) or {}
                self.visitor_watch_state = current
        else:
            self.visitor_watch_state, self.visitor_watches = None, {}
        wanted = tuple(sorted(set(wanted).union(self.paired_channels)))
        state = (epoch, session, wanted, all_posts, self.visitor_watches)
        if state == self.watch_state and time.monotonic() < self.watch_refresh:
            return
        try:
            kwargs = {"visitor_watches": self.visitor_watches} if community else {}
            self.transport.sync_wywo(wanted, all_posts, **kwargs)
        except (OSError, ValueError):
            self.wywo.all_posts_available = False
            self.wywo.available_channels = frozenset()
            self.paired_channels = ()
            self.watch_state = None
            return
        self.wywo.available_channels = self.transport.wywo_available
        self.watch_state = state
        self.watch_refresh = time.monotonic() + 30

    def drain(self):
        with self.lock:
            generation = self.generation if self.connected else 0
        follow = getattr(self.responder, "follow", None)
        if not isinstance(follow, FollowUps):
            follow = None
        if follow is not None and time.monotonic() >= self.welcome_refresh:
            # Told to the station at the next connect: this handset has not had its welcome.
            self.transport.welcome = bool(follow.governor.welcome_owed())
            self.welcome_refresh = time.monotonic() + 5
        if generation != self.active_generation:
            if self.active_generation:
                self.responder.disconnected()
                if self.visitors is not None:
                    self._visitors(self.visitors.disconnected)
            self.active_generation = generation
        self.drain_receipts()
        self._sync_wywo()
        paired = []
        for _ in range(self.events.maxsize):
            try:
                epoch, arrived, event = self.events.get_nowait()
            except queue.Empty:
                break
            shadow = event["type"] == "linktest_shadow"
            if shadow or event["type"] == "linktest_live":
                self.shadow_pending.clear()
            if follow is not None and (event["type"] == "dm" or (
                    event["type"] == "linktest_live" and event.get("via") == "dm")):
                # The person sent something new. Nothing more of a tour is sent, whether or
                # not this message is still fresh enough to be answered.
                follow.cancel("superseded by a newer request")
                self.responder.governor.cancel_flood_fallback()
            with self.lock:
                valid = self.connected and epoch == self.generation == generation
            if event["type"] == "ack":
                # In-process transports can deliver receipts in the primary queue.
                if valid:
                    self._receipt(event)
                continue
            if not valid or time.monotonic() - arrived > 5:
                if valid and event["type"] in ("dm", "linktest_live"):
                    # The main loop was busy for too long. Count it, so the
                    # operator can tell this from a message that never arrived.
                    self.responder.governor.suppress("stale before handling")
                continue
            observed = event.get("observation")
            if isinstance(observed, dict) and observed.get("profile"):
                # The operator needs this label to commission an SNR reference.
                self.rx_profile = observed["profile"]
            if event["type"] == "linktest_live":
                self._start_linktest(epoch, arrived, event)
            elif shadow:
                # Never interrupt a live exchange for optional diagnostics, and
                # never pass a shadow event to the responder or its pending queue.
                if self.linktest_shadow and self.pending_dm is None:
                    try:
                        self.linktest_shadow(event)
                        self.last_shadow_error = None
                    except Exception as exc:
                        self.last_shadow_error = type(exc).__name__
            else:
                if event["type"] == "dm":
                    self._discard_linktest()
                    if event.get("text", "").startswith(("WYWO CHANNELS", "WYWO ADD ", "WYWO DEL ", "WYWO ALL", "WYWO MENTIONS")):
                        self.watch_refresh = 0
                        self._sync_wywo()
                self._finish_pending(interrupted=True)
                if event["type"] == "channel":
                    if self.collect:
                        self.collect(event)
                    # Even an approved all-post frame must independently match
                    # a single mention. The desk rechecks both keys and consent.
                    if (event.get("channel") in self.paired_channels and event.get("public_channel") is True
                            and "trial_token" not in event and "visitor_key" not in event
                            and isinstance(event.get("text"), str)
                            and self.wywo._address(event["text"])[0] == self.transport.peer):
                        paired.append((epoch, arrived, event))
                # Evaluate YES at reception. A later ACK for its prompt cannot
                # retroactively authorize an early confirmation.
                elif is_privacy_command(parse_command(event.get("text"))) or parse_command(event.get("text")) == "YES":
                    # An ACK and then YES may both have arrived during watch
                    # synchronization or a previous send in this same pass.
                    self.drain_receipts()
                    self.last_decision = self._decided(self.responder.handle(event))
                else:
                    self.pending_dm = (epoch, arrived, event)
                    self._finish_pending()
        self._finish_pending()
        self._finish_linktest()
        self._sync_wywo()
        self.drain_receipts()
        # A request still waiting out its grace second, or a link test waiting for its
        # answer, is newer than the held reply and gets the radio first. Sending the older
        # reply in that moment could get the newer one refused. A newer DM reply then takes
        # the held one's place. If the newer request ends without one, the held reply is
        # tried on the next pass.
        if self.pending_dm is None and self.pending_linktest is None:
            self._resume()
            # A tour sends its next message only when nobody is waiting for anything else.
            if follow is not None and not self.retrying:
                follow.step()
        if self.visitors is not None:
            self._drain_visitors(generation, paired)
            if self.visitors.wywo_ready():
                self._sync_wywo()

    def status(self):
        delivery = self.responder.status()
        decision = self.last_decision
        if decision == "IN_FLIGHT":
            # This session owns all live sends. Until a newer command arrives,
            # its last handoff is the latest live receipt, even after timeout.
            decision = delivery["last_delivery_state"]
        shadow_info = {}
        if self.linktest_shadow:
            shadow_info = {
                "linktest_shadow_negotiated": self.connected and self.shadow_negotiated,
                "linktest_shadow_error": self.last_shadow_error,
            }
        if self.linktest_live:
            latest = self.last_linktest_decision
            if latest == "IN_FLIGHT" and self.last_linktest_request:
                row = self.responder.governor.db.execute(
                    "SELECT state FROM delivery_transactions WHERE request=?", (self.last_linktest_request,)
                ).fetchone()
                latest = row[0] if row else None
            shadow_info.update(
                linktest_live_negotiated=self.connected and self.live_negotiated in ("dm", "#bot"),
                linktest_channel_negotiated=self.connected and self.live_negotiated == "#bot",
                linktest_live_error=self.last_linktest_error,
                last_linktest_decision=latest,
            )
        return {
            "connected": self.connected,
            "verified_channels": self.verified_channels if self.connected else [],
            "wywo_watches": {
                "negotiated": bool(self.connected and getattr(self.transport, "wywo_session", None)),
                "synced": bool(self.connected and self.watch_state is not None
                               and self.watch_state[:2] == (self.generation, self.transport.wywo_session)),
                "available_count": len(self.transport.wywo_available) if self.connected and self.wywo is not None else 0,
                "active_count": len(self.transport.wywo_watching) if self.connected and self.wywo is not None else 0,
                "all_posts_negotiated": bool(self.connected and getattr(self.transport, "wywo_all_posts_negotiated", False)),
                "all_posts_count": len(self.transport.wywo_all_post_watching) if self.connected and self.wywo is not None else 0,
            },
            "verified_trial_channel": self.verified_trial_channel if self.connected else None,
            "stream_error": self.last_error,
            "ack_queue_drops": dict(self.ack_drops),
            "rx_profile": self.rx_profile,
            "last_decision": decision,
            **shadow_info,
            **delivery,
            **self._visitor_status(),
        }

    def _visitor_status(self):
        if self.visitors is None:
            return {}
        info = self._visitors(self.visitors.status) or {}
        return {"visitors": {**info, "error": self.last_visitor_error}}


def create_session(config, governor, mesh_summary=None, station_channels=None, *, linktest_shadow=None,
                   linktest_live=None, linktest_channel=False, linktest_admitted=None, visitors=None):
    # visitors: what the visitor desk needs besides the governor and the transport
    # (mesh_edge/visitors.py), or None where the service has none to give.
    from .live_help import LiveHelp
    from .live_openhop import OpenHopPilot
    from .visitors import VisitorDesk

    token_file = os.environ.get("MESH_EDGE_PILOT_TOKEN_FILE")
    if not token_file:
        raise ValueError("the live pilot requires a local openHop credential")
    transport = OpenHopPilot(
        token_file,
        config.pilot_companion_name,
        config.pilot_companion_key,
        next(iter(config.users)),
        live_commands=config.live_commands,
        channels=tuple(config.channels if station_channels is None else station_channels),
        trial_channel=config.trial_channel,
        deployment_review=config.deployment_review if config.mode == "ENABLED" else None,
        linktest_shadow=linktest_shadow is not None,
        linktest_live=("#bot" if linktest_channel else "dm") if linktest_live is not None else None,
        visitors=config.visitors,
        visitor_keys=tuple(config.visitor_keys),
        visitor_wywo=config.visitor_wywo,
    )
    desk = None
    if config.visitors != "off":
        desk = VisitorDesk(governor, transport, config.pilot_companion_key, mesh_summary=mesh_summary,
                           visitor_wywo=config.visitor_wywo, **(visitors or {}))
    # Asked of the station at the first connect, before the listener starts: this handset has
    # not had its welcome (mesh_edge/tour.py). The session keeps it current from then on.
    transport.welcome = bool(governor.welcome_owed())
    return PilotSession(
        transport,
        LiveHelp(governor, transport, config.pilot_companion_key, mesh_summary=mesh_summary),
        governor.commands.collect if config.live_commands else None,
        linktest_shadow=linktest_shadow,
        linktest_live=linktest_live,
        linktest_admitted=linktest_admitted,
        wywo=governor.commands.wywo if config.live_commands else None,
        visitors=desk,
    )


def control(path, operation, args=None, timeout=12):
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(timeout)
        conn.connect(str(path))
        conn.sendall(json.dumps({"op": operation, "args": args or {}}).encode() + b"\n")
        with conn.makefile("rb") as stream:
            data = json.loads(stream.readline(65536))
        if not data.get("ok"):
            raise ValueError("pilot control rejected")
        return data["result"]
