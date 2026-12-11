import unittest
from unittest.mock import patch

from deploy.live.forward_latency import ForwardLatency
from tools.forward_timing import classify, interval


class TimingTests(unittest.TestCase):
    def test_intervals_quantiles_and_restart(self):
        timings = ForwardLatency()
        initial = timings.snapshot()
        with patch("deploy.live.forward_latency.monotonic_ns", return_value=20_000_000):
            for _ in range(95):
                timings.observe(10_000_000)
            for _ in range(5):
                timings.observe(0)
        sample = interval(initial, timings.snapshot())
        self.assertEqual(sample, {"samples": 100, "mean_ms": 10.5, "p95_lower_ms": 9, "p95_upper_ms": 10})
        self.assertIsNone(interval(initial, initial)["p95_upper_ms"])
        with self.assertRaises(ValueError):
            interval(timings.snapshot(), initial)
        with self.assertRaises(ValueError):
            interval(initial, initial | {"epoch": initial["epoch"] + 1})

    def test_bounded_overflow_and_ambiguous_or_sparse_comparisons(self):
        timings = ForwardLatency()
        initial = timings.snapshot()
        with patch("deploy.live.forward_latency.monotonic_ns", return_value=181_000_000_000):
            timings.observe(0)
        sample = interval(initial, timings.snapshot())
        self.assertEqual(sample["p95_lower_ms"], 180_000)
        self.assertIsNone(sample["p95_upper_ms"])
        simple = {"samples": 100, "p95_lower_ms": 100, "p95_upper_ms": 105}
        self.assertEqual(classify(simple, sample), "insufficient samples")
        self.assertEqual(classify(simple, sample | {"samples": 100}), "insufficient percentile bounds")
        self.assertTrue(classify(simple, simple).startswith("within"))
        self.assertTrue(classify(simple, simple | {"p95_lower_ms": 107, "p95_upper_ms": 113}).startswith("inconclusive"))
        self.assertTrue(classify(simple, simple | {"p95_lower_ms": 116, "p95_upper_ms": 121}).startswith("exceeds"))
