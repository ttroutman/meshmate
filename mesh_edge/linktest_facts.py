"""Deterministic measurements for the link-test preview. No I/O or model calls.

obs is a reception already correlated by the adapter. context contains normalized,
authorized inputs, never an openHop response or a message body. history contains
earlier pings for this identity, acks contains settled outcomes in chronological
order, and tx_airtime_5m contains five consecutive completed one-minute percentages.
repeaters maps observed full infrastructure keys to vetted name, position [lat, lon],
last_seen (Unix seconds), and usual_gap_seconds. An incomplete index cannot name hops.
"""

import hashlib
import math
import re
from collections import Counter
from statistics import median

from meshdiag_prompt import EXAMPLE_NAMES

from .linkiq import GRADE, RESET, Observation, margin, margin_words, number


def _db(value):
    """Retain the quarter-dB readings and half-step medians of the SX1262."""
    text = f"{value:.3f}".rstrip("0").rstrip(".")
    return text if "." in text else text + ".0"


def _route(label, hops, path):
    if label == "direct" and (hops is None or type(hops) is int and hops == 0) and not path:
        return "direct", 0, ()
    if label != "relayed" or (hops is not None and (type(hops) is not int or not 1 <= hops <= 63)):
        return "unknown", None, ()
    if path:
        if not isinstance(path, (list, tuple)) or len(path) != hops:
            return "unknown", None, ()
        if any(not isinstance(p, str) or not re.fullmatch(r"(?:[0-9a-fA-F]{2}){1,3}", p) for p in path):
            return "unknown", None, ()
        if len({len(p) for p in path}) != 1 or len(path[0]) * hops > 128:
            return "unknown", None, ()
    return "relayed", hops, tuple(p.lower() for p in path or ())


def _hop_count(n):
    return "relayed" if n is None else f"{n} hop" + ("" if n == 1 else "s")


def _via(n):
    """How many repeaters passed a message on, as a person counts them."""
    return "relayed" if n is None else f"{n} repeater" + ("" if n == 1 else "s")


def _name(record):
    name = record.get("name")
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,30}", name):
        return ""
    if any(fake.casefold() in name.casefold() for fake in EXAMPLE_NAMES):
        return ""
    if re.search(r"\b(?:EDGE|MARGINAL|WORSE|BETTER|LONGER|NOISY|BUSY|NOACK|AMBIG|STALE|SKEW|SINGLE|ASYM)\b", name):
        return ""
    return " ".join(name.split())


def _index(context):
    roster = context.get("repeaters", {})
    if not isinstance(roster, dict) or len(roster) > 4096 or context.get("repeaters_complete", True) is not True:
        return {}
    index = {}
    seen = set()
    for key, record in roster.items():
        if not (isinstance(key, str) and re.fullmatch("[0-9a-fA-F]{64}", key) and isinstance(record, dict)):
            return {}
        key = key.lower()
        if key in seen:
            return {}
        seen.add(key)
        indexed = dict(record, public_key=key)
        for width in (2, 4, 6):
            index.setdefault(key[:width], []).append(indexed)
    return index


def _route_digest(path, index, ambiguous):
    """Fingerprint ordered unique signed infrastructure identities for historical comparison."""
    if not path or any(p in ambiguous or len(index.get(p, ())) != 1 for p in path):
        return None
    return hashlib.sha256(b"".join(bytes.fromhex(index[p][0]["public_key"]) for p in path)).hexdigest()


def catalog_route_digest(path, catalog):
    """The input is a normalized snapshot produced by LinkTestStore.catalog()."""
    if catalog.get("repeaters_complete") is not True:
        return None
    return _route_digest(path, _index(catalog), set(catalog.get("ambiguous_prefixes", [])))


def _position(value):
    if not isinstance(value, (tuple, list)) or len(value) != 2:
        return None
    lat, lon = number(value[0], -90, 90), number(value[1], -180, 180)
    if lat is not None and lon is not None:
        return math.radians(lat), math.radians(lon)
    return None


def _distance(a, b):
    dlat, dlon = b[0] - a[0], b[1] - a[1]
    value = math.sin(dlat / 2) ** 2 + math.cos(a[0]) * math.cos(b[0]) * math.sin(dlon / 2) ** 2
    return 12742.0 * math.asin(math.sqrt(min(1.0, max(0.0, value))))


def _route_description(route):
    label, hops, path = route
    if label == "direct":
        return "direct"
    if label == "unknown":
        return "route unknown"
    return _hop_count(hops) + (" via " + ">".join(path) if path else "")


def _usual(route, snr, profile, history, index, ambiguous, complete):
    routes = Counter()
    comparable = []
    known = {}
    total = 0
    digest = (hashlib.sha256(profile.encode()).hexdigest()
              if isinstance(profile, str) and 0 < len(profile) <= 128 and profile.isascii() else None)
    def usable(path):
        return not path or (complete and all(
            prefix not in ambiguous and len(index.get(prefix, ())) <= 1 for prefix in path))

    comparable_path = usable(route[2])
    if not isinstance(history, (list, tuple)):
        history = ()
    for row in history:
        if not isinstance(row, dict):
            continue
        prior = _route(row.get("route"), row.get("hops"), row.get("path_hashes"))
        if prior[0] == "unknown" or (prior[0] == "relayed" and not prior[2]):
            continue
        total += 1
        if prior[0] == "relayed" and "route_digest" in row:
            # Stored 30-day pings outlive 24-hour infrastructure rosters. The
            # same observed prefixes can resolve differently or newly collide.
            if prior[2] not in known:
                known[prior[2]] = _route_digest(prior[2], index, ambiguous) if complete else None
            if known[prior[2]] is None or row["route_digest"] != known[prior[2]]:
                continue
        routes[prior] += 1
        reading = number(row.get("snr_db"), -128, 127)
        same_profile = bool(profile and row.get("profile") == profile
                            or digest and row.get("profile_digest") == digest)
        if comparable_path and prior == route and reading is not None and same_profile:
            comparable.append(reading)
    usual = None
    notes, tags = [], []
    if routes:
        best, count = routes.most_common(1)[0]
        if count >= 5 and count * 2 > total and usable(best[2]):
            usual = best
            notes.append("usual " + _route_description(best))
            if route[1] is not None and route[1] - best[1] >= 2:
                notes.append(f"now {route[1] - best[1]} hops longer")
                tags.append("LONGER")
    if len(comparable) >= 5:
        mid = median(comparable)
        notes.append(f"same recorded route median SNR {_db(mid)} over {len(comparable)} pings")
        if snr is not None and abs(snr - mid) >= 6:
            lower = snr < mid
            notes.append(f"now {_db(abs(snr - mid))} {'lower' if lower else 'higher'}")
            tags.append("WORSE" if lower else "BETTER")
    return _tagged(notes, tags), usual


def _tagged(notes, tags):
    return " ".join(filter(None, ("; ".join(notes) or "none", " ".join(tags))))


def _snr(snr, profile, reference):
    if snr is None:
        return "none"
    value = _db(snr) + " dB"
    if not isinstance(reference, dict) or not profile or reference.get("profile") != profile:
        return value + ", decode floor none, margin none"
    sf = reference.get("sf")
    if type(sf) is not int or not 5 <= sf <= 12:
        return value + ", decode floor none, margin none"
    # The pinned openHop Core SF_DEMOD_SNR_LIMIT_DB table, SF5 through SF12.
    floor = number(reference.get("floor_db", -7.5 - 2.5 * (sf - 7)), -128, 127)
    if floor is None:
        return value + ", decode floor none, margin none"
    margin = snr - floor
    tag = " EDGE" if margin < 3 else " MARGINAL" if margin < 8 else ""
    return f"{value}, floor {_db(floor)} at SF{sf}, margin {_db(margin)}{tag}"


def _here(context):
    noise = number(context.get("noise_dbm"), -220, 0)
    baseline = number(context.get("noise_median_7d_dbm"), -220, 0)
    pct = number(context.get("tx_airtime_pct"), 0, 100)
    window = context.get("tx_airtime_5m")
    notes, tags = [], []
    if noise is not None:
        notes.append(f"noise {noise:g} dBm")
    if baseline is not None:
        notes.append(f"7-day median {baseline:g} dBm")
        if noise is not None and noise - baseline >= 6:
            notes.append(f"{noise - baseline:g} dB higher")
            tags.append("NOISY")
    if pct is not None:
        notes.append(f"local TX airtime {pct:g}%")
    if isinstance(window, (list, tuple)) and len(window) == 5 and all(number(v, 0, 100) is not None for v in window):
        minimum = min(window)
        notes.append(f"5-minute minimum local TX {minimum:g}%")
        if minimum > 25:
            tags.append("BUSY")
    return _tagged(notes, tags)


def _acks(outcomes):
    if not isinstance(outcomes, (tuple, list)) or len(outcomes) < 4:
        return "none"
    recent = outcomes[-4:]
    if not all(type(v) is bool for v in recent):
        return "none"
    misses = recent.count(False)
    return f"{misses} of last 4 confirmed DM attempts unacknowledged" + (" NOACK" if misses >= 2 else "")


def _path(route, index, context, ambiguous):
    label, hops, path = route
    if label == "unknown" or (label == "relayed" and not path):
        return [], "none", "none", None
    labels, ambiguities = [], []
    positions = [_position(context.get("sender_position"))]
    for prefix in path:
        group = index.get(prefix, [])
        shared = prefix in ambiguous or len(group) > 1
        resolved = not shared and len(group) == 1
        name = _name(group[0]) if resolved else ""
        labels.append(" ".join(filter(None, (prefix, name))) + ("?" if shared else ""))
        positions.append(_position(group[0].get("position")) if resolved else None)
        if prefix in ambiguous:
            ambiguities.append(f"{prefix} is shared by multiple observed identities")
        elif len(group) > 1:
            names = sorted(filter(None, {_name(r) for r in group}))
            desc = f"{prefix} has {len(group)} known matches"
            if names:
                desc += " (" + ", ".join(names[:3]) + (", ..." if len(names) > 3 else "") + ")"
            ambiguities.append(desc)
    positions.append(_position(context.get("station_position")))
    if ambiguities:
        resolution = "; ".join(dict.fromkeys(ambiguities[:2])) + " AMBIG"
    elif path:
        matched = sum(len(index.get(p, [])) == 1 for p in path)
        resolution = f"{matched} of {hops} hops have one known match"
    else:
        resolution = "direct, zero repeaters"
    sequence = ["you", *path, "here"]
    distances = {
        i: _distance(a, b) for i, (a, b) in enumerate(zip(positions, positions[1:]))
        if a is not None and b is not None
    }
    def leg(i):
        return f"{sequence[i]}>{sequence[i+1]} {distances[i]:.1f} km"

    if distances:
        tag = " AMBIG" if ambiguities else ""
        resolution = resolution.removesuffix(tag) + "; known legs: " + ", ".join(leg(i) for i in list(distances)[:3]) + tag
    if len(distances) != len(positions) - 1:
        return labels, resolution, "none", None
    longest = max(distances, key=distances.__getitem__)
    return labels, resolution, leg(longest) + " (estimated from positions)", sum(distances.values())


def _repeaters(route, usual, index, now, ambiguous):
    now = number(now, 1, 1e12)
    if now is None:
        return "none"
    heard = []
    stale = []
    for prefix in dict.fromkeys((*route[2], *(usual[2] if usual else ()))):
        group = index.get(prefix, [])
        if len(group) != 1 or prefix in ambiguous:
            continue
        record = group[0]
        seen = number(record.get("last_seen"), 1, now)
        gap = number(record.get("usual_gap_seconds"), 0.001, 1e12)
        if seen is not None:
            label = " ".join(filter(None, (prefix, _name(record))))
            entry = f"{label} last advert here {(now-seen)/3600:.1f} h ago"
            if gap is not None and now - seen >= 2 * gap:
                stale.append(entry)
            else:
                heard.append(entry)
    if stale:
        return "; ".join(stale[:3]) + " STALE"
    return "; ".join(heard[:3]) or "none"


# What a DM over a saved path leaves open. The reading may be the sender's or a repeater's.
SAVED = "this DM used a saved path, so I can't tell if I heard you or a repeater."
# The longer a packet is on the air, the less often it survives a weak hop: on December 14
# short packets reached a handset in a car when the 86 to 134-byte replies did not. So the
# length of a measured reply follows what is known about delivery to that radio in the last
# ten minutes (delivery(), below):
#   a reply was confirmed and none went unconfirmed   the full reply, as for a radio heard
#                                                     with no repeater between
#   nothing is known, and the message was relayed     a reading in five cipher blocks (84 bytes
#   or came over a saved path                         of payload); a route in full when it was
#                                                     read, and in five when it was not
#   a reply went unconfirmed                          a reading in three cipher blocks (52 bytes):
#                                                     the route and the figure, in the fewest
#                                                     words; a route in five
FAR_LIMIT = 75
COMPACT_LIMIT = 43
DELIVERY_SECONDS = 600


def delivery(db, table, column, who, now):
    """How replies to one radio fared in the last ten minutes: "missed", "confirmed" or None.

    table and column name the ledger and its radio column. They come from this code, never
    from a message.
    """
    missed, confirmed = db.execute(
        f"""SELECT count(CASE WHEN state='UNKNOWN_DELIVERY' THEN 1 END),
                   count(CASE WHEN state='ACKNOWLEDGED' THEN 1 END)
            FROM {table} WHERE {column}=? AND created>?""", (who, now - DELIVERY_SECONDS)).fetchone()
    return "missed" if missed else "confirmed" if confirmed else None


def far(obs):
    """True unless this message was heard as a flood with no repeater between."""
    return obs is None or _route(obs.route, obs.hops, obs.path_hashes)[0] != "direct"


def unread(obs):
    """True when this message's route could not be read: a saved path, or no usable record."""
    return obs is None or _route(obs.route, obs.hops, obs.path_hashes)[0] == "unknown"


def _signed(snr):
    return ("+" if snr > 0 else "") + _db(snr) + " dB"


def compact_ping(obs, limit):
    """Keep airtime down on long DM routes. PATH still supplies the relay list."""
    if obs is None:
        return None
    label, hops, _ = _route(obs.route, obs.hops, obs.path_hashes)
    if label != "relayed" or hops is None or hops < 6:
        return None
    # Keep a typical reading within 43 bytes, leaving room for the timestamp
    # and flags in three 16-byte cipher blocks.
    line = f"Pong, {_via(hops)}."
    snr = number(obs.snr, -128, 127)
    if snr is not None:
        measured = f"{line} Last hop SNR {_signed(snr)}."
        if len(measured.encode()) <= limit:
            return measured
    return line


def _grade(obs, reference):
    """Words for a direct reading against the commissioned reference. Empty without one."""
    estimate = margin(obs, reference) if obs else None
    if not estimate:
        return "", None
    value, category = estimate
    word = GRADE.get(category)
    return f" ({word + ': ' if word else ''}{margin_words(value)})", estimate


UNTIED = "I got your message, but no signal reading came with it."


def _shown(cmd, route, snr, labels, total, limit, *, saved=False, grade=""):
    """The measured line. cmd is a verb, or the topic of a plain question (signal, route).

    saved says the transport reported a DM with its route used up, which is what a
    saved path does. Any other unreadable route is reported as unreadable, no more.
    """
    label, n, path = route
    if cmd in ("ping", "signal"):
        pong = cmd == "ping"
        if label == "direct":
            head = "Pong, direct." if pong else "Signal: direct."
            if snr is None:
                candidates = [f"{head} No signal reading came with your message.", head]
            else:
                heard = f"{head} I hear you at SNR {_signed(snr)}"
                candidates = [f"{heard}{grade}.", f"{heard}.", f"{head} SNR {_signed(snr)}.", head]
        elif label == "relayed":
            via = (("Pong, relayed" if pong else "Signal: relayed") if n is None
                   else ("Pong" if pong else "Signal:") + f" via {_via(n)}")

            def metric(last="", word=" signal"):
                # The reading is of the last repeater's transmission, and says whose it is.
                if snr is None:
                    return ""
                if n == 1:
                    whose, word = "its", " signal"
                else:
                    whose = f"{last}'s" if last else "the last repeater's" if n is None else "the last one's"
                return f" SNR {_signed(snr)} is {whose}{word}, not yours."

            short = "Pong" if pong else "Signal:"
            candidates = []
            if path:
                candidates.extend(f"{via} ({'>'.join(parts)}).{metric(path[-1])}" for parts in (labels, path))
                candidates.append(f"{via} ({'>'.join(path)}).{metric(path[-1], '')}")
                if snr is not None:
                    # The route and whose the reading is, without the count.
                    candidates.append(f"{short} via {'>'.join(path)}.{metric(path[-1], '')}")
            candidates.extend((f"{via}.{metric()}", f"{via}.{metric(word='')}"))
            if snr is not None:
                # The shortest that still give the reading and say whose it is, in the words
                # of compact_ping.
                if path:
                    candidates.append(f"{short} via {'>'.join(path)}. Last hop SNR {_signed(snr)}.")
                candidates.extend((f"{short}, " if pong else f"{short} ") + f"{count}. Last hop SNR {_signed(snr)}."
                                  for count in dict.fromkeys((_via(n), _hop_count(n), "relayed")))
            candidates.append(f"{via}.")
        else:
            start = "Pong." if pong else "Signal:"
            bare = "Pong." if pong else "Signal: no reading."
            if saved and snr is not None:
                # Each says the reading may be a repeater's. None says to reset the path: a
                # reset makes the radio flood its next DM, and the PATH return then leaves the
                # radio on the path of whichever copy arrived first, so a radio told so on every
                # PING would never keep a route for long. PATH says how to see the route.
                reading = f"{start} SNR {_signed(snr)}"
                candidates = [f"{reading}, but {SAVED}",
                              f"{reading}, yours or a repeater's: a saved path hides which.",
                              f"{reading}, yours or a repeater's (saved path).",
                              f"{reading}, yours or a repeater's.", f"{reading}, maybe a repeater's.",
                              f"{reading}."]
            elif saved:
                # No reading at all. A flooded PING brings one, and the route with it.
                none = "No signal reading came with your message" if pong else "no reading came with your message"
                little = "No reading" if pong else "no reading"
                candidates = [f"{start} {none}, and this DM used a saved path. {RESET}, then ping.",
                              f"{start} {little}. Saved path: Reset Path, then ping.",
                              f"{start} {little}. Reset Path, then ping.", bare]
            elif snr is not None:
                reading = f"{start} SNR {_signed(snr)}"
                candidates = [f"{reading}, but I could not read the route, so I can't tell whose signal that is.",
                              f"{reading}. Route not readable.", f"{reading}."]
            else:
                candidates = [f"Pong. {UNTIED}" if pong else f"Signal: {UNTIED}", bare]
    elif cmd not in ("path", "route"):
        return ""
    else:
        lead = "" if cmd == "path" else "Route: "
        distance = "" if total is None else f", ~{total:.1f} km"
        if label == "direct":
            direct = "Route: direct, with no repeater" if lead else "Direct: no repeater"
            candidates = [f"{direct} between you and me{distance}.", f"{direct} between you and me.",
                          (lead or "Path: ") + "direct"]
        elif path:
            count = _via(n)
            # A repeater with no known name is shown by the first characters of its ID.
            # Say so, and say what the question mark on a shared one means.
            unnamed = not any(" " in part for part in labels)
            by_id = (", shown by the start of its ID" if n == 1 else ", each shown by the start of its ID") if unnamed else ""
            key = " (? = ID start shared by several repeaters)" if any(part.endswith("?") for part in labels) else ""
            full = lead + ">".join(("you", *labels, "me")) + ": " + count
            candidates = [full + by_id + distance + key, full + by_id + distance, full + distance]
            candidates.append(lead + ">".join(("you", *path, "me")) + ": " + count + distance)
            candidates.append(lead + ">".join(("you", *path, "me")) + ": " + count)
            for keep in range(len(path) - 1, 0, -1):
                candidates.append(lead + "you>" + ">".join(path[:keep]) + f">...>me: {count}, {len(path)-keep} not shown")
            candidates.append((lead or "Path: ") + count)
        elif label == "relayed":
            candidates = [f"{lead or 'Path: '}{_via(n)}. The repeaters on the way were not recorded.",
                          (lead or "Path: ") + _via(n)]
        elif saved:
            candidates = [f"I can't see the route: a DM over a saved path arrives without it. {RESET}, then send path.",
                          "Route not visible over a saved path. Reset Path, then send path.",
                          "Saved path hides route. Reset Path, resend.",
                          (lead or "Path: ") + "route unknown"]
        else:
            candidates = ["I could not read the route of this message.", (lead or "Path: ") + "route unknown"]
    return next((s for s in candidates if len(s.encode()) <= limit), "")


def _multi(context, limit, saved=False):
    """saved: the DM that asked arrived with its route used up, as a saved path does."""
    sample = context.get("multi")
    missing = "The six-second route sample is not available right now. Try ping or path."
    if not isinstance(sample, dict) or sample.get("window_seconds") != 6:
        return missing, ["paths: none"]
    routes = sample.get("routes")
    if not isinstance(routes, (list, tuple)) or len(routes) > 16:
        return missing, ["paths: none"]
    paths = set()
    complete = sample.get("complete") is True
    for row in routes:
        if not isinstance(row, dict):
            complete = False
            continue
        route = _route(row.get("route"), row.get("hops"), row.get("path_hashes"))
        if route[0] == "direct" or route[0] == "relayed" and route[2]:
            paths.add(route[2])
        else:
            complete = False
    if not paths:
        # A DM over a saved path arrives once, with its route used up.
        hidden = ("multi counts the routes one message takes, and this DM used a saved path: one route, "
                  f"which I can't see. {RESET}, then send multi.")
        short = f"No routes to count: this DM used a saved path. {RESET}, then send multi."
        if saved:
            fits = next((s for s in (hidden, short) if len(s.encode()) <= limit), None)
            if fits:
                return fits, ["paths: none"]
        return "I could not read any route for this message in the six-second sample.", ["paths: none"]
    labels = ["direct" if not path else ">".join(path) for path in sorted(paths)]
    count = len(labels)
    summary = f"{'' if complete else 'At least '}{count} observed route" + ("s" if count != 1 else "") + " in 6s"
    ways = f"{'' if complete else 'at least '}{count} route" + ("s" if count != 1 else "")
    heard = f"This message reached me by {ways} within 6 s"
    brief = f"{'' if complete else 'At least '}{count} route" + ("s" if count != 1 else "") + " heard in 6 s"
    options = [start + ": " + ", ".join(labels[:keep]) +
               (f" (+{count-keep} more)" if count > keep else "")
               for start in (heard, brief) for keep in range(count, 0, -1)]
    shown = next((s for s in options if len(s.encode()) <= limit), brief + ".")
    facts = f"{summary}; " + ", ".join(labels[:4])
    if count > 4:
        facts += f"; {count-4} more"
    if not complete:
        facts += "; incomplete capture"
    elif count == 1:
        facts += " SINGLE"
    return shown, ["paths: " + facts]


def _trace(context, limit):
    # Only a vetted, identity-scoped prior measurement is admissible. The
    # installed legacy 0x89 push can pad missing SNR samples with zero.
    trace = context.get("trace")
    unavailable = (next((s for s in ("trace is not available on this station. Try ping, path or health.",
                                     "trace is not available here.") if len(s.encode()) <= limit), ""),
                   ["weakest: none", "asym: none"])
    now = number(context.get("now"), 1, 4102444800)
    if (not isinstance(trace, dict) or trace.get("verified") is not True
            or trace.get("source") != "verified_round_trip" or now is None):
        return unavailable
    stamp = number(trace.get("observed_at"), now - 86400, now)
    legs = trace.get("legs")
    if stamp is None or not isinstance(legs, (list, tuple)) or not 2 <= len(legs) <= 32:
        return unavailable
    readings = {}
    here = "here"
    for leg in legs:
        if not isinstance(leg, dict):
            return unavailable
        start, end = leg.get("from"), leg.get("to")
        if any(not isinstance(n, str) or not re.fullmatch(r"here|(?:[0-9a-f]{2}){1,3}", n)
               for n in (start, end)) or start != here or start == end or (start, end) in readings:
            return unavailable
        snr = number(leg.get("snr_db"), -128, 127)
        if snr is None:
            return unavailable
        readings[start, end] = snr
        here = end
    if here != "here" or not all((b, a) in readings for a, b in readings):
        return unavailable
    age = int((now - stamp) // 60)
    (a, b), weakest = min(readings.items(), key=lambda item: item[1])
    (x, y) = max(readings, key=lambda k: abs(readings[k] - readings[k[::-1]]))
    delta = abs(readings[x, y] - readings[y, x])
    measured = f"{a}>{b} SNR {_db(weakest)} dB"
    shown = f"Trace {age} min ago. Weakest {measured}."
    if len(shown.encode()) > limit:
        shown = f"Trace {age} min ago. {measured}."
    return shown, [f"weakest: {measured}; {age} min ago",
                   f"asym: {x} and {y} differed by {_db(delta)} dB" + (" ASYM" if delta >= 6 else "")]


def _health(context, limit):
    noise = number(context.get("noise_dbm"), -220, 0)
    baseline = number(context.get("noise_median_7d_dbm"), -220, 0)
    tx = number(context.get("tx_airtime_pct"), 0, 100)
    sending = "" if tx is None else f" Transmitting {tx:.1f}% of the time."
    # The same 6 dB rise that tags the reading NOISY for the note.
    raised = noise is not None and baseline is not None and noise - baseline >= 6
    if raised:
        rise = f"{noise:.0f} dBm, {noise - baseline:.0f} dB above its 7-day median"
        # What the rise means outranks the transmit figure when both do not fit.
        options = [f"Station is up, but noise is raised: {rise}, so weak signals are harder to hear.{sending}",
                   f"Station is up, but noise is raised: {rise}, so weak signals are harder to hear.",
                   f"Station is up, but noise is raised: {rise}.{sending}",
                   f"Station is up, but noise is raised: {rise}."]
    elif noise is not None:
        usual = ", normal for this site" if baseline is not None else ""
        options = [f"Station is up. Noise floor {noise:.0f} dBm{usual}.{sending}",
                   f"Station is up. Noise floor {noise:.0f} dBm{usual}."]
    elif tx is not None:
        options = [f"Station is up.{sending}"]
    else:
        options = ["Station is up. Noise and transmitter readings are not available right now."]
    options.append("Station is up.")
    return next((s for s in options if len(s.encode()) <= limit), "")


def build_facts(cmd: str, obs: Observation | None, context=None, *, limit=150, dm=True, topic=None):
    """Return (byte-limited measured line, fact lines) for meshdiag_prompt.facts_block.

    dm says the request was a DM, where an unreadable route means a saved path.
    topic is what a plain question (cmd "ask") was understood to be about.
    """
    context = context or {}
    # A plain question is answered with the facts of the verb it amounts to, so the
    # note that follows is about what was asked.
    if cmd == "ask" and topic == "station":
        return _health(context, limit), ["here: " + _here(context), "balance: none"]
    kind = {"signal": "ping", "route": "path"}.get(topic, cmd) if cmd == "ask" else cmd
    if cmd == "multi":
        # The station does not list a copy whose route it cannot read, so the
        # request's own reception is what shows that a saved path was used.
        return _multi(context, limit, dm and obs is not None and obs.route == "unknown"
                      and obs.hops is None and not obs.path_hashes)
    if cmd == "trace":
        return _trace(context, limit)
    if cmd == "health":
        return _health(context, limit), ["here: " + _here(context), "balance: none"]
    if cmd not in {"ping", "path", "ask"}:
        raise ValueError("unsupported link-test command")
    route = _route(obs.route, obs.hops, obs.path_hashes) if obs else ("unknown", None, ())
    if obs and route[0] == "unknown" and (obs.route != "unknown" or obs.hops is not None or obs.path_hashes):
        # Contradictory observations provide no defensible signal measurement.
        obs = None
    snr = number(obs.snr, -128, 127) if obs else None
    profile = obs.profile if obs else None
    label, count, path = route
    if label == "direct":
        link = "direct; SNR is the user's transmission at this repeater"
    elif label == "relayed":
        link = f"{_hop_count(count)}; SNR is the final hop" + (f" ({path[-1]})" if path else "") + " into this repeater"
    elif snr is not None:
        link = "route unknown; SNR is the last hop into this repeater; origin signal unknown"
    else:
        link = "none"
    blocked = context.get("ambiguous_prefixes", [])
    valid = isinstance(blocked, (list, tuple, set)) and len(blocked) <= 16384 and all(
        isinstance(p, str) and re.fullmatch(r"(?:[a-fA-F0-9]{2}){1,3}", p) for p in blocked)
    ambiguous = {p.lower() for p in blocked} if valid else set()
    complete = valid and context.get("repeaters_complete", True) is True
    index = _index(context) if complete else {}
    usual, prior = _usual(route, snr, profile, context.get("history"), index, ambiguous, complete)
    labels, resolution, longest, distance = _path(route, index, context, ambiguous)
    # Only the sender's own transmission is graded, and only against the
    # reference an operator commissioned for this receiver and modulation.
    grade, estimate = _grade(obs if label == "direct" else None, context.get("snr_reference"))
    # obs survives to here with an unknown route only when that is what the transport reported.
    saved = dm and obs is not None and label == "unknown"
    shown = _shown(topic if cmd == "ask" else cmd, route, snr, labels, distance, limit, saved=saved, grade=grade)
    lines = [f"link: {link}", f"usual: {usual}"]
    if kind in ("ping", "ask"):
        reading = _snr(snr, profile, context.get("rf_reference"))
        if estimate and reading.endswith("margin none"):
            reading = (f"{_db(snr)} dB, margin {_db(estimate[0])}"
                       + (" MARGINAL" if estimate[1] == "marginal" else ""))
        lines += [f"snr: {reading}",
                  f"here: {_here(context)}", f"acks: {_acks(context.get('acks'))}"]
    if kind in ("path", "ask"):
        lines += [f"hops: {resolution}", f"longest: {longest}"]
    lines.append("repeaters: " + _repeaters(route, prior, index, context.get("now"), ambiguous))
    return shown, lines
