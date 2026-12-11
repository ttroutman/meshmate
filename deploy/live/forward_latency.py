"""Anonymous timing of successful incoming repeater forwards on the engine loop."""

from bisect import bisect_left
from time import monotonic_ns


def bounds():
    # Integer-only geometric buckets. First bucket is [0, 1] ms; last is > 180 s.
    edges = [1]
    while edges[-1] < 180_000:
        edges.append(min(180_000, (edges[-1] * 105 + 99) // 100))
    return tuple(edges)


UPPER_MS = bounds()
UPPER_US = tuple(edge * 1000 for edge in UPPER_MS)


class ForwardLatency:
    def __init__(self):
        self.epoch = monotonic_ns()
        self.counts = [0] * (len(UPPER_MS) + 1)
        self.count = self.sum_us = 0

    def observe(self, start_ns):
        elapsed_us = (monotonic_ns() - start_ns) // 1000
        if elapsed_us < 0:
            return
        self.count += 1
        self.sum_us += elapsed_us
        self.counts[bisect_left(UPPER_US, elapsed_us)] += 1

    def snapshot(self):
        return {"epoch": self.epoch, "count": self.count, "sum_us": self.sum_us,
                "upper_ms": list(UPPER_MS), "counts": self.counts.copy()}
