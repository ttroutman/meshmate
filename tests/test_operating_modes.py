"""Runtime transitions use local memory sockets and synthetic participants."""

import hashlib
import socket
import threading
import time
import unittest
from unittest.mock import Mock, patch

from deploy.live.check_runtime import ready
from mesh_edge.config import Config
from mesh_edge.live_help import LiveHelp
from mesh_edge.live_openhop import OpenHopPilot
from mesh_edge.pilot import PendingLinkTest, PilotSession
from mesh_edge.service import Platform
from mesh_edge.storage import connect


PEER, STATION = "ba" * 32, "cd" * 32


def policy(**changes):
    return Config(**({
        "mode": "PILOT", "live_help": True, "live_commands": True, "operator_approved": True,
        "users": {PEER: "Tester"}, "channels": ["Public", "#test"], "trial_channel": "#testing",
        "pilot_companion_key": STATION, "pilot_companion_name": "Console", "wywo": True, "linkiq": True,
    } | changes))


class OperatingModes(unittest.TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.sessions = []

        def fake_session(cfg, gov, **kwargs):
            transport = Mock()
            session = PilotSession(transport, LiveHelp(gov, transport, STATION))
            self.sessions.append(session)
            return session

        self.enterContext(patch("mesh_edge.service.create_session", side_effect=fake_session))

    def platform(self, cfg):
        p = Platform(self.db, cfg)
        self.addCleanup(p.worker.shutdown)
        return p

    def test_close_drops_outbound_work_and_honors_verified_opt_out(self):
        p = self.platform(policy())
        old = p.pilot
        old.generation, old.connected = 1, True
        p.admin("arm_help", {})
        p.commands.link.enable(PEER, time.time() - 10)
        with self.db:
            p.commands.wywo.register(PEER, time.time())
        event = dict(type="dm", verified=True, request_id="a" * 64, public_key=PEER,
                     recipient_key=STATION, received_at=time.time(), text="LINK OFF")
        old.events.put((1, time.monotonic(), event))
        old.events.put((1, time.monotonic(), event | {"text": "HELP", "request_id": "b" * 64}))
        old.pending_dm = (1, time.monotonic(), event | {"text": "LINK"})
        p.admin("set_mode", {"mode": "OFF"})
        self.assertIsNone(p.pilot)
        self.assertTrue(old.stop.is_set())
        old.transport.close_stream.assert_called_once_with()
        old.transport.quote.assert_not_called()
        self.assertFalse(old.pending_dm)
        self.assertIsNone(p.commands.link.consent(PEER))
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM registrations").fetchone())
        with patch("mesh_edge.service.telemetry.sample", side_effect=AssertionError):
            p.tick()
        self.assertEqual(p.admin("delete_user", {"public_key": PEER}), {"deleted": True})
        self.assertIsNone(self.db.execute("SELECT 1 FROM registrations").fetchone())
        self.assertFalse(p.status()["transport"]["live_tx"])

    def test_revoking_a_feature_discards_the_reply_waiting_for_that_person(self):
        p = self.platform(policy())
        other = "ef" * 32
        for key, gone in ((other, False), (PEER, True)):
            p.governor.deferred = {"event": {"public_key": PEER}}
            self.assertEqual(p.admin("revoke_feature", {"feature": "linkiq", "public_key": key}), {"deleted": True})
            self.assertEqual(p.governor.deferred is None, gone, key)
        self.assertEqual(dict(self.db.execute("SELECT reason,n FROM suppression_counts")), {"deleted before reply": 1})

    def test_deleting_or_revoking_discards_a_link_test_answer_not_yet_sent(self):
        p = self.platform(policy())
        other = "ef" * 32
        for op, args in (("revoke_feature", {"feature": "linkiq"}), ("revoke_feature", {"feature": "wywo"}),
                         ("delete_user", {})):
            for key, gone in ((other, False), (PEER, True)):
                # Built when the question arrived, from history that is about to be deleted.
                p.pilot.pending_linktest = PendingLinkTest(
                    1, 0, time.monotonic(), {"public_key": PEER}, "History: 24h: heard 4 msgs from you.")
                self.assertEqual(p.admin(op, args | {"public_key": key}), {"deleted": True})
                self.assertEqual(p.pilot.pending_linktest is None, gone, (op, key))
        self.assertEqual(p.pilot.last_linktest_decision, "deleted before reply")
        self.assertEqual(dict(self.db.execute("SELECT reason,n FROM suppression_counts")), {"deleted before reply": 3})
        # An answer still waiting for the model is cancelled with it.
        future = Mock()
        p.pilot.pending_linktest = PendingLinkTest(1, 0, time.monotonic(), {"public_key": PEER}, (future, print))
        p.admin("delete_user", {"public_key": PEER})
        future.cancel.assert_called_once_with()
        # A question from the channel carries no key and is never taken for a person's.
        p.pilot.pending_linktest = PendingLinkTest(1, 0, time.monotonic(), {"via": "channel"}, "@[Name] ok")
        p.admin("delete_user", {"public_key": PEER})
        self.assertIsNotNone(p.pilot.pending_linktest)

    def test_modes_persist_independently_of_settings_and_live_return_needs_new_arm(self):
        cfg = policy()
        p = self.platform(cfg)
        p.pilot.connected = True
        p.admin("arm_help", {})
        self.assertFalse(p.governor.killed())
        p.admin("set_mode", {"mode": "PASSIVE"})
        p.admin("configure", {"retention_hours": 2, "channels": ["#test"]})
        with self.assertRaises(ValueError):
            p.admin("configure", {"channels": ["#extra"]})
        self.assertEqual(p.config.mode, "PASSIVE")
        self.assertEqual(p.config.retention_hours, 2)
        restarted = self.platform(cfg)
        self.assertIsNone(restarted.pilot)
        self.assertEqual(restarted.config.mode, "PASSIVE")
        restarted.admin("set_mode", {"mode": "SHADOW"})
        self.assertIsNone(restarted.pilot)
        self.assertFalse(restarted.config.live_commands)
        with self.assertRaises(ValueError):
            restarted.admin("set_mode", {"mode": "ENABLED"})
        self.assertEqual(len(self.sessions), 1)
        restarted.admin("set_mode", {"mode": "PILOT"})
        self.assertIsNotNone(restarted.pilot)
        self.assertTrue(restarted.governor.killed())
        self.assertEqual(restarted.config.channels, ["#test"])
        self.assertEqual(restarted.config.trial_channel, "#testing")
        self.assertEqual(restarted.config.users, {PEER: "Tester"})
        self.assertFalse(restarted.pilot.thread.is_alive())

    def test_uncommissioned_modes_cannot_activate_any_live_session(self):
        p = self.platform(Config())
        self.assertEqual(set(p.mode_options), {"SHADOW", "PASSIVE", "OFF"})
        for operation, args in [("set_mode", {"mode": "PILOT"}), ("set_mode", {"mode": "ENABLED"}),
                                ("configure", {"mode": "PILOT"}), ("arm_help", {})]:
            with self.assertRaises(ValueError):
                p.admin(operation, args)
        # The station could have been recommissioned since its last selection.
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO settings VALUES('operating_mode','ENABLED')")
        self.assertEqual(self.platform(Config()).config.mode, "OFF")
        self.assertFalse(self.sessions)

    def test_operator_advert_is_zero_hop_unless_the_request_says_flood(self):
        p = self.platform(policy())
        p.pilot.generation, p.pilot.connected = 1, True
        request = {"request_id": "a" * 32}
        with patch.object(p.governor, "manual_advert", return_value="decided") as advert:
            for args in (request, request | {"flood": False}, request | {"flood": True}):
                self.assertEqual(p.admin("manual_advert", args), {"decision": "decided"})
            for route in (1, "true", None):
                with self.assertRaises(ValueError):
                    p.admin("manual_advert", request | {"flood": route})
        self.assertEqual([call.kwargs for call in advert.call_args_list],
                         [{"flood": False}, {"flood": False}, {"flood": True}])
        self.assertEqual(advert.call_args.args, (STATION, p.pilot.transport, "a" * 32))

    def test_deployment_checks_accept_offline_state_and_reject_lost_stream(self):
        self.assertTrue(ready({"connected": True, "armed": False}, disarmed=True))
        self.assertTrue(ready({"mode": "PASSIVE", "enabled": False, "killed": True}, disarmed=True))
        for state in ({"mode": "PILOT", "connected": False, "killed": True},
                      {"mode": "SHADOW", "killed": True}, {"mode": "OFF", "enabled": False},
                      {"mode": "ENABLED", "connected": True, "armed": True}):
            self.assertFalse(ready(state, disarmed=True))

    def test_reviewed_mode_still_needs_explicit_arm_and_matching_credential(self):
        record = "Synthetic review of one-participant full service"
        sign_key = "6d"*32
        cfg = policy(mode="ENABLED", deployment_review=record, trial_channel=None,
                     allow_manual_advert=True, manual_advert_key=sign_key)
        p = self.platform(cfg)
        self.assertNotIn(sign_key, str(p.admin("status", {})))
        self.assertNotIn(sign_key, str(p.admin("pilot_status", {})))
        self.assertNotIn(sign_key, "\n".join(self.db.iterdump()))
        with self.assertRaises(ValueError):
            p.admin("configure", {"manual_advert_key": "ef"*32})
        self.assertTrue(p.governor.killed())
        self.assertNotIn("PILOT", p.mode_options)
        p.admin("set_mode", {"mode": "SHADOW"})
        p.admin("set_mode", {"mode": "ENABLED"})
        self.assertTrue(p.governor.killed())
        stream = OpenHopPilot("/unused", "Console", STATION, PEER, live_commands=True, deployment_review=record)
        hello = {"type": "connected", "recipient_key": STATION, "public_key": PEER, "verified_channels": []}
        for bad in (hello, hello | {"service_mode": "ENABLED", "deployment_digest": "wrong"}):
            with self.assertRaises(ValueError):
                stream._event(bad)
        hello.update(service_mode="ENABLED", deployment_digest=hashlib.sha256(record.encode()).hexdigest())
        self.assertEqual(stream._event(hello)["type"], "connected")
        with self.assertRaises(ValueError):
            OpenHopPilot("/unused", "Console", STATION, PEER)._event(hello)
        for changes in ({"deployment_review": ""}, {"operator_approved": False},
                        {"users": {PEER: "Tester", "ef" * 32: "Other"}}):
            with self.assertRaises(ValueError):
                cfg.updated(changes)

    def test_close_interrupts_sse_read_and_suppresses_reconnect(self):
        transport = OpenHopPilot("/unused", "Console", STATION, PEER)
        left, right = socket.socketpair()
        self.addCleanup(left.close)
        self.addCleanup(right.close)
        response = left.makefile("rb")
        self.addCleanup(response.close)
        response.status = 200
        response.getheader = lambda *args: "text/event-stream"
        reading = threading.Event()
        original = response.readline
        def readline(limit):
            reading.set()
            return original(limit)
        response.readline = readline
        with patch("mesh_edge.live_openhop._auth", return_value={}), patch("http.client.HTTPConnection") as connection:
            connection.return_value.sock = left
            connection.return_value.getresponse.return_value = response
            session = PilotSession(transport, Mock())
            session.thread.start()
            try:
                self.assertTrue(reading.wait(1))
            finally:
                session.close()
            self.assertFalse(session.thread.is_alive())
            self.assertFalse(session.connected)
            self.assertFalse(session.pending_dm)
            connection.assert_called_once()
