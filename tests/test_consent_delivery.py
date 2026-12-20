"""YES counts only for a question that was put, sent and acknowledged. In memory only."""

import time
import unittest
from unittest.mock import patch

from mesh_edge.commands import Commands
from mesh_edge.config import Config
from mesh_edge.governor import Governor
from mesh_edge.live_help import ACK_WINDOW, BUSY, LiveHelp
from mesh_edge.pilot import PilotSession
from mesh_edge.storage import connect
from tests.test_live_commands import RequestTransport
from tests.test_live_help import CONSOLE, HANDSET

SWITCHED_OFF = "switched off on this station"
UNCONFIRMED = "Your YES came before I knew my question had reached you"


class ConsentDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.bench()

    def bench(self, **conf):
        self.now, self.sequence = 1_800_000_000, 0
        self.clock = lambda: self.now
        self.db = connect()
        self.addCleanup(self.db.close)
        self.cfg = Config(**(dict(
            mode="PILOT", live_help=True, live_commands=True, operator_approved=True,
            pilot_companion_key=CONSOLE, pilot_companion_name="Station", users={HANDSET: "Tester"},
            meshdiag=True, wywo=True, linkiq=True, channels=("#austin",)) | conf))
        self.cmd = Commands(self.db, self.cfg, self.clock)
        self.gov = Governor(self.db, self.cfg, self.cmd, self.clock)
        self.cmd.on_leave = self.gov.forget
        self.transport = RequestTransport(self.clock)
        self.live = LiveHelp(self.gov, self.transport, CONSOLE, mesh_summary=lambda: "Local RX 6/min.")
        self.live.arm()

    def event(self, text):
        self.sequence += 1
        return dict(type="dm", public_key=HANDSET, recipient_key=CONSOLE, verified=True,
                    request_id=f"{self.sequence:064x}", text=text, received_at=self.now)

    def dm(self, text, wait=0, ack=True):
        """Send one command after `wait` seconds. Returns (decision, text handed to the radio or None)."""
        self.now += wait
        before = len(self.transport.handoffs)
        decision = self.live.handle(self.event(text))
        sent = self.transport.handoffs[-1][1] if len(self.transport.handoffs) > before else None
        if sent is not None and ack:
            self.assertTrue(self.live.acknowledge(self.transport.handoffs[-1][2]))
        return decision, sent

    def wait_out(self, ack=True):
        """Let a held reply's time come, as the main loop does. Returns the text handed to the radio, or None."""
        before = len(self.transport.handoffs)
        for _ in range(90):
            if self.gov.deferred is None:
                break
            self.now += 1
            self.live.resume()
        if len(self.transport.handoffs) == before:
            return None
        if ack:
            self.assertTrue(self.live.acknowledge(self.transport.handoffs[-1][2]))
        return self.transport.handoffs[-1][1]

    def stored(self):
        return (self.db.execute("SELECT count(*) FROM registrations").fetchone()[0],
                self.db.execute("SELECT count(*) FROM link_consent").fetchone()[0])

    def links(self):
        return self.db.execute("SELECT count(*) FROM live_consent_prompts").fetchone()[0]

    def test_only_a_consent_question_is_marked_as_one(self):
        with self.cmd.atomic():
            ask = self.cmd.request_consent(HANDSET, "wywo", self.now)
            self.assertEqual(ask.consent, ("wywo", self.cmd.terms(HANDSET, "wywo")))
            overlap = self.cmd.request_consent(HANDSET, "linkiq", self.now)
            self.assertIn("One question at a time", overlap.text)
            self.assertIsNone(overlap.consent)
            ask = self.cmd.request_consent(HANDSET, "linkiq", self.now)
            self.assertEqual(ask.consent, ("linkiq", self.cmd.terms(HANDSET, "linkiq")))
            self.db.execute("DELETE FROM pending_consent")
            self.cfg.hold_policy = "DISABLED"
            refused = self.cmd.request_consent(HANDSET, "wywo", self.now)
            self.assertIn("not being saved at this station", refused.text)
            self.assertIsNone(refused.consent)

    def test_switched_off_answer_to_link_on_does_not_stand_in_for_the_wywo_question(self):
        self.bench(linkiq=False)
        self.assertEqual(self.dm("MESH")[0], "IN_FLIGHT")
        # REG inside the spacing is held. LINK ON takes its place before it leaves, so the
        # question is never sent, though it stays pending.
        self.assertEqual(self.dm("REG", wait=5), ("DEFERRED", None))
        self.assertEqual(self.dm("LINK ON", wait=5), ("DEFERRED", None))
        self.assertIn(SWITCHED_OFF, self.wait_out())      # sent when the minute is up
        self.assertEqual(self.links(), 0)                 # acknowledged, but it asked nothing
        for answer in ("YES", "Y", "yep"):
            decision, sent = self.dm(answer, wait=5)
            self.assertIsNone(sent, answer)
            self.assertEqual(self.stored(), (0, 0), answer)
        # What the last of them is told, a minute later, confirms nothing.
        self.assertNotIn("signed up.", self.wait_out())
        self.assertEqual(self.stored(), (0, 0))
        self.assertFalse(any("Save" in text for _, text, *_ in self.transport.handoffs))

    def test_switched_off_answer_to_reg_does_not_stand_in_for_an_unacknowledged_link_question(self):
        self.bench(wywo=False)
        decision, sent = self.dm("LINK ON", ack=False)      # sent, and its ACK is lost
        self.assertEqual(decision, "IN_FLIGHT")
        self.assertIn("YES", sent)
        decision, sent = self.dm("REG", wait=61)
        self.assertEqual(decision, "IN_FLIGHT")
        self.assertIn(SWITCHED_OFF, sent)
        decision, sent = self.dm("YES", wait=5)
        self.assertIn(UNCONFIRMED, sent)
        self.assertEqual(self.stored(), (0, 0))

    def test_reg_then_yes_is_no_way_around_the_spacing(self):
        self.assertEqual(self.dm("MESH")[0], "IN_FLIGHT")
        first = self.now
        for _ in range(3):
            # The question is held, not sent, so a YES to it earns no exception from the spacing.
            self.assertEqual(self.dm("REG", wait=2), ("DEFERRED", None))
            self.assertEqual(self.links(), 0)
            self.assertEqual(self.dm("YES", wait=2), ("DEFERRED", None))
        self.assertEqual(len(self.transport.handoffs), 1)
        self.assertEqual(self.stored(), (0, 0))
        # One reply leaves when the minute is up. It says the YES did not count.
        self.assertIn(UNCONFIRMED, self.wait_out())
        self.assertEqual(self.now, first + self.cfg.cooldown_seconds)
        self.assertEqual(len(self.transport.handoffs), 2)
        self.assertEqual(self.stored(), (0, 0))

    def test_yes_to_a_question_that_was_sent_but_never_acknowledged_is_answered_inside_the_spacing(self):
        decision, sent = self.dm("LINK ON", ack=False)
        self.assertIn("YES", sent)
        self.assertEqual(self.links(), 1)
        decision, sent = self.dm("YES", wait=25)            # past the ACK wait, well inside the 60 s spacing
        self.assertEqual(decision, "IN_FLIGHT")
        self.assertIn(UNCONFIRMED, sent)
        self.assertEqual(self.stored(), (0, 0))
        # That question is withdrawn: a second YES is an ordinary message, held to the spacing.
        self.assertEqual(self.dm("YES", wait=5), ("DEFERRED", None))
        self.assertNotIn("is on", self.wait_out())
        self.assertEqual(self.stored(), (0, 0))

    def test_draining_an_ack_first_cannot_authorize_a_yes_received_before_it(self):
        for yes_after_ack in (False, True):
            self.bench()
            self.assertEqual(self.dm("REG", ack=False)[0], "IN_FLIGHT")
            tag = self.now
            self.now += 4 if yes_after_ack else 2
            answer = self.event("YES")
            self.now += 3
            self.assertTrue(self.live.acknowledge(tag, tag + 3))
            self.assertEqual(self.live.handle(answer), "IN_FLIGHT")
            self.assertEqual(self.stored(), (int(yes_after_ack), 0))
            self.assertIn("signed up" if yes_after_ack else UNCONFIRMED, self.transport.handoffs[-1][1])

    def test_ack_and_yes_arriving_during_watch_sync_keep_their_original_order(self):
        for yes_after_ack in (True, False):
            self.bench()
            session = PilotSession(self.transport, self.live)
            session.connected, session.generation = True, 1
            self.assertEqual(self.dm("REG", ack=False)[0], "IN_FLIGHT")
            handed, tag = self.now, self.transport.handoffs[-1][2]
            self.now += ACK_WINDOW - 2

            def sync():
                if self.now != handed + ACK_WINDOW - 2:
                    return
                # Both queues receive events while the worker waits on HTTP.
                # Processing resumes after the ACK deadline.
                receipt = dict(type="ack", tag=tag, received_at=handed + ACK_WINDOW - 1)
                if yes_after_ack:
                    session.queue_receipt(receipt)
                    self.now += 2
                session.events.put_nowait((1, time.monotonic(), self.event("YES")))
                if not yes_after_ack:
                    session.queue_receipt(receipt)
                self.now = handed + ACK_WINDOW + 1

            with patch.object(session, "_sync_wywo", side_effect=sync):
                session.drain()
            state = self.db.execute("SELECT state FROM delivery_transactions WHERE created=?", (handed,)).fetchone()
            self.assertEqual(state[0], "ACKNOWLEDGED")
            self.assertEqual(self.stored(), (int(yes_after_ack), 0))
            self.assertIn("signed up" if yes_after_ack else UNCONFIRMED, self.transport.handoffs[-1][1])

    def test_a_held_question_is_not_asked_once_another_has_taken_its_place(self):
        self.transport.overrides = {"learned_directed": False, "refusal": BUSY}
        self.assertEqual(self.dm("REG"), ("DEFERRED", None))
        # Two LINK ONs handled without a reply, as when each is overtaken within its first
        # second, cancel the WYWO question and put the link question in its place.
        with self.cmd.atomic():
            self.cmd.request_consent(HANDSET, "linkiq", self.now)
            self.cmd.request_consent(HANDSET, "linkiq", self.now)
        self.assertEqual([row[0] for row in self.db.execute("SELECT feature FROM pending_consent")], ["linkiq"])
        self.transport.overrides = {}
        self.now += 1
        self.assertEqual(self.live.resume()[1], "superseded by a newer request")
        self.assertFalse(self.transport.handoffs)
        self.assertEqual(self.links(), 0)

    def test_a_held_question_is_still_asked_and_linked_when_nothing_replaced_it(self):
        self.transport.overrides = {"learned_directed": False, "refusal": BUSY}
        self.assertEqual(self.dm("REG"), ("DEFERRED", None))
        self.transport.overrides = {}
        self.now += 1
        self.assertEqual(self.live.resume()[1], "IN_FLIGHT")
        self.assertIn("YES?", self.transport.handoffs[-1][1])
        self.assertEqual(self.links(), 1)
        self.assertTrue(self.live.acknowledge(self.transport.handoffs[-1][2]))
        decision, sent = self.dm("YES", wait=3)
        self.assertIn("You are signed up.", sent)
        self.assertEqual(self.stored(), (1, 0))

    def test_asking_again_keeps_the_record_that_the_question_was_delivered(self):
        for ask, stored, confirmed in (("REG", (1, 0), "You are signed up."), ("LINK ON", (0, 1), "Link history is on")):
            self.bench()
            self.assertIn("YES", self.dm(ask)[1])              # delivered and acknowledged
            # Typed again before the answer, as on a slow path. This copy waits for the spacing
            # and is dropped when the answer arrives first.
            self.assertEqual(self.dm(ask, wait=5), ("DEFERRED", None), ask)
            self.assertEqual(self.links(), 1, ask)
            decision, sent = self.dm("YES", wait=5)
            self.assertIn(confirmed, sent)
            self.assertIsNone(self.gov.deferred, ask)
            self.assertEqual(self.stored(), stored, ask)
            # One question, one answer: nothing is left to say YES to.
            self.assertEqual(self.dm("YES", wait=5), ("DEFERRED", None), ask)
            self.assertNotIn(confirmed, self.wait_out())
            self.assertEqual(self.stored(), stored, ask)

    def test_a_lost_ack_on_a_second_copy_does_not_undo_the_first_delivery(self):
        self.assertIn("YES?", self.dm("REG")[1])                # delivered and acknowledged
        decision, sent = self.dm("REG", wait=61, ack=False)     # sent again, and this ACK is lost
        self.assertEqual(decision, "IN_FLIGHT")
        self.assertIn("YES?", sent)
        decision, sent = self.dm("YES", wait=25)
        self.assertIn("You are signed up.", sent)
        self.assertEqual(self.stored(), (1, 0))

    def test_a_second_copy_that_is_acknowledged_makes_up_for_a_first_that_was_not(self):
        self.assertIn("YES", self.dm("LINK ON", ack=False)[1])  # the first ACK is lost
        self.assertIn("YES", self.dm("LINK ON", wait=61)[1])    # the copy is acknowledged
        decision, sent = self.dm("YES", wait=5)
        self.assertIn("Link history is on", sent)
        self.assertEqual(self.stored(), (0, 1))

    def test_a_copy_that_is_never_acknowledged_either_still_confirms_nothing(self):
        self.dm("LINK ON", ack=False)
        self.dm("LINK ON", wait=61, ack=False)
        decision, sent = self.dm("YES", wait=25)
        self.assertIn(UNCONFIRMED, sent)
        self.assertEqual(self.stored(), (0, 0))

    def test_asking_again_restarts_the_ten_minutes_and_an_expired_question_is_gone(self):
        self.dm("REG")
        self.assertIn("YES?", self.dm("REG", wait=540)[1])      # nine minutes on, asked and sent again
        row = self.db.execute("SELECT created,expires FROM pending_consent").fetchone()
        self.assertEqual((row["created"], row["expires"]), (self.now - 540, self.now + 600))
        decision, sent = self.dm("YES", wait=180)               # twelve minutes after the first copy
        self.assertIn("You are signed up.", sent)
        self.bench()
        self.dm("REG")
        decision, sent = self.dm("YES", wait=601)
        self.assertNotIn("signed up.", sent or "")
        self.assertEqual(self.stored(), (0, 0))

    def test_a_held_question_is_not_asked_after_its_terms_changed(self):
        for ask, change in (("REG", dict(channels=("#austin", "#bot"))), ("REG", dict(retention_hours=48)),
                            ("REG", dict(wywo=False)), ("LINK ON", dict(link_hours=48)),
                            ("LINK ON", dict(linkiq=False)), ("REG", dict(users={}))):
            self.bench()
            self.transport.overrides = {"learned_directed": False, "refusal": BUSY}
            self.assertEqual(self.dm(ask), ("DEFERRED", None), change)
            for name, value in change.items():
                setattr(self.cfg, name, value)                  # the operator changes it meanwhile
            self.transport.overrides = {}
            self.now += 1
            self.assertEqual(self.live.resume()[1], "consent terms changed", change)
            self.assertFalse(self.transport.handoffs, change)
            self.assertEqual(self.links(), 0, change)

    def test_four_quick_commands_cannot_swap_the_question_under_a_held_one(self):
        tick = [1000.0]
        session = PilotSession(self.transport, self.live)
        session.generation, session.connected = 1, True

        def advance(seconds):
            tick[0] += seconds
            self.now += seconds

        def put(text):
            session.events.put_nowait((1, tick[0], self.event(text)))
            session.drain()

        with patch("mesh_edge.pilot.time.monotonic", side_effect=lambda: tick[0]):
            self.transport.overrides = {"learned_directed": False, "refusal": BUSY}
            put("REG")
            advance(1.0)
            session.drain()
            self.assertEqual(session.last_decision, "DEFERRED")
            for text in ("LINK ON", "LINK ON", "HELP"):
                advance(0.3)
                put(text)
            self.assertEqual([row[0] for row in self.db.execute("SELECT feature FROM pending_consent")], ["linkiq"])
            self.transport.overrides = {}                   # the radio is free
            advance(0.2)
            session.drain()
            self.assertFalse(self.transport.handoffs)       # HELP is newer: the held question waits
            advance(0.9)
            session.drain()                                 # HELP is answered and replaces it
            self.assertEqual(len(self.transport.handoffs), 1)
            self.assertIn("Send HELP and a topic", self.transport.handoffs[0][1])
            session.events.put_nowait((1, tick[0], {"type": "ack", "tag": self.transport.handoffs[0][2]}))
            session.drain()
            advance(8.0)
            put("YES")
            self.assertEqual(len(self.transport.handoffs), 1)   # no question went out, so none was answered
            self.assertEqual(self.stored(), (0, 0))
            for _ in range(70):                             # the YES is told so when the minute is up
                advance(1.0)
                session.drain()
        self.assertEqual(len(self.transport.handoffs), 2)
        self.assertIn(UNCONFIRMED, self.transport.handoffs[1][1])
        self.assertEqual(self.stored(), (0, 0))
        self.assertIsNone(self.gov.deferred)


if __name__ == "__main__":
    unittest.main()
