"""Sample local forwarding completion latency without generating RF traffic."""

import argparse
import json
import math
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mesh_edge.telemetry import read_stats_json


def interval(first, last):
    if not isinstance(first, dict) or not isinstance(last, dict):
        raise ValueError("the station did not provide its forwarding histogram")
    edges = last.get("upper_ms")
    if not isinstance(edges, list) or not 1 <= len(edges) <= 512 or any(
        type(v) is not int or v <= 0 for v in edges
    ) or edges != sorted(set(edges)) or first.get("upper_ms") != edges:
        raise ValueError("incompatible forwarding histograms")
    if type(first.get("epoch")) is not int or last.get("epoch") != first["epoch"]:
        raise ValueError("the repeater restarted during sampling")
    for snapshot in (first, last):
        counts = snapshot.get("counts")
        if (not isinstance(counts, list) or len(counts) != len(edges) + 1
                or any(type(v) is not int or v < 0 for v in counts)
                or type(snapshot.get("count")) is not int or sum(counts) != snapshot["count"]
                or type(snapshot.get("sum_us")) is not int or snapshot["sum_us"] < 0):
            raise ValueError("invalid forwarding histogram")
    counts = [b - a for a, b in zip(first["counts"], last["counts"])]
    total_us = last["sum_us"] - first["sum_us"]
    if min(counts) < 0 or total_us < 0:
        raise ValueError("forwarding counters reset")
    n = sum(counts)
    result = {"samples": n, "mean_ms": total_us / (1000 * n) if n else None,
              "p95_lower_ms": None, "p95_upper_ms": None}
    target = (95 * n + 99) // 100
    cumulative = 0
    for index, count in enumerate(counts):
        cumulative += count
        if n and cumulative >= target:
            result["p95_lower_ms"] = edges[index - 1] if index else 0
            result["p95_upper_ms"] = edges[index] if index < len(edges) else None
            break
    return result


def classify(baseline, candidate):
    for reading in (baseline, candidate):
        n, lo, hi = (reading.get(k) for k in ("samples", "p95_lower_ms", "p95_upper_ms"))
        if type(n) is not int or n < 100:
            return "insufficient samples"
        if any(type(v) not in (float, int) or not math.isfinite(v) for v in (lo, hi)) or not 0 <= lo < hi:
            return "insufficient percentile bounds"
    if candidate["p95_upper_ms"] <= 1.1 * baseline["p95_lower_ms"]:
        return "within 10% latency threshold"
    if candidate["p95_lower_ms"] > 1.1 * baseline["p95_upper_ms"]:
        return "exceeds 10% latency threshold"
    return "inconclusive at histogram resolution"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    sample = actions.add_parser("sample", help="Read two passive snapshots over one interval")
    sample.add_argument("--token-file", type=Path, required=True)
    sample.add_argument("--seconds", type=int, default=300)
    compare = actions.add_parser("compare", help="Compare at least three matched pairs of JSONL samples")
    compare.add_argument("baseline", type=Path)
    compare.add_argument("candidate", type=Path)
    args = parser.parse_args()
    try:
        if args.action == "sample":
            if not 1 <= args.seconds <= 86400:
                parser.error("--seconds must be between 1 and 86400")
            def snapshot():
                return read_stats_json(args.token_file, pilot=True).get("forward_latency_histogram")

            start = time.time()
            first = snapshot()
            interval(first, first)
            time.sleep(args.seconds)
            result = interval(first, snapshot()) | {"start": start, "end": time.time()}
        else:
            def load(path):
                return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]

            old, new = load(args.baseline), load(args.candidate)
            if len(old) != len(new) or len(old) < 3:
                parser.error("provide at least three matched pairs in the same order")
            result = {"matched_periods": [classify(a, b) for a, b in zip(old, new)]}
        print(json.dumps(result, allow_nan=False))
    except (OSError, AttributeError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
