import json
import socket
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mesh_edge.config import Config
from mesh_edge.service import Platform
from mesh_edge.storage import connect
from mesh_edge.linktest_shadow import ArchiveFeed, station_facts


class WorkerShadowTests(unittest.TestCase):
    key, station = "a1" * 32, "b2" * 32

    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.now = 1800000000
        cfg = Config(mode="SHADOW", users={self.key: "Pilot"}, pilot_companion_key=self.station)
        self.p = Platform(self.db, cfg, lambda: self.now, linktest_settings={})
        self.addCleanup(self.p.worker.shutdown)
        self.s = self.p.linktest

    def event(self, verb="PING"):
        ids = {"public_key": self.key, "packet_id": "c3"*32, "reception_id": "r7", "request_id": "c3"*32}
        return {**ids, "type": "linktest_shadow", "received_at": self.now, "verified": True,
                "text": "LLM " + verb, "recipient_key": self.station, "observation": {
                    **ids, "source": "sx1262_rx", "verified": True, "route": "relayed",
                    "hops": 2, "path_hashes": ["12", "9a"], "snr_db": 0.0}}

    def test_native_callback_allowlist_correlation_opt_in_and_no_radio(self):
        with patch.object(socket, "socket", side_effect=AssertionError("no transport")):
            e = self.event()
            self.s.native({**e, "recipient_key": self.key})
            self.s.native({**e, "reception_id": "other"})
            self.s.native({**e, "type": "dm"})
            self.s.native({**e, "text": "unrelated private text"})
            self.assertFalse(self.s.status()["recent"])
            self.s.native(e)
            self.assertFalse(self.s.store.history(self.key, self.now))
            args = {"operation": "enable", "public_key": self.key}
            with self.assertRaises(ValueError):
                self.p.admin("linktest_history", args)
            self.p.admin("linktest_history", {**args, "participant_consented": True})
            self.s.native(e)
            self.assertEqual(len(self.s.store.history(self.key, self.now)), 1)
            self.s.native(self.event("PATH"))
            self.assertEqual(len(self.s.store.history(self.key, self.now)), 1)
            row = self.p.admin("linktest_status", {})["recent"][0]
            self.assertIn("I heard the last one, 9a, at SNR 0.0 dB: its signal, not yours", row["would_send"])
            self.assertEqual(row["rf_transmissions"], 0)
            self.assertNotIn(self.key, json.dumps(row))
            self.p.admin("linktest_history", {"operation": "delete", "public_key": self.key})
            self.assertFalse(self.s.store.history(self.key, self.now))

    def test_public_consent_is_never_inferred_and_previews_expire(self):
        e = {"timestamp": self.now, "via": "channel", "public_channel": True, "channel": "#bot",
             "sender": "OnAirName", "text": "llm ping", "measurement": {"route": "direct", "hops": 0}}
        batch = {"events": [{**e, "text": "ping"}, {**e, "channel": "#different"},
                            {**e, "public_channel": False}, e]}
        self.s.archive(batch)
        st = self.s.status()
        self.assertEqual(st["decisions"], {"preview": 1})
        self.assertTrue(st["recent"][0]["would_send"].startswith("@[sender] "))
        self.assertNotIn("OnAirName", str(st))
        self.assertFalse(self.db.execute("SELECT * FROM linktest_pings").fetchall())
        self.now += 301
        self.assertFalse(self.s.status()["recent"])

    def test_archive_outage_does_not_enable_companion_or_interrupt_worker(self):
        self.p.admin("configure", {"meshdiag": False})
        with patch("mesh_edge.archive_export.read_linktest", side_effect=OSError) as reader:
            self.p.tick()
            self.assertEqual(self.s.status()["archive_error"], "OSError")
            self.p.set_mode("OFF")
            self.p.tick()
            reader.assert_called_once()
            self.assertIsNone(self.p.pilot)
        self.assertEqual(self.p.admin("linktest_status", {})["rf_transmissions"], 0)

    def test_5m_airtime_and_seven_day_observed_histogram(self):
        minute = int(self.now // 60) * 60
        midnight = int(self.now // 86400) * 86400
        def insert(w, t, metric, source, n, total, weight, hist=None):
            self.db.execute("INSERT INTO diag_buckets VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                            (w, t, metric, source, n, total, weight, None, None, t+1,
                             json.dumps(hist) if hist else None))
        for i in range(1, 6):
            insert(60, minute-60*i, "tx_airtime_pct", "openhop_stats", 3, 1800, 60)
        insert(60, minute-60, "noise_floor_dbm", "openhop_archive", 1, -112, 1)
        for i in range(6*96):
            insert(900, midnight-(i+1)*900, "noise_floor_dbm", "openhop_archive", 5,
                   -610, 5, {"-122": 4, "-110": 1})
        ctx = station_facts(self.db, self.now)
        self.assertNotIn("noise_median_7d_dbm", ctx)
        self.assertEqual(ctx["noise_dbm"], -112)
        self.assertEqual(ctx["tx_airtime_5m"], [30]*5)
        for i in range(6*96, 7*96):
            insert(900, midnight-(i+1)*900, "noise_floor_dbm", "openhop_archive", 1, -115, 1, {"-115": 1})
        self.assertEqual(station_facts(self.db, self.now)["noise_median_7d_dbm"], -122)
        self.db.execute("DELETE FROM diag_buckets WHERE stamp=?", (minute-180,))
        self.assertNotIn("tx_airtime_5m", station_facts(self.db, self.now))

    def test_archive_feed_requires_verified_versions_and_rebases_on_replacement(self):
        from tests.test_linktest_archive import SCHEMA
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "repeater.db"
            def create_database(p, high):
                db = sqlite3.connect(p)
                try:
                    db.executescript(SCHEMA)
                    with db:
                        db.execute("INSERT INTO packets(id,type) VALUES(?,1)", (high,))
                finally:
                    db.close()
            create_database(path, 100)
            feed = ArchiveFeed(path, clock=lambda: self.now)
            with patch("mesh_edge.linktest_shadow.version", return_value="changed"):
                with self.assertRaisesRegex(ValueError, "provenance"):
                    feed.poll()
            with patch("mesh_edge.linktest_shadow.version", side_effect=["1.1.5", "1.1.4"]):
                self.assertEqual(feed.poll()["events"], [])
            self.assertEqual(feed.cursor["packets"], 100)
            create_database(path.with_suffix(".new"), 500)
            path.with_suffix(".new").replace(path)
            self.assertIn("catalog", feed.poll())
            self.assertEqual(feed.cursor["packets"], 500)

if __name__ == "__main__":
    unittest.main()
