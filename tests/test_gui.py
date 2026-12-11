"""Private IPC, access controls, and an optional station-version NiceGUI workflow."""

import asyncio
import json
import os
import secrets
import socketserver
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from gui.edge_admin import AccessDenied, Operator, ServiceError, chart_options, render


@contextmanager
def fake_service(path, callback, cleanup=None):
    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            req = json.loads(self.rfile.readline(8192))
            self.wfile.write(callback(req))

    with socketserver.UnixStreamServer(str(path), Handler) as server:
        def serve():
            try:
                server.serve_forever(poll_interval=0.01)
            finally:
                if cleanup:
                    cleanup()

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            yield
        finally:
            server.shutdown()
            thread.join()


class OperatorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name, "token")
        self.path.touch(mode=0o600)
        self.token = secrets.token_urlsafe(32)
        self.path.write_text(self.token)
        self.sock = Path(self.tmp.name, "s")
        self.now = 1.0
        self.op = Operator(self.path, str(self.sock), lambda: self.now)

    def test_requires_secret_for_reads_and_mutations(self):
        for token in ("", "bad", self.token + "x"):
            self.assertFalse(self.op.unlock(token))
            for op in ("status", "kill", "delete_user", "revoke_feature"):
                with self.assertRaises(AccessDenied):
                    self.op.request(op)

    def test_fails_closed_on_expiry_rotation_permissions_and_symlink(self):
        self.assertTrue(self.op.unlock(self.token))
        self.now += 601
        with self.assertRaises(AccessDenied):
            self.op.request("status")
        self.assertTrue(self.op.unlock(self.token))
        self.path.write_text(secrets.token_urlsafe(32))
        with self.assertRaises(AccessDenied):
            self.op.request("kill")
        self.path.write_text(self.token)
        self.path.chmod(0o644)
        self.assertFalse(self.op.unlock(self.token))
        self.path.chmod(0o600)
        target = self.path.with_suffix(".real")
        self.path.rename(target)
        self.path.symlink_to(target)
        self.assertFalse(self.op.unlock(self.token))

    def test_private_ipc_shape_and_independent_client_auth(self):
        messages = []

        def callback(data):
            messages.append(data)
            return b'{"ok":true,"result":{"mode":"PASSIVE"}}\n'

        with fake_service(self.sock, callback):
            self.assertTrue(self.op.unlock(self.token))
            self.assertEqual(
                self.op.request("series", metric="snr_db", hours=24),
                {"mode": "PASSIVE"},
            )
            second = Operator(self.path, str(self.sock))
            with self.assertRaises(AccessDenied):
                second.request("kill")
            self.op.lock()
            with self.assertRaises(AccessDenied):
                self.op.request("kill")
        self.assertEqual(messages, [{"op": "series", "args": {"metric": "snr_db", "hours": 24}}])

    def test_invalid_reply_and_unavailable_service(self):
        self.assertTrue(self.op.unlock(self.token))
        with self.assertRaises(ServiceError):
            self.op.request("status")
        with fake_service(self.sock, lambda _: b'{"ok":true}'):
            with self.assertRaises(ServiceError):
                self.op.request("status")

    def test_chart_time_units_and_missing_measurements(self):
        options = chart_options("snr_db", [{"timestamp": 50, "mean": None, "unit": "dB"}])
        series = options["series"][0]
        self.assertEqual(series["data"], [[50000, None]])
        self.assertEqual(series["type"], "scatter")

    def test_rf_overview_uses_persisted_live_and_simulated_attempts_in_its_window(self):
        from mesh_edge.config import Config
        from mesh_edge.service import Platform
        from mesh_edge.storage import connect

        db = connect()
        self.addCleanup(db.close)
        now = 1_000_000
        station = Platform(db, Config(), clock=lambda: now)
        for token, offset, ms, live in (
            ("live", -10, 123, True), ("shadow", -5, 12, False),
            ("expired", -86400, 999, True), ("future", 1, 999, True),
        ):
            db.execute("INSERT INTO delivery_transactions(token,created,state,estimated_ms) VALUES(?,?,'UNKNOWN_DELIVERY',?)", (token, now + offset, ms))
            if live:
                db.execute("INSERT INTO live_help_receipts VALUES(?,?)", (token, offset))
        status = station.status()
        self.assertEqual(status["mode"], "PASSIVE")
        self.assertFalse(status["transport"]["live_tx"])
        rf = status["rf"]
        self.assertEqual((rf["live_responses_24h"], rf["day_estimated_live_ms"]), (1, 123))
        self.assertEqual((rf["simulated_attempts_24h"], rf["estimated_simulated_ms"]), (1, 12))
        self.assertIsNone(rf["actual_edge_tx_ms"])

    def test_revoke_is_scoped_and_available_when_features_are_off(self):
        from mesh_edge.config import Config
        from mesh_edge.service import Platform
        from mesh_edge.storage import connect

        db = connect()
        self.addCleanup(db.close)
        a, b = "a" * 64, "b" * 64
        now = time.time()
        station = Platform(db, Config(users={a: "One", b: "Two"}))
        for key in (a, b):
            station.commands.wywo.register(key, now)
            station.commands.link.enable(key, now)
            station.commands.link.add(key, int(now) // 3600 * 3600, "direct", 0)
        for key, feature in ((a[:6], "wywo"), (a, "unknown"), (1, "linkiq")):
            with self.assertRaises(ValueError):
                station.admin("revoke_feature", {"feature": feature, "public_key": key})
        db.execute("INSERT INTO pending_consent VALUES(?, 'wywo', '1', ?, ?)", (a, now, now + 100))
        def revoke(feature):
            station.admin("revoke_feature", {"feature": feature, "public_key": a})

        revoke("linkiq")
        self.assertEqual(db.execute("SELECT count(*) FROM registrations").fetchone()[0], 2)
        self.assertEqual(db.execute("SELECT count(*) FROM pending_consent").fetchone()[0], 1)
        self.assertIsNone(station.commands.link.consent(a))
        self.assertEqual(station.commands.link.statistics(a)["direct"], 0)
        revoke("wywo")
        self.assertEqual(db.execute("SELECT public_key FROM registrations").fetchall()[0][0], b)
        self.assertEqual(db.execute("SELECT count(*) FROM pending_consent").fetchone()[0], 0)
        self.assertEqual(station.commands.link.statistics(b)["direct"], 1)

    def test_trial_instructions_and_versioned_inference_evidence(self):
        try:
            from nicegui import ui
            from nicegui.testing.user_simulation import user_simulation
        except ImportError:
            self.skipTest("Optional GUI integration test requires station NiceGUI 4.1.0")
        from gui.edge_admin import resources_ui, wywo_ui

        def page():
            wywo_ui(ui, {
                "privacy": {"channels": ["#austin"], "trial_channel": "#testing"},
                "transport": {"help_pilot": {"verified_trial_channel": "#testing"}},
            })
            resources_ui(
                ui, {"interpretation": {"finding_id": "thermal", "last_observed": 123}},
                [{"finding_id": "thermal", "last_observed": 123, "severity": "potential anomaly",
                  "evidence": "Synthetic reading A"}],
            )
            resources_ui(
                ui, {"interpretation": {"finding_id": "older", "last_observed": 124}},
                [{"finding_id": "older", "last_observed": 125, "evidence": "Synthetic reading B"}],
            )

        async def workflow():
            async with user_simulation(root=page) as user:
                await user.open("/")
                user.find("One-post handset trial").click()
                await user.should_see("DM WYWO TEST #testing")
                panels = user.find(kind=ui.expansion, content="Latest interpreted finding").elements
                for panel in panels:
                    panel.open()
                next(iter(user.find(kind=ui.expansion, content="potential anomaly · thermal").elements)).open()
                await user.should_see("Synthetic reading A")
                await user.should_see("The referenced observation is outside the current findings.")
                await user.should_not_see("Synthetic reading B")

        with patch.dict(os.environ, {"PYTEST_CURRENT_TEST": self.id()}):
            asyncio.run(workflow())

    def test_advert_review_uses_one_request_per_confirmation(self):
        try:
            from nicegui import ui
            from nicegui.testing.user_simulation import user_simulation
        except ImportError:
            self.skipTest("Optional GUI integration test requires station NiceGUI 4.1.0")
        from gui.edge_admin import controls_ui

        requests = []

        async def dispatch(op, **args):
            requests.append((op, args))
            return {"decision": "kill switch"}

        async def workflow():
            async with user_simulation(root=lambda: controls_ui(
                ui, {"rf": {"manual_advert_available": True}}, dispatch, None
            )) as user:
                await user.open("/")
                user.find("Review discovery advert").click()
                await user.should_see("zero-hop identity advertisement")
                self.assertEqual(requests, [])
                user.find(kind=ui.button, content="Cancel").click()
                self.assertEqual(requests, [])
                user.find("Review discovery advert").click()
                user.find(kind=ui.button, content="Confirm").click()
                await user.should_see("Advert decision: kill switch")
                self.assertEqual(len(requests), 1)
                self.assertEqual(requests[0][0], "manual_advert")
                self.assertRegex(requests[0][1]["request_id"], r"^[a-f0-9]{32}$")

        with patch.dict(os.environ, {"PYTEST_CURRENT_TEST": self.id()}):
            asyncio.run(workflow())

    def test_station_nicegui_workflow(self):
        try:
            from nicegui import ui
            from nicegui.testing.user_simulation import user_simulation
        except ImportError:
            self.skipTest("Optional GUI integration test requires station NiceGUI 4.1.0")
        from mesh_edge.config import Config
        from mesh_edge.service import Platform
        from mesh_edge.storage import connect

        ops = []
        platform = None

        def callback(req):
            nonlocal platform
            if platform is None:
                platform = Platform(
                    connect(),
                    Config(
                        mode="SHADOW",
                        wywo=True,
                        linkiq=True,
                        channels=["#example"],
                        hold_policy="APPROVED_MENTIONS",
                        community_review="synthetic decision",
                    ),
                )
                link = platform.commands.link
                now = time.time()
                hour = int(now) // 3600 * 3600
                link.enable("a" * 64, now)
                for metric, value in (
                    ("unknown", 0),
                    ("direct", 0),
                    ("snr", -3),
                    ("ack", 1),
                    ("ack", 1),
                    ("ack", 0),
                ):
                    link.add("a" * 64, hour, metric, value)
                platform.diag.ingest(
                    {
                        "timestamp": time.time(),
                        "source": "synthetic",
                        "values": {"cpu_load": 0.5},
                    }
                )
            ops.append(req["op"])
            result = platform.admin(req["op"], req["args"])
            return json.dumps({"ok": True, "result": result}).encode() + b"\n"

        async def workflow():
            async with user_simulation(root=lambda: render("meshdiag")) as user:
                await user.open("/")
                await user.should_see("Operator token")
                await user.should_not_see("Plot series")
                self.assertEqual(ops, [])
                user.find("Operator token").type(self.token)
                user.find("Unlock").click()
                await user.should_see("Plot series")
                user.find("Plot series").click()
                await user.should_see("Export aggregate series")
                user.find("Export aggregate series").click()
                series = (await user.download.next()).json()
                self.assertEqual(series[0]["mean"], 0.5)
                user.find(kind=ui.button, content="LinkIQ").click()
                await user.should_see("Receptions with unknown route")
                bins = next(iter(user.find(kind=ui.table).elements)).rows
                self.assertEqual(
                    [(row["metric"], row["bin"], row["samples"]) for row in bins],
                    [("Direct SNR (dB)", -3, 1)],
                )
                await user.should_see("2 of 3 settled attempts")
                # The label an SNR reference must name is shown, or that none has arrived yet.
                await user.should_see("Receiver profile on the latest request")
                await user.should_see("None reported yet")
                await user.should_not_see("a" * 64)
                user.find(kind=ui.button, content="WYWO").click()
                await user.should_see("A sender can address @[Name] without !hold")
                await user.should_see("#example")
                await user.should_see("!nohold")
                await user.should_see("Shared service delivery outcomes")
                user.find(kind=ui.button, content="Experiments").click()
                await user.should_see("No experiment markers recorded.")
                user.find("Change description").type("Synthetic antenna change")
                user.find("Configuration fingerprint (optional)").type("operator-only")
                user.find("Record marker now").click()
                await user.should_see("Compare windows")
                user.find("Compare windows").click()
                await user.should_see("Export comparison")
                user.find("Export comparison").click()
                comparison = (await user.download.next()).json()
                self.assertEqual(set(comparison), {"metrics", "before_window", "after_window"})
                self.assertNotIn("operator-only", str(comparison))
                user.find(kind=ui.button, content="Privacy and RF controls").click()
                await user.should_see("Save controls")
                user.find("Save controls").click()
                await user.should_see("Save controls")
                for _ in range(20):
                    if ops[-2:] == ["configure", "status"]:
                        break
                    await asyncio.sleep(0.02)
                user.find(kind=ui.button, content="Lock").click()
                await user.should_see("Unlock")
                await user.should_not_see("Save controls")

        # NiceGUI enables its user-simulation test context via this pytest marker.
        with patch.dict(
            os.environ,
            {
                "PYTEST_CURRENT_TEST": self.id(),
                "MESH_EDGE_GUI_TOKEN_FILE": str(self.path),
                "MESH_EDGE_SOCKET": str(self.sock),
            },
        ):
            def close_fixture():
                if platform is not None:
                    platform.worker.shutdown(wait=True)
                    platform.db.close()

            with fake_service(self.sock, callback, close_fixture):
                asyncio.run(workflow())
        self.assertEqual(
            ops,
            [
                "status",
                "series_sources",
                "series",
                "status",
                "status",
                "status",
                "markers",
                "mark",
                "markers",
                "compare",
                "status",
                "configure",
                "status",
            ],
        )
