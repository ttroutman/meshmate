"""Privacy-scoped link-test storage on the existing WYWO connection.

The caller authenticates opt-ins and supplies the normalized DM from the local
receive adapter or the verified ArchiveReader catalog. No radio, archive scans,
message bodies, endpoint positions, raw frame IDs, or per-user ACKs live here.
"""

import hashlib
import re
from contextlib import contextmanager
from statistics import median

from .linkiq import correlate, number
from .linktest_facts import _name, catalog_route_digest


HISTORY_SECONDS = 30 * 86400
INFRA_SECONDS = 86400
MAX_PINGS = 1024  # per consenting identity; retain the newest accepted observations
MAX_USERS = 10
MAX_REPEATERS = 512
MAX_PREFIXES = 1536
MAX_GAPS = 16
_KEY = re.compile("[0-9a-f]{64}")
_PREFIX = re.compile("(?:[0-9a-f]{2}){1,3}")


def _key(value):
    return isinstance(value, str) and _KEY.fullmatch(value) is not None


def _time(value):
    if number(value, 1, 4102444800) is None:
        raise ValueError("expected Unix seconds")
    return value


class LinkTestStore:
    def __init__(self, db):
        self.db = db
        # Individual statements preserve any surrounding transaction.
        for ddl in (
            """CREATE TABLE IF NOT EXISTS linktest_consent(
                public_key TEXT PRIMARY KEY, since REAL NOT NULL)""",
            """CREATE TABLE IF NOT EXISTS linktest_pings(
                public_key TEXT NOT NULL, packet BLOB NOT NULL, observed REAL NOT NULL,
                hops INTEGER NOT NULL, path TEXT NOT NULL, snr REAL, profile_digest BLOB,
                route_digest BLOB,
                PRIMARY KEY(public_key,packet))""",
            "CREATE INDEX IF NOT EXISTS linktest_ping_age ON linktest_pings(public_key,observed)",
            """CREATE TABLE IF NOT EXISTS linktest_repeaters(
                public_key TEXT PRIMARY KEY, name TEXT, lat REAL, lon REAL, seen REAL NOT NULL)""",
            "CREATE TABLE IF NOT EXISTS linktest_collisions(prefix TEXT PRIMARY KEY)",
            "CREATE TABLE IF NOT EXISTS linktest_advert_counts(public_key TEXT PRIMARY KEY, n INTEGER NOT NULL)",
            """CREATE TABLE IF NOT EXISTS linktest_advert_gaps(public_key TEXT NOT NULL,
               start REAL NOT NULL, end REAL NOT NULL, PRIMARY KEY(public_key,end))""",
            """CREATE TABLE IF NOT EXISTS linktest_catalog_state(
                id INTEGER PRIMARY KEY CHECK(id=1), sampled REAL NOT NULL, complete INTEGER NOT NULL)""",
        ):
            db.execute(ddl)
        if "route_digest" not in {r[1] for r in db.execute("PRAGMA table_info(linktest_pings)")}:
            db.execute("ALTER TABLE linktest_pings ADD COLUMN route_digest BLOB")

    @contextmanager
    def _atomic(self):
        # Keep Python sqlite3's caller-owned transaction semantics. SAVEPOINT
        # alone would commit implicitly upon RELEASE in a fresh "with db" block.
        if self.db.isolation_level is not None and not self.db.in_transaction:
            self.db.execute("BEGIN")
        self.db.execute("SAVEPOINT linktest_write")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK TO linktest_write")
            raise
        finally:
            self.db.execute("RELEASE linktest_write")

    def opt_in(self, key, now):
        """Apply an explicit 30-day opt-in prospectively. Coarse LinkIQ consent is independent."""
        _time(now)
        if not _key(key):
            raise ValueError("full lowercase public key required")
        with self._atomic():
            if self.db.execute("SELECT 1 FROM linktest_consent WHERE public_key=?", (key,)).fetchone():
                return True
            cursor = self.db.execute(
                """INSERT OR IGNORE INTO linktest_consent SELECT ?,? WHERE
                   (SELECT count(*) FROM linktest_consent) < ?""", (key, now, MAX_USERS))
            if not cursor.rowcount:
                raise ValueError("link-test participant roster is full")
            return True

    def revoke(self, key):
        if not _key(key):
            raise ValueError("full lowercase public key required")
        with self._atomic():
            self.db.execute("DELETE FROM linktest_consent WHERE public_key=?", (key,))
            self.db.execute("DELETE FROM linktest_pings WHERE public_key=?", (key,))

    def record_ping(self, dm, observed_at, *, now):
        """Record one routed canonical ping after its verified per-frame join, once."""
        _time(now)
        if (not isinstance(dm, dict) or dm.get("type") != "dm" or dm.get("verified") is not True
                or not _key(dm.get("public_key")) or not isinstance(dm.get("text"), str)
                or dm["text"].strip().upper() not in {"PING", "LLM PING"}
                or number(observed_at, 1, now) is None or observed_at <= now - HISTORY_SECONDS):
            return False
        obs = correlate(dm)
        if obs is None or (obs.route != "direct" and (obs.route != "relayed" or not obs.path_hashes)):
            return False
        key = dm["public_key"]
        packet = hashlib.sha256(dm["packet_id"].encode()).digest()
        # Free-form radio-profile labels never become stored personal data.
        profile = (hashlib.sha256(obs.profile.encode()).digest()
                   if isinstance(obs.profile, str) and 0 < len(obs.profile) <= 128
                   and obs.profile.isascii() else None)
        with self._atomic():
            if not self.db.execute("SELECT 1 FROM linktest_consent WHERE public_key=? AND since<=?",
                                   (key, observed_at)).fetchone():
                return False
            proof = None
            if obs.path_hashes:
                state = self.db.execute("SELECT sampled FROM linktest_catalog_state WHERE id=1").fetchone()
                if state and 0 <= observed_at - state[0] <= 360:
                    proof = catalog_route_digest(obs.path_hashes, self.catalog(observed_at))
            cursor = self.db.execute(
                "INSERT OR IGNORE INTO linktest_pings VALUES(?,?,?,?,?,?,?,?)",
                (key, packet, observed_at, obs.hops or 0, ",".join(obs.path_hashes), obs.snr,
                 profile, bytes.fromhex(proof) if proof else None))
            if not cursor.rowcount:
                return False
            self.db.execute(
                """DELETE FROM linktest_pings WHERE rowid IN (
                   SELECT rowid FROM linktest_pings WHERE public_key=?
                   ORDER BY observed DESC,packet DESC LIMIT -1 OFFSET ?)""", (key, MAX_PINGS))
            return True

    def history(self, key, now):
        _time(now)
        if not _key(key):
            return []
        rows = self.db.execute(
            """SELECT observed,hops,path,snr,profile_digest,route_digest FROM linktest_pings JOIN linktest_consent
               USING(public_key) WHERE public_key=? AND observed>=since AND observed>? AND observed<=?
               ORDER BY observed,packet""", (key, now - HISTORY_SECONDS, now))
        return [dict(observed_at=ts, route="relayed" if hops else "direct", hops=hops,
                     path_hashes=path.split(",") if path else [], snr_db=snr,
                     profile_digest=profile.hex() if profile else None,
                     route_digest=proof.hex() if proof else None)
                for ts, hops, path, snr, profile, proof in rows]

    def merge_catalog(self, snapshot, now):
        """Replace the last verified advert snapshot; counters alone never establish cadence."""
        _time(now)
        roster = snapshot.get("repeaters") if isinstance(snapshot, dict) else None
        blocked = snapshot.get("ambiguous_prefixes") if isinstance(snapshot, dict) else None
        valid = (isinstance(roster, dict) and len(roster) <= MAX_REPEATERS
                 and isinstance(blocked, (list, tuple)) and len(blocked) <= MAX_PREFIXES
                 and all(isinstance(p, str) and _PREFIX.fullmatch(p) for p in blocked))
        complete = valid and snapshot.get("repeaters_complete") is True
        rows = {}
        counts = {}
        if valid:
            for key, record in roster.items():
                if not _key(key) or not isinstance(record, dict):
                    complete = False
                    continue
                seen = number(record.get("last_seen"), 1, now)
                if seen is None:
                    complete = False
                    continue
                if seen <= now - INFRA_SECONDS:
                    # An older participant can still share a prefix with an active one.
                    # Keep only its non-identifying collision veto when there is overlap.
                    continue
                name = _name(record)
                pos = record.get("position")
                lat = lon = None
                if name and isinstance(pos, (list, tuple)) and len(pos) == 2:
                    lat, lon = number(pos[0], -90, 90), number(pos[1], -180, 180)
                rows[key] = (name, lat, lon, seen)
                n = record.get("advert_count")
                if type(n) is int and 1 <= n < 2**63:
                    counts[key] = n
        veto = set(blocked) if valid else set()
        if valid:
            # Veto a known collision involving an expired advert without retaining its key.
            prior = {key[:n] for key in roster if _key(key) and key not in rows for n in (2, 4, 6)}
            veto.update(key[:n] for key in rows for n in (2, 4, 6) if key[:n] in prior)
        with self._atomic():
            current = {row[0]: tuple(row[1:]) for row in self.db.execute(
                "SELECT public_key,name,lat,lon,seen FROM linktest_repeaters")}
            self._record_advert_intervals(current, rows, counts, complete, now)
            self.db.executemany("DELETE FROM linktest_repeaters WHERE public_key=?",
                                ((key,) for key in current.keys() - rows.keys()))
            self.db.executemany("INSERT OR REPLACE INTO linktest_repeaters VALUES(?,?,?,?,?)",
                                ((key, *values) for key, values in rows.items() if current.get(key) != values))
            existing = {r[0] for r in self.db.execute("SELECT prefix FROM linktest_collisions")}
            self.db.executemany("DELETE FROM linktest_collisions WHERE prefix=?", ((p,) for p in existing - veto))
            self.db.executemany("INSERT INTO linktest_collisions VALUES(?)", ((p,) for p in veto - existing))
            self.db.execute("INSERT OR REPLACE INTO linktest_catalog_state VALUES(1,?,?)", (now, int(complete)))

    def _record_advert_intervals(self, current, rows, counts, complete, now):
        previous = self.db.execute("SELECT sampled,complete FROM linktest_catalog_state WHERE id=1").fetchone()
        prior_counts = dict(self.db.execute("SELECT public_key,n FROM linktest_advert_counts"))
        continuous = complete and previous and previous[1] and 0 < now - previous[0] <= 360
        self.db.execute("DELETE FROM linktest_advert_gaps WHERE start<=? OR end>?", (now-INFRA_SECONDS, now))
        reset = prior_counts.keys() - counts.keys()
        for key, n in counts.items():
            old = prior_counts.get(key)
            if old is None or key not in current:
                continue
            start, end = current[key][-1], rows[key][-1]
            if n < old or end < start or (n == old and start != end):
                reset.add(key)
            # openHop increases n and writes the timestamp together. A jump
            # skips observations. Never estimate individual times from it.
            if continuous and n == old + 1 and start <= previous[0] < end and start < end:
                self.db.execute("INSERT OR IGNORE INTO linktest_advert_gaps VALUES(?,?,?)", (key, start, end))
                self.db.execute("""DELETE FROM linktest_advert_gaps WHERE rowid IN (
                    SELECT rowid FROM linktest_advert_gaps WHERE public_key=?
                    ORDER BY end DESC LIMIT -1 OFFSET ?)""", (key, MAX_GAPS))
        self.db.executemany("DELETE FROM linktest_advert_gaps WHERE public_key=?", ((key,) for key in reset))
        self.db.executemany("DELETE FROM linktest_advert_counts WHERE public_key=?",
                            ((key,) for key in prior_counts.keys() - counts.keys()))
        self.db.executemany("INSERT OR REPLACE INTO linktest_advert_counts VALUES(?,?)",
                            ((key, n) for key, n in counts.items() if prior_counts.get(key) != n))

    def catalog(self, now):
        _time(now)
        roster = {}
        blocked = {row[0] for row in self.db.execute("SELECT prefix FROM linktest_collisions")}
        expired_prefixes = set()
        for key, name, lat, lon, seen in self.db.execute(
                "SELECT public_key,name,lat,lon,seen FROM linktest_repeaters"):
            if not now - INFRA_SECONDS < seen <= now:
                expired_prefixes.update(key[:n] for n in (2, 4, 6))
                continue
            record = {"last_seen": seen}
            if name:
                record["name"] = name
            if lat is not None and lon is not None:
                record["position"] = [lat, lon]
            roster[key] = record
        blocked.update(key[:n] for key in roster for n in (2, 4, 6) if key[:n] in expired_prefixes)
        intervals = {}
        for key, gap in self.db.execute("SELECT public_key,end-start FROM linktest_advert_gaps WHERE start>? AND end<=?",
                                        (now-INFRA_SECONDS, now)):
            if key in roster:
                intervals.setdefault(key, []).append(gap)
        for key, gaps in intervals.items():
            if len(gaps) >= 5:
                roster[key]["usual_gap_seconds"] = median(gaps)
        state = self.db.execute("SELECT complete,sampled FROM linktest_catalog_state WHERE id=1").fetchone()
        complete = bool(state and state[0] and now - INFRA_SECONDS < state[1] <= now)
        return {"repeaters": roster, "ambiguous_prefixes": sorted(blocked), "repeaters_complete": complete}

    def prune(self, now):
        _time(now)
        with self._atomic():
            self.db.execute("DELETE FROM linktest_pings WHERE observed<=? OR observed>?", (now-HISTORY_SECONDS, now))
            # Preserve collision uncertainty after physically removing expired infrastructure keys.
            count = self.db.execute("DELETE FROM linktest_repeaters WHERE seen<=? OR seen>?",
                                    (now-INFRA_SECONDS, now)).rowcount
            if count:
                self.db.execute("UPDATE linktest_catalog_state SET complete=0 WHERE complete=1")
                self.db.execute("DELETE FROM linktest_advert_counts WHERE public_key NOT IN (SELECT public_key FROM linktest_repeaters)")
            self.db.execute("DELETE FROM linktest_advert_gaps WHERE start<=? OR end>?", (now-INFRA_SECONDS, now))
            self.db.execute("DELETE FROM linktest_catalog_state WHERE sampled<=? OR sampled>?",
                            (now-INFRA_SECONDS, now))
            self.db.execute("DELETE FROM linktest_collisions WHERE NOT EXISTS (SELECT 1 FROM linktest_catalog_state)")
