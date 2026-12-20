"""A handset behind repeaters, with MeshCore's own routing between it and the station.

Every packet either end transmits is carried by a small model of the mesh: a flood gains
one hash per repeater, and a directed packet arrives only when its path names the repeaters
that are actually there, in order. The handset is openHop's stock companion. It answers a
flood with a PATH return, keeps the route a PATH teaches it, and sends the way the phone app
does: directed over a saved route, flooded without one, and flooded again when no receipt
comes. The station's side is the whole pilot: the staged plugin, the worker and its ledger.

The tests state what two stock companions do, then hold the station to the same result.
"""

import asyncio
import unittest
from importlib.util import find_spec

if not find_spec("repeater") or not find_spec("repeater.directed_reply"):
    raise unittest.SkipTest("requires staged openHop radio packages")

from openhop_core.companion.models import Contact
from openhop_core.protocol import LocalIdentity, Packet, PathUtils
from openhop_core.protocol.constants import PAYLOAD_TYPE_PATH
from repeater.companion.bridge import RepeaterCompanionBridge
from repeater.web.pilot_requests import FLOODS_PER_PEER, SETTLE_MIN

from deploy.live.test_command_roundtrip import MemoryFrame, PingFallbackRoundTrip

UNKNOWN = -1


def relay_ids(*names):
    """Three bytes for each repeater. A packet uses as many of them as its hash size says."""
    return [bytes([0xA0 + n, 0xB0 + n, 0xC0 + n]) for n in names]


class Chain:
    """handset - repeaters[0] - ... - repeaters[-1] - station. Neither end hears the other."""

    def __init__(self, repeaters):
        self.repeaters = list(repeaters)
        self.lost = []

    def carry(self, packet, toward_station):
        """The packet as the far end hears it, or None when no repeater passes it on."""
        heard = Packet()
        heard.read_from(packet.write_to())
        size = heard.get_path_hash_size()
        order = [relay[:size] for relay in (self.repeaters if toward_station else reversed(self.repeaters))]
        hashes = [bytes(entry) for entry in heard.get_path_hashes()]
        if heard.is_route_flood():
            # Each repeater forwards a flood once and adds its own hash.
            hashes += order
            heard.set_path(b"".join(hashes), PathUtils.encode_path_len(size, len(hashes)))
            return heard
        # A directed packet is forwarded only by the repeater its path names next.
        if hashes != order:
            self.lost.append(packet)
            return None
        heard.set_path(b"", PathUtils.encode_path_len(size, 0))
        return heard


class Handset:
    """A stock companion on the far side of a chain, and what its owner saw."""

    def __init__(self, harness, bridge, chain):
        self.harness, self.bridge, self.chain = harness, bridge, chain
        self.inbox, self.receipts, self.sent = [], [], []
        self.key = bridge._identity.get_public_key()
        bridge._packet_injector = self.transmit
        # The handlers were given the fixture's injector when the bridge was built.
        bridge._protocol_response_handler.set_packet_injector(self.transmit)
        bridge.add_push_callback("message_event", lambda event: self.inbox.append(event.text))
        bridge.add_push_callback("send_confirmed", lambda tag, *_: self.receipts.append(tag))
        bridge._protocol_response_handler.return_path_teacher._settle_s = 0

    async def transmit(self, packet, **kwargs):
        self.sent.append(packet)
        heard = self.chain.carry(packet, toward_station=True)
        if heard is not None:
            wire = MemoryFrame(heard.write_to())
            wire.edge_rx_metrics = (-106, -3.5)
            await self.harness.native.daemon.dispatcher._process_received_packet(wire, *wire.edge_rx_metrics)
        return True

    def route(self):
        contact = self.bridge.contacts.get_by_key(self.harness.native.sender)
        return contact.out_path_len, bytes(contact.out_path or b"")


class MultihopHarness(PingFallbackRoundTrip):
    def setUp(self):
        super().setUp()
        self.delivered = len(self.native.radio.wires)
        self.station_sent = []
        self.native.bridge._protocol_response_handler.return_path_teacher._settle_s = 0

    def behind(self, bridge, *repeaters):
        return Handset(self, bridge, Chain(repeaters))

    def station_route(self, handset):
        contact = self.native.bridge.contacts.get_by_key(handset.key)
        return contact.out_path_len, bytes(contact.out_path or b"")

    def set_routes(self, handset, *, station, phone):
        """What each end has saved for the other: (path_len, path), or UNKNOWN."""
        for bridge, key, route in ((self.native.bridge, handset.key, station),
                                   (handset.bridge, self.native.sender, phone)):
            length, path = (UNKNOWN, b"") if route == UNKNOWN else route
            bridge.contacts.update(Contact(public_key=key, out_path_len=length, out_path=path))

    def settle(self, handsets, seconds=0.9):
        """Carry what the station transmitted to the handsets until both ends are quiet."""
        loop = self.native.daemon.router  # noqa: F841 (keeps the fixture's loop alive in tracebacks)

        async def carry():
            clock = asyncio.get_running_loop()
            quiet_since = clock.time()
            while clock.time() - quiet_since < seconds:
                await self.native.settled()
                wires = self.native.radio.wires[self.delivered:]
                self.delivered += len(wires)
                for wire in wires:
                    packet = Packet()
                    packet.read_from(wire)
                    self.station_sent.append(packet)
                    for handset in handsets:
                        heard = handset.chain.carry(packet, toward_station=False)
                        if heard is not None:
                            await handset.bridge.process_received_packet(heard)
                    quiet_since = clock.time()
                await asyncio.sleep(0.02)

        self.run_async(asyncio.wait_for(carry(), 20))

    def station_texts(self, start=0):
        return [packet for packet in self.station_sent[start:] if packet.get_payload_type() == 2]

    def writes(self, handset, text, *, attempt=0, advance=61):
        """The handset's owner sends a DM the way the firmware routes it. The worker gets its turn."""
        self.now += advance
        before = len(self.station_sent)
        result = self.run_async(handset.bridge.send_text_message(
            self.native.sender, text, attempt=attempt, wait_for_ack=False, timestamp=self.now))
        self.assertTrue(result.success)
        self.settle([handset])
        self.pump()
        self.session.drain()
        return result, before

    def waits(self, handset, seconds, step=1):
        """Time passes a second at a time. The worker acts, and the mesh carries what it sends."""
        for _ in range(int(seconds / step)):
            self.now += step
            self.session.drain()
            self.settle([handset], 0.35)
            self.pump()
            self.session.drain()


class StockCompanions(unittest.IsolatedAsyncioTestCase):
    """What the premise rests on: two ordinary companions recover from each of these states."""

    async def asyncSetUp(self):
        self.chain = Chain(relay_ids(1, 2))
        self.ends = {}
        for name, seed in (("a", 32), ("b", 96)):
            identity = LocalIdentity(bytes(range(seed, seed + 32)))
            bridge = RepeaterCompanionBridge(identity, None)
            bridge._protocol_response_handler.return_path_teacher._settle_s = 0
            self.ends[name] = bridge
        a, b = self.ends["a"], self.ends["b"]
        a.inbox, b.inbox, a.receipts, b.receipts = [], [], [], []
        for bridge, other, toward in ((a, b, True), (b, a, False)):
            bridge.contacts.add(Contact(public_key=other._identity.get_public_key(), out_path_len=UNKNOWN))
            bridge.add_push_callback("message_event", lambda event, bridge=bridge: bridge.inbox.append(event.text))
            bridge.add_push_callback("send_confirmed", lambda tag, *_, bridge=bridge: bridge.receipts.append(tag))

            async def transmit(packet, other=other, toward=toward, **kwargs):
                heard = self.chain.carry(packet, toward_station=toward)
                if heard is not None:
                    await other.process_received_packet(heard)
                return True

            bridge._packet_injector = transmit
            bridge._protocol_response_handler.set_packet_injector(transmit)

    async def send(self, sender, receiver, text, stamp):
        """The phone app's rule: two directed tries, then forget the route and flood."""
        key = receiver._identity.get_public_key()
        for attempt in range(3):
            if attempt == 2:
                sender.reset_path(key)
            result = await sender.send_text_message(key, text, attempt=attempt, wait_for_ack=False, timestamp=stamp)
            await asyncio.sleep(1.0)
            if result.expected_ack in sender.receipts:
                return attempt + 1, result.is_flood
        return None, None

    def route(self, bridge, other):
        contact = bridge.contacts.get_by_key(other._identity.get_public_key())
        return contact.out_path_len, bytes(contact.out_path or b"")

    async def test_first_message_floods_and_both_ends_then_hold_the_route(self):
        a, b = self.ends["a"], self.ends["b"]
        self.assertEqual(await self.send(a, b, "hello", 1900000000), (1, True))
        self.assertEqual(b.inbox, ["hello"])
        self.assertEqual(self.route(a, b), (2, b"\xa1\xa2"))
        self.assertEqual(self.route(b, a), (2, b"\xa2\xa1"))
        self.assertEqual(await self.send(b, a, "hello back", 1900000100), (1, False))
        self.assertEqual(a.inbox, ["hello back"])

    async def test_a_reply_without_a_route_floods_and_is_delivered(self):
        a, b = self.ends["a"], self.ends["b"]
        # a holds a route and sends directed. b never learned one, as after a lost reciprocal PATH.
        a.contacts.update(Contact(public_key=b._identity.get_public_key(), out_path_len=2, out_path=b"\xa1\xa2"))
        self.assertEqual(await self.send(a, b, "question", 1900000000), (1, False))
        self.assertEqual(await self.send(b, a, "answer", 1900000100), (1, True))
        self.assertEqual(a.inbox, ["answer"])
        self.assertEqual(self.route(b, a), (2, b"\xa2\xa1"))

    async def test_a_reply_over_a_stale_route_is_resent_as_a_flood_and_repairs_the_route(self):
        a, b = self.ends["a"], self.ends["b"]
        a.contacts.update(Contact(public_key=b._identity.get_public_key(), out_path_len=2, out_path=b"\xa1\xa2"))
        # b still believes a is a direct neighbour.
        b.contacts.update(Contact(public_key=a._identity.get_public_key(), out_path_len=0, out_path=b""))
        self.assertEqual(await self.send(b, a, "answer", 1900000100), (3, True))
        self.assertEqual(a.inbox, ["answer"])
        self.assertEqual(self.route(b, a), (2, b"\xa2\xa1"))


class VisitorBehindRepeaters(MultihopHarness):
    """Somebody the station has not approved, two repeaters away."""

    def setUp(self):
        super().setUp()
        self.handset = self.behind(self.visitor, *relay_ids(1, 2))
        self.station_to_phone = (2, b"\xa2\xa1")
        self.phone_to_station = (2, b"\xa1\xa2")

    def test_first_flooded_message_is_answered_and_the_station_keeps_the_route(self):
        self.set_routes(self.handset, station=UNKNOWN, phone=UNKNOWN)
        self.writes(self.handset, "HELP")
        self.waits(self.handset, 4)
        self.assertEqual(len(self.handset.inbox), 1, self.handset.inbox)
        self.assertIn("HELP", self.handset.inbox[0])
        self.assertEqual(self.station_route(self.handset), self.station_to_phone)
        self.assertEqual(self.handset.route(), self.phone_to_station)
        self.assertEqual(self.today()["acknowledged"], 1)

    def test_a_directed_message_is_answered_when_the_station_has_no_route(self):
        # The phone learned its route. The station did not: the reciprocal PATH was lost, or
        # the contact was added again from an advert. The phone gets its receipt, so it never
        # floods, and nothing the phone sends will ever teach the station a route.
        self.set_routes(self.handset, station=UNKNOWN, phone=self.phone_to_station)
        result, _ = self.writes(self.handset, "HELP")
        self.assertFalse(result.is_flood)
        self.assertIn(result.expected_ack, self.handset.receipts)
        self.waits(self.handset, 20)
        # The answer, and after its receipt the first line of a newcomer's welcome.
        self.assertIn("HELP", self.handset.inbox[0])
        # The handset's PATH return taught the station the way back, as it does a companion.
        self.assertEqual(self.station_route(self.handset), self.station_to_phone)
        self.assertGreaterEqual(self.today()["acknowledged"], 1)
        # The next reply is directed and needs no flood.
        before = len(self.station_sent)
        self.writes(self.handset, "MESH")
        self.waits(self.handset, 4)
        self.assertTrue(all(packet.is_route_direct() for packet in self.station_texts(before)))
        self.assertIn("MESH", " ".join(self.handset.inbox[2:]).upper() or self.handset.inbox[-1].upper())

    def test_a_stale_zero_hop_route_costs_one_flood_and_is_repaired(self):
        # The station last heard this handset as a neighbour. It has moved behind repeaters.
        self.set_routes(self.handset, station=(0, b""), phone=self.phone_to_station)
        self.writes(self.handset, "HELP")
        self.waits(self.handset, 40)
        self.assertEqual(len(self.handset.inbox), 1, self.handset.inbox)
        self.assertEqual(self.station_route(self.handset), self.station_to_phone)
        texts = self.station_texts()
        self.assertEqual([packet.is_route_flood() for packet in texts], [False, True])
        before = len(self.station_sent)
        self.writes(self.handset, "MESH")
        self.waits(self.handset, 4)
        (reply,) = self.station_texts(before)
        self.assertTrue(reply.is_route_direct())
        self.assertEqual(len(self.handset.inbox), 2)

    def test_a_dead_saved_route_costs_one_flood_and_is_repaired(self):
        # The saved route names a repeater that is no longer between the two.
        self.set_routes(self.handset, station=(2, b"\xa2\xee"), phone=self.phone_to_station)
        self.writes(self.handset, "HELP")
        self.waits(self.handset, 40)
        self.assertEqual(len(self.handset.inbox), 1, self.handset.inbox)
        self.assertEqual(self.station_route(self.handset), self.station_to_phone)

    def test_a_flooded_message_is_answered_along_the_route_its_path_exchange_taught(self):
        # The phone gave up on its route and flooded. Each of the station's saved routes is
        # wrong. The station's PATH return reaches the phone and the phone's PATH comes back
        # while the reply waits, so the station holds a route that worked a moment ago.
        self.settle_wait(True)
        for number, saved in enumerate(((0, b""), (2, b"\xa2\xee"))):
            with self.subTest(station=saved):
                self.set_routes(self.handset, station=saved, phone=UNKNOWN)
                inbox, lost = len(self.handset.inbox), len(self.handset.chain.lost)
                result, before = self.writes(self.handset, "HELP" if not number else "MESH", advance=700)
                self.assertTrue(result.is_flood)
                self.assertEqual(self.station_texts(before), [])       # not before the repeaters are done
                self.waits(self.handset, SETTLE_MIN + 3)
                (reply,) = self.station_texts(before)
                self.assertTrue(reply.is_route_direct())
                self.assertEqual(reply.get_path_hashes(), [b"\xa2", b"\xa1"])
                self.assertEqual(len(self.handset.inbox), inbox + 1, self.handset.inbox)
                self.assertEqual(self.handset.chain.lost[lost:], [])
                self.assertEqual(self.native.worker.floods, [])
                self.assertEqual(self.station_route(self.handset), self.station_to_phone)
                self.assertEqual(self.handset.route(), self.phone_to_station)
                # What follows the receipt goes along the same route and arrives: nothing is lost.
                self.waits(self.handset, 60)
                later = self.station_texts(before)[1:]
                self.assertTrue(all(packet.is_route_direct() for packet in later))
                self.assertEqual(len(self.handset.inbox), inbox + 1 + len(later))
                self.assertEqual(self.handset.chain.lost[lost:], [])
        self.assertNotIn("reply_floods", self.today())

    def loses_the_phones_path_packets(self, handset):
        """Nothing the phone sends as a PATH packet reaches the station: its receipt for a flood is one."""
        carry = handset.transmit

        async def transmit(packet, **kwargs):
            if packet.get_payload_type() == 8:
                handset.sent.append(packet)
                return True
            return await carry(packet, **kwargs)

        handset.bridge._packet_injector = transmit
        handset.bridge._protocol_response_handler.set_packet_injector(transmit)

    def test_a_flooded_message_is_answered_along_its_reversed_path_when_the_phones_path_is_lost(self):
        # December 14: the station heard no PATH from the handset at all. The reply goes back
        # through the relays that carried the DM, and the phone's receipt for a directed packet
        # is a plain ACK, which is not a PATH packet.
        self.settle_wait(True)
        self.loses_the_phones_path_packets(self.handset)
        self.set_routes(self.handset, station=(0, b""), phone=UNKNOWN)
        result, before = self.writes(self.handset, "HELP", advance=700)
        self.assertTrue(result.is_flood)
        self.waits(self.handset, SETTLE_MIN + 3)
        (reply,) = self.station_texts(before)
        self.assertTrue(reply.is_route_direct())
        self.assertEqual(reply.get_path_hashes(), [b"\xa2", b"\xa1"])
        self.assertEqual(len(self.handset.inbox), 1, self.handset.inbox)
        self.assertEqual(self.station_route(self.handset), (0, b""))      # nothing taught the station a route
        self.assertEqual(self.today()["acknowledged"], 1)
        self.assertEqual(self.native.worker.floods, [])
        self.assertNotIn("reply_floods", self.today())

    def test_a_flooded_message_is_answered_the_way_it_came_when_the_saved_relay_route_is_dead(self):
        # The saved route names a repeater that is gone, and the phone's PATH did not arrive
        # to replace it. The flood says that route failed, so the reply goes back through the
        # relays that carried the DM, and not along the route saved before it.
        self.settle_wait(True)
        self.loses_the_phones_path_packets(self.handset)
        self.set_routes(self.handset, station=(2, b"\xa2\xee"), phone=UNKNOWN)
        result, before = self.writes(self.handset, "HELP", advance=700)
        self.assertTrue(result.is_flood)
        self.waits(self.handset, SETTLE_MIN + 3)
        (reply,) = self.station_texts(before)
        self.assertTrue(reply.is_route_direct())
        self.assertEqual(reply.get_path_hashes(), [b"\xa2", b"\xa1"])
        self.assertEqual(len(self.handset.inbox), 1, self.handset.inbox)
        self.assertEqual(self.station_route(self.handset), (2, b"\xa2\xee"))    # the saved contact is not rewritten
        self.assertEqual(self.today()["acknowledged"], 1)
        self.assertEqual(self.native.worker.floods, [])
        self.assertNotIn("reply_floods", self.today())

    def test_a_flooded_message_is_answered_along_its_reversed_path_when_the_flood_limit_is_used_up(self):
        self.set_routes(self.handset, station=UNKNOWN, phone=UNKNOWN)
        # With the flood limits used up, a relayed DM is answered along its reversed path.
        self.use_up_floods(self.handset.key)
        result, before = self.writes(self.handset, "HELP")
        self.assertTrue(result.is_flood)
        self.waits(self.handset, 4)
        (reply,) = self.station_texts(before)
        self.assertTrue(reply.is_route_direct())
        self.assertEqual(len(self.handset.inbox), 1, self.handset.inbox)
        self.assertEqual(self.handset.chain.lost, [])
        self.assertEqual(len(self.native.worker.floods), FLOODS_PER_PEER)


class ApprovedHandsetBehindRepeaters(MultihopHarness):
    """The operator's own handset, away from the station."""

    def setUp(self):
        super().setUp()
        self.handset = self.behind(self.phone, *relay_ids(3))

    def test_help_over_a_stale_zero_hop_route_arrives_and_repairs_the_route(self):
        self.set_routes(self.handset, station=(0, b""), phone=(1, b"\xa3"))
        self.writes(self.handset, "HELP")
        self.waits(self.handset, 40)
        self.assertEqual(len(self.handset.inbox), 1, self.handset.inbox)
        self.assertEqual(self.station_route(self.handset), (1, b"\xa3"))
        self.assertEqual(self.responder.status()["acknowledged_24h"], 1)

    def test_flooded_help_over_a_stale_zero_hop_route_is_answered_along_the_route_its_path_exchange_taught(self):
        # The handset moved behind a repeater and its owner reset the path, so it floods.
        # The station still holds it as a neighbour. A reply with no relay would reach nobody.
        self.settle_wait(True)
        self.set_routes(self.handset, station=(0, b""), phone=UNKNOWN)
        result, before = self.writes(self.handset, "HELP")
        self.assertTrue(result.is_flood)
        self.assertEqual(self.station_texts(before), [])
        self.waits(self.handset, SETTLE_MIN + 3)
        (reply,) = self.station_texts(before)
        self.assertTrue(reply.is_route_direct())
        self.assertEqual(reply.get_path_hashes(), [b"\xa3"])
        self.assertEqual(len(self.handset.inbox), 1, self.handset.inbox)
        self.assertIn("HELP", self.handset.inbox[0])
        self.assertEqual(self.handset.chain.lost, [])
        self.assertEqual(self.station_route(self.handset), (1, b"\xa3"))
        self.assertEqual(self.handset.route(), (1, b"\xa3"))
        status = self.responder.status()
        self.assertEqual((status["attempts_24h"], status["acknowledged_24h"]), (1, 1))
        # No second transmission follows, no flood was spent, and the next message is answered directed.
        self.waits(self.handset, 30)
        self.assertEqual(len(self.station_texts(before)), 1)
        self.assertEqual(self.native.worker.floods, [])
        result, before = self.writes(self.handset, "MESH")
        self.assertFalse(result.is_flood)
        self.waits(self.handset, 4)
        (reply,) = self.station_texts(before)
        self.assertTrue(reply.is_route_direct())
        self.assertEqual(len(self.handset.inbox), 2)

    def test_help_without_any_route_arrives(self):
        self.set_routes(self.handset, station=UNKNOWN, phone=(1, b"\xa3"))
        self.writes(self.handset, "HELP")
        self.waits(self.handset, 20)
        self.assertEqual(len(self.handset.inbox), 1, self.handset.inbox)
        self.assertEqual(self.station_route(self.handset), (1, b"\xa3"))


def load_tests(loader, tests, pattern):
    suite = unittest.TestSuite()
    for case in (StockCompanions, VisitorBehindRepeaters, ApprovedHandsetBehindRepeaters):
        # The harness is a subclass of another suite's case. Run only what is written here.
        suite.addTests(case(name) for name in loader.getTestCaseNames(case) if name in vars(case))
    return suite


if __name__ == "__main__":
    unittest.main()
