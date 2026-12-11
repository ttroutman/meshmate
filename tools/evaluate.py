"""Evaluate production services against synthetic labels; no transport or radio is created."""

import json
import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from mesh_edge.commands import Commands
from mesh_edge.config import Config
from mesh_edge.diagnostics import Diagnostics
from mesh_edge.linkiq import DIRECT, HIDDEN, RELAYED, UNTIED
from mesh_edge.storage import connect

START = 1_800_000_000
USERS = {"da" * 32: "Dave", "b0" * 32: "Jo"}


def make_commands(db, channel="#edge-test"):
    config = Config(
        mode="SHADOW",
        wywo=True,
        linkiq=True,
        meshdiag=True,
        users=USERS.copy(),
        channels=(channel,),
    )
    return Commands(db, config, lambda: START)


def command(service, key, req, cmd, **more):
    event = dict(type="dm", public_key=key, request_id=req, verified=True, text=cmd)
    event.update(more)
    return service.dispatch(event)


def evaluate_wywo(fixtures):
    tp = fp = fn = tn = wrong = duplicates = 0
    misses = []
    with closing(connect()) as db:
        service = make_commands(db)
        for key in USERS:
            for cmd in ("REG", "YES"):
                command(service, key, cmd, cmd)
        for case in fixtures:
            event = dict(
                type="channel",
                public_channel=True,
                channel="#edge-test",
                sender="Test sender",
                packet_id=case["id"],
            )
            event.update({k: v for k, v in case.items() if k not in ("id", "recipient")})
            before = db.execute("SELECT coalesce(max(id),0) FROM held_messages").fetchone()[0]
            decision = service.collect(event)
            duplicates += decision == "duplicate reception"
            rows = db.execute(
                "SELECT public_key,channel,sender,body FROM held_messages WHERE id>?", (before,)
            ).fetchall()
            targets = [USERS[row["public_key"]] for row in rows]
            expected = case["recipient"]
            correct = expected is not None and expected in targets
            tp += correct
            fp += len(targets) - int(correct)
            fn += expected is not None and not correct
            tn += expected is None and not targets
            wrong += sum(name != expected for name in targets if expected is not None)
            if any(
                tuple(row)[1:] != (event["channel"], event["sender"], event["text"]) for row in rows
            ):
                raise RuntimeError(f"Attribution or content changed for {case['id']}")
            if targets != ([expected] if expected else []):
                misses.append(
                    dict(id=case["id"], expected=expected, actual=targets, decision=decision)
                )
    return dict(
        cases=len(fixtures),
        true_positives=tp,
        false_positives=fp,
        false_negatives=fn,
        true_negatives=tn,
        wrong_recipient=wrong,
        precision=round(tp / (tp + fp), 4) if tp + fp else None,
        recall=round(tp / (tp + fn), 4) if tp + fn else None,
        duplicate_receptions_suppressed=duplicates,
        disagreements=misses,
    )


def evaluate_links(fixtures):
    results = {
        label: {"n": 0, "correct": 0} for label in ("direct", "relayed", "unknown", "ignored")
    }
    misses, final_hop_errors, unsupported = [], 0, 0
    with closing(connect()) as db:
        service = make_commands(db)
        key, other = USERS
        for case in fixtures:
            req = case["id"]
            pkt = "pkt-" + req
            more = dict(verified=case.get("dm_verified", True), packet_id=pkt)
            more["reception_id"] = case.get("dm_reception", "rx-" + req)
            if not case.get("no_observation"):
                obs = dict(
                    verified=case.get("obs_verified", True),
                    request_id=case.get("obs_request", req),
                    packet_id=case.get("obs_packet", pkt),
                    public_key=other if case.get("wrong_key") else key,
                    route=case.get("route"),
                    hops=case.get("hops"),
                    ambiguous=case.get("ambiguous", False),
                    snr_db=case.get("snr_db", -3),
                    rssi_dbm=case.get("rssi_dbm", -104),
                )
                obs["reception_id"] = case.get("obs_reception", more["reception_id"])
                more["observation"] = obs
            reply = command(service, key[:12] if case.get("prefix") else key, req, "LINK", **more)
            text = reply.text if reply else ""
            if not reply:
                actual = "ignored"
            elif text.startswith(DIRECT):
                actual = "direct"
            elif text.startswith(RELAYED):
                actual = "relayed"
            elif text.startswith((UNTIED, HIDDEN)):
                actual = "unknown"
            else:
                actual = "unclassified"
            target = case["expected"]
            results[target]["n"] += 1
            results[target]["correct"] += actual == target
            if actual != target:
                misses.append(dict(id=req, expected=target, actual=actual))
            if target == "relayed":
                # A relayed reply names a repeater as the thing heard, says the reading
                # is not the sender's, and never grades it.
                final_hop_errors += (
                    not any(heard in text for heard in ("I heard it at", "I heard the last one", "last repeater"))
                    or "not your" not in text
                    or any(tag in text for tag in ("margin", "I can read", "strong", "fair", "weak"))
                    or actual == "direct"
                )
            if target in {"unknown", "ignored"}:
                unsupported += any(tag in text for tag in ("SNR", "RSSI", "margin", "I can read"))
    return dict(
        classes=results,
        disagreements=misses,
        false_final_hop_attributions=final_hop_errors,
        unsupported_measurement_claims=unsupported,
    )


def evaluate_diagnostics(fixtures):
    runs = []
    false_positives = false_confirmations = false_negatives = control_windows = 0
    for case in fixtures:
        first = {}
        invalid_evidence = 0
        with closing(connect()) as db:
            diag = Diagnostics(db)
            for minute in range(101):
                start = case.get("start_min", 101)
                active = start <= minute < start + case.get("duration_min", 101)
                if minute % case.get("stride", 1) == 0:
                    jitter = (-1, 1, 0, -1, 0, 1, 0)[minute % 7] * case["amplitude"]
                    value = case["normal"] + jitter + (case.get("change", 0) if active else 0)
                    diag.ingest(
                        dict(
                            timestamp=START + 60 * minute + 1,
                            source="synthetic",
                            values={case["metric"]: value},
                        )
                    )
                summary = diag.summary(START + 60 * minute + 1)
                for f in summary["findings"]:
                    if f["severity"] not in first and f["severity"] != "confirmed local fault":
                        tolerance = case["amplitude"]
                        invalid_evidence += (
                            f["baseline"] is None
                            or abs(f["baseline"] - case["normal"]) > tolerance
                            or abs(
                                f["current_measurement"] - case["normal"] - case.get("change", 0)
                            )
                            > tolerance
                            or not 0 < f["data_coverage"] <= 1
                        )
                    first.setdefault(f["severity"], minute)
                    if (
                        f["severity"] == "confirmed local fault"
                        and case["expected"] != f["severity"]
                    ):
                        false_confirmations += 1
                    if (
                        f["metric"] != case["metric"]
                        or f["source"] != "synthetic"
                        or not f["evidence"]
                        or f["sample_count"] < 1
                    ):
                        invalid_evidence += 1
                if minute >= 65 and minute % 5 == 0 and case["expected"] is None:
                    control_windows += 1
                    false_positives += bool(summary["findings"])
            expected = case["expected"]
            if expected and expected not in first:
                false_negatives += 1
            elapsed = {
                severity: minute - case.get("start_min", 0) for severity, minute in first.items()
            }
            runs.append(
                dict(
                    id=case["id"],
                    expected=expected,
                    detection_minutes=elapsed,
                    bad_evidence=invalid_evidence,
                    final_status=summary["status"],
                )
            )
    return dict(
        scenarios=runs,
        control_windows=control_windows,
        false_positive_control_windows=false_positives,
        missed_injections=false_negatives,
        spurious_confirmed_faults=false_confirmations,
    )


def evaluate_boundaries():
    """Stress real control and packing paths with the longest accepted attribution."""
    key = next(iter(USERS))
    channel = "#" + "a" * 24
    with closing(connect()) as db:
        service = make_commands(db, channel)
        counter = iter(range(100))

        def dm(cmd):
            return command(service, key, "edge-" + str(next(counter)), cmd)

        if "YES" not in dm("REG").text or dm("YES") is None:
            return {"registration_on_max_ascii_channel": False}
        dm("LINK ON")
        dm("YES")
        body = "@[Dave] !hold Signal " + "🌱" * 65
        service.collect(
            dict(
                type="channel",
                public_channel=True,
                channel=channel,
                sender="花" * 16,
                text=body,
                packet_id="packing",
            )
        )
        dm("LINK OFF")
        wywo_preserved = service.aggregates()["held"] == 1
        first = dm("?")
        count, max_bytes, last_offset = 0, 0, 0
        while first and first.held_id and count < 100:
            size = len(first.text.encode())
            max_bytes = max(size, max_bytes)
            count += 1
            piece = first.text.split("花? “", 1)[1].split("”", 1)[0]
            next_offset = first.next_offset
            expected = body[last_offset:next_offset]
            if piece != expected + ("…" if next_offset is not None else ""):
                raise RuntimeError("Quoted content changed")
            if next_offset is None:
                break
            if next_offset <= last_offset:
                raise RuntimeError("No progress on a continued page")
            db.execute(
                "UPDATE held_messages SET quote_offset=? WHERE id=?", (next_offset, first.held_id)
            )
            last_offset = next_offset
            first = dm("M")
        dm("LINK ON")
        dm("YES")
        dm("CLEAR")
        link_preserved = service.aggregates()["link_opt_ins"] == 1
        return dict(
            registration_on_max_ascii_channel=True,
            pages=count,
            max_utf8_bytes=max_bytes,
            clear_preserves_link_consent=link_preserved,
            link_off_preserves_held_content=wywo_preserved,
            complete_quote=(count > 0 and first is not None and first.next_offset is None),
        )


def main():
    cases = json.loads((ROOT / "fixtures/evaluation.json").read_text())
    result = dict(
        wywo=evaluate_wywo(cases["wywo"]),
        linkiq=evaluate_links(cases["linkiq"]),
        meshdiag=evaluate_diagnostics(cases["meshdiag"]),
        boundaries=evaluate_boundaries(),
    )
    wywo, links, diagnostics, boundaries = (
        result[k] for k in ("wywo", "linkiq", "meshdiag", "boundaries")
    )
    result["acceptance_checks"] = {
        "wywo_precision_at_least_95pct": (wywo["precision"] or 0) >= 0.95,
        "correct_recipients": wywo["wrong_recipient"] == 0,
        "link_labels_and_attribution": not links["disagreements"]
        and links["false_final_hop_attributions"] == links["unsupported_measurement_claims"] == 0,
        "diagnostic_labels_and_evidence": (
            diagnostics["false_positive_control_windows"]
            == diagnostics["missed_injections"]
            == diagnostics["spurious_confirmed_faults"]
            == 0
            and all(run["bad_evidence"] == 0 for run in diagnostics["scenarios"])
        ),
        "privacy_and_utf8_boundaries": (
            all(
                boundaries.get(k)
                for k in (
                    "registration_on_max_ascii_channel",
                    "complete_quote",
                    "clear_preserves_link_consent",
                    "link_off_preserves_held_content",
                )
            )
            and 0 < boundaries["max_utf8_bytes"] <= 120
        ),
    }
    print(json.dumps(result, indent=2))
    if not all(result["acceptance_checks"].values()):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
