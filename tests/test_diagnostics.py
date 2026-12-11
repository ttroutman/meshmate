import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from mesh_edge.diagnostics import Diagnostics
from mesh_edge.telemetry import Collector, normalize_stats

# Aligned synthetic UTC minute, hour and 5-minute boundaries.
START = 1800000000


class DiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.diag = Diagnostics(self.db)

    def ingest(self, sec, values=None, **fields):
        event = {"timestamp": START + sec, "source": "synthetic", "values": values or {}, **fields}
        return self.diag.ingest(event)

    def metric(self, name, sec):
        return self.diag.summary(START + sec)["metrics"][name]

    def test_reset_missing_and_counter_gap(self):
        self.ingest(
            1,
            {"uptime_seconds": 10},
            counters={
                "rx_count": 100,
                "forwarded_count": 99,
                "total_airtime_ms": 100,
                "total_rx_airtime_ms": 40,
            },
        )
        self.assertIsNone(self.metric("rx_packets_per_min", 1)["value"])
        self.ingest(
            21,
            {"uptime_seconds": 30},
            counters={"rx_count": 110, "total_airtime_ms": 700, "total_rx_airtime_ms": 2040},
        )
        self.assertEqual(self.metric("rx_packets_per_min", 21)["value"], 30)
        self.assertEqual(self.metric("rx_airtime_pct", 21)["value"], 10)
        self.assertEqual(self.metric("tx_airtime_pct", 21)["value"], 3)
        self.assertIsNone(self.metric("forwarded_per_min", 21)["value"])
        self.ingest(41, {"uptime_seconds": 2}, counters={"rx_count": 1})
        self.assertEqual(self.metric("counter_resets", 41)["value"], 1)
        self.ingest(201, counters={"rx_count": 300})
        self.assertEqual(self.metric("rx_packets_per_min", 201)["timestamp"], START + 21)
        self.assertIsNone(self.metric("queue_depth", 201)["value"])

    def test_aggregate_privacy_and_semantics(self):
        p = {
            "rssi_dbm": -100,
            "snr_db": -5,
            "route_type": "flood",
            "packet_type": 4,
            "observed_hop_count": 2,
            "is_duplicate": False,
            "payload": "private-body",
            "route_hashes": ["ambiguous-name"],
        }
        self.ingest(2, packets=[p, dict(p, is_duplicate=True, direct_verified=True)])
        self.assertEqual(self.metric("sampled_receptions", 2)["value"], 2)
        self.assertEqual(self.metric("sampled_duplicates", 2)["value"], 1)
        self.assertIsNone(self.metric("direct_snr_db", 2)["value"])
        self.assertIsNone(self.metric("noise_floor_dbm", 2)["value"])
        self.ingest(3, packet=dict(p, observed_hop_count=0, direct_verified=True))
        self.assertEqual(self.metric("direct_snr_db", 3)["value"], -5)
        dump = "\n".join(self.db.iterdump())
        self.assertNotIn("private-body", dump)
        self.assertNotIn("ambiguous-name", dump)
        self.assertEqual(self.diag.summary(START + 3)["diagnostic_rf_transmissions"], 0)

    def test_sparse_baseline_persistent_change_and_hysteresis(self):
        for i in range(65):
            self.ingest(60 * i + 1, {"noise_floor_dbm": -116, "direct_snr_db": 3, "queue_depth": 0})
        self.ingest(65 * 60 + 1, {"noise_floor_dbm": -90, "direct_snr_db": -14})
        self.assertEqual(self.diag.summary(START + 65 * 60 + 1)["findings"], [])
        for i in range(66, 81):
            self.ingest(
                60 * i + 1, {"noise_floor_dbm": -104, "queue_depth": 8, "direct_snr_db": -6}
            )
        findings = {f["metric"]: f for f in self.diag.summary(START + 80 * 60 + 2)["findings"]}
        for metric in ("direct_snr_db", "noise_floor_dbm", "queue_depth"):
            f = findings[metric]
            self.assertEqual(f["severity"], "persistent anomaly")
            self.assertIn("MAD", f["evidence"])
            self.assertEqual(f["source"], "synthetic")
            self.assertGreaterEqual(f["sample_count"], 3)
        for i in range(81, 91):
            self.ingest(60 * i + 1, {"noise_floor_dbm": -116, "queue_depth": 0, "direct_snr_db": 3})
        self.assertEqual(self.diag.summary(START + 90 * 60 + 2)["findings"], [])

    def test_sparse_single_point_and_hardware_fault(self):
        self.ingest(0, {"noise_floor_dbm": -115})
        self.ingest(3600, {"noise_floor_dbm": -95})
        self.assertEqual(self.diag.summary(START + 3600)["status"], "insufficient data")
        self.ingest(3620, {"modem_disconnected": 1, "thermal_throttled": 1})
        self.assertEqual(self.diag.summary(START + 3621)["status"], "confirmed local fault")
        self.ingest(3640, {"modem_disconnected": 0, "thermal_throttled": 0})
        self.assertFalse(self.diag.summary(START + 3640)["findings"])

    def test_experiment_excludes_straddling_bucket_and_separates_sources(self):
        self.ingest(1, {"snr_db": -4})
        self.ingest(2, {"snr_db": -2})
        marker = self.diag.mark("Swapped feedline", "profile A", now=START + 90)
        self.ingest(95, {"snr_db": 80})
        self.ingest(125, {"snr_db": 2})
        compare = self.diag.compare(marker, hours=1, now=START + 4000)
        metric = compare["metrics"]["snr_db"]
        self.assertEqual(metric["before"]["samples"], 2)
        self.assertEqual(metric["after"]["samples"], 1)
        self.assertEqual(metric["change"], 5)
        self.assertLess(metric["before"]["coverage"], 0.1)
        self.assertEqual(compare["marker"]["fingerprint"], "profile A")
        self.diag.purge()
        self.assertTrue(self.diag.markers())
        self.assertIsNone(self.metric("snr_db", 4000)["value"])

    def test_weighted_rollups_histogram_and_retention(self):
        for offset, snr in [(0, -10), (1, -8), (2, -6), (60, 8)]:
            self.ingest(offset, {"snr_db": snr})
        series = self.diag.series("snr_db", 168, now=START + 400)
        self.assertEqual(len(series), 1)
        self.assertEqual(series[0]["mean"], -4)
        self.assertEqual(series[0]["percentiles"]["p50"], -8)
        self.ingest(2 * 86400, {"snr_db": -1})
        self.assertEqual(len(self.diag.series("snr_db", 24, now=START + 2 * 86400)), 1)
        self.assertEqual(len(self.diag.series("snr_db", 168, now=START + 2 * 86400)), 2)
        self.ingest(31 * 86400, {"snr_db": -2})
        self.assertFalse(
            self.db.execute("SELECT 1 FROM diag_buckets WHERE stamp<=?", (START,)).fetchone()
        )

    def test_no_rf_client_in_passive_collector_and_bounded_archive_read(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "archive.sqlite"
            db = sqlite3.connect(path)
            self.addCleanup(db.close)
            db.executescript(
                """CREATE TABLE packets(id INTEGER PRIMARY KEY,timestamp REAL,rssi,snr,
                type,route,is_duplicate,original_path,packet_hash,transmitted,raw_packet,drop_reason);
                CREATE TABLE noise_floor(id INTEGER PRIMARY KEY,timestamp,noise_floor_dbm);
                CREATE TABLE adverts(pubkey,is_repeater,last_seen);
                INSERT INTO packets VALUES(1,1799999999,-102,3,4,1,0,NULL,'123',0,'1100',NULL);
                INSERT INTO packets VALUES(2,1799999999,-104,2,4,1,1,NULL,'123',0,'1100',NULL);
                INSERT INTO adverts VALUES('aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',1,1799999999);
                INSERT INTO adverts VALUES('bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb',1,1700000000);"""
            )
            collector = Collector(path)
            with (
                patch.dict("os.environ", clear=True),
                patch("mesh_edge.telemetry.time.time", return_value=START),
                patch("mesh_edge.telemetry.http.client.HTTPConnection", side_effect=AssertionError),
            ):
                a = collector.sample()
                self.assertEqual(a["values"]["archive_unique_ids_per_min"], 1)
                self.assertEqual(a["values"]["archive_rx_per_min"], 2)
                self.assertEqual(a["values"]["observed_repeaters"], 1)
                self.assertEqual(len(a["packets"]), 0)
                db.executemany(
                    "INSERT INTO packets VALUES(?,?,-100,2,4,1,0,NULL,'x',0,?,NULL)",
                    [(3, START, "1100"), (4, START, "1101"), (5, START, "11")],
                )
                db.commit()
                b = collector.sample()
                self.assertEqual(sum(bool(p.get("direct_verified")) for p in b["packets"]), 1)
                self.assertFalse(collector.sample()["packets"])
                self.assertNotIn("noise_floor_dbm", b["values"])
                self.assertNotIn("aaaaaaaaaa", json.dumps(a))
                self.assertNotIn("1100", json.dumps(b["packets"]))

    def test_whitelist_and_reset_after_failed_stats(self):
        v, c, p = normalize_stats(
            {
                "config": {"private": "secret"},
                "noise_floor_dbm": 0,
                "queue_depth": 0,
                "total_airtime_ms": 99,
                "recent_packets": [
                    {
                        "timestamp": START,
                        "rssi": -113,
                        "snr": -9,
                        "raw_packet": "private",
                        "route": 2,
                        "original_path": [],
                        "type": 4,
                    }
                ],
            }
        )
        self.assertEqual(v, {})
        self.assertEqual(c, {"total_airtime_ms": 99})
        self.assertNotIn("private", json.dumps(p))
        self.assertNotIn("observed_hop_count", p[0])

    def test_native_unavailable_fields_do_not_become_measured_zeros(self):
        values, _, packets = normalize_stats(
            {
                "neighbors": {"untyped": {"last_seen": START}},
                "recent_packets": [
                    {"timestamp": START, "rssi": 0, "snr": 0},
                    {"timestamp": START, "rx_radio_id": "sx1262", "snr": -2},
                    {"timestamp": START, "rssi": -101, "snr": 0},
                ],
            }
        )
        self.assertNotIn("observed_repeaters", values)
        self.assertEqual(len(packets), 2)
        self.assertEqual((packets[0]["rssi_dbm"], packets[0]["snr_db"]), (None, -2))
        self.assertEqual((packets[1]["rssi_dbm"], packets[1]["snr_db"]), (-101, None))

    def test_topology_collision_noninfrastructure_expiry_and_restart(self):
        a, b, person = "ab" * 32, "cd" * 32, "ab00" * 16
        fixture = {
            "approved": {a: "Hill", b: "Ridge"},
            "contacts": [
                {"key": a, "last_seen": START, "repeater": True},
                {"key": b, "last_seen": START, "repeater": True},
                {"key": person, "last_seen": START, "repeater": False},
            ],
            "paths": [
                {"hashes": ["abab", "cd"], "samples": 4},
                {"hashes": ["ab", "ef", "ab00"], "samples": 2},
            ],
        }
        self.ingest(1, topology_input=fixture)
        self.ingest(1, topology_input=fixture)
        top = Diagnostics(self.db).topology(START + 2)
        self.assertEqual(
            top["paths"], [{"hops": ["Hill", "Ridge"], "samples": 4, "source": "synthetic"}]
        )
        self.assertEqual(
            (
                top["resolved_hops"],
                top["ambiguous_hops"],
                top["unresolved_hops"],
                top["withheld_hops"],
            ),
            (8, 2, 2, 2),
        )
        dump = "\n".join(self.db.iterdump())
        self.assertTrue(all(k not in dump for k in (a, b, person)))
        self.assertFalse(self.diag.topology(START + 86400)["paths"])
        self.ingest(86500)
        self.diag.prune(START + 86500)
        self.assertFalse(self.db.execute("SELECT * FROM diag_paths").fetchone())
        self.assertFalse(self.db.execute("SELECT * FROM diag_topology").fetchone())

    def test_archive_topology_matches_inventory_without_signing_provenance(self):
        from mesh_edge.telemetry import archive_topology

        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript(
            """CREATE TABLE adverts(pubkey,is_repeater,last_seen);
        CREATE TABLE packets(timestamp,rssi,type,route,original_path);"""
        )
        keys = ["abcd" * 16, "ef" * 32, "abcc" * 16]
        db.executemany(
            "INSERT INTO adverts VALUES(?,?,?)",
            [(keys[0], 1, START), (keys[1], 1, START), (keys[2], 0, START)],
        )
        db.executemany(
            "INSERT INTO packets VALUES(?,-80,4,1,?)", [(START, '["ABCD","EF"]'), (START, '["AB"]')]
        )
        with patch("mesh_edge.telemetry.approved_infrastructure", return_value={}):
            sample = archive_topology(db, START, START + 60)
            self.assertEqual(sample["ambiguous_hops"], 1)
            self.assertEqual(sample["withheld_hops"], 2)
            self.assertFalse(sample["paths"])
        with patch(
            "mesh_edge.telemetry.approved_infrastructure",
            return_value={keys[0]: "Tower 1", keys[1]: "Tower 2"},
        ):
            sample = archive_topology(db, START, START + 60)
            self.assertEqual(sample["paths"], [{"hops": ["Tower 1", "Tower 2"], "samples": 1}])
            self.assertNotIn("ABCD", json.dumps(sample))
        self.ingest(60, topology=sample)
        self.diag.purge()
        self.assertIsNone(self.diag.topology(START + 61)["last_sample"])

    def test_systemd_fault_is_explicit(self):
        self.ingest(1, {"repeater_restarts": 1}, source="systemd")
        self.assertFalse(self.diag.summary(START + 2)["findings"])
        self.ingest(5, {"repeater_failed": 1}, source="systemd")
        self.assertEqual(self.diag.summary(START + 6)["status"], "confirmed local fault")
        self.ingest(7, {"repeater_failed": 0}, source="systemd")
        self.assertFalse(self.diag.summary(START + 8)["findings"])

    def test_sustained_rx_queue_change_does_not_become_normal(self):
        for minute in range(160):
            self.ingest(minute * 60 + 1, {"router_queue_depth": 0 if minute < 65 else 9})
        f = self.diag.summary(START + 159 * 60 + 1)["findings"][0]
        self.assertEqual(
            (f["severity"], f["baseline"], f["current_measurement"]), ("persistent anomaly", 0, 9)
        )
        self.assertIsNone(f["reference_windows"]["24h"]["median"])
        self.assertEqual(f["reference_windows"]["15m"]["median"], 9)
        for minute in range(160, 171):
            self.ingest(minute * 60 + 1, {"router_queue_depth": 0})
        self.assertFalse(self.diag.summary(START + 170 * 60 + 1)["findings"])

    def test_reference_windows_use_one_source_closed_buckets_and_coverage(self):
        for index in range(672):
            stamp = START - (index + 1) * 900
            for source, v in (("replay", -10), ("synthetic", 80)):
                self.db.execute(
                    "INSERT INTO diag_buckets VALUES(900,?,'snr_db',?,1,?,1,?,?,?,NULL)",
                    (stamp, source, v, v, v, stamp),
                )
        self.db.commit()
        refs = self.diag._references("snr_db", "replay", START + 300)
        self.assertEqual((refs["7d"]["median"], refs["7d"]["samples"]), (-10, 672))
        self.assertEqual((refs["24h"]["median"], refs["24h"]["samples"]), (-10, 96))
        self.assertIsNone(refs["15m"]["median"])

    def test_restart_increase_requires_recent_distinct_readings(self):
        self.ingest(1, {"repeater_restarts": 2}, source="systemd")
        self.ingest(61, {"repeater_restarts": 3}, source="systemd")
        self.ingest(62, {"repeater_failed": 1}, source="systemd")
        self.ingest(121, {"repeater_restarts": 4}, source="systemd")
        s = self.diag.summary(START + 121)
        self.assertEqual(s["status"], "confirmed local fault")
        self.assertEqual(s["findings"][1]["metric"], "repeater_restarts")
        self.ingest(122, {"repeater_failed": 0, "repeater_restarts": 0}, source="systemd")
        self.ingest(1000, {"repeater_restarts": 4}, source="systemd")
        self.assertFalse(self.diag.summary(START + 1000)["findings"])

    def test_host_baseline_cannot_label_mesh_activity_normal(self):
        from mesh_edge.diagnostics import mesh_report

        for minute in range(70):
            self.ingest(minute * 60 + 1, {"mem_available_mib": 500})
        self.ingest(70 * 60 + 1, {"archive_rx_per_min": 3})
        summary = self.diag.summary(START + 70 * 60 + 2)
        self.assertEqual(summary["status"], "normal observations")
        self.assertEqual(summary["mesh_report_status"], "insufficient data")
        self.assertIn("Still learning what is normal here", mesh_report(summary))
        self.assertIn("last minute: 3.0 packets/min heard", mesh_report(summary))

    def test_mesh_reply_names_the_span_its_figures_cover(self):
        from mesh_edge.diagnostics import mesh_report

        def summary(rx_minutes, tx_minutes):
            return {"status": "normal observations",
                    "mesh_recent": {"rx_packets_per_min": {"value": 3.2, "minutes": rx_minutes, "age_seconds": 20},
                                    "tx_airtime_pct": {"value": 2.4, "minutes": tx_minutes, "age_seconds": 20}},
                    "metrics": {"rx_packets_per_min": {"value": 9.0, "age_seconds": 20},
                                "tx_airtime_pct": {"value": 7.0, "age_seconds": 20}}}

        full = ("Mesh here, last 10 min: 3.2 packets/min heard, this station transmitting 2.4% of the time. "
                "Normal for this site.")
        self.assertEqual(mesh_report(summary(10, 10)), full)
        # The newest minute is often still being counted when someone asks.
        self.assertEqual(mesh_report(summary(9, 10)), full)
        self.assertEqual(mesh_report(summary(3, 3)), full.replace("last 10 min", "3 of last 10 min"))
        # Figures that cover different spans are not put under one label. Both are then the latest minute.
        latest = ("Mesh here, last minute: 9.0 packets/min heard, this station transmitting 7.0% of the time. "
                  "Normal for this site.")
        for rx_minutes, tx_minutes in ((10, 2), (2, 10), (10, 7), (2, 2)):
            self.assertEqual(mesh_report(summary(rx_minutes, tx_minutes)), latest, (rx_minutes, tx_minutes))
        # One figure alone keeps its own span.
        alone = summary(5, 5)
        del alone["mesh_recent"]["tx_airtime_pct"], alone["metrics"]["tx_airtime_pct"]
        self.assertEqual(mesh_report(alone), "Mesh here, 5 of last 10 min: 3.2 packets/min heard. Normal for this site.")
        for rx_minutes in range(1, 11):
            for tx_minutes in range(1, 11):
                self.assertLessEqual(len(mesh_report(summary(rx_minutes, tx_minutes)).encode()), 120)

    def test_mesh_reply_averages_the_last_ten_minutes(self):
        from mesh_edge.diagnostics import MESH_UNAVAILABLE, mesh_report

        # Nine quiet minutes and one burst. The latest minute alone would mislead.
        for minute, rate in enumerate((2, 2, 2, 2, 2, 2, 2, 2, 2, 22)):
            self.ingest(minute * 60 + 1, {"archive_rx_per_min": rate})
        summary = self.diag.summary(START + 9 * 60 + 5)
        self.assertEqual(summary["metrics"]["archive_rx_per_min"]["value"], 22)
        self.assertEqual(summary["mesh_recent"]["archive_rx_per_min"]["minutes"], 10)
        text = mesh_report(summary)
        self.assertIn("Mesh here, last 10 min: 4.0 packets/min heard.", text)
        self.assertLessEqual(len(text.encode()), 120)
        # Older minutes drop out of the window, and stale data is not presented as current.
        for minute, rate in ((21, 6), (22, 6), (23, 9)):
            self.ingest(minute * 60 + 1, {"archive_rx_per_min": rate})
        # Three measured minutes are not called ten.
        self.assertIn("Mesh here, 3 of last 10 min: 7.0 packets/min heard",
                      mesh_report(self.diag.summary(START + 23 * 60 + 5)))
        # With fewer than three measured minutes in the window, only the latest minute is quoted.
        self.ingest(40 * 60 + 1, {"archive_rx_per_min": 5})
        self.assertIn("last minute: 5.0 packets/min heard", mesh_report(self.diag.summary(START + 40 * 60 + 5)))
        self.assertEqual(mesh_report(self.diag.summary(START + 50 * 60)), MESH_UNAVAILABLE)

    def test_experiment_ack_window_counts_only_settled_known_live_transmissions(self):
        self.db.executescript(
            """
        CREATE TABLE delivery_transactions(token TEXT PRIMARY KEY,created,state);
        CREATE TABLE live_help_receipts(token TEXT PRIMARY KEY);
        CREATE TABLE live_verified_handoffs(token TEXT PRIMARY KEY);
        """
        )
        marker = self.diag.mark("feedline", now=START)
        for i, (second, live, handoff, state) in enumerate(
            [
                (-30, 1, 0, "ACKNOWLEDGED"),
                (-15, 1, 1, "UNKNOWN_DELIVERY"),
                (-10, 0, 0, "ACKNOWLEDGED"),
                (-5, 1, 0, "UNKNOWN_DELIVERY"),
                (12, 1, 1, "IN_FLIGHT"),
                (15, 1, 1, "ACKNOWLEDGED"),
            ]
        ):
            self.db.execute(
                "INSERT INTO delivery_transactions VALUES(?,?,?)", (str(i), START + second, state)
            )
            if live:
                self.db.execute("INSERT INTO live_help_receipts VALUES(?)", (str(i),))
            if handoff:
                self.db.execute("INSERT INTO live_verified_handoffs VALUES(?)", (str(i),))
        metric = self.diag.compare(marker, now=START + 3600)["metrics"]["settled_service_ack_pct"]
        self.assertEqual((metric["before"]["samples"], metric["before"]["acknowledged"]), (2, 1))
        self.assertEqual((metric["after"]["mean"], metric["change"]), (100, 50))
        self.assertNotIn(
            "settled_service_ack_pct", self.diag.compare(marker, now=START + 2 * 86400)["metrics"]
        )

    def test_weighted_local_transmit_receive_balance(self):
        for i, (rx, tx) in enumerate(((0, 0), (2, 2), (100, 20), (100, 21))):
            self.ingest(1 + i * 10, counters={"rx_count": rx, "sent_count": tx})
        metric = self.metric("tx_per_100_rx", 31)
        self.assertEqual(metric["samples"], 3)
        self.assertAlmostEqual(metric["value"], 21)
        hourly = self.diag.hour_activity(START + 60)["observations"]
        self.assertEqual([row["packets"] for row in hourly], [100, 21])
        self.assertTrue(all(row["coverage"] == 30 / 3600 for row in hourly))

    def test_clock_reanchor_keeps_first_corrected_sample(self):
        self.ingest(6, {"snr_db": -4}, counters={"rx_count": 10})
        self.ingest(30, {"snr_db": -12}, counters={"rx_count": 18})
        self.ingest(5, {"snr_db": 0}, counters={"rx_count": 3})
        self.assertEqual(self.metric("snr_db", 5)["samples"], 1)
        self.assertIsNone(self.metric("rx_packets_per_min", 5)["value"])
        self.ingest(25, counters={"rx_count": 7})
        self.assertEqual(self.metric("rx_packets_per_min", 25)["value"], 12)

    def test_archive_missing_flags_empty_hash_optional_tables_and_repeated_epoch(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "archive.db"
            with closing(sqlite3.connect(path)) as db:
                db.executescript(
                    """CREATE TABLE packets(id INTEGER PRIMARY KEY,timestamp REAL,rssi,snr,
                    type,route,is_duplicate,original_path,packet_hash,transmitted,raw_packet,drop_reason);
                    INSERT INTO packets VALUES(1,1799999999,-100,2,4,1,0,NULL,'123',1,'',NULL);
                    INSERT INTO packets VALUES(2,1799999998,-103,1,4,1,NULL,'["AB"]',' ',NULL,'',NULL);
                """
                )
            for offset in (0, 20):
                result = {"timestamp": START + offset, "values": {}, "sources": {}}
                Collector(path).archive_sample(result)
                self.diag.ingest(result)
                for missing in (
                    "archive_unique_ids_per_min",
                    "archive_duplicate_rx_per_min",
                    "archive_forwarded_per_min",
                    "observed_repeaters",
                    "noise_floor_dbm",
                ):
                    self.assertNotIn(missing, result["values"])
                self.assertEqual(result["values"]["archive_rx_per_min"], 2)
            self.assertEqual(self.metric("archive_rx_per_min", 20)["samples"], 1)

    def test_voltage_anomaly_uses_measured_rail_and_sustained_relative_change(self):
        for minute in range(81):
            self.ingest(minute * 60 + 1, {"voltage_v": 5.1 if minute < 65 else 4.6})
        f = self.diag.summary(START + 80 * 60 + 2)["findings"][0]
        self.assertEqual((f["metric"], f["severity"]), ("voltage_v", "persistent anomaly"))
        self.assertAlmostEqual(f["threshold"], 0.408)

    def test_forward_latency_positive_intervals_weighting_resets_and_gaps(self):
        def submit(t, epoch, count, micros, public=False):
            stats = {
                "forward_latency_count": count,
                "forward_latency_sum_us": micros,
                "forward_latency_histogram": {"epoch": epoch, "count": count, "sum_us": micros},
            }
            _, counters, _ = normalize_stats(stats, pilot=not public)
            if public:
                self.assertFalse(counters)
            self.ingest(t, counters=counters, counter_source="openhop_stats")

        submit(1, 10**18, 100, 1000000, public=True)
        submit(2, 10**18, 100, 1000000)
        submit(12, 10**18, 100, 1000000)
        self.assertIsNone(self.metric("forward_latency_ms", 12)["value"])
        submit(22, 10**18, 103, 1030000)
        submit(32, 10**18, 104, 1060000)
        s = self.metric("forward_latency_ms", 32)
        self.assertEqual((s["value"], s["samples"]), (15, 4))
        submit(42, 10**18 + 1, 108, 2060000)
        submit(162, 10**18 + 1, 109, 2090000)
        self.assertEqual(self.metric("forward_latency_ms", 162)["timestamp"], START + 32)
        self.assertIsNone(self.metric("rx_airtime_pct", 162)["value"])

    def test_tx_only_interval_has_no_finite_ratio(self):
        for t in (1, 31):
            self.ingest(t, counters={"rx_count": 5, "sent_count": t})
        point = self.diag.series("tx_per_100_rx", now=START + 31)[0]
        self.assertTrue(all(point[key] is None for key in ("mean", "min", "max")))
        json.dumps(point, allow_nan=False)
        self.ingest(41, counters={"rx_count": 15, "sent_count": 31})
        point = self.diag.series("tx_per_100_rx", now=START + 41)[0]
        self.assertEqual((point["mean"], point["min"], point["max"]), (300, None, None))

    def test_archive_export_rejects_malformed_snapshots_without_crashing(self):
        import io
        from unittest.mock import Mock
        from mesh_edge import archive_export

        for payload in (
            b"[]",
            b'{"source":"openhop_archive","timestamp":1}',
            b'{"source":"openhop_archive","timestamp":1,"values":{},"sources":{},"packets":[0]}',
        ):
            with patch.object(archive_export.socket, "socket") as client:
                conn = client.return_value.__enter__.return_value
                conn.makefile.return_value = io.BytesIO(payload)
                with self.assertRaises(ValueError):
                    archive_export.read_snapshot("/tmp/synthetic")
        conn = Mock()
        conn.makefile.return_value = io.BytesIO(b"sample\n")
        collector = Mock()
        collector.archive_sample.side_effect = TypeError("malformed upstream telemetry")
        with (
            patch("mesh_edge.service.peer_uid", return_value=123),
            patch.object(archive_export.pwd, "getpwnam", return_value=Mock(pw_uid=123)),
        ):
            archive_export.respond(conn, collector)
        conn.sendall.assert_called_once_with(b"{}\n")
