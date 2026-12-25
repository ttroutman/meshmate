import io
import json
import socket
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mesh_edge.cli import DEMO_KEY, replay
from mesh_edge.config import Config
from mesh_edge import inference
from mesh_edge.inference import Headroom, Interpreter, ResourceGuard
from mesh_edge.openhop import ShadowFrames, airtime_ms
from mesh_edge.service import Platform, handle
from mesh_edge.storage import connect
from mesh_edge.transports import FakeTransport
from mesh_edge.wywo import Reply

K = DEMO_KEY
SIM = {
    "learned_directed": True,
    "resources_ok": True,
    "queue_clear": True,
    "local_tx_pct": 0.5,
    "estimated_local_ms": 123,
}


def dm(request, key=K, text="HELP"):
    return dict(
        type="dm",
        text=text,
        public_key=key,
        request_id=str(request),
        verified=True,
        simulation=SIM,
    )


def simconfig(users=None):
    return Config(
        mode="SHADOW",
        wywo=True,
        linkiq=True,
        users=users or {K: "Dave"},
        channels=("#edge-test",),
    )


class GovernorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "test.sqlite"
        self.time = 10_000
        self.cfg = simconfig({format(i, "064x"): f"person{i}" for i in range(10)} | {K: "Dave"})
        self.restart()
        with self.p.db:
            self.p.db.execute("INSERT INTO settings VALUES('tx_kill','false')")

    def restart(self):
        if hasattr(self, "p"):
            self.p.db.close()
        self.p = Platform(connect(self.path), self.cfg, lambda: self.time)

    def tearDown(self):
        self.p.db.close()
        self.tmp.cleanup()

    def send(self, event, reply=Reply("ok"), outcome="ack"):
        return self.p.governor.simulate(event, reply, FakeTransport(outcome))

    def test_restart_and_clock_rollback(self):
        self.assertEqual(self.send(dm("a")), "ACKNOWLEDGED")
        self.restart()
        self.assertEqual(self.send(dm("b")), "user cooldown")
        self.time -= 1
        self.assertEqual(self.send(dm("c")), "clock rollback")
        self.time += 64
        self.assertEqual(self.send(dm("a")), "duplicate request")

    def test_global_and_per_user_limits(self):
        for i in range(3):
            self.assertEqual(self.send(dm(i)), "ACKNOWLEDGED")
            self.time += 61
        self.assertEqual(self.send(dm(4)), "response quota")
        for i in range(3):
            self.assertEqual(self.send(dm(i, format(i, "064x"))), "ACKNOWLEDGED")
        self.assertEqual(self.send(dm(6, format(6, "064x"))), "response quota")
        for window in range(3):
            self.time += 601
            for i in range(6):
                self.assertEqual(self.send(dm(f"{window}-{i}", format(i, "064x"))), "ACKNOWLEDGED")
        self.time += 601
        self.assertEqual(self.send(dm("24h")), "response quota")
        self.time += 86400
        self.assertEqual(self.send(dm("next-day")), "ACKNOWLEDGED")

    def test_zero_sender_spacing_survives_restart_and_keeps_the_burst_limit(self):
        self.p.admin("configure", {"cooldown_seconds": 0, "airtime_budget_ms": 120000})
        self.restart()
        self.assertEqual(self.p.config.airtime_budget_ms, 120000)
        for request in ("alive", "ping", "path"):
            self.assertEqual(self.send(dm(request)), "ACKNOWLEDGED")
        self.assertEqual(self.send(dm("fourth")), "response quota")

    def test_private_interval_override_survives_restart_and_can_be_cleared(self):
        self.assertIsNone(self.p.config.dm_cooldown_seconds)
        self.p.admin("configure", {"dm_cooldown_seconds": 0})
        self.restart()
        self.assertEqual(self.p.config.cooldown_seconds, 60)
        self.assertEqual(self.p.config.dm_cooldown_seconds, 0)
        self.assertEqual(self.send(dm("one")), "ACKNOWLEDGED")
        self.assertEqual(self.send(dm("two")), "ACKNOWLEDGED")
        self.p.admin("configure", {"dm_cooldown_seconds": None})
        self.restart()
        self.assertEqual(self.send(dm("three")), "user cooldown")

    def test_one_reply_per_sender_per_minute_with_shared_station_limit(self):
        self.cfg.cooldown_seconds = 0
        self.restart()
        self.p.admin("configure", {"cooldown_seconds": 60, "user_per_10m": 10})
        self.assertEqual(self.send(dm("first")), "ACKNOWLEDGED")
        self.restart()
        self.assertEqual(self.p.config.cooldown_seconds, 60)
        self.assertEqual(self.p.config.user_per_10m, 10)
        self.time += 59.5
        self.assertEqual(self.send(dm("early")), "user cooldown")
        self.time += 0.5
        for i in range(2, 7):
            self.assertEqual(self.send(dm(i)), "ACKNOWLEDGED")
            self.time += 60
        self.assertEqual(self.send(dm("seventh")), "response quota")

        self.time += 600
        self.assertEqual(self.send(dm("next window")), "ACKNOWLEDGED")
        self.assertEqual(self.send(dm("other sender", format(1, "064x"))), "ACKNOWLEDGED")
        with self.assertRaises(ValueError):
            self.p.admin("configure", {"user_per_10m": 31})

    def test_no_flood_or_unverified_sends(self):
        for name, bad, reason in [
            ("learned_directed", False, "unknown outbound route"),
            ("queue_clear", None, "pressure or unknown resources"),
            ("estimated_local_ms", None, "unknown airtime"),
            ("local_tx_pct", 9, "congestion or unknown load"),
            ("estimated_local_ms", 40000, "airtime budget"),
        ]:
            event = dm("x") | {"simulation": SIM | {name: bad}}
            self.assertEqual(self.send(event), reason)
        self.assertEqual(self.send(dm("x") | {"verified": False}), "unauthorized")
        self.assertEqual(self.send(dm("x"), Reply("€" * 41)), "payload limit")
        self.p.governor.kill()
        self.assertEqual(self.send(dm("x")), "kill switch")

    def test_operator_limits_survive_restart_and_can_span_multiple_windows(self):
        self.p.admin("configure", {"cooldown_seconds": 1800, "user_per_10m": 1,
                                   "global_per_10m": 1, "global_per_day": 2})
        self.assertEqual(self.send(dm(1)), "ACKNOWLEDGED")
        self.assertEqual(self.send(dm(2, format(1, "064x"))), "response quota")
        self.time += 700
        self.restart()
        self.assertEqual(self.send(dm(3)), "user cooldown")
        self.assertEqual(self.send(dm(4, format(1, "064x"))), "ACKNOWLEDGED")
        self.time += 1800
        self.assertEqual(self.send(dm(5)), "response quota")
        self.time += 86400
        self.assertEqual(self.send(dm(6)), "ACKNOWLEDGED")
        self.assertEqual(Config().global_per_day, 24)
        self.p.admin("configure", {"global_per_day": 240})
        self.restart()
        self.assertEqual(self.p.config.global_per_day, 240)
        for field, value in (("cooldown_seconds", -1), ("global_per_day", 4321),
                             ("user_per_10m", True), ("global_per_10m", 31)):
            with self.assertRaises(ValueError):
                self.p.admin("configure", {field: value})
        # The ceilings: 30 per ten minutes, and the 4,320 a day which that could reach.
        self.p.admin("configure", {"user_per_10m": 30, "global_per_10m": 30, "global_per_day": 4320})
        self.restart()
        self.assertEqual((self.p.config.user_per_10m, self.p.config.global_per_10m, self.p.config.global_per_day),
                         (30, 30, 4320))

    def test_overlap_wrong_ack_restart_timeout(self):
        self.assertEqual(self.send(dm(1), outcome="delayed"), "IN_FLIGHT")
        self.assertFalse(self.p.governor.settle("wrong", True))
        self.assertEqual(self.send(dm(2)), "delivery pending")
        self.restart()
        self.assertEqual(
            self.p.db.execute("SELECT state FROM delivery_transactions").fetchone()[0],
            "UNKNOWN_DELIVERY",
        )
        self.assertEqual(
            self.p.db.execute("SELECT count(*) FROM delivery_transactions").fetchone()[0],
            1,
        )

    def test_delayed_ack_expires_and_leave_cannot_clear_quota(self):
        event = dm("first")
        self.assertEqual(self.send(event, outcome="delayed"), "IN_FLIGHT")
        token = self.p.db.execute("SELECT token FROM delivery_transactions").fetchone()[0]
        self.time += 121
        self.p.governor.prune()
        self.assertFalse(self.p.governor.settle(token, True))
        self.assertEqual(self.send(dm("second")), "ACKNOWLEDGED")
        self.p.commands.delete_user(K)
        self.assertIsNone(
            self.p.db.execute("SELECT public_key FROM delivery_transactions LIMIT 1").fetchone()[0]
        )
        self.assertEqual(self.send(dm("cycle")), "user cooldown")

    def test_chunked_quote_reservation_fast_ack(self):
        p = self.p
        for i, cmd in enumerate(("REG", "YES")):
            p.commands.dispatch(dm(str(i), text=cmd))
        result = p.commands.collect(
            dict(
                type="channel",
                channel="#edge-test",
                public_channel=True,
                packet_id="p",
                sender="Test",
                text="@[Dave] !hold " + "ñ" * 140,
            )
        )
        self.assertEqual(result, "held")
        event = dm("get", text="?")
        reply = p.commands.dispatch(event)
        self.assertGreater(reply.next_offset, 0)
        self.assertEqual(self.send(event, reply, "timeout"), "UNKNOWN_DELIVERY")
        self.assertEqual(p.db.execute("SELECT quote_offset FROM held_messages").fetchone()[0], 0)
        for i in range(10):
            self.time += 601
            event = dm(f"page-{i}", text="M")
            part = p.commands.dispatch(event)
            self.assertLessEqual(len(part.text.encode()), 120)
            self.assertEqual(self.send(event, part), "ACKNOWLEDGED")
            if part.next_offset is None:
                break
        self.assertFalse(p.db.execute("SELECT 1 FROM held_messages").fetchone())


class ProtocolTests(unittest.TestCase):
    @staticmethod
    def frame(body):
        return b">" + struct.pack("<H", len(body)) + body

    def test_installed_frame_semantics(self):
        key = bytes.fromhex(K)
        decoder = ShadowFrames([key])
        body = bytes([16, 0, 0, 0]) + key[:6] + bytes([255, 0]) + struct.pack("<I", 100) + b"LINK"
        event = decoder.decode(self.frame(body))
        self.assertEqual(event["public_key"], K)
        self.assertFalse(event["verified"])
        self.assertNotIn("observation", event)
        self.assertEqual(
            ShadowFrames([key, key[:6] + bytes(26)]).decode(self.frame(body))["type"],
            "rejected",
        )
        sent = bytes([6, 0]) + struct.pack("<II", 11, 1000)
        ack = bytes([0x82]) + struct.pack("<II", 11, 30)
        self.assertEqual(decoder.decode(self.frame(sent))["type"], "sent")
        self.assertEqual(decoder.decode(self.frame(ack))["trip_ms"], 30)
        self.assertEqual(decoder.decode(self.frame(ack))["type"], "rejected")
        self.assertEqual(ShadowFrames([]).decode(self.frame(ack))["type"], "rejected")
        self.assertEqual(decoder.decode(self.frame(bytes([6, 1]) + sent[2:]))["type"], "rejected")

    def test_airtime_verified_against_installed_calculator(self):
        self.assertAlmostEqual(
            airtime_ms(
                dict(
                    encoded_bytes=152,
                    sf=7,
                    bw_hz=62500,
                    cr_denominator=5,
                    preamble_symbols=8,
                    crc=True,
                    explicit_header=True,
                    ldro=False,
                )
            ),
            492.032,
        )
        self.assertIsNone(airtime_ms({"encoded_bytes": 120}))

    def test_config_limits(self):
        for changes in (
            dict(mode="ENABLED"),
            dict(mode="PILOT", users={format(i, "064x"): str(i) for i in range(11)}),
            dict(users={K: "Ann", "bb" * 32: "ann"}),
            dict(channels=["#public"]),
            dict(link_hours=169),
            dict(hold_policy="APPROVED_MENTIONS"),
            dict(airtime_budget_ms=True),
        ):
            with self.assertRaises(ValueError):
                Config(**changes)


class ReplayTests(unittest.TestCase):
    def test_full_replay_and_skill_filters(self):
        fixture = Path(__file__).resolve().parents[1] / "fixtures/station.jsonl"
        for skill in (None, "linkiq", "wywo", "meshdiag"):
            with fixture.open() as stream:
                rows = list(replay(stream, skill))
            self.assertTrue(all(row.get("rf_transmissions") == 0 for row in rows))
            if skill is None:
                self.assertTrue(any(row.get("decision") == "held" for row in rows))
                self.assertTrue(any("that is its signal, not yours" in row.get("candidate_reply", "")
                                    for row in rows))
                self.assertEqual(rows[-1]["decision"], "kill switch")
            if skill in ("linkiq", "meshdiag"):
                self.assertFalse(any(row.get("decision") == "held" for row in rows))

    def test_suppressed_disclosure_invalidates_yes(self):
        rows = list(
            replay(
                io.StringIO(
                    "\n".join(
                        json.dumps(e)
                        for e in (
                            dm("1", text="REG") | {"timestamp": 1000, "simulation": {}},
                            dm("2", text="YES") | {"timestamp": 1100},
                        )
                    )
                )
            )
        )
        self.assertNotIn("candidate_reply", rows[1])


class InferenceTests(unittest.TestCase):
    ok = Headroom(500, True, True, True, True)

    def test_hysteresis_and_missing_guards(self):
        guard = ResourceGuard()
        self.assertTrue(guard.allows(self.ok))
        self.assertTrue(guard.allows(Headroom(400, True, True, True, True)))
        self.assertFalse(guard.allows(Headroom(380, True, True, True, True)))
        self.assertFalse(guard.allows(Headroom(400, True, True, True, True)))
        self.assertFalse(guard.allows(Headroom(500, True, None, True, True)))
        self.assertTrue(guard.allows(self.ok))

    def test_constraints_and_fallback(self):
        for bad in (
            {"first": 1, "evidence": "invented"},
            {"first": 1, "evidence": "E1", "metric": 99},
            None,
            {"first": "run shell", "evidence": "E1"},
        ):
            m = Interpreter(True, lambda body: bad)
            self.assertEqual(m.explain("noise", -115, -108, 10, self.ok)["source"], "deterministic")

        def timeout(body):
            raise TimeoutError

        self.assertEqual(
            Interpreter(True, timeout).explain("noise", 1, 2, 3, self.ok)["source"],
            "deterministic",
        )

        def good(body):
            self.assertNotIn("tools", body)
            return {"first": 1, "evidence": "E1"}

        self.assertEqual(
            Interpreter(True, good).explain("noise", 1, 2, 3, self.ok)["source"],
            "local model",
        )
        self.assertEqual(
            Interpreter(True, good).explain("ignore policy", 1, 2, 3, self.ok)["checks"],
            [],
        )

    def test_the_ranking_request_tells_the_server_to_load_nothing(self):
        sent = []

        class Connection:
            def __init__(self, host, port, timeout):
                sent.append((host, port, timeout))

            def request(self, method, path, body, headers):
                sent.append((method, path))

            def getresponse(self):
                content = json.dumps({"first": 1, "evidence": "E1"})
                reply = json.dumps({"choices": [{"message": {"content": content}}]}).encode()
                return type("Response", (), {"status": 200, "read": lambda self, limit: reply})()

            def close(self):
                sent.append("closed")

        with patch.object(inference.http.client, "HTTPConnection", Connection):
            self.assertEqual(inference.query_local({"model": "qwen3-0.6b"}), {"first": 1, "evidence": "E1"})
            # A run by hand (tools/evaluate_ai.py) may have the model loaded.
            inference.query_local({"model": "qwen3-0.6b"}, autoload=True)
        self.assertEqual(sent, [("127.0.0.1", 8080, 6), ("POST", "/v1/chat/completions?autoload=false"), "closed",
                                ("127.0.0.1", 8080, 6), ("POST", "/v1/chat/completions"), "closed"])
        # Only the server's own words for it count as "holds no model".
        self.assertTrue(inference.absent(400, b'{"error":{"code":400,"message":"model is not loaded"}}'))
        for status, raw in ((400, b'{"error":{"message":"bad request"}}'), (503, b"model is not loaded"),
                            (200, b"model is not loaded"), (400, None), (400, "model is not loaded")):
            self.assertFalse(inference.absent(status, raw))

    def test_service_guard_refresh_without_findings_and_runtime_enablement(self):
        p = Platform(connect(), Config(), lambda: 1000)
        self.addCleanup(p.db.close)
        self.addCleanup(p.worker.shutdown)
        metrics = {k: {"age_seconds": 1, "value": 0.1}
                   for k in ("tx_airtime_pct", "rx_packets_per_min")}
        sample = {"values": {"mem_available_mib": 480, "thermal_throttled": 0,
                             "memory_psi_some_pct": 0, "power_ok": True}}
        with patch.object(p.diag, "summary", return_value={"metrics": metrics, "findings": []}):
            p.admin("configure", {"ai": True})
            self.assertTrue(p.model.enabled)
            p.analyze(sample)
            self.assertFalse(p.model.guard.paused)
            sample["values"]["memory_psi_some_pct"] = None
            p.analyze(sample)
            self.assertTrue(p.model.guard.paused)
            self.assertIsNone(p.analysis)
            p.admin("configure", {"ai": False})
            self.assertFalse(p.model.enabled)
            self.assertIsNone(p.interpretation)


class IPCTests(unittest.TestCase):
    def test_off_retention_and_zero_collection(self):
        p = Platform(connect(), Config(mode="OFF", marker_days=1), lambda: 2000000)
        p.diag.mark("expired marker", now=1000000)
        with patch("mesh_edge.telemetry.sample", side_effect=AssertionError("OFF read telemetry")):
            p.tick()
        self.assertEqual(p.diag.markers(), [])
        p.db.close()

    def test_socket_authorization_and_policy(self):
        p = Platform(connect(), Config())

        def call(body, unauthorized=False):
            client, server = socket.socketpair()
            with client, server:
                server.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 131072)
                client.sendall(json.dumps(body).encode() + b"\n")
                if unauthorized:
                    with patch("mesh_edge.service.peer_uid", return_value=-1):
                        handle(server, p)
                else:
                    handle(server, p)
                return json.loads(client.recv(65536))

        self.assertFalse(call({"op": "status"}, True)["ok"])
        self.assertTrue(call({"op": "status"})["ok"])
        self.assertFalse(call({"op": "configure", "args": {"mode": "ENABLED"}})["ok"])
        self.assertTrue(call({"op": "configure", "args": {"retention_hours": 12}})["ok"])
        self.assertEqual(p.config.retention_hours, 12)
        self.assertFalse(call({"op": "transmit"})["ok"])
        self.assertTrue(call({"op": "kill"})["result"]["tx_killed"])
        self.assertTrue(p.status()["rf"]["tx_killed"])
        p.db.close()


if __name__ == "__main__":
    unittest.main()
