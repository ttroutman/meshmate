"""RF-silent integration checks against the patched, staged openHop packages."""

import asyncio
import hmac
import time
from contextlib import contextmanager
from functools import partial
from importlib.util import find_spec
from types import SimpleNamespace
import unittest
from unittest.mock import patch

if __name__ != "__main__" and (
        not find_spec("repeater") or not find_spec("repeater.directed_reply")):
    raise unittest.SkipTest("requires staged openHop repeater with directed-reply patch")

from openhop_core.companion.models import Contact
from openhop_core.companion.timing import calc_direct_timeout_ms_for_hops, calc_flood_timeout_ms
from openhop_core.node.dispatcher import Dispatcher
from openhop_core.protocol import CryptoUtils, Identity, LocalIdentity, Packet, PacketBuilder
from openhop_core.protocol.constants import (
    PAYLOAD_TYPE_TXT_MSG, ROUTE_TYPE_DIRECT, ROUTE_TYPE_FLOOD, ROUTE_TYPE_TRANSPORT_FLOOD,
)

from repeater.companion.bridge import RepeaterCompanionBridge
from repeater.directed_reply import BUSY, FOLLOW_UP_SHARE, VISITOR_REPLY_SHARE, DirectedReplies
from repeater.web import pilot_events
from repeater.web.pilot_requests import (
    ACK_FLOOR, ESCALATE_SECONDS, FAR_RELAYS, FLOOD_HOP_MS, FLOOD_WAIT_MAX_MS, FLOOD_WINDOW, FLOODS_ALL,
    FLOODS_PER_PEER, GRANT_SECONDS, HOLD_SECONDS, MIRROR_PATIENCE, REPATH_REPLY, RETRY_PATIENCE, ROUTE_GRACE,
    RequestGrants, SETTLE_MAX, SETTLE_MIN, SETTLE_QUIET, WORKER_HOLD, flood_fallback_id, flood_retry_id,
)


def settled(grants, request_id, observation=None, *, clock=time, **fields):
    """Offer the reply to a flooded DM whose repeaters have finished with it (pilot_requests.SETTLE_MAX)."""
    return grants.offer(request_id, observation, observed_at=clock.monotonic() - SETTLE_MAX, **fields)
from repeater.engine import RepeaterHandler
from repeater.identity_manager import IdentityManager
from repeater.packet_router import PacketRouter


class MemoryRadio:
    def __init__(self):
        self.wires = []
        self.reply = {}
        self._initialized = True
        self._tx_lock = asyncio.Lock()
        self.spreading_factor, self.bandwidth, self.coding_rate, self.preamble_length = (
            7, 125000, 5, 8)

    async def send(self, data):
        self.wires.append(data)
        return self.reply

    def set_rx_callback(self, callback):
        pass


class DirectedTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.radio = MemoryRadio()
        dispatcher = Dispatcher(self.radio)
        self.config = {"radio": {"spreading_factor": 7, "bandwidth": 125000,
                                 "coding_rate": 5, "preamble_length": 8},
                       "delays": {"direct_tx_delay_factor": 0}}
        with patch.object(RepeaterHandler, "_start_background_tasks"), patch(
                "repeater.engine.StorageCollector", return_value=None):
            self.engine = RepeaterHandler(self.config, dispatcher, 9)
        # These tests count packets, and here no neighbour repeats a flood. test_first_hop.py takes this away again.
        self.engine.first_hop.after_send = lambda *_: None
        self.daemon = SimpleNamespace(repeater_handler=self.engine, dispatcher=dispatcher,
                                      config=self.config, local_hash=9, text_helper=None, identity_manager=IdentityManager(self.config),
                                      _stop_requested=False, _shutdown_started=False)
        self.daemon.router = PacketRouter(self.daemon)
        identity = LocalIdentity(bytes(range(32)))
        self.sender = identity.get_public_key()
        self.peer = LocalIdentity(bytes(range(32, 64))).get_public_key()
        self.bridge = RepeaterCompanionBridge(
            identity, partial(self.daemon.router.inject_packet, origin_hash=f"0x{self.sender[0]:02x}"))
        self.daemon.companion_bridges = {self.sender[0]: self.bridge}
        self.daemon.identity_manager.register_identity("console", identity, {}, "companion")
        await self.daemon.router.start()
        self.addAsyncCleanup(self.daemon.router.stop)
        self.dispatcher_task = asyncio.create_task(dispatcher.run_forever())
        await asyncio.sleep(0)
        self.addAsyncCleanup(dispatcher.stop)
        self.assertFalse(self.bridge.is_running)
        self.bridge.contacts.add(Contact(public_key=self.peer, out_path_len=0))
        self.worker = DirectedReplies()

    def subscription(self):
        if not hasattr(self, "sub"):
            self.sub = pilot_events.Subscription(self.bridge, self.peer.hex(), self.sender.hex(), lambda: True)
            self.enterContext(patch.dict(pilot_events._sessions, {(id(self.bridge), self.peer.hex()): self.sub}))
            self.bridge.add_push_callback("send_confirmed", self.sub.on_ack)
            self.addCleanup(self.bridge.remove_push_callback, "send_confirmed", self.sub.on_ack)
        return self.sub

    async def request(self, operation, *, request_bound=False, **kwargs):
        self.subscription()
        body = dict(operation=operation, timestamp=1900000000, text="help reply", companion_name="console")
        body.update(kwargs)
        return await self.worker.process(self.daemon, self.bridge, body, self.sender, self.peer, request_bound=request_bound)

    async def settled(self):
        """The repeater has finished with the last transmission: nothing queued or in flight."""
        router = self.daemon.router
        for _ in range(600):
            if (router.queue.empty() and not router._in_flight and not router._inject_lock.locked()
                    and not self.engine._tx_lock.locked()):
                return
            await asyncio.sleep(0.005)
        self.fail("the router did not finish the last transmission")

    def set_route(self, length, path):
        self.bridge.contacts.update(Contact(public_key=self.peer, out_path_len=length, out_path=path))

    def repath_request(self, saved=None):
        """saved: the contact's saved route when the REPATH arrived, where a test needs it."""
        request_id, grants = "a3"*32, RequestGrants()
        self.assertTrue(grants.offer(request_id, repath=True, saved=saved, observation=dict(
            route="relayed", hops=2, path_hashes=["1234", "5678"])))
        self.enterContext(patch("repeater.web.pilot_events.request_grants", return_value=grants))
        self.engine.tx_delay_factor = 0
        return grants, dict(request_id=request_id, request_bound=True, linktest=True, text=REPATH_REPLY)

    async def test_repath_without_stored_route_sends_one_encrypted_handset_dm(self):
        grants, args = self.repath_request()
        self.set_route(-1, b"")
        q = await self.request("quote", **args)
        self.assertTrue(q["is_flood"] and q["repath"], q)
        self.assertEqual(q["route_hops"], 0)
        self.assertFalse(self.radio.wires)
        sent = await self.request("send", quote_token=q["quote_token"], **args)
        self.assertTrue(sent["sent"] and sent["is_flood"] and sent["repath"], sent)
        self.assertIn(q["expected_ack"], self.bridge._pending_ack_crcs)
        # Nothing follows a route check's reply, and its table waits for no receipt (awaiting).
        self.assertIsNone(grants.recovery)
        self.assertFalse(grants.unsettled(args["request_id"]))
        self.assertFalse((await self.request("send", quote_token=q["quote_token"], **args))["sent"])
        self.assertNotIn("quote_token", await self.request("quote", **args))
        self.assertFalse(grants.offer("a4"*32, repath=True))
        self.assertEqual(len(self.radio.wires), 1)
        wire = self.radio.wires[0]
        self.assertEqual(len(wire), q["encoded_bytes"])
        packet = Packet()
        packet.read_from(wire)
        self.assertEqual(packet.get_route_type(), ROUTE_TYPE_FLOOD)
        self.assertEqual(packet.get_payload_type(), PAYLOAD_TYPE_TXT_MSG)
        self.assertEqual(packet.get_path_hash_count(), 0)
        self.assertEqual(packet.payload[:2], self.peer[:1] + self.sender[:1])
        handset = LocalIdentity(bytes(range(32, 64)))
        secret = Identity(self.sender).calc_shared_secret(handset.get_private_key())
        plain = CryptoUtils.mac_then_decrypt(secret[:16], secret, bytes(packet.payload[2:]))
        self.assertEqual(plain[4:], b"\0Route check. Send PING.".ljust(len(plain)-4, b"\0"))

    async def test_repath_preserves_companion_region_and_stored_route(self):
        _, args = self.repath_request()
        self.set_route(0x42, b"\x12\x34\x56\x78")
        self.bridge.set_flood_region("#test")
        q = await self.request("quote", **args)
        sent = await self.request("send", quote_token=q["quote_token"], **args)
        self.assertTrue(sent["sent"], sent)
        self.assertEqual(len(self.radio.wires[0]), q["encoded_bytes"])
        packet = Packet()
        packet.read_from(self.radio.wires[0])
        self.assertEqual(packet.get_route_type(), ROUTE_TYPE_TRANSPORT_FLOOD)
        self.assertEqual(packet.get_path_hash_count(), 0)
        self.assertEqual(self.bridge.contacts.get_by_key(self.peer).out_path, b"\x12\x34\x56\x78")

    async def test_repath_only_in_operator_scope_and_only_exact_text(self):
        grants, args = self.repath_request()
        with patch("repeater.web.pilot_events.visitor_grants", return_value=grants):
            for changes in (dict(visitor=True), dict(linktest=False), dict(text=REPATH_REPLY+" ")):
                self.assertNotIn("quote_token", await self.request("quote", **(args | changes)))
        with patch.object(self.engine, "repath_single_attempt", False):
            self.assertNotIn("quote_token", await self.request("quote", **args))
        q = await self.request("quote", **args)
        altered = await self.request("send", quote_token=q["quote_token"], **(args | dict(text="other")))
        self.assertFalse(altered["sent"])
        self.assertFalse(self.radio.wires)

    async def test_repath_text_or_worker_flag_never_promotes_normal_grant(self):
        grants, args = self.repath_request()
        args.update(request_id="a5"*32, repath=True)
        self.assertTrue(grants.offer(args["request_id"]))
        q = await self.request("quote", **args)
        self.assertFalse(q["is_flood"])
        self.assertNotIn("repath", q)
        sent = await self.request("send", quote_token=q["quote_token"], **args)
        self.assertTrue(sent["sent"], sent)
        self.assertFalse(sent["is_flood"])
        self.assertNotIn("repath", sent)
        packet = Packet()
        packet.read_from(self.radio.wires[0])
        self.assertEqual(packet.get_route_type(), ROUTE_TYPE_DIRECT)

    async def test_repath_revalidates_busy_airtime_and_contact_before_tx(self):
        grants, args = self.repath_request()
        self.set_route(-1, b"")
        async with self.engine._tx_lock:
            self.assertIn("busy", (await self.request("quote", **args))["reason"])
        q = await self.request("quote", **args)
        self.engine.airtime_mgr.record_tx(50)
        declined = await self.request("send", quote_token=q["quote_token"], **args)
        self.assertEqual(declined["reason"], "local airtime changed")
        q = await self.request("quote", **args)
        schedule = self.engine.schedule_retransmit

        async def learn_route(*pos, **kwargs):
            self.set_route(0, b"")
            return await schedule(*pos, **kwargs)

        with patch.object(self.engine, "schedule_retransmit", learn_route):
            declined = await self.request("send", quote_token=q["quote_token"], **args)
        self.assertTrue(declined.get("untransmitted"), declined)
        self.assertIsNotNone(grants.available(args["request_id"]))
        self.assertNotIn(q["expected_ack"], self.bridge._pending_ack_crcs)
        self.assertFalse(self.radio.wires)

    async def test_repath_driver_failure_keeps_single_attempt_and_cooldown(self):
        grants, args = self.repath_request()
        self.radio.reply = None
        q = await self.request("quote", **args)
        self.assertFalse((await self.request("send", quote_token=q["quote_token"], **args))["sent"])
        self.assertTrue(grants.claimed(args["request_id"]))
        self.assertFalse(grants.offer("a6"*32, repath=True))
        self.assertEqual(len(self.radio.wires), 1)

    def ping_request(self, observation=None, *, waited=True, saved=None, **borrowed):
        request_id, grants = "e1" * 32, RequestGrants()
        if waited:
            self.assertTrue(settled(grants, request_id, observation, saved=saved, **borrowed))
        else:
            self.assertTrue(grants.offer(request_id, observation, saved=saved, **borrowed))
        self.enterContext(patch("repeater.web.pilot_events.request_grants", return_value=grants))
        self.engine.tx_delay_factor = 0
        direct = dict(request_bound=True, linktest=True, request_id=request_id, text="Pong, relayed.")
        # The flood carries the reply's own words and timestamp under the derived request id.
        fallback = dict(direct, request_id=flood_fallback_id(request_id))
        return grants, direct, fallback

    def use_up_floods(self, *keys, age=0):
        """Each key (the approved handset's when none is named) has drawn its floods for these ten minutes.

        A DM that arrived by flood is answered by flood only while the limits have room. With
        them used up, the station answers with a directed packet, along the saved route or
        the DM's reversed relay path, which is what the tests that call this are about.
        """
        # By the station's own clock, which some tests move.
        from repeater import directed_reply
        at = directed_reply.time.monotonic() - age
        self.worker.floods += [(at, key) for key in keys or (self.peer,) for _ in range(FLOODS_PER_PEER)]
        for key in keys or (self.peer,):
            self.assertFalse(self.worker.flood_room(key))

    @contextmanager
    def at(self, moment):
        """The station's clocks stand at one moment, as after waiting for it."""
        with patch("repeater.web.pilot_requests.time") as clock, patch("repeater.directed_reply.time", clock):
            clock.monotonic.return_value = moment
            clock.time.side_effect = time.time
            yield

    async def test_flood_fallback_requires_real_unknown_route_and_route_grace_and_yields_to_new_path(self):
        grants, direct, fallback = self.ping_request()
        self.set_route(255, b"")
        self.assertNotIn("quote_token", await self.request("quote", **fallback))
        self.assertEqual((await self.request("quote", **direct))["reason"], "unknown route")
        # The PATH exchange has its time first, counted from the message's arrival.
        self.assertEqual((await self.request("quote", **fallback))["reason"], "receipt pending")
        self.assertIsNone(grants.available(fallback["request_id"]))
        arrived = grants.entries[direct["request_id"]].deadline - GRANT_SECONDS
        self.assertEqual(grants.recovery.ready, arrived + ROUTE_GRACE)
        with self.at(grants.recovery.ready - 0.01):
            self.assertEqual((await self.request("quote", **fallback))["reason"], "receipt pending")
        with self.at(grants.recovery.ready):
            self.assertEqual(grants.available(direct["request_id"]), grants.available(fallback["request_id"]))
            self.set_route(1, b"A")
            self.assertEqual((await self.request("quote", **fallback))["reason"], "direct route available")
            quote = await self.request("quote", **direct)
            self.assertFalse(quote["is_flood"])
            self.assertNotIn("quote_token", await self.request("quote", **fallback))
        self.assertFalse(self.radio.wires)

    async def test_visitor_flood_fallback_spends_one_opportunity_and_counts_in_both_rolling_limits(self):
        (a, b), table, _ = self.visitors(64, 128)
        grants, direct, fallback = self.ping_request()
        self.set_route(-1, b"")
        self.assertEqual((await self.request("quote", **direct))["reason"], "unknown route")
        rid = "cb" * 32
        self.assertTrue(table[a.hex()].offer(rid))
        self.bridge.contacts.update(Contact(public_key=a, out_path_len=-1))
        args = dict(request_id=flood_fallback_id(rid))
        self.assertEqual((await self.visitor_request("quote", a, request_id=rid))["reason"], "unknown route")
        self.assertEqual((await self.visitor_request("quote", a, **args))["reason"], "receipt pending")
        moment = max(grants.recovery.ready, table[a.hex()].recovery.ready)
        with self.at(moment):
            self.assertNotIn("quote_token", await self.visitor_request("quote", b, **args))
            q = await self.visitor_request("quote", a, **args)
            self.assertTrue(q["is_flood"] and q["flood_fallback"])
            self.assertNotIn("repath", q)
            self.assertIsNone(table[a.hex()].available(rid))
            result = await self.visitor_request("send", a, **args, quote_token=q["quote_token"])
            self.assertTrue(result["sent"] and result["flood_fallback"], result)
            await self.settled()
            self.assertNotIn("quote_token", await self.visitor_request("quote", a, **args))
            self.assertEqual(self.worker.floods, [(moment, a)])
            # FLOODS_PER_PEER floods to one key in ten minutes, FLOODS_ALL to everyone. An older one counts no more.
            others = [a] * (FLOODS_ALL - FLOODS_PER_PEER)
            for floods, room in (([a] * (FLOODS_ALL - 1), True), ([a] * FLOODS_ALL, False),
                                 (others + [self.peer] * (FLOODS_PER_PEER - 1), True),
                                 ([self.peer] * FLOODS_PER_PEER, False)):
                self.worker.floods = [(moment, key) for key in floods]
                self.assertEqual(self.worker.flood_room(self.peer), room, floods)
            self.assertEqual((await self.request("quote", **fallback))["reason"], "flood fallback unavailable")
            self.worker.floods = [(moment - FLOOD_WINDOW, self.peer)] * FLOODS_ALL
            self.assertIn("quote_token", await self.request("quote", **fallback))
        self.assertEqual(len(self.radio.wires), 1)

    # ------------------------------------------------------------------ the reply to a flooded DM

    def packets(self):
        packets = []
        for wire in self.radio.wires:
            packet = Packet()
            packet.read_from(wire)
            packets.append(packet)
        return packets

    async def waits_for_the_flood_to_settle(self, grants, direct, fallback):
        """Until the repeaters are done with the DM, nothing is quoted or spent. Returns when it may be."""
        source = direct["request_id"]
        heard = grants.entries[source].route.first
        with patch.object(PacketBuilder, "create_text_message", side_effect=AssertionError):
            for moment in (heard, heard + SETTLE_MIN - 0.01):
                with self.at(moment):
                    self.assertEqual(await self.request("quote", **direct), {"sent": False, "reason": BUSY})
                    self.assertNotIn("quote_token", await self.request("quote", **fallback))
        self.assertFalse(grants.recovery.mirror)
        self.assertNotIn(fallback["request_id"], grants.entries)
        self.assertIsNotNone(grants.available(source))
        self.assertFalse(self.radio.wires or self.worker.floods)
        return heard + SETTLE_MIN

    async def flooded_dm_is_answered_by_one_flood(self, observation, timestamp=1900000000, saved=None, far=False):
        grants, direct, fallback = self.ping_request(observation, waited=False, saved=saved)
        direct["timestamp"] = fallback["timestamp"] = timestamp
        source = direct["request_id"]
        self.assertTrue(grants.mirrors_flood(source))
        ready = await self.waits_for_the_flood_to_settle(grants, direct, fallback)
        with self.at(ready):
            # No directed packet is built for it.
            with patch.object(PacketBuilder, "create_text_message", side_effect=AssertionError):
                self.assertEqual(await self.request("quote", **direct), {"sent": False, "reason": "unknown route"})
            self.assertTrue(grants.recovery.mirror)
            self.assertEqual(grants.recovery.ready, ready)
            self.assertIsNotNone(grants.available(source))
            # The flood may be taken at once: the wait is over.
            quote = await self.request("quote", **fallback)
            self.assertNotEqual(quote.get("reason"), "direct route available")
            self.assertTrue(quote["is_flood"] and quote["flood_fallback"], quote)
            self.assertEqual(quote["route_hops"], 0)
            # The flood is this message's one reply: the directed one is taken with it.
            self.assertTrue(grants.claimed(source))
            self.assertNotIn("quote_token", await self.request("quote", **direct))
            sent = await self.request("send", quote_token=quote["quote_token"], **fallback)
            self.assertTrue(sent["sent"] and sent["is_flood"] and sent["flood_fallback"], sent)
            await self.settled()
            self.assertEqual(self.worker.floods, [(ready, self.peer)])
            # Exactly one: neither id can be quoted or sent again.
            self.assertFalse((await self.request("send", quote_token=quote["quote_token"], **fallback))["sent"])
            for args in (direct, fallback):
                self.assertNotIn("quote_token", await self.request("quote", **args))
            again = dict(direct, request_id=flood_retry_id(source))
            if far:
                # Six relays or more away. The station tells the worker that the same words may
                # go out once more, and has them ready for when no receipt has come (the
                # far-radio tests below).
                self.assertIs(quote.get("flood_again"), True)
                self.assertEqual(await self.request("quote", **again), {"sent": False, "reason": "receipt pending"})
                self.assertEqual(grants.recovery.retry_ready, ready + max(ACK_FLOOR, quote["timeout_ms"] / 1000))
            else:
                # Nothing says that this radio is that far away. The station does not tell the
                # worker that another flood may follow, and has none to give.
                self.assertNotIn("flood_again", quote)
                self.assertNotIn("flood_again", sent)
                self.assertEqual(await self.request("quote", **again),
                                 {"sent": False, "reason": "authenticated command consumed or expired"})
        (packet,) = self.packets()
        self.assertEqual((packet.get_route_type(), packet.get_payload_type()), (ROUTE_TYPE_FLOOD, PAYLOAD_TYPE_TXT_MSG))
        self.assertEqual(packet.get_path_hash_count(), 0)
        self.assertEqual(bytes(packet.payload[:2]), self.peer[:1] + self.sender[:1])
        return grants

    async def flooded_dm_is_answered_directed_and_then_by_one_flood(self, grants, direct, fallback, hashes):
        """One directed packet along hashes once the flood has settled. One flood if no receipt comes."""
        source = direct["request_id"]
        ready = await self.waits_for_the_flood_to_settle(grants, direct, fallback)
        with self.at(ready):
            quote = await self.request("quote", **direct)
            self.assertEqual((quote["is_flood"], quote["route_hops"]), (False, len(hashes)), quote)
            self.assertFalse(grants.recovery.mirror)
            self.assertNotIn(fallback["request_id"], grants.entries)
            self.assertTrue((await self.request("send", quote_token=quote["quote_token"], **direct))["sent"])
            await self.settled()
            (packet,) = self.packets()
            self.assertEqual((packet.get_route_type(), packet.get_path_hashes()), (ROUTE_TYPE_DIRECT, hashes))
            self.assertFalse(self.worker.floods)
            # The same words stand by as one flood, for the receipt wait that a directed reply gets.
            self.assertEqual((await self.request("quote", **fallback))["reason"], "receipt pending")
            self.assertEqual(grants.recovery.ready, ready + max(ACK_FLOOR, quote["timeout_ms"] / 1000))
        with self.at(grants.recovery.ready):
            resend = await self.request("quote", **fallback)
            self.assertTrue(resend["is_flood"] and resend["flood_fallback"], resend)
            self.assertTrue((await self.request("send", quote_token=resend["quote_token"], **fallback))["sent"])
            await self.settled()
            self.assertEqual(self.worker.floods, [(grants.recovery.ready, self.peer)])
        direct_packet, flood = self.packets()
        self.assertEqual((flood.get_route_type(), flood.get_path_hash_count()), (ROUTE_TYPE_FLOOD, 0))
        return quote

    async def test_flooded_dm_heard_weakly_with_no_relay_is_answered_by_one_flood(self):
        # Saved as a neighbour, heard with no relay between, and not clearly: nothing says a
        # directed packet would arrive.
        self.assertEqual(self.bridge.contacts.get_by_key(self.peer).out_path_len, 0)
        for number, observation in enumerate((dict(route="direct", hops=0),
                                              dict(route="direct", hops=0, snr_db=0.0, rssi_dbm=-102))):
            with self.subTest(observation=observation):
                self.radio.wires.clear()
                self.worker = DirectedReplies()
                await self.flooded_dm_is_answered_by_one_flood(observation, 1900000000 + number, saved=(0, b""))
                self.assertEqual(self.bridge.contacts.get_by_key(self.peer).out_path_len, 0)

    async def test_flooded_dm_heard_clearly_with_no_relay_is_answered_with_no_relay_and_then_by_one_flood(self):
        self.assertEqual(self.bridge.contacts.get_by_key(self.peer).out_path_len, 0)
        grants, direct, fallback = self.ping_request(
            dict(route="direct", hops=0, snr_db=12.5, rssi_dbm=-81), waited=False, saved=(0, b""))
        await self.flooded_dm_is_answered_directed_and_then_by_one_flood(grants, direct, fallback, [])

    async def test_flooded_dm_heard_through_relays_is_answered_along_its_reversed_path_and_then_by_one_flood(self):
        # The copies the station heard on the evening of December 14: two-byte relay hashes.
        relayed = dict(route="relayed", hops=2, path_hashes=["a57e", "06be"], snr_db=11.5, rssi_dbm=-82)
        for number, saved in enumerate(((-1, b""), (0, b""))):
            with self.subTest(saved_route=saved[0]):
                self.radio.wires.clear()
                self.worker = DirectedReplies()
                self.set_route(*saved)
                grants, direct, fallback = self.ping_request(relayed, waited=False, saved=saved)
                direct["timestamp"] = fallback["timestamp"] = 1900000000 + number
                await self.flooded_dm_is_answered_directed_and_then_by_one_flood(
                    grants, direct, fallback, [bytes.fromhex("06be"), bytes.fromhex("a57e")])
                packet = self.packets()[0]
                self.assertEqual((packet.path_len, bytes(packet.path)), (0x42, bytes.fromhex("06bea57e")))
                saved_now = self.bridge.contacts.get_by_key(self.peer)
                self.assertEqual((saved_now.out_path_len, bytes(saved_now.out_path)), saved)

    async def test_flooded_dm_first_heard_weakly_with_no_relay_is_answered_along_a_later_copys_relays(self):
        # 17:48:18 on December 14: the first copy at SNR 0 with no relay, then copies through relays.
        self.set_route(0, b"")
        grants, direct, fallback = self.ping_request(
            dict(route="direct", hops=0, snr_db=0.0, rssi_dbm=-102), waited=False, saved=(0, b""))
        source = direct["request_id"]
        heard = grants.entries[source].route.first
        with self.at(heard + 2.7):
            grants.observe_copy(source, dict(route="relayed", hops=1, path_hashes=["a57e"], snr_db=4.75, rssi_dbm=-89))
        with self.at(heard + 3.3):
            grants.observe_copy(source, dict(route="relayed", hops=2, path_hashes=["a57e", "06be"], snr_db=12.0,
                                             rssi_dbm=-81))
            grants.observe_copy(source, dict(route="relayed", hops=3, path_hashes=["a57e", "06be", "d0a0"],
                                             snr_db=7.0, rssi_dbm=-90))
        self.assertEqual(grants.return_path(source), (bytes.fromhex("06be"), bytes.fromhex("a57e")))
        # The copies were heard until 3.3 s, so the reply waits SETTLE_QUIET more than that.
        with self.at(heard + SETTLE_MIN):
            self.assertEqual((await self.request("quote", **direct))["reason"], BUSY)
        with self.at(heard + 3.3 + SETTLE_QUIET):
            quote = await self.request("quote", **direct)
        self.assertEqual((quote["is_flood"], quote["route_hops"]), (False, 2))
        # A first copy that was heard clearly keeps the reply off the relays.
        clear = RequestGrants()
        self.assertTrue(clear.offer("e4" * 32, dict(route="direct", hops=0, snr_db=12.5)))
        clear.observe_copy("e4" * 32, dict(route="relayed", hops=1, path_hashes=["a57e"], snr_db=12.0))
        self.assertEqual(clear.return_path("e4" * 32), ())

    async def test_flooded_dm_is_answered_along_a_route_its_radio_taught_after_it_arrived(self):
        # The PATH exchange that follows a flooded DM got through before the reply was due.
        relayed = dict(route="relayed", hops=2, path_hashes=["a57e", "37ec"], snr_db=8.5)
        self.set_route(-1, b"")
        grants, direct, fallback = self.ping_request(relayed, waited=False, saved=(-1, b""))
        self.set_route(2, b"\x37\xa5")
        await self.flooded_dm_is_answered_directed_and_then_by_one_flood(grants, direct, fallback, [b"\x37", b"\xa5"])

    async def test_flooded_dm_is_answered_with_no_relay_when_its_radio_taught_a_zero_hop_route(self):
        # The station's PATH return reached the radio with no repeater between, though the DM came
        # through two: the radio's own PATH says so, and the reply borrows no relay.
        relayed = dict(route="relayed", hops=2, path_hashes=["a57e", "37ec"], snr_db=8.5)
        self.set_route(-1, b"")
        grants, direct, fallback = self.ping_request(relayed, waited=False, saved=(-1, b""))
        self.set_route(0, b"")
        self.assertTrue(grants.taught(direct["request_id"], 0, b""))
        await self.flooded_dm_is_answered_directed_and_then_by_one_flood(grants, direct, fallback, [])

    def test_a_flooded_retry_keeps_the_route_saved_when_the_message_first_arrived(self):
        # The radio's own PATH taught a route between its attempts. A later attempt does not hide it.
        grants = RequestGrants()
        rid = "e8" * 32
        self.assertTrue(settled(grants, rid, dict(route="relayed", hops=2, path_hashes=["12", "34"], snr_db=11.0),
                                saved=(-1, b"")))
        grants.repeated(rid, "e9" * 32, dict(route="relayed", hops=2, path_hashes=["55", "66"], snr_db=9.0))
        self.assertTrue(grants.taught(rid, 2, b"CD"))
        self.assertTrue(grants.directed_first(rid, 2, b"CD"))
        self.assertFalse(grants.taught(rid, -1, b""))

    def test_the_pages_after_a_reply_along_the_way_a_flooded_dm_came_go_that_way_too(self):
        grants = RequestGrants()
        rid = "e8" * 32
        self.assertTrue(settled(grants, rid, dict(route="relayed", hops=2, path_hashes=["12", "34"], snr_db=11.0),
                                saved=(2, b"AB")))
        self.assertTrue(grants.fresh_path(rid, 2, b"AB"))
        self.assertEqual(grants.offer_follow_ups(rid, count=2), 2)
        for page in grants.follow_ups:
            self.assertTrue(grants.fresh_path(page, 2, b"AB"))
            # Once the radio's own PATH has taught a route, they follow that one.
            self.assertFalse(grants.fresh_path(page, 2, b"CD"))
            self.assertTrue(grants.taught(page, 2, b"CD"))

    def test_a_receipt_for_the_last_directed_reply_clears_an_older_miss(self):
        grants = RequestGrants()
        a, b = "e1" * 32, "e2" * 32
        self.assertTrue(grants.offer(a))
        self.assertIsNotNone(grants.claim(a))
        grants.recovery.ack, grants.recovery.handed = 11, time.monotonic()
        grants.drop_recovery()                                  # the next DM came: no receipt for that one
        self.assertEqual(grants.missed[1], 11)
        self.assertTrue(grants.offer(b))
        self.assertIsNotNone(grants.claim(b))
        grants.recovery.ack, grants.recovery.handed = 12, time.monotonic()
        self.assertFalse(grants.acknowledge_recovery(99))
        self.assertEqual(grants.missed[1], 11)
        # The reply after it got its receipt over the same route: the miss says nothing now.
        self.assertTrue(grants.acknowledge_recovery(12))
        self.assertEqual((grants.missed, grants.recovery), (None, None))

    async def test_flooded_dm_is_answered_the_way_it_came_and_not_along_a_relay_route_saved_before_it(self):
        # A drive: the route saved minutes ago no longer works, which is why the radio flooded.
        relayed = dict(route="relayed", hops=2, path_hashes=["12", "34"], snr_db=11.0)
        self.set_route(2, b"AB")
        grants, direct, fallback = self.ping_request(relayed, waited=False, saved=(2, b"AB"))
        self.assertTrue(grants.fresh_path(direct["request_id"], 2, b"AB"))
        await self.flooded_dm_is_answered_directed_and_then_by_one_flood(grants, direct, fallback, [b"\x34", b"\x12"])
        packet = self.packets()[0]
        self.assertEqual((packet.path_len, bytes(packet.path)), (2, b"\x34\x12"))
        # The saved contact is as it was, and that reply is no trial of the saved route.
        saved = self.bridge.contacts.get_by_key(self.peer)
        self.assertEqual((saved.out_path_len, bytes(saved.out_path)), (2, b"AB"))
        self.assertFalse(grants.routes.attempts)

    async def test_tour_pages_after_a_flooded_dm_go_the_way_its_reply_went(self):
        # TOUR came by flood through two repeaters, and the radio's own PATH never arrived: the
        # route saved before the DM is unchanged. The reply went back the way the DM came and was
        # acknowledged. The pages go that way too, and never along the route from before the DM.
        from repeater.web.pilot_requests import follow_up_id
        relayed = dict(route="relayed", hops=2, path_hashes=["12", "34"], snr_db=11.0)
        self.set_route(2, b"AB")
        grants, direct, _ = self.ping_request(relayed, saved=(2, b"AB"))
        direct.pop("linktest")
        self.assertEqual(grants.offer_follow_ups(direct["request_id"]), 4)
        quote = await self.request("quote", **direct)
        self.assertEqual((quote["is_flood"], quote["route_hops"]), (False, 2), quote)
        self.assertTrue((await self.request("send", quote_token=quote["quote_token"], **direct))["sent"])
        await self.settled()
        grants.acknowledge_recovery(quote["expected_ack"])
        page = dict(request_bound=True, request_id=follow_up_id(direct["request_id"], 1), text="Tour page 1",
                    timestamp=1900000005)
        quote = await self.request("quote", **page)
        self.assertEqual((quote["is_flood"], quote["route_hops"]), (False, 2), quote)
        self.assertTrue((await self.request("send", quote_token=quote["quote_token"], **page))["sent"])
        await self.settled()
        self.assertEqual([bytes(packet.path) for packet in self.packets()], [b"\x34\x12", b"\x34\x12"])
        saved = self.bridge.contacts.get_by_key(self.peer)
        self.assertEqual((saved.out_path_len, bytes(saved.out_path)), (2, b"AB"))

    async def test_flooded_dm_is_answered_by_one_flood_when_only_a_relay_route_from_before_it_is_known(self):
        # Heard with no relay between and not clearly, and the saved route is from before the
        # flood: nothing from this DM says where a directed reply would arrive.
        self.set_route(2, b"AB")
        grants = await self.flooded_dm_is_answered_by_one_flood(
            dict(route="direct", hops=0, snr_db=1.0, rssi_dbm=-101), saved=(2, b"AB"))
        self.assertFalse(grants.fresh_path("e1" * 32, 2, b"AB"))
        saved = self.bridge.contacts.get_by_key(self.peer)
        self.assertEqual((saved.out_path_len, bytes(saved.out_path)), (2, b"AB"))

    async def test_flooded_dm_with_no_flood_left_is_answered_the_way_it_came(self):
        relayed = dict(route="relayed", hops=2, path_hashes=["12", "34"], snr_db=11.0)
        self.set_route(2, b"AB")
        grants, direct, fallback = self.ping_request(relayed, saved=(2, b"AB"))
        self.use_up_floods()
        quote = await self.request("quote", **direct)
        self.assertEqual((quote["is_flood"], quote["route_hops"]), (False, 2), quote)
        # The radio's own PATH arrives before the handoff: the quoted way is no longer the choice,
        # and nothing is transmitted on it.
        self.set_route(2, b"CD")
        refused = await self.request("send", quote_token=quote["quote_token"], **direct)
        self.assertEqual((refused["sent"], refused.get("untransmitted")), (False, True), refused)
        self.assertFalse(self.radio.wires)
        again = await self.request("quote", **direct)
        self.assertTrue((await self.request("send", quote_token=again["quote_token"], **direct))["sent"])
        await self.settled()
        (packet,) = self.packets()
        self.assertEqual((packet.get_route_type(), bytes(packet.path)), (ROUTE_TYPE_DIRECT, b"CD"))

    async def test_the_way_a_flooded_dm_came_is_used_only_while_the_saved_route_is_the_one_from_before_it(self):
        relayed = dict(route="relayed", hops=2, path_hashes=["12", "34"], snr_db=11.0)
        grants = RequestGrants()
        rid = "e8" * 32
        self.assertTrue(settled(grants, rid, relayed, saved=(2, b"AB")))
        self.assertTrue(grants.fresh_path(rid, 2, b"AB"))
        self.assertTrue(grants.directed_first(rid, 2, b"AB"))
        # The radio's own PATH replaced the saved route after the DM: that route is the newer evidence.
        self.assertFalse(grants.fresh_path(rid, 2, b"CD"))
        self.assertTrue(grants.directed_first(rid, 2, b"CD"))
        # A saved route with no relay is handled by the reversed path as before, and an unknown snapshot decides nothing.
        self.assertFalse(grants.fresh_path(rid, 0, b""))
        unknown = RequestGrants()
        self.assertTrue(settled(unknown, rid, relayed))
        self.assertFalse(unknown.fresh_path(rid, 2, b"AB"))
        self.assertFalse(unknown.directed_first(rid, 2, b"AB"))
        # A path borrowed from an earlier message and a DM that was no flood never qualify. (The pages that
        # follow a reply that does share its way back: test_the_pages_after_a_reply_along_the_way_...)
        borrowed = RequestGrants()
        self.assertTrue(settled(borrowed, rid, dict(route="direct", hops=0, snr_db=1.0), saved=(2, b"AB"),
                                recent_path=(b"\x34", b"\x12")))
        self.assertEqual(borrowed.return_path(rid), (b"\x34", b"\x12"))
        self.assertFalse(borrowed.fresh_path(rid, 2, b"AB"))
        self.assertFalse(borrowed.directed_first(rid, 2, b"AB"))
        directed = RequestGrants()
        self.assertTrue(settled(directed, rid, dict(route="unknown", hops=1), saved=(2, b"AB")))
        self.assertFalse(directed.fresh_path(rid, 2, b"AB"))

    async def test_flooded_dm_is_answered_by_flood_after_a_directed_reply_that_got_no_receipt(self):
        relayed = dict(route="relayed", hops=2, path_hashes=["a57e", "06be"], snr_db=11.5)
        self.set_route(-1, b"")
        grants, direct, fallback = self.ping_request(relayed)
        quote = await self.request("quote", **direct)
        self.assertEqual((quote["is_flood"], quote["route_hops"]), (False, 2))
        self.assertTrue((await self.request("send", quote_token=quote["quote_token"], **direct))["sent"])
        await self.settled()
        self.assertIsNone(grants.missed)
        # The person sends again before any receipt: the older reply's flood is withdrawn, and
        # this message is answered by flood, as a companion floods after a directed send it lost.
        newer = dict(direct, request_id="e5" * 32, timestamp=1900000001)
        self.assertTrue(settled(grants, newer["request_id"], dict(relayed, path_hashes=["a57e", "37ec"])))
        self.assertEqual(grants.missed[1], quote["expected_ack"])
        with patch.object(PacketBuilder, "create_text_message", side_effect=AssertionError):
            self.assertEqual((await self.request("quote", **newer))["reason"], "unknown route")
        self.assertTrue(grants.recovery.mirror)
        flood = await self.request("quote", **dict(newer, request_id=flood_fallback_id(newer["request_id"])))
        self.assertTrue(flood["is_flood"] and flood["flood_fallback"], flood)
        self.worker.quote.abandon()
        self.worker.quote = None
        # A late receipt for the directed reply says that route works after all.
        grants.acknowledge_recovery(quote["expected_ack"])
        self.assertIsNone(grants.missed)
        third = dict(direct, request_id="e6" * 32, timestamp=1900000002)
        self.assertTrue(settled(grants, third["request_id"], relayed))
        again = await self.request("quote", **third)
        self.assertEqual((again["is_flood"], again["route_hops"]), (False, 2))
        self.assertTrue((await self.request("send", quote_token=again["quote_token"], **third))["sent"])
        await self.settled()
        handed = grants.recovery.handed
        # That one gets no receipt either. A message a while later is answered directed again:
        # the miss counts from when the reply was handed to the radio, for ESCALATE_SECONDS.
        for number, (later, directed) in enumerate(((ESCALATE_SECONDS - 1, False), (ESCALATE_SECONDS + 1, True))):
            with self.subTest(seconds_after_the_miss=later), self.at(handed + later):
                request = dict(direct, request_id="%02x" % (0xe7 + number) * 32, timestamp=1900000003 + number)
                self.assertTrue(grants.offer(request["request_id"], relayed, observed_at=handed + later - SETTLE_MAX))
                self.assertEqual(grants.missed, (handed, again["expected_ack"]))
                self.assertEqual(grants.directed_first(request["request_id"], -1, b""), directed)

    async def test_the_wait_follows_the_last_copy_heard_and_has_an_end(self):
        grants, direct, fallback = self.ping_request(dict(route="relayed", hops=1, path_hashes=["a57e"], snr_db=9.0),
                                                     waited=False)
        source = direct["request_id"]
        heard = grants.entries[source].route.first
        with self.at(heard):
            self.assertAlmostEqual(grants.settle_wait(source), SETTLE_MIN)
        with self.at(heard + 3.5):
            # A later copy of the DM, and a repeater's copy of the station's own PATH return.
            grants.observe_copy(source, dict(route="relayed", hops=3, path_hashes=["a57e", "06be", "d0a0"]))
            self.assertAlmostEqual(grants.settle_wait(source), SETTLE_QUIET)
        with self.at(heard + 4.5):
            grants.heard_exchange()
            self.assertAlmostEqual(grants.settle_wait(source), SETTLE_QUIET)
        with self.at(heard + SETTLE_MAX - 0.5):
            grants.heard_exchange()
            self.assertAlmostEqual(grants.settle_wait(source), 0.5)
        with self.at(heard + SETTLE_MAX):
            grants.heard_exchange()
            self.assertAlmostEqual(grants.settle_wait(source), 0)
        # A DM that was not a flood waits for nothing.
        other = RequestGrants()
        self.assertTrue(other.offer("e7" * 32, dict(route="unknown", hops=1)))
        self.assertEqual(other.settle_wait("e7" * 32), 0)

    async def test_dm_that_arrived_as_a_directed_packet_is_still_answered_by_a_directed_packet(self):
        for number, observation in enumerate((None, dict(route="unknown", hops=1))):
            with self.subTest(observation=observation):
                self.radio.wires.clear()
                self.set_route(1, b"R")
                grants, direct, fallback = self.ping_request(observation)
                direct["timestamp"] = fallback["timestamp"] = 1900000000 + number
                self.assertTrue(self.worker.flood_room(self.peer))
                self.assertFalse(grants.mirrors_flood(direct["request_id"]))
                quote = await self.request("quote", **direct)
                self.assertEqual((quote["is_flood"], quote["route_hops"]), (False, 1))
                self.assertFalse(grants.recovery.mirror)
                # No flood is on offer before the directed packet has gone out and missed its receipt.
                self.assertNotIn(fallback["request_id"], grants.entries)
                self.assertTrue((await self.request("send", quote_token=quote["quote_token"], **direct))["sent"])
                await self.settled()
                (packet,) = self.packets()
                self.assertEqual((packet.get_route_type(), bytes(packet.path)), (ROUTE_TYPE_DIRECT, b"R"))
                self.assertFalse(self.worker.floods)
                self.assertEqual((await self.request("quote", **fallback))["reason"], "receipt pending")
                self.assertFalse(grants.recovery.mirror)

    async def test_flooded_dm_is_answered_directed_when_that_persons_flood_limit_is_used_up(self):
        for number, (observation, route, hashes) in enumerate((
                (dict(route="direct", hops=0), (0, b""), []),
                (dict(route="direct", hops=0, snr_db=1.0), (2, b"AB"), [b"A", b"B"]))):
            with self.subTest(observation=observation, route=route):
                self.radio.wires.clear()
                self.worker = DirectedReplies()
                self.set_route(*route)
                grants, direct, fallback = self.ping_request(observation, saved=route)
                direct["timestamp"] = fallback["timestamp"] = 1900000000 + number
                # One short of the limit, the flood is still the answer.
                self.worker.floods = [(time.monotonic(), self.peer)] * (FLOODS_PER_PEER - 1)
                self.assertEqual((await self.request("quote", **direct))["reason"], "unknown route")
                self.assertTrue(grants.recovery.mirror)
                # The limit is reached before that flood is asked for. It is not quoted, and
                # the reply goes out as a directed packet as before.
                self.worker.floods.append((time.monotonic(), self.peer))
                self.assertEqual((await self.request("quote", **fallback))["reason"], "flood fallback unavailable")
                quote = await self.request("quote", **direct)
                self.assertEqual((quote["is_flood"], quote["route_hops"]), (False, len(hashes)))
                self.assertNotIn("flood_fallback", quote)
                self.assertTrue((await self.request("send", quote_token=quote["quote_token"], **direct))["sent"])
                await self.settled()
                (packet,) = self.packets()
                self.assertEqual((packet.get_route_type(), packet.get_path_hashes()), (ROUTE_TYPE_DIRECT, hashes))
                self.assertEqual(len(self.worker.floods), FLOODS_PER_PEER)

    async def test_flooded_dm_is_answered_directed_when_the_limit_for_everyone_is_used_up(self):
        (a, b), _, _ = self.visitors(64, 128)
        self.worker.floods = [(time.monotonic(), key) for key in (a, b) for _ in range(FLOODS_ALL // 2)]
        self.assertFalse(self.worker.flood_room(self.peer))
        rid = "e2" * 32
        grants = pilot_events.request_grants(self.bridge, self.peer.hex())
        self.assertTrue(settled(grants, rid, dict(route="direct", hops=0)))
        args = dict(request_id=rid, request_bound=True)
        quote = await self.request("quote", **args)
        self.assertEqual((quote["is_flood"], quote["route_hops"]), (False, 0))
        self.assertFalse(grants.recovery.mirror)
        self.assertTrue((await self.request("send", quote_token=quote["quote_token"], **args))["sent"])
        await self.settled()
        (packet,) = self.packets()
        self.assertEqual(packet.get_route_type(), ROUTE_TYPE_DIRECT)

    async def test_a_route_check_and_a_follow_up_to_a_flooded_dm_are_not_turned_into_the_mirrored_flood(self):
        from repeater.web.pilot_requests import follow_up_id
        flooded = dict(route="direct", hops=0)
        grants, args = self.repath_request()
        self.assertFalse(grants.mirrors_flood(args["request_id"]))
        quote = await self.request("quote", **args)
        self.assertTrue(quote["is_flood"] and quote["repath"], quote)
        self.assertNotIn("flood_fallback", quote)
        self.worker.quote.abandon()
        self.worker.quote = None
        origin = "e3" * 32
        self.assertTrue(grants.offer(origin, flooded) and grants.offer_follow_ups(origin) == 4)
        page = dict(request_id=follow_up_id(origin, 1), request_bound=True)
        quote = await self.request("quote", **page)
        self.assertEqual((quote["is_flood"], quote["route_hops"]), (False, 0))
        self.assertFalse(grants.recovery.mirror)
        self.assertNotIn(flood_fallback_id(origin), grants.entries)
        self.assertFalse(self.radio.wires)

    async def test_approved_ping_uses_available_relays_and_late_ack_cancels_fallback_at_handoff(self):
        grants, direct, fallback = self.ping_request(dict(route="relayed", hops=2, path_hashes=["12", "34"]))
        self.set_route(-1, b"")
        # With the flood limits used up, a relayed DM is answered along its reversed path.
        # These floods are almost ten minutes old, so there is room again when the receipt is due.
        self.use_up_floods(age=FLOOD_WINDOW - 5)
        q = await self.request("quote", **direct)
        self.assertEqual((q["is_flood"], q["route_hops"]), (False, 2))
        self.assertTrue((await self.request("send", **direct, quote_token=q["quote_token"]))["sent"])
        await self.settled()
        self.assertEqual((await self.request("quote", **fallback))["reason"], "receipt pending")
        schedule = self.engine.schedule_retransmit

        async def late_ack(*pos, **kwargs):
            grants.acknowledge_recovery(q["expected_ack"])
            return await schedule(*pos, **kwargs)

        with patch("repeater.web.pilot_requests.time") as clock, patch("repeater.directed_reply.time", clock):
            clock.monotonic.return_value = grants.recovery.ready
            clock.time.side_effect = time.time
            # A resend says what the directed reply said, with its timestamp, or nothing.
            for other in (dict(text="Other words"), dict(timestamp=1900000030)):
                reason = (await self.request("quote", **(fallback | other)))["reason"]
                self.assertEqual(reason, "flood fallback unavailable")
            quote = await self.request("quote", **fallback)
            self.assertTrue(quote["is_flood"] and quote["flood_fallback"])
            with patch.object(self.engine, "schedule_retransmit", late_ack):
                result = await self.request("send", **fallback, quote_token=quote["quote_token"])
        self.assertTrue(result.get("untransmitted"), result)
        self.assertFalse(self.worker.floods)
        self.assertEqual(len(self.radio.wires), 1)

    async def test_uncertain_direct_handoff_never_authorizes_flood_fallback(self):
        grants, direct, fallback = self.ping_request()
        self.radio.reply = None
        q = await self.request("quote", **direct)
        result = await self.request("send", **direct, quote_token=q["quote_token"])
        self.assertFalse(result["sent"])
        self.assertNotIn(fallback["request_id"], grants.entries)
        self.assertEqual(len(self.radio.wires), 1)

    async def test_new_dm_revokes_even_a_quoted_flood_fallback(self):
        grants, direct, fallback = self.ping_request()
        self.set_route(-1, b"")
        self.assertEqual((await self.request("quote", **direct))["reason"], "unknown route")
        with self.at(grants.recovery.ready):
            q = await self.request("quote", **fallback)
            self.assertTrue(grants.offer("ef" * 32))
            self.assertFalse((await self.request("send", **fallback, quote_token=q["quote_token"]))["sent"])
        self.assertFalse(self.radio.wires or self.worker.floods)

    # ------------------------------------------------------------------ the reply to a far radio

    @staticmethod
    def through(relays, width=1):
        """What the station saw of a flooded DM whose first copy crossed this many relays."""
        return dict(route="relayed", hops=relays, snr_db=9.5, rssi_dbm=-88,
                    path_hashes=[bytes([0x30 + n] * width).hex() for n in range(relays)])

    @staticmethod
    def way_back(observation):
        """The relay hashes of a directed reply that goes back the way this DM came."""
        return [bytes.fromhex(relay) for relay in reversed(observation["path_hashes"])]

    def opened(self, packet, reader=None):
        """(timestamp, attempt number, words) of a reply, as the handset it is addressed to reads it."""
        reader = reader or LocalIdentity(bytes(range(32, 64)))
        secret = Identity(self.sender).calc_shared_secret(reader.get_private_key())
        plain = CryptoUtils.mac_then_decrypt(secret[:16], secret, bytes(packet.payload[2:]))
        return int.from_bytes(plain[:4], "little"), plain[4] & 3, plain[5:].rstrip(b"\0").decode()

    def flood_wait(self, quote, relays):
        """How long this quoted flood is to wait for its receipt over that many relays, in ms.

        The rule in pilot_requests.py (FLOOD_HOP_MS), worked out here from the quote's own airtime.
        """
        airtime = quote["estimated_ms"]
        firmware = calc_flood_timeout_ms(airtime)
        if not relays:
            return firmware
        return max(firmware, int(min(FLOOD_WAIT_MAX_MS, 500 + (6 * airtime + FLOOD_HOP_MS) * relays)))

    def far_request(self, relays=FAR_RELAYS, *, saved=(-1, b""), timestamp=1900000000):
        """A DM that has just come by flood through this many relays, from a radio with this saved route.

        Returns the table and the three requests its reply may be asked under: the directed
        packet, the flood, and the second flood.
        """
        self.set_route(*saved)
        grants, direct, fallback = self.ping_request(self.through(relays), waited=False, saved=saved)
        direct["timestamp"] = fallback["timestamp"] = timestamp
        return grants, direct, fallback, dict(direct, request_id=flood_retry_id(direct["request_id"]))

    def request_on_the_subscription(self, observation, *, saved=(-1, b""), number=0):
        """A flooded DM in the subscription's own table, where a receipt from the radio is looked up (on_ack).

        Returns what far_request returns.
        """
        grants = self.subscription().grants
        self.sub.full = True
        self.assertIs(pilot_events.request_grants(self.bridge, self.peer.hex()), grants)
        self.set_route(*saved)
        self.engine.tx_delay_factor = 0
        request_id = "%02x" % (0xc1 + number) * 32
        self.assertTrue(grants.offer(request_id, observation, saved=saved))
        direct = dict(request_bound=True, request_id=request_id, text="Pong, relayed.", timestamp=1900000000 + number)
        return (grants, direct, dict(direct, request_id=flood_fallback_id(request_id)),
                dict(direct, request_id=flood_retry_id(request_id)))

    async def reply_is_flooded_first(self, grants, direct, fallback):
        """The reply goes out as a flood in place of the directed packet, as soon as the DM has settled.

        Returns that flood's quote and the moment it was handed to the radio.
        """
        ready = await self.waits_for_the_flood_to_settle(grants, direct, fallback)
        with self.at(ready):
            with patch.object(PacketBuilder, "create_text_message", side_effect=AssertionError):
                self.assertEqual(await self.request("quote", **direct), {"sent": False, "reason": "unknown route"})
            quote = await self.request("quote", **fallback)
            self.assertTrue(quote.get("is_flood") and quote.get("flood_fallback"), quote)
            sent = await self.request("send", quote_token=quote["quote_token"], **fallback)
            self.assertTrue(sent["sent"], sent)
            await self.settled()
        return quote, ready

    async def nothing_follows(self, grants, direct, fallback, again):
        """The reply has had its transmissions. Whenever the worker asks, under any of its three ids, the
        answer is final: not 'receipt pending', which would have it ask again."""
        wires, floods = len(self.radio.wires), len(self.worker.floods)
        last = self.worker.floods[-1][0]
        expiry = grants.entries[direct["request_id"]].deadline
        for moment in sorted((last, last + ACK_FLOOR, last + FLOOD_WAIT_MAX_MS / 1000, expiry - 1)):
            with self.at(moment):
                for args in (direct, fallback, again):
                    self.assertEqual(await self.request("quote", **args),
                                     {"sent": False, "reason": "authenticated command consumed or expired"},
                                     (moment - last, args["request_id"]))
        self.assertEqual((len(self.radio.wires), len(self.worker.floods)), (wires, floods))

    async def test_flooded_dm_that_came_through_six_or_more_relays_is_answered_by_a_flood_and_no_directed_packet(self):
        # December 14 to 23: none of fifteen directed replies over six or more relays got its
        # receipt, and each was flooded afterwards anyway. Whatever route is saved for the radio
        # is from before this DM, and the way the DM came is too long for a packet that is sent once.
        for number, (relays, saved) in enumerate(((6, (-1, b"")), (7, (0, b"")), (12, (2, b"KL")), (63, (-1, b"")))):
            with self.subTest(relays=relays, saved_route=saved[0]):
                self.radio.wires.clear()
                self.worker = DirectedReplies()
                self.set_route(*saved)
                observation = self.through(relays)
                grants = await self.flooded_dm_is_answered_by_one_flood(observation, 1900000000 + number, saved=saved,
                                                                        far=True)
                # The DM showed a complete way back, and no directed packet was sent along it.
                self.assertEqual(list(grants.entries["e1" * 32].route.path), self.way_back(observation))
                (packet,) = self.packets()
                self.assertEqual(self.opened(packet), (1900000000 + number, 0, "Pong, relayed."))
                saved_now = self.bridge.contacts.get_by_key(self.peer)
                self.assertEqual((saved_now.out_path_len, bytes(saved_now.out_path)), saved)

    async def test_flooded_dm_that_came_through_five_relays_is_still_answered_by_a_directed_packet_first(self):
        grants, direct, fallback, again = self.far_request(FAR_RELAYS - 1)
        hashes = self.way_back(self.through(FAR_RELAYS - 1))
        self.assertEqual(len(hashes), 5)
        await self.flooded_dm_is_answered_directed_and_then_by_one_flood(grants, direct, fallback, hashes)
        directed, flood = self.packets()
        self.assertEqual([self.opened(packet)[:2] for packet in (directed, flood)],
                         [(1900000000, 0), (1900000000, 1)])
        await self.nothing_follows(grants, direct, fallback, again)

    async def test_flooded_dm_is_answered_by_a_flood_first_when_the_route_its_radio_taught_is_six_relays_long(self):
        # The PATH exchange got through before the reply was due. The route it taught is too long
        # for a packet that is sent once, however short the way was that the DM itself came.
        for number, (came, taught) in enumerate(((2, (6, b"KLMNOP")), (9, (0x46, b"KkLlMmNnOoPp")),
                                                 (2, (12, b"KLMNOPQRSTUV")))):
            with self.subTest(came_through=came, taught_route=taught[0]):
                self.radio.wires.clear()
                self.worker = DirectedReplies()
                grants, direct, fallback, again = self.far_request(came, timestamp=1900000000 + number)
                self.set_route(*taught)
                self.assertTrue(grants.taught(direct["request_id"], *taught))
                quote, _ = await self.reply_is_flooded_first(grants, direct, fallback)
                (packet,) = self.packets()
                self.assertEqual((packet.get_route_type(), packet.get_path_hash_count()), (ROUTE_TYPE_FLOOD, 0))
                self.assertEqual(self.opened(packet)[:2], (1900000000 + number, 0))
                # Its receipt is awaited for the longer of the two distances.
                self.assertEqual(quote["timeout_ms"], self.flood_wait(quote, max(came, taught[0] & 63)))
                # The taught route is kept as it is.
                saved_now = self.bridge.contacts.get_by_key(self.peer)
                self.assertEqual((saved_now.out_path_len, bytes(saved_now.out_path)), taught)

    async def test_flooded_dm_is_answered_along_a_taught_route_of_fewer_than_six_relays_however_far_it_came(self):
        for number, (came, taught, hashes) in enumerate((
                (2, (5, b"KLMNO"), [b"K", b"L", b"M", b"N", b"O"]),
                (9, (2, b"KL"), [b"K", b"L"]),
                (9, (0x45, b"KkLlMmNnOo"), [b"Kk", b"Ll", b"Mm", b"Nn", b"Oo"]))):
            with self.subTest(came_through=came, taught_route=taught[0]):
                self.radio.wires.clear()
                self.worker = DirectedReplies()
                grants, direct, fallback, again = self.far_request(came, timestamp=1900000000 + number)
                self.set_route(*taught)
                self.assertTrue(grants.taught(direct["request_id"], *taught))
                await self.flooded_dm_is_answered_directed_and_then_by_one_flood(grants, direct, fallback, hashes)
                await self.nothing_follows(grants, direct, fallback, again)

    async def test_far_reply_goes_out_as_a_directed_packet_when_no_flood_is_left_for_that_radio_or_for_anyone(self):
        hashes = self.way_back(self.through(6))
        others = [bytes([number]) * 32 for number in (0x51, 0x52)]       # two more radios that drew floods
        for number, used in enumerate(([self.peer] * FLOODS_PER_PEER,
                                       [key for key in others for _ in range(FLOODS_ALL // 2)])):
            with self.subTest(floods_drawn_by="everyone" if number else "that radio"):
                self.radio.wires.clear()
                self.worker = DirectedReplies()
                grants, direct, fallback, again = self.far_request(6, timestamp=1900000000 + number)
                ready = await self.waits_for_the_flood_to_settle(grants, direct, fallback)
                with self.at(ready):
                    self.worker.floods = [(ready - 1, key) for key in used]
                    self.assertFalse(self.worker.flood_room(self.peer))
                    quote = await self.request("quote", **direct)
                    self.assertEqual((quote["is_flood"], quote["route_hops"]), (False, 6), quote)
                    self.assertNotIn("flood_fallback", quote)
                    self.assertFalse(grants.recovery.mirror)
                    self.assertNotIn(fallback["request_id"], grants.entries)
                    self.assertTrue((await self.request("send", quote_token=quote["quote_token"], **direct))["sent"])
                    await self.settled()
                (packet,) = self.packets()
                self.assertEqual((packet.get_route_type(), packet.get_path_hashes()), (ROUTE_TYPE_DIRECT, hashes))
                self.assertEqual(self.opened(packet)[:2], (1900000000 + number, 0))
                self.assertEqual(len(self.worker.floods), len(used))

    async def test_far_reply_goes_out_as_a_directed_packet_from_a_repeater_that_can_send_no_single_flood(self):
        # A repeater whose engine lacks the single flood attempt quotes no flood for a reply
        # ("invalid route check"). The far reply is not held back for one it could never send.
        grants, direct, fallback, again = self.far_request(6)
        hashes = self.way_back(self.through(6))
        ready = await self.waits_for_the_flood_to_settle(grants, direct, fallback)
        with self.at(ready), patch.object(self.engine, "repath_single_attempt", False):
            quote = await self.request("quote", **direct)
            self.assertEqual((quote["is_flood"], quote["route_hops"]), (False, 6), quote)
            self.assertFalse(grants.recovery.mirror)
            self.assertNotIn(fallback["request_id"], grants.entries)
            self.assertTrue((await self.request("send", quote_token=quote["quote_token"], **direct))["sent"])
            await self.settled()
        with self.at(grants.recovery.ready), patch.object(self.engine, "repath_single_attempt", False):
            for args in (fallback, again):
                self.assertNotIn("quote_token", await self.request("quote", **args))
        (packet,) = self.packets()
        self.assertEqual((packet.get_route_type(), packet.get_path_hashes()), (ROUTE_TYPE_DIRECT, hashes))
        self.assertEqual(self.opened(packet)[:2], (1900000000, 0))
        self.assertFalse(self.worker.floods)

    async def test_far_reply_goes_out_as_a_directed_packet_after_all_when_the_worker_does_not_take_the_flood(self):
        # The worker's own count of floods can be full when the station's is not (after a
        # repeater restart). The message is not left unanswered for that.
        grants, direct, fallback, again = self.far_request(6)
        hashes = self.way_back(self.through(6))
        ready = await self.waits_for_the_flood_to_settle(grants, direct, fallback)
        with patch.object(PacketBuilder, "create_text_message", side_effect=AssertionError):
            for moment in (ready, ready + 1, ready + MIRROR_PATIENCE):
                with self.at(moment):
                    self.assertEqual(await self.request("quote", **direct), {"sent": False, "reason": "unknown route"})
        self.assertTrue(grants.recovery.mirror)
        self.assertEqual(grants.recovery.ready, ready)                 # asking again does not renew the offer
        handed = ready + MIRROR_PATIENCE + 0.01
        with self.at(handed):
            quote = await self.request("quote", **direct)
            self.assertEqual((quote["is_flood"], quote["route_hops"]), (False, 6), quote)
            # The flood that stood in its place is withdrawn. A directed reply has its flood after it.
            self.assertNotIn(fallback["request_id"], grants.entries)
            self.assertTrue((await self.request("send", quote_token=quote["quote_token"], **direct))["sent"])
            await self.settled()
            self.assertEqual((await self.request("quote", **fallback))["reason"], "receipt pending")
        self.assertEqual(grants.recovery.ready, handed + max(ACK_FLOOR, quote["timeout_ms"] / 1000))
        with self.at(grants.recovery.ready):
            resend = await self.request("quote", **fallback)
            self.assertTrue(resend["is_flood"] and resend["flood_fallback"], resend)
            self.assertTrue((await self.request("send", quote_token=resend["quote_token"], **fallback))["sent"])
            await self.settled()
        directed, flood = self.packets()
        self.assertEqual((directed.get_route_type(), directed.get_path_hashes()), (ROUTE_TYPE_DIRECT, hashes))
        self.assertEqual((flood.get_route_type(), flood.get_path_hash_count()), (ROUTE_TYPE_FLOOD, 0))
        self.assertEqual([self.opened(packet)[:2] for packet in (directed, flood)],
                         [(1900000000, 0), (1900000000, 1)])
        await self.nothing_follows(grants, direct, fallback, again)

    async def test_dm_that_arrived_as_a_directed_packet_is_answered_by_a_directed_packet_however_long_the_route(self):
        # Its distance is not known when it arrives, and REPATH's route check depends on a
        # directed answer (a known limit of the far-radio rule).
        far = b"KLMNOPQRS"
        for number, (observation, saved, recent) in enumerate((
                (None, (9, far), ()),
                (dict(route="unknown", hops=0), (9, far), ()),
                (dict(route="unknown", hops=0), (0x47, b"KkLlMmNnOoPpQq"), ()),
                # No saved route: the reply borrows the relays of an earlier flood from this radio.
                (dict(route="unknown", hops=0), (-1, b""), tuple(bytes([relay]) for relay in far)))):
            with self.subTest(observation=observation, saved_route=saved[0], borrowed=len(recent)):
                self.radio.wires.clear()
                self.worker = DirectedReplies()
                self.set_route(*saved)
                grants, request_id = RequestGrants(), "e1" * 32
                self.assertTrue(grants.offer(request_id, observation, saved=saved, recent_path=recent))
                self.enterContext(patch("repeater.web.pilot_events.request_grants", return_value=grants))
                self.engine.tx_delay_factor = 0
                direct = dict(request_bound=True, linktest=True, request_id=request_id, text="Pong, relayed.",
                              timestamp=1900000000 + number)
                self.assertTrue(self.worker.flood_room(self.peer))
                self.assertFalse(grants.mirrors_flood(request_id))
                hops = len(recent) if saved[0] == -1 else saved[0] & 63
                quote = await self.request("quote", **direct)
                self.assertEqual((quote["is_flood"], quote["route_hops"]), (False, hops), quote)
                self.assertGreaterEqual(hops, FAR_RELAYS)
                self.assertFalse(grants.recovery.mirror)
                self.assertNotIn(flood_fallback_id(request_id), grants.entries)
                self.assertTrue((await self.request("send", quote_token=quote["quote_token"], **direct))["sent"])
                await self.settled()
                (packet,) = self.packets()
                self.assertEqual((packet.get_route_type(), packet.get_path_hash_count()), (ROUTE_TYPE_DIRECT, hops))
                self.assertFalse(self.worker.floods)

    async def test_a_flood_waits_for_its_receipt_by_the_distance_of_the_radio_it_is_for(self):
        weak = dict(route="direct", hops=0, snr_db=1.0, rssi_dbm=-101)
        # The message came by flood each time, so its own copies tell the distance. A route
        # saved before it is as old as the one the radio gave up when it flooded: shorter or
        # longer, it does not count. One that the radio's own PATH has taught since does.
        # (What the message showed, the saved route when it arrived, the saved route now, relays.)
        for observation, saved, now, relays in (
                (weak, (0, b""), None, 0),                  # no relay between: the firmware's own time
                (weak, (3, b"KLM"), None, 0),               # heard with no relay, whatever was saved
                (weak, (8, b"KLMNOPQR"), None, 0),
                (self.through(6), (-1, b""), None, 6),
                (self.through(7), (2, b"KL"), None, 7),
                (self.through(6), (8, b"KLMNOPQR"), None, 6),
                (self.through(2), (-1, b""), (7, b"KLMNOPQ"), 7),       # taught since, and longer
                (self.through(8), (-1, b""), (6, b"KLMNOP"), 8),        # taught since, and shorter
                (self.through(12), (-1, b""), None, 12),
                (self.through(63), (-1, b""), None, 63)):
            with self.subTest(relays=relays, saved_route=saved[0], taught=now):
                self.worker = DirectedReplies()
                self.set_route(*saved)
                grants, direct, fallback = self.ping_request(observation, saved=saved)
                if now:
                    self.set_route(*now)
                self.assertEqual((await self.request("quote", **direct))["reason"], "unknown route")
                quote = await self.request("quote", **fallback)
                self.assertTrue(quote["is_flood"] and quote["flood_fallback"], quote)
                firmware = calc_flood_timeout_ms(quote["estimated_ms"])
                self.assertEqual(quote["timeout_ms"], self.flood_wait(quote, relays))
                if relays:
                    self.assertGreater(quote["timeout_ms"], firmware)
                else:
                    self.assertEqual(quote["timeout_ms"], firmware)
                if relays == 63:
                    self.assertEqual(quote["timeout_ms"], FLOOD_WAIT_MAX_MS)
                self.worker.quote.abandon()
                self.worker.quote = None
        self.assertFalse(self.radio.wires)

    async def test_a_directed_replys_receipt_wait_is_the_firmwares_and_the_flood_after_it_waits_by_distance(self):
        for number, relays in enumerate((2, 5)):
            with self.subTest(relays=relays):
                self.radio.wires.clear()
                self.worker = DirectedReplies()
                self.set_route(-1, b"")
                grants, direct, fallback = self.ping_request(self.through(relays), saved=(-1, b""))
                direct["timestamp"] = fallback["timestamp"] = 1900000000 + number
                quote = await self.request("quote", **direct)
                self.assertEqual((quote["is_flood"], quote["route_hops"]), (False, relays), quote)
                self.assertEqual(quote["timeout_ms"], calc_direct_timeout_ms_for_hops(quote["estimated_ms"], relays))
                self.assertTrue((await self.request("send", quote_token=quote["quote_token"], **direct))["sent"])
                await self.settled()
                with self.at(grants.recovery.ready):
                    resend = await self.request("quote", **fallback)
                    self.assertTrue(resend["is_flood"] and resend["flood_fallback"], resend)
                    self.assertEqual(resend["timeout_ms"], self.flood_wait(resend, relays))
                    self.assertGreater(resend["timeout_ms"], calc_flood_timeout_ms(resend["estimated_ms"]))
        # A reply along a saved route to a message that opened nothing here: as it always was.
        self.worker = DirectedReplies()
        for route, hops in (((0, b""), 0), ((0x42, b"\x12\x34\x56\x78"), 2), ((7, b"KLMNOPQ"), 7)):
            self.set_route(*route)
            quote = await self.request("quote")
            self.assertEqual((quote["is_flood"], quote["route_hops"]), (False, hops), quote)
            self.assertEqual(quote["timeout_ms"], calc_direct_timeout_ms_for_hops(quote["estimated_ms"], hops))
            self.worker.quote = None

    async def test_the_route_checks_flood_waits_for_its_receipt_by_distance_as_every_flood_does(self):
        # repath_request offers a REPATH that came by flood through two relays.
        grants, args = self.repath_request()
        self.set_route(-1, b"")
        quote = await self.request("quote", **args)
        self.assertTrue(quote["is_flood"] and quote["repath"], quote)
        self.assertEqual(quote["timeout_ms"], self.flood_wait(quote, 2))
        self.assertGreater(quote["timeout_ms"], calc_flood_timeout_ms(quote["estimated_ms"]))
        self.worker.quote.abandon()
        self.worker.quote = None
        # The REPATH came by flood, so a longer route that was saved before it does not count:
        # the two relays it came through are the distance.
        self.worker = DirectedReplies()
        grants, args = self.repath_request(saved=(8, b"KLMNOPQR"))
        self.set_route(8, b"KLMNOPQR")
        quote = await self.request("quote", **args)
        self.assertTrue(quote["is_flood"] and quote["repath"], quote)
        self.assertEqual(quote["timeout_ms"], self.flood_wait(quote, 2))
        self.worker.quote.abandon()
        self.worker.quote = None
        # A longer route that the radio's own PATH has taught since the REPATH arrived does.
        self.worker = DirectedReplies()
        grants, args = self.repath_request(saved=(-1, b""))
        self.set_route(8, b"KLMNOPQR")
        quote = await self.request("quote", **args)
        self.assertTrue(quote["is_flood"] and quote["repath"], quote)
        self.assertEqual(quote["timeout_ms"], self.flood_wait(quote, 8))
        self.assertFalse(self.radio.wires)

    async def test_a_reply_flooded_first_is_flooded_once_more_when_no_receipt_comes_and_then_nothing_follows(self):
        for number, relays in enumerate((6, 12)):
            with self.subTest(relays=relays):
                self.radio.wires.clear()
                self.worker = DirectedReplies()
                stamp = 1900000000 + number
                grants, direct, fallback, again = self.far_request(relays, timestamp=stamp)
                source = direct["request_id"]
                first, handed = await self.reply_is_flooded_first(grants, direct, fallback)
                # The same words stand by as one more flood, for as long as the station told
                # the worker to wait for the first one's receipt, and ten seconds at least. The
                # quote says so, which is how the worker knows to keep the words.
                self.assertIs(first.get("flood_again"), True)
                self.assertIn(again["request_id"], grants.entries)
                self.assertEqual(first["timeout_ms"], self.flood_wait(first, relays))
                due = handed + max(ACK_FLOOR, first["timeout_ms"] / 1000)
                self.assertEqual(grants.recovery.retry_ready, due)
                if relays == 12:
                    self.assertGreater(due, handed + ACK_FLOOR + 5)
                with patch.object(PacketBuilder, "create_text_message", side_effect=AssertionError):
                    for moment in (handed, handed + ACK_FLOOR - 0.01, due - 0.01):
                        with self.at(moment):
                            self.assertEqual(await self.request("quote", **again),
                                             {"sent": False, "reason": "receipt pending"})
                with self.at(due):
                    # It says what the first flood said, with its timestamp, or nothing.
                    for other in (dict(text="Other words"), dict(timestamp=1900000030)):
                        reason = (await self.request("quote", **(again | other)))["reason"]
                        self.assertEqual(reason, "flood fallback unavailable")
                    second = await self.request("quote", **again)
                    self.assertTrue(second["is_flood"] and second["flood_fallback"], second)
                    self.assertEqual(second["route_hops"], 0)
                    self.assertNotIn("repath", second)
                    # Another attempt of the same message: its receipt cannot be taken for the first one's.
                    self.assertNotEqual(second["expected_ack"], first["expected_ack"])
                    self.assertEqual(second["timeout_ms"], first["timeout_ms"])
                    # Nothing follows a second transmission, and the quote does not say otherwise.
                    self.assertNotIn("flood_again", second)
                    self.assertFalse(grants.finished(source))
                    sent = await self.request("send", quote_token=second["quote_token"], **again)
                    self.assertTrue(sent["sent"] and sent["is_flood"] and sent["flood_fallback"], sent)
                    await self.settled()
                    # The reply has gone out twice. Whatever the person's radio still sends of the
                    # message is the same request from here on (finished in pilot_requests.py).
                    self.assertTrue(grants.finished(source))
                    # Each of the two is counted against the flood limits.
                    self.assertEqual(self.worker.floods, [(handed, self.peer), (due, self.peer)])
                    self.assertFalse((await self.request("send", quote_token=second["quote_token"], **again))["sent"])
                one, two = self.packets()
                for packet in (one, two):
                    self.assertEqual((packet.get_route_type(), packet.get_payload_type(), packet.get_path_hash_count()),
                                     (ROUTE_TYPE_FLOOD, PAYLOAD_TYPE_TXT_MSG, 0))
                self.assertEqual([self.opened(packet) for packet in (one, two)],
                                 [(stamp, 0, "Pong, relayed."), (stamp, 1, "Pong, relayed.")])
                self.assertEqual(set(grants.entries), {source, fallback["request_id"], again["request_id"]})
                await self.nothing_follows(grants, direct, fallback, again)

    async def test_the_second_flood_needs_room_in_the_flood_limits_as_the_first_did(self):
        grants, direct, fallback, again = self.far_request(6)
        ready = await self.waits_for_the_flood_to_settle(grants, direct, fallback)
        with self.at(ready):
            # Five earlier floods to this radio, which leave the ten-minute window eleven seconds from now.
            # One short of the limit, the reply is still flooded first, and with that the limit is reached.
            self.worker.floods = [(ready - FLOOD_WINDOW + 11, self.peer)] * (FLOODS_PER_PEER - 1)
            self.assertEqual((await self.request("quote", **direct))["reason"], "unknown route")
            first = await self.request("quote", **fallback)
            self.assertTrue((await self.request("send", quote_token=first["quote_token"], **fallback))["sent"])
            await self.settled()
            self.assertEqual(len(self.worker.floods), FLOODS_PER_PEER)
        due = grants.recovery.retry_ready
        self.assertEqual(due, ready + ACK_FLOOR)
        with self.at(due):
            # The receipt wait is over and no flood is left for this radio. Asking spends nothing.
            self.assertEqual(await self.request("quote", **again),
                             {"sent": False, "reason": "flood fallback unavailable"})
            self.assertIsNotNone(grants.available(again["request_id"]))
        with self.at(ready + 12):
            second = await self.request("quote", **again)
            self.assertTrue(second["is_flood"] and second["flood_fallback"], second)
            self.assertTrue((await self.request("send", quote_token=second["quote_token"], **again))["sent"])
            await self.settled()
            self.assertEqual(self.worker.floods, [(ready, self.peer), (ready + 12, self.peer)])
        self.assertEqual([self.opened(packet)[1] for packet in self.packets()], [0, 1])

    async def test_three_far_replies_without_a_receipt_use_up_one_radios_floods_and_the_next_goes_out_directed(self):
        # A far reply costs up to two of the six floods one radio may draw in ten minutes.
        self.assertEqual((FLOODS_PER_PEER, FLOODS_ALL), (6, 12))
        self.set_route(-1, b"")
        grants = RequestGrants()
        self.enterContext(patch("repeater.web.pilot_events.request_grants", return_value=grants))
        self.engine.tx_delay_factor = 0
        start = time.monotonic()
        for number in range(4):
            request_id = "%02x" % (0xd1 + number) * 32
            direct = dict(request_bound=True, linktest=True, request_id=request_id, text="Pong, relayed.",
                          timestamp=1900000000 + number)
            fallback = dict(direct, request_id=flood_fallback_id(request_id))
            again = dict(direct, request_id=flood_retry_id(request_id))
            arrived = start + 60 * number
            with self.at(arrived):
                self.assertTrue(grants.offer(request_id, self.through(6), saved=(-1, b"")))
            with self.at(arrived + SETTLE_MIN):
                answer = await self.request("quote", **direct)
                if number == 3:
                    break
                self.assertEqual(answer, {"sent": False, "reason": "unknown route"})
                first = await self.request("quote", **fallback)
                self.assertTrue((await self.request("send", quote_token=first["quote_token"], **fallback))["sent"])
                await self.settled()
            with self.at(grants.recovery.retry_ready):
                second = await self.request("quote", **again)
                self.assertTrue((await self.request("send", quote_token=second["quote_token"], **again))["sent"])
                await self.settled()
            self.assertEqual(len(self.worker.floods), 2 * (number + 1))
        # The fourth message in these minutes: no flood is left for this radio, so its reply is a directed packet.
        self.assertEqual((answer["is_flood"], answer["route_hops"]), (False, 6), answer)
        self.assertEqual((len(self.worker.floods), len(self.radio.wires)), (FLOODS_PER_PEER, FLOODS_PER_PEER))
        self.assertTrue(all(packet.get_route_type() == ROUTE_TYPE_FLOOD for packet in self.packets()))

    async def test_nothing_follows_a_flood_that_followed_a_directed_reply(self):
        # Directed, then one flood, then nothing: the second flood's id is never open for such a reply.
        shapes = (
            (dict(route="direct", hops=0, snr_db=12.5, rssi_dbm=-81), (0, b""), None, []),   # a clear neighbour
            (self.through(2), (-1, b""), None, self.way_back(self.through(2))),              # the way the DM came
            (self.through(5), (2, b"KL"), None, self.way_back(self.through(5))),             # not a route from before
            (self.through(2), (-1, b""), (3, b"KLM"), [b"K", b"L", b"M"]),                   # a route the radio taught
        )
        for number, (observation, saved, taught, hashes) in enumerate(shapes):
            with self.subTest(observation=observation, saved_route=saved[0], taught=taught):
                self.radio.wires.clear()
                self.worker = DirectedReplies()
                self.set_route(*saved)
                grants, direct, fallback = self.ping_request(observation, waited=False, saved=saved)
                stamp = direct["timestamp"] = fallback["timestamp"] = 1900000000 + number
                again = dict(direct, request_id=flood_retry_id(direct["request_id"]))
                if taught:
                    self.set_route(*taught)
                await self.flooded_dm_is_answered_directed_and_then_by_one_flood(grants, direct, fallback, hashes)
                directed, flood = self.packets()
                self.assertEqual([self.opened(packet)[:2] for packet in (directed, flood)], [(stamp, 0), (stamp, 1)])
                self.assertNotIn(again["request_id"], grants.entries)
                await self.nothing_follows(grants, direct, fallback, again)

    async def test_no_second_flood_stands_by_when_its_time_would_come_after_the_worker_has_given_the_reply_up(self):
        # The worker holds a reply for 75 s from the message's arrival and then drops it (WORKER_HOLD).
        # Six relays: a wait of ten seconds. Twelve relays: the longer wait that the station quotes.
        for number, (relays, waited, offered) in enumerate(((6, 64, True), (6, 66, False),
                                                            (12, 56, True), (12, 57, False))):
            with self.subTest(relays=relays, seconds_after_the_message=waited):
                self.radio.wires.clear()
                self.worker = DirectedReplies()
                grants, direct, fallback, again = self.far_request(relays, timestamp=1900000000 + number)
                arrived = grants.entries[direct["request_id"]].deadline - GRANT_SECONDS
                with self.at(arrived + waited):
                    self.assertEqual((await self.request("quote", **direct))["reason"], "unknown route")
                    first = await self.request("quote", **fallback)
                    self.assertTrue(first["is_flood"] and first["flood_fallback"], first)
                    self.assertTrue((await self.request("send", quote_token=first["quote_token"], **fallback))["sent"])
                    await self.settled()
                wait = max(ACK_FLOOR, first["timeout_ms"] / 1000)
                self.assertEqual(waited + wait <= WORKER_HOLD, offered)
                self.assertEqual(again["request_id"] in grants.entries, offered)
                if offered:
                    self.assertEqual(grants.recovery.retry_ready, arrived + waited + wait)
                else:
                    await self.nothing_follows(grants, direct, fallback, again)
                self.assertEqual(len(self.radio.wires), 1)

    async def test_a_flood_whose_handoff_fails_or_is_not_confirmed_is_followed_by_nothing_and_waited_for_by_nobody(self):
        # The worker is told that such a reply was not sent. It records that, repeats nothing and
        # waits for no receipt. A table that went on waiting took the person's later attempts for
        # repeats of a reply still on its way, with nothing on the air.
        router, injector = type(self.daemon.router), self.bridge._packet_injector
        inject = router.inject_packet

        async def breaks(self, packet, **kwargs):
            await inject(self, packet, **kwargs)                  # admitted, and on the air
            raise OSError("the injector failed after the transmission")

        for number, how in enumerate(("not confirmed", "failed")):
            with self.subTest(handoff=how):
                self.radio.wires.clear()
                self.worker = DirectedReplies()
                grants, direct, fallback, again = self.far_request(12, timestamp=1900000000 + number)
                source = direct["request_id"]
                ready = await self.waits_for_the_flood_to_settle(grants, direct, fallback)
                with self.at(ready):
                    self.assertEqual((await self.request("quote", **direct))["reason"], "unknown route")
                    first = await self.request("quote", **fallback)
                    self.assertIs(first.get("flood_again"), True)
                    if how == "failed":
                        with patch.object(router, "inject_packet", breaks):
                            # The companion's own injector, bound as the station binds it.
                            self.bridge._packet_injector = partial(self.daemon.router.inject_packet,
                                                                   **injector.keywords)
                            with self.assertRaises(OSError):
                                await self.request("send", quote_token=first["quote_token"], **fallback)
                        self.bridge._packet_injector = injector
                    else:
                        self.radio.reply = None                   # the driver does not confirm the transmission
                        result = await self.request("send", quote_token=first["quote_token"], **fallback)
                        self.radio.reply = {}
                        self.assertEqual(result, {"sent": False, "reason": "handoff unconfirmed"})
                    await self.settled()
                    # It may have gone out: it is counted, and the request is spent. Nothing stands
                    # by after it, and its receipt is waited for by nobody, long as the wait for a
                    # radio twelve relays away would have been.
                    self.assertEqual((len(self.radio.wires), len(self.worker.floods)), (1, 1))
                    self.assertNotIn(again["request_id"], grants.entries)
                    self.assertGreater(first["timeout_ms"], ACK_FLOOR * 1000)
                    self.assertEqual((grants.recovery.awaited, grants.recovery.awaited_until), (None, 0))
                    self.assertFalse(grants.unsettled(source) or grants.finished(source))
                await self.nothing_follows(grants, direct, fallback, again)
        # A second flood whose handoff is not confirmed: the reply has not gone out twice for
        # certain, so the message is not finished, and nothing is waited for either.
        self.radio.wires.clear()
        self.worker = DirectedReplies()
        grants, direct, fallback, again = self.far_request(6, timestamp=1900000009)
        source = direct["request_id"]
        first, handed = await self.reply_is_flooded_first(grants, direct, fallback)
        with self.at(handed + max(ACK_FLOOR, first["timeout_ms"] / 1000)):
            second = await self.request("quote", **again)
            self.radio.reply = None
            result = await self.request("send", quote_token=second["quote_token"], **again)
            self.assertEqual(result, {"sent": False, "reason": "handoff unconfirmed"})
            await self.settled()
            self.assertEqual((grants.recovery.awaited, grants.recovery.awaited_until), (None, 0))
            self.assertFalse(grants.unsettled(source) or grants.finished(source))
        self.assertEqual((len(self.radio.wires), len(self.worker.floods)), (2, 2))

    async def test_a_second_flood_that_the_worker_asks_for_is_still_to_come_while_the_transmitter_is_busy(self):
        # The worker asks for the second flood as soon as it may, and is put off for as long as
        # the transmitter is busy with other traffic. It asks again every second or so. A station
        # that stopped expecting the flood three seconds after it could first be asked for
        # answered the handset's next attempt as a request of its own, which took the place of
        # the reply that was still waiting.
        grants, direct, fallback, again = self.far_request(7)
        source = direct["request_id"]
        first, handed = await self.reply_is_flooded_first(grants, direct, fallback)
        due = handed + max(ACK_FLOOR, first["timeout_ms"] / 1000)
        self.assertEqual(grants.recovery.retry_until, due + RETRY_PATIENCE)
        with self.at(due - 1):
            # Asked for too early, it is not yet to be had. That moves nothing: it is expected
            # until three seconds after its time in any case.
            self.assertEqual(await self.request("quote", **again), {"sent": False, "reason": "receipt pending"})
            self.assertEqual(grants.recovery.retry_until, due + RETRY_PATIENCE)
        async with self.engine._tx_lock:
            for moment in (due, due + 2, due + 4.5, due + 7):
                with self.at(moment):
                    self.assertEqual(await self.request("quote", **again), {"sent": False, "reason": BUSY})
                    self.assertEqual(grants.recovery.retry_until, moment + RETRY_PATIENCE)
                    self.assertTrue(grants.unsettled(source))
        # The worker stops asking (a stop, the spacing between its replies). Three seconds later
        # the flood is expected no longer, and an attempt of the message is answered again.
        for moment, to_come in ((due + 7 + RETRY_PATIENCE, True), (due + 7 + RETRY_PATIENCE + 0.01, False)):
            with self.at(moment):
                self.assertEqual(grants.unsettled(source), to_come)
        self.assertEqual(len(self.radio.wires), 1)

    async def test_a_second_flood_that_the_worker_asks_for_is_still_to_come_while_a_later_attempt_holds_it_back(self):
        # The handset's next attempt comes by flood while the second flood is still to come, and
        # that flood waits for the attempt's repeaters: when the first flood's receipt wait is
        # over, the station goes on answering "receipt pending". The worker asks every second or
        # so, and after each of these asks the flood is expected for three seconds more, as it
        # is after an ask that a busy transmitter puts off. (They did not count: the station
        # stopped expecting the flood that it was holding back itself, and answered the
        # handset's attempt after that as a request of its own, which withdrew the flood.)
        grants, direct, fallback, again = self.far_request(13)
        source = direct["request_id"]
        first, handed = await self.reply_is_flooded_first(grants, direct, fallback)
        due = handed + max(ACK_FLOOR, first["timeout_ms"] / 1000)
        attempt = grants.entries[source].route.first + 23
        self.assertLess(attempt, due)                                 # thirteen relays: a wait of 19.9 s
        with self.at(attempt):
            grants.repeated(source, "e9" * 32, self.through(13))
        asks = (due, due + 1.1, due + 2.2, due + 3.3)
        for moment in asks:
            with self.at(moment):
                grants.heard_exchange()                               # a repeater's copy of that attempt
                self.assertEqual(await self.request("quote", **again), {"sent": False, "reason": "receipt pending"})
                self.assertEqual(grants.recovery.retry_until, moment + RETRY_PATIENCE)
                self.assertTrue(grants.unsettled(source))
        # The last of them came when the first flood's own receipt was waited for no longer.
        self.assertGreater(asks[-1], grants.recovery.awaited_until)
        # Should the worker ask no more (a stop, the spacing between its replies), the flood is
        # expected for three seconds from that ask, and no longer.
        over = asks[-1] + RETRY_PATIENCE
        for moment, to_come in ((over, True), (over + 0.01, False)):
            with self.at(moment):
                self.assertEqual(grants.unsettled(source), to_come)
        # The worker does ask again. When the repeaters have been quiet for long enough, the flood goes out.
        with self.at(grants.recovery.retry_ready):
            second = await self.request("quote", **again)
            self.assertTrue(second["is_flood"] and second["flood_fallback"], second)
            self.assertTrue((await self.request("send", quote_token=second["quote_token"], **again))["sent"])
            await self.settled()
        self.assertEqual([self.opened(packet)[:2] for packet in self.packets()], [(1900000000, 0), (1900000000, 1)])

        # Those three seconds are the second flood's alone. An ask for a reply's first flood that
        # is refused in the same words moves nothing, as before.
        async def refused(grants, fallback):
            before = dict(vars(grants.recovery))
            self.assertEqual(await self.request("quote", **fallback), {"sent": False, "reason": "receipt pending"})
            self.assertEqual(vars(grants.recovery), before)

        with self.subTest(first_flood="after a directed reply, while that reply's receipt may come"):
            self.set_route(1, b"R")
            grants, direct, fallback = self.ping_request()
            direct["timestamp"] = fallback["timestamp"] = 1900000001
            quote = await self.request("quote", **direct)
            self.assertTrue((await self.request("send", quote_token=quote["quote_token"], **direct))["sent"])
            await self.settled()
            await refused(grants, fallback)
        with self.subTest(first_flood="for a missing route, while the PATH exchange has its time"):
            grants, direct, fallback, _ = self.no_route_request(1000, timestamp=1900000002)
            with self.at(1001):
                self.assertEqual((await self.request("quote", **direct))["reason"], "unknown route")
                await refused(grants, fallback)

    async def test_the_pages_after_a_far_reply_are_directed_and_no_flood_ever_stands_by_for_one(self):
        from repeater.web.pilot_requests import follow_up_id
        # TOUR from seven relays away. Its introduction is flooded first. Its pages are not: a
        # follow-up never floods, and nothing is offered after one, whatever became of it.
        grants, direct, fallback, again = self.far_request(7)
        for args in (direct, fallback, again):
            args.pop("linktest")
        source = direct["request_id"]
        self.assertEqual(grants.offer_follow_ups(source), 4)
        first, handed = await self.reply_is_flooded_first(grants, direct, fallback)
        self.assertIn(again["request_id"], grants.entries)
        page_id = follow_up_id(source, 1)
        page = dict(request_bound=True, request_id=page_id, text="Tour page 1", timestamp=1900000005)
        # The flood's receipt is the one that is waited for (awaiting). A page's never is.
        waited = grants.recovery.awaited, grants.recovery.awaited_until
        self.assertEqual(waited[0], first["expected_ack"])
        with self.at(handed + 1):
            quote = await self.request("quote", **page)
            self.assertEqual((quote["is_flood"], quote["route_hops"]), (False, 7), quote)
            self.assertNotIn("flood_fallback", quote)
            self.assertTrue((await self.request("send", quote_token=quote["quote_token"], **page))["sent"])
            await self.settled()
        self.assertEqual((grants.recovery.awaited, grants.recovery.awaited_until), waited)
        flood, sent_page = self.packets()
        self.assertEqual((sent_page.get_route_type(), sent_page.get_path_hashes()),
                         (ROUTE_TYPE_DIRECT, self.way_back(self.through(7))))
        for derived in (flood_fallback_id(page_id), flood_retry_id(page_id)):
            self.assertNotIn(derived, grants.entries)
            for moment in (handed + 1, handed + 1 + ACK_FLOOR, handed + 60):
                with self.at(moment):
                    for words in (page, direct):
                        self.assertEqual(await self.request("quote", **dict(words, request_id=derived)),
                                         {"sent": False, "reason": "authenticated command consumed or expired"})
        # The reply's own second flood carries the reply's words or nothing: never a page's.
        with self.at(grants.recovery.retry_ready):
            self.assertEqual((await self.request("quote", **dict(page, request_id=again["request_id"])))["reason"],
                             "flood fallback unavailable")
            self.assertIsNotNone(grants.available(again["request_id"]))
        self.assertEqual((len(self.radio.wires), len(self.worker.floods)), (2, 1))

    async def test_the_first_floods_receipt_withdraws_the_second_flood_and_leaves_an_earlier_miss_as_it_was(self):
        grants, direct, fallback, again = self.request_on_the_subscription(self.through(6))
        # Directed replies to this handset that went without a receipt a moment ago, one in each of its tables.
        miss, other = (time.monotonic() - 5, 0x1111), (time.monotonic() - 7, 0x2222)
        grants.missed, self.sub.bot_dm_grants.missed = miss, other
        first, handed = await self.reply_is_flooded_first(grants, direct, fallback)
        self.assertIn(again["request_id"], grants.entries)
        # The handset's receipt for the flood comes back, as the radio reports it.
        self.assertTrue(await self.bridge._try_confirm_send(first["expected_ack"]))
        self.assertNotIn(again["request_id"], grants.entries)
        # The handset has its reply, and nothing of it is waited for any longer (awaiting). What
        # keeps its later attempts the same request from here on is that the message is
        # finished (pilot_requests.py).
        with self.at(handed + 1):
            self.assertFalse(grants.unsettled(direct["request_id"]))
        # The flood arrived. That says nothing about a directed route to this radio.
        self.assertEqual((grants.missed, self.sub.bot_dm_grants.missed), (miss, other))
        event = self.sub.queue.get_nowait()
        self.assertEqual((event["type"], event["tag"]), ("ack", first["expected_ack"]))
        due = handed + max(ACK_FLOOR, first["timeout_ms"] / 1000)
        for moment in (due, due + 30):
            with self.at(moment):
                for args in (direct, fallback, again):
                    self.assertEqual(await self.request("quote", **args),
                                     {"sent": False, "reason": "authenticated command consumed or expired"})
        self.assertEqual((len(self.radio.wires), len(self.worker.floods)), (1, 1))

    async def test_a_receipt_that_comes_while_the_first_flood_is_handed_over_leaves_no_second_flood(self):
        # A neighbour heard weakly: its receipt can be back before the handoff has returned.
        weak = dict(route="direct", hops=0, snr_db=1.0, rssi_dbm=-101)
        grants, direct, fallback, again = self.request_on_the_subscription(weak, saved=(0, b""))
        ready = await self.waits_for_the_flood_to_settle(grants, direct, fallback)
        confirmed = []
        with self.at(ready):
            self.assertEqual((await self.request("quote", **direct))["reason"], "unknown route")
            first = await self.request("quote", **fallback)
            self.assertTrue(first["is_flood"] and first["flood_fallback"], first)

            async def send_with_fast_ack(data):
                self.radio.wires.append(data)
                confirmed.append(await self.bridge._try_confirm_send(first["expected_ack"]))
                return {}

            self.radio.send = send_with_fast_ack
            self.assertTrue((await self.request("send", quote_token=first["quote_token"], **fallback))["sent"])
            await self.settled()
        self.assertEqual(confirmed, [True])
        self.assertNotIn(again["request_id"], grants.entries)
        for moment in (ready, ready + ACK_FLOOR, ready + 30):
            with self.at(moment):
                self.assertEqual(await self.request("quote", **again),
                                 {"sent": False, "reason": "authenticated command consumed or expired"})
        self.assertEqual((len(self.radio.wires), len(self.worker.floods)), (1, 1))

    async def test_the_first_floods_receipt_stops_a_second_flood_that_is_already_quoted(self):
        for number, during_handoff in enumerate((False, True)):
            with self.subTest(receipt_arrives="during the handoff" if during_handoff else "before the send"):
                self.radio.wires.clear()
                self.worker = DirectedReplies()
                grants, direct, fallback, again = self.request_on_the_subscription(self.through(6), number=number)
                first, handed = await self.reply_is_flooded_first(grants, direct, fallback)
                schedule = self.engine.schedule_retransmit

                async def late_receipt(*pos, **kwargs):
                    self.assertTrue(await self.bridge._try_confirm_send(first["expected_ack"]))
                    return await schedule(*pos, **kwargs)

                with self.at(grants.recovery.retry_ready):
                    second = await self.request("quote", **again)
                    self.assertTrue(second["is_flood"] and second["flood_fallback"], second)
                    if during_handoff:
                        with patch.object(self.engine, "schedule_retransmit", late_receipt):
                            result = await self.request("send", quote_token=second["quote_token"], **again)
                        self.assertEqual((result["sent"], result.get("untransmitted")), (False, True), result)
                    else:
                        self.assertTrue(await self.bridge._try_confirm_send(first["expected_ack"]))
                        result = await self.request("send", quote_token=second["quote_token"], **again)
                        self.assertFalse(result["sent"], result)
                    await self.settled()
                    self.assertNotIn(again["request_id"], grants.entries)
                    self.assertNotIn("quote_token", await self.request("quote", **again))
                self.assertEqual((len(self.radio.wires), len(self.worker.floods)), (1, 1))

    async def test_a_late_receipt_for_a_directed_reply_still_withdraws_every_flood_that_could_follow_it(self):
        grants, direct, fallback, again = self.request_on_the_subscription(self.through(2))
        ready = await self.waits_for_the_flood_to_settle(grants, direct, fallback)
        with self.at(ready):
            quote = await self.request("quote", **direct)
            self.assertEqual((quote["is_flood"], quote["route_hops"]), (False, 2), quote)
            self.assertTrue((await self.request("send", quote_token=quote["quote_token"], **direct))["sent"])
            await self.settled()
        due = grants.recovery.ready
        self.assertEqual(due, ready + max(ACK_FLOOR, quote["timeout_ms"] / 1000))
        # An older miss in the table of this handset's link tests.
        self.sub.bot_dm_grants.missed = (time.monotonic() - 30, 0x2222)
        with self.at(due + 2):
            # The wait is over and the flood could be asked for. Then the receipt comes after all.
            self.assertIsNotNone(grants.available(fallback["request_id"]))
            self.assertTrue(await self.bridge._try_confirm_send(quote["expected_ack"]))
            self.assertEqual((grants.recovery, grants.missed, self.sub.bot_dm_grants.missed), (None, None, None))
            for args in (fallback, again):
                self.assertNotIn(args["request_id"], grants.entries)
                self.assertEqual(await self.request("quote", **args),
                                 {"sent": False, "reason": "authenticated command consumed or expired"})
        self.assertEqual(len(self.radio.wires), 1)
        self.assertFalse(self.worker.floods)

    async def test_a_newer_dm_withdraws_the_second_flood_even_when_it_is_already_quoted(self):
        for number, quoted in enumerate((False, True)):
            with self.subTest(second_flood_quoted=quoted):
                self.radio.wires.clear()
                self.worker = DirectedReplies()
                grants, direct, fallback, again = self.far_request(timestamp=1900000000 + number)
                await self.reply_is_flooded_first(grants, direct, fallback)
                with self.at(grants.recovery.retry_ready):
                    if quoted:
                        second = await self.request("quote", **again)
                        self.assertTrue(second["is_flood"] and second["flood_fallback"], second)
                    self.assertTrue(grants.offer("ef" * 32))                 # the person writes again
                    for derived in (fallback["request_id"], again["request_id"]):
                        self.assertNotIn(derived, grants.entries)
                    if quoted:
                        result = await self.request("send", quote_token=second["quote_token"], **again)
                        self.assertFalse(result["sent"], result)
                    self.assertNotIn("quote_token", await self.request("quote", **again))
                self.assertEqual((len(self.radio.wires), len(self.worker.floods)), (1, 1))

    async def test_a_second_flood_that_never_reached_the_radio_can_be_asked_for_again_and_reopens_nothing_else(self):
        grants, direct, fallback, again = self.far_request(6)
        await self.reply_is_flooded_first(grants, direct, fallback)
        with self.at(grants.recovery.retry_ready):
            quote = await self.request("quote", **again)
            # The repeater transmitted something else since the quote: the send is turned away before the radio.
            self.engine.airtime_mgr.record_tx(50)
            declined = await self.request("send", quote_token=quote["quote_token"], **again)
            self.assertEqual(declined, {"sent": False, "reason": "local airtime changed", "untransmitted": True})
            self.assertEqual((len(self.radio.wires), len(self.worker.floods)), (1, 1))
            # The reply has had its first transmission: neither the directed packet nor the first flood is open again.
            for args in (direct, fallback):
                self.assertEqual(await self.request("quote", **args),
                                 {"sent": False, "reason": "authenticated command consumed or expired"})
            self.assertTrue(grants.claimed(direct["request_id"]) and grants.claimed(fallback["request_id"]))
            # The second flood is. A quote that expires unused does not spend it either.
            stale = await self.request("quote", **again)
            self.assertEqual((await self.request("quote", **again))["reason"], BUSY)
            self.worker.quote.deadline = 0
            fresh = await self.request("quote", **again)
            self.assertNotEqual(fresh["quote_token"], stale["quote_token"])
            self.assertFalse((await self.request("send", quote_token=stale["quote_token"], **again))["sent"])
            self.assertTrue((await self.request("send", quote_token=fresh["quote_token"], **again))["sent"])
            await self.settled()
        self.assertEqual([self.opened(packet)[:2] for packet in self.packets()], [(1900000000, 0), (1900000000, 1)])
        await self.nothing_follows(grants, direct, fallback, again)

    async def test_a_route_learned_after_the_first_flood_does_not_stop_the_second(self):
        # A DM that arrived as a directed packet from a radio whose last flood had come through
        # seven relays. Its reply could borrow that way back, but the borrowed relays have had
        # their time when the worker asks, and the station holds no route: the reply is flooded
        # after the route grace. That flood is the first transmission to a far radio.
        self.set_route(-1, b"")
        borrowed = tuple(bytes([0x31 + relay]) for relay in range(7))
        with self.at(1000):
            grants, direct, fallback = self.ping_request(dict(route="unknown", hops=None), waited=False,
                                                         saved=(-1, b""), recent_path=borrowed, path_until=1003)
        again = dict(direct, request_id=flood_retry_id(direct["request_id"]))
        with self.at(1004):
            self.assertEqual((await self.request("quote", **direct))["reason"], "unknown route")
        handed = grants.recovery.ready
        self.assertEqual((handed, grants.recovery.mirror), (1000 + ROUTE_GRACE, False))
        with self.at(handed):
            first = await self.request("quote", **fallback)
            self.assertTrue(first["is_flood"] and first["flood_fallback"], first)
            # The seven relays still say how far away the radio is.
            self.assertEqual(first["timeout_ms"], self.flood_wait(first, 7))
            self.assertIs(first.get("flood_again"), True)
            self.assertTrue((await self.request("send", quote_token=first["quote_token"], **fallback))["sent"])
            await self.settled()
        due = handed + max(ACK_FLOOR, first["timeout_ms"] / 1000)
        self.assertEqual(grants.recovery.retry_ready, due)
        # The radio's PATH teaches a route while the receipt is awaited. Before the first flood that
        # would have ended it ("direct route available"). The second transmission is a flood all the same.
        self.set_route(1, b"R")
        with self.at(due):
            second = await self.request("quote", **again)
            self.assertNotEqual(second.get("reason"), "direct route available")
            self.assertTrue(second["is_flood"] and second["flood_fallback"], second)
            self.assertEqual(second["timeout_ms"], self.flood_wait(second, 7))
            self.assertTrue((await self.request("send", quote_token=second["quote_token"], **again))["sent"])
            await self.settled()
        one, two = self.packets()
        self.assertEqual([(packet.get_route_type(), self.opened(packet)[1]) for packet in (one, two)],
                         [(ROUTE_TYPE_FLOOD, 0), (ROUTE_TYPE_FLOOD, 1)])
        saved_now = self.bridge.contacts.get_by_key(self.peer)
        self.assertEqual((saved_now.out_path_len, bytes(saved_now.out_path)), (1, b"R"))
        await self.nothing_follows(grants, direct, fallback, again)

    async def test_a_visitors_far_reply_is_flooded_first_and_once_more_from_that_visitors_own_opportunities(self):
        (a, b), table, _ = self.visitors(64, 128)
        grants, request_id = table[a.hex()], "cb" * 32
        for key in (a, b):
            self.bridge.contacts.update(Contact(public_key=key, out_path_len=-1))
        self.engine.tx_delay_factor = 0
        self.assertTrue(settled(grants, request_id, self.through(6), saved=(-1, b"")))
        first_id, second_id = flood_fallback_id(request_id), flood_retry_id(request_id)
        self.assertEqual((await self.visitor_request("quote", a, request_id=request_id))["reason"], "unknown route")
        handed = grants.recovery.ready
        with self.at(handed):
            first = await self.visitor_request("quote", a, request_id=first_id)
            self.assertTrue(first["is_flood"] and first["flood_fallback"], first)
            self.assertEqual(first["timeout_ms"], self.flood_wait(first, 6))
            self.assertTrue((await self.visitor_request("send", a, request_id=first_id,
                                                        quote_token=first["quote_token"]))["sent"])
            await self.settled()
            self.assertEqual((await self.visitor_request("quote", a, request_id=second_id))["reason"],
                             "receipt pending")
        due = grants.recovery.retry_ready
        self.assertEqual(due, handed + max(ACK_FLOOR, first["timeout_ms"] / 1000))
        with self.at(due):
            # Nobody else's key can ask for it, and the approved handset's scope cannot either.
            self.assertNotIn("quote_token", await self.visitor_request("quote", b, request_id=second_id))
            self.assertNotIn("quote_token", await self.request("quote", request_bound=True, request_id=second_id,
                                                               text="reply to a visitor"))
            second = await self.visitor_request("quote", a, request_id=second_id)
            self.assertTrue(second["is_flood"] and second["flood_fallback"], second)
            self.assertEqual(second["recipient_public_key"], a.hex())
            self.assertTrue((await self.visitor_request("send", a, request_id=second_id,
                                                        quote_token=second["quote_token"]))["sent"])
            await self.settled()
            # Two floods against this visitor's limit and the station's, and nothing more to ask for.
            self.assertEqual(self.worker.floods, [(handed, a), (due, a)])
            for derived in (request_id, first_id, second_id):
                self.assertEqual(await self.visitor_request("quote", a, request_id=derived),
                                 {"sent": False, "reason": "authenticated command consumed or expired"})
        reader = LocalIdentity(bytes([64]) + bytes(range(31)))
        self.assertEqual([(packet.get_route_type(), self.opened(packet, reader)) for packet in self.packets()],
                         [(ROUTE_TYPE_FLOOD, (1900000000, 0, "reply to a visitor")),
                          (ROUTE_TYPE_FLOOD, (1900000000, 1, "reply to a visitor"))])

    def no_route_request(self, arrived, *, timestamp=1900000000):
        """A DM that has just come as a directed packet, at this moment of the station's clocks, from
        a radio the station holds no route to. Returns what far_request returns."""
        self.set_route(-1, b"")
        with self.at(arrived):
            # pilot_events.py names no route for a packet that was not itself a flood.
            grants, direct, fallback = self.ping_request(dict(route="unknown", hops=None), waited=False,
                                                         saved=(-1, b""))
        direct["timestamp"] = fallback["timestamp"] = timestamp
        return grants, direct, fallback, dict(direct, request_id=flood_retry_id(direct["request_id"]))

    async def flood_stays_on_offer_for_the_missing_route(self, grants, direct, fallback, arrived):
        """The worker asks for the reply a second after the message: refused, with the flood on offer
        once the PATH exchange has had its time. From then on the radio is busy whenever the worker
        asks, so 22 s after the message the flood is still on offer and nothing has been spent."""
        with self.at(arrived + 1):
            self.assertEqual(await self.request("quote", **direct), {"sent": False, "reason": "unknown route"})
            self.assertEqual(await self.request("quote", **fallback), {"sent": False, "reason": "receipt pending"})
        self.assertEqual((grants.recovery.mirror, grants.recovery.ready), (False, arrived + ROUTE_GRACE))
        async with self.engine._tx_lock:
            for moment in (arrived + ROUTE_GRACE, arrived + 14, arrived + 22):
                with self.at(moment):
                    self.assertEqual(await self.request("quote", **direct),
                                     {"sent": False, "reason": "unknown route"})
                    self.assertEqual(await self.request("quote", **fallback), {"sent": False, "reason": BUSY})
        with self.at(arrived + 22):
            for args in (direct, fallback):
                self.assertIsNotNone(grants.available(args["request_id"]))
        self.assertFalse(grants.recovery.mirror)
        self.assertFalse(self.radio.wires or self.worker.floods)

    async def worker_asks(self, direct, fallback, start, end):
        """The worker's turns from start to end, a second apart, as mesh_edge/governor.py takes them:
        it asks for the reply, and for the flood when the reply was refused for want of a route. It
        sends what is quoted first.

        Returns the refusals of each turn before that, the quote, and the moment it was handed to the
        radio: (refusals, None, None) when the worker's time ran out with nothing quoted.
        """
        refusals = []
        for moment in range(start, end + 1):
            turn = []
            with self.at(moment):
                for args in (direct, fallback):
                    answer = await self.request("quote", **args)
                    if "quote_token" in answer:
                        sent = await self.request("send", quote_token=answer["quote_token"], **args)
                        self.assertTrue(sent["sent"], sent)
                        await self.settled()
                        if turn:
                            refusals.append(tuple(turn))
                        return refusals, answer, moment
                    turn.append(answer["reason"])
                    if answer["reason"] != "unknown route":
                        break
            refusals.append(tuple(turn))
        return refusals, None, None

    async def test_a_flood_offered_for_a_missing_route_is_sent_when_a_later_attempt_shows_a_far_radio(self):
        # The message came as a directed packet from a radio the station holds no route to. Its
        # reply was refused and the flood offered. Before the worker could take the flood, the
        # handset's next attempt arrived by flood. From then on the station refused the reply as
        # one that is flooded first, and the flood for the way back that the attempt had shown.
        # The worker went from the one to the other until its 75 s were over. Nothing was sent.
        dead_end = ("unknown route", "direct route available")
        for number, (came, taught, missed) in enumerate((
                (8, None, False),                  # the attempt came through eight relays
                (3, (7, b"KLMNOPQ"), False),       # through three, and the radio's PATH taught a route of seven
                (2, None, True))):                 # through two, to a radio whose last directed reply got no receipt
            with self.subTest(attempt_came_through=came, taught_route=taught and taught[0], missed=missed):
                self.radio.wires.clear()
                self.worker = DirectedReplies()
                stamp = 1900000000 + number
                grants, direct, fallback, again = self.no_route_request(1000, timestamp=stamp)
                source = direct["request_id"]
                if missed:
                    grants.missed = (990, 0x1234)
                await self.flood_stays_on_offer_for_the_missing_route(grants, direct, fallback, 1000)
                with self.at(1023):
                    grants.repeated(source, "e9" * 32, self.through(came))
                if taught:
                    self.set_route(*taught)
                refusals, quote, handed = await self.worker_asks(direct, fallback, 1024, 1000 + WORKER_HOLD)
                self.assertNotIn(dead_end, refusals)
                self.assertIsNotNone(quote, refusals)
                self.assertTrue(quote["is_flood"] and quote["flood_fallback"], quote)
                # The reply waited while the repeaters were busy with the attempt, as after any flooded
                # DM. Then it was refused once more, and this time the flood was there to be taken.
                self.assertEqual((refusals, handed), ([(BUSY,)] * 3 + [("unknown route",)], 1023 + SETTLE_MIN))
                self.assertEqual((grants.recovery.mirror, grants.recovery.ready), (True, handed))
                (packet,) = self.packets()
                self.assertEqual((packet.get_route_type(), packet.get_path_hash_count()), (ROUTE_TYPE_FLOOD, 0))
                self.assertEqual(self.opened(packet), (stamp, 0, "Pong, relayed."))
                self.assertEqual(self.worker.floods, [(handed, self.peer)])
                # Its receipt is awaited by the distance that the attempt or the taught route showed.
                relays = max(came, taught[0] if taught else 0)
                self.assertEqual(quote["timeout_ms"], self.flood_wait(quote, relays))
                # It was the reply's first transmission. To a far radio the same words stand by
                # once more, and then nothing. Nothing stands by for the near one.
                far = relays >= FAR_RELAYS
                self.assertEqual(quote.get("flood_again"), True if far else None)
                self.assertEqual(again["request_id"] in grants.entries, far)
                if far:
                    due = handed + max(ACK_FLOOR, quote["timeout_ms"] / 1000)
                    self.assertEqual(grants.recovery.retry_ready, due)
                    with self.at(due):
                        second = await self.request("quote", **again)
                        self.assertTrue(second["is_flood"] and second["flood_fallback"], second)
                        self.assertTrue((await self.request("send", quote_token=second["quote_token"], **again))["sent"])
                        await self.settled()
                self.assertEqual([(packet.get_route_type(), self.opened(packet)[:2]) for packet in self.packets()],
                                 [(ROUTE_TYPE_FLOOD, (stamp, attempt)) for attempt in range(1 + far)])
                await self.nothing_follows(grants, direct, fallback, again)

    async def test_a_flood_that_still_waits_for_the_path_exchange_is_sent_when_the_next_attempt_shows_a_far_radio(self):
        # The same with no busy radio between. The handset's next attempt follows the message at
        # once, while the flood offered for the missing route still waits for the PATH exchange
        # (ROUTE_GRACE). As the flood in place of the directed packet it waits for that attempt's
        # repeaters and for nothing else: it goes out a second before the PATH exchange's time is up.
        grants, direct, fallback, again = self.no_route_request(1000)
        source = direct["request_id"]
        with self.at(1001):
            self.assertEqual(await self.request("quote", **direct), {"sent": False, "reason": "unknown route"})
            self.assertEqual(await self.request("quote", **fallback), {"sent": False, "reason": "receipt pending"})
            grants.repeated(source, "e9" * 32, self.through(8))
        self.assertEqual((grants.recovery.mirror, grants.recovery.ready), (False, 1000 + ROUTE_GRACE))
        refusals, quote, handed = await self.worker_asks(direct, fallback, 1002, 1000 + WORKER_HOLD)
        self.assertNotIn(("unknown route", "direct route available"), refusals)
        self.assertIsNotNone(quote, refusals)
        self.assertTrue(quote["is_flood"] and quote["flood_fallback"], quote)
        self.assertEqual((refusals, handed), ([(BUSY,)] * 3 + [("unknown route",)], 1001 + SETTLE_MIN))
        self.assertLess(handed, 1000 + ROUTE_GRACE)
        self.assertEqual((grants.recovery.mirror, grants.recovery.ready), (True, handed))
        (packet,) = self.packets()
        self.assertEqual((packet.get_route_type(), packet.get_path_hash_count()), (ROUTE_TYPE_FLOOD, 0))
        self.assertEqual(self.opened(packet), (1900000000, 0, "Pong, relayed."))
        self.assertEqual(self.worker.floods, [(handed, self.peer)])
        self.assertEqual(quote["timeout_ms"], self.flood_wait(quote, 8))
        # The reply's first transmission: the same words stand by once more.
        self.assertEqual(grants.recovery.retry_ready, handed + max(ACK_FLOOR, quote["timeout_ms"] / 1000))
        self.assertIn(again["request_id"], grants.entries)

    async def test_a_flood_offered_for_a_missing_route_still_yields_to_a_short_way_back_that_shows_later(self):
        # As it always did. The next attempt comes by flood through fewer than six relays, or the
        # radio's PATH teaches a short route: the reply is quoted as a directed packet, and the
        # flood follows it only when no receipt comes.
        for number, (came, taught, hashes) in enumerate((
                (3, None, self.way_back(self.through(3))),      # the way the attempt came
                (3, (2, b"KL"), [b"K", b"L"]),                  # the route the radio's PATH taught
                (8, (2, b"KL"), [b"K", b"L"]))):                # however far the attempt itself came
            with self.subTest(attempt_came_through=came, taught_route=taught and taught[0]):
                self.radio.wires.clear()
                self.worker = DirectedReplies()
                stamp = 1900000000 + number
                grants, direct, fallback, again = self.no_route_request(1000, timestamp=stamp)
                source = direct["request_id"]
                await self.flood_stays_on_offer_for_the_missing_route(grants, direct, fallback, 1000)
                with self.at(1023):
                    grants.repeated(source, "e9" * 32, self.through(came))
                if taught:
                    self.set_route(*taught)
                refusals, quote, handed = await self.worker_asks(direct, fallback, 1024, 1000 + WORKER_HOLD)
                self.assertEqual((refusals, handed), ([(BUSY,)] * 3, 1023 + SETTLE_MIN))
                self.assertEqual((quote["is_flood"], quote["route_hops"]), (False, len(hashes)), quote)
                self.assertNotIn("flood_fallback", quote)
                self.assertFalse(grants.recovery.mirror)
                (packet,) = self.packets()
                self.assertEqual((packet.get_route_type(), packet.get_path_hashes()), (ROUTE_TYPE_DIRECT, hashes))
                self.assertEqual(self.opened(packet), (stamp, 0, "Pong, relayed."))
                self.assertFalse(self.worker.floods)
                # The flood now stands by behind the directed reply, for that reply's receipt wait.
                due = handed + max(ACK_FLOOR, quote["timeout_ms"] / 1000)
                self.assertEqual(grants.recovery.ready, due)
                with self.at(due - 0.01):
                    self.assertEqual(await self.request("quote", **fallback),
                                     {"sent": False, "reason": "receipt pending"})
                with self.at(due):
                    resend = await self.request("quote", **fallback)
                    self.assertTrue(resend["is_flood"] and resend["flood_fallback"], resend)
                    self.assertTrue((await self.request("send", quote_token=resend["quote_token"], **fallback))["sent"])
                    await self.settled()
                self.assertEqual([(packet.get_route_type(), self.opened(packet)[:2]) for packet in self.packets()],
                                 [(ROUTE_TYPE_DIRECT, (stamp, 0)), (ROUTE_TYPE_FLOOD, (stamp, 1))])
                self.assertNotIn(again["request_id"], grants.entries)
                await self.nothing_follows(grants, direct, fallback, again)

    async def test_a_flood_first_offered_for_a_missing_route_is_waited_for_as_long_as_any_flood_in_its_place(self):
        # The worker's own count of floods can be full when the station's is not, and then it
        # never asks for the flood. The reply goes out as a directed packet after all, along the
        # way the attempt came: MIRROR_PATIENCE after the flood became the one in its place, and
        # not after it was first offered for the missing route, which is long past by then.
        grants, direct, fallback, again = self.no_route_request(1000)
        source = direct["request_id"]
        await self.flood_stays_on_offer_for_the_missing_route(grants, direct, fallback, 1000)
        with self.at(1023):
            grants.repeated(source, "e9" * 32, self.through(8))
        made = 1023 + SETTLE_MIN
        self.assertGreater(made, 1000 + ROUTE_GRACE + MIRROR_PATIENCE)
        with patch.object(PacketBuilder, "create_text_message", side_effect=AssertionError):
            for moment in (made, made + 1, made + MIRROR_PATIENCE):
                with self.at(moment):
                    self.assertEqual(await self.request("quote", **direct), {"sent": False, "reason": "unknown route"})
        self.assertEqual((grants.recovery.mirror, grants.recovery.ready), (True, made))
        with self.at(made + MIRROR_PATIENCE + 0.01):
            quote = await self.request("quote", **direct)
            self.assertEqual((quote["is_flood"], quote["route_hops"]), (False, 8), quote)
            # The flood that stood in its place is withdrawn. A directed reply has its flood after it.
            self.assertNotIn(fallback["request_id"], grants.entries)
            self.assertTrue((await self.request("send", quote_token=quote["quote_token"], **direct))["sent"])
            await self.settled()
            self.assertEqual((await self.request("quote", **fallback))["reason"], "receipt pending")
        (packet,) = self.packets()
        self.assertEqual((packet.get_route_type(), packet.get_path_hashes()),
                         (ROUTE_TYPE_DIRECT, self.way_back(self.through(8))))
        self.assertFalse(self.worker.floods)

    async def test_far_reply_goes_out_as_a_directed_packet_when_the_table_has_no_place_for_its_flood(self):
        # The table holds 128 opportunities (pilot_requests.py). A far message that took the last
        # place got no flood, and its reply was refused all the same ("unknown route") for as
        # long as the worker asked: no answer at all. It is quoted as a directed packet now, as
        # it is when the flood limits have no room.
        hashes = self.way_back(self.through(6))
        for number, (others, flooded) in enumerate(((127, False), (126, True))):
            with self.subTest(other_requests=others):
                self.radio.wires.clear()
                self.worker = DirectedReplies()
                self.set_route(-1, b"")
                grants, request_id = RequestGrants(), "e1" * 32
                with self.at(1000):
                    for other in range(others):
                        self.assertTrue(grants.offer(f"{other:064x}"))
                    self.assertTrue(grants.offer(request_id, self.through(6), saved=(-1, b"")))
                self.enterContext(patch("repeater.web.pilot_events.request_grants", return_value=grants))
                self.engine.tx_delay_factor = 0
                stamp = 1900000000 + number
                direct = dict(request_bound=True, linktest=True, request_id=request_id, text="Pong, relayed.",
                              timestamp=stamp)
                fallback = dict(direct, request_id=flood_fallback_id(request_id))
                self.assertTrue(self.worker.flood_room(self.peer))
                with self.at(1000 + SETTLE_MIN):
                    answer = await self.request("quote", **direct)
                    if flooded:
                        # One place is left, and the flood takes it, as usual.
                        self.assertEqual(answer, {"sent": False, "reason": "unknown route"})
                        self.assertTrue(grants.recovery.mirror)
                        answer = await self.request("quote", **fallback)
                        self.assertTrue(answer.get("is_flood") and answer.get("flood_fallback"), answer)
                    else:
                        self.assertEqual((answer.get("is_flood"), answer.get("route_hops")), (False, 6), answer)
                        self.assertNotIn("flood_fallback", answer)
                        self.assertFalse(grants.recovery.mirror)
                        self.assertNotIn(fallback["request_id"], grants.entries)
                    args = fallback if flooded else direct
                    self.assertTrue((await self.request("send", quote_token=answer["quote_token"], **args))["sent"])
                    await self.settled()
                self.assertEqual(len(grants.entries), 128)
                (packet,) = self.packets()
                if flooded:
                    self.assertEqual((packet.get_route_type(), packet.get_path_hash_count()), (ROUTE_TYPE_FLOOD, 0))
                else:
                    self.assertEqual((packet.get_route_type(), packet.get_path_hashes()), (ROUTE_TYPE_DIRECT, hashes))
                self.assertEqual(self.opened(packet), (stamp, 0, "Pong, relayed."))
                self.assertEqual(len(self.worker.floods), int(flooded))

    async def test_a_far_replys_second_flood_that_goes_out_late_waits_only_until_70_seconds_after_the_message(self):
        # Nothing follows a reply's second transmission, so its receipt wait decides only what is
        # recorded. Until that wait ends the worker sends nothing else, and it drops a visitor's
        # reply that has waited 75 s (WORKER_HOLD). Twelve relays: by distance the wait is 18.4 s.
        self.assertEqual(HOLD_SECONDS, 70)
        for number, (first_after, second_after, wait) in enumerate((
                (4, None, "by distance"),     # asked for as soon as it may be, 22 s after the message
                (4, 52, 18000),               # the worker asked late: 18 s are left of the seventy
                (40, 60, 10000),              # the first flood itself went out late: 10 s are left
                (40, 69, "the firmware's"),   # one second is left, less than the firmware itself would wait
                (56, None, "the firmware's"))):   # it may be asked for 74.4 s after the message
            with self.subTest(first_flood_after=first_after, second_flood_after=second_after):
                self.radio.wires.clear()
                self.worker = DirectedReplies()
                stamp = 1900000000 + number
                with self.at(1000):
                    grants, direct, fallback, again = self.far_request(12, timestamp=stamp)
                handed = 1000 + first_after
                with self.at(handed):
                    self.assertEqual((await self.request("quote", **direct))["reason"], "unknown route")
                    first = await self.request("quote", **fallback)
                    self.assertTrue(first["is_flood"] and first["flood_fallback"], first)
                    self.assertTrue((await self.request("send", quote_token=first["quote_token"], **fallback))["sent"])
                    await self.settled()
                # The first flood's own wait is by distance whenever it goes out, and the second
                # flood may be asked for when that wait is over.
                by_distance = self.flood_wait(first, 12)
                firmware = calc_flood_timeout_ms(first["estimated_ms"])
                self.assertEqual(first["timeout_ms"], by_distance)
                self.assertTrue(firmware < 10000 < 18000 < by_distance, (firmware, by_distance))
                due = handed + by_distance / 1000
                self.assertEqual(grants.recovery.retry_ready, due)
                asked = due if second_after is None else 1000 + second_after
                self.assertGreaterEqual(asked, due)
                with self.at(asked):
                    second = await self.request("quote", **again)
                    self.assertTrue(second["is_flood"] and second["flood_fallback"], second)
                    self.assertEqual(second["estimated_ms"], first["estimated_ms"])
                    self.assertEqual(second["timeout_ms"],
                                     {"by distance": by_distance, "the firmware's": firmware}.get(wait, wait))
                    sent = await self.request("send", quote_token=second["quote_token"], **again)
                    self.assertTrue(sent["sent"], sent)
                    self.assertEqual(sent["timeout_ms"], second["timeout_ms"])
                    await self.settled()
                self.assertEqual([(packet.get_route_type(), self.opened(packet)[:2]) for packet in self.packets()],
                                 [(ROUTE_TYPE_FLOOD, (stamp, 0)), (ROUTE_TYPE_FLOOD, (stamp, 1))])

    async def test_the_flood_after_a_late_directed_reply_waits_only_until_70_seconds_after_the_message(self):
        # The one flood after a directed reply is a second transmission as well.
        shapes = (
            # A DM that came as a directed packet from a radio whose saved route is twelve relays long.
            (dict(route="unknown", hops=None), (12, b"KLMNOPQRSTUV"), 12),
            # A flooded DM through five relays, whose reply goes back the way it came first.
            (self.through(5), (-1, b""), 5),
        )
        for number, (shape, reply_after, flood_after, wait) in enumerate((
                (0, 1, None, "by distance"),      # everything in its time: by distance, 18.4 s
                (0, 50, 62, 8000),                # the directed reply went out late: 8 s are left of the seventy
                (0, 58, 70, "the firmware's"),    # none are left
                (1, 4, None, "by distance"),      # 8 s for five relays
                (1, 54, None, 6000))):            # the flood may be asked for 64 s after the message
            observation, saved, relays = shapes[shape]
            with self.subTest(relays=relays, directed_reply_after=reply_after, flood_after=flood_after):
                self.radio.wires.clear()
                self.worker = DirectedReplies()
                self.set_route(*saved)
                stamp = 1900000000 + number
                with self.at(1000):
                    grants, direct, fallback = self.ping_request(observation, waited=False, saved=saved)
                direct["timestamp"] = fallback["timestamp"] = stamp
                handed = 1000 + reply_after
                with self.at(handed):
                    quote = await self.request("quote", **direct)
                    self.assertEqual((quote["is_flood"], quote["route_hops"]), (False, relays), quote)
                    # A directed reply's own wait is the firmware's for its route, as it always was.
                    self.assertEqual(quote["timeout_ms"],
                                     calc_direct_timeout_ms_for_hops(quote["estimated_ms"], relays))
                    self.assertTrue((await self.request("send", quote_token=quote["quote_token"], **direct))["sent"])
                    await self.settled()
                due = handed + max(ACK_FLOOR, quote["timeout_ms"] / 1000)
                self.assertEqual(grants.recovery.ready, due)
                asked = due if flood_after is None else 1000 + flood_after
                self.assertGreaterEqual(asked, due)
                with self.at(asked):
                    resend = await self.request("quote", **fallback)
                    self.assertTrue(resend["is_flood"] and resend["flood_fallback"], resend)
                    by_distance = self.flood_wait(resend, relays)
                    firmware = calc_flood_timeout_ms(resend["estimated_ms"])
                    if type(wait) is int:
                        self.assertTrue(firmware < wait < by_distance, (firmware, wait, by_distance))
                    self.assertEqual(resend["timeout_ms"],
                                     {"by distance": by_distance, "the firmware's": firmware}.get(wait, wait))
                    sent = await self.request("send", quote_token=resend["quote_token"], **fallback)
                    self.assertTrue(sent["sent"], sent)
                    self.assertEqual(sent["timeout_ms"], resend["timeout_ms"])
                    await self.settled()
                self.assertEqual([(packet.get_route_type(), self.opened(packet)[:2]) for packet in self.packets()],
                                 [(ROUTE_TYPE_DIRECT, (stamp, 0)), (ROUTE_TYPE_FLOOD, (stamp, 1))])

    async def test_a_first_transmission_that_goes_out_late_still_waits_for_its_receipt_by_distance(self):
        # The bound is for a transmission that nothing follows. A first flood's wait is also what
        # its second flood is offered by. Cut to what is left of the seventy seconds, it would
        # put a second flood on offer behind a first one that went out 57 s after the message,
        # for a time when the worker has long given the reply up (WORKER_HOLD).
        for number, (waited, offered) in enumerate(((56, True), (57, False), (66, False), (72, False))):
            with self.subTest(first_flood_after=waited):
                self.radio.wires.clear()
                self.worker = DirectedReplies()
                with self.at(1000):
                    grants, direct, fallback, again = self.far_request(12, timestamp=1900000000 + number)
                with self.at(1000 + waited):
                    self.assertEqual((await self.request("quote", **direct))["reason"], "unknown route")
                    first = await self.request("quote", **fallback)
                    self.assertTrue(first["is_flood"] and first["flood_fallback"], first)
                    sent = await self.request("send", quote_token=first["quote_token"], **fallback)
                    self.assertTrue(sent["sent"], sent)
                    await self.settled()
                by_distance = self.flood_wait(first, 12)
                # Longer than what is left of the seventy seconds, each time.
                self.assertGreater(by_distance, (HOLD_SECONDS - waited) * 1000)
                self.assertEqual((first["timeout_ms"], sent["timeout_ms"]), (by_distance, by_distance))
                # And the worker's 75 s decide about the second flood by that wait, as before.
                self.assertEqual(waited + by_distance / 1000 <= WORKER_HOLD, offered)
                self.assertEqual(again["request_id"] in grants.entries, offered)
                if offered:
                    self.assertEqual(grants.recovery.retry_ready, 1000 + waited + by_distance / 1000)
                self.assertEqual(len(self.radio.wires), 1)
        # The route check's reply follows nothing, and nothing follows it: by distance to the end
        # of its opportunity. Its REPATH came through two relays, and the radio's own PATH has
        # taught a route of eight since, which is the distance that counts.
        self.worker = DirectedReplies()
        with self.at(1000):
            grants, args = self.repath_request(saved=(-1, b""))
        self.set_route(8, b"KLMNOPQR")
        for waited in (0, HOLD_SECONDS - 1, HOLD_SECONDS, WORKER_HOLD, GRANT_SECONDS - 1):
            with self.subTest(route_check_after=waited), self.at(1000 + waited):
                quote = await self.request("quote", **args)
                self.assertTrue(quote.get("is_flood") and quote.get("repath"), quote)
                # Given back unused, to be asked for again at the next moment.
                self.worker.quote.abandon()
                self.worker.quote = None
                self.assertEqual(quote["timeout_ms"], self.flood_wait(quote, 8))
                self.assertGreater(quote["timeout_ms"], calc_flood_timeout_ms(quote["estimated_ms"]))

    async def test_only_the_floods_of_a_reply_flooded_first_to_a_far_radio_are_waited_for_as_their_quotes_said(self):
        # A handset that hears no receipt sends its message again, about 23, 35 and 46 s after
        # the first time. While a flood of a reply that was flooded first to a far radio waits
        # for its receipt, such an attempt is the same request (unsettled in pilot_requests.py):
        # answered again, it would cost that radio two more floods. So the table is told of each
        # such flood that the radio admits, and counts as the worker does: from the handoff, the
        # packet's time on the air and the wait that the quote named, ten seconds at least, and
        # RETRY_PATIENCE for the worker to settle the reply. No other transmission is waited
        # for: when a directed reply and the flood after it have gone out, an attempt of the
        # message is answered again, as it always was. (With every transmission waited for, a
        # handset that had got neither of the two and was still trying at 35 s was answered
        # again later than before, or not at all.)
        async def transmitted(grants, args, quoted, handed, waited_for=True):
            """Quoted at one moment and handed to the radio at another. Returns the quote.
            waited_for: whether the table is to wait for this transmission's receipt."""
            with self.at(quoted):
                quote = await self.request("quote", **args)
                self.assertIn("quote_token", quote)
            with self.at(handed):
                sent = await self.request("send", quote_token=quote["quote_token"], **args)
                self.assertTrue(sent["sent"], sent)
                await self.settled()
            # The worker follows its quote. A wait that was cut to what is left of the seventy
            # seconds is not worked out again at the send, some seconds later, for the answer
            # or for the table.
            self.assertEqual(sent["timeout_ms"], quote["timeout_ms"])
            if waited_for:
                self.assertEqual(grants.recovery.awaited, quote["expected_ack"])
                self.assertAlmostEqual(grants.recovery.awaited_until, handed + quote["estimated_ms"] / 1000
                                       + max(ACK_FLOOR, quote["timeout_ms"] / 1000) + RETRY_PATIENCE)
            else:
                self.assertEqual((grants.recovery.awaited, grants.recovery.awaited_until), (None, 0))
            return quote
        # A radio twelve relays away: a flood in place of the directed packet, and one more.
        with self.at(1000):
            grants, direct, fallback, again = self.far_request(12)
        source = direct["request_id"]
        with self.at(1004):
            self.assertEqual((await self.request("quote", **direct))["reason"], "unknown route")
        self.assertEqual((grants.recovery.awaited, grants.recovery.awaited_until), (None, 0))
        first = await transmitted(grants, fallback, 1004, 1004)
        self.assertEqual(first["timeout_ms"], self.flood_wait(first, 12))             # by distance: 18.4 s
        waited = grants.recovery.awaited, grants.recovery.awaited_until
        # The worker asks for the second flood late, with 18 s left of the seventy. The
        # transmitter turns the packet away when its turn comes, because the contact's route
        # changed meanwhile. Nothing went out, and nothing else is waited for.
        with self.at(1052):
            quote = await self.request("quote", **again)
            schedule = self.engine.schedule_retransmit
            async def route_changes(*args, **kwargs):
                self.set_route(2, b"KL")
                return await schedule(*args, **kwargs)
            with patch.object(self.engine, "schedule_retransmit", route_changes):
                declined = await self.request("send", quote_token=quote["quote_token"], **again)
            self.assertEqual((declined["reason"], declined["untransmitted"]), ("declined before transmit", True))
            self.set_route(-1, b"")
        self.assertEqual((grants.recovery.awaited, grants.recovery.awaited_until), waited)
        # Asked for again, and sent four seconds after its quote, when 14 s are left.
        second = await transmitted(grants, again, 1052, 1056)
        self.assertEqual(second["timeout_ms"], 18000)
        self.assertEqual((len(self.radio.wires), len(self.worker.floods)), (2, 2))
        # The table waits for that flood's receipt until the worker has settled it, 77 s after
        # the message, and no longer.
        over = 1056 + second["estimated_ms"] / 1000 + 18 + RETRY_PATIENCE
        for moment, waiting in ((over - 0.01, True), (over + 0.01, False)):
            with self.at(moment):
                self.assertEqual(grants.unsettled(source), waiting, moment)
        # A message that came as a directed packet over a saved route of twelve relays: a
        # directed reply, whose wait is the firmware's for that route, and one flood after it.
        # That flood is asked for late as well, with 15 s left, and sent three seconds later.
        # Far away as that radio is, the table waits for neither receipt.
        self.set_route(12, b"KLMNOPQRSTUV")
        with self.at(2000):
            grants, direct, fallback = self.ping_request(dict(route="unknown", hops=None), waited=False,
                                                         saved=(12, b"KLMNOPQRSTUV"))
        direct["timestamp"] = fallback["timestamp"] = 1900000001
        directed = await transmitted(grants, direct, 2001, 2001, waited_for=False)
        self.assertEqual((directed["is_flood"], directed["route_hops"]), (False, 12), directed)
        self.assertGreater(directed["timeout_ms"], ACK_FLOOR * 1000)
        with self.at(2054):
            # As it always was: the same request for as long as its flood is still to come,
            self.assertTrue(grants.unsettled(direct["request_id"]))
        flood = await transmitted(grants, fallback, 2055, 2058, waited_for=False)
        self.assertEqual((flood["is_flood"], flood["timeout_ms"]), (True, 15000), flood)
        with self.at(2058):
            # and no longer once that flood has gone out.
            self.assertFalse(grants.unsettled(direct["request_id"]))

    async def test_repath_router_rejects_channel_packets_even_with_permissive_guard(self):
        from repeater.web.bot_events import BOT_KEY
        channel = PacketBuilder.create_group_datagram(
            "#bot", self.bridge._identity, REPATH_REPLY, "console", [{"name": "#bot", "secret": BOT_KEY}])
        inject = self.bridge._packet_injector
        self.assertFalse(await inject(channel, wait_for_ack=False, repath_guard=lambda pkt: True))
        self.assertFalse(self.radio.wires)

    async def test_bot_channel_grant_send_one_decryptable_addressed_datagram(self):
        from repeater.web.bot_reply import BotReplies
        from repeater.web.bot_events import BOT_KEY, BotIngress
        from repeater.web.pilot_events import _sessions

        sub = SimpleNamespace(name="console", bridge=self.bridge, overflow=asyncio.Event())
        sub.bot = BotIngress(sub, "#bot", [])
        worker = BotReplies()
        req = "ac"*32
        key = id(self.bridge), self.peer.hex()
        body = dict(companion_name="console", request_id=req, operation="quote",
                    text="@[Joe] Online.", timestamp=1900000000)
        async def call(**changes):
            return await worker.process(self.daemon, self.bridge, body | changes, self.sender, self.peer)
        def offer():
            sub.bot.grants[req] = ("@[Joe] ", time.monotonic()+30)

        with patch.dict(_sessions,{key:sub}):
            self.assertFalse((await call())["sent"])
            offer()
            self.assertNotIn("quote_token", await call(text="@[Other] Online."))
            offer()
            self.assertNotIn("quote_token", await call(channel="#other"))
            q = await call()
            self.assertEqual((q["sent"],q["is_flood"],q["channel"]), (False,True,"#bot"))
            self.assertFalse(self.radio.wires)
            sent = await call(operation="send",quote_token=q["quote_token"])
            self.assertTrue(sent["sent"],sent)
            self.assertFalse((await call(operation="send",quote_token=q["quote_token"]))["sent"])
            self.assertNotIn("quote_token",await call())
        self.assertEqual(len(self.radio.wires),1)
        pkt = Packet()
        pkt.read_from(self.radio.wires[0])
        self.assertEqual(pkt.get_route_type(),1)
        self.assertEqual(pkt.get_payload_type(),5)
        self.assertEqual(pkt.get_path_hash_count(),0)
        text = CryptoUtils.mac_then_decrypt(BOT_KEY, BOT_KEY.ljust(32,b"\0"),bytes(pkt.payload[1:]))
        self.assertEqual(text[5:].rstrip(b"\0"),b"console: @[Joe] Online.")

    async def test_bot_channel_unconfirmed_send_has_no_retry_or_flood_to_other_slots(self):
        from repeater.web.bot_reply import BotReplies
        worker = BotReplies()
        req = "ff"*32
        args = dict(operation="quote", companion_name="console", timestamp=1800000000,
                    request_id=req, text="@[Sam] Online.")
        grants = SimpleNamespace(claim_channel=lambda rid, text: time.monotonic()+20)
        with patch("repeater.web.bot_reply.bot_channel_grants", return_value=grants):
            q = await worker.process(self.daemon,self.bridge,args,self.sender,self.peer)
            self.radio.reply = None
            result = await worker.process(self.daemon,self.bridge,args | {
                "operation":"send","quote_token":q["quote_token"]},self.sender,self.peer)
            self.assertFalse(result["sent"], result)
            self.assertEqual(len(self.radio.wires),1)

    async def test_manual_discovery_one_signed_zero_hop_and_no_retry(self):
        from repeater.web.manual_advert import ManualAdvert
        from openhop_core.protocol.constants import ADVERT_FLAG_HAS_LOCATION, PAYLOAD_TYPE_ADVERT
        self.daemon.advert_helper = None
        worker = ManualAdvert()
        args = self.daemon, self.bridge, "console", self.sender
        key = "a5" * 32
        self.assertNotIn("quote_token", await worker.process(*args, "quote"))
        quote = await worker.process(*args, "quote", signing_key=key)
        self.assertFalse(quote["sent"])
        self.assertFalse(self.radio.wires)
        self.assertGreater(quote["estimated_ms"], 0)
        token = quote["quote_token"]
        now = int(time.time() * 1000)
        def signed(station=self.sender.hex(), q=token, reservation="25"*16, deadline=now+4500, secret=key):
            statement = f"mesh-edge/advert/v1|{station}|{q}|{reservation}|{deadline}"
            return {"statement": statement,
                    "signature": hmac.digest(bytes.fromhex(secret), statement.encode(), "sha256").hex()}

        for invalid in (None, {}, signed(secret="0b"*32), signed(station=self.peer.hex()), signed(q="a1"*16),
                        signed(reservation=token), signed(deadline=now-10), signed(deadline=now+60000)):
            self.assertFalse((await worker.process(*args, "send", token, signing_key=key, proof=invalid))["sent"])
        self.assertFalse(self.radio.wires)
        valid = signed()
        self.assertTrue((await worker.process(*args, "send", token, signing_key=key, proof=valid))["sent"])
        self.assertFalse((await worker.process(*args, "send", token, signing_key=key, proof=valid))["sent"])
        self.assertEqual(len(self.radio.wires), 1)
        pkt = Packet()
        pkt.read_from(self.radio.wires[0])
        self.assertEqual(pkt.get_payload_type(), PAYLOAD_TYPE_ADVERT)
        self.assertEqual(pkt.get_route_type(), ROUTE_TYPE_DIRECT)
        self.assertEqual(pkt.get_path_hash_count(), 0)
        payload = bytes(pkt.payload)
        self.assertEqual(payload[:32], self.sender)
        self.assertFalse(payload[100] & ADVERT_FLAG_HAS_LOCATION)
        self.assertTrue(self.bridge._identity.verify(payload[:36] + payload[100:], payload[36:100]))
        self.radio._initialized = False
        self.assertNotIn("quote_token", await worker.process(*args, "quote", signing_key=key))
        self.assertEqual(len(self.radio.wires), 1)

    def advert_worker(self):
        """An advert worker with its fixed arguments, a call that quotes a route and one that submits a quote."""
        from repeater.web.manual_advert import ManualAdvert
        self.daemon.advert_helper = None
        self.engine.tx_delay_factor = 0
        worker, key = ManualAdvert(), "a5" * 32
        args = self.daemon, self.bridge, "console", self.sender

        async def quote(flood):
            quoted = await worker.process(*args, "quote", signing_key=key, flood=flood)
            self.assertEqual((quoted["sent"], quoted["zero_hop"]), (False, not flood))
            return quoted["quote_token"]

        async def submit(token):
            statement = f"mesh-edge/advert/v1|{self.sender.hex()}|{token}|{'25'*16}|{int(time.time() * 1000) + 4500}"
            proof = {"statement": statement,
                     "signature": hmac.digest(bytes.fromhex(key), statement.encode(), "sha256").hex()}
            return await worker.process(*args, "send", token, signing_key=key, proof=proof)

        return worker, args, key, quote, submit

    async def test_manual_discovery_floods_one_signed_advert_only_when_asked(self):
        from openhop_core.protocol.constants import ADVERT_FLAG_HAS_LOCATION, PAYLOAD_TYPE_ADVERT
        worker, args, key, quote, submit = self.advert_worker()
        # A repeater without the single flood attempt quotes no flood. Its zero-hop advert is unchanged.
        with patch.object(self.engine, "flood_advert_single_attempt", False):
            refused = await worker.process(*args, "quote", signing_key=key, flood=True)
            self.assertEqual(refused, {"sent": False, "reason": "single flood attempt unavailable"})
            self.assertTrue((await worker.process(*args, "quote", signing_key=key))["zero_hop"])
        self.assertFalse(self.radio.wires)
        token = await quote(True)
        self.assertFalse(self.radio.wires)
        sent = {"sent": True, "zero_hop": False, "sender_public_key": self.sender.hex()}
        self.assertEqual(await submit(token), sent)
        self.assertEqual(await submit(token), {"sent": False, "reason": "invalid quote"})
        self.assertEqual(len(self.radio.wires), 1)
        pkt = Packet()
        pkt.read_from(self.radio.wires[0])
        self.assertEqual(pkt.get_payload_type(), PAYLOAD_TYPE_ADVERT)
        self.assertEqual(pkt.get_route_type(), ROUTE_TYPE_FLOOD)
        self.assertEqual(pkt.get_path_hash_count(), 0)
        payload = bytes(pkt.payload)
        self.assertEqual(payload[:32], self.sender)
        self.assertFalse(payload[100] & ADVERT_FLAG_HAS_LOCATION)
        self.assertTrue(self.bridge._identity.verify(payload[:36] + payload[100:], payload[36:100]))
        await self.settled()
        self.assertEqual(await submit(await quote(False)), sent | {"zero_hop": True})
        pkt.read_from(self.radio.wires[1])
        self.assertEqual(pkt.get_route_type(), ROUTE_TYPE_DIRECT)

    async def test_manual_discovery_says_untransmitted_only_when_the_radio_was_never_called(self):
        from repeater import directed_reply
        worker, args, key, quote, submit = self.advert_worker()
        unsent = {"sent": False, "sender_public_key": self.sender.hex()}
        real = directed_reply.radio_state

        def busy_at_the_radio(daemon, wire_length, inside_inject=False, **kwargs):
            if inside_inject:
                raise directed_reply.Refused(BUSY)
            return real(daemon, wire_length, inside_inject=inside_inject, **kwargs)

        for flood in (False, True):
            with self.subTest(flood=flood):
                declined = unsent | {"zero_hop": not flood, "untransmitted": True}
                # Busy before the handoff.
                token = await quote(flood)
                async with self.engine._tx_lock:
                    self.assertEqual(await submit(token), declined)
                # Busy when the repeater asks again, just before the radio write.
                with patch.object(directed_reply, "radio_state", busy_at_the_radio):
                    self.assertEqual(await submit(await quote(flood)), declined)
                self.assertFalse(self.radio.wires)
                await self.settled()
        # Handed to the radio without confirmation: possibly on the air, so never called untransmitted.
        self.radio.reply = None
        for flood in (False, True):
            self.assertEqual(await submit(await quote(flood)), unsent | {"zero_hop": not flood})
            await self.settled()
        self.assertEqual(len(self.radio.wires), 2)

    async def test_advert_router_rejects_all_but_a_fresh_flood_advert_even_with_permissive_guard(self):
        from repeater.web.bot_events import BOT_KEY
        self.daemon.advert_helper = None
        self.engine.tx_delay_factor = 0
        inject = self.bridge._packet_injector
        def advert(route):
            return PacketBuilder.create_advert(local_identity=self.bridge._identity, name="console", route_type=route)
        def allow(pkt):
            return True
        relayed = advert("flood")
        relayed.set_path(b"\x09", 1)
        channel = PacketBuilder.create_group_datagram(
            "#bot", self.bridge._identity, REPATH_REPLY, "console", [{"name": "#bot", "secret": BOT_KEY}])
        for packet in (advert("direct"), relayed, channel):
            self.assertFalse(await inject(packet, wait_for_ack=False, advert_guard=allow))
        fresh = advert("flood")
        for extra in ({"repath_guard": allow}, {"bot_channel_guard": allow}, {"directed_guard": allow}):
            self.assertFalse(await inject(fresh, wait_for_ack=False, advert_guard=allow, **extra))
        self.assertFalse(await inject(fresh, wait_for_ack=True, advert_guard=allow))
        self.assertFalse(await inject(fresh, wait_for_ack=False, advert_guard=True))
        self.assertFalse(self.radio.wires)
        # The other single-attempt guards do not carry an advert either.
        self.assertFalse(await inject(fresh, wait_for_ack=False, repath_guard=allow))
        self.assertFalse(await inject(fresh, wait_for_ack=False, bot_channel_guard=allow))
        self.assertFalse(self.radio.wires)
        self.assertTrue(await inject(fresh, wait_for_ack=False, advert_guard=allow))
        self.assertEqual(len(self.radio.wires), 1)
        pkt = Packet()
        pkt.read_from(self.radio.wires[0])
        self.assertEqual((pkt.get_payload_type(), pkt.get_route_type(), pkt.get_path_hash_count()),
                         (4, ROUTE_TYPE_FLOOD, 0))

    async def test_precomputed_ack_already_registered_at_single_direct_send(self):
        quote = await self.request("quote")
        self.assertFalse(quote["sent"])
        self.assertFalse(self.sub.tags)
        self.assertEqual(self.radio.wires, [])
        self.assertEqual(quote["route_hops"], 0)
        observed = []
        async def send_with_fast_ack(data):
            self.radio.wires.append(data)
            observed.append(await self.bridge._try_confirm_send(quote["expected_ack"]))
            return {}
        self.radio.send = send_with_fast_ack
        answer = await self.request("send", quote_token=quote["quote_token"])
        self.assertTrue(answer["sent"], answer)
        self.assertEqual(observed, [True])
        event = self.sub.queue.get_nowait()
        self.assertEqual((event["type"], event["tag"]), ("ack", quote["expected_ack"]))
        self.assertLessEqual(event["received_at"], time.time())
        self.assertFalse(self.sub.tags)
        self.assertEqual(len(self.radio.wires), 1)
        pkt = Packet()
        pkt.read_from(self.radio.wires[0])
        self.assertEqual(pkt.get_route_type(), ROUTE_TYPE_DIRECT)
        self.assertEqual(quote["encoded_bytes"], len(self.radio.wires[0]))
        self.assertEqual(quote["estimated_ms"], self.engine.airtime_mgr.calculate_airtime(
            len(self.radio.wires[0])))
        self.assertFalse((await self.request("send", quote_token=quote["quote_token"]))["sent"])
        self.assertEqual(len(self.radio.wires), 1)

    async def test_ack_capacity_defers_the_send_without_evicting_or_spending_the_request(self):
        from openhop_core.companion.constants import MAX_PENDING_ACK_CRCS
        (key,), table, _ = self.visitors(64)
        grants = table[key.hex()]
        rid = "4b" * 32
        self.assertTrue(grants.offer(rid))
        slots = [pilot_events.track_quote(self.bridge, key.hex(), tag) for tag in range(1, 17)]
        q = await self.visitor_request("quote", key, request_id=rid)
        result = await self.visitor_request("send", key, request_id=rid, quote_token=q["quote_token"])
        self.assertTrue(result.get("untransmitted"), result)
        self.assertIn("busy", result["reason"])
        self.assertIsNotNone(grants.available(rid))
        self.assertEqual(list(self.sub.visitor_tags), list(range(1, 17)))
        self.assertFalse(self.bridge._pending_ack_crcs)
        pilot_events.release_ack(slots[0])
        for tag in range(100, 100 + MAX_PENDING_ACK_CRCS):
            self.bridge._track_pending_ack(tag)
        q = await self.visitor_request("quote", key, request_id=rid)
        result = await self.visitor_request("send", key, request_id=rid, quote_token=q["quote_token"])
        self.assertTrue(result.get("untransmitted"), result)
        self.assertIn(100, self.bridge._pending_ack_crcs)
        self.assertNotIn(q["expected_ack"], self.sub.visitor_tags)
        self.assertFalse(self.radio.wires)
        self.bridge._pending_ack_crcs[100] -= 181
        q = await self.visitor_request("quote", key, request_id=rid)
        result = await self.visitor_request("send", key, request_id=rid, quote_token=q["quote_token"])
        self.assertTrue(result["sent"], result)
        self.assertEqual(len(self.radio.wires), 1)
        self.assertTrue(await self.bridge._try_confirm_send(q["expected_ack"]))
        event = self.sub.queue.get_nowait()
        self.assertEqual((event["type"], event["tag"], event["visitor"]), ("ack", q["expected_ack"], True))

    async def test_abandoned_quote_expires_without_spending_the_grant_or_leaking_a_tag(self):
        grants, args = self.repath_request()
        original = await self.request("quote", **args)
        self.assertIn("busy", (await self.request("quote", **args))["reason"])
        self.assertFalse(self.sub.tags)
        self.worker.quote.deadline = 0
        again = await self.request("quote", **args)
        self.assertNotEqual(again["quote_token"], original["quote_token"])
        self.assertFalse((await self.request("send", quote_token=original["quote_token"], **args))["sent"])
        self.assertTrue((await self.request("send", quote_token=again["quote_token"], **args))["sent"])
        self.assertTrue(grants.claimed(args["request_id"]))
        self.assertNotIn("quote_token", await self.request("quote", **args))
        self.assertEqual(len(self.radio.wires), 1)

    async def test_declines_during_jitter_release_each_tag_before_the_next_quote(self):
        grants, args = self.repath_request()
        original = self.engine.schedule_retransmit

        async def invalidate(*pos, **kw):
            self.set_route(-1, b"")
            return await original(*pos, **kw)

        with patch.object(self.engine, "schedule_retransmit", invalidate):
            for stamp in range(1900000000, 1900000016):
                self.set_route(0, b"")
                args["timestamp"] = stamp
                q = await self.request("quote", **args)
                declined = await self.request("send", quote_token=q["quote_token"], **args)
                self.assertTrue(declined.get("untransmitted"), declined)
                self.assertFalse(self.bridge._pending_ack_crcs or self.sub.tags)
        self.assertFalse(self.radio.wires)
        self.assertIsNotNone(grants.available(args["request_id"]))
        args["timestamp"] += 1
        q = await self.request("quote", **args)
        result = await self.request("send", quote_token=q["quote_token"], **args)
        self.assertTrue(result["sent"], result)
        self.assertTrue(await self.bridge._try_confirm_send(q["expected_ack"]))
        self.assertEqual(self.sub.queue.get_nowait()["tag"], q["expected_ack"])
        self.assertFalse(self.sub.tags or self.sub.queue.qsize())

    async def test_unregistered_or_replaced_bridge_is_refused(self):
        self.daemon.companion_bridges.clear()
        self.assertNotIn("quote_token", await self.request("quote"))
        self.daemon.companion_bridges[self.sender[0]] = self.bridge
        quote = await self.request("quote")
        replacement = RepeaterCompanionBridge(self.bridge._identity, self.bridge._packet_injector)
        replacement.contacts.add(Contact(public_key=self.peer, out_path_len=0))
        self.daemon.companion_bridges[self.sender[0]] = replacement
        original = self.bridge
        self.bridge = replacement
        self.assertEqual((await self.request("send", quote_token=quote["quote_token"]))["reason"], "quote changed")
        self.bridge = original
        self.assertNotIn("quote_token", await self.request("quote"))
        self.assertFalse(self.radio.wires)

    async def test_wrong_bound_injector_and_full_name_are_refused(self):
        self.assertNotIn("quote_token", await self.request("quote", companion_name="other"))
        self.bridge._packet_injector = partial(self.daemon.router.inject_packet, origin_hash="0xFF")
        self.assertNotIn("quote_token", await self.request("quote"))
        self.assertFalse(self.radio.wires)

    async def test_detached_before_dispatch_and_dispatcher_shutdown(self):
        quote = await self.request("quote")
        schedule = self.engine.schedule_retransmit
        async def detach(*args, **kwargs):
            self.daemon.companion_bridges.clear()
            return await schedule(*args, **kwargs)
        with patch.object(self.engine, "schedule_retransmit", detach):
            self.assertFalse((await self.request("send", quote_token=quote["quote_token"]))["sent"])
        self.daemon.companion_bridges[self.sender[0]] = self.bridge
        await self.daemon.dispatcher.stop()
        self.assertNotIn("quote_token", await self.request("quote"))
        self.assertFalse(self.radio.wires)

    async def test_unknown_route_never_constructs_packet(self):
        self.set_route(-1, b"")
        with patch.object(PacketBuilder, "create_text_message", side_effect=AssertionError):
            quote = await self.request("quote")
        self.assertEqual(quote["reason"], "unknown route")
        self.assertFalse(self.radio.wires)

    async def test_missing_or_inconsistent_route_suppressed(self):
        self.set_route(2, b"\x10")
        self.assertIn("route", (await self.request("quote"))["reason"])
        self.assertFalse(self.radio.wires)

    async def test_route_changed_before_send(self):
        self.set_route(0x41, b"\x10\x20")
        quote = await self.request("quote")
        self.assertEqual(quote["route_hops"], 1)
        self.set_route(0x41, b"\x30\x40")
        answer = await self.request("send", quote_token=quote["quote_token"])
        self.assertEqual(answer["reason"], "quote changed")
        self.assertTrue(answer["untransmitted"])
        self.assertFalse(self.radio.wires)

    async def test_route_change_cannot_make_a_different_reply_retryable(self):
        rid = "ce" * 32
        grants = self.subscription().grants
        self.sub.full = True
        self.assertTrue(grants.offer(rid))
        args = dict(request_bound=True, request_id=rid)
        q = await self.request("quote", **args)
        self.set_route(1, b"R")
        result = await self.request("send", text="different", quote_token=q["quote_token"], **args)
        self.assertEqual(result, {"sent": False, "reason": "quote changed"})
        self.assertTrue(grants.claimed(rid))
        self.assertFalse(self.radio.wires)

    async def test_newly_learned_route_cancels_missing_route_reply_flood_before_send(self):
        grants, direct, fallback = self.ping_request()
        self.set_route(-1, b"")
        self.assertEqual((await self.request("quote", **direct))["reason"], "unknown route")
        with self.at(grants.recovery.ready):
            q = await self.request("quote", **fallback)
            self.set_route(1, b"R")
            self.assertIn("busy", (await self.request("quote", **direct))["reason"])
            result = await self.request("send", quote_token=q["quote_token"], **fallback)
            self.assertEqual(result, {"sent": False, "reason": "direct route available", "untransmitted": True})
            self.assertFalse(self.radio.wires or self.worker.floods)
            self.assertIsNotNone(grants.available(direct["request_id"]))
            fresh = await self.request("quote", **direct)
            self.assertFalse(fresh["is_flood"])
            self.assertTrue((await self.request("send", quote_token=fresh["quote_token"], **direct))["sent"])
        self.assertEqual(len(self.radio.wires), 1)

    async def test_route_lost_during_tx_jitter(self):
        quote = await self.request("quote")
        schedule = self.engine.schedule_retransmit
        async def invalidate(*args, **kwargs):
            self.set_route(-1, b"")
            return await schedule(*args, **kwargs)
        with patch.object(self.engine, "schedule_retransmit", invalidate):
            self.assertFalse((await self.request("send", quote_token=quote["quote_token"]))["sent"])
        self.assertFalse(self.radio.wires)

    async def test_stored_relay_route_wins_over_reversed_request_path(self):
        request_id, grants = "ab"*32, RequestGrants()
        self.assertTrue(settled(grants, request_id, observation=dict(
            route="relayed", hops=2, path_hashes=["12", "34"])))
        self.set_route(0x41, b"\x51\x62")
        # With the flood limits used up, a relayed DM is answered by a directed packet.
        self.use_up_floods()
        args = dict(request_id=request_id, request_bound=True)
        with patch("repeater.web.pilot_events.request_grants", return_value=grants):
            quote = await self.request("quote", **args)
            self.assertEqual(quote["route_hops"], 1)
            sent = await self.request("send", quote_token=quote["quote_token"], **args)
        self.assertTrue(sent["sent"], sent)
        packet = Packet()
        packet.read_from(self.radio.wires[0])
        self.assertEqual(packet.get_path_hashes(), [b"\x51\x62"])

    async def test_two_missed_receipts_allow_one_different_directed_path_for_that_visitor(self):
        from repeater.web import pilot_requests
        clock = self.enterContext(patch.object(pilot_requests, "time", wraps=time))
        clock.monotonic.return_value = time.monotonic()
        (a, b), table, approved = self.visitors(64, 128)
        for key in (a, b):
            self.bridge.contacts.update(Contact(public_key=key, out_path_len=2, out_path=b"AB"))
        # With the flood limits used up, a relayed DM is answered by a directed packet.
        self.use_up_floods(a, b)
        observed = dict(route="relayed", hops=2, path_hashes=["1122", "3344"])

        async def send(key, number, expected):
            rid = f"{number:064x}"
            self.assertTrue(settled(table[key.hex()], rid, observed, clock=clock))
            fields = dict(request_id=rid, timestamp=1900000000 + number)
            quote = await self.visitor_request("quote", key, **fields)
            result = await self.visitor_request("send", key, quote_token=quote["quote_token"], **fields)
            self.assertTrue(result["sent"], result)
            await self.settled()
            pkt = Packet()
            pkt.read_from(self.radio.wires[-1])
            self.assertTrue(pkt.is_route_direct())
            self.assertEqual(pkt.get_path_hashes(), expected)
            self.assertEqual(bytes(self.bridge.contacts.get_by_key(key).out_path), b"AB")
            clock.monotonic.return_value += 121
            return result["expected_ack"]

        saved = [b"A", b"B"]
        await send(a, 1, saved)
        await send(a, 2, saved)
        await send(b, 3, saved)
        await send(a, 4, [b"\x33\x44", b"\x11\x22"])
        first = await send(a, 5, saved)  # Trial did not change the contact.
        await send(a, 6, saved)
        self.sub.on_ack(first)  # Even a late receipt cancels the next trial.
        await send(a, 7, saved)
        self.assertEqual(len(self.radio.wires), 7)

    async def test_borrowed_route_expires_before_send_even_while_grant_and_pages_are_live(self):
        from repeater.web import pilot_requests
        clock = self.enterContext(patch.object(pilot_requests, "time", wraps=time))
        now = clock.monotonic.return_value = time.monotonic()
        (key,), table, _ = self.visitors(64)
        grants, rid = table[key.hex()], "3c" * 32
        self.assertTrue(grants.offer(rid, recent_path=(b"B", b"A"), path_until=now + 2))
        grants.offer_follow_ups(rid)
        page = pilot_requests.follow_up_id(rid, 1)
        self.assertTrue(grants.return_path(page))
        quote = await self.visitor_request("quote", key, request_id=rid)
        self.assertEqual(quote["route_hops"], 2)
        clock.monotonic.return_value += 2
        result = await self.visitor_request("send", key, request_id=rid, quote_token=quote["quote_token"])
        self.assertTrue(result["untransmitted"])
        self.assertFalse(self.radio.wires)
        self.assertEqual(grants.return_path(page), ())
        self.assertEqual((await self.visitor_request("quote", key, request_id=rid))["route_hops"], 0)

    async def test_contact_change_during_jitter_invalidates_even_an_identical_return_path(self):
        request_id, grants = "ac"*32, RequestGrants()
        self.assertTrue(settled(grants, request_id, observation=dict(
            route="relayed", hops=2, path_hashes=["123456", "abcdef"])))
        self.set_route(0x40, b"")  # Two-byte hash mode, zero stored hops.
        # With the flood limits used up, a relayed DM is answered along its reversed path.
        self.use_up_floods()
        args = dict(request_id=request_id, request_bound=True)
        schedule = self.engine.schedule_retransmit

        async def learn_route(*pos, **kwargs):
            self.set_route(0x82, bytes.fromhex("abcdef123456"))
            return await schedule(*pos, **kwargs)

        with patch("repeater.web.pilot_events.request_grants", return_value=grants):
            quote = await self.request("quote", **args)
            self.assertEqual(quote["route_hops"], 2)
            with patch.object(self.engine, "schedule_retransmit", learn_route):
                refused = await self.request("send", quote_token=quote["quote_token"], **args)
        self.assertTrue(refused.get("untransmitted"), refused)
        self.assertFalse(self.radio.wires)
        self.assertIsNotNone(grants.available(request_id))

    async def test_unknown_route_can_use_the_approved_commands_relays_but_never_an_unbound_path(self):
        request_id, grants = "ad"*32, RequestGrants()
        observation = dict(route="relayed", hops=2, path_hashes=["12", "34"])
        self.assertTrue(settled(grants, request_id, observation=observation))
        # With the flood limits used up, a relayed DM is answered along its reversed path.
        self.use_up_floods()
        with patch("repeater.web.pilot_events.request_grants", return_value=grants):
            unbound = await self.request("quote", request_id=request_id, observation=observation)
            self.assertEqual(unbound["route_hops"], 0)
            self.set_route(-1, b"")
            unbound = await self.request("quote", request_id=request_id, observation=observation)
            self.assertEqual(unbound["reason"], "unknown route")
            args = dict(request_id=request_id, request_bound=True)
            quote = await self.request("quote", **args)
            self.assertEqual((quote["route_hops"], quote["is_flood"]), (2, False))
            self.assertTrue((await self.request("send", quote_token=quote["quote_token"], **args))["sent"])
        packet = Packet()
        packet.read_from(self.radio.wires[0])
        self.assertEqual(packet.get_path_hashes(), [b"\x34", b"\x12"])
        self.assertEqual(self.bridge.contacts.get_by_key(self.peer).out_path_len, -1)

    async def test_no_local_tx_retry_after_driver_failure(self):
        self.radio.reply = None
        quote = await self.request("quote")
        self.assertFalse((await self.request("send", quote_token=quote["quote_token"]))["sent"])
        self.assertEqual(len(self.radio.wires), 1)

    async def test_flood_builder_output_suppressed(self):
        original = PacketBuilder.create_text_message
        def corrupt(**kwargs):
            kwargs["message_type"] = "flood"
            return original(**kwargs)
        with patch.object(PacketBuilder, "create_text_message", side_effect=corrupt):
            self.assertFalse((await self.request("quote"))["sent"])
            self.assertIsNone(self.worker.quote)
        self.assertFalse(self.radio.wires)

    async def test_changed_send_content_and_expired_quote(self):
        quote = await self.request("quote")
        self.assertFalse((await self.request("send", text="other", quote_token=quote["quote_token"]))["sent"])
        quote = await self.request("quote")
        self.worker.quote.deadline = 0
        self.assertFalse((await self.request("send", quote_token=quote["quote_token"]))["sent"])
        self.assertFalse(self.radio.wires)

    async def test_single_variable_reply_per_authenticated_request(self):
        request_id = "cd"*32
        grants = RequestGrants()
        kwargs = dict(request_id=request_id, request_bound=True, text="Passive local RX sample.")
        with patch("repeater.web.pilot_events.request_grants", return_value=grants):
            missing = await self.request("quote", **kwargs)
            self.assertNotIn("quote_token", missing)
            self.assertTrue(grants.offer(request_id))
            quote = await self.request("quote", **kwargs)
            self.assertIn("quote_token", quote)
            self.assertNotIn("quote_token", await self.request("quote", **kwargs))
            self.assertTrue((await self.request("send", quote_token=quote["quote_token"], **kwargs))["sent"])
            self.assertFalse((await self.request("send", quote_token=quote["quote_token"], **kwargs))["sent"])
            self.assertNotIn("quote_token", await self.request("quote", **kwargs))
        self.assertEqual(len(self.radio.wires), 1)

    async def test_follow_up_replies_exist_only_for_an_accepted_message_and_each_is_sent_once(self):
        from repeater.web.pilot_requests import FOLLOW_UPS, follow_up_id
        origin, grants = "c1"*32, RequestGrants()
        ids = [follow_up_id(origin, n) for n in range(1, FOLLOW_UPS + 2)]
        with patch("repeater.web.pilot_events.request_grants", return_value=grants):
            # Nothing was received, so nothing may follow it.
            self.assertEqual(grants.offer_follow_ups(origin), 0)
            self.assertNotIn("quote_token", await self.request("quote", request_id=ids[0], request_bound=True))
            self.assertTrue(grants.offer(origin))
            self.assertEqual(grants.offer_follow_ups(origin), FOLLOW_UPS)
            for number, request_id in enumerate((origin, *ids[:FOLLOW_UPS])):
                # Each message has its own text, as the pages of a tour have.
                kwargs = dict(request_id=request_id, request_bound=True, text=f"message {number}")
                quote = await self.request("quote", **kwargs)
                self.assertIn("quote_token", quote, request_id)
                self.assertTrue((await self.request("send", quote_token=quote["quote_token"], **kwargs))["sent"])
                await self.settled()
                self.assertEqual((await self.request("quote", **kwargs))["reason"],
                                 "authenticated command consumed or expired")
            # One message, five transmissions, and no sixth.
            self.assertNotIn("quote_token", await self.request("quote", request_id=ids[FOLLOW_UPS], request_bound=True))
        self.assertEqual(len(self.radio.wires), 1 + FOLLOW_UPS)

    async def test_follow_up_reply_needs_half_the_transmit_budget_free_and_an_ordinary_reply_does_not(self):
        from repeater import directed_reply
        from repeater.web.pilot_requests import follow_up_id
        origin, other, grants = "c2"*32, "c3"*32, RequestGrants()
        manager = self.engine.airtime_mgr
        limit = manager.get_stats()["max_airtime_ms"]
        self.assertEqual(directed_reply.FOLLOW_UP_SHARE, 0.5)
        self.assertTrue(grants.offer(origin) and grants.offer_follow_ups(origin) == 4)
        # Two texts of one length, so both cost the same time on air.
        first, second = (dict(request_id=follow_up_id(origin, n), request_bound=True, text=f"follow-up {n}")
                         for n in (1, 2))
        with patch("repeater.web.pilot_events.request_grants", return_value=grants):
            quote = await self.request("quote", **first)
            cost = quote["estimated_ms"]
            self.assertTrue((await self.request("send", quote_token=quote["quote_token"], **first))["sent"])
            await self.settled()
            # The repeater has now used all but one message's worth of half its minute, less 1 ms.
            used = manager.get_stats()["current_airtime_ms"]
            manager.record_tx(limit * 0.5 - used - cost + 1)
            refused = await self.request("quote", **second)
            self.assertEqual((refused.get("reason"), "quote_token" in refused), ("airtime budget", False))
            # It was refused before it was taken: the same follow-up can be asked for again.
            self.assertTrue(grants.available(second["request_id"]))
            self.assertEqual(len(self.radio.wires), 1)
            # A reply to a person's own message may still use the rest of the minute.
            self.assertTrue(grants.offer(other))
            ordinary = dict(request_id=other, request_bound=True, text="an ordinary reply")
            quote = await self.request("quote", **ordinary)
            self.assertIn("quote_token", quote)
            self.assertTrue((await self.request("send", quote_token=quote["quote_token"], **ordinary))["sent"])
            await self.settled()
            self.assertEqual((await self.request("quote", **second))["reason"], "airtime budget")
            # The minute moves on. With 1 ms to spare under half the budget, the follow-up goes out.
            manager.tx_history.clear()
            manager.record_tx(limit * 0.5 - cost - 1)
            quote = await self.request("quote", **second)
            self.assertIn("quote_token", quote)
            self.assertTrue((await self.request("send", quote_token=quote["quote_token"], **second))["sent"])
        self.assertEqual(len(self.radio.wires), 3)

    async def test_a_new_message_withdraws_follow_ups_and_keeps_its_own_reply(self):
        from repeater.web.pilot_requests import follow_up_id
        origin, newer, grants = "c4"*32, "c5"*32, RequestGrants()
        self.assertTrue(grants.offer(origin) and grants.offer_follow_ups(origin) == 4)
        self.assertTrue(grants.offer(newer))
        grants.drop_follow_ups()                      # what the plugin does on every message from the person
        with patch("repeater.web.pilot_events.request_grants", return_value=grants):
            for n in (1, 2, 3, 4):
                self.assertNotIn("quote_token", await self.request(
                    "quote", request_id=follow_up_id(origin, n), request_bound=True))
            for request_id in (origin, newer):
                self.assertIn("quote_token", await self.request("quote", request_id=request_id, request_bound=True))
        self.assertFalse(self.radio.wires)

    # ------------------------------------------------------------------ people the station has not approved

    def visitors(self, *numbers):
        """Other people the companion holds as contacts, each with a table of reply opportunities."""
        keys = [LocalIdentity(bytes([number]) + bytes(range(31))).get_public_key() for number in numbers]
        for key in keys:
            self.bridge.contacts.add(Contact(public_key=key, out_path_len=0))
        table = {key.hex(): RequestGrants() for key in keys}
        self.subscription().visitors = SimpleNamespace(grants_for=table.get, acknowledge_recovery=lambda tag: None)
        approved = RequestGrants()
        # As the plugin answers: a visitor's opportunities by the key a reply is addressed to,
        # and the approved handset's for the approved key alone.
        for name, fn in (("visitor_grants", lambda bridge, key: table.get(key)),
                         ("request_grants", lambda bridge, key, linktest=False:
                             approved if key == self.peer.hex() and not linktest else None)):
            patcher = patch("repeater.web.pilot_events." + name, side_effect=fn)
            patcher.start()
            self.addCleanup(patcher.stop)
        return keys, table, approved

    async def visitor_request(self, operation, key, **kwargs):
        body = dict(operation=operation, timestamp=1900000000, text="reply to a visitor", companion_name="console",
                    visitor=True)
        body.update(kwargs)
        return await self.worker.process(self.daemon, self.bridge, body, self.sender, key, request_bound=True)

    async def test_a_visitors_reply_goes_once_to_the_key_whose_message_opened_it_and_to_nobody_else(self):
        (a, b), table, approved = self.visitors(64, 128)
        request_id, other = "d1"*32, "d2"*32
        self.assertTrue(table[a.hex()].offer(request_id))
        self.assertTrue(approved.offer(other))
        # The same request addressed to another visitor, to the approved handset, or to
        # somebody the station never heard from: no quote, and nothing is spent.
        for key, reason in ((b, "authenticated command consumed or expired"),
                            (self.peer, "authenticated command unavailable"),
                            (LocalIdentity(bytes(range(200, 232))).get_public_key(), "authenticated command unavailable")):
            self.assertEqual((await self.visitor_request("quote", key, request_id=request_id))["reason"], reason)
        # Without the mark it is an approved handset's reply, and that table holds nothing of it.
        for key in (a, self.peer):
            unmarked = await self.worker.process(self.daemon, self.bridge, dict(
                operation="quote", timestamp=1900000000, text="reply", companion_name="console",
                request_id=request_id), self.sender, key, request_bound=True)
            self.assertNotIn("quote_token", unmarked)
        # The approved handset's opportunity cannot be spent on a visitor, marked or as a link test.
        for extra in ({}, {"linktest": True}):
            self.assertNotIn("quote_token", await self.visitor_request("quote", a, request_id=other, **extra))
        self.assertIsNotNone(approved.available(other))
        self.assertIsNotNone(table[a.hex()].available(request_id))
        # A visitor's reply may be as long as a link test's, and no longer.
        self.assertEqual((await self.visitor_request("quote", a, request_id=request_id, text="x" * 151))["reason"],
                         "invalid request")
        kwargs = dict(request_id=request_id, text="x" * 150)
        quote = await self.visitor_request("quote", a, **kwargs)
        self.assertIn("quote_token", quote)
        self.assertEqual((quote["recipient_public_key"], quote["is_flood"], quote["route_hops"]), (a.hex(), False, 0))
        self.assertFalse(self.radio.wires)
        sent = await self.visitor_request("send", a, quote_token=quote["quote_token"], **kwargs)
        self.assertTrue(sent["sent"], sent)
        await self.settled()
        self.assertFalse((await self.visitor_request("send", a, quote_token=quote["quote_token"], **kwargs))["sent"])
        self.assertEqual((await self.visitor_request("quote", a, **kwargs))["reason"],
                         "authenticated command consumed or expired")
        self.assertEqual(len(self.radio.wires), 1)
        packet = Packet()
        packet.read_from(self.radio.wires[0])
        # One direct text message, from the station's companion to that visitor.
        self.assertEqual((packet.get_route_type(), packet.get_payload_type()), (ROUTE_TYPE_DIRECT, 2))
        self.assertEqual(bytes(packet.get_payload()[:2]), bytes([a[0], self.sender[0]]))
        # The approved handset's own opportunity is untouched and still works.
        mine = dict(request_id=other, request_bound=True)
        quote = await self.request("quote", **mine)
        self.assertTrue((await self.request("send", quote_token=quote["quote_token"], **mine))["sent"])
        await self.settled()
        self.assertEqual(len(self.radio.wires), 2)
        # A quote is for one person. Sent to another it transmits nothing.
        third = "da"*32
        self.assertTrue(table[a.hex()].offer(third))
        quote = await self.visitor_request("quote", a, request_id=third)
        self.assertFalse((await self.visitor_request("send", b, request_id=third,
                                                     quote_token=quote["quote_token"]))["sent"])
        self.assertEqual(len(self.radio.wires), 2)

    async def test_a_visitor_without_a_stored_route_is_never_flooded_and_the_request_stays_open(self):
        (a,), table, _ = self.visitors(64)
        request_id = "d3"*32
        self.assertTrue(table[a.hex()].offer(request_id))
        self.bridge.contacts.update(Contact(public_key=a, out_path_len=-1, out_path=b""))
        with patch.object(PacketBuilder, "create_text_message", side_effect=AssertionError):
            refused = await self.visitor_request("quote", a, request_id=request_id)
        self.assertEqual(refused["reason"], "unknown route")
        self.assertFalse(self.radio.wires)
        # The route arrives a moment later, with the path the two radios exchange. The same
        # request is then answered along it.
        self.assertIsNotNone(table[a.hex()].available(request_id))
        self.bridge.contacts.update(Contact(public_key=a, out_path_len=1, out_path=b"\x21"))
        quote = await self.visitor_request("quote", a, request_id=request_id)
        self.assertEqual((quote["is_flood"], quote["route_hops"]), (False, 1))
        self.assertTrue((await self.visitor_request("send", a, request_id=request_id,
                                                    quote_token=quote["quote_token"]))["sent"])
        packet = Packet()
        packet.read_from(self.radio.wires[0])
        self.assertEqual((packet.get_route_type(), bytes(packet.path)), (ROUTE_TYPE_DIRECT, b"\x21"))

    async def test_unknown_visitor_route_uses_only_relays_from_the_grant(self):
        keys, table, _ = self.visitors(64, 128)
        observation = dict(route="relayed", hops=2, path_hashes=["1234", "5678"])
        # With the flood limits used up, a relayed DM is answered along its reversed path.
        self.use_up_floods(*keys)
        for index, (key, unknown) in enumerate(zip(keys, (-1, 255)), 1):
            with self.subTest(unknown=unknown):
                self.bridge.contacts.update(Contact(public_key=key, out_path_len=unknown, out_path=b""))
                args = dict(request_id="d4"*32, timestamp=1900000000 + index)
                self.assertTrue(settled(table[key.hex()], args["request_id"], observation))
                quote = await self.visitor_request("quote", key, **args)
                self.assertIn("quote_token", quote)
                self.assertEqual((quote["is_flood"], quote["route_hops"]), (False, 2))
                sent = await self.visitor_request("send", key, quote_token=quote["quote_token"], **args)
                self.assertTrue(sent["sent"], sent)
                await self.settled()
                self.assertEqual(len(self.radio.wires), index)
                wire = self.radio.wires[-1]
                packet = Packet()
                packet.read_from(wire)
                self.assertEqual((packet.get_route_type(), packet.get_payload_type()), (ROUTE_TYPE_DIRECT, 2))
                self.assertEqual(packet.get_path_hashes(), [bytes.fromhex("5678"), bytes.fromhex("1234")])
                self.assertEqual(quote["encoded_bytes"], len(wire))
                saved = self.bridge.contacts.get_by_key(key)
                self.assertEqual((saved.out_path_len, bytes(saved.out_path)), (unknown, b""))

    async def test_unknown_route_needs_a_visitor_grant_with_a_real_relay_path(self):
        (key,), table, approved = self.visitors(64)
        self.bridge.contacts.update(Contact(public_key=key, out_path_len=-1, out_path=b""))
        relayed = dict(route="relayed", hops=2, path_hashes=["13", "37"])
        grants = table[key.hex()]
        # With the flood limits used up, a flooded DM is answered by a directed packet or not at all.
        self.use_up_floods(key, self.peer)
        for number, observed in enumerate((None, dict(route="direct", hops=0), dict(relayed, hops=3))):
            request_id = f"{number:064x}"
            self.assertTrue(settled(grants, request_id, observed))
            refused = await self.visitor_request("quote", key, request_id=request_id, observation=relayed,
                                                 path_hashes=["13", "37"], out_path="3713")
            self.assertNotIn("quote_token", refused)
            self.assertIsNotNone(grants.available(request_id))
        self.assertTrue(grants.offer("d6"*32, relayed))
        body = dict(operation="quote", timestamp=1900000000, text="reply", companion_name="console",
                    visitor=True, request_id="d6"*32)
        unbound = await self.worker.process(self.daemon, self.bridge, body, self.sender, key, request_bound=False)
        self.assertNotIn("quote_token", unbound)
        rid = "d5"*32
        self.assertTrue(grants.offer(rid, relayed, repath=True))
        self.assertNotIn("quote_token", await self.visitor_request("quote", key, request_id=rid,
                                                                   linktest=True, text=REPATH_REPLY))
        self.assertTrue(settled(approved, rid, relayed))
        self.set_route(255, b"")
        refused = await self.request("quote", request_bound=False, request_id=rid, observation=relayed)
        self.assertEqual(refused["reason"], "unknown route")
        quote = await self.request("quote", request_bound=True, request_id=rid)
        self.assertEqual((quote["route_hops"], quote["is_flood"]), (2, False))
        self.assertTrue(self.bridge.contacts.remove(key))
        self.assertNotIn("quote_token", await self.visitor_request("quote", key, request_id="d6"*32))
        self.assertFalse(self.radio.wires)

    async def test_unknown_visitor_route_is_revalidated_before_send(self):
        (key,), table, _ = self.visitors(64)
        grants = table[key.hex()]
        # With the flood limits used up, a relayed DM is answered along its reversed path.
        self.use_up_floods(key)
        for number, replacement in enumerate(((), (b"Z",), None)):
            with self.subTest(replacement=replacement):
                self.bridge.contacts.update(Contact(public_key=key, out_path_len=-1, out_path=b""))
                rid = f"{number:064x}"
                self.assertTrue(settled(grants, rid, dict(route="relayed", hops=1, path_hashes=["41"])))
                quote = await self.visitor_request("quote", key, request_id=rid)
                self.assertIn("quote_token", quote)
                if replacement is None:
                    # Same wire path, different contact state.
                    self.bridge.contacts.update(Contact(public_key=key, out_path_len=1, out_path=b"A"))
                else:
                    grants.entries[rid].route.path = replacement
                result = await self.visitor_request("send", key, request_id=rid, quote_token=quote["quote_token"])
                self.assertFalse(result["sent"], result)
                self.assertTrue(result.get("untransmitted"), result)
                self.assertIsNotNone(grants.available(rid))
                self.assertFalse(self.radio.wires)
        # The final contact update learned the exact same wire path. Rebuild
        # under the new contact state, then transmit just once.
        again = await self.visitor_request("quote", key, request_id=rid)
        self.assertEqual(again["expected_ack"], quote["expected_ack"])
        result = await self.visitor_request("send", key, request_id=rid, quote_token=again["quote_token"])
        self.assertTrue(result["sent"], result)
        self.assertEqual(len(self.radio.wires), 1)

    async def test_a_visitors_initial_reply_may_use_the_repeaters_whole_transmit_budget_and_no_more(self):
        (a,), table, approved = self.visitors(64)
        grants = table[a.hex()]
        first, second, mine = "d4"*32, "d5"*32, "d6"*32
        manager = self.engine.airtime_mgr
        limit = manager.get_stats()["max_airtime_ms"]
        # The share was three quarters. A visitor's own message is now answered on the
        # same terms as the approved handset's, and only the automatic follow-ups hold back.
        share = VISITOR_REPLY_SHARE
        self.assertEqual(share, 1.0)
        self.assertLess(FOLLOW_UP_SHARE, share)
        self.assertTrue(grants.offer(first) and grants.offer(second) and approved.offer(mine))
        # Neither is a follow-up: each is the one reply to a visitor's own message.
        self.assertFalse(grants.is_follow_up(first) or grants.is_follow_up(second))
        # Three texts of one length, so each costs the same time on air.
        first, second, mine = (dict(request_id=value, text=f"visitor reply {n}")
                               for n, value in enumerate((first, second, mine)))
        quote = await self.visitor_request("quote", a, **first)
        cost = quote["estimated_ms"]
        self.assertTrue((await self.visitor_request("send", a, quote_token=quote["quote_token"], **first))["sent"])
        await self.settled()
        # The proposed reply would take us 1 ms over the visitor's share of the minute.
        used = manager.get_stats()["current_airtime_ms"]
        manager.record_tx(limit * share - used - cost + 1)
        refused = await self.visitor_request("quote", a, **second)
        self.assertEqual((refused.get("reason"), "quote_token" in refused), ("airtime budget", False))
        # Refused before it was taken, so it can be asked for again when the minute has moved on.
        self.assertIsNotNone(grants.available(second["request_id"]))
        self.assertEqual(len(self.radio.wires), 1)
        # That share is the whole minute, so the approved handset's reply has no room either.
        refused = await self.request("quote", request_bound=True, **mine)
        self.assertEqual((refused.get("reason"), "quote_token" in refused), ("airtime budget", False))
        self.assertIsNotNone(approved.available(mine["request_id"]))
        # One message's worth below the share, the visitor's reply goes out, to the last millisecond.
        manager.tx_history.clear()
        manager.record_tx(limit * share - cost)
        quote = await self.visitor_request("quote", a, **second)
        self.assertIn("quote_token", quote)
        self.assertEqual(quote["estimated_ms"], cost)
        self.assertTrue((await self.visitor_request("send", a, quote_token=quote["quote_token"], **second))["sent"])
        await self.settled()
        self.assertEqual(manager.get_stats()["current_airtime_ms"], limit * share)
        self.assertEqual(len(self.radio.wires), 2)
        # A follow-up to the same visitor is still held to its smaller share.
        third = "d7"*32
        self.assertTrue(grants.offer(third))
        self.assertEqual(grants.offer_follow_ups(third, count=1), 1)
        from repeater.web.pilot_requests import follow_up_id
        manager.tx_history.clear()
        manager.record_tx(limit * FOLLOW_UP_SHARE - cost + 1)
        page = dict(request_id=follow_up_id(third, 1), text="visitor reply 3")
        self.assertEqual((await self.visitor_request("quote", a, **page))["reason"], "airtime budget")
        self.assertIn("quote_token", await self.visitor_request("quote", a, request_id=third, text="visitor reply 4"))

    async def test_visitor_airtime_share_is_rechecked_on_send_and_at_dispatch(self):
        from repeater.web.pilot_requests import follow_up_id
        (a,), table, _ = self.visitors(64)
        origin = "d8"*32
        grants = table[a.hex()]
        self.assertTrue(grants.offer(origin))
        self.assertEqual(grants.offer_follow_ups(origin, count=1), 1)
        manager = self.engine.airtime_mgr
        limit = manager.get_stats()["max_airtime_ms"]

        for request_id, share in ((origin, VISITOR_REPLY_SHARE), (follow_up_id(origin, 1), FOLLOW_UP_SHARE)):
            with self.subTest(share=share):
                kwargs = dict(request_id=request_id)
                manager.tx_history.clear()
                manager.record_tx(limit * (share - 0.10))
                quote = await self.visitor_request("quote", a, **kwargs)
                # Lower only the minute limit. The observed load and packet cost stay the
                # same, and the reply still fits under openHop's full limit.
                current = manager.get_stats()
                reduced = current | {"max_airtime_ms": limit * 0.80}
                with patch.object(manager, "get_stats", return_value=reduced):
                    refused = await self.visitor_request("send", a, quote_token=quote["quote_token"], **kwargs)
                self.assertEqual((refused["reason"], refused["untransmitted"]), ("airtime budget", True))
                self.assertIsNotNone(grants.available(request_id))

                # This time the limit changes only after the send check, at dispatch.
                quote = await self.visitor_request("quote", a, **kwargs)
                with patch.object(manager, "get_stats", side_effect=[current, reduced]):
                    refused = await self.visitor_request("send", a, quote_token=quote["quote_token"], **kwargs)
                self.assertEqual((refused["reason"], refused["untransmitted"]), ("declined before transmit", True))
                self.assertIsNotNone(grants.available(request_id))
                self.assertFalse(self.radio.wires)

    async def test_a_visitors_welcome_is_sent_from_the_follow_ups_of_their_own_message(self):
        from repeater.web.pilot_requests import VISITOR_FOLLOW_UPS, follow_up_id
        (a, b), table, _ = self.visitors(64, 128)
        origin = "d7"*32
        grants = table[a.hex()]
        self.assertTrue(grants.offer(origin))
        self.assertEqual(grants.offer_follow_ups(origin, count=VISITOR_FOLLOW_UPS), VISITOR_FOLLOW_UPS)
        ids = [origin] + [follow_up_id(origin, n) for n in range(1, VISITOR_FOLLOW_UPS + 2)]
        for number, request_id in enumerate(ids[:-1]):
            kwargs = dict(request_id=request_id, text=f"message {number}")
            # Never under another person's key.
            self.assertNotIn("quote_token", await self.visitor_request("quote", b, **kwargs))
            quote = await self.visitor_request("quote", a, **kwargs)
            self.assertIn("quote_token", quote, number)
            self.assertTrue((await self.visitor_request("send", a, quote_token=quote["quote_token"], **kwargs))["sent"])
            await self.settled()
        # One message, three transmissions, and no fourth.
        self.assertNotIn("quote_token", await self.visitor_request("quote", a, request_id=ids[-1]))
        self.assertEqual(len(self.radio.wires), 1 + VISITOR_FOLLOW_UPS)
        # A new message from the person withdraws what was left, between a quote and its send too.
        newer = "d8"*32
        self.assertTrue(grants.offer(newer))
        self.assertEqual(grants.offer_follow_ups(newer, count=VISITOR_FOLLOW_UPS), VISITOR_FOLLOW_UPS)
        kwargs = dict(request_id=follow_up_id(newer, 1))
        quote = await self.visitor_request("quote", a, **kwargs)
        grants.drop_follow_ups()
        self.assertFalse((await self.visitor_request("send", a, quote_token=quote["quote_token"], **kwargs))["sent"])
        self.assertEqual(len(self.radio.wires), 1 + VISITOR_FOLLOW_UPS)

    async def test_a_visitors_reply_is_not_sent_when_their_opportunities_are_gone_before_the_radio(self):
        (a,), table, _ = self.visitors(64)
        request_id = "d9"*32
        self.assertTrue(table[a.hex()].offer(request_id))
        quote = await self.visitor_request("quote", a, request_id=request_id)
        # The worker's connection ended, or the stage changed, between the quote and the send.
        table.clear()
        sent = await self.visitor_request("send", a, request_id=request_id, quote_token=quote["quote_token"])
        self.assertFalse(sent["sent"])
        self.assertFalse(self.radio.wires)

    async def test_follow_up_withdrawn_between_its_quote_and_its_send_is_not_transmitted(self):
        from repeater.web.pilot_requests import follow_up_id
        origin, grants = "c6"*32, RequestGrants()
        self.assertTrue(grants.offer(origin) and grants.offer_follow_ups(origin) == 4)
        kwargs = dict(request_id=follow_up_id(origin, 1), request_bound=True)
        with patch("repeater.web.pilot_events.request_grants", return_value=grants) as get_grants:
            quote = await self.request("quote", **kwargs)
            self.assertIn("quote_token", quote)
            grants.drop_follow_ups()                  # the person's new message arrives here
            answer = await self.request("send", quote_token=quote["quote_token"], **kwargs)
            self.assertEqual((answer["sent"], answer["reason"]), (False, "command or subscription changed"))
            # The same when the message arrives later still, while the repeater waits before it
            # transmits. The guard the repeater calls at that moment looks the grants up again.
            self.assertEqual(grants.offer_follow_ups(origin), 4)
            quote = await self.request("quote", **kwargs)
            self.assertIn("quote_token", quote)
            lookups = []

            def lookup(*args, **options):
                lookups.append(args)
                if len(lookups) == 2:                 # the first is the send request, the second the guard
                    grants.drop_follow_ups()
                return grants

            get_grants.side_effect = lookup
            answer = await self.request("send", quote_token=quote["quote_token"], **kwargs)
            self.assertEqual((answer["sent"], answer["reason"], answer.get("untransmitted"), len(lookups)),
                             (False, "declined before transmit", True, 2))
        self.assertFalse(self.radio.wires)

    async def test_mismatched_command_and_subscription_cannot_send(self):
        request_id = "ab"*32
        grants = RequestGrants()
        kwargs = dict(request_id=request_id, request_bound=True)
        self.assertTrue(grants.offer(request_id))
        with patch("repeater.web.pilot_events.request_grants", return_value=grants):
            quote = await self.request("quote", **kwargs)
            answer = await self.request("send", quote_token=quote["quote_token"],
                                        request_bound=True, request_id="aa"*32)
            self.assertFalse(answer["sent"])
            self.assertNotIn("quote_token", await self.request("quote", **kwargs))
            new_id = "cd"*32
            self.assertTrue(grants.offer(new_id))
            kwargs["request_id"] = new_id
            quote = await self.request("quote", **kwargs)
        with patch("repeater.web.pilot_events.request_grants", return_value=RequestGrants()):
            answer = await self.request("send", quote_token=quote["quote_token"], **kwargs)
            self.assertFalse(answer["sent"])
        self.assertFalse(self.radio.wires)

    async def test_lost_request_session_during_jitter_refuses_physical_send(self):
        kwargs = dict(request_id="ab"*32, request_bound=True)
        grants = RequestGrants()
        grants.offer(kwargs["request_id"])
        with patch("repeater.web.pilot_events.request_grants", return_value=grants) as get_grants:
            quote = await self.request("quote", **kwargs)
            original = self.engine.schedule_retransmit
            async def disconnect(*args, **kw):
                get_grants.return_value = None
                return await original(*args, **kw)
            with patch.object(self.engine, "schedule_retransmit", disconnect):
                result = await self.request("send", quote_token=quote["quote_token"], **kwargs)
            self.assertFalse(result["sent"])
        self.assertFalse(self.radio.wires)

    async def test_busy_state_changes_after_authorization(self):
        quote = await self.request("quote")
        self.engine.airtime_mgr.record_tx(50)
        answer = await self.request("send", quote_token=quote["quote_token"])
        self.assertEqual(answer["reason"], "local airtime changed")
        self.assertFalse(self.radio.wires)

    async def test_busy_quote_leaves_the_request_open(self):
        request_id = "ce"*32
        grants = RequestGrants()
        kwargs = dict(request_id=request_id, request_bound=True)
        self.assertTrue(grants.offer(request_id))
        with patch("repeater.web.pilot_events.request_grants", return_value=grants):
            async with self.engine._tx_lock:
                self.assertIn("busy", (await self.request("quote", **kwargs))["reason"])
            quote = await self.request("quote", **kwargs)
            self.assertIn("quote_token", quote)
            self.assertNotIn("quote_token", await self.request("quote", **kwargs))
            self.assertTrue((await self.request("send", quote_token=quote["quote_token"], **kwargs))["sent"])
            self.assertNotIn("quote_token", await self.request("quote", **kwargs))
        self.assertEqual(len(self.radio.wires), 1)

    async def test_send_declined_before_transmit_reopens_the_request_for_one_transmission(self):
        request_id = "cf"*32
        grants = RequestGrants()
        kwargs = dict(request_id=request_id, request_bound=True)
        self.assertTrue(grants.offer(request_id))
        with patch("repeater.web.pilot_events.request_grants", return_value=grants):
            quote = await self.request("quote", **kwargs)
            schedule = self.engine.schedule_retransmit
            async def invalidate(*args, **kw):
                self.set_route(-1, b"")
                return await schedule(*args, **kw)
            with patch.object(self.engine, "schedule_retransmit", invalidate):
                declined = await self.request("send", quote_token=quote["quote_token"], **kwargs)
            self.assertEqual((declined["sent"], declined["reason"], declined["untransmitted"]),
                             (False, "declined before transmit", True))
            self.assertFalse(self.radio.wires)
            self.assertNotIn(quote["expected_ack"], self.bridge._pending_ack_crcs)
            self.set_route(0, b"")
            again = await self.request("quote", **kwargs)
            self.assertEqual(again["expected_ack"], quote["expected_ack"])
            self.assertTrue((await self.request("send", quote_token=again["quote_token"], **kwargs))["sent"])
            self.assertNotIn("quote_token", await self.request("quote", **kwargs))
        self.assertEqual(len(self.radio.wires), 1)

    async def test_airtime_change_before_send_reopens_the_request(self):
        request_id = "d0"*32
        grants = RequestGrants()
        kwargs = dict(request_id=request_id, request_bound=True)
        self.assertTrue(grants.offer(request_id))
        with patch("repeater.web.pilot_events.request_grants", return_value=grants):
            quote = await self.request("quote", **kwargs)
            self.engine.airtime_mgr.record_tx(50)
            answer = await self.request("send", quote_token=quote["quote_token"], **kwargs)
            self.assertEqual((answer["reason"], answer["untransmitted"]), ("local airtime changed", True))
            again = await self.request("quote", **kwargs)
            self.assertTrue((await self.request("send", quote_token=again["quote_token"], **kwargs))["sent"])
        self.assertEqual(len(self.radio.wires), 1)

    async def test_radio_failure_after_admission_keeps_the_request_spent(self):
        request_id = "d1"*32
        grants = RequestGrants()
        kwargs = dict(request_id=request_id, request_bound=True)
        self.assertTrue(grants.offer(request_id))
        self.radio.reply = None
        with patch("repeater.web.pilot_events.request_grants", return_value=grants):
            quote = await self.request("quote", **kwargs)
            answer = await self.request("send", quote_token=quote["quote_token"], **kwargs)
            self.assertEqual((answer["sent"], answer["reason"]), (False, "handoff unconfirmed"))
            self.assertNotIn("untransmitted", answer)
            self.assertNotIn("quote_token", await self.request("quote", **kwargs))
        self.assertEqual(len(self.radio.wires), 1)

    async def test_pressure_missing_radio_profile_and_mode(self):
        async with self.engine._tx_lock:
            self.assertIn("busy", (await self.request("quote"))["reason"])
        self.radio.bandwidth *= 2
        self.assertIn("profile", (await self.request("quote"))["reason"])
        self.radio.bandwidth //= 2
        self.config["repeater"] = {"mode": "no_tx"}
        quote = await self.request("quote")
        self.assertFalse((await self.request("send", quote_token=quote["quote_token"]))["sent"])
        self.assertFalse(self.radio.wires)


if __name__ == "__main__":
    unittest.main()
