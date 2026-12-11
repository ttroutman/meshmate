"""Matched offline repeater trials against pinned, staged packages using MemoryRadio."""

import argparse
import asyncio
import io
import json
import math
import multiprocessing
import os
from pathlib import Path
import sys
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def shadow_worker(stop, ready, runs):
    from mesh_edge.cli import replay

    os.nice(10)
    fixture = (ROOT / "fixtures/station.jsonl").read_text()
    while not stop.is_set():
        list(replay(io.StringIO(fixture)))
        runs.value += 1
        ready.set()
        stop.wait(0.1)


async def trial(frames):
    from openhop_core.node.dispatcher import Dispatcher
    from openhop_core.protocol import Packet
    from repeater.engine import RepeaterHandler
    from deploy.live.test_directed_reply import MemoryRadio

    class TimedMemoryRadio(MemoryRadio):
        async def send(self, data):
            await asyncio.sleep(0.015)
            return await super().send(data)

    radio = TimedMemoryRadio()
    dispatcher = Dispatcher(radio)
    config = {"radio": {"spreading_factor": 7, "bandwidth": 125000, "coding_rate": 5,
                         "preamble_length": 8}, "delays": {"tx_delay_factor": 0},
              "duty_cycle": {"max_airtime_per_minute": 60_000}}
    with patch.object(RepeaterHandler, "_start_background_tasks"), patch(
        "repeater.engine.StorageCollector", return_value=None
    ):
        engine = RepeaterHandler(config, dispatcher, 9)
    task = asyncio.create_task(dispatcher.run_forever())
    await asyncio.sleep(0)
    latency = []
    try:
        start = time.monotonic()
        for i, wire in enumerate(frames):
            # Fixed offered cadence in both conditions. Reuse the same serialized
            # fixtures across fresh engines so dedup and frame composition match.
            await asyncio.sleep(max(0, start + i * 0.025 - time.monotonic()))
            packet = Packet()
            if not packet.read_from(wire):
                raise ValueError("invalid synthetic advert")
            previous = engine.forward_latency.sum_us
            if not await engine(packet):
                raise RuntimeError("synthetic forward was suppressed")
            latency.append((engine.forward_latency.sum_us - previous) / 1000)
        if len(radio.wires) != len(frames) or engine.forward_latency.count != len(frames):
            raise RuntimeError("incomplete forward observations")
    finally:
        await dispatcher.stop()
        await task
    latency.sort()
    return {"n": len(latency), "p50_ms": latency[(len(latency) - 1) // 2],
            "p95_ms": latency[math.ceil(0.95 * len(latency)) - 1], "max_ms": latency[-1]}


def main():
    from openhop_core.protocol import LocalIdentity, PacketBuilder

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pairs", type=int, default=3)
    parser.add_argument("--samples", type=int, default=100)
    args = parser.parse_args()
    if not (3 <= args.pairs <= 10 and 100 <= args.samples <= 200):
        parser.error("use 3–10 pairs with 100–200 samples each")
    identity = LocalIdentity(bytes(range(32)))
    frames = [PacketBuilder.create_self_advert(identity, f"Bench{i:05d}").write_to()
              for i in range(args.samples)]
    context = multiprocessing.get_context("spawn")
    pairs = []
    for index in range(args.pairs):
        pair = {}
        for mode in (("baseline", "shadow") if index % 2 == 0 else ("shadow", "baseline")):
            worker = None
            if mode == "shadow":
                stop, ready, runs = context.Event(), context.Event(), context.Value("i", 0)
                worker = context.Process(target=shadow_worker, args=(stop, ready, runs), daemon=True)
                worker.start()
            try:
                if worker and not ready.wait(10):
                    raise RuntimeError("shadow worker did not complete its first replay")
                initial_runs = runs.value if worker else 0
                pair[mode] = asyncio.run(trial(frames))
                if worker:
                    pair["completed_replays"] = runs.value - initial_runs
                    if pair["completed_replays"] < 1 or not worker.is_alive():
                        raise RuntimeError("shadow workload failed")
            finally:
                if worker:
                    stop.set()
                    worker.join(10)
                    if worker.is_alive():
                        worker.terminate()
                        worker.join()
        pair["p95_change_pct"] = round(100 * (pair["shadow"]["p95_ms"] / pair["baseline"]["p95_ms"] - 1), 2)
        pairs.append(pair)
    print(json.dumps({"matched_pairs": pairs, "physical_transmissions": 0}))


if __name__ == "__main__":
    main()
