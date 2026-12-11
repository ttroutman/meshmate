"""Isolated GUI and daemon. Populated SQLite contains only synthetic aggregate data."""

import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path

from gui.edge_admin import MAX_REPLY, Operator, ServiceError
from mesh_edge.config import Config
from mesh_edge.diagnostics import SOURCES
from mesh_edge.service import Platform
from mesh_edge.storage import connect

ROOT = Path(__file__).resolve().parents[1]


def seed(path):
    db = connect(path)
    platform = Platform(db, Config())
    now = int(time.time())
    platform.commands.link.enable("f" * 64, now)
    platform.commands.link.add("f" * 64, now // 3600 * 3600, "direct", 0)
    for offset, count in [(-120, 100), (-60, 107)]:
        platform.diag.ingest({"timestamp": now + offset, "source": "openhop_stats",
                              "counters": {"rx_count": count}, "values": {}})
    platform.diag.ingest(
        {
            "source": "synthetic",
            "timestamp": now,
            "topology_input": {
                "approved": {"ab" * 32: "Hill", "cd" * 32: "Ridge"},
                "contacts": [
                    {"key": "ab" * 32, "repeater": True, "last_seen": now},
                    {"key": "cd" * 32, "repeater": True, "last_seen": now},
                    {"key": "ab00" * 16, "repeater": False, "last_seen": now},
                ],
                "paths": [
                    {"hashes": ["abab", "cd"], "samples": 4},
                    {"hashes": ["ab", "ef", "ab00"], "samples": 1},
                ],
            },
        }
    )
    hist = json.dumps({"-3.5": 2, "4.5": 5, "7.5": 3})
    with db:
        for width, count in [(60, 1441), (3600, 721)]:
            last = now // width * width
            rows = (
                (
                    width,
                    last - i * width,
                    "snr_db",
                    source,
                    10,
                    38.0,
                    10.0,
                    -3.5,
                    7.5,
                    last - i * width,
                    hist,
                )
                for source in sorted(SOURCES)
                for i in range(count)
            )
            db.executemany("INSERT INTO diag_buckets VALUES(?,?,?,?,?,?,?,?,?,?,?)", rows)
        for index in range(128):
            name = f"synthetic-{index}"
            detail = {
                "finding_id": name,
                "severity": "potential anomaly",
                "source": "synthetic",
                "metric": "snr_db",
                "first_observed": now - 300,
                "last_observed": now,
                "evidence": "Median SNR changed across comparable local observations.",
                "baseline": -1.5,
                "current_measurement": -5.0,
                "sample_count": 145,
                "confidence": "limited",
                "data_coverage": 0.8,
                "possible_causes": ["RF interference or a change in local activity."],
                "suggested_operator_checks": [
                    "Compare populations and inspect antenna connections."
                ],
            }
            db.execute(
                "INSERT INTO diag_findings VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    name,
                    "snr_db",
                    "synthetic",
                    now - 300,
                    now,
                    now,
                    "potential anomaly",
                    1,
                    0,
                    json.dumps(detail),
                ),
            )
    db.close()


@contextmanager
def process(args, env, cwd):
    with tempfile.TemporaryFile() as logs:
        proc = subprocess.Popen([sys.executable, *args], env=env, cwd=cwd, stdout=logs, stderr=logs)
        try:
            yield proc
        finally:
            proc.terminate()
            try:
                proc.wait(3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            if proc.returncode not in (0, -15):
                logs.seek(0)
                raise RuntimeError(logs.read()[-2000:].decode(errors="replace"))


class DaemonTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = tempfile.TemporaryDirectory(dir="/tmp")
        cls.addClassCleanup(directory.cleanup)
        cls.folder = Path(directory.name)
        cls.sock = str(cls.folder / "admin.sock")
        token_path = cls.folder / "credential"
        token_path.touch(mode=0o600)
        cls.token = secrets.token_urlsafe(32)
        token_path.write_text(cls.token)
        cls.operator = Operator(token_path, cls.sock)
        assert cls.operator.unlock(cls.token)
        policy = cls.folder / "config.json"
        policy.write_text('{"mode":"PASSIVE","meshdiag":false}')
        database = cls.folder / "edge.sqlite"
        seed(database)
        cls.env = dict(
            os.environ,
            MESH_EDGE_GUI_TOKEN_FILE=str(token_path),
            MESH_EDGE_SOCKET=cls.sock,
            PYTHONPATH=str(ROOT),
            PYTHONDONTWRITEBYTECODE="1",
        )
        cls.env.pop("PYTEST_CURRENT_TEST", None)
        cls.enterClassContext(
            process(
                [
                    "-m",
                    "mesh_edge",
                    "serve",
                    "--config",
                    str(policy),
                    "--database",
                    str(database),
                    "--socket",
                    cls.sock,
                ],
                cls.env,
                cls.folder,
            )
        )
        for _ in range(100):
            if Path(cls.sock).is_socket():
                break
            time.sleep(0.03)
        if not Path(cls.sock).is_socket():
            raise AssertionError("Isolated daemon did not start.")

    def test_complete_source_windows_and_bounded_frames(self):
        status = self.operator.request("status")
        self.assertEqual(len(status["diagnostics"]["findings"]), 128)
        sizes = {"status": len(json.dumps({"ok": True, "result": status}).encode()) + 1}
        for hours, rows in [(24, 1441), (720, 721)]:
            sources = self.operator.request("series_sources", metric="snr_db", hours=hours)
            self.assertEqual(set(sources["sources"]), SOURCES)
            self.assertGreaterEqual(sources["end"] - sources["start"], hours * 3600)
            with self.assertRaises(ServiceError):
                self.operator.request("series", metric="snr_db", hours=hours)
            largest = 0
            for source in sources["sources"]:
                points = self.operator.request(
                    "series", metric="snr_db", hours=hours, source=source
                )
                self.assertIn(len(points), [rows, rows - 1])
                self.assertEqual({p["source"] for p in points}, {source})
                size = len(json.dumps({"ok": True, "result": points}).encode()) + 1
                largest = max(largest, size)
            sizes[f"{hours}h"] = largest
        self.assertLess(max(sizes.values()), MAX_REPLY)
        with self.assertRaises(ServiceError):
            self.operator.request("configure", mode="PILOT")
        if os.environ.get("MESH_EDGE_REPORT_FRAME_SIZES"):
            print("Measured JSON line sizes (bytes)", sizes)

    def test_chromium_login_chart_export_and_kill(self):
        try:
            import nicegui  # noqa: F401
            from playwright.sync_api import expect, sync_playwright
        except ImportError:
            self.skipTest("Browser smoke requires NiceGUI 4.1 and Playwright")
        chrome = os.getenv("MESH_EDGE_TEST_CHROMIUM")
        if not chrome:
            self.skipTest("Set MESH_EDGE_TEST_CHROMIUM to a local Chromium executable")
        with socket.socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            port = reserved.getsockname()[1]
        server = self.folder / "serve_gui.py"
        server.write_text(
            """from gui.edge_admin import render
from nicegui import ui
@ui.page('/edge/{section}')
def page(section: str):
    render(section)
ui.run(host='127.0.0.1', port=PORT, show=False, reload=False)
""".replace("port=PORT", f"port={port}")
        )
        with process([str(server)], self.env, self.folder), sync_playwright() as pw:
            for _ in range(200):
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                        break
                except OSError:
                    time.sleep(0.05)
            browser = pw.chromium.launch(executable_path=chrome, headless=True)
            try:
                page = browser.new_page()
                # All GUI assets are local. Disable external sites, including tile services.
                page.route(
                    "**/*",
                    lambda route: (
                        route.continue_()
                        if route.request.url.startswith(f"http://127.0.0.1:{port}/")
                        else route.abort()
                    ),
                )
                page.goto(f"http://127.0.0.1:{port}/edge/meshdiag")
                expect(page.get_by_label("Operator token")).to_be_visible()
                expect(page.get_by_text("synthetic-1", exact=True)).to_have_count(0)
                page.get_by_label("Operator token").fill(self.token)
                page.get_by_role("button", name="Unlock").click()
                expect(page.get_by_role("button", name="Plot series")).to_be_visible()
                expect(page.get_by_role("link", name="Open the existing MeshCore station map")
                       ).to_have_attribute("href", "/?panel=map")
                traffic = page.get_by_role("row").filter(has_text="counter intervals ending in window")
                expect(traffic).to_contain_text("RX")
                expect(traffic.get_by_role("cell", name="7", exact=True)).to_be_visible()
                row = page.get_by_role("row").filter(has_text="Hill · Ridge")
                expect(row).to_contain_text("synthetic")
                expect(row.get_by_role("cell", name="4", exact=True)).to_be_visible()
                for text in (
                    "Resolved hops: 8",
                    "Ambiguous hops: 1",
                    "Unresolved hops: 1",
                    "Withheld hops: 1",
                ):
                    expect(page.get_by_text(text, exact=True)).to_be_visible()
                page.get_by_label("Metric", exact=True).click()
                page.get_by_role("option", name="Snr db", exact=True).click()
                for label, hours, n in [("24 hours", 24, 1441), ("30 days", 720, 721)]:
                    page.get_by_label("Window", exact=True).click()
                    page.get_by_role("option", name=label, exact=True).click()
                    page.get_by_role("button", name="Plot series").click()
                    expect(page.get_by_text(f"samples · {hours} h ·", exact=False)).to_be_visible()
                    with page.expect_download() as download:
                        page.get_by_role("button", name="Export aggregate series").click()
                    self.assertIn(len(json.loads(download.value.path().read_bytes())), [n, n - 1])
                page.get_by_role("button", name="AI and resources", exact=True).click()
                expect(page.get_by_text("Model HTTP health check", exact=True)).to_be_visible()
                expect(page.get_by_text("Missing guard measurements", exact=True)).to_be_visible()
                page.get_by_role("button", name="LinkIQ", exact=True).click()
                page.get_by_text("How to read a LINK reply", exact=True).click()
                expect(page.get_by_text("RSSI and SNR describe the last transmitter", exact=False)).to_be_visible()
                expect(page.get_by_text("f" * 64)).to_have_count(0)
                page.get_by_role("button", name="Privacy and RF controls", exact=True).click()
                expect(page.get_by_role("button", name="Review discovery advert")).to_have_count(0)
                page.get_by_text("LinkIQ", exact=True).last.click()
                page.get_by_label("Station replies per rolling 24 hours").fill("5")
                page.get_by_label("Station replies per rolling 24 hours").press("Tab")
                page.get_by_role("button", name="Save controls").click()
                for _ in range(100):
                    status = self.operator.request("status")
                    if status["features"]["linkiq"]:
                        break
                    time.sleep(0.02)
                self.assertTrue(status["features"]["linkiq"])
                self.assertEqual(status["mode"], "PASSIVE")
                self.assertIs(status["transport"]["live_tx"], False)
                self.assertEqual(status["rf"]["max_global_24h"], 5)
                page.get_by_text("Revoke consent or delete user data", exact=True).click()
                page.get_by_label("Full public key").fill("f" * 64)
                page.get_by_label("Data to delete").click()
                page.get_by_role("option", name="Only LinkIQ consent and link history").click()
                page.get_by_role("button", name="Review deletion").click()
                expect(page.get_by_text("Permanently delete data for key", exact=False)).to_be_visible()
                self.assertEqual(self.operator.request("status")["linkiq"]["link_opt_ins"], 1)
                page.get_by_role("button", name="Confirm", exact=True).click()
                expect(page.get_by_text("Completed.", exact=True)).to_be_visible()
                self.assertEqual(self.operator.request("status")["linkiq"]["link_opt_ins"], 0)
                page.get_by_label("Operating mode").click()
                page.get_by_role("option", name="SHADOW", exact=True).click()
                page.get_by_role("button", name="Review mode change").click()
                expect(page.get_by_text("Change edge service mode to SHADOW?")).to_be_visible()
                self.assertEqual(self.operator.request("status")["mode"], "PASSIVE")
                page.get_by_role("button", name="Confirm", exact=True).click()
                expect(page.get_by_text("Change edge service mode to SHADOW?")).to_have_count(0)
                self.assertEqual(self.operator.request("status")["mode"], "SHADOW")
                page.get_by_role("button", name="Stop edge transmissions").click()
                page.get_by_role("button", name="Lock", exact=True).click()
                expect(page.get_by_label("Operator token")).to_be_visible()
                self.assertTrue(self.operator.request("status")["rf"]["tx_killed"])
            finally:
                browser.close()
