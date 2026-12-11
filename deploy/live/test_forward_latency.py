"""Pinned native engine forwarding through MemoryRadio, with no physical transport."""

import unittest
from importlib.util import find_spec
from unittest.mock import patch

if not find_spec("repeater") or not find_spec("repeater.forward_latency"):
    raise unittest.SkipTest("requires staged repeater with latency counters")

from openhop_core.protocol import LocalIdentity, PacketBuilder
from repeater.web.pilot_stats import aggregate
from deploy.live import test_directed_reply as fixtures


class ForwardTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.DirectedTests.asyncSetUp

    async def test_only_successful_incoming_main_forwards_are_timed(self):
        identity = LocalIdentity(bytes(range(64, 96)))
        def advert(name):
            return PacketBuilder.create_self_advert(identity, name, route_type="flood")

        frame = advert("test1")
        self.assertTrue(await self.engine(frame))
        self.assertEqual(len(self.radio.wires), 1)
        totals = await aggregate(self.daemon)
        histogram = totals["forward_latency_histogram"]
        self.assertEqual(histogram["count"], totals["forward_latency_count"])
        self.assertEqual(histogram["sum_us"], totals["forward_latency_sum_us"])
        self.assertEqual(sum(histogram["counts"]), 1)
        self.assertGreater(histogram["sum_us"], 0)
        self.assertFalse(await self.engine(frame))
        self.assertTrue(await self.engine(advert("local"), local_transmission=True))
        self.assertEqual(self.engine.forward_latency.snapshot(), histogram)

        async def fail(_):
            raise RuntimeError("synthetic radio error")
        with patch.object(self.radio, "send", fail):
            self.assertFalse(await self.engine(advert("failed")))
        self.assertEqual(self.engine.forward_latency.snapshot(), histogram)
        with patch.object(self.engine.forward_latency, "observe", side_effect=RuntimeError):
            self.assertTrue(await self.engine(advert("telemetry fault")))


if __name__ == "__main__":
    unittest.main()
