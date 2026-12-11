"""RF-silent benchmark. Run each scenario in a fresh process from the project root."""

import argparse
import http.client
import json
import math
import resource
import statistics
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mesh_edge.commands import Commands
from mesh_edge.config import Config
from mesh_edge.diagnostics import Diagnostics
from mesh_edge.governor import Governor
from mesh_edge.inference import Headroom, Interpreter
from mesh_edge.storage import connect
from mesh_edge.telemetry import Collector, host_values
from mesh_edge.transports import FakeTransport


def gui_get():
    """Time only the existing aggregate stats endpoint. Output contains no response body."""
    start = time.monotonic()
    conn = http.client.HTTPConnection("127.0.0.1", 8081, timeout=2)
    try:
        conn.request("GET", "/api/v1/stats")
        r = conn.getresponse()
        if r.status != 200:
            return None
        r.read(65536)
        return (time.monotonic() - start) * 1000
    except OSError:
        return None
    finally:
        conn.close()


def distribution(samples):
    if not samples:
        return {"n": 0}
    return {
        "n": len(samples),
        "median": round(statistics.median(samples), 3),
        "p95": round(sorted(samples)[math.ceil(len(samples) * 0.95) - 1], 3),
        "max": round(max(samples), 3),
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("scenario", choices=("baseline", "meshdiag", "all", "guard"))
    p.add_argument(
        "--station",
        action="store_true",
        help="Read local station metadata and time GUI aggregate GET",
    )
    p.add_argument("--ticks", type=int, default=3)
    p.add_argument("--interval", type=int, default=10, help="Interval between station observations")
    p.add_argument("--burst", type=int, default=8, help="Synthetic request groups per tick")
    args = p.parse_args()
    if not 1 <= args.ticks <= 2000 or not 1 <= args.burst <= 100 or not 10 <= args.interval <= 30:
        p.error("ticks 1..2000, groups per tick 1..100 and station interval 10..30 s")
    gui_ms, active_ms, available, temp = [], [], [], []
    gui_failures = 0
    source = {}
    synthetic_requests = accepted_channels = 0
    started_cpu = time.process_time()
    started_wall = time.time()
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="mesh-edge-benchmark-") as tmp:
        dbfile = Path(tmp) / "benchmark.sqlite"
        key = "b4" * 32
        config = Config(
            mode="SHADOW",
            meshdiag=True,
            wywo=True,
            linkiq=True,
            channels=("#test",),
            users={key: "Bench"},
        )
        stamp = [time.time()]
        collector = Collector()
        if args.scenario != "baseline":
            db = connect(str(dbfile))
            diag = Diagnostics(db)
        if args.scenario in {"all", "guard"}:
            commands = Commands(db, config, lambda: stamp[0])
            governor = Governor(db, config, commands, lambda: stamp[0])
            # Only a private synthetic database and a pure in-memory transport exist.
            with db:
                db.execute("INSERT OR REPLACE INTO settings VALUES('tx_kill','false')")
            transport = FakeTransport()
            model = Interpreter(enabled=args.scenario == "guard")

            def dm(command, seq):
                nonlocal synthetic_requests
                synthetic_requests += 1
                stamp[0] += 61
                obs = dict(
                    request_id=f"r{seq}",
                    packet_id=f"p{seq}",
                    reception_id=f"rx{seq}",
                    verified=True,
                    public_key=key,
                    route="direct",
                    snr_db=seq % 21 - 10,
                    rssi_dbm=-100,
                )
                dm = dict(
                    obs,
                    type="dm",
                    text=command,
                    observation=obs,
                    simulation=dict(
                        learned_directed=True,
                        resources_ok=True,
                        queue_clear=True,
                        estimated_local_ms=30,
                        local_tx_pct=1,
                    ),
                )
                reply = commands.dispatch(dm)
                if reply:
                    governor.simulate(dm, reply, transport)

            for seq, cmd in enumerate(("REG", "YES", "LINK ON", "YES")):
                dm(cmd, seq)
        for tick in range(args.ticks):
            start_tick = time.monotonic()
            if args.station:
                latency = gui_get()
                if latency is None:
                    gui_failures += 1
                else:
                    gui_ms.append(latency)
            host = host_values()
            if "mem_available_mib" in host:
                available.append(host["mem_available_mib"])
            if "cpu_temp_c" in host:
                temp.append(host["cpu_temp_c"])
            if args.scenario != "baseline":
                if args.station:
                    event = collector.sample()
                    source = event["availability"]
                else:
                    event = dict(
                        timestamp=started_wall + tick * 20,
                        source="synthetic",
                        values={"noise_floor_dbm": -114 + (tick % 3), "mem_available_mib": 480},
                        counters={"rx_count": tick * 10, "total_airtime_ms": 60 * tick},
                        packets=[
                            {
                                "rssi_dbm": -95,
                                "snr_db": -3,
                                "is_duplicate": i % 8 == 0,
                                "route_type": "flood",
                                "packet_type": 2,
                            }
                            for i in range(10)
                        ],
                    )
                diag.ingest(event)
            if args.scenario in {"all", "guard"}:
                for group in range(args.burst):
                    seq = 10 + (tick * args.burst + group) * 3
                    # Advancing synthetic time exercises quota windows without waiting or radiating.
                    if group % 3 == 0:
                        stamp[0] += 601
                    decision = commands.collect(
                        dict(
                            type="channel",
                            public_channel=True,
                            channel="#test",
                            packet_id=f"c{seq}",
                            sender="Synthetic",
                            text="@[Bench] !hold Synthetic reply.",
                        )
                    )
                    accepted_channels += decision == "held"
                    for i, cmd in enumerate(("LINK", "?", "LINK HIST")):
                        dm(cmd, seq + i)
                    if args.scenario == "guard":
                        # Power and thermal-throttle state are unverified on this installation.
                        # Also exercise explicit memory and traffic pressure every other group.
                        headroom = Headroom(
                            300 if group % 2 == 0 else host.get("mem_available_mib"),
                            group % 2 != 0,
                            None,
                            True,
                            None,
                        )
                        model.explain("noise", -118, -110, 15, headroom)
            active_ms.append(1000 * (time.monotonic() - start_tick))
            if args.station and tick < args.ticks - 1:
                time.sleep(max(0, args.interval - (time.monotonic() - start_tick)))
        elapsed = time.monotonic() - started
        cpu = time.process_time() - started_cpu
        result = dict(
            scenario=args.scenario,
            station=args.station,
            ticks=args.ticks,
            elapsed_s=round(elapsed, 3),
            cpu_s=round(cpu, 3),
            cpu_core_pct=round(100 * cpu / elapsed, 2),
            tick_ms=distribution(active_ms),
            gui_ms=distribution(gui_ms),
            gui_failures=gui_failures,
            sources=source,
            mem_available_mib=distribution(available),
            min_available_mib=min(available, default=None),
            cpu_temp_c=distribution(temp),
            database_bytes=dbfile.stat().st_size if dbfile.exists() else 0,
            edge_rf_attempts=0,
            synthetic_requests=synthetic_requests,
            synthetic_held=accepted_channels,
        )
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        result["peak_rss_mib"] = round(peak / (1048576 if sys.platform == "darwin" else 1024), 2)
        if args.scenario in {"all", "guard"}:
            result["simulated_acked"] = db.execute(
                "SELECT count(*) FROM delivery_transactions WHERE state='ACKNOWLEDGED'"
            ).fetchone()[0]
            result["skipped_ai"] = model.skipped
        if args.scenario != "baseline":
            db.close()
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
