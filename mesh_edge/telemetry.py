"""Passive, bounded readers for the installed G3. No radio or companion clients."""

import http.client
import json
import math
import os
import re
import sqlite3
import time
from pathlib import Path

ARCHIVE = Path("/var/lib/openhop_repeater/repeater.db")
COUNTERS = {
    "rx_count",
    "forwarded_count",
    "sent_flood_count",
    "sent_direct_count",
    "recv_flood_count",
    "recv_direct_count",
    "flood_dup_count",
    "direct_dup_count",
    "dropped_count",
    "crc_error_count",
    "total_airtime_ms",
    "total_rx_airtime_ms",
}


def number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def host_values():
    values = {}
    try:
        values["cpu_load"] = os.getloadavg()[0]
        space = os.statvfs("/")
        values["disk_free_mib"] = space.f_bavail * space.f_frsize / 1048576
    except OSError:
        pass
    try:
        fields = {
            k: int(v.split()[0])
            for k, v in (line.split(":") for line in Path("/proc/meminfo").read_text().splitlines())
        }
        values["mem_available_mib"] = fields["MemAvailable"] / 1024
        values["swap_used_mib"] = (fields["SwapTotal"] - fields["SwapFree"]) / 1024
    except (OSError, ValueError, KeyError):
        pass
    try:
        line = Path("/proc/pressure/memory").read_text().splitlines()[0]
        values["memory_psi_some_pct"] = float(
            dict(item.split("=") for item in line.split()[1:])["avg10"]
        )
    except (OSError, ValueError, KeyError, IndexError):
        pass
    temperatures = []
    for zone in Path("/sys/class/thermal").glob("thermal_zone*"):
        try:
            if (zone / "type").read_text().strip() in {
                "cpul_thermal_zone",
                "cpub_thermal_zone",
                "cpu-thermal",
            }:
                reading = int((zone / "temp").read_text()) / 1000
                if -40 <= reading <= 150:
                    temperatures.append(reading)
        except (OSError, ValueError):
            continue
    if temperatures:
        values["cpu_temp_c"] = max(temperatures)
    cooling_states = []
    for device in Path("/sys/class/thermal").glob("cooling_device*"):
        try:
            if (device / "type").read_text().strip().startswith("cpufreq-cpu"):
                state = int((device / "cur_state").read_text())
                maximum = int((device / "max_state").read_text())
                if 0 <= state <= maximum:
                    cooling_states.append(state)
        except (OSError, ValueError):
            continue
    if cooling_states:
        values["cpu_cooling_state"] = max(cooling_states)
    return values


def normalize_stats(stats, *, pilot=False):
    """Select only verified numeric leaves from the broad stats response."""
    counters = {k: stats[k] for k in COUNTERS if number(stats.get(k)) and stats[k] >= 0}
    if pilot:
        histogram = stats.get("forward_latency_histogram")
        n, duration = stats.get("forward_latency_count"), stats.get("forward_latency_sum_us")
        if (
            isinstance(histogram, dict)
            and type(histogram.get("epoch")) is int
            and 0 < histogram["epoch"] < 2**63
            and type(n) is int and 0 <= n <= 2**53
            and type(duration) is int and 0 <= duration <= 2**53
            and n == histogram.get("count") and duration == histogram.get("sum_us")
        ):
            counters.update(
                forward_latency_epoch=histogram["epoch"],
                forward_latency_count=n,
                forward_latency_sum_us=duration,
            )
    values = {}
    if pilot and type(stats.get("router_queue_depth")) is int and stats["router_queue_depth"] >= 0:
        values["router_queue_depth"] = stats["router_queue_depth"]
    if number(stats.get("uptime_seconds")):
        values["uptime_seconds"] = stats["uptime_seconds"]
    if number(stats.get("noise_floor_dbm")) and stats["noise_floor_dbm"] < 0:
        values["cached_noise_floor_dbm"] = stats["noise_floor_dbm"]
    if isinstance(stats.get("modem_disconnected"), bool):
        values["modem_disconnected"] = int(stats["modem_disconnected"])
    if stats.get("radio_status") == "ok":
        values["radio_ok"] = 1
    now = time.time()
    neighbors = stats.get("neighbors")
    if isinstance(neighbors, dict) and all(
        isinstance(item, dict) and isinstance(item.get("is_repeater"), bool)
        and (not item["is_repeater"] or number(item.get("last_seen")))
        for item in neighbors.values()
    ):
        values["observed_repeaters"] = sum(
            1
            for item in neighbors.values()
            if isinstance(item, dict)
            and item.get("is_repeater") is True
            and number(item.get("last_seen"))
            and now - 86400 <= item["last_seen"] <= now
        )
    # openHop nests duplicate observations under the original; process each record.
    records = []
    for original in (stats.get("recent_packets") or [])[:50]:
        if isinstance(original, dict):
            records.append(original)
            records.extend((original.get("duplicates") or [])[:32])
    packets = []
    for item in records:
        if not isinstance(item, dict) or not number(item.get("timestamp")):
            continue
        rssi = item.get("rssi")
        measured_rssi = number(rssi) and -220 <= rssi < 0
        # The native ring also includes injected local frames. A receive-radio
        # ID or measured packet RSSI establishes a physical reception here.
        if not measured_rssi and not (isinstance(item.get("rx_radio_id"), str) and item["rx_radio_id"]):
            continue
        route = item.get("route")
        own_path = item.get("original_path")
        packet = {
            "timestamp": item["timestamp"],
            "rssi_dbm": rssi if measured_rssi else None,
            # The pinned engine substitutes zero when an RX field is absent.
            "snr_db": item.get("snr") if number(item.get("snr")) and item["snr"] != 0 else None,
            "packet_type": item.get("type"),
            "route_type": (
                "flood" if route in (0, 1) else "directed" if route in (2, 3) else "unknown"
            ),
            "is_duplicate": item.get("is_duplicate"),
        }
        if route in (0, 1) and item.get("type") != 9 and isinstance(own_path, list):
            packet["observed_hop_count"] = len(own_path)
        packets.append(packet)
    return values, counters, packets


def read_stats_json(token_file, *, pilot=False):
    """Fixed-path, GET-only loopback request. Never follows redirects or uses proxies."""
    token_path = Path(token_file)
    if token_path.stat().st_mode & 0o007:
        raise PermissionError("world-readable openHop token")
    with token_path.open() as f:
        token = f.read(4097).strip()
    if not token or len(token) > 4096 or not token.isascii() or any(c.isspace() for c in token):
        raise ValueError("invalid openHop token file")
    conn = http.client.HTTPConnection("127.0.0.1", 8000, timeout=2)
    try:
        if pilot:
            conn.request("GET", "/api/companion/pilot_stats", headers={"X-API-Key": token})
        else:
            conn.request("GET", "/api/stats", headers={"Authorization": "Bearer " + token})
        response = conn.getresponse()
        if response.status != 200:
            raise OSError("stats unavailable")
        raw = response.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ValueError("oversize stats")
        return json.loads(raw)
    finally:
        conn.close()


def read_stats(token_file, *, pilot=False):
    return normalize_stats(read_stats_json(token_file, pilot=pilot), pilot=pilot)


LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _.()-]{0,31}")
PREFIX = re.compile(r"(?:[0-9a-f]{2}){1,3}")


FRESH_ADVERT = 600  # seconds between a zero-hop advert's own timestamp and the time it was heard


def direct_companion_key(raw_packet, original_path, heard=None):
    """The key of a companion radio heard with no relay, from one archived advert, or None.

    The advert's own path byte must say zero hops, and openHop must have recorded no received
    path for it. Whether the repeater then forwarded the advert is no evidence either way: the
    archive keeps each packet as it was received.

    A flood advert with no hops (route 1, or route 0 when scoped to a region) came straight from
    its sender. So did a zero-hop advert (route 2), which no repeater passes on. Older firmware
    shares another radio's contact in that same form by replaying that radio's stored advert,
    so a zero-hop advert counts only if its timestamp is within ten minutes of HEARD, the time
    the archive received it. A share sent with transport codes (route 3) never counts.

    The node type is the low nibble of the advert's flags byte, after the 32-byte key, 4-byte
    timestamp and 64-byte signature: 1 is a companion (chat) radio, so repeaters, rooms and
    sensors are left out.
    """
    if not isinstance(raw_packet, str) or len(raw_packet) > 600:
        return None
    try:
        data = bytes.fromhex(raw_packet)
        if original_path is not None and json.loads(original_path) != []:
            return None
    except (TypeError, ValueError):
        return None
    route = data[0] & 0x03 if data else 3
    at = 5 if route == 0 else 1  # transport codes come before the path byte
    # Payload type 4 is an advert. The path byte holds the hop count below a two-bit hash width.
    if (route == 3 or len(data) <= at or (data[0] >> 2) & 0x0F != 4
            or data[at] & 0x3F or data[at] >> 6 == 3):
        return None
    payload = data[at + 1:]
    if len(payload) < 101 or payload[100] & 0x0F != 1:
        return None
    if route == 2 and not (number(heard)
                           and abs(int.from_bytes(payload[32:36], "little") - heard) <= FRESH_ADVERT):
        return None
    return payload[:32].hex()


class DirectCompanions:
    """Distinct companion radios whose own adverts the repeater heard directly in the last 24 hours.

    Reads the archive by row ID a bounded slice per sample, so neither the first read nor a busy
    day holds the 1 s archive socket. Keys stay in this process's memory, each for 24 hours from
    its last direct advert; only the count leaves. None until the scan has covered the whole
    24 hours and caught up with the newest row.
    """

    WINDOW = 86400
    CHUNK = 5000        # row IDs read per sample (one sample every 20 s by default)
    MAX_KEYS = 4096

    def __init__(self):
        self.cursor = None
        self.seen = {}

    def _first_id(self, db, low, high, since):
        """The first row ID at or after SINCE. Archive rows are written in time order."""
        while low < high:
            middle = (low + high) // 2
            row = db.execute("SELECT timestamp FROM packets WHERE id>=? ORDER BY id LIMIT 1", (middle,)).fetchone()
            if row is None or not number(row[0]) or row[0] >= since:
                high = middle
            else:
                low = middle + 1
        return low

    def update(self, db, now, high, verified=None):
        """Read the next slice. Returns the count, or None while it is incomplete."""
        since = now - self.WINDOW
        if self.cursor is None or high < self.cursor:
            low = db.execute("SELECT coalesce(min(id),0) FROM packets").fetchone()[0]
            self.cursor = self._first_id(db, low, high + 1, since) - 1
            self.seen = {}
        stop = min(high, self.cursor + self.CHUNK)
        rows = db.execute(
            """SELECT timestamp,raw_packet,original_path FROM packets
               WHERE id>? AND id<=? AND type=4 AND route IN (0,1,2) AND rssi<0""",
            (self.cursor, stop),
        )
        for ts, raw, original in rows:
            if not number(ts) or not since <= ts <= now + 60:
                continue
            key = direct_companion_key(raw, original, ts)
            if key is not None:
                self.seen[key] = max(ts, self.seen.get(key, ts))
        self.cursor = stop
        self.seen = {k: ts for k, ts in self.seen.items() if ts >= since}
        if len(self.seen) > self.MAX_KEYS:
            self.cursor, self.seen = None, {}
            return None
        if stop < high:
            return None
        keys = self.seen.keys()
        if verified is not None:
            # Count only keys openHop's signature-checking advert handler also recorded.
            keys = verified(sorted(keys))
        return len(keys)


def approved_infrastructure():
    path = os.environ.get("MESH_EDGE_INFRASTRUCTURE_FILE")
    if not path:
        return {}
    try:
        roster = Path(path)
        if roster.stat().st_mode & 0o022:
            return {}
        with roster.open() as f:
            raw = f.read(32769)
        return json.loads(raw) if len(raw) <= 32768 else {}
    except (ValueError, OSError):
        return {}


def resolve_paths(paths, contacts, approved, now):
    """Resolve only against the full available candidate set. Emit vetted labels or counts."""
    if not isinstance(approved, dict) or len(approved) > 256:
        approved = {}
    roster = {
        key.lower(): label
        for key, label in approved.items()
        if isinstance(key, str)
        and re.fullmatch("[0-9a-fA-F]{64}", key)
        and isinstance(label, str)
        and LABEL.fullmatch(label)
    }
    if len({v.casefold() for v in roster.values()}) != len(roster):
        roster = {}
    matches = {}
    complete = isinstance(contacts, (list, tuple)) and len(contacts) <= 4096
    if complete:
        for record in contacts:
            key = record.get("key", "")
            if not isinstance(key, str) or not re.fullmatch(
                "(?:[0-9a-fA-F]{16}|[0-9a-fA-F]{64})", key
            ):
                complete = False
                break
            key = key.lower()
            for length in (2, 4, 6):
                bucket = matches.setdefault(key[:length], {})
                bucket[key] = record
    for key in roster:
        for length in (2, 4, 6):
            matches.setdefault(key[:length], {}).setdefault(key, {})
    result = {
        "resolved_hops": 0,
        "ambiguous_hops": 0,
        "unresolved_hops": 0,
        "withheld_hops": 0,
        "paths": [],
    }
    named = {}
    for group in paths[:64]:
        hops = group.get("hashes")
        count = group.get("samples")
        if (
            not isinstance(hops, list)
            or not 1 <= len(hops) <= 64
            or type(count) is not int
            or not 1 <= count <= 4096
        ):
            continue
        labels = []
        for raw in hops:
            prefix = raw.lower() if isinstance(raw, str) else ""
            candidates = matches.get(prefix, {}) if complete and PREFIX.fullmatch(prefix) else {}
            if not candidates:
                result["unresolved_hops"] += count
            elif len(candidates) > 1:
                result["ambiguous_hops"] += count
            else:
                key, record = next(iter(candidates.items()))
                seen = record.get("last_seen")
                if (
                    key in roster
                    and record.get("repeater") is True
                    and number(seen)
                    and now - 86400 < seen <= now
                ):
                    result["resolved_hops"] += count
                    labels.append(roster[key])
                else:
                    result["withheld_hops"] += count
        if len(labels) == len(hops):
            route = tuple(labels)
            named[route] = named.get(route, 0) + count
    result["paths"] = [
        {"hops": list(route), "samples": n}
        for route, n in sorted(named.items(), key=lambda pair: (-pair[1], pair[0]))[:32]
    ]
    return result


def archive_topology(db, start, stop, *, inventory=True):
    # Return the bounded most frequent encodings unchanged for candidate matching only.
    rows = db.execute(
        """SELECT original_path,count(*) AS n FROM packets WHERE
        timestamp>=? AND timestamp<? AND rssi<0 AND route IN (0,1) AND type!=9
        AND CASE WHEN json_valid(original_path) THEN json_type(original_path)='array'
            AND json_array_length(original_path) BETWEEN 1 AND 64 END
        GROUP BY original_path ORDER BY n DESC,original_path LIMIT 64""",
        (start, stop),
    )
    paths = [{"hashes": json.loads(raw), "samples": n} for raw, n in rows]
    contacts = []
    if paths and inventory:
        # All retained contact records participate in collisions, including nonrepeaters,
        # stale keys and discovered 8-byte identifiers. No content or location columns.
        entries = db.execute(
            """SELECT lower(pubkey),min(is_repeater),max(last_seen)
             FROM adverts GROUP BY lower(pubkey) LIMIT 4097"""
        )
        contacts = [
            {"key": key, "repeater": infra == 1, "last_seen": ts} for key, infra, ts in entries
        ]
    result = resolve_paths(paths, contacts, approved_infrastructure(), stop)
    return {**result, "timestamp": stop - 1, "source": "openhop_archive"}


class Collector:
    """Read new narrow metadata rows. Skips overload/backfill instead of blocking openHop."""

    def __init__(self, archive=ARCHIVE):
        self.archive = Path(archive)
        self.cursor = None
        self.last_neighbor_read = None
        self.direct = DirectCompanions()
        self.last_noise_ts = None
        self.last_stats_poll = None
        self.last_completed_minute = None

    def archive_sample(self, result):
        db = sqlite3.connect(self.archive.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.05)
        try:
            db.execute("PRAGMA query_only=ON")
            now = result["timestamp"]
            optional_tables = {
                row[0]
                for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('noise_floor','adverts')"
                )
            }
            high = db.execute("SELECT max(id) FROM packets").fetchone()[0] or 0
            if self.cursor is None or high < self.cursor:
                self.cursor = high
            # Each ID denotes one archive row, including logged duplicate RF receptions.
            lo = max(self.cursor, high - 512)
            if lo > self.cursor:
                result["values"]["archive_rows_skipped"] = lo - self.cursor
                result["sources"]["archive_rows_skipped"] = "openhop_archive"
            rows = db.execute(
                """SELECT timestamp,rssi,snr,type,route,is_duplicate,
                         CASE WHEN json_valid(original_path) THEN
                           CASE WHEN json_type(original_path)='array'
                                THEN json_array_length(original_path) END END,
                         CASE WHEN route=1 AND type=4 AND transmitted=0 AND original_path IS NULL
                              THEN substr(raw_packet,1,4) END
                      FROM packets WHERE id>? AND id<=? AND rssi < 0
                      ORDER BY id""",
                (lo, high),
            )
            packets = []
            for ts, rssi, snr, packet_type, route, duplicate, path_len, advert_prefix in rows:
                if not now - 120 <= ts <= now:
                    continue
                packet = {
                    "timestamp": ts,
                    "rssi_dbm": rssi,
                    "snr_db": snr if snr != 0 else None,
                    "packet_type": packet_type,
                    "is_duplicate": bool(duplicate) if duplicate in (0, 1) else None,
                    "route_type": (
                        "flood" if route in (0, 1) else "directed" if route in (2, 3) else "unknown"
                    ),
                }
                # A directed path can contain remaining destinations, and TRACE path bytes
                # carry measurements. The archived missing-path sentinel is ambiguous.
                if route in (0, 1) and packet_type != 9 and isinstance(path_len, int):
                    packet["observed_hop_count"] = path_len
                if isinstance(advert_prefix, str) and len(advert_prefix) == 4:
                    try:
                        header, path = bytes.fromhex(advert_prefix)
                    except ValueError:
                        pass
                    else:
                        # Plain flood advert with a valid path encoding and zero hashes.
                        # Local injection rows with synthetic zero RSSI were filtered above.
                        if header & 0x3F == 0x11 and path >> 6 < 3 and path & 0x3F == 0:
                            packet.update(observed_hop_count=0, direct_verified=True)
                packets.append(packet)
            self.cursor = high
            result["packets"] = packets
            result["packet_source"] = "openhop_archive"
            noise = None
            if "noise_floor" in optional_tables:
                noise = db.execute(
                    "SELECT timestamp,noise_floor_dbm FROM noise_floor ORDER BY id DESC LIMIT 1"
                ).fetchone()
            if (
                noise
                and noise[0] != self.last_noise_ts
                and now - 120 <= noise[0] <= now
                and number(noise[1])
                and noise[1] < 0
            ):
                result["values"]["noise_floor_dbm"] = noise[1]
                result.setdefault("observed_at", {})["noise_floor_dbm"] = noise[0]
                self.last_noise_ts = noise[0]
                result["sources"]["noise_floor_dbm"] = "openhop_archive"
            minute_end = int(now // 60) * 60
            if self.last_completed_minute != minute_end:
                # Count locally archived classifications, including each logged duplicate.
                # Empty intervals cannot establish that the upstream logger was running.
                counts = db.execute(
                    """SELECT count(*),count(DISTINCT nullif(lower(trim(packet_hash)),'')),
                    count(nullif(trim(packet_hash),'')),
                    CASE WHEN count(CASE WHEN is_duplicate IN (0,1) THEN 1 END)=count(*)
                         THEN sum(is_duplicate) END,
                    CASE WHEN count(CASE WHEN transmitted IN (0,1) THEN 1 END)=count(*)
                         THEN sum(transmitted) END,
                    sum(CASE WHEN drop_reason LIKE 'Policy blocked packet%' OR
                        drop_reason IN ('Unscoped flood policy disabled','Transport code not allowed to flood',
                                        'Marked do not retransmit') THEN 1 ELSE 0 END),
                    sum(CASE WHEN drop_reason LIKE 'FLOOD loop detected%' THEN 1 ELSE 0 END),
                    sum(CASE WHEN drop_reason LIKE 'Direct: not for us%' THEN 1 ELSE 0 END),
                    sum(CASE WHEN drop_reason LIKE 'Max flood hops limit reached%' OR
                                      drop_reason LIKE 'Path hop count at maximum%' THEN 1 ELSE 0 END)
                    FROM (
                    SELECT packet_hash,is_duplicate,transmitted,drop_reason FROM packets WHERE timestamp>=?
                    AND timestamp<? AND rssi<0 LIMIT 4097)""",
                    (minute_end - 60, minute_end),
                ).fetchone()
                if 0 < counts[0] <= 4096:
                    known = {
                        "archive_rx_per_min": counts[0],
                        "archive_duplicate_rx_per_min": counts[3],
                        "archive_forwarded_per_min": counts[4],
                        "archive_policy_suppressed_per_min": counts[5],
                        "archive_loop_suppressed_per_min": counts[6],
                        "archive_not_for_us_per_min": counts[7],
                        "archive_hop_limit_per_min": counts[8],
                    }
                    if counts[2] == counts[0]:
                        known["archive_unique_ids_per_min"] = counts[1]
                    # Group encoded nonempty flood paths entirely inside SQLite. Only
                    # the number of variants and concentration leave the archive.
                    path_counts = db.execute(
                        """SELECT count(*), sum(n), max(n) FROM (
                        SELECT original_path, count(*) AS n FROM packets WHERE
                        timestamp>=? AND timestamp<? AND rssi<0 AND route IN (0,1)
                        AND type!=9 AND json_valid(original_path) AND
                        CASE WHEN json_valid(original_path)
                             THEN json_type(original_path)='array' AND json_array_length(original_path)>0 END
                        GROUP BY original_path)""",
                        (minute_end - 60, minute_end),
                    ).fetchone()
                    if path_counts[0]:
                        known["archive_path_variants_per_min"] = path_counts[0]
                        known["archive_top_path_share_pct"] = 100 * path_counts[2] / path_counts[1]
                    result["topology"] = archive_topology(
                        db, minute_end - 60, minute_end, inventory="adverts" in optional_tables
                    )
                    for name, value in known.items():
                        if value is None:
                            continue
                        result["values"][name] = value
                        result["sources"][name] = "openhop_archive"
                        result.setdefault("observed_at", {})[name] = minute_end - 1
                self.last_completed_minute = minute_end
            if "adverts" in optional_tables and (
                self.last_neighbor_read is None or not 0 <= now - self.last_neighbor_read < 300
            ):
                count = db.execute(
                    """SELECT count(distinct lower(pubkey)) FROM adverts
                    WHERE is_repeater=1 AND last_seen BETWEEN ? AND ? AND length(pubkey)=64
                    AND pubkey NOT GLOB '*[^0-9a-fA-F]*'""",
                    (now - 86400, now),
                ).fetchone()[0]
                result["values"]["observed_repeaters"] = count
                result["sources"]["observed_repeaters"] = "openhop_archive"
                self.last_neighbor_read = now

            def verified(keys):
                if "adverts" not in optional_tables:
                    return keys
                found = set()
                for i in range(0, len(keys), 500):
                    part = keys[i:i + 500]
                    found.update(row[0] for row in db.execute(
                        f"""SELECT DISTINCT lower(pubkey) FROM adverts WHERE is_repeater=0
                            AND lower(pubkey) IN ({','.join('?' * len(part))})""", part))
                return [k for k in keys if k in found]

            direct = self.direct.update(db, now, high, verified)
            if direct is not None:
                result["values"]["direct_companions"] = direct
                result["sources"]["direct_companions"] = "openhop_archive"
        finally:
            db.close()

    def sample(self):
        values = host_values()
        result = {
            "timestamp": time.time(),
            "source": "host",
            "values": values,
            "sources": {name: "host" for name in values},
            "counters": {},
            "availability": {},
        }
        scoped = os.environ.get("MESH_EDGE_STATS_TOKEN_FILE")
        token = scoped or os.environ.get("MESH_EDGE_OPENHOP_TOKEN_FILE")
        if token:
            try:
                stats, counters, packets = (
                    read_stats(token, pilot=True) if scoped else read_stats(token)
                )
                now = result["timestamp"]
                if self.last_stats_poll is not None and 0 < now - self.last_stats_poll <= 90:
                    result["packets"] = [
                        p for p in packets if self.last_stats_poll < p["timestamp"] <= now
                    ][-512:]
                    result["packet_source"] = "openhop_stats"
                self.last_stats_poll = now
                result.update(counters=counters, counter_source="openhop_stats")
                values.update(stats)
                result["sources"].update({k: "openhop_stats" for k in stats})
                result["availability"]["stats"] = "available"
            except (OSError, ValueError, TypeError, http.client.HTTPException, AttributeError):
                result["availability"]["stats"] = "unavailable"
        else:
            result["availability"]["stats"] = "credential unavailable"
        try:
            self.archive_sample(result)
            result["availability"]["archive"] = "available"
        except (OSError, sqlite3.Error, TypeError, ValueError):
            result["availability"]["archive"] = "unavailable"
        return result


_collector = Collector()


def sample():
    return _collector.sample()
