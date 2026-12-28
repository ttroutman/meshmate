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
import math
import unittest
from importlib.util import find_spec
from unittest.mock import patch

if not find_spec("repeater") or not find_spec("repeater.directed_reply"):
    raise unittest.SkipTest("requires staged openHop radio packages")

from openhop_core.companion.models import Contact
from openhop_core.protocol import CryptoUtils, Identity, LocalIdentity, Packet, PathUtils
from openhop_core.protocol.constants import PAYLOAD_TYPE_ACK, PAYLOAD_TYPE_PATH
from repeater.companion.bridge import RepeaterCompanionBridge
from repeater.web.pilot_requests import (
    ACK_FLOOR, FLOODS_PER_PEER, GRANT_SECONDS, ROUTE_GRACE, SETTLE_MIN, WORKER_HOLD,
)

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

    def loses_the_stations_acks(self, handset):
        """No ACK packet from the station reaches the phone: its receipt for a directed message is one."""
        carry = handset.chain.carry

        def lossy(packet, toward_station):
            if not toward_station and packet.get_payload_type() == PAYLOAD_TYPE_ACK:
                return None
            return carry(packet, toward_station)

        handset.chain.carry = lossy

    def as_read(self, packet, handset):
        """(timestamp, attempt number, words) of a text from the station, as that handset's radio opens it."""
        secret = Identity(self.native.sender).calc_shared_secret(handset.bridge._identity.get_private_key())
        plain = CryptoUtils.mac_then_decrypt(secret[:16], secret, bytes(packet.payload[2:]))
        return int.from_bytes(plain[:4], "little"), plain[4] & 3, plain[5:].rstrip(b"\0").decode()

    def receipt_wait(self, flood, relays):
        """Seconds the receipt of that flooded reply is given to come back through so many relays.

        The station's rule (flood_wait_ms in pilot_requests.py), written out here as it is
        specified: half a second, and for every relay six times the reply's time on air and one
        second more, 45 seconds at most, and never less than the firmware itself waits for a
        flood. Neither the station nor the worker goes below ten seconds.
        """
        on_air = self.native.engine.airtime_mgr.calculate_airtime(len(flood.write_to()))
        firmware = 500 + 16 * on_air
        return max(ACK_FLOOR, int(max(firmware, min(45000, 500 + (6 * on_air + 1000) * relays))) / 1000)

    def watches(self, handset, before, sent, seconds, step=1):
        """Time passes. Each text the station transmits is added to `sent` with the moment it left."""
        # Read from the radio itself: what the worker sends at the end of its turn is carried
        # to the handset, and so into station_sent, only in the second after.
        start = before + self.delivered - len(self.station_sent)
        for _ in range(math.ceil(seconds / step)):
            self.waits(handset, step, step)
            texts = self.texts(start)
            sent += [(self.now, packet) for packet in texts[len(sent):]]

    def sent_twice_and_no_more(self, handset, before):
        """No receipt comes for the reply to the message just written. Its two transmissions, each with its moment.

        A reply goes out twice at most. The station's texts are watched second by second until
        the second one has left and its own receipt has had as long as the first one's, and
        then in longer steps until the request is over.
        """
        written, sent = self.now, []
        # The worker gives a reply up WORKER_HOLD seconds after its message: the second one is out by then.
        while len(sent) < 2 and self.now - written < WORKER_HOLD:
            self.watches(handset, before, sent, 1)
        self.assertEqual(len(sent), 2, sent)
        (first_at, first), (second_at, second) = sent
        stamp, attempt, words = self.as_read(first, handset)
        self.assertEqual(attempt, 0)
        # The same words under the same timestamp, numbered as the one retry of that message:
        # its receipt is another, so the station can tell which of the two arrived.
        self.assertTrue(second.is_route_flood())
        self.assertEqual(self.as_read(second, handset), (stamp, 1, words))
        self.assertGreaterEqual(second_at - first_at, ACK_FLOOR)
        self.watches(handset, before, sent, second_at - first_at + 3)
        self.watches(handset, before, sent, written + GRANT_SECONDS + 5 - self.now, step=5)
        self.assertEqual([moment for moment, _ in sent], [first_at, second_at])
        return sent

    def flooded_once_and_no_more(self, handset, before):
        """No receipt comes for the reply to the message just written, and it stays one flood. That flood.

        For a reply flooded to a radio that nothing says is far away. The station's texts are
        watched second by second until the flood has left and its receipt has had its time,
        which is when one more would be due, and then in longer steps until the request is over.
        """
        written, sent = self.now, []
        # The worker gives a reply up WORKER_HOLD seconds after its message: the flood is out by then.
        while not sent and self.now - written < WORKER_HOLD:
            self.watches(handset, before, sent, 1)
        self.assertEqual(len(sent), 1, sent)
        ((left, flood),) = sent
        self.assertTrue(flood.is_route_flood())
        self.assertEqual(self.as_read(flood, handset)[1], 0)
        self.watches(handset, before, sent, math.ceil(self.receipt_wait(flood, 0)) + 3)
        self.watches(handset, before, sent, written + GRANT_SECONDS + 5 - self.now, step=5)
        self.assertEqual([moment for moment, _ in sent], [left])
        return flood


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

    def test_a_reply_flooded_for_want_of_a_route_is_flooded_once_and_nothing_follows_when_no_receipt_comes(self):
        # The station holds no route to this handset, and the phone, which has its receipts and
        # sends directed packets, will never flood and so never teach it one. The reply is a
        # flood from the start. When the phone's PATH return for it is lost too, the station
        # cannot know that the reply arrived. It leaves the reply at that one flood, as it
        # always did: nothing says that this radio is far away, and only a reply flooded first
        # to a radio six or more repeaters away is flooded once more (HandsetsFarAway).
        self.loses_the_phones_path_packets(self.handset)
        self.set_routes(self.handset, station=UNKNOWN, phone=self.phone_to_station)
        result, before = self.writes(self.handset, "HELP")
        self.assertFalse(result.is_flood)
        self.assertIn(result.expected_ack, self.handset.receipts)
        flood = self.flooded_once_and_no_more(self.handset, before)
        self.assertEqual(self.handset.inbox, [self.as_read(flood, self.handset)[2]])
        self.assertEqual(self.station_route(self.handset), (UNKNOWN, b""))
        self.assertEqual(len(self.native.worker.floods), 1)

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


class HandsetsFarAway(MultihopHarness):
    """Six repeaters or more between a handset and the station.

    A directed packet arrives only when every repeater its path names passes it on, in order.
    A flood needs any one way through. From December 14 to 23 no directed reply that had six
    relays or more to cross was acknowledged, so a message that came by flood from that far
    is answered as it came: by a flood, and by one more when no receipt comes. That is still
    two transmissions at most, as for every reply. Only a flood that is a reply's first
    transmission, to a radio known to be that far away, is followed by another: every other
    flood goes out once, as it always did (VisitorBehindRepeaters).
    """

    def far(self, bridge, repeaters, *, receipts=True):
        """That handset behind so many repeaters, neither end holding a route to the other.

        The reply to a flooded message waits for the repeaters, as it does on the station.
        """
        self.settle_wait(True)
        handset = self.behind(bridge, *relay_ids(*range(1, repeaters + 1)))
        if not receipts:
            self.loses_the_phones_path_packets(handset)
        self.set_routes(handset, station=UNKNOWN, phone=UNKNOWN)
        return handset

    @staticmethod
    def way_back(handset):
        """The repeaters between the two, as a directed packet from the station has to name them."""
        return [relay[:1] for relay in reversed(handset.chain.repeaters)]

    def test_a_message_flooded_through_six_repeaters_is_answered_by_a_flood_and_no_directed_packet(self):
        handset = self.far(self.visitor, 6)
        back = self.way_back(handset)
        result, before = self.writes(handset, "HELP")
        self.assertTrue(result.is_flood)
        self.assertEqual(self.station_texts(before), [])       # not before the repeaters are done
        self.waits(handset, SETTLE_MIN + 3)
        (reply,) = self.station_texts(before)
        self.assertTrue(reply.is_route_flood())
        self.assertEqual(self.as_read(reply, handset)[1], 0)
        self.assertEqual(len(handset.inbox), 1, handset.inbox)
        self.assertIn("HELP", handset.inbox[0])
        # The handset's receipt ends the reply: there is no second flood when its time comes.
        # What follows are the pages of a newcomer's welcome. Pages are never flooded: they go
        # along the route that the handset's PATH taught the station, six repeaters long.
        self.waits(handset, math.ceil(self.receipt_wait(reply, 6)) + 15)
        self.assertEqual(self.station_route(handset), (6, b"".join(back)))
        later = self.station_texts(before)[1:]
        self.assertTrue(later)
        for page in later:
            self.assertTrue(page.is_route_direct())
            self.assertEqual(page.get_path_hashes(), back)
        self.assertEqual(len(handset.inbox), 1 + len(later), handset.inbox)
        self.assertEqual(handset.chain.lost, [])
        self.assertEqual(len(self.native.worker.floods), 1)

    def test_a_far_reply_is_flooded_once_more_when_no_receipt_comes_and_nothing_follows_that(self):
        # Both floods arrive here. What does not get back through six repeaters is the
        # handset's receipt, so the station cannot know, and says the same words once more.
        handset = self.far(self.visitor, 6, receipts=False)
        result, before = self.writes(handset, "HELP")
        self.assertTrue(result.is_flood)
        written = self.now
        (first_at, first), (second_at, second) = self.sent_twice_and_no_more(handset, before)
        self.assertTrue(first.is_route_flood())
        self.assertGreaterEqual(first_at - written, SETTLE_MIN)        # not before the repeaters are done
        # The second flood is not sent while the first one's receipt may still be on its way,
        # and that is longer the more repeaters there are between: here longer than the ten
        # seconds a receipt is given at least.
        self.assertGreater(self.receipt_wait(first, 6), ACK_FLOOR)
        self.assertGreaterEqual(second_at - first_at, self.receipt_wait(first, 6))
        self.assertEqual(handset.inbox, [self.as_read(first, handset)[2]] * 2)
        # Not one directed packet was tried on the way, and nothing taught the station a route.
        self.assertEqual(handset.chain.lost, [])
        self.assertEqual(self.station_route(handset), (UNKNOWN, b""))
        self.assertEqual(len(self.native.worker.floods), 2)

    def test_a_message_flooded_through_five_repeaters_is_still_answered_by_a_directed_packet(self):
        # Along the route the handset's own PATH taught while the reply waited.
        handset = self.far(self.visitor, 5)
        back = self.way_back(handset)
        result, before = self.writes(handset, "HELP")
        self.assertTrue(result.is_flood)
        self.waits(handset, SETTLE_MIN + 3)
        (reply,) = self.station_texts(before)
        self.assertTrue(reply.is_route_direct())
        self.assertEqual(reply.get_path_hashes(), back)
        self.assertEqual(self.station_route(handset), (5, b"".join(back)))
        self.assertEqual(len(handset.inbox), 1, handset.inbox)
        self.assertEqual(handset.chain.lost, [])
        self.assertEqual(self.native.worker.floods, [])

    def test_a_message_flooded_through_five_repeaters_is_answered_the_way_it_came_when_no_path_is_heard(self):
        # No PATH from the handset is heard, so all the station has is the relays that carried
        # the message. Five of them are not too many for a directed packet.
        handset = self.far(self.visitor, 5, receipts=False)
        result, before = self.writes(handset, "HELP")
        self.assertTrue(result.is_flood)
        self.waits(handset, SETTLE_MIN + 3)
        (reply,) = self.station_texts(before)
        self.assertTrue(reply.is_route_direct())
        self.assertEqual(reply.get_path_hashes(), self.way_back(handset))
        self.assertEqual(self.station_route(handset), (UNKNOWN, b""))
        self.assertEqual(len(handset.inbox), 1, handset.inbox)
        self.assertEqual(handset.chain.lost, [])
        self.assertEqual(self.native.worker.floods, [])

    def test_the_operators_handset_eight_repeaters_away_gets_one_flood_when_its_receipt_comes_back(self):
        handset = self.far(self.phone, 8)
        back = self.way_back(handset)
        result, before = self.writes(handset, "HELP")
        self.assertTrue(result.is_flood)
        self.waits(handset, SETTLE_MIN + 3)
        (reply,) = self.station_texts(before)
        self.assertTrue(reply.is_route_flood())
        self.assertEqual(len(handset.inbox), 1, handset.inbox)
        self.assertIn("HELP", handset.inbox[0])
        # The receipt withdrew the second flood at both ends: its time comes and nothing is sent.
        self.waits(handset, math.ceil(self.receipt_wait(reply, 8)) + 3)
        status = self.responder.status()
        self.assertEqual((status["attempts_24h"], status["acknowledged_24h"]), (1, 1))
        self.assertEqual(len(self.station_texts(before)), 1)
        self.assertEqual(len(self.native.worker.floods), 1)
        self.assertEqual(handset.chain.lost, [])
        # Both ends hold the route now. The handset's next message is a directed packet, and a
        # message that came that way is answered that way, however many repeaters are between.
        self.assertEqual(self.station_route(handset), (8, b"".join(back)))
        result, before = self.writes(handset, "MESH")
        self.assertFalse(result.is_flood)
        self.waits(handset, 4)
        (reply,) = self.station_texts(before)
        self.assertTrue(reply.is_route_direct())
        self.assertEqual(reply.get_path_hashes(), back)
        self.assertEqual(len(handset.inbox), 2, handset.inbox)
        self.assertEqual(len(self.native.worker.floods), 1)

    def test_a_far_reply_lost_at_the_first_hop_is_sent_again_and_read_once(self):
        # Fourteen repeaters. The one next to the station misses the reply, as it does when it is sending
        # itself at that moment, and the packet ends there. The station hears no copy and sends the same
        # packet again (first_hop.py). This harness has that switched off.
        hop, missed = self.native.engine.first_hop, []
        del hop.after_send
        self.enterContext(patch.multiple("repeater.first_hop", SILENCE=0.01, LISTEN=(0.1, 0.1)))
        handset = self.far(self.phone, 14)
        carry, receive = handset.chain.carry, self.native.daemon.dispatcher._process_received_packet

        def next_to_the_station(packet, toward_station):
            if toward_station or not packet.is_route_flood():
                return carry(packet, toward_station)
            if packet.get_payload_type() == 2 and not missed:
                missed.append(packet)
                return None
            copy, size = Packet(), packet.get_path_hash_size()
            copy.read_from(packet.write_to())
            copy.set_path(handset.chain.repeaters[-1][:size], PathUtils.encode_path_len(size, 1))
            asyncio.ensure_future(receive(copy.write_to(), -90, 5.0))
            return carry(packet, toward_station)

        handset.chain.carry = next_to_the_station
        result, before = self.writes(handset, "HELP")
        self.assertTrue(result.is_flood)
        self.waits(handset, SETTLE_MIN + 3)
        lost, reply = self.station_texts(before)
        self.assertEqual(missed, [lost])
        self.assertTrue(reply.is_route_flood())
        self.assertEqual(reply.write_to(), lost.write_to())
        self.assertEqual(handset.inbox, [self.as_read(reply, handset)[2]])
        self.assertIn("HELP", handset.inbox[0])
        # For the bot that was one reply, and its receipt came. Nothing follows, here or there.
        self.waits(handset, math.ceil(self.receipt_wait(reply, 14)) + 8, step=5)
        status = self.responder.status()
        self.assertEqual((status["attempts_24h"], status["acknowledged_24h"]), (1, 1))
        self.assertEqual((len(self.station_texts(before)), len(self.native.worker.floods)), (2, 1))
        self.assertEqual((len(handset.inbox), hop.unheard, hop.tasks), (1, {}, set()))

    def test_the_operators_flooded_retry_from_far_away_is_answered_by_the_flood_that_stood_by_for_want_of_a_route(self):
        handset = self.far(self.phone, 8)
        self.loses_the_stations_acks(handset)
        # The phone holds a route, eight repeaters long, and sends a directed packet. The station
        # holds none: the reply is refused, and its flood stands by for the PATH exchange.
        way = b"".join(relay[:1] for relay in handset.chain.repeaters)
        self.set_routes(handset, station=UNKNOWN, phone=(8, way))
        result, before = self.writes(handset, "HELP")
        stamp, sent = self.now, []
        self.assertFalse(result.is_flood)
        self.watches(handset, before, sent, 4)
        # The station's reply opportunities for that message. It keeps the operator's plain
        # commands and link tests in two tables.
        (grants,) = [table for table in (self.sub.grants, self.sub.bot_dm_grants) if table.recovery is not None]
        recovery = grants.recovery
        self.assertIn(recovery.fallback, grants.entries)
        self.assertFalse(recovery.mirror)
        # Then the board is under load for some seconds, and the worker asks the station for
        # nothing (mesh_edge/live_openhop.py). The flood could have been taken by now.
        with patch("mesh_edge.live_openhop._resources_ok", return_value=False):
            self.watches(handset, before, sent, 5)
        self.assertGreater(self.now - stamp, ROUTE_GRACE)
        self.assertEqual(sent, [])
        # The phone has heard no receipt. It forgets its route and floods the message again.
        self.assertNotIn(result.expected_ack, handset.receipts)
        handset.bridge.reset_path(self.native.sender)
        again = self.run_async(handset.bridge.send_text_message(
            self.native.sender, "HELP", attempt=1, wait_for_ack=False, timestamp=stamp))
        self.assertTrue(again.is_flood)
        retried = self.now
        self.settle([handset])
        self.pump()
        self.session.drain()
        self.assertIs(grants.recovery, recovery)                 # the same request: nothing new was opened
        # Eight repeaters: the reply to that is flooded, and the flood on offer is the one. Before,
        # the station refused the reply for the flood, and the flood for the way back the retry
        # had shown, each time the worker asked, until the worker gave the reply up.
        self.watches(handset, before, sent, SETTLE_MIN + 3)
        self.assertEqual(len(sent), 1, sent)
        ((moment, reply),) = sent
        self.assertTrue(reply.is_route_flood())
        self.assertEqual(self.as_read(reply, handset)[1], 0)
        self.assertGreaterEqual(moment - retried, SETTLE_MIN)    # not before the repeaters are done
        self.assertEqual(len(handset.inbox), 1, handset.inbox)
        self.assertIn("HELP", handset.inbox[0])
        self.assertEqual(handset.chain.lost, [])
        self.assertEqual(len(self.native.worker.floods), 1)


def load_tests(loader, tests, pattern):
    suite = unittest.TestSuite()
    for case in (StockCompanions, VisitorBehindRepeaters, ApprovedHandsetBehindRepeaters, HandsetsFarAway):
        # The harness is a subclass of another suite's case. Run only what is written here.
        suite.addTests(case(name) for name in loader.getTestCaseNames(case) if name in vars(case))
    return suite


if __name__ == "__main__":
    unittest.main()
