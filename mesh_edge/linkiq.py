"""Deterministic RF interpretation and coarse, consented statistics."""

import hashlib
import math
import re
from collections import Counter
from dataclasses import dataclass

from .wywo import PAYLOAD_BYTES, printable


@dataclass(frozen=True)
class Observation:
    route: str
    hops: int | None
    snr: float | None
    rssi: float | None
    profile: str | None
    path_hashes: tuple[str, ...] = ()


def number(value, low, high):
    if type(value) in (int, float) and low <= value <= high and math.isfinite(value):
        return float(value)
    return None


def correlate(dm):
    obs = dm.get("observation")
    if not isinstance(obs, dict) or obs.get("verified") is not True:
        return None
    if dm.get("ambiguous") or obs.get("ambiguous"):
        return None
    # A packet hash may survive several physical RF copies. The adapter must
    # bind this DM to the specific local reception used for these readings.
    for field in ("packet_id", "reception_id", "request_id", "public_key"):
        if not printable(dm.get(field), 128) or dm[field] != obs.get(field):
            return None
    return observation_fields(obs)


def observation_fields(obs):
    """Validate RF fields after the caller establishes their reception provenance."""
    route = obs.get("route")
    hops = obs.get("hops")
    if hops is not None and (type(hops) is not int or not 0 <= hops <= 63):
        return None
    if route == "direct" and hops not in (None, 0):
        return None
    if route == "relayed" and hops == 0:
        return None
    if route == "unknown" and hops is not None:
        return None
    if route not in ("direct", "relayed", "unknown"):
        return None
    path = obs.get("path_hashes")
    if path is not None:
        if (route != "relayed" or not isinstance(path, list) or not path
                or len(path) != hops or not all(isinstance(h, str) for h in path)):
            return None
        width = len(path[0])
        if (width not in (2, 4, 6) or width * hops > 128
                or not all(len(h) == width and re.fullmatch("[0-9a-fA-F]+", h) for h in path)):
            return None
    return Observation(
        route,
        hops,
        number(obs.get("snr_db"), -128, 127),
        number(obs.get("rssi_dbm"), -255, 0),
        obs.get("profile"),
        tuple(item.lower() for item in path or ()),
    )


def margin(obs, reference):
    if (
        not isinstance(reference, dict)
        or not obs.profile
        or obs.profile != reference.get("profile")
    ):
        return None
    if obs.route != "direct" or obs.snr is None or not printable(reference.get("source"), 256):
        return None
    ref = number(reference.get("reference_db"), -128, 127)
    uncertainty = number(reference.get("uncertainty_db"), 0, 128)
    moderate = number(reference.get("moderate_db"), 0, 128)
    comfortable = number(reference.get("comfortable_db"), 0, 128)
    if None in (ref, uncertainty, moderate, comfortable) or moderate >= comfortable:
        return None
    estimate = obs.snr - ref
    lower, upper = estimate - uncertainty, estimate + uncertainty
    if lower >= comfortable:
        category = "comfortable"
    elif lower >= moderate and upper < comfortable:
        category = "moderate"
    elif upper < moderate:
        category = "marginal"
    else:
        category = "uncertain"
    return estimate, category


def percentile(histogram, fraction):
    """Interpolate ranks in a weighted 1 dB histogram."""
    total = sum(histogram.values())
    if not total:
        return None
    position = fraction * (total - 1)
    cumulative = 0
    lower = None
    for value, count in sorted(histogram.items()):
        cumulative += count
        if lower is None and cumulative > math.floor(position):
            lower = value
        if cumulative > math.ceil(position):
            return lower + (value - lower) * (position % 1)


GRADE = {"comfortable": "strong", "moderate": "fair", "marginal": "weak"}
RESET = "Reset Path on my contact"
# A reading is one direction only. Said in the words of someone who has no reason to know that.
CAVEAT = "How you hear me may differ."
# Sentence openings that say which kind of reply this is. tools/evaluate.py and
# tools/evaluate_ai.py recognize replies by them.
UNTIED = "I got your message, but no signal reading"
HIDDEN = "I can't tell"
NO_ADVICE = "No advice yet"
DIRECT = "I hear you directly"
RELAYED = "Your message"
RELAYED_ADVICE = "You reached me"
ONE_READING = "On this one reading your signal is"
# What holds for any antenna. Given as the general rule, never as a verdict on a reading.
GENERAL = "In general: antenna higher, upright, in the clear."
WEAK_ADVICE = ONE_READING + " weak"


def fit(*candidates, limit=PAYLOAD_BYTES):
    """The first wording that fits one reply. Longer, clearer wordings are listed first."""
    for text in candidates:
        if len(text.encode()) <= limit:
            return text
    return candidates[-1]


def span(hours):
    """A retention window as people say it: 168 is "7 days", 24 stays "24h"."""
    return f"{hours // 24} days" if hours >= 48 and hours % 24 == 0 else f"{hours}h"


def margin_words(value):
    """A margin over the reference, in words.

    Rounded down, so one reference never reads as two different limits. A reading at
    or under the reference was still decoded, so it is called the edge, never "below".
    """
    whole = math.floor(value)
    return ("at the very edge of what I can read" if whole < 1
            else f"about {whole} dB above the faintest I can read")


def graded(obs, reference):
    """A direct reading against the commissioned reference: (word or None, margin in words). None without one.

    Only the sender's own transmission is graded (RF_MEASUREMENT_SEMANTICS.md). An
    interval that straddles a threshold gets the margin and no word.
    """
    estimate = margin(obs, reference)
    if not estimate:
        return None
    value, category = estimate
    return GRADE.get(category), margin_words(value)


def assess(command, obs, reference):
    """One reply for LINK, LINK PATH or LINK ADVICE: what was measured, whose signal it is, what to do next."""
    if obs is None:
        return f"{UNTIED} came with it. That happens now and then. Send {command} again."
    if obs.route == "unknown":
        # A DM sent over a saved path arrives with the path used up, so what was heard
        # last may be the sender or a repeater. Only a flood, which Reset Path causes,
        # shows which.
        if command == "LINK PATH":
            return f"I can't see the route: a DM over a saved path arrives without it. {RESET}, then send LINK PATH."
        if command == "LINK ADVICE":
            return (f"{NO_ADVICE}: over a saved path {HIDDEN} if I heard you or a repeater. "
                    f"{RESET}, then LINK ADVICE.")
        measured = (f" (SNR {obs.snr:+.1f} dB)" if obs.snr is not None
                    else f" (RSSI {obs.rssi:g} dBm)" if obs.rssi is not None else "")
        return fit(f"{HIDDEN} if I heard you or a repeater{measured}: a saved path was used. {RESET}, then LINK.",
                   f"{HIDDEN} if I heard you or a repeater: this DM used a saved path. {RESET}, then send LINK.")
    if obs.route == "relayed":
        one = obs.hops == 1
        count = None if obs.hops is None else "1 repeater" if one else f"{obs.hops} repeaters"
        if command == "LINK PATH":
            ids = "shown by the start of its ID" if one else "each shown by the start of its ID"
            for shown in range(len(obs.path_hashes), 0, -1):
                remaining = len(obs.path_hashes) - shown
                more = f" > +{remaining} more" if remaining else ""
                text = (f"Route: you > {' > '.join(obs.path_hashes[:shown])}{more} > me. "
                        f"{count or 'Relayed'}, {ids}. Names are not looked up.")
                if len(text.encode()) <= PAYLOAD_BYTES:
                    return text
            return (f"{RELAYED} came through {count}. Their IDs were not recorded." if count
                    else f"{RELAYED} was relayed. The repeaters were not recorded.")
        if command == "LINK ADVICE":
            via = f"through {count}" if count else "by relay"
            return fit(f"{RELAYED_ADVICE} {via}, so I never heard your own radio and can't judge it. "
                       "That is how a mesh should work.",
                       f"{RELAYED_ADVICE} {via}, so I can't judge your own signal. That is how a mesh should work.")
        came = f"{RELAYED} came through {count}." if count else f"{RELAYED} was relayed."
        if obs.snr is not None:
            who = "it" if one else "the last one" if count else "the last repeater"
            last = f" ({obs.path_hashes[-1]})" if obs.path_hashes else ""
            heard = f"at SNR {obs.snr:+.1f} dB: that is its signal, not yours."
            return fit(f"{came} I heard {who}{last} {heard}", f"{came} I heard {who} {heard}")
        return f"{came} I can only measure the last repeater, not your own signal."
    if command == "LINK PATH":
        return "Direct: this message reached me with no repeater in between."
    estimate = margin(obs, reference)
    if command == "LINK ADVICE":
        if estimate and estimate[1] == "marginal":
            return f"{WEAK_ADVICE}. Try the antenna higher, upright, with a clearer view. Then Reset Path and LINK."
        word = GRADE.get(estimate[1]) if estimate else None
        if word == "strong":
            return f"{ONE_READING} strong: nothing to fix. LINK ON logs your signal over time (it asks first)."
        if word:
            return (f"{ONE_READING} {word}: it works, and a better antenna spot would help. "
                    "LINK ON logs it over time.")
        # No grade, so nothing is said about this reading's quality. The rule is the general one.
        measured = f", SNR {obs.snr:+.1f} dB" if obs.snr is not None else ""
        more = "LINK ON logs readings to compare"
        return fit(f"{DIRECT}{measured}. {GENERAL} {more} spots.", f"{DIRECT}{measured}. {GENERAL} {more}.",
                   f"{DIRECT}. {GENERAL} {more} spots.")
    if obs.snr is None and obs.rssi is None:
        return f"{DIRECT}, with no repeater in between. No signal reading came with this message."
    snr = f"SNR {obs.snr:+.1f} dB" if obs.snr is not None else ""
    rssi = f"RSSI {obs.rssi:g} dBm" if obs.rssi is not None else ""
    grade = graded(obs, reference)
    if grade:
        word, room = grade
        kind = f"{word} signal, " if word else ""
        return fit(f"{DIRECT}: {kind}{snr}, {room}. {CAVEAT}", f"{DIRECT}: {kind}{snr}, {room}.")
    numbers = ", ".join(filter(None, (snr, rssi)))
    return fit(f"{DIRECT}, no repeater. {numbers} (higher = stronger). {CAVEAT}",
               f"{DIRECT}, no repeater. {numbers} (higher = stronger).")


SCHEMA = """
CREATE TABLE IF NOT EXISTS link_consent (
    public_key TEXT PRIMARY KEY, hours INTEGER NOT NULL, since REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS link_metric_buckets (
    public_key TEXT NOT NULL, hour INTEGER NOT NULL, metric TEXT NOT NULL,
    bin INTEGER NOT NULL, n INTEGER NOT NULL,
    PRIMARY KEY(public_key,hour,metric,bin)
);
CREATE TABLE IF NOT EXISTS link_seen (
    public_key TEXT NOT NULL, hour INTEGER NOT NULL, digest BLOB NOT NULL,
    PRIMARY KEY(public_key,digest)
);
"""


class LinkIQ:
    def __init__(self, db, config):
        from .linktest_store import LinkTestStore

        self.db = db
        self.config = config
        db.executescript(SCHEMA)
        self.linktest = LinkTestStore(db)

    def enable(self, key, now):
        consent = self.consent(key)
        if consent:
            if self.config.link_hours <= consent["hours"]:
                self.db.execute("UPDATE link_consent SET hours=? WHERE public_key=?",
                                (self.config.link_hours, key))
                return
            # Apply a longer newly accepted retention window prospectively.
            self._clear_coarse_history(key)
        self.db.execute(
            "INSERT OR REPLACE INTO link_consent VALUES(?,?,?)", (key, self.config.link_hours, now)
        )

    def disable(self, key):
        self.linktest.revoke(key)
        self._clear_coarse_history(key)

    def _clear_coarse_history(self, key):
        for table in ("link_consent", "link_metric_buckets", "link_seen"):
            self.db.execute(f"DELETE FROM {table} WHERE public_key=?", (key,))

    def consent(self, key):
        return self.db.execute("SELECT * FROM link_consent WHERE public_key=?", (key,)).fetchone()

    def add(self, key, hour, metric, value):
        self.db.execute(
            """
            INSERT INTO link_metric_buckets VALUES(?,?,?,?,1)
            ON CONFLICT(public_key,hour,metric,bin) DO UPDATE SET n=n+1
        """,
            (key, hour, metric, value),
        )

    def observe(self, dm, obs, now):
        if obs is None or obs.route not in {"direct", "relayed", "unknown"}:
            return
        key = dm["public_key"]
        consent = self.consent(key)
        if not consent:
            return
        observed = dm.get("timestamp", dm.get("received_at", now))
        if type(observed) not in (int, float) or not consent["since"] <= observed <= now:
            return
        hour = int(observed) // 3600 * 3600
        if hour <= now - min(consent["hours"], self.config.link_hours) * 3600:
            return
        digest = hashlib.sha256(dm["packet_id"].encode()).digest()
        # Cap per-recipient dedup memory on flash under repeated valid commands.
        count = self.db.execute(
            "SELECT count(*) FROM link_seen WHERE public_key=?", (key,)
        ).fetchone()[0]
        if count >= 1024:
            return
        if not self.db.execute(
            "INSERT OR IGNORE INTO link_seen VALUES(?,?,?)", (key, hour, digest)
        ).rowcount:
            return
        self.add(key, hour, obs.route, 0)
        if obs.hops is not None:
            self.add(key, hour, "hops", obs.hops)
        if obs.route == "direct":
            for metric, value in (("snr", obs.snr), ("rssi", obs.rssi)):
                if value is not None:
                    self.add(key, hour, metric, round(value))

    def record_ack(self, key, success, now, attempted_at=None):
        consent = self.consent(key)
        attempted_at = now if attempted_at is None else attempted_at
        if not consent or not consent["since"] <= attempted_at <= now:
            return
        hour = int(attempted_at) // 3600 * 3600
        if hour > now - 3600 * min(consent["hours"], self.config.link_hours):
            self.add(key, hour, "ack", int(success))

    def prune(self, now):
        self.linktest.prune(now)
        # Expire an entire hour at its earliest possible expiry; never retain the
        # last sample of the bucket an extra hour. Handle clocks moving backward.
        for table in ("link_metric_buckets", "link_seen"):
            self.db.execute(
                f"""
                DELETE FROM {table} WHERE hour>? OR hour<=? - 3600 * COALESCE((
                    SELECT min(hours,?) FROM link_consent c WHERE c.public_key={table}.public_key
                ),0)
            """,
                (now, now, self.config.link_hours),
            )

    def statistics(self, key):
        bins = {}
        for metric, value, n in self.db.execute(
            """
            SELECT metric, bin, sum(n) FROM link_metric_buckets WHERE public_key=?
            GROUP BY metric, bin
        """,
            (key,),
        ):
            bins.setdefault(metric, Counter())[value] = n

        snr = bins.get("snr", {})
        ack = bins.get("ack", {})
        return dict(
            direct=sum(bins.get("direct", {}).values()),
            relayed=sum(bins.get("relayed", {}).values()),
            unknown=sum(bins.get("unknown", {}).values()),
            snr_n=sum(snr.values()),
            snr=percentile(snr, 0.5),
            snr_p10=percentile(snr, 0.1),
            snr_p90=percentile(snr, 0.9),
            rssi_n=sum(bins.get("rssi", {}).values()),
            rssi=percentile(bins.get("rssi", {}), 0.5),
            hops=dict(bins.get("hops", {})),
            ack_attempts=sum(ack.values()),
            ack_success=ack.get(1, 0),
        )

    def direct_comparison(self, key, now, hours):
        """Compare sampled direct SNR in equal early/late windows, never infer delivery or coverage."""
        # Only fully elapsed hour buckets can be assigned to equal-duration
        # windows without splitting a histogram. Consent pruning may shorten
        # the early window. Count its actual samples and distinct sampled hours.
        end = int(now) // 3600 * 3600
        half = hours // 2 * 3600
        before, after = Counter(), Counter()
        sampled = [set(), set()]
        for hour, value, count in self.db.execute(
            """SELECT hour,bin,n FROM link_metric_buckets
               WHERE public_key=? AND metric='snr' AND hour>=? AND hour<?""",
            (key, end - 2 * half, end),
        ):
            later = hour >= end - half
            (after if later else before)[value] += count
            sampled[later].add(hour)
        if min(len(s) for s in sampled) < 2 or min(sum(before.values()), sum(after.values())) < 5:
            return None
        return percentile(before, .5), percentile(after, .5), sum(before.values()), sum(after.values())

    def advice(self, key, obs):
        reference = self.config.snr_reference
        default = assess("LINK ADVICE", obs, reference)
        if not self.consent(key):
            return default
        direct = obs is not None and obs.route == "direct"
        estimate = margin(obs, reference) if direct else None
        if estimate and estimate[1] == "marginal":
            return default
        h = self.statistics(key)
        if estimate and estimate[1] == "comfortable" and h["ack_attempts"] >= 3 and not h["ack_success"]:
            return (f"I hear you well, but none of my {h['ack_attempts']} replies were confirmed. "
                    f"You may hear me poorly: try {RESET}.")
        if h["snr_n"] >= 5:
            # The middle of the person's own direct readings, in whole dB as they are stored.
            low, high = h["snr_p10"], h["snr_p90"]
            lo, hi = round(low), round(high)
            usual = f"about {lo:+d} dB" if lo == hi else f"{lo:+d} to {hi:+d} dB"
            count = h["snr_n"]
            if not direct:
                return f"No direct reading this time. Most of your {count} earlier direct readings were {usual}."
            if high - low <= 1:
                return f"Steady: most of your {count} direct readings were {usual}. {CAVEAT}"
            most = f"Most of your {count} direct readings were {usual}."
            if obs.snr is None:
                return f"{most} To compare antenna spots, test one change at a time."
            # Where this reading stands among them. It is one of them, so nothing is called
            # earlier or later. At or beyond either end of the range is said, and what to do.
            now = round(obs.snr)
            if now >= high:
                return fit(f"SNR {now:+d} dB now: among your best. {most} Keep this setup.",
                           f"SNR {now:+d} dB now: among your best. {most}")
            if now <= low:
                return fit(f"SNR {now:+d} dB now: among your weakest. {most} Try another spot.",
                           f"SNR {now:+d} dB now: among your weakest. {most}")
            return fit(f"SNR {now:+d} dB now: typical for you. {most} Test one change at a time.",
                       f"SNR {now:+d} dB now: typical for you. {most}")
        if direct:
            # History is already on, so pointing at LINK ON would send the user in a circle.
            # A LINK over a saved path says how to get a direct reading, so this need not.
            return f"{GENERAL} I rank each reading once your log has 5 direct ones ({h['snr_n']} so far)."
        return default

    def history(self, key, now):
        consent = self.consent(key)
        if not consent:
            return "Link history (a log of how I hear you) is off. LINK ON says what it saves and asks first."
        h = self.statistics(key)
        hours = min(self.config.link_hours, consent["hours"])
        heard = h["direct"] + h["relayed"] + h["unknown"]
        msgs = "1 msg" if heard == 1 else f"{heard} msgs"

        def routes(relayed, unknown):
            return (f"({h['direct']} direct, {h['relayed']} {relayed}"
                    + (f", {h['unknown']} {unknown})." if h["unknown"] else ")."))

        # "Unknown" is a DM that came over a saved path, or whose route could not be read.
        head = f"{span(hours)}: {msgs} from you {routes('via repeaters', 'route unknown')}"
        plain = f"{span(hours)}: {msgs} {routes('via repeaters', 'unknown')}"
        brief = f"{span(hours)}: {msgs} {routes('relayed', 'unknown')}"
        # A confirmed reply is one whose ACK came back: it reached the handset.
        acks = f" {h['ack_success']} of {h['ack_attempts']} replies confirmed." if h["ack_attempts"] else ""
        comparison = self.direct_comparison(key, now, hours)
        compact = ()
        if comparison:
            old, new, old_n, new_n = comparison
            change = f"{old:+g} dB earlier, {new:+g} dB lately ({old_n} and {new_n} readings)."
            trend = f" Typical direct SNR {change}"
            # The comparison answers "has my link changed", so the route counts give way before it does.
            short = f"{span(hours)}: {msgs}, {h['direct']} direct."
            compact = (short + acks + f" Typical direct SNR {change}", short + f" Typical direct SNR {change}")
        elif h["snr_n"] >= 3:
            trend = f" Typical direct SNR {h['snr']:+g} dB ({h['snr_n']} readings)."
        elif h["rssi_n"] >= 3:
            trend = f" Typical direct RSSI {h['rssi']:g} dBm ({h['rssi_n']} readings)."
        else:
            trend = " No trend yet: fewer than 3 direct readings."
        # The typical value is the median. The ACK count always stays under the 120-byte
        # limit, even for a busy database. The direct distribution remains available
        # through LINK ADVICE.
        return fit(head + acks + trend, plain + acks + trend, brief + acks + trend, *compact,
                   head + acks, plain + acks, brief + acks)
