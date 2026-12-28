"""Own floods at their first hop: openHop's engine, router, dispatcher and companion over a MemoryRadio.

A reply lost at the first hop on its way to a handset 14 repeaters away is in test_multihop_delivery.py.
"""

import asyncio
import os
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from importlib.util import find_spec
from unittest.mock import call, patch

if not find_spec("repeater") or not find_spec("repeater.first_hop"):
    raise unittest.SkipTest("requires staged repeater with first_hop")

from openhop_core.protocol import Packet, PathUtils
from openhop_core.protocol.constants import ROUTE_TYPE_DIRECT, ROUTE_TYPE_FLOOD
from openhop_core.protocol.packet_utils import PacketHeaderUtils
from repeater import first_hop
from repeater.data_acquisition.storage_collector import StorageCollector
from deploy.live import test_directed_reply as fixtures

DM, ADVERT, CHANNEL, PATH, TRACE = 2, 4, 5, 8, 9
# The station waits seconds. A repeat needs a tenth of a second more silence than a first send, here too.
SILENCE, LISTEN, PATIENCE = 0.05, 0.2, 0.4
STATIONS_PATIENCE = first_hop.PATIENCE


def packet(kind, route=ROUTE_TYPE_FLOOD, relays=0, addresses=b"\x31\x09"):
    made = Packet()
    made.header = PacketHeaderUtils.create_header(kind, route)
    made.payload = bytearray(addresses + os.urandom(38))
    made.payload_len = 40
    made.set_path(b"\x12" * relays, PathUtils.encode_path_len(1, relays))
    return made


class FirstHopTests(unittest.IsolatedAsyncioTestCase):
    repath_request, request, subscription, set_route = (
        getattr(fixtures.DirectedTests, name) for name in ("repath_request", "request", "subscription", "set_route"))

    async def asyncSetUp(self):
        self.enterContext(patch.multiple(first_hop, SILENCE=SILENCE, LISTEN=(LISTEN, LISTEN), PATIENCE=PATIENCE))
        await fixtures.DirectedTests.asyncSetUp(self)
        self.hop = self.engine.first_hop
        del self.hop.after_send          # The fixture switches the repeats off.
        self.engine.tx_delay_factor = 0  # No wait before a first send. The tests about that wait set it.
        self.daemon.path_helper = self.daemon.advert_helper = None  # The router looks at both.
        self.times = []
        send = self.radio.send

        async def timed(data):
            self.times.append(time.monotonic())
            return await send(data)

        self.radio.send = timed

    async def inject(self, made):
        """One of the station's identities sends this packet."""
        return await self.daemon.router.inject_packet(made)

    async def hear(self, wire, relays=1):
        """A copy of this packet arrives with so many relays in its path."""
        copy = Packet()
        copy.read_from(wire)
        copy.set_path(b"\x56" * relays, PathUtils.encode_path_len(1, relays))
        await self.daemon.dispatcher._process_received_packet(copy.write_to(), -90, 5.0)

    async def others_talk(self):
        await self.hear(packet(ADVERT, ROUTE_TYPE_DIRECT).write_to(), 3)

    async def until(self, condition):
        async with asyncio.timeout(5):
            while not condition():
                await asyncio.sleep(0.005)

    async def over(self):
        """The module is done with every flood so far and keeps nothing of it."""
        await self.until(lambda: not self.hop.tasks)
        self.assertEqual(self.hop.unheard, {})

    def patient(self, silence=SILENCE):
        """For a test in which only silence may end a wait: a short pause of the computer must not end it."""
        self.enterContext(patch.multiple(first_hop, SILENCE=silence, PATIENCE=2))

    def assertNotWatched(self):
        self.assertFalse(self.hop.unheard or self.hop.tasks)

    def assertSent(self, times):
        """So many packets went out, and the packet log has a row for each of them and no other."""
        self.assertEqual((len(self.radio.wires), len(self.engine.recent_packets)), (times, times))

    # After the send

    async def test_a_flood_that_nobody_repeats_goes_out_three_times_with_the_same_bytes(self):
        for kind in (DM, ADVERT, CHANNEL, PATH):
            with self.subTest(kind=kind):
                self.radio.wires.clear()
                self.times.clear()
                engine, made = self.engine, packet(kind)
                before = engine.sent_flood_count, engine.forwarded_count, engine.airtime_mgr.total_airtime_ms
                self.assertTrue(await self.inject(made))
                self.assertEqual(len(self.radio.wires), 1)
                await self.over()
                self.assertEqual(self.radio.wires, [made.write_to()] * 3)
                for one, two in zip(self.times, self.times[1:]):
                    self.assertGreaterEqual(two - one, LISTEN - 0.005)
                # Each time on the air is counted and charged. openHop's total stays the sum of its parts.
                cost = engine.airtime_mgr.calculate_airtime(made.get_raw_length())
                self.assertEqual((engine.sent_flood_count - before[0], engine.forwarded_count - before[1]), (3, 3))
                self.assertAlmostEqual(engine.airtime_mgr.total_airtime_ms - before[2], 3 * cost)

    async def test_the_time_to_listen_is_drawn_for_every_repeat(self):
        # Another station with this module that waited for the same silence sends at the same moment. If both
        # listened for the same time, all their sends would meet.
        with patch.object(first_hop, "LISTEN", (0.1, 0.5)), patch.object(
                first_hop.random, "uniform", side_effect=(0.45, 0.2)) as drawn:
            await self.inject(packet(DM))
            await self.over()
        self.assertEqual(drawn.call_args_list, [call(0.1, 0.5)] * 2)
        first, second = (two - one for one, two in zip(self.times, self.times[1:]))
        self.assertTrue(first >= 0.445 and second >= 0.195, (first, second))

    async def test_a_copy_from_a_neighbour_ends_it(self):
        for sends in (1, 2):
            with self.subTest(sends=sends):
                self.radio.wires.clear()
                await self.inject(packet(DM))
                await self.until(lambda: len(self.radio.wires) == sends)
                await self.hear(self.radio.wires[0], relays=0)  # No relay in it: not from a neighbour.
                await self.hear(packet(DM).write_to())          # Another packet.
                self.assertTrue(self.hop.unheard)
                await self.hear(self.radio.wires[0])
                await self.over()
                self.assertEqual(len(self.radio.wires), sends)

    async def test_a_copy_that_comes_while_the_repeat_waits_for_silence_ends_it(self):
        await self.inject(packet(DM))
        talking = [True]
        self.radio.is_receiving_packet = lambda: bool(talking)
        await asyncio.sleep(LISTEN + PATIENCE / 2)
        self.assertEqual(len(self.radio.wires), 1)
        talking.clear()
        await self.hear(self.radio.wires[0], relays=5)
        heard = self.hop.last
        await self.over()
        self.assertSent(1)
        self.assertEqual(self.hop.last, heard)  # Nothing was sent, so the next flood waits for nothing more.

    async def test_the_receipt_of_a_dm_ends_it_although_no_repeater_was_heard(self):
        # As from somebody in direct range, where no repeater has to pass anything on.
        dm, receipt, earlier = packet(DM), *(packet(PATH, addresses=b"\x09\x31") for _ in range(2))
        await self.hear(earlier.write_to(), relays=2)
        await self.inject(dm)
        for other in (earlier,                                  # One more copy of the receipt of an earlier DM.
                      packet(PATH, addresses=b"\x09\x32"),      # From somebody else.
                      packet(PATH, addresses=b"\x10\x31"),      # To somebody else.
                      packet(PATH, ROUTE_TYPE_DIRECT, addresses=b"\x09\x31"),
                      packet(DM, addresses=b"\x09\x31")):       # The phone floods its own message once more.
            await self.hear(other.write_to())
        await self.until(lambda: len(self.radio.wires) == 2)
        await self.hear(receipt.write_to(), relays=0)
        await self.over()
        self.assertEqual(len(self.radio.wires), 2)

    async def test_a_receipt_ends_only_the_repeats_of_the_dm_it_belongs_to(self):
        dm, elsewhere, route = packet(DM), packet(DM, addresses=b"\x32\x09"), packet(PATH)
        self.patient()
        for made in (dm, elsewhere, route):
            await self.inject(made)
        await self.hear(packet(PATH, addresses=b"\x09\x31").write_to(), relays=0)
        await self.over()
        self.assertEqual([self.radio.wires.count(made.write_to()) for made in (dm, elsewhere, route)], [1, 3, 3])

    async def test_a_busy_transmitter_costs_one_repeat_and_nothing_else(self):
        await self.inject(packet(DM))
        repeats, schedule = [], self.engine.schedule_retransmit

        async def scheduled(*args, **kwargs):
            repeats.append(await schedule(*args, **kwargs))
            return repeats[-1]

        with patch.object(self.engine, "schedule_retransmit", scheduled):
            async with self.engine._tx_lock:
                await self.until(lambda: repeats and repeats[0].done())
            self.assertSent(1)
            await self.over()
        self.assertSent(2)

    async def test_the_duty_cycle_applies_to_every_repeat(self):
        made, manager = packet(DM), self.engine.airtime_mgr
        cost = manager.calculate_airtime(made.get_raw_length())
        manager.record_tx(manager.max_airtime_per_minute - 2.5 * cost)
        self.assertTrue(await self.inject(made))
        await self.over()
        self.assertSent(2)

    async def test_nothing_goes_out_again_in_no_tx_mode_or_after_a_shutdown(self):
        await self.inject(packet(DM))
        self.config["repeater"] = {"mode": "no_tx"}
        await self.over()
        self.assertEqual(len(self.radio.wires), 1)
        self.config["repeater"] = {"mode": "monitor"}
        await self.inject(packet(DM))
        await self.daemon.dispatcher.stop()
        await self.over()
        self.assertEqual(len(self.radio.wires), 2)

    async def test_every_repeat_has_a_row_of_its_own_in_the_packet_log(self):
        with tempfile.TemporaryDirectory() as folder:
            store = StorageCollector({**self.config, "storage": {"storage_dir": folder},
                                      "metrics": {"rrd_enabled": False}})
            self.addCleanup(setattr, self.engine, "storage", None)
            self.engine.storage, made = store, packet(DM)
            self.radio.reply = {"lbt_attempts": 1, "lbt_backoff_delays_ms": [100], "lbt_channel_busy": False}
            with self.assertLogs("FirstHop", "INFO") as log:
                await self.inject(made)
                self.radio.reply = {"lbt_attempts": 2, "lbt_backoff_delays_ms": [100, 200], "lbt_channel_busy": True}
                await self.over()
            store.close()
            with closing(sqlite3.connect(store.sqlite_handler.sqlite_path)) as db:
                rows = db.execute(
                    "SELECT timestamp, tx_delay_ms, packet_hash, raw_packet, type, transmitted, is_duplicate, "
                    "lbt_channel_busy, lbt_attempts, lbt_backoff_delays_ms FROM packets ORDER BY id").fetchall()
        self.assertEqual([line[-6:] for line in log.output], ["1 of 2", "2 of 2"])
        self.assertEqual(len(rows), 3)
        digest = made.calculate_packet_hash().hex().upper()[:16]
        for row, sent, checks in zip(rows, self.times, ((0, 1, "[100]"), *[(1, 2, "[100, 200]")] * 2)):
            self.assertEqual(row[2:], (digest, made.write_to().hex(), DM, 1, 0, *checks))
            self.assertAlmostEqual(row[0] - rows[0][0], sent - self.times[0], delta=0.1)
        for row in rows[1:]:
            self.assertAlmostEqual(row[1] / 1000, row[0] - rows[0][0], places=3)
        self.assertEqual([row["tx_delay_ms"] for row in self.engine.recent_packets], [row[1] for row in rows])

    async def test_a_changed_region_or_hash_width_does_not_change_the_bytes(self):
        await self.inject(packet(ADVERT))
        self.daemon.dispatcher.default_flood_transport_key = b"k" * 16
        self.daemon.dispatcher.path_hash_mode = 2
        await self.over()
        self.assertEqual(self.radio.wires, self.radio.wires[:1] * 3)
        await self.inject(packet(ADVERT))
        self.assertNotEqual(self.radio.wires[3][0], self.radio.wires[0][0])  # A new packet does get them.
        await self.over()
        self.assertEqual(self.radio.wires[3:], self.radio.wires[3:4] * 3)

    async def test_repeats_that_wait_for_the_same_silence_go_out_one_after_the_other(self):
        self.patient()
        for kind in (PATH, DM):
            await self.inject(packet(kind))
        await asyncio.sleep(LISTEN - SILENCE)
        await self.others_talk()
        await self.over()
        self.assertEqual(len(self.radio.wires), 6)
        for one, two in zip(self.times[2:], self.times[3:]):
            self.assertGreaterEqual(two - one, SILENCE + 0.095)

    async def test_a_reply_of_the_bot_is_repeated_and_still_waits_for_one_receipt(self):
        _, args = self.repath_request()
        self.set_route(-1, b"")
        quote = await self.request("quote", **args)
        sent = await self.request("send", quote_token=quote["quote_token"], **args)
        self.assertTrue(sent["sent"] and sent["is_flood"], sent)
        await self.over()
        self.assertEqual(self.radio.wires, self.radio.wires[:1] * 3)
        self.assertEqual(list(self.bridge._pending_ack_crcs), [quote["expected_ack"]])
        self.assertEqual(self.bridge.stats.get_totals()["flood_tx"], 1)

    async def test_the_number_of_floods_listened_for_is_limited(self):
        twice = packet(CHANNEL)
        with patch.object(first_hop, "WATCHED", 3):
            for made in (twice, twice, packet(PATH), packet(PATH), packet(PATH)):
                self.assertTrue(await self.inject(made))
            self.assertEqual((len(self.hop.unheard), len(self.hop.tasks)), (3, 3))

    # Before the send

    async def test_a_flood_waits_for_silence_and_its_row_says_how_long(self):
        self.engine.tx_delay_factor = 50
        start = time.monotonic()
        await self.others_talk()
        await self.inject(packet(DM))
        waited, row = self.times[0] - start, self.engine.recent_packets[-1]
        self.assertTrue(SILENCE <= waited < PATIENCE, waited)
        self.assertTrue(SILENCE / 2 < row["tx_delay_ms"] / 1000 <= waited, row["tx_delay_ms"])

    async def test_a_flood_waits_no_longer_than_openhops_random_time_can_be(self):
        made = packet(DM)
        for factor in (0, 0.5, 2, 50):  # And 5000 is the most that openHop draws.
            with self.subTest(factor=factor), patch.object(first_hop, "PATIENCE", STATIONS_PATIENCE), patch(
                    "repeater.engine.secrets.randbelow", return_value=5000), patch.object(self.hop, "quiet") as quiet:
                self.engine.tx_delay_factor = factor
                longest = self.engine._calculate_tx_delay(made)
                await self.hop.before_send(made, longest)
                self.assertAlmostEqual(quiet.call_args.args[0], longest)

    async def test_a_flood_and_its_repeats_go_out_although_the_others_talk_on(self):
        self.engine.tx_delay_factor = 50
        self.radio.is_receiving_packet = lambda: True
        start = time.monotonic()
        await self.inject(packet(DM))
        self.assertTrue(PATIENCE - 0.005 <= self.times[0] - start < 2 * PATIENCE, self.times[0] - start)
        await self.over()
        waits = [two - one for one, two in zip(self.times, self.times[1:])]
        self.assertEqual(len(waits), 2)
        self.assertTrue(LISTEN + PATIENCE - 0.005 <= min(waits) < LISTEN + PATIENCE + 0.15, waits)

    async def test_a_reception_counts_until_its_end_even_if_openhop_reports_it_later_or_never(self):
        # The SX1262 driver ends its flag with the packet. The report of a clean packet comes at least ten
        # milliseconds later, a damaged one has none.
        self.patient(silence=0.2)
        self.engine.tx_delay_factor = 50
        self.hop.after_send = lambda *_: None  # No repeats. They would look at the radio, too.
        for name, after_another, reported in (("clean", False, True), ("damaged", False, False),
                                              ("damaged, within the silence after another", True, False)):
            with self.subTest(name):
                self.hop.last = 0.0
                if after_another:
                    await self.others_talk()
                begins = time.monotonic() + 0.05 * after_another
                ends = begins + 0.14
                self.radio.is_receiving_packet = lambda: begins <= time.monotonic() < ends
                sending = asyncio.create_task(self.inject(packet(DM)))
                await asyncio.sleep(ends + 0.02 - time.monotonic())
                if reported:
                    await self.others_talk()
                await sending
                self.assertGreaterEqual(self.times[-1] - ends, 0.1)  # Near zero if it did not count.

    async def test_a_flood_does_not_follow_right_behind_another_packet_of_this_station(self):
        self.engine.tx_delay_factor, send, spans, rows = 50, self.radio.send, [], self.engine.recent_packets

        async def slow(data):
            began = time.monotonic()
            await asyncio.sleep(0.1)
            spans.append((began, time.monotonic()))
            return await send(data)

        self.radio.send = slow
        self.patient(silence=0.2)
        self.enterContext(patch.object(self.engine, "_calculate_tx_delay", return_value=0))
        for name, own, sent in (("while it forwards", False, 0), ("after a forward", False, 1),
                                ("after a repeat", True, 2)):
            with self.subTest(name):
                made = packet(ADVERT, relays=0 if own else 2)
                other = asyncio.create_task(self.inject(made) if own else self.engine(made))
                await self.until(lambda: len(rows) == sent and (sent or self.engine._tx_lock.locked()))
                await self.inject(packet(DM))
                await other
                dm = max(sent, 1)  # So many packets went out before it.
                self.assertGreaterEqual(spans[dm][0] - spans[dm - 1][1], 0.195)
                self.hop.unheard.clear()
                await self.over()
                spans.clear()
                rows.clear()

    async def test_an_answer_goes_before_a_repeat_that_waits_for_the_same_silence(self):
        self.engine.tx_delay_factor, receipt, answer, talking = 50, packet(PATH), packet(DM), [True]
        self.patient()
        await self.inject(receipt)
        self.radio.is_receiving_packet = lambda: bool(talking)
        await asyncio.sleep(LISTEN + 0.05)  # The receipt was not repeated and is due again.
        first = asyncio.create_task(self.inject(answer))
        await asyncio.sleep(0.01)
        self.assertEqual(len(self.radio.wires), 1)
        talking.clear()
        await self.others_talk()            # The last packet of the others. From here both wait.
        await first
        await self.until(lambda: len(self.radio.wires) == 3)
        self.assertEqual(self.radio.wires, [receipt.write_to(), answer.write_to(), receipt.write_to()])
        self.assertGreaterEqual(self.times[2] - self.times[1], SILENCE + 0.095)

    # What it leaves alone

    async def test_nothing_but_a_flood_that_starts_here_waits_or_goes_out_again(self):
        # MeshCore's repeaters pass on the types from request to PATH, and no other.
        self.assertEqual([kind for kind in range(16) if first_hop.starts_here(packet(kind))], list(range(9)))
        self.engine.tx_delay_factor = 50
        with patch.object(self.engine, "_calculate_tx_delay", return_value=0.01):
            for name, made, own in (("directed", packet(DM, ROUTE_TYPE_DIRECT, 2), True),
                                    ("zero-hop advert", packet(ADVERT, ROUTE_TYPE_DIRECT), True),
                                    ("trace", packet(TRACE, ROUTE_TYPE_DIRECT), True),
                                    ("with a relay in its path", packet(DM, relays=1), True),
                                    ("forwarded", packet(DM, relays=2), False),
                                    ("forwarded from its sender", packet(ADVERT), False)):
                with self.subTest(name), patch.object(self.hop, "before_send", wraps=self.hop.before_send) as asked:
                    already = len(self.radio.wires)
                    await self.others_talk()
                    self.assertTrue(await (self.inject(made) if own else self.engine(made)))
                    self.assertEqual(asked.called, own)
                    self.assertEqual(self.engine.recent_packets[-1]["tx_delay_ms"], 10)
                    self.assertNotWatched()
                    self.assertEqual(len(self.radio.wires), already + 1)
            self.config["repeater"] = {"mode": "no_tx"}
            self.assertFalse(await self.inject(packet(DM)))
            self.assertNotWatched()
            self.assertEqual(len(self.radio.wires), already + 1)

    async def test_an_error_in_here_stops_no_send_and_no_reception(self):
        broken, dispatcher = RuntimeError("synthetic"), self.daemon.dispatcher
        with patch.object(self.hop, "quiet", side_effect=broken), patch.object(
                self.engine, "_calculate_tx_delay", return_value=0.15), self.assertLogs("FirstHop", "WARNING") as log:
            start = time.monotonic()
            self.assertTrue(await self.inject(packet(DM)))
            self.assertGreaterEqual(self.times[0] - start, 0.145)  # After openHop's own random time.
            self.assertGreaterEqual(self.engine.recent_packets[0]["tx_delay_ms"], 145)
            await self.over()                                      # The same error in the repeat.
        self.assertEqual((len(log.output), len(self.radio.wires)), (2, 1))
        with patch.object(dispatcher, "_copy_packet_for_forward", side_effect=broken), self.assertLogs("FirstHop"):
            self.assertTrue(await self.inject(packet(DM)))
        self.assertNotWatched()
        await self.inject(packet(DM))
        with patch.object(self.radio, "send", side_effect=broken) as tried:
            await self.over()
        self.assertEqual(tried.call_count, 2)  # openHop would try an own packet twice. Each repeat is one try.
        self.assertSent(3)
        # openHop catches what a listener raises. The packet still reaches its handlers.
        handled = []

        async def handler(received):
            handled.append(received)

        dispatcher.register_fallback_handler(handler)
        with patch.object(self.hop, "unheard", 1):
            with self.assertRaises(AttributeError):
                self.hop.heard(packet(CHANNEL, relays=1), b"", {})
            await self.hear(packet(CHANNEL).write_to())
        self.assertEqual(len(handled), 1)


if __name__ == "__main__":
    unittest.main()
