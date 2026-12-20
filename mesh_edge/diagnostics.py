"""Payload-free, local station diagnostics. Only accepts known numeric measurements."""

import json
import math
import statistics
import time
from collections import Counter
from dataclasses import dataclass, field

from .telemetry import LABEL, number, resolve_paths

# Unit, derivation and resolution for distribution bins (zero disables histograms).
METRICS = {
    "cpu_load": ("load (1 min)", "measured", 0),
    "cpu_temp_c": ("°C", "measured", 0),
    "mem_available_mib": ("MiB", "measured", 0),
    "swap_used_mib": ("MiB", "measured", 0),
    "memory_psi_some_pct": ("%", "measured", 0),
    "disk_free_mib": ("MiB", "measured", 0),
    "cpu_cooling_state": ("kernel state", "measured", 0),
    "voltage_v": ("V", "measured", 0),
    "current_a": ("A", "measured", 0),
    "power_w": ("W", "measured", 0),
    "thermal_throttled": ("flag", "measured", 0),
    "repeater_restarts": ("service restarts", "counter total", 0),
    "repeater_failed": ("flag", "measured", 0),
    "radio_ok": ("flag", "measured", 0),
    "modem_disconnected": ("flag", "measured", 0),
    "noise_floor_dbm": ("dBm", "measured", 1),
    "cached_noise_floor_dbm": ("dBm", "cached API read; sensor timestamp unavailable", 0),
    "rssi_dbm": ("dBm", "measured", 1),
    "snr_db": ("dB", "measured", 0.5),
    "direct_snr_db": ("dB", "measured", 0.5),
    "direct_rssi_dbm": ("dBm", "measured", 1),
    "observed_hop_count": ("hops", "decoded", 1),
    "observed_repeaters": ("identities / 24 h", "observed", 0),
    "direct_companions": ("companion identities heard directly / 24 h", "observed", 0),
    "uptime_seconds": ("s", "measured", 0),
    "queue_depth": ("packets", "measured", 0),
    "router_queue_depth": ("packets in local RX router queue", "measured", 0),
    "queue_delay_ms": ("ms", "measured", 0),
    "forward_latency_ms": ("ms per successful forward", "measured counter delta", 0),
    "archive_rows_skipped": ("rows", "counted", 0),
    "counter_resets": ("events", "inferred", 0),
    "archive_top_path_share_pct": ("%", "archive share", 0),
    "tx_airtime_pct": ("%", "estimated", 0),
    "rx_airtime_pct": ("%", "estimated", 0),
    "tx_per_100_rx": ("local TX per 100 local RX", "counter ratio", 0),
}
RATES = {
    "rx_count": "rx_packets_per_min",
    "forwarded_count": "forwarded_per_min",
    "dropped_count": "suppressed_per_min",
    "recv_flood_count": "flood_rx_per_min",
    "recv_direct_count": "directed_rx_per_min",
    "crc_error_count": "crc_errors_per_min",
    "duplicate_count": "duplicate_rx_per_min",
    "sent_count": "tx_packets_per_min",
}
for metric_name in (
    "archive_rx_per_min",
    "archive_duplicate_rx_per_min",
    "archive_forwarded_per_min",
    "archive_unique_ids_per_min",
    "archive_policy_suppressed_per_min",
    "archive_loop_suppressed_per_min",
    "archive_not_for_us_per_min",
    "archive_hop_limit_per_min",
    "archive_path_variants_per_min",
):
    METRICS[metric_name] = ("records/min", "archive count/min", 0)
for metric_name in RATES.values():
    METRICS[metric_name] = ("packets/min", "counter delta", 0)
for category in [
    "sampled_receptions",
    "sampled_duplicates",
    "sampled_nonduplicates",
    "sampled_route_flood",
    "sampled_route_directed",
    "sampled_route_unknown",
    *(f"sampled_type_{i}" for i in range(16)),
]:
    METRICS[category] = ("observations", "counted", 0)

SOURCES = {"systemd", "host", "openhop_stats", "openhop_archive", "replay", "synthetic", "gui"}
RETENTION = {60: 86400, 900: 7 * 86400, 3600: 30 * 86400}
# Direction, minimum practical deviation, checks and qualified alternative causes.
RULES = {
    "noise_floor_dbm": (
        1,
        4,
        "Compare local noise readings at similar times of day.",
        "A change in local interference or the receiver environment.",
    ),
    "direct_snr_db": (
        -1,
        4,
        "Inspect antenna and feedline; compare a fixed reference signal.",
        "Propagation, feedline loss or a change in observed transmitters.",
    ),
    "archive_rx_per_min": (
        1,
        5,
        "Compare local archive counts with duplicate reception rates.",
        "A traffic burst or a change in archive coverage.",
    ),
    "rx_packets_per_min": (
        1,
        5,
        "Compare the aggregate traffic and duplicate distributions.",
        "A traffic burst or change in observation coverage.",
    ),
    "duplicate_rx_per_min": (
        1,
        4,
        "Compare duplicate trends with the flood reception rate.",
        "More relay copies or a change in the traffic mix.",
    ),
    "archive_duplicate_rx_per_min": (
        1,
        4,
        "Compare duplicate records with total receptions in the same archive.",
        "More relay copies or a change in the logged traffic mix.",
    ),
    "router_queue_depth": (
        1,
        3,
        "Inspect the local RX router queue and host load.",
        "An arrival burst or slower local RX event processing.",
    ),
    "queue_depth": (
        1,
        3,
        "Inspect the local queue and forwarding service.",
        "A traffic burst or slower packet processing.",
    ),
    "observed_repeaters": (
        -1,
        3,
        "Compare advertisement sampling windows.",
        "Observation timing or a change in local connectivity.",
    ),
    "memory_psi_some_pct": (
        1,
        2,
        "Check active processes, available memory and swap.",
        "Concurrent workloads or a change in memory demand.",
    ),
    "mem_available_mib": (
        -1,
        64,
        "Check application RSS and swap.",
        "Concurrent workloads or changes in the filesystem cache.",
    ),
    "voltage_v": (
        -1,
        None,
        "Check the measured supply rail against a meter and its specified operating range.",
        "A change in supply loading, wiring losses or the sensor reading.",
    ),
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS diag_buckets (
    width INTEGER, stamp INTEGER, metric TEXT, source TEXT, n INTEGER, total REAL,
    weight REAL, low REAL, high REAL, latest REAL, hist TEXT,
    PRIMARY KEY(width,stamp,metric,source)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS diag_series ON diag_buckets(metric,width,stamp);
CREATE TABLE IF NOT EXISTS diag_counter_state (source TEXT PRIMARY KEY,stamp REAL,counters TEXT,uptime REAL);
CREATE TABLE IF NOT EXISTS diag_state (name TEXT PRIMARY KEY,value TEXT);
CREATE TABLE IF NOT EXISTS diag_findings (id TEXT PRIMARY KEY,metric TEXT,source TEXT,
    first_ts INTEGER,last_ts INTEGER,updated INTEGER,state TEXT,streak INTEGER,recovery INTEGER,detail TEXT);
CREATE TABLE IF NOT EXISTS diag_topology (
    stamp INTEGER,source TEXT,resolved INTEGER,ambiguous INTEGER,unresolved INTEGER,withheld INTEGER,
    PRIMARY KEY(stamp,source)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS diag_paths (stamp INTEGER,source TEXT,hops TEXT,n INTEGER,
    PRIMARY KEY(stamp,source,hops)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS diag_markers (id INTEGER PRIMARY KEY,stamp INTEGER,description TEXT,fingerprint TEXT);
"""


@dataclass
class Bucket:
    n: int = 0
    total: float = 0
    weight: float = 0
    low: float = math.inf
    high: float = -math.inf
    latest: float = 0
    hist: Counter = field(default_factory=Counter)

    def add(self, value, stamp, weight, resolution, numerator=None, samples=1):
        self.n += samples
        self.total += value * weight if numerator is None else numerator
        self.weight += weight
        if weight > 0:
            self.low = min(self.low, value)
            self.high = max(self.high, value)
        self.latest = max(self.latest, stamp)
        if resolution:
            self.hist[round(value / resolution)] += 1


def percentiles(hist):
    """Quantiles of already quantized observations; preserve counts across rollups."""
    if not hist:
        return {}
    items = sorted((float(k), v) for k, v in hist.items())
    n = sum(v for _, v in items)
    answer = {}
    for name, p in (("p10", 0.1), ("p50", 0.5), ("p90", 0.9)):
        target = max(1, math.ceil(n * p))
        for value, count in items:
            target -= count
            if target <= 0:
                answer[name] = value
                break
    return answer


class Diagnostics:
    def __init__(self, db, persistence_windows=3, marker_days=365):
        self.db = db
        self.marker_days = max(1, min(3650, int(marker_days)))
        self.persistence_windows = max(2, min(12, int(persistence_windows)))
        for stmt in SCHEMA.split(";"):
            if stmt.strip():
                db.execute(stmt)
        self.db.commit()

    def _deltas(self, event, ts, add):
        counters = dict(event.get("counters") or {})
        if not counters:
            return
        source = event.get("counter_source", event.get("source", "replay"))
        if source not in SOURCES:
            return
        for target, a, b in (
            ("duplicate_count", "direct_dup_count", "flood_dup_count"),
            ("sent_count", "sent_direct_count", "sent_flood_count"),
        ):
            if all(number(counters.get(k)) for k in (a, b)):
                counters[target] = counters[a] + counters[b]
        epoch = counters.get("forward_latency_epoch")
        counters = {
            k: v
            for k, v in counters.items()
            if (
                k in RATES
                or k
                in {
                    "total_airtime_ms",
                    "total_rx_airtime_ms",
                    "forward_latency_count",
                    "forward_latency_sum_us",
                }
            )
            and number(v)
            and 0 <= v <= 2**53
        }
        if type(epoch) is int and 0 < epoch < 2**63:
            counters["forward_latency_epoch"] = epoch
        uptime = event.get("values", {}).get("uptime_seconds")
        uptime = uptime if number(uptime) else None
        row = self.db.execute(
            "SELECT stamp,counters,uptime FROM diag_counter_state WHERE source=?", (source,)
        ).fetchone()
        if row and ts <= row[0]:
            return
        if row and ts - row[0] <= 90:
            elapsed = ts - row[0]
            last = json.loads(row[1])
            restarted = uptime is not None and row[2] is not None and uptime < row[2]
            reset = restarted
            latency_keys = (
                "forward_latency_epoch",
                "forward_latency_sum_us",
                "forward_latency_count",
            )
            if not restarted and all(k in counters and k in last for k in latency_keys):
                n = counters["forward_latency_count"] - last["forward_latency_count"]
                micros = counters["forward_latency_sum_us"] - last["forward_latency_sum_us"]
                if (
                    counters["forward_latency_epoch"] != last["forward_latency_epoch"]
                    or min(n, micros) < 0
                ):
                    reset = True
                elif type(n) is int and type(micros) is int and n > 0:
                    add("forward_latency_ms", micros / (1000 * n), ts, source, n, samples=n)
            if not restarted and all(
                k in counters and k in last for k in ("rx_count", "sent_count")
            ):
                rx, tx = (
                    counters["rx_count"] - last["rx_count"],
                    counters["sent_count"] - last["sent_count"],
                )
                if rx >= 0 and tx >= 0:
                    add("tx_per_100_rx", tx * 100 / rx if rx else 0, ts, source, rx, tx * 100)
            for key, current in counters.items():
                if key not in last:
                    continue
                delta = current - last[key]
                if delta < 0 or restarted:
                    reset = True
                    continue
                if key in RATES:
                    add(RATES[key], delta * 60 / elapsed, ts, source, elapsed)
                elif key in ("total_airtime_ms", "total_rx_airtime_ms"):
                    pct = delta / (elapsed * 10)
                    add(
                        "tx_airtime_pct" if key == "total_airtime_ms" else "rx_airtime_pct",
                        pct,
                        ts,
                        source,
                        elapsed,
                    )
            if reset:
                add("counter_resets", 1, ts, source)
        self.db.execute(
            "INSERT OR REPLACE INTO diag_counter_state VALUES(?,?,?,?)",
            (source, ts, json.dumps(counters), uptime),
        )

    def ingest(self, sample):
        ts = sample.get("timestamp")
        if not number(ts) or not 0 < ts < 253402300800:
            raise ValueError("diagnostic timestamp must be Unix seconds")
        buckets = {}

        def add(name, value, stamp, source, weight=1, numerator=None, samples=1):
            if (
                name not in METRICS
                or source not in SOURCES
                or not number(value)
                or abs(value) > 1e12
            ):
                return
            if not number(stamp) or not ts - 120 <= stamp <= ts:
                return
            resolution = METRICS[name][2]
            if resolution and not -220 <= value <= 100:
                return
            for width in RETENTION:
                key = (width, int(stamp // width * width), name, source)
                buckets.setdefault(key, Bucket()).add(
                    value, stamp, weight, resolution, numerator, samples
                )

        source = sample.get("source", "replay")
        values = sample.get("values", {})
        for name, value in values.items():
            stamp = sample.get("observed_at", {}).get(name, ts)
            provenance = sample.get("sources", {}).get(name, source)
            if (
                provenance == "openhop_archive"
                and number(stamp)
                and name in sample.get("observed_at", {})
            ):
                # The exporter may replay its last sensor value or completed-minute
                # count after either process restarts. Count the hardware epoch once.
                existing = self.db.execute(
                    """SELECT latest FROM diag_buckets WHERE width=60 AND metric=?
                    AND source=? AND stamp=?""",
                    (name, provenance, int(stamp // 60) * 60),
                ).fetchone()
                if existing and stamp <= existing[0] <= ts:
                    continue
            add(name, value, stamp, provenance)
        packets = sample.get("packets", [])
        if "packet" in sample:
            packets = [sample["packet"]]
        packet_source = sample.get("packet_source", source)
        for pkt in packets[:512]:
            stamp = pkt.get("timestamp", ts)
            add("sampled_receptions", 1, stamp, packet_source)
            dup = pkt.get("is_duplicate")
            if isinstance(dup, bool):
                add(
                    "sampled_duplicates" if dup else "sampled_nonduplicates",
                    1,
                    stamp,
                    packet_source,
                )
            route = pkt.get("route_type")
            if route in ("flood", "directed", "unknown"):
                add("sampled_route_" + route, 1, stamp, packet_source)
            pt = pkt.get("packet_type")
            if type(pt) is int and 0 <= pt <= 15:
                add(f"sampled_type_{pt}", 1, stamp, packet_source)
            for name in ("rssi_dbm", "snr_db", "observed_hop_count"):
                add(name, pkt.get(name), stamp, packet_source)
            if pkt.get("direct_verified") is True and pkt.get("observed_hop_count") == 0:
                add("direct_snr_db", pkt.get("snr_db"), stamp, packet_source)
                add("direct_rssi_dbm", pkt.get("rssi_dbm"), stamp, packet_source)
        with self.db:
            self._reanchor(ts)
            self._deltas(sample, ts, add)
            for key, b in buckets.items():
                hist = None
                if b.hist:
                    row = self.db.execute(
                        "SELECT hist FROM diag_buckets WHERE width=? AND stamp=? AND metric=? AND source=?",
                        key,
                    ).fetchone()
                    merged = json.loads(row[0]) if row and row[0] else {}
                    resolution = METRICS[key[2]][2]
                    for index, count in b.hist.items():
                        label = str(float(index * resolution))
                        merged[label] = merged.get(label, 0) + count
                    hist = json.dumps(merged, separators=(",", ":"))
                self.db.execute(
                    """INSERT INTO diag_buckets VALUES(?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(width,stamp,metric,source) DO UPDATE SET
                    n=n+excluded.n,total=total+excluded.total,weight=weight+excluded.weight,
                    low=coalesce(min(low,excluded.low),low,excluded.low),
                    high=coalesce(max(high,excluded.high),high,excluded.high),
                    latest=max(latest,excluded.latest), hist=excluded.hist""",
                    (
                        *key,
                        b.n,
                        b.total,
                        b.weight,
                        b.low if b.weight else None,
                        b.high if b.weight else None,
                        b.latest,
                        hist,
                    ),
                )
            topology_ok = self._ingest_topology(sample, ts)
            restarts = values.get("repeater_restarts")
            stamp = sample.get("observed_at", {}).get("repeater_restarts", ts)
            if (
                type(restarts) is int
                and 0 <= restarts <= 2**53
                and number(stamp)
                and ts - 120 <= stamp <= ts
            ):
                self._restarts(
                    restarts, stamp, sample.get("sources", {}).get("repeater_restarts", source)
                )
            self._maintenance(ts)
            for name in ("modem_disconnected", "thermal_throttled", "repeater_failed"):
                stamp = sample.get("observed_at", {}).get(name, ts)
                if values.get(name) in (0, 1) and number(stamp) and ts - 120 <= stamp <= ts:
                    self._fault(
                        name, values[name], int(stamp), sample.get("sources", {}).get(name, source)
                    )
        return {"accepted": bool(buckets) or topology_ok, "buckets_updated": len(buckets)}

    def _ingest_topology(self, sample, ts):
        topology = sample.get("topology")
        fixture = sample.get("topology_input")
        if sample.get("source") in ("synthetic", "replay") and isinstance(fixture, dict):
            topology = resolve_paths(
                fixture.get("paths", []),
                fixture.get("contacts", []),
                fixture.get("approved", {}),
                ts,
            )
            topology.update(source=sample["source"], timestamp=ts)
        if not isinstance(topology, dict):
            return False
        source, when = topology.get("source"), topology.get("timestamp")
        if (
            source not in ("openhop_archive", "replay", "synthetic")
            or not number(when)
            or not ts - 120 <= when <= ts
        ):
            return False
        counts = [
            topology.get(name + "_hops")
            for name in ("resolved", "ambiguous", "unresolved", "withheld")
        ]
        if any(type(n) is not int or not 0 <= n <= 4096 * 64 for n in counts):
            return False
        stamp = int(when // 60) * 60
        self.db.execute(
            "INSERT OR REPLACE INTO diag_topology VALUES(?,?,?,?,?,?)", (stamp, source, *counts)
        )
        self.db.execute("DELETE FROM diag_paths WHERE stamp=? AND source=?", (stamp, source))
        for path in topology.get("paths", [])[:8]:
            hops, n = path.get("hops"), path.get("samples")
            if (
                not isinstance(hops, list)
                or not 1 <= len(hops) <= 16
                or any(not isinstance(v, str) or not LABEL.fullmatch(v) for v in hops)
                or sum(map(len, hops)) > 256
                or type(n) is not int
                or not 1 <= n <= 4096
            ):
                continue
            self.db.execute(
                "INSERT OR REPLACE INTO diag_paths VALUES(?,?,?,?)",
                (stamp, source, json.dumps(hops, separators=(",", ":")), n),
            )
        return True

    def topology(self, now):
        span = (now - 86400, now)
        counts = self.db.execute(
            """SELECT sum(resolved),sum(ambiguous),sum(unresolved),sum(withheld),max(stamp)
            FROM diag_topology WHERE stamp>? AND stamp<=?""",
            span,
        ).fetchone()
        routes = self.db.execute(
            """SELECT hops,sum(n),source FROM diag_paths WHERE stamp>? AND stamp<=?
            GROUP BY hops,source ORDER BY sum(n) DESC,hops LIMIT 10""",
            span,
        )
        sources = self.db.execute(
            "SELECT DISTINCT source FROM diag_topology WHERE stamp>? AND stamp<=? ORDER BY source",
            span,
        )
        return {
            "hours": 24,
            "sources": [r[0] for r in sources],
            "paths": [{"hops": json.loads(r[0]), "samples": r[1], "source": r[2]} for r in routes],
            "resolved_hops": counts[0],
            "ambiguous_hops": counts[1],
            "unresolved_hops": counts[2],
            "withheld_hops": counts[3],
            "last_sample": counts[4],
        }

    def _reanchor(self, ts):
        row = self.db.execute("SELECT value FROM diag_state WHERE name='last_sample_at'").fetchone()
        if row and float(row[0]) > ts:
            # Clear stale buckets before recording the first sample on the corrected clock.
            self.db.execute("DELETE FROM diag_buckets WHERE latest>?", (ts,))
            self.db.execute("DELETE FROM diag_findings WHERE updated>?", (ts,))
            self.db.execute("DELETE FROM diag_counter_state WHERE stamp>?", (ts,))
            self.db.execute("DELETE FROM diag_state")
        self.db.execute("INSERT OR REPLACE INTO diag_state VALUES('last_sample_at',?)", (str(ts),))

    def _maintenance(self, ts):
        tick = int(ts // 300) * 300
        row = self.db.execute("SELECT value FROM diag_state WHERE name='last_tick'").fetchone()
        if row and int(row[0]) == tick:
            return
        self.db.execute("INSERT OR REPLACE INTO diag_state VALUES('last_tick',?)", (str(tick),))
        self.prune(tick)
        self._evaluate(tick)

    def prune(self, tick):
        for table in ("diag_topology", "diag_paths"):
            self.db.execute(
                "DELETE FROM " + table + " WHERE stamp<=? OR stamp>?", (tick - 86400, tick + 299)
            )
        for width, retention in RETENTION.items():
            self.db.execute(
                "DELETE FROM diag_buckets WHERE width=? AND stamp<?", (width, tick - retention)
            )
        self.db.execute("DELETE FROM diag_findings WHERE last_ts<?", (tick - 30 * 86400,))
        self.db.execute(
            "DELETE FROM diag_markers WHERE stamp<?", (tick - self.marker_days * 86400,)
        )
        pages = self.db.execute("PRAGMA page_count").fetchone()[0]
        free = self.db.execute("PRAGMA freelist_count").fetchone()[0]
        page_size = self.db.execute("PRAGMA page_size").fetchone()[0]
        if (pages - free) * page_size > 22 * 1048576:
            # Leave journal/headroom for consent and delivery. Free pages are reused.
            for width in (3600, 900, 60):
                oldest = self.db.execute(
                    "SELECT min(stamp) FROM diag_buckets WHERE width=?", (width,)
                ).fetchone()[0]
                if oldest is not None and oldest < tick - 3600:
                    self.db.execute(
                        "DELETE FROM diag_buckets WHERE width=? AND stamp<=?",
                        (width, min(tick - 3600, oldest + 86400)),
                    )
                    break

    def _references(self, metric, source, tick):
        """Compare closed same-source windows. Sparse windows have coverage only."""
        references = {}
        for label, span, width in (("15m", 900, 60), ("24h", 86400, 900), ("7d", 604800, 900)):
            end = ((tick - 300) // width) * width
            rows = self.db.execute(
                """SELECT n,total/weight FROM diag_buckets WHERE
                metric=? AND source=? AND width=? AND stamp>=? AND stamp<?""",
                (metric, source, width, end - span, end),
            ).fetchall()
            expected = span // width
            if metric == "observed_repeaters" and width == 60:
                expected = span // 300
            coverage = min(1.0, len(rows) / expected)
            references[label] = {
                "start": end - span,
                "end": end,
                "samples": sum(row[0] for row in rows),
                "bucket_seconds": width,
                "coverage": coverage,
                "median": statistics.median(row[1] for row in rows) if coverage >= 0.6 else None,
            }
        return references

    def _evaluate(self, tick):
        # Evaluate completed, disjoint 5-minute windows against the preceding hour.
        for metric, (direction, minimum, check, cause) in RULES.items():
            rows = self.db.execute(
                """SELECT stamp,source,n,total/weight AS value FROM diag_buckets
                WHERE metric=? AND width=60 AND stamp>=? AND stamp<? ORDER BY stamp""",
                (metric, tick - 3900, tick),
            ).fetchall()
            for source in {r[1] for r in rows}:
                recent = [r for r in rows if r[1] == source and r[0] >= tick - 300]
                base = [r[3] for r in rows if r[1] == source and r[0] < tick - 300]
                # Infrastructure snapshots are sampled once per five minutes.
                sparse = metric == "observed_repeaters"
                if len(recent) < (1 if sparse else 3) or len(base) < (9 if sparse else 36):
                    continue
                self.db.execute(
                    "INSERT OR REPLACE INTO diag_state VALUES('assessed_at',?)", (str(tick),)
                )
                if metric in {"rx_packets_per_min", "archive_rx_per_min"}:
                    self.db.execute(
                        "INSERT OR REPLACE INTO diag_state VALUES('rf_assessed_at',?)", (str(tick),)
                    )
                center = statistics.median(base)
                mad = statistics.median(abs(x - center) for x in base)
                if minimum is None and center <= 0:
                    continue
                # Supply readings can originate on different nominal rails. A relative
                # change is a statistical detector, never a hardware undervoltage limit.
                threshold = max(0.08 * center if minimum is None else minimum, 4 * 1.4826 * mad)
                current = statistics.median(r[3] for r in recent)
                rec = self.db.execute(
                    """SELECT id,first_ts,updated,state,streak,recovery,detail FROM diag_findings
                    WHERE metric=? AND source=? AND state!='resolved' ORDER BY updated DESC LIMIT 1""",
                    (metric, source),
                ).fetchone()
                if rec and tick - rec[2] > 300:
                    self.db.execute(
                        "UPDATE diag_findings SET state='resolved' WHERE id=?", (rec[0],)
                    )
                    rec = None
                baseline_minutes = len(base)
                if rec:
                    # Preserve the reference that triggered the finding. A sustained
                    # degradation would otherwise become its own normal baseline.
                    prior = json.loads(rec[6])
                    if "threshold" in prior:
                        center, threshold = prior["baseline"], prior["threshold"]
                        mad, baseline_minutes = prior["baseline_mad"], prior["baseline_minutes"]
                ewma = center
                for r in recent:
                    ewma += 0.2 * (r[3] - ewma)
                gap = direction * (current - center)
                if gap < threshold and not rec:
                    continue
                streak = (rec[4] if rec else 0) + 1 if gap >= threshold else 0
                recovery = (rec[5] if rec else 0) + 1 if gap < threshold / 2 else 0
                state = (
                    "persistent anomaly"
                    if streak >= self.persistence_windows
                    or (rec and rec[3] == "persistent anomaly")
                    else "potential anomaly"
                )
                if recovery >= 2:
                    state = "resolved"
                first = rec[1] if rec else tick - 300
                ident = rec[0] if rec else f"{metric}-{source}-{tick}"
                detail = {
                    "finding_id": ident,
                    "metric": metric,
                    "source": source,
                    "severity": state,
                    "first_observed": first,
                    "last_observed": tick,
                    "baseline": center,
                    "baseline_mad": mad,
                    "baseline_minutes": baseline_minutes,
                    "threshold": threshold,
                    "reference_windows": self._references(metric, source, tick),
                    "current_measurement": current,
                    "recent_ewma": ewma,
                    "sample_count": sum(r[2] for r in recent),
                    "data_coverage": min(1.0, len(recent) / (1 if sparse else 5)),
                    "evidence": f"Median of {len(recent)} minute means versus {baseline_minutes} pre-change minute means, MAD {mad:.2f} {METRICS[metric][0]}.",
                    "possible_causes": [cause],
                    "confidence": "statistical",
                    "suggested_operator_checks": [check],
                }
                self.db.execute(
                    "INSERT OR REPLACE INTO diag_findings VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        ident,
                        metric,
                        source,
                        first,
                        tick,
                        tick,
                        state,
                        streak,
                        recovery,
                        json.dumps(detail),
                    ),
                )

    def _restarts(self, value, ts, source):
        if source not in SOURCES:
            return
        key = "restarts:" + source
        prior = self.db.execute("SELECT value FROM diag_state WHERE name=?", (key,)).fetchone()
        if prior:
            previous_at, previous = json.loads(prior[0])
            if ts <= previous_at:
                return
            if ts - previous_at <= 180 and value > previous:
                ident = f"repeater_restarts-{source}-{int(ts)}"
                detail = {
                    "finding_id": ident,
                    "metric": "repeater_restarts",
                    "source": source,
                    "severity": "potential anomaly",
                    "first_observed": previous_at,
                    "last_observed": ts,
                    "evidence": f"The service restart counter increased from {previous} to {value}.",
                    "baseline": previous,
                    "current_measurement": value,
                    "sample_count": 2,
                    "data_coverage": None,
                    "possible_causes": [
                        "The service manager restarted the repeater during the interval."
                    ],
                    "confidence": "counter change",
                    "suggested_operator_checks": [
                        "Check the unit journal for its exit reason and recovery."
                    ],
                }
                self.db.execute(
                    "INSERT OR REPLACE INTO diag_findings VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        ident,
                        "repeater_restarts",
                        source,
                        previous_at,
                        ts,
                        ts,
                        "potential anomaly",
                        1,
                        0,
                        json.dumps(detail),
                    ),
                )
        self.db.execute(
            "INSERT OR REPLACE INTO diag_state VALUES(?,?)", (key, json.dumps([ts, value]))
        )

    def _fault(self, metric, flag, ts, source):
        if source not in SOURCES:
            return
        row = self.db.execute(
            "SELECT id,first_ts FROM diag_findings WHERE metric=? AND source=? AND state='confirmed local fault' LIMIT 1",
            (metric, source),
        ).fetchone()
        if not flag:
            if row:
                self.db.execute(
                    "UPDATE diag_findings SET state='resolved',updated=? WHERE id=?", (ts, row[0])
                )
            return
        ident, first = (row[0], row[1]) if row else (f"{metric}-{source}-{ts}", ts)
        detail = {
            "finding_id": ident,
            "metric": metric,
            "source": source,
            "severity": "confirmed local fault",
            "first_observed": first,
            "last_observed": ts,
            "evidence": "The source explicitly asserted its fault flag.",
            "baseline": None,
            "current_measurement": 1,
            "sample_count": 1,
            "data_coverage": None,
            "possible_causes": [],
            "confidence": "direct indication",
            "suggested_operator_checks": ["Check the reporting service and local hardware."],
        }
        self.db.execute(
            "INSERT OR REPLACE INTO diag_findings VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                ident,
                metric,
                source,
                first,
                ts,
                ts,
                "confirmed local fault",
                1,
                0,
                json.dumps(detail),
            ),
        )

    @staticmethod
    def _window(hours):
        if not number(hours) or not 0 < hours <= 720:
            raise ValueError("window must be within 30 days")
        return 60 if hours <= 24 else 900 if hours <= 168 else 3600

    def series_sources(self, metric, hours=1, now=None):
        if metric not in METRICS:
            raise ValueError("unknown metric")
        now = time.time() if now is None else now
        width = self._window(hours)
        start = int((now - hours * 3600) // width) * width
        rows = self.db.execute(
            """SELECT DISTINCT source FROM diag_buckets
            WHERE width=? AND metric=? AND stamp BETWEEN ? AND ? ORDER BY source""",
            (width, metric, start, now),
        )
        return {"sources": [row[0] for row in rows], "start": start, "end": now}

    def series(self, metric, hours=1, now=None, source=None):
        if metric not in METRICS:
            raise ValueError("unknown metric")
        now = time.time() if now is None else now
        width = self._window(hours)
        query = """SELECT stamp,total/weight,low,high,n,source,latest,hist,total,weight
            FROM diag_buckets WHERE width=? AND metric=? AND stamp>=? AND stamp<=?"""
        params = [width, metric, int((now - hours * 3600) // width) * width, now]
        if source is not None:
            if source not in SOURCES:
                raise ValueError("unknown source")
            query += " AND source=?"
            params.append(source)
        rows = self.db.execute(query + " ORDER BY stamp,source", params)
        unit, kind, _ = METRICS[metric]
        return [
            {
                "timestamp": r[0],
                "mean": r[8] if kind == "counted" else r[1],
                "min": None if kind == "counter ratio" else r[2],
                "max": None if kind == "counter ratio" else r[3],
                "samples": r[4],
                "source": r[5],
                "observed_at": r[6],
                "percentiles": percentiles(json.loads(r[7])) if r[7] else {},
                "total": r[8],
                "weight": r[9],
                "unit": unit,
                "kind": kind,
                "width": width,
            }
            for r in rows
        ]

    def hour_activity(self, now):
        stop = int(now // 60) * 60
        readings = []
        rows = self.db.execute(
            """SELECT metric,source,sum(total),sum(weight),sum(total/weight),count(*)
            FROM diag_buckets WHERE width=60 AND stamp>=? AND stamp<?
            AND metric IN ('rx_packets_per_min','tx_packets_per_min','archive_rx_per_min')
            GROUP BY metric,source ORDER BY metric,source""",
            (stop - 3600, stop),
        )
        for metric, source, total, weight, per_minute_sum, minutes in rows:
            from_archive = metric == "archive_rx_per_min"
            readings.append(
                {
                    "direction": "TX" if metric == "tx_packets_per_min" else "RX",
                    "source": source,
                    "packets": round(per_minute_sum if from_archive else total / 60),
                    "coverage": min(1.0, minutes / 60 if from_archive else weight / 3600),
                    "method": (
                        "completed archive minutes"
                        if from_archive
                        else "counter intervals ending in window"
                    ),
                }
            )
        return {"start": stop - 3600, "end": stop, "observations": readings}

    def summary(self, now=None):
        now = time.time() if now is None else now
        metrics = {}
        for name, (unit, kind, _) in METRICS.items():
            row = self.db.execute(
                """SELECT total/weight,source,latest,n,hist,total FROM diag_buckets WHERE
                metric=? AND width=60 AND stamp<=? ORDER BY stamp DESC,latest DESC LIMIT 1""",
                (name, now),
            ).fetchone()
            metrics[name] = {
                "unit": unit,
                "kind": kind,
                "value": (row[5] if kind == "counted" else row[0]) if row else None,
                "source": row[1] if row else None,
                "timestamp": row[2] if row else None,
                "samples": row[3] if row else 0,
                "age_seconds": max(0, now - row[2]) if row else None,
                "percentiles": percentiles(json.loads(row[4])) if row and row[4] else {},
            }
        findings = [
            json.loads(r[0])
            for r in self.db.execute(
                """SELECT detail FROM diag_findings WHERE state!='resolved' AND updated BETWEEN ? AND ?
                ORDER BY CASE state WHEN 'confirmed local fault' THEN 0 WHEN 'persistent anomaly' THEN 1
                ELSE 2 END, updated DESC LIMIT 128""",
                (now - 600, now),
            )
        ]
        assessed = self.db.execute(
            "SELECT value FROM diag_state WHERE name='assessed_at'"
        ).fetchone()
        valid = assessed and 0 <= now - int(assessed[0]) <= 600
        rf_assessed = self.db.execute(
            "SELECT value FROM diag_state WHERE name='rf_assessed_at'"
        ).fetchone()
        activity_status = (
            "normal observations"
            if rf_assessed and 0 <= now - int(rf_assessed[0]) <= 600
            else "insufficient data"
        )
        if findings:
            activity_status = findings[0]["severity"]
        # One minute of traffic swings widely on a quiet mesh. MESH reports the
        # time-weighted mean of the last ten one-minute buckets from the same source.
        recent = {}
        for name in ("rx_packets_per_min", "archive_rx_per_min", "tx_airtime_pct"):
            source = metrics[name]["source"]
            if source is None:
                continue
            row = self.db.execute(
                """SELECT sum(total),sum(weight),count(*),max(latest) FROM diag_buckets
                   WHERE width=60 AND metric=? AND source=? AND stamp>? AND stamp<=?""",
                (name, source, now - 600, now),
            ).fetchone()
            if row[1]:
                recent[name] = {
                    "value": row[0] / row[1],
                    "minutes": row[2],
                    "age_seconds": max(0, now - row[3]),
                }
        return {
            "mesh_recent": recent,
            "metrics": metrics,
            "findings": findings,
            "topology": self.topology(now),
            "last_hour_activity": self.hour_activity(now),
            "status": (
                findings[0]["severity"]
                if findings
                else "normal observations" if valid else "insufficient data"
            ),
            "diagnostic_rf_transmissions": 0,
            "mesh_report_status": activity_status,
        }

    def mark(self, description, fingerprint="", now=None):
        if not isinstance(description, str) or not 1 <= len(description.strip()) <= 160:
            raise ValueError("provide a description of 1–160 characters")
        if not isinstance(fingerprint, str) or len(fingerprint) > 128:
            raise ValueError("fingerprint too long")
        with self.db:
            result = self.db.execute(
                "INSERT INTO diag_markers(stamp,description,fingerprint) VALUES(?,?,?)",
                (int(time.time() if now is None else now), description.strip(), fingerprint),
            )
        return result.lastrowid

    def markers(self):
        return [
            {"id": r[0], "timestamp": r[1], "description": r[2], "fingerprint": r[3]}
            for r in self.db.execute(
                "SELECT * FROM diag_markers ORDER BY stamp DESC,id DESC LIMIT 128"
            )
        ]

    def _compare_ack(self, windows, now):
        if not self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='live_verified_handoffs'"
        ).fetchone():
            return None
        result = {"before": None, "after": None, "change": None, "source": "live_service_ledger"}
        for side, (start, stop) in zip(("before", "after"), windows):
            if start < now - 86400 or start >= now:
                continue
            # A matched ACK proves a handoff. For an unknown delivery, the transport
            # must independently have confirmed the send before it enters the denominator.
            n, acked = self.db.execute(
                """SELECT count(*),count(CASE WHEN t.state='ACKNOWLEDGED' THEN 1 END)
                FROM delivery_transactions t JOIN live_help_receipts r USING(token)
                LEFT JOIN live_verified_handoffs h USING(token)
                WHERE t.created>=? AND t.created<? AND
                (t.state='ACKNOWLEDGED' OR (t.state='UNKNOWN_DELIVERY' AND h.token IS NOT NULL))""",
                (start, min(stop, now)),
            ).fetchone()
            if n:
                result[side] = {
                    "samples": n,
                    "acknowledged": acked,
                    "mean": 100 * acked / n,
                    "coverage": None,
                }
        if result["before"] and result["after"]:
            result["change"] = result["after"]["mean"] - result["before"]["mean"]
        return result if result["before"] or result["after"] else None

    def compare(self, marker_id, hours=1, now=None):
        now = time.time() if now is None else now
        width = self._window(hours)
        row = self.db.execute(
            "SELECT id,stamp,description,fingerprint FROM diag_markers WHERE id=?", (marker_id,)
        ).fetchone()
        if not row:
            raise ValueError("unknown experiment marker")
        span = int(hours * 3600)
        ts = row[1]
        # Discard the bucket straddling the change so both groups have single exposure.
        before_end = int(ts // width) * width
        after_start = math.ceil(ts / width) * width
        # Select a common resolution available in retention for both windows.
        age = now - (before_end - span)
        width = max(width, 60 if age <= 86400 else 900 if age <= 7 * 86400 else 3600)
        before_end = int(ts // width) * width
        after_start = math.ceil(ts / width) * width
        windows = ((before_end - span, before_end), (after_start, after_start + span))
        groups = {}
        for side, (start, stop) in zip(("before", "after"), windows):
            rows = self.db.execute(
                """SELECT metric,source,sum(n),sum(total)/sum(weight),min(low),max(high),count(*),sum(total)
                FROM diag_buckets WHERE width=? AND stamp>=? AND stamp+?<=? GROUP BY metric,source""",
                (width, start, width, min(stop, now)),
            )
            for metric, source, n, mean, lo, hi, count, total in rows:
                if METRICS[metric][1] == "counted":
                    mean = total
                group = groups.setdefault(
                    (metric, source),
                    {"before": None, "after": None, "change": None, "source": source},
                )
                group[side] = {
                    "samples": n,
                    "mean": mean,
                    "min": None if METRICS[metric][1] == "counter ratio" else lo,
                    "max": None if METRICS[metric][1] == "counter ratio" else hi,
                    "coverage": min(1.0, count * width / span),
                }
        output = {}
        for (metric, source), group in groups.items():
            if all(group[side] and group[side]["mean"] is not None for side in ("before", "after")):
                group["change"] = group["after"]["mean"] - group["before"]["mean"]
            label = metric if metric not in output else f"{metric} ({source})"
            output[label] = group
        ack = self._compare_ack(windows, now)
        if ack:
            output["settled_service_ack_pct"] = ack
        return {
            "marker": {"id": row[0], "timestamp": ts, "description": row[2], "fingerprint": row[3]},
            "before_window": windows[0],
            "after_window": windows[1],
            "metrics": output,
            "uncertainty": "Compare sample counts, occupied-time coverage and ranges. Traffic mix, device placement, weather and time of day may differ. A single station cannot establish a coverage change.",
        }

    def purge(self):
        with self.db:
            for table in (
                "diag_buckets",
                "diag_findings",
                "diag_counter_state",
                "diag_state",
                "diag_topology",
                "diag_paths",
            ):
                self.db.execute("DELETE FROM " + table)


MESH_UNAVAILABLE = ("No traffic figures right now: this station's counters have not reported lately. "
                    "Try MESH again in a few minutes.")
# What the figures amount to, against this station's own record.
MESH_STATUS = {
    "insufficient data": "Still learning what is normal here.",
    "normal observations": "Normal for this site.",
    "potential anomaly": "One reading here looks unusual.",
    "persistent anomaly": "A reading here has stayed unusual.",
    "confirmed local fault": "This station reports a fault.",
}


def mesh_report(summary):
    """The MESH reply: what this repeater heard and sent lately, in plain words."""
    metrics = summary.get("metrics", {})
    recent = summary.get("mesh_recent", {})

    def latest(name):
        """The latest minute's value, when it is fresh."""
        item = metrics.get(name, {})
        if item.get("age_seconds") is not None and item["age_seconds"] <= 120:
            return item.get("value")
        return None

    def mean(name):
        """(mean, measured minutes) over the last ten minutes, when three or more were measured.

        Nine counts as ten: the newest minute is often still being counted when someone asks.
        """
        item = recent.get(name)
        if item and item["age_seconds"] <= 120 and item["minutes"] >= 3:
            return item["value"], 10 if item["minutes"] >= 9 else item["minutes"]
        return None

    def known(name):
        return mean(name) is not None or latest(name) is not None

    heard_from = next((name for name in ("rx_packets_per_min", "archive_rx_per_min") if known(name)), None)
    names = [name for name in (heard_from, "tx_airtime_pct") if name and known(name)]
    means = [mean(name) for name in names]
    # One line names one time span, and every figure in it covers that span. The mean is
    # used when each figure has one over the same measured minutes, and the line says how
    # many when it is fewer than ten. Otherwise every figure is the latest minute.
    if names and all(means) and len({minutes for _, minutes in means}) == 1:
        minutes = means[0][1]
        span = "last 10 min" if minutes == 10 else f"{minutes} of last 10 min"
        values = dict(zip(names, (value for value, _ in means)))
    else:
        span = "last minute"
        values = {name: latest(name) for name in names}
    rx, tx = values.get(heard_from), values.get("tx_airtime_pct")
    if rx is None and tx is None:
        return MESH_UNAVAILABLE
    heard = None if rx is None else f"{rx:.0f} packets/min heard" if rx >= 10 else f"{rx:.1f} packets/min heard"
    status = summary.get("mesh_report_status", summary.get("status")) or "insufficient data"
    detail = MESH_STATUS.get(status, status.capitalize() + ".")
    for sending in ("this station transmitting {:.1f}% of the time", "station TX {:.1f}% of the time"):
        said = ", ".join(filter(None, (heard, None if tx is None else sending.format(tx))))
        text = f"Mesh here, {span}: {said}. {detail}"
        if len(text.encode()) <= 120:
            return text
    return text
