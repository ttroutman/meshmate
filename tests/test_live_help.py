"""One-contact directed HELP pilot exercised entirely in memory."""

import unittest
import queue
import time
from unittest.mock import patch

from mesh_edge.commands import Commands
from mesh_edge.config import Config
from mesh_edge.governor import Governor
from mesh_edge.live_help import ACK_WINDOW, HELP_TEXT, LiveHelp
from mesh_edge.pilot import PilotSession
from mesh_edge.storage import connect

HANDSET = "a1" * 32
CONSOLE = "b2" * 32
OTHER = "c3" * 32


class LocalStub:
    def __init__(self, clock):
        self.clock = clock
        self.quoted = []
        self.handoffs = []
        self.on_quote = self.on_send = None
        self.overrides = {}
        self.result = {}

    def quote(self, key, text, timestamp):
        self.quoted.append((key, text, timestamp))
        if self.on_quote:
            self.on_quote()
        return {
            "estimated_ms": 415,
            "local_tx_pct": 3.0,
            "learned_directed": True,
            "resources_ok": True,
            "queue_clear": True,
            "expected_ack": timestamp,
            "observed_at": self.clock(),
            **self.overrides,
        }

    def send_directed(self, key, text, timestamp, quote):
        self.handoffs.append((key, text, timestamp, quote))
        if self.on_send:
            self.on_send()
        return {"sent": True, "expected_ack": quote["expected_ack"], "is_flood": False, **self.result}


class LiveHelpTests(unittest.TestCase):
    def setUp(self):
        self.now = 1_800_000_000
        self.clock = lambda: self.now
        self.config = Config(
            mode="PILOT", live_help=True, operator_approved=True,
            pilot_companion_name="Demo-Relay", pilot_companion_key=CONSOLE, users={HANDSET: "Tester"},
        )
        self.db = connect()
        self.addCleanup(self.db.close)
        self.stub = LocalStub(self.clock)
        self.restart()
        self.sequence = 0

    def restart(self):
        commands = Commands(self.db, self.config, self.clock)
        self.governor = Governor(self.db, self.config, commands, self.clock)
        self.help = LiveHelp(self.governor, self.stub, CONSOLE)

    def test_operator_advert_is_opt_in_single_attempt_and_debits_shared_budget(self):
        request = "a" * 32
        self.help.arm()
        self.assertIn("disabled", self.governor.manual_advert(CONSOLE, self.stub, request))
        self.config = self.config.updated({"live_commands": True, "allow_manual_advert": True, "manual_advert_key": "81"*32,
                                           "global_per_day": 1})
        self.restart()
        self.help.arm()
        calls = []
        def discovery(op, quote=None, *, proof=None, flood=False):
            calls.append(op)
            if op == "send":
                row = self.db.execute("SELECT token FROM manual_advert_receipts").fetchone()
                self.assertFalse(self.db.in_transaction)
                self.assertIn("|" + row["token"] + "|", proof["statement"])
                raise TimeoutError
            return {"zero_hop": True, "quote_token": "5f"*16, "sender_public_key": CONSOLE, "resources_ok": True,
                    "queue_clear": True, "estimated_ms": 300, "local_tx_pct": 0,
                    "observed_at": self.now}
        self.stub.manual_discovery = discovery
        self.assertEqual(self.governor.manual_advert(CONSOLE, self.stub, request), "handoff uncertain")
        self.assertEqual(self.governor.manual_advert(CONSOLE, self.stub, request), "duplicate request")
        self.restart()
        self.help.arm()
        self.now += 601
        self.assertEqual(self.governor.manual_advert(CONSOLE, self.stub, "b" * 32), "response quota")
        self.assertEqual(self.help.handle(self.dm()), "response quota")
        self.assertEqual(calls, ["quote", "send"])
        self.assertEqual(self.db.execute("SELECT count(*) FROM manual_advert_receipts").fetchone()[0], 1)

    def test_manual_advert_rechecks_kill_after_reservation_before_signing(self):
        self.config = self.config.updated({"live_commands": True, "allow_manual_advert": True,
                                           "manual_advert_key": "81"*32})
        self.restart()
        self.help.arm()
        operations = []
        def discovery(op, quote=None, *, proof=None, flood=False):
            operations.append(op)
            return {"zero_hop": True, "quote_token": "5f"*16, "sender_public_key": CONSOLE,
                    "resources_ok": True, "queue_clear": True, "estimated_ms": 300,
                    "local_tx_pct": 0, "observed_at": self.now}
        self.stub.manual_discovery = discovery
        real_armed = self.governor.help_armed
        def armed(key):
            if self.db.execute("SELECT 1 FROM manual_advert_receipts").fetchone():
                self.governor.kill()
            return real_armed(key)
        with patch.object(self.governor, "help_armed", side_effect=armed):
            self.assertEqual(self.governor.manual_advert(CONSOLE, self.stub, "b" * 32), "kill switch")
        self.assertEqual(operations, ["quote"])

    def advert_station(self, send=None):
        """A station that quotes the route it is asked for and answers each send from `send`."""
        self.config = self.config.updated({"live_commands": True, "allow_manual_advert": True,
                                           "manual_advert_key": "81"*32})
        self.restart()
        self.help.arm()
        calls = []
        def discovery(op, quote=None, *, proof=None, flood=False):
            calls.append((op, flood))
            answer = {"zero_hop": not flood, "sender_public_key": CONSOLE}
            if op == "send":
                return answer | (send.pop(0) if send else {"sent": True})
            return answer | {"quote_token": "5f"*16, "resources_ok": True, "queue_clear": True,
                             "estimated_ms": 300, "local_tx_pct": 0, "observed_at": self.now}
        self.stub.manual_discovery = discovery
        return calls

    def test_operator_advert_floods_only_when_asked_and_the_station_names_that_route(self):
        calls = self.advert_station()
        self.assertEqual(self.governor.manual_advert(CONSOLE, self.stub, "a" * 32, flood=True),
                         "submitted single flood advert")
        self.assertEqual(calls, [("quote", True), ("send", True)])
        self.assertEqual(self.db.execute("SELECT state FROM delivery_transactions").fetchone()[0], "SUBMITTED")
        self.now += 61
        self.assertEqual(self.governor.manual_advert(CONSOLE, self.stub, "b" * 32), "submitted single local advert")
        self.assertEqual(calls[2:], [("quote", False), ("send", False)])
        # A station that quotes or reports the other route is not believed, in either direction.
        for flood in (True, False):
            self.now += 61
            real = self.stub.manual_discovery
            self.stub.manual_discovery = lambda op, quote=None, *, proof=None, flood=False: real(
                op, quote, proof=proof, flood=not flood)
            self.assertEqual(self.governor.manual_advert(CONSOLE, self.stub, f"c{int(flood)}" * 16, flood=flood),
                             "unverified discovery quote")
            self.stub.manual_discovery = real
        self.assertEqual(self.db.execute("SELECT count(*) FROM manual_advert_receipts").fetchone()[0], 2)

    def test_operator_advert_the_station_never_transmitted_is_refunded_and_can_be_offered_again(self):
        calls = self.advert_station(send=[{"sent": False, "untransmitted": True}, {"sent": False}])
        request = "d" * 32
        self.assertEqual(self.governor.manual_advert(CONSOLE, self.stub, request, flood=True),
                         "declined before transmit")
        self.assertEqual(self.db.execute("SELECT count(*) FROM delivery_transactions").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM manual_advert_receipts").fetchone()[0], 0)
        # No debit and no cooldown: the same request is taken again at once. Without the station's
        # word that nothing was sent, the debit stands and the request is spent.
        self.assertEqual(self.governor.manual_advert(CONSOLE, self.stub, request, flood=True), "handoff uncertain")
        self.assertEqual(self.governor.manual_advert(CONSOLE, self.stub, request, flood=True), "duplicate request")
        self.assertEqual(calls, [("quote", True), ("send", True)] * 2)
        self.assertEqual(self.db.execute("SELECT state FROM delivery_transactions").fetchone()[0], "UNKNOWN_DELIVERY")

    def dm(self, **fields):
        self.sequence += 1
        return {
            "type": "dm", "public_key": HANDSET, "recipient_key": CONSOLE, "verified": True,
            "request_id": format(self.sequence, "064x"), "received_at": self.now, "text": "help",
            **fields,
        }

    def test_explicit_arm_bound_to_both_full_keys_and_kill(self):
        event = self.dm()
        self.assertFalse(self.help.armed())
        self.assertEqual(self.help.handle(event), "kill switch")
        self.help.arm()
        self.assertTrue(self.help.armed())
        self.assertEqual(self.help.handle(event), "duplicate request")
        self.assertFalse(LiveHelp(self.governor, self.stub, OTHER).armed())
        self.governor.config = self.config.updated({"users": {OTHER: "New tester"}})
        self.assertFalse(self.help.armed())
        self.governor.config = self.config
        self.governor.kill()
        self.assertEqual(self.help.handle(self.dm()), "kill switch")
        self.restart()
        self.assertFalse(self.help.armed())
        self.assertFalse(self.stub.quoted)

    def test_only_authenticated_help_on_one_identity(self):
        self.help.arm()
        for changes in (
            {"type": "channel"}, {"verified": 1}, {"public_key": OTHER}, {"public_key": HANDSET[:12]},
            {"text": "LINK"}, {"text": "please help"}, {"text": "help\n"}, {"recipient_key": OTHER},
            {"request_id": ""}, {"request_id": "1"}, {"recipient_key": None},
        ):
            with self.subTest(changes=changes):
                self.assertEqual(self.help.handle(self.dm(**changes)), "ignored")
        self.assertEqual(self.db.execute("SELECT count(*) FROM live_help_seen").fetchone()[0], 0)
        self.assertFalse(self.stub.quoted)

    def test_fresh_events_and_resource_guards(self):
        self.help.arm()
        for stamp in (self.now - 31, self.now + 1, None, True):
            self.assertEqual(self.help.handle(self.dm(received_at=stamp)), "stale request")
        for fields, reason in (
            ({"observed_at": self.now - 31}, "stale local telemetry"),
            ({"estimated_ms": float("nan")}, "unknown airtime"),
            ({"estimated_ms": 0}, "unknown airtime"),
            ({"estimated_ms": 30001}, "airtime budget"),
            ({"local_tx_pct": None}, "congestion or unknown load"),
            ({"local_tx_pct": 5}, "congestion or unknown load"),
            ({"resources_ok": 1}, "pressure or unknown resources"),
            ({"queue_clear": False}, "pressure or unknown resources"),
            ({"expected_ack": True}, "unknown ACK tag"),
            ({"learned_directed": False}, "unknown outbound route"),
        ):
            with self.subTest(fields=fields):
                self.stub.overrides = fields
                event = self.dm(simulation={"learned_directed": True, "queue_clear": True})
                self.assertEqual(self.help.handle(event), reason)
                self.assertEqual(self.help.handle(event), "duplicate request")
        self.assertFalse(self.stub.handoffs)

    def test_packing_and_kill_during_quote(self):
        self.help.arm()
        with patch("mesh_edge.governor.HELP_TEXT", "é" * 61):
            self.assertEqual(self.help.handle(self.dm()), "payload limit")
        self.stub.on_quote = self.governor.kill
        self.assertEqual(self.help.handle(self.dm()), "kill switch")
        self.assertFalse(self.stub.handoffs)

    def test_prearmed_ack_cookie_and_verified_handoff(self):
        self.help.arm()
        self.stub.on_send = lambda: self.assertTrue(self.help.acknowledge(self.now))
        self.assertEqual(self.help.handle(self.dm(text=" HeLp ")), "ACKNOWLEDGED")
        self.assertFalse(self.help.acknowledge(self.now))
        self.assertEqual(self.stub.handoffs[0][:3], (HANDSET, HELP_TEXT, self.now))
        self.assertLessEqual(len(HELP_TEXT.encode("utf8")), 120)
        self.assertEqual(self.help.status()["acknowledged_24h"], 1)
        self.assertEqual(self.help.status()["last_estimated_local_ms"], 415)

    def test_help_gets_its_full_window_from_handoff_and_uses_ack_arrival_time(self):
        self.help.arm()
        tag = self.now

        def delayed_handoff():
            self.assertFalse(self.db.in_transaction)
            self.assertEqual(self.help.status()["last_delivery_state"], "IN_FLIGHT")
            self.now += 2

        self.stub.on_send = delayed_handoff
        self.assertEqual(self.help.handle(self.dm()), "IN_FLIGHT")
        self.assertEqual(self.db.execute("SELECT created FROM delivery_transactions").fetchone()[0], tag)
        self.now += ACK_WINDOW - 1
        self.governor.prune()
        self.assertEqual(self.help.status()["last_delivery_state"], "IN_FLIGHT")
        arrived = self.now
        self.now += 7
        self.assertTrue(self.help.acknowledge(tag, received_at=arrived))
        self.assertFalse(self.help.acknowledge(tag, arrived))
        self.assertEqual(self.help.status()["acknowledged_24h"], 1)

    def test_invalid_ack_times_leave_the_reservation_alone_and_the_deadline_is_exclusive(self):
        self.help.arm()
        tag = self.now
        self.stub.overrides = {"timeout_ms": 27500}
        self.assertEqual(self.help.handle(self.dm()), "IN_FLIGHT")
        for stamp in (tag - 1, tag + 1, "bad", True, float("nan"), float("inf")):
            self.assertFalse(self.help.acknowledge(tag, stamp))
            self.assertEqual(self.help.status()["last_delivery_state"], "IN_FLIGHT")
        self.now += 33
        self.assertFalse(self.help.acknowledge(tag, tag + 27.5))
        self.assertEqual(self.help.status()["last_delivery_state"], "UNKNOWN_DELIVERY")
        self.assertFalse(self.help.acknowledge(tag, tag + 27))

    def test_active_visitor_ack_tag_cannot_be_reassigned_to_the_approved_radio(self):
        from mesh_edge.visitors import Ledger
        self.help.arm()
        with self.db:
            Ledger(self.db).record("another", "visitor", "visitor request", self.now, "IN_FLIGHT", 300,
                                   self.now, "reply")
        self.assertEqual(self.help.handle(self.dm()), "ambiguous ACK tag")
        self.assertFalse(self.stub.handoffs)

    def test_uncertain_post_is_charged_and_never_retried(self):
        self.help.arm()
        def lost_response():
            raise TimeoutError()
        self.stub.on_send = lost_response
        event = self.dm()
        self.assertEqual(self.help.handle(event), "UNKNOWN_DELIVERY")
        self.assertFalse(self.help.acknowledge(self.now))
        self.assertEqual(self.help.handle(event), "duplicate request")
        # The debit stands, so the next request waits out the spacing like any other.
        self.assertEqual(self.help.handle(self.dm()), "DEFERRED")
        self.restart()
        self.assertFalse(self.help.armed())
        self.assertTrue(self.governor.killed())
        self.help.arm()
        self.assertEqual(self.help.handle(self.dm()), "DEFERRED")
        self.assertEqual(self.help.status()["attempts_24h"], 1)
        self.assertEqual(len(self.stub.handoffs), 1)

    def test_the_help_only_pilot_floods_nothing_and_keeps_nothing_standing_by(self):
        # Flooding a reply belongs to the command pilot, where the station binds each
        # transmission to its request. Here HELP is one directed packet, or nothing.
        self.help.arm()
        self.assertEqual(self.help.handle(self.dm()), "IN_FLIGHT")
        self.assertIsNone(self.governor.standby)
        self.now += 601
        self.stub.overrides = {"refusal": "unknown route"}
        self.assertEqual(self.help.handle(self.dm()), "unknown route")
        self.assertIsNone(self.governor.standby)
        self.assertIsNone(self.governor.deferred)
        self.stub.overrides = {}
        for _ in range(120):
            self.now += 1
            self.assertIsNone(self.help.resume())
        self.assertEqual((len(self.stub.quoted), len(self.stub.handoffs)), (2, 1))
        self.assertIsNone(self.db.execute("SELECT 1 FROM settings WHERE key='reply_floods'").fetchone())

    def test_receipt_mismatch_timeout_disconnect_and_restart(self):
        self.help.arm()
        for result in ({"expected_ack": -1}, {"is_flood": True}, {"sent": False}):
            self.now += 61
            self.stub.result = result
            self.assertEqual(self.help.handle(self.dm()), "UNKNOWN_DELIVERY")
        self.stub.result = {}
        for action in ("timeout", "disconnect", "restart"):
            self.now += 601
            tag = self.now
            self.assertEqual(self.help.handle(self.dm()), "IN_FLIGHT")
            self.assertFalse(self.help.acknowledge(tag - 1))
            self.assertFalse(self.help.acknowledge(True))
            # A reply behind one still waiting for its ACK is kept for a moment, not dropped.
            self.assertEqual(self.help.handle(self.dm()), "DEFERRED")
            if action == "timeout":
                self.now += 120
                self.governor.prune()
            elif action == "disconnect":
                self.help.disconnected()
            else:
                self.restart()
            self.assertFalse(self.help.acknowledge(tag))
            self.assertEqual(self.help.status()["last_delivery_state"], "UNKNOWN_DELIVERY")
        self.assertEqual(len(self.stub.handoffs), 6)

    def test_rate_and_ack_collision_limits_survive_restart(self):
        self.help.arm()
        first_tag = self.now
        self.assertEqual(self.help.handle(self.dm()), "IN_FLIGHT")
        self.assertTrue(self.help.acknowledge(self.now))
        self.now += 60
        self.stub.overrides = {"expected_ack": first_tag}
        self.assertEqual(self.help.handle(self.dm()), "ambiguous ACK tag")
        self.stub.overrides = {}
        for _ in range(2):
            self.assertEqual(self.help.handle(self.dm()), "IN_FLIGHT")
            self.assertTrue(self.help.acknowledge(self.now))
            self.now += 60
        self.restart()
        self.assertFalse(self.help.armed())
        self.help.arm()
        self.assertEqual(self.help.handle(self.dm()), "response quota")
        self.assertEqual(len(self.stub.handoffs), 3)

    def test_simulated_ledger_contributes_to_budget_only(self):
        self.help.arm()
        with self.db:
            self.db.execute(
                "INSERT INTO delivery_transactions VALUES('sim','sim',?,?,'ACKNOWLEDGED',NULL,NULL,?)",
                (OTHER, self.now - 3600, 29800),
            )
        self.assertEqual(self.help.handle(self.dm()), "airtime budget")
        self.assertEqual(self.help.status()["attempts_24h"], 0)

    def test_session_disconnects_retire_attempt_and_drop_old_epoch(self):
        session = PilotSession(self.stub, self.help)
        self.help.arm()
        session.connected, session.generation = True, 1
        session.events.put_nowait((1, time.monotonic() - 1, self.dm()))
        session.drain()
        self.assertEqual(session.status()["last_decision"], "IN_FLIGHT")
        old_tag = self.now
        session.events.put_nowait((1, time.monotonic(), {"type": "ack", "tag": old_tag}))
        session.events.put_nowait((1, time.monotonic(), self.dm()))
        session.connected = False
        session.drain()
        self.assertFalse(session.status()["connected"])
        self.assertEqual(session.status()["last_delivery_state"], "UNKNOWN_DELIVERY")
        self.assertEqual(session.status()["last_decision"], "UNKNOWN_DELIVERY")
        self.now += 61
        session.connected, session.generation = True, 2
        session.events.put_nowait((1, time.monotonic(), self.dm()))
        session.events.put_nowait((2, time.monotonic() - 6, self.dm()))
        session.events.put_nowait((2, time.monotonic(), {"type": "ack", "tag": old_tag}))
        session.drain()
        self.assertEqual(session.status()["attempts_24h"], 1)
        self.assertEqual(session.status()["acknowledged_24h"], 0)
        self.assertEqual(len(self.stub.handoffs), 1)
        session.events.put_nowait((2, time.monotonic() - 1, self.dm()))
        session.events.put_nowait((2, time.monotonic(), {"type": "ack", "tag": self.now}))
        session.drain()
        self.assertEqual(session.status()["acknowledged_24h"], 1)
        self.assertEqual(session.status()["last_decision"], "ACKNOWLEDGED")

    def test_session_decision_tracks_timeout_and_ledger_expiry(self):
        session = PilotSession(self.stub, self.help)
        session.generation, session.connected = 1, True
        self.help.arm()
        session.events.put_nowait((1, time.monotonic() - 1, self.dm()))
        session.events.put_nowait((1, time.monotonic(), {"type": "ack", "tag": self.now - 1}))
        session.drain()
        self.assertEqual(session.status()["last_decision"], "IN_FLIGHT")
        self.now += 120
        self.governor.prune()
        self.assertEqual(session.status()["last_decision"], "UNKNOWN_DELIVERY")
        self.now += 86400
        self.governor.prune()
        self.assertIsNone(session.status()["last_decision"])

    def test_late_ack_preserves_newer_suppression_decision(self):
        session = PilotSession(self.stub, self.help)
        session.generation, session.connected = 1, True
        self.help.arm()
        self.config.cooldown_seconds = 300       # a spacing no held reply can wait out
        for event in [self.dm(), self.dm(), {"type": "ack", "tag": self.now}]:
            session.events.put_nowait((1, time.monotonic() - 1, event))
        session.drain()
        status = session.status()
        self.assertEqual(status["last_decision"], "DEFERRED")
        self.assertEqual(status["last_delivery_state"], "ACKNOWLEDGED")
        # Its next try meets the spacing rule, which outlasts the wait, so it is dropped and counted.
        self.now += 1
        session.drain()
        status = session.status()
        self.assertEqual(status["last_decision"], "user cooldown")
        self.assertEqual(status["last_delivery_state"], "ACKNOWLEDGED")
        self.assertEqual(len(self.stub.handoffs), 1)

    def test_session_kill_applies_to_already_queued_dm(self):
        session = PilotSession(self.stub, self.help)
        session.generation, session.connected = 1, True
        self.help.arm()
        session.events.put_nowait((1, time.monotonic(), self.dm()))
        self.governor.kill()
        session.drain()
        status = session.status()
        self.assertFalse(status["armed"])
        self.assertEqual(status["last_decision"], "kill switch")
        self.assertEqual(status["attempts_24h"], 0)
        self.assertFalse(self.stub.quoted)

    def test_request_grace_allows_one_admission_after_protocol_ack_window(self):
        session = PilotSession(self.stub, self.help)
        session.generation, session.connected = 1, True
        self.help.arm()
        with patch("mesh_edge.pilot.time.monotonic") as mono:
            for index, busy_at_decision in enumerate((False, True)):
                start = 100.0 + index * 601
                self.now += 601
                mono.return_value = start
                event = self.dm()
                session.events.put_nowait((1, start, event))
                self.stub.overrides = {"queue_clear": False}
                session.drain()
                mono.return_value = start + 0.5
                session.drain()
                self.assertEqual(len(self.stub.quoted), index)
                self.stub.overrides = {"queue_clear": not busy_at_decision}
                mono.return_value = start + 1
                session.drain()
                self.assertEqual(len(self.stub.quoted), index + 1)
                if busy_at_decision:
                    self.assertEqual(session.last_decision, "pressure or unknown resources")
                else:
                    self.assertEqual(session.last_decision, "IN_FLIGHT")
                    self.assertTrue(self.help.acknowledge(self.now))
                self.stub.overrides = {}
                mono.return_value = start + 2
                session.drain()
                self.assertEqual(len(self.stub.handoffs), 1)

    def test_kill_disconnect_and_stale_receive_discard_grace_opportunity(self):
        for cause in ("kill", "disconnect", "stale"):
            session = PilotSession(self.stub, self.help)
            session.generation, session.connected = 1, True
            self.help.arm()
            with self.subTest(cause=cause), patch("mesh_edge.pilot.time.monotonic") as mono:
                mono.return_value = 100
                session.events.put_nowait((1, 100, self.dm()))
                session.drain()
                if cause == "kill":
                    self.governor.kill()
                elif cause == "disconnect":
                    session.connected = False
                else:
                    mono.return_value = 106
                session.drain()
                self.help.arm()
                session.connected, session.generation = True, 2
                mono.return_value = 108
                session.drain()
                self.assertFalse(self.stub.quoted)

    def test_listener_queue_overflow_discards_old_generation(self):
        session = PilotSession(self.stub, self.help)
        self.help.arm()
        # Feed the actual reader past its bounded queue to force disconnect.
        def frames():
            yield {"type": "connected"}
            for _ in range(session.events.maxsize + 1):
                yield self.dm()

        self.stub.events = frames
        with patch.object(session.stop, "wait", side_effect=lambda seconds: session.stop.set()):
            session._listen()
        self.assertFalse(session.connected)
        self.assertEqual(session.last_error, queue.Full.__name__)
        self.assertEqual(session.events.qsize(), session.events.maxsize)
        session.drain()
        self.assertTrue(session.events.empty())
        self.assertEqual(len(self.stub.handoffs), 0)


if __name__ == "__main__":
    unittest.main()
