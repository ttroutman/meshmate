"""Receive-only integration in the edge worker. This module has no RF or model client."""

from collections import Counter, deque
import json
from importlib.metadata import PackageNotFoundError, version
import math
from pathlib import Path
import re
import sqlite3
import time

from .diagnostics import percentiles
from .linkiq import correlate, observation_fields
from .linktest import LinkTest
from .linktest_store import LinkTestStore


def station_facts(db, stamp):
    """Use existing MeshDiag buckets, ending before the request. Never poll a radio."""
    now_minute = int(stamp // 60) * 60
    context = {}
    for metric, source, field in (("noise_floor_dbm", "openhop_archive", "noise_dbm"),
                                  ("tx_airtime_pct", "openhop_stats", "tx_airtime_pct")):
        rows = db.execute(
            """SELECT stamp,total/weight,latest,weight FROM diag_buckets WHERE metric=? AND
               source=? AND width=60 AND stamp>=? AND stamp<? AND weight>0 ORDER BY stamp""",
            (metric, source, now_minute - 300, now_minute),
        ).fetchall()
        if rows and 0 <= stamp - rows[-1][2] <= 120:
            context[field] = rows[-1][1]
        if field == "tx_airtime_pct" and len(rows) == 5 and all(45 <= r[3] <= 75 for r in rows):
            context["tx_airtime_5m"] = [r[1] for r in rows]
    # Count histogram observations, never average medians. Require 75% of
    # quarter-hour buckets on each of seven historical days, excluding today.
    midnight = int(stamp // 86400) * 86400
    first = midnight - 7 * 86400
    histogram, coverage = Counter(), Counter()
    for ts, hist in db.execute(
        """SELECT stamp,hist FROM diag_buckets WHERE width=900 AND metric='noise_floor_dbm'
           AND source='openhop_archive' AND stamp>=? AND stamp<? AND hist IS NOT NULL""",
        (first, midnight),
    ):
        counts = json.loads(hist)
        if counts:
            histogram.update(counts)
            coverage[(ts - first) // 86400] += 1
    if len(coverage) == 7 and min(coverage.values()) >= 72:
        context["noise_median_7d_dbm"] = percentiles(histogram)["p50"]
    return context


class Shadow:
    """Runs on the existing SQLite writer thread; public previews have no user history."""

    def __init__(self, db, settings, *, users=None, station_key=None, clock=time.time, facts=None):
        self.db, self.clock = db, clock
        self.store = LinkTestStore(db)
        self.worker = LinkTest(**settings)
        self.users = dict(users or {})
        self.station_key = station_key
        self.facts = facts
        self.previews = deque(maxlen=32)
        self.decisions = Counter()
        self.last_catalog = None
        self.archive_error = None
        self.last_prune = None

    def archive(self, batch):
        now = self.clock()
        catalog = batch.get("catalog")
        if catalog is not None:
            with self.db:
                self.store.merge_catalog(catalog, now)
            self.last_catalog = now
        for event in batch["events"]:
            # Full-key DM shadow is handled in the single native subscriber.
            # Two copies of the same request must not consume preview quotas twice.
            if (event.get("via") == "channel" and event.get("channel") == "#bot"
                    and event.get("public_channel") is True):
                self._preview(event, observation_fields(event["measurement"]))

    def native(self, event):
        key = event.get("public_key")
        if (event.get("type") != "linktest_shadow" or event.get("verified") is not True
                or not self.station_key or event.get("recipient_key") != self.station_key
                or key not in self.users):
            return
        obs = correlate(event)
        if obs is None:
            return
        dm = {**event, "via": "dm", "sender": self.users[key], "timestamp": event.get("received_at")}
        self._preview(dm, obs)

    def _preview(self, event, obs):
        ts, now = event.get("timestamp"), self.clock()
        if (type(ts) not in (int, float) or not math.isfinite(ts) or not 0 <= now - ts <= 90
                or obs is None):
            return
        # The reader strips noncommands. Keep a second gate before accessing
        # personal history, even when a caller supplies a malformed envelope.
        addressed, rest = self.worker.router._address(event.get("text", ""))
        cmd = rest.lower()
        if cmd not in {"ping", "path"} or (event["via"] == "channel" and not addressed):
            return
        key = event.get("public_key") if event["via"] == "dm" else None
        ctx = self.context(ts, key)
        result = self.worker.preview(event["text"], via=event["via"], sender=event["sender"],
                                     public_key=key, channel=event.get("channel"),
                                     public_channel=event.get("public_channel") is True,
                                     observation=obs, context=ctx)
        self.decisions[result.action] += 1
        if result.action == "preview":
            # Log the proposed body in short-lived memory; never build a
            # durable log of users, addresses, individual RF histories or chat.
            body = re.sub(r"^@\[[^\]]+\] ", "@[sender] ", result.text, count=1)
            self.previews.append((now, {"via": event["via"], "command": cmd,
                                        "would_send": body, "bytes": len(result.text.encode()),
                                        "rf_transmissions": 0}))
        if key and cmd == "ping" and result.action == "preview":
            with self.db:
                self.store.record_ping({**event, "type": "dm", "text": "PING"}, ts, now=now)

    def context(self, ts, key=None):
        now = self.clock()
        ctx = self.store.catalog(now)
        if self.last_catalog is None or not 0 <= now - self.last_catalog <= 360:
            ctx["repeaters_complete"] = False
        ctx["now"] = ts
        if self.facts:
            ctx.update(self.facts(self.db, ts))
        if key:
            ctx["history"] = self.store.history(key, ts)
            if self.facts:
                # Only use attempts actually handed to the transport following
                # LinkIQ's consent, and retain unsettled outcomes as unknown.
                rows = self.db.execute(
                    """SELECT t.state FROM delivery_transactions t JOIN live_verified_handoffs h USING(token)
                       JOIN link_consent c ON c.public_key=t.public_key
                       WHERE t.public_key=? AND t.created BETWEEN max(c.since,?-c.hours*3600) AND ?
                       ORDER BY t.created DESC,t.rowid DESC LIMIT 4""", (key, ts, ts),
                ).fetchall()
                ctx["acks"] = [{"ACKNOWLEDGED": True, "UNKNOWN_DELIVERY": False}.get(r[0]) for r in reversed(rows)]
        return ctx

    def maintain(self):
        now = self.clock()
        if self.last_prune is None or not 0 <= now - self.last_prune < 60:
            with self.db:
                self.store.prune(now)
            self.last_prune = now
        while self.previews and not 0 <= now - self.previews[0][0] < 300:
            self.previews.popleft()

    def status(self):
        self.maintain()
        return {"mode": "shadow", "decisions": dict(self.decisions),
                "recent": [row for _, row in self.previews], "archive_error": self.archive_error,
                "rf_transmissions": 0}


class ArchiveFeed:
    """Stateless callers can only advance from a server-held live cursor."""
    def __init__(self, archive, bot_name="<bot name>", clock=time.monotonic):
        self.archive, self.bot_name, self.clock = Path(archive), bot_name, clock
        self.cursor = self.polled = self.catalog_at = self.file_id = None
        self.version_checked = False

    def poll(self):
        from .linktest_archive import ArchiveReader

        if not self.version_checked:
            try:
                supported = version("openhop-repeater") == "1.1.5" and version("openhop-core") == "1.1.4"
            except PackageNotFoundError:
                supported = False
            if not supported:
                raise ValueError("archive provenance requires openHop Repeater 1.1.5 and Core 1.1.4")
            self.version_checked = True
        now = self.clock()
        path = self.archive.resolve()
        info = path.stat()
        file_id = info.st_dev, info.st_ino
        db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.1)
        try:
            db.execute("PRAGMA query_only=ON")
            reader = ArchiveReader(db, bot_name=self.bot_name)
            if self.polled is None or file_id != self.file_id or not 0 <= now - self.polled <= 90:
                self.cursor = reader.high_water()
                self.catalog_at = None
            cursor, events = reader.read(self.cursor)
            batch = {"events": events}
            if self.catalog_at is None or not 0 <= now - self.catalog_at < 300:
                batch["catalog"] = reader.catalog()
                self.catalog_at = now
            self.cursor, self.polled, self.file_id = cursor, now, file_id
            return batch
        finally:
            db.close()
