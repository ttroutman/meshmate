"""Two independently keyed companions and an in-memory radio exercise a full pilot exchange."""

import asyncio
import json
import math
import queue
import re
import time
import unittest
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

if not find_spec("repeater") or not find_spec("repeater.directed_reply"):
    raise unittest.SkipTest("requires staged openHop radio packages")

from openhop_core.companion.models import Contact
from openhop_core.node.handlers.ack import AckHandler
from openhop_core.protocol import CryptoUtils, Identity, LocalIdentity, Packet, PacketBuilder, PathUtils
from openhop_core.protocol.constants import PAYLOAD_TYPE_PATH
from repeater.companion.bridge import RepeaterCompanionBridge
from repeater.directed_reply import FOLLOW_UP_SHARE, VISITOR_REPLY_SHARE
from repeater.web import pilot_events
from repeater.web import pilot_requests
from repeater.web.pilot_requests import (
    FLOOD_HOP_MS, FLOOD_WAIT_MAX_MS, FLOODS_PER_PEER, MIRROR_PATIENCE, ROUTE_GRACE, SETTLE_MIN, SETTLE_QUIET,
)

from deploy.live import test_directed_reply as fixtures
from mesh_edge.commands import COMMANDS, Commands
from mesh_edge.config import Config
from mesh_edge.governor import Governor
from mesh_edge.live_help import ACK_WINDOW, LiveHelp
from mesh_edge.live_openhop import OpenHopPilot
from mesh_edge.pilot import REQUEST_GRACE_SECONDS, PilotSession
from mesh_edge.storage import connect
from mesh_edge.visitors import scope as visitor_scope


class MemoryFrame(bytes):
    """Marked bytes equivalent to the two synchronized values from the SX1262 callback."""


class PilotHarness(unittest.TestCase):
    hold_policy = "APPROVED_MENTIONS"
    deployment_review = ""
    linktest_scope = None
    dynamic_watches = False
    welcome = False     # the worker tells the station that this handset has not had its welcome
    limits = {}         # reply limits other than the ones the project ships with
    visitors = "off"    # the stage for people the station has not approved (LIVE_HELP.md)
    visitor_wywo = False

    def settle_wait(self, on):
        """Whether the first reply to a flooded DM waits for the repeaters, as it does on the station.

        Off in this harness, so a test reads the reply at once. The tests about that wait turn it on.
        """
        for name, value in (("SETTLE_MIN", SETTLE_MIN), ("SETTLE_QUIET", SETTLE_QUIET)):
            self.enterContext(patch.object(pilot_requests, name, value if on else 0))

    def setUp(self):
        self.settle_wait(False)
        self.assertEqual(COMMANDS, pilot_events.COMMANDS)
        loop = asyncio.new_event_loop()
        self.addCleanup(loop.close)
        run = loop.run_until_complete
        native = fixtures.DirectedTests()
        run(native.asyncSetUp())
        self.addCleanup(run, native.daemon.router.stop())
        self.addCleanup(run, native.daemon.dispatcher.stop())
        station = native.sender.hex()
        peer = native.peer.hex()
        # Advance only wall time between requests to exercise the actual cooldown.
        self.now = int(time.time())

        def clock():
            return self.now

        self.enterContext(patch("time.time", clock))
        self.run_async = run
        self.native = native
        self.channel = "#austin"
        self.channel_key = pilot_events._public_key(self.channel)
        self.trial_channel = None if self.deployment_review else "#testing"

        async def configure_channel():
            if self.visitor_wywo:
                native.bridge.set_channel(0, "Public", pilot_events._public_key("Public"))
            native.bridge.set_channel(1, self.channel, self.channel_key)
            if self.trial_channel:
                native.bridge.set_channel(
                    6, self.trial_channel, pilot_events._public_key(self.trial_channel)
                )

        run(configure_channel())
        # A second handset, which the station has not approved. Only the visitor tests use it.
        self.visitor_identity = LocalIdentity(bytes(range(96, 128)))
        staged = {}
        if self.visitors != "off":
            staged["visitors"] = self.visitors
        if self.visitors == "named":
            staged["visitor_keys"] = [self.visitor_identity.get_public_key().hex()]
        if self.visitor_wywo:
            staged["visitor_wywo"] = True
        config = Config(
            mode="ENABLED" if self.deployment_review else "PILOT",
            deployment_review=self.deployment_review,
            live_commands=True,
            live_help=True,
            linktest_live=self.linktest_scope,
            operator_approved=True,
            pilot_companion_key=station,
            pilot_companion_name="console",
            users={peer: "Tester"},
            channels=(self.channel, "Public") if self.visitor_wywo else (self.channel,),
            trial_channel=self.trial_channel,
            hold_policy=self.hold_policy,
            community_review="Synthetic channel review"
            if self.hold_policy == "APPROVED_MENTIONS"
            else "",
            linkiq=True,
            wywo=True,
            meshdiag=True,
            **self.limits,
            **staged,
            **({"visitor_review": "Synthetic review of answering anyone."} if self.visitors == "open" else {}),
        )
        self.db = connect()
        self.addCleanup(self.db.close)
        self.commands = Commands(self.db, config, clock)
        governor = Governor(self.db, config, self.commands, clock)
        self.commands.on_leave = governor.forget
        self.client = OpenHopPilot(
            Path("/unused"),
            "console",
            station,
            peer,
            live_commands=True,
            channels=config.channels,
            trial_channel=self.trial_channel,
            deployment_review=self.deployment_review,
            linktest_live=self.linktest_scope,
            visitors=self.visitors,
            visitor_keys=tuple(staged.get("visitor_keys", ())),
            visitor_wywo=self.visitor_wywo,
        )
        self.responder = LiveHelp(governor, self.client, station)
        self.stream = pilot_events.frames(
            native.bridge,
            station,
            peer,
            run,
            lambda: True,
            native.daemon.dispatcher,
            {
                "mode": "commands-v1",
                "live_commands": True,
                "linktest_live": self.linktest_scope,
                "name": "console",
                "alias": "Tester",
                "channels": list(config.channels),
                "trial_channel": self.trial_channel,
                "hold_policy": config.hold_policy,
                "community_review": config.community_review,
                "service_mode": config.mode,
                "deployment_review": self.deployment_review,
                **staged,
            }, linktest_live=self.linktest_scope, wywo_watches=self.dynamic_watches, wywo_all_posts=self.dynamic_watches, welcome=self.welcome,
            # In service the client sends this as a header when it connects.
            visitors=visitor_scope(staged["visitors"], staged.get("visitor_keys", ())) if staged.get("visitors") else None,
            visitor_wywo=self.visitor_wywo,
        )
        self.addCleanup(self.stream.close)
        greeting = {"type": "connected", "verified_channels": list(config.channels)}
        if self.welcome:
            # In service the client sends the request as a header when it connects.
            self.client.welcome = self.client._welcome_asked = True
            greeting["welcome"] = True
        if self.linktest_scope:
            greeting["linktest_live"] = self.linktest_scope
        if self.trial_channel:
            greeting["verified_trial_channel"] = self.trial_channel
        if self.visitors != "off":
            greeting["visitors"] = self.visitors
        if self.visitor_wywo:
            greeting["visitor_wywo"] = True
        actual = self.frame()
        if self.dynamic_watches:
            installed = actual.pop("available_channels")
            self.assertTrue({self.channel, self.trial_channel} <= set(installed))
            self.assertEqual(set(installed), self.client.wywo_available)
            self.assertTrue(self.client.wywo_all_posts_negotiated)
        self.assertEqual(actual, greeting)
        self.assertFalse(self.responder.armed())
        self.responder.arm()
        self.sub = pilot_events._sessions[(id(native.bridge), peer)]
        self.received_ack = asyncio.Event()

        async def peer_sends_ack(pkt, **kwargs):
            self.assertTrue(pkt.is_route_direct())
            await native.bridge.process_received_packet(pkt)
            self.received_ack.set()
            return True

        self.phone = RepeaterCompanionBridge(
            LocalIdentity(bytes(range(32, 64))), peer_sends_ack
        )
        self.phone.contacts.add(Contact(public_key=native.sender, out_path_len=0))
        native.daemon.dispatcher.register_fallback_handler(native.daemon.router.enqueue)

        # Cross only the HTTP boundary in memory. Quote, route authorization,
        # packet encoding and delivery still use the staged station packages.
        def post(body, endpoint=None):
            if self.dynamic_watches and endpoint == "/api/companion/wywo_watches":
                self.assertEqual((body["station"], body["peer"], body["companion"]), (station, peer, "console"))
                return run(pilot_events.configure_watches(
                    native.bridge, peer, body["session"], body["channels"], body.get("all_posts"),
                    body.get("visitor_watches")))
            self.assertIsNone(endpoint)
            addressed = native.peer
            if "visitor" in body:
                # As the endpoint does: a reply goes to the key the request names. The
                # endpoint's own check of that key is tested in test_pilot_auth.py.
                self.assertIn(self.visitors, ("named", "open"))
                addressed = bytes.fromhex(body["pub_key"])
            else:
                self.assertEqual(body["pub_key"], peer)
            result = run(
                native.worker.process(
                    native.daemon, native.bridge, body, native.sender, addressed
                )
            )
            return result

        self.enterContext(patch.object(self.client, "_post", side_effect=post))
        self.enterContext(
            patch("mesh_edge.live_openhop._resources_ok", return_value=True)
        )

    def use_up_floods(self, *keys):
        """The station has flooded all it may to each key (the approved handset's when none is named).

        A DM that arrived by flood is answered by flood while the station's limits have room.
        With the flood limits used up, a relayed DM is answered along its reversed path, and
        any flooded DM by a directed packet, which is what the tests that call this are about.
        """
        self.native.use_up_floods(*keys)

    def frame(self):
        event = json.loads(next(self.stream).removeprefix("data: "))
        self.client._last_event = time.monotonic()
        return self.client._event(event)

    def receive(self, packet, *, expect_event=True, timeout=5):
        wire = MemoryFrame(packet.write_to())
        wire.edge_rx_metrics = (-106, -3.5)
        self.run_async(
            self.native.daemon.dispatcher._process_received_packet(
                wire, *wire.edge_rx_metrics
            )
        )

        async def wait_for_result():
            if not expect_event:
                router = self.native.daemon.router
                while not router.queue.empty() or router._in_flight:
                    await asyncio.sleep(0.005)
                self.assertTrue(self.sub.queue.empty(), "unexpected pilot event")
                return
            while self.sub.queue.empty():
                await asyncio.sleep(0.005)

        self.run_async(asyncio.wait_for(wait_for_result(), timeout))

    async def wait_for_request_ack(self, wire_index, expected_tag):
        # The native DM handler schedules its protocol ACK independently of
        # publishing the command. Match this request's ACK at the memory radio,
        # then let the router finish its TX and the local copy of the packet.
        router = self.native.daemon.router
        expected_prefix = expected_tag.to_bytes(4, "little")
        matched = False
        while True:
            for wire in self.native.radio.wires[wire_index:]:
                wire_index += 1
                packet = Packet()
                packet.read_from(wire)
                if (
                    packet.get_payload_type() == AckHandler.payload_type()
                    and packet.payload[:4] == expected_prefix
                ):
                    matched = True
            if (
                matched
                and not router._inject_lock.locked()
                and router.queue.empty()
                and not router._in_flight
            ):
                return
            await asyncio.sleep(0.005)

    def request(self, text, *, await_protocol_ack=True, timeout=5, advance=61, ack_path=None):
        self.now += advance
        outgoing, expected_tag = PacketBuilder.create_text_message(
            contact=self.phone.contacts.get_proxy_by_key(self.native.sender),
            local_identity=self.phone._identity,
            message=text,
            message_type="direct",
            attempt=0,
            txt_type=0,
            timestamp=self.now,
        )
        wire_index = len(self.native.radio.wires)
        self.receive(outgoing, timeout=timeout)
        self.assertFalse(
            self.sub.queue.empty(),
            "registered companion did not receive the synthetic DM",
        )
        event = self.frame()
        self.assertEqual(event["request_id"], outgoing.calculate_packet_hash().hex())
        if await_protocol_ack:
            self.run_async(
                asyncio.wait_for(self.wait_for_request_ack(wire_index, expected_tag), 5)
            )
        if ack_path is not None:
            (wire,) = self.native.radio.wires[wire_index:]
            ack = Packet()
            ack.read_from(wire)
            self.assertEqual(ack.get_payload_type(), AckHandler.payload_type())
            self.assertTrue(ack.is_route_direct())
            self.assertEqual(ack.get_path_hashes(), ack_path)
        return event

    def relays(self, count):
        """The hashes of that many invented repeaters, in the order a handset's flood passed them."""
        return [(0x4100 + number).to_bytes(2, "big") for number in range(count)]

    def receive_relayed_dm(self, handset, text, hashes, advance=61, *, expect_event=True):
        """Deliver an encrypted flood and let the station finish its native PATH return.

        hashes: the relays it came through, or none for a flood heard with no relay between.
        expect_event: False for a message the station passes on only later (MULTI)."""
        self.native.daemon.path_helper = None
        self.now += advance
        outgoing, _ = PacketBuilder.create_text_message(
            contact=handset.contacts.get_proxy_by_key(self.native.sender),
            local_identity=handset._identity, message=text, message_type="flood", timestamp=self.now,
        )
        if hashes:
            outgoing.set_path(b"".join(hashes), PathUtils.encode_path_len(len(hashes[0]), len(hashes)))
        start = len(self.native.radio.wires)
        self.receive(outgoing, expect_event=expect_event)

        async def wait_for_path():
            while len(self.native.radio.wires) == start:
                await asyncio.sleep(0.005)
            await self.native.settled()

        self.run_async(asyncio.wait_for(wait_for_path(), 5))
        (wire,) = self.native.radio.wires[start:]
        packet = Packet()
        packet.read_from(wire)
        self.assertEqual(packet.get_payload_type(), PAYLOAD_TYPE_PATH)

    def flood_dm(self, handset, text):
        """A DM that the handset flooded, heard by the station with no relay between. The frame it raised."""
        self.now += 61
        outgoing, _ = PacketBuilder.create_text_message(
            contact=handset.contacts.get_proxy_by_key(self.native.sender),
            local_identity=handset._identity, message=text, message_type="flood", timestamp=self.now,
        )
        self.receive(outgoing)
        # The companion answers a flood with its PATH, which carries the receipt.
        self.run_async(self.native.settled())
        return outgoing

    def read_flooded_reply(self, reader, packet):
        """A handset receives a flooded reply. Its PATH return carries the receipt to the station."""
        self.assertTrue(packet.is_route_flood())
        received = asyncio.Event()

        async def return_path(response, **kwargs):
            self.assertEqual(response.get_payload_type(), PAYLOAD_TYPE_PATH)
            await self.native.bridge.process_received_packet(response)
            received.set()
            return True

        handler = self.native.bridge._protocol_response_handler
        # The memory radio has only one copy. Skip waiting for better copies.
        with patch.object(reader, "_packet_injector", return_path), patch.object(handler.return_path_teacher, "_settle_s", 0):
            self.run_async(reader.process_received_packet(packet))
            self.run_async(asyncio.wait_for(received.wait(), 4))
            self.run_async(handler.wait_for_pending_reciprocals())
            self.run_async(handler.return_path_teacher.wait_for_pending())
        return packet.decrypted["text"]

    def plain(self, packet, reader):
        """What a reply says to the radio it is for, read without a receipt: timestamp, attempt, text."""
        secret = Identity(self.native.sender).calc_shared_secret(reader._identity.get_private_key())
        plain = CryptoUtils.mac_then_decrypt(secret[:16], secret, bytes(packet.payload[2:]))
        return int.from_bytes(plain[:4], "little"), plain[4] & 3, plain[5:].split(b"\0")[0].decode()

    def receipt_time(self, flood, relays):
        """Seconds the receipt of a flooded reply is given to come back through that many relays.

        Half a second, and for every relay six times the reply's time on air and FLOOD_HOP_MS
        more, FLOOD_WAIT_MAX_MS at most (flood_wait_ms in pilot_requests.py, written out here
        as it is specified). The worker never waits less than ACK_WINDOW, which is also what
        it waits when the station knows of no relay.

        The time on air is that of the memory radio's settings, so the seconds that come of
        it belong to this harness. A test states what follows from them and from the named
        constants, and pins no such number.
        """
        on_air = self.native.engine.airtime_mgr.calculate_airtime(len(flood.write_to()))
        return max(ACK_WINDOW, min(FLOOD_WAIT_MAX_MS, 500 + (6 * on_air + FLOOD_HOP_MS) * relays) / 1000)

    def states(self, handset=None):
        """How the ledger holds each transmission to the approved handset, oldest first. Given a
        visitor's handset: each transmission to visitors.

        In service a pass of its own settles a reply that has waited its time out (tick in
        mesh_edge/service.py). Nothing makes that pass here between two messages, so this does.
        """
        self.responder.governor.prune()
        table = "delivery_transactions"
        if handset not in (None, self.phone):
            self.desk.prune()
            table = "visitor_replies"
        return [row[0] for row in self.db.execute(f"SELECT state FROM {table} ORDER BY created, rowid")]

    def second_by_second(self, seconds):
        """Let that much time pass, the session having its turn every second as it has in service.

        What it transmitted. For the harnesses below that have a session (after). One step of
        many seconds would also skip what was due in between and had run out of time by its end.
        """
        sent = []
        for _ in range(seconds):
            sent += self.after(1)
        return sent

    def exchange(self, event, before_ack=None, session=None, *, immediate=False):
        before = len(self.native.radio.wires)
        if session:
            session.events.put_nowait((session.generation, time.monotonic(), event))
            session.drain()
            if immediate:
                self.assertIsNone(session.pending_dm)
            else:
                self.assertIsNotNone(session.pending_dm)
                self.run_async(asyncio.sleep(REQUEST_GRACE_SECONDS + 0.01))
                session.drain()
            self.assertEqual(session.last_decision, "IN_FLIGHT")
        else:
            self.assertEqual(self.responder.handle(event), "IN_FLIGHT")
        replies = []
        for data in self.native.radio.wires[before:]:
            packet = Packet()
            packet.read_from(data)
            if packet.get_payload_type() == 2:
                replies.append(packet)
        self.assertEqual(len(replies), 1)
        self.assertTrue(replies[0].is_route_direct())
        if before_ack:
            before_ack()
        self.received_ack.clear()
        self.run_async(self.phone.process_received_packet(replies[0]))
        self.run_async(asyncio.wait_for(self.received_ack.wait(), 3))
        ack = self.frame()
        self.assertEqual(ack["type"], "ack")
        if session:
            session.events.put_nowait((session.generation, time.monotonic(), ack))
            session.drain()
            self.assertEqual(session.status()["last_delivery_state"], "ACKNOWLEDGED")
        else:
            self.assertTrue(self.responder.acknowledge(ack["tag"]))
        self.assertEqual(self.responder.handle(event), "duplicate request")
        with self.assertRaises(queue.Empty):
            self.sub.queue.get_nowait()
        return replies[0].decrypted["text"]


class LiveLinkTestRoundTrip(PilotHarness):
    linktest_scope = "#bot"

    def live_feature(self, answers=None):
        from mesh_edge.inference import Headroom
        from mesh_edge.linktest_live import LiveLinkTest
        from mesh_edge.linktest_shadow import Shadow

        from mesh_edge import features

        shadow = Shadow(self.db, {}, clock=lambda: self.now)
        config = self.responder.governor.config
        governor = self.responder.governor
        # Wired as the service wires it (mesh_edge/service.py).
        return LiveLinkTest(shadow, config, {}, None, Headroom, answers=answers,
                            welcome=lambda: governor.commands.tour_intro() if governor.welcome_owed() else None,
                            describe=lambda question, previous, topic=None: features.describe(
                                question, config, previous, topic=topic))

    def public_exchange(self, command, path=b""):
        from openhop_core.protocol.crypto import CryptoUtils
        from repeater.web.bot_events import BOT_KEY
        from repeater.web.bot_reply import BotReplies
        from mesh_edge.live_openhop import BOT_REPLY

        native = BotReplies()
        def public_post(body, endpoint):
            self.assertEqual(endpoint, BOT_REPLY)
            if body["operation"] == "send":
                self.assertFalse(self.db.in_transaction)
                self.assertEqual(self.db.execute("SELECT count(*) FROM linktest_channel_receipts").fetchone()[0], 1)
            return self.run_async(native.process(self.native.daemon, self.native.bridge, body,
                                                 self.native.sender, self.native.peer))
        request = PacketBuilder.create_group_datagram(
            "#bot", self.phone._identity, command, "Joe", [{"name":"#bot","secret":BOT_KEY}], self.now)
        request.set_path(path)
        self.receive(request)
        event = self.frame()
        self.assertEqual((event["via"], event["sender"], event["text"]), ("channel", "Joe", command.upper()))
        self.assertNotIn("public_key", event)
        feature = self.live_feature()
        session = PilotSession(self.client, self.responder, linktest_live=feature.answer,
                               linktest_admitted=feature.admitted)
        session.connected, session.generation = True, 1
        session.events.put((1,time.monotonic(),event))
        session.drain()
        self.run_async(asyncio.sleep(REQUEST_GRACE_SECONDS + 0.02))
        with patch.object(self.client,"_post",side_effect=public_post):
            before = len(self.native.radio.wires)
            session.drain()
            self.assertEqual(session.last_linktest_decision, "SUBMITTED")
            self.assertEqual(len(self.native.radio.wires), before + 1)
            pkt = Packet()
            pkt.read_from(self.native.radio.wires[-1])
            self.assertEqual((pkt.get_payload_type(), pkt.is_route_flood()), (5, True))
            plain = CryptoUtils.mac_then_decrypt(BOT_KEY, BOT_KEY.ljust(32,b"\0"), bytes(pkt.payload[1:]))
            line = plain[5:].rstrip(b"\0").decode()
            self.assertLessEqual(len(line.encode()), 150)
            quote_ms = self.db.execute("SELECT estimated_ms FROM delivery_transactions").fetchone()[0]
            manager = self.native.engine.airtime_budgets.for_radio(None)
            self.assertEqual(quote_ms, manager.calculate_airtime(len(self.native.radio.wires[-1])))
            name, addressed_reply = line.split(": ", 1)
            self.assertEqual(name, "console")
            self.assertTrue(addressed_reply.startswith("@[Joe] "), addressed_reply)
            self.assertEqual(self.responder.governor.send_linktest(event, self.native.sender.hex(), self.client,
                                                                   addressed_reply), "duplicate request")
            self.assertEqual(len(self.native.radio.wires), before + 1)
            return addressed_reply

    def test_public_request_reaches_worker_and_returns_one_mention_on_same_channel(self):
        self.assertTrue(self.public_exchange("llm alive").startswith("@[Joe] Online."))

    def test_public_direct_ping_reports_snr_from_this_reception(self):
        self.assertIn("Pong, direct. I hear you at SNR -3.5 dB.", self.public_exchange("llm ping"))

    def test_public_relayed_ping_labels_the_last_hop(self):
        reply = self.public_exchange("llm ping", bytes.fromhex("12ab"))
        self.assertIn("Pong via 2 repeaters (12>ab). SNR -3.5 dB is ab's signal, not yours.", reply)

    def test_public_path_returns_the_observed_relay_hashes_in_order(self):
        reply = self.public_exchange("llm path", bytes.fromhex("12ab"))
        self.assertIn("you>12>ab>me: 2 repeaters", reply)

    def test_repath_sends_one_encrypted_dm_and_learns_the_handset_route(self):
        from mesh_edge.linktest_live import REPATH_REPLY
        from repeater.web import pilot_requests
        self.assertEqual(REPATH_REPLY, pilot_requests.REPATH_REPLY)
        self.native.daemon.path_helper = None
        self.sub.welcome = True
        event = self.request("repath")
        self.assertEqual((event["via"], event["text"]), ("dm", "LLM REPATH"))
        self.assertNotIn("follow_ups", event)
        text = self.live_feature().answer(event)
        self.assertEqual(text, REPATH_REPLY)
        start = len(self.native.radio.wires)
        send = self.responder.governor.send_linktest
        self.assertEqual(send(event, self.native.sender.hex(), self.client, text), "IN_FLIGHT")
        (wire,) = self.native.radio.wires[start:]
        reply = Packet()
        reply.read_from(wire)
        self.assertEqual(reply.get_payload_type(), 2)
        self.assertTrue(reply.is_route_flood())
        self.assertNotIn(text.encode(), wire)
        self.assertEqual(reply.get_path_hash_count(), 0)
        # The phone received this flood over a route G3 hadn't learned.
        learned = bytes.fromhex("123456789abc")
        reply.set_path(learned, PathUtils.encode_path_len(2, 3))
        async def return_path(pkt, **kwargs):
            self.assertEqual(pkt.get_payload_type(), PAYLOAD_TYPE_PATH)
            await self.native.bridge.process_received_packet(pkt)
            self.received_ack.set()
            return True
        self.phone._packet_injector = return_path
        self.run_async(self.phone.process_received_packet(reply))
        self.run_async(asyncio.wait_for(self.received_ack.wait(), 4))
        self.assertEqual(reply.decrypted["text"], text)
        self.assertTrue(self.responder.acknowledge(self.frame()["tag"]))
        saved = self.native.bridge.contacts.get_proxy_by_key(self.native.peer)
        self.assertEqual((saved.out_path_len, bytes(saved.out_path)), (0x43, learned))
        self.assertEqual(send(event, self.native.sender.hex(), self.client, text), "duplicate request")
        teacher = self.native.bridge._protocol_response_handler.return_path_teacher
        self.run_async(teacher.wait_for_pending())

    def test_repath_hint_survives_grant_expiry_without_renewal_by_directed_ping(self):
        from repeater.web import pilot_requests

        # Advance the station's grant and reception clocks with the worker's
        # simulated clock. The radio and asyncio still run on real time.
        clock = self.enterContext(patch.object(pilot_events, "time", wraps=time))
        self.enterContext(patch.object(pilot_requests, "time", clock))
        offset = time.monotonic() - self.now
        clock.monotonic.side_effect = lambda: self.now + offset
        hashes = [bytes((i, i + 1)) for i in range(32, 44)]
        self.receive_relayed_dm(self.phone, "REPATH", hashes)
        repath = self.frame()
        self.assertEqual(repath["text"], "LLM REPATH")
        feature = self.live_feature()

        def send_reply(event):
            start = len(self.native.radio.wires)
            self.assertEqual(self.responder.governor.send_linktest(
                event, self.native.sender.hex(), self.client, feature.answer(event)), "IN_FLIGHT")
            (wire,) = self.native.radio.wires[start:]
            packet = Packet()
            packet.read_from(wire)
            self.assertEqual(packet.get_payload_type(), 2)
            return packet

        # No reciprocal PATH or delivery confirmation reaches G3. The next
        # directed request arrives with all its relay hashes consumed.
        self.assertTrue(send_reply(repath).is_route_flood())
        self.assertEqual(self.sub.last_relayed_dm[2], 600)
        ping = self.request("PING", advance=123, ack_path=hashes[::-1])
        self.assertNotIn(repath["request_id"], self.sub.bot_dm_grants.entries)
        self.assertEqual(ping["observation"]["route"], "unknown")
        reply = send_reply(ping)
        self.assertTrue(reply.is_route_direct())
        self.assertEqual(reply.get_path_hashes(), hashes[::-1])
        reply.set_path(b"", PathUtils.encode_path_len(2, 0))
        self.run_async(self.phone.process_received_packet(reply))
        self.run_async(asyncio.wait_for(self.received_ack.wait(), 3))
        self.assertEqual(reply.decrypted["text"], "Pong.")
        self.assertTrue(self.responder.acknowledge(self.frame()["tag"]))

        # The directed PING did not restart the original ten-minute window
        # or change the contact. A further PING must not trigger a flood.
        later = self.request("PING", advance=600 - 123, ack_path=[])
        self.assertNotIn("short_ping", later)
        expired = send_reply(later)
        self.assertTrue(expired.is_route_direct())
        self.assertEqual(expired.get_path_hashes(), [])
        saved = self.native.bridge.contacts.get_proxy_by_key(self.native.peer)
        self.assertEqual((saved.out_path_len, bytes(saved.out_path)), (0, b""))

    def test_approved_dm_ping_receives_directed_answer_and_transport_ack(self):
        event = self.request("llm ping")
        self.assertEqual((event["via"],event["text"]), ("dm","LLM PING"))
        before = len(self.native.radio.wires)
        # Empty archives have no modulation-specific reference. The production
        # responder still reports exactly what the verified physical RX supplied.
        text = self.live_feature().answer(event)
        self.assertIsInstance(text, str)
        self.assertIn("SNR", text)
        self.assertEqual(self.responder.governor.send_linktest(event,self.native.sender.hex(),self.client,text),
                         "IN_FLIGHT")
        self.assertEqual(len(self.native.radio.wires), before+1)
        pkt = Packet()
        pkt.read_from(self.native.radio.wires[-1])
        self.assertTrue(pkt.is_route_direct())
        self.run_async(self.phone.process_received_packet(pkt))
        self.run_async(asyncio.wait_for(self.received_ack.wait(),3))
        self.assertTrue(self.responder.acknowledge(self.frame()["tag"]))
        self.assertEqual(pkt.decrypted["text"],text)

    def test_private_link_commands_reach_the_approved_handset_while_public_stage_is_live(self):
        mesh = "Mesh here, last 10 min: 3.2 packets/min heard. Normal for this site."
        feature = self.live_feature({"mesh": lambda key, obs: mesh})
        session = PilotSession(self.client, self.responder, linktest_live=feature.answer,
                               linktest_admitted=feature.admitted)
        session.connected, session.generation = True, 1
        no_route = "Route not visible over a saved path. Reset Path, then send path."
        requests = (
            ("llm alive", "LLM ALIVE", "Online. Try ping, path, health or HELP."),
            ("llm help", "LLM HELP", "PING = how well I hear you. PATH = your route. MULTI = all routes in 6 s."),
            ("llm about", "LLM ABOUT", "Link-test bot at station"),
            # These directed DM packets do not record the traversed route. Each request here comes more
            # than ten minutes after the last reply, so nothing is known about delivery, and a reading
            # and a route that could not be read are kept to five cipher blocks (LINKTEST.md).
            ("llm ping", "LLM PING", "Pong. SNR -3.5 dB, yours or a repeater's: a saved path hides which."),
            ("ping", "LLM PING", "a saved path hides which."),
            ("llm path", "LLM PATH", no_route),
            ("llm multi", "LLM MULTI", "this DM used a saved path: one route, which I can't see."),
            ("llm trace", "LLM TRACE", "trace is not available on this station."),
            ("llm health", "LLM HEALTH", "Station is up."),
            # A question in plain words is answered from the same measurements, and says what it understood.
            ("How did my signal reach you?", "LLM ASK", no_route),
            ("hey bot, can you hear me?", "LLM ASK", "Signal: SNR -3.5 dB, yours or a repeater's: a saved path hides which."),
            ("is the station ok?", "LLM ASK", "Station is up."),
            ("how busy is the mesh tonight", "LLM ASK", mesh),
            # What the station offers is told from its own lines (mesh_edge/features.py).
            ("what can you do", "LLM ASK", "I can test your signal (PING), log it (LINK), show mesh traffic (MESH)"),
            ("can i delete what you keep about me", "LLM ASK", "Send LEAVE and I delete everything I keep about you"),
            ("what is for dinner?", "LLM ASK", "Not sure what you asked. Try: can you hear me?"),
        )
        for raw, command, expected in requests:
            with self.subTest(command=command):
                self.now += 601  # Independent requests outside each governor window.
                event = self.request(raw, timeout=9 if command == "LLM MULTI" else 5)
                self.assertEqual((event["via"], event["text"]), ("dm", command))
                self.assertEqual(event["public_key"], self.native.peer.hex())
                before = len(self.native.radio.wires)
                session.events.put((session.generation, time.monotonic(), event))
                session.drain()
                self.run_async(asyncio.sleep(REQUEST_GRACE_SECONDS + 0.02))
                session.drain()
                self.assertEqual(session.last_linktest_decision, "IN_FLIGHT")
                self.assertEqual(len(self.native.radio.wires), before + 1)
                reply = Packet()
                reply.read_from(self.native.radio.wires[-1])
                self.assertTrue(reply.is_route_direct())
                self.received_ack.clear()
                self.run_async(self.phone.process_received_packet(reply))
                self.run_async(asyncio.wait_for(self.received_ack.wait(), 3))
                ack = self.frame()
                session.events.put((session.generation, time.monotonic(), ack))
                session.drain()
                self.assertEqual(session.status()["last_linktest_decision"], "ACKNOWLEDGED")
                self.assertIn(expected, reply.decrypted["text"])
                self.assertLessEqual(len(reply.decrypted["text"].encode()), 150)
        # A sign-off is received and understood, and nothing is transmitted for it.
        for text in ("ok thanks, 73", "ok"):
            self.now += 601
            event = self.request(text)
            self.assertEqual((event["text"], event["question"]), ("LLM ASK", text))
            before = len(self.native.radio.wires)
            session.events.put((session.generation, time.monotonic(), event))
            session.drain()
            self.run_async(asyncio.sleep(REQUEST_GRACE_SECONDS + 0.02))
            session.drain()
            self.assertEqual(session.last_linktest_decision, "silent")
            self.assertEqual(len(self.native.radio.wires), before)
        self.now += 601
        legacy = self.request("help?")
        self.assertEqual((legacy["type"], legacy["text"]), ("dm", "HELP"))
        text = self.exchange(legacy, session=session)
        self.assertTrue(text.startswith("Send HELP and a topic: "), text)
        for topic in ("PING", "WYWO", "LINK", "MESH", "1 reply/min, 3 per 10 min"):
            self.assertIn(topic, text)
        self.assertLessEqual(len(text.encode()), 120)
        # HELP PING is an edge command now, and gives the link-test bot's own help line.
        self.now += 601
        topic = self.request("help ping")
        self.assertEqual((topic["type"], topic["text"]), ("dm", "HELP PING"))
        self.assertIn("PING = how well I hear you.", self.exchange(topic, session=session))

    def test_full_150_byte_linktest_dm_has_a_physical_cost_and_legacy_stays_120(self):
        event = self.request("llm help")
        text = "é" * 75
        stamp = int(self.now)
        with self.assertRaises(ValueError):
            self.client.quote(self.native.peer.hex(), text, stamp, request_id=event["request_id"])
        with self.assertRaises(ValueError):
            self.client.quote(self.native.peer.hex(), text + "x", stamp, request_id=event["request_id"],
                              linktest=True)
        state = self.responder.governor.send_linktest(event, self.native.sender.hex(), self.client, text)
        self.assertEqual(state, "IN_FLIGHT")
        wire = self.native.radio.wires[-1]
        manager = self.native.engine.airtime_budgets.for_radio(None)
        actual_quote = self.db.execute("SELECT estimated_ms FROM delivery_transactions").fetchone()[0]
        self.assertEqual(actual_quote, manager.calculate_airtime(len(wire)))
        packet = Packet()
        packet.read_from(wire)
        self.run_async(self.phone.process_received_packet(packet))
        self.run_async(asyncio.wait_for(self.received_ack.wait(), 3))
        self.assertTrue(self.responder.acknowledge(self.frame()["tag"]))
        self.assertEqual(packet.decrypted["text"], text)


class CommandRoundTrip(PilotHarness):
    def test_operator_discovery_governor_reservation_validated_by_native_transport(self):
        from repeater.web.manual_advert import ManualAdvert
        gov = self.responder.governor
        self.native.daemon.advert_helper = None
        sign_key = "65"*32
        gov.kill()
        gov.config = gov.config.updated({"allow_manual_advert": True, "manual_advert_key": sign_key})
        self.responder.arm()
        native = ManualAdvert()

        def post(body, endpoint):
            self.assertEqual(endpoint, "/api/companion/manual_advert")
            self.assertNotIn(sign_key, str(body))
            if body["operation"] == "send":
                self.assertFalse(self.db.in_transaction)
                reserved = self.db.execute("SELECT token FROM manual_advert_receipts").fetchone()["token"]
                self.assertIn(reserved, body["proof"]["statement"].split("|"))
            return self.run_async(native.process(
                self.native.daemon, self.native.bridge, "console", self.native.sender,
                body["operation"], body.get("quote_token"), signing_key=sign_key, proof=body.get("proof"),
            ))

        with patch.object(self.client, "_post", side_effect=post):
            before = len(self.native.radio.wires)
            request = "23"*16
            action = gov.manual_advert(self.native.sender.hex(), self.client, request)
            self.assertEqual(action, "submitted single local advert")
            self.assertEqual(gov.manual_advert(self.native.sender.hex(), self.client, request), "duplicate request")
            self.assertEqual(len(self.native.radio.wires), before + 1)

    def test_operator_flood_advert_is_debited_once_and_refunded_when_the_station_never_transmits(self):
        from repeater import directed_reply
        from repeater.web.manual_advert import ManualAdvert
        gov = self.responder.governor
        self.native.daemon.advert_helper = None
        self.native.engine.tx_delay_factor = 0
        sign_key = "65"*32
        gov.kill()
        gov.config = gov.config.updated({"allow_manual_advert": True, "manual_advert_key": sign_key})
        self.responder.arm()
        native = ManualAdvert()
        station = self.native.sender.hex()

        def post(body, endpoint):
            self.assertEqual(endpoint, "/api/companion/manual_advert")
            # The route is named once, on the quote, exactly as the station's endpoint accepts it.
            self.assertEqual("flood" in body, body["operation"] == "quote")
            return self.run_async(native.process(
                self.native.daemon, self.native.bridge, "console", self.native.sender,
                body["operation"], body.get("quote_token"), signing_key=sign_key, proof=body.get("proof"),
                flood=body.get("flood", False),
            ))

        real = directed_reply.radio_state

        def busy_at_the_radio(daemon, wire_length, inside_inject=False, **kwargs):
            if inside_inject:
                raise directed_reply.Refused(directed_reply.BUSY)
            return real(daemon, wire_length, inside_inject=inside_inject, **kwargs)

        def ledger():
            return [tuple(row) for row in self.db.execute(
                "SELECT t.state, a.token IS NOT NULL FROM delivery_transactions t "
                "LEFT JOIN manual_advert_receipts a USING(token) WHERE t.request LIKE 'advert:%'")]

        with patch.object(self.client, "_post", side_effect=post):
            before = len(self.native.radio.wires)
            request = "24"*16
            with patch.object(directed_reply, "radio_state", busy_at_the_radio):
                self.assertEqual(gov.manual_advert(station, self.client, request, flood=True),
                                 "declined before transmit")
            self.assertEqual((len(self.native.radio.wires), ledger()), (before, []))
            # Nothing was spent, so the same request goes out as soon as the radio is free.
            self.assertEqual(gov.manual_advert(station, self.client, request, flood=True),
                             "submitted single flood advert")
            self.assertEqual(gov.manual_advert(station, self.client, request, flood=True), "duplicate request")
            self.assertEqual((len(self.native.radio.wires), ledger()), (before + 1, [("SUBMITTED", 1)]))
        pkt = Packet()
        pkt.read_from(self.native.radio.wires[-1])
        self.assertEqual((pkt.get_payload_type(), pkt.is_route_flood(), pkt.get_path_hash_count()), (4, True, 0))
        self.assertEqual(bytes(pkt.payload)[:32], self.native.sender)

    def test_directed_link_request_unknown_origin_with_receiver_ack(self):
        # Simulate a protocol ACK that still owns the TX path past the old
        # 250 ms sleep. The quote can proceed after its actual completion.
        original_send = self.native.radio.send

        async def slow_radio_send(data):
            await asyncio.sleep(0.35)
            return await original_send(data)

        with patch.object(self.native.radio, "send", slow_radio_send):
            event = self.request("lInK")
        self.assertEqual(event["observation"]["route"], "unknown")
        text = self.exchange(event)
        self.assertEqual(text, "I can't tell if I heard you or a repeater (SNR -3.5 dB): a saved path was used. "
                               "Reset Path on my contact, then LINK.")
        self.assertEqual(self.responder.status()["acknowledged_24h"], 1)

    def text_frames(self, start):
        frames = []
        for data in self.native.radio.wires[start:]:
            packet = Packet()
            packet.read_from(data)
            if packet.get_payload_type() == 2:
                frames.append(packet)
        return frames

    def finish(self, reply):
        self.received_ack.clear()
        self.run_async(self.phone.process_received_packet(reply))
        self.run_async(asyncio.wait_for(self.received_ack.wait(), 3))
        self.assertTrue(self.responder.acknowledge(self.frame()["tag"]))
        return reply.decrypted["text"]

    def test_reply_refused_while_the_radio_is_busy_goes_out_once_it_is_free(self):
        # Other traffic holds the repeater's transmitter when the worker first
        # asks. The native quote refuses and leaves the request open, so the
        # same reply goes out on a later pass: one transmission, one debit.
        event = self.request("MESH")
        gov, lock = self.responder.governor, self.native.engine._tx_lock
        before = len(self.native.radio.wires)
        self.run_async(lock.acquire())
        self.assertEqual(self.responder.handle(event), "DEFERRED")
        self.now += 1
        self.assertEqual(self.responder.resume()[1], "DEFERRED")
        self.assertFalse(self.text_frames(before))
        self.assertEqual(self.db.execute("SELECT count(*) FROM delivery_transactions").fetchone()[0], 0)

        async def free():
            lock.release()

        self.run_async(free())
        self.now += 1
        self.assertEqual(self.responder.resume()[1], "IN_FLIGHT")
        replies = self.text_frames(before)
        self.assertEqual(len(replies), 1)
        self.assertTrue(replies[0].is_route_direct())
        self.assertTrue(self.finish(replies[0]))
        self.assertIsNone(self.responder.resume())
        self.assertEqual(len(self.text_frames(before)), 1)
        self.assertEqual(self.responder.status()["attempts_24h"], 1)
        self.assertEqual(self.responder.status()["acknowledged_24h"], 1)
        self.assertEqual(gov.retries, {"deferred": 1, "sent_after_wait": 1, "gave_up": 0})
        self.assertEqual(self.responder.handle(event), "duplicate request")

    def test_send_turned_away_before_transmit_is_repeated_and_charged_once(self):
        # The quote was good, but the route changed during the transmit jitter.
        # The station's last-moment guard declines, nothing is sent, the debit is
        # taken back and the request stays open for one real transmission.
        event = self.request("MESH")
        before = len(self.native.radio.wires)
        schedule = self.native.engine.schedule_retransmit

        async def route_lost(*args, **kwargs):
            self.native.set_route(-1, b"")
            return await schedule(*args, **kwargs)

        with patch.object(self.native.engine, "schedule_retransmit", route_lost):
            self.assertEqual(self.responder.handle(event), "DEFERRED")
        self.assertFalse(self.text_frames(before))
        self.assertEqual(self.db.execute("SELECT count(*) FROM delivery_transactions").fetchone()[0], 0)
        self.now += 1
        self.assertEqual(self.responder.resume()[1], "DEFERRED")
        self.assertFalse(self.text_frames(before))
        self.assertEqual(self.db.execute("SELECT count(*) FROM delivery_transactions").fetchone()[0], 0)
        # Learning the route revives this exact request. No second DM is needed.
        self.native.set_route(0, b"")
        self.now += 1
        # The flood that stood by for a missing route is asked for first, and the station refuses it.
        self.assertEqual(self.responder.resume()[1], "DEFERRED")
        self.assertFalse(self.text_frames(before))
        self.now += 1
        self.assertEqual(self.responder.resume()[1], "IN_FLIGHT")
        self.assertIsNone(self.responder.resume())
        replies = self.text_frames(before)
        self.assertEqual(len(replies), 1)
        self.assertTrue(replies[0].is_route_direct())
        self.assertTrue(self.finish(replies[0]))
        self.assertEqual(self.responder.status()["attempts_24h"], 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM delivery_transactions").fetchone()[0], 1)

    def test_zero_hop_contact_uses_a_recent_flood_when_reciprocal_path_is_lost(self):
        # With the flood limits used up, a relayed DM is answered along its reversed path.
        self.use_up_floods()
        for hops, width in ((5, 1), (10, 2)):
            with self.subTest(hops=hops, width=width):
                hashes = [bytes(range(i, i + width)) for i in range(32, 32 + hops)]
                self.receive_relayed_dm(self.phone, "HELP", hashes)
                event = self.frame()
                self.assertEqual(event["observation"]["hops"], hops)
                self.assertNotIn("path_hashes", event["observation"])
                start = len(self.native.radio.wires)
                self.assertEqual(self.responder.handle(event), "IN_FLIGHT")
                (reply,) = self.text_frames(start)
                self.assertTrue(reply.is_route_direct())
                self.assertEqual(reply.get_path_hashes(), hashes[::-1])
                cost = self.db.execute(
                    "SELECT estimated_ms FROM delivery_transactions WHERE state='IN_FLIGHT'"
                ).fetchone()[0]
                manager = self.native.engine.airtime_budgets.for_radio(None)
                self.assertEqual(cost, manager.calculate_airtime(len(reply.write_to())))
                # Each relay removes its hash before the handset sees the packet.
                reply.set_path(b"", PathUtils.encode_path_len(width, 0))
                self.assertIn("HELP", self.finish(reply))
                saved = self.native.bridge.contacts.get_proxy_by_key(self.native.peer)
                self.assertEqual((saved.out_path_len, bytes(saved.out_path)), (0, b""))

        # A directed command consumes the path. Use the last observed flood
        # briefly for both ACK and reply without changing contact or measurements.
        event = self.request("HELP", ack_path=hashes[::-1])
        self.assertEqual(event["observation"]["route"], "unknown")
        start = len(self.native.radio.wires)
        self.assertEqual(self.responder.handle(event), "IN_FLIGHT")
        (reply,) = self.text_frames(start)
        self.assertEqual(reply.get_path_hashes(), hashes[::-1])
        reply.set_path(b"")
        self.assertIn("HELP", self.finish(reply))
        stamp, route, lifetime = self.sub.last_relayed_dm
        self.assertEqual(lifetime, 60)
        self.sub.last_relayed_dm = stamp - 61, route, lifetime
        self.now += 601  # Leave the synthetic handset's three-reply quota window.
        event = self.request("HELP", ack_path=[])
        start = len(self.native.radio.wires)
        self.assertEqual(self.responder.handle(event), "IN_FLIGHT")
        (reply,) = self.text_frames(start)
        self.assertEqual(reply.get_path_hashes(), [])
        self.assertIn("HELP", self.finish(reply))

    def test_directed_reply_without_a_receipt_makes_the_next_flooded_dm_a_flood_in_both_tables(self):
        hashes = [b"AB", b"CD"]
        self.receive_relayed_dm(self.phone, "HELP", hashes)
        start = len(self.native.radio.wires)
        self.assertEqual(self.responder.handle(self.frame()), "IN_FLIGHT")
        (reply,) = self.text_frames(start)
        self.assertTrue(reply.is_route_direct())
        self.assertEqual(reply.get_path_hashes(), hashes[::-1])
        self.assertIsNone(self.sub.grants.missed)
        # No receipt comes, and the handset floods again.
        self.now += 61
        self.receive_relayed_dm(self.phone, "MESH", hashes)
        event = self.frame()
        self.assertIsNotNone(self.sub.grants.missed)
        self.assertEqual(self.sub.bot_dm_grants.missed, self.sub.grants.missed)
        start = len(self.native.radio.wires)
        decision = self.responder.handle(event)
        for _ in range(4):
            if self.text_frames(start):
                break
            self.assertEqual(decision, "DEFERRED")
            self.now += 1
            decision = self.responder.resume()[1]
        (flood,) = self.text_frames(start)
        self.assertTrue(flood.is_route_flood())
        self.assertEqual([key for _, key in self.native.worker.floods], [self.native.peer])

    def test_flooded_command_heard_three_times_gets_one_path_return_and_one_reply(self):
        # A handset's first message, or one sent after Reset Path, is a flood. The
        # station hears it direct and again from each repeater. The repeater daemon
        # leaves duplicate filtering to its forwarding engine, so every copy
        # reaches the companion.
        self.settle_wait(True)
        self.native.daemon.dispatcher.dedupe_enabled = False
        self.native.daemon.path_helper = None
        session = PilotSession(self.client, self.responder, self.commands.collect)
        session.connected, session.generation = True, 1
        self.now += 61
        outgoing, _ = PacketBuilder.create_text_message(
            contact=self.phone.contacts.get_proxy_by_key(self.native.sender),
            local_identity=self.phone._identity, message="HELP", attempt=0, txt_type=0,
            timestamp=self.now,
        )
        outgoing.header = (outgoing.header & ~3) | 1
        start = len(self.native.radio.wires)
        self.receive(outgoing)
        event = self.frame()
        self.assertEqual((event["text"], event["observation"]["route"]), ("HELP", "direct"))
        session.events.put_nowait((1, time.monotonic(), event))
        session.drain()
        for path in (bytes.fromhex("0d"), bytes.fromhex("a57e")):
            copy = Packet()
            copy.read_from(outgoing.write_to())
            copy.set_path(path)
            self.receive(copy, expect_event=False)
        # The handset flooded, so it holds no working route to the station, and the first copy
        # was heard weakly with no relay between. The reply waits until the repeaters have had
        # SETTLE_MIN seconds to finish with the DM, and then goes through the relay of the best
        # later copy. Until then the worker asks and is told to wait.
        saved = self.native.bridge.contacts.get_by_key(self.native.peer)
        self.assertEqual(saved.out_path_len, 0)
        arrived = time.monotonic()
        decisions = []
        for _ in range(int((SETTLE_MIN + 3) / 0.25)):
            self.run_async(asyncio.sleep(0.25))
            self.now += 0.25
            session.drain()
            decisions.append(session.last_decision)
            if session.last_decision == "IN_FLIGHT":
                break
            self.assertFalse(self.text_frames(start), decisions)
        self.assertEqual(decisions[-1], "IN_FLIGHT", decisions)
        self.assertLessEqual(set(decisions[:-1]), {None, "DEFERRED"})
        self.assertGreaterEqual(time.monotonic() - arrived, SETTLE_MIN - 0.5)
        sent = []
        for data in self.native.radio.wires[start:]:
            packet = Packet()
            packet.read_from(data)
            sent.append(packet)
        self.assertEqual(len([p for p in sent if p.get_payload_type() == 8]), 1)
        replies = [p for p in sent if p.get_payload_type() == 2]
        # One reply: a directed packet through the relay of the shortest later copy. No flood.
        self.assertEqual(len(replies), 1)
        self.assertTrue(replies[0].is_route_direct())
        self.assertEqual(replies[0].get_path_hashes(), [bytes.fromhex("0d")])
        self.assertEqual(self.native.worker.floods, [])
        grants = self.sub.grants
        self.assertFalse(grants.recovery.mirror)
        self.assertEqual(grants.recovery.source, event["request_id"])
        self.assertTrue(grants.claimed(event["request_id"]))
        replies[0].set_path(b"", PathUtils.encode_path_len(1, 0))  # The relay forwarded it.
        self.received_ack.clear()
        self.run_async(self.phone.process_received_packet(replies[0]))
        self.run_async(asyncio.wait_for(self.received_ack.wait(), 3))
        self.assertIn("HELP", replies[0].decrypted["text"])
        session.events.put_nowait((1, time.monotonic(), self.frame()))
        session.drain()
        self.assertEqual(session.status()["last_delivery_state"], "ACKNOWLEDGED")
        self.assertEqual(self.responder.status()["attempts_24h"], 1)
        # Nothing more follows: no directed copy and no second flood.
        for _ in range(8):
            self.run_async(asyncio.sleep(0.25))
            self.now += 0.25
            session.drain()
        self.assertEqual(len(self.text_frames(start)), 1)

    def test_reviewed_mention_to_consenting_peer_cleared_by_native_ack(self):
        self.assertIn("Save every @mention of you on #austin for 24h?", self.exchange(self.request("REG")))
        self.assertIn("You are signed up.", self.exchange(self.request("YES")))
        body = "@[Tester] Antenna test complete."
        packet = PacketBuilder.create_group_datagram(
            self.channel,
            LocalIdentity(bytes(reversed(range(32)))),
            body,
            "Rowan",
            [{"name": self.channel, "secret": self.channel_key.hex()}],
            self.now,
        )
        self.receive(packet)
        self.assertFalse(
            self.sub.queue.empty(), "channel subscription missed the addressed reply"
        )
        event = self.frame()
        self.assertEqual(self.commands.collect(event), "held")
        self.assertEqual(self.commands.collect(event), "duplicate reception")
        self.assertEqual(self.responder.status()["attempts_24h"], 2)

        def check_reserved():
            item = self.db.execute("SELECT state,body FROM held_messages").fetchone()
            self.assertEqual(tuple(item), ("IN_FLIGHT", body))

        text = self.exchange(self.request("?"), before_ack=check_reserved)
        self.assertEqual(text, f"1 held. {self.channel} Rowan? “{body}”")
        self.assertEqual(self.commands.aggregates()["held"], 0)
        self.assertEqual(self.responder.status()["acknowledged_24h"], 3)
        self.assertEqual(self.commands.collect(event), "duplicate reception")

    def test_entire_pilot_command_vocabulary_over_directed_dms(self):
        cases = (
            ("HELP", "Send HELP and a topic: LINK"),
            ("HELP LINK", "LINK HIST"),
            ("HELP MESH", "packets I heard per minute"),
            # Link tests and chat are not live in this harness, and the topics say so.
            ("HELP PING", "PING (link tests) is switched off on this station."),
            ("HELP CHAT", "AI chat is switched off at this station."),
            # One reply a minute and three in ten minutes cannot carry a tour, so TOUR is
            # answered with the HELP line. TourRoundTrip below runs one under looser limits.
            ("TOUR", "Send HELP and a topic: LINK (signal log), MESH (traffic), WYWO (missed mentions). 1 reply/min"),
            ("HELP WYWO", "HELP WYWO MORE, HELP WYWO MODE, HELP WYWO CHANNELS, HELP WYWO TRIAL"),
            ("HELP WYWO MODE", "WYWO MENTIONS"),
            ("HELP WYWO CHANNELS", "WYWO ADD #name"),
            ("HELP WYWO MORE", "LEAVE"),
            ("HELP WYWO TRIAL", "WYWO TEST #testing"),
            ("MESH", "No traffic figures right now"),
            ("REG", "Save every @mention of you on #austin for 24h?"),
            ("YES", "You are signed up."),
            ("WYWO CHANNELS", "#austin"),
            ("?", "No held replies"),
            ("M", "No held replies"),
            ("PAUSE", "Paused: no new replies will be saved for you."),
            ("RESUME", "Resumed: channel replies to you are being saved again."),
            ("LINK ON", "Reply YES within 10 min."),
            ("YES", "Link history is on."),
            ("LINK", "(SNR -3.5 dB): a saved path was used."),
            ("LINK PATH", "I can't see the route: a DM over a saved path arrives without it."),
            ("LINK ADVICE", "No advice yet: over a saved path I can't tell"),
            ("LINK HIST", "replies confirmed."),
            ("LINK OFF", "disabled and deleted"),
            ("CLEAR", "Held replies cleared"),
            ("WYWO TEST #TESTING", "@[Tester] WYWO "),
            ("WYWO TEST", "Practice: I am holding a sample reply"),
            ("LEAVE", "Everything I kept about you is deleted: registration, held replies, link history."),
        )
        # WYWO CHANNELS and its page-number form share the argument parser.
        self.assertEqual({command for command, _ in cases}, COMMANDS | {"WYWO CHANNELS"})
        for command, expected in cases:
            if command == "LINK ON":
                # The complete vocabulary now spans two days at the default daily quota.
                self.now += 86400
            with self.subTest(command=command):
                # At four-minute intervals the real per-user limits still apply,
                # and each consent confirmation arrives before its ten-minute expiry.
                self.now += 179
                text = self.exchange(self.request(command))
                self.assertIn(expected, text)
                self.assertLessEqual(len(text.encode()), 120)
        counts = self.commands.aggregates()
        self.assertEqual((counts["registrations"], counts["link_opt_ins"]), (0, 0))
        # Use a fresh daily allowance to exercise the spelling variants over the same transport.
        self.now += 86400
        for typed, command, expected in (("help?", "HELP", "WYWO (missed mentions)"),
                                         ("Link status", "LINK", "(SNR -3.5 dB): a saved path was used."),
                                         ("mesh info!", "MESH", "No traffic figures right now"),
                                         ("link help", "HELP LINK", "LINK HIST"),
                                         ("wywo", "HELP WYWO", "HELP WYWO CHANNELS"),
                                         ("y", "YES", "No question is open for your YES")):
            with self.subTest(typed=typed):
                self.now += 179
                event = self.request(typed)
                self.assertEqual(event["text"], command)
                text = self.exchange(event)
                self.assertIn(expected, text)
                self.assertLessEqual(len(text.encode()), 120)

    def test_unregistered_practice_via_pilot_session_with_native_acks(self):
        session = PilotSession(self.client, self.responder, self.commands.collect)
        session.connected = True
        session.generation = 1
        confirmation = self.exchange(
            self.request("WYWO TEST", await_protocol_ack=False), session=session
        )
        self.assertIn("Practice: I am holding a sample reply for you for 15 min.", confirmation)
        self.assertEqual(self.commands.aggregates()["registrations"], 0)
        self.assertFalse(self.db.execute("SELECT 1 FROM subscriptions").fetchone())

        def check_reserved():
            row = self.db.execute("SELECT state, channel FROM held_messages").fetchone()
            self.assertEqual(tuple(row), ("IN_FLIGHT", "Local practice"))

        text = self.exchange(
            self.request("?", await_protocol_ack=False),
            before_ack=check_reserved,
            session=session,
        )
        self.assertEqual(text, "Local test “@[Tester] OK”")
        self.assertEqual(self.commands.aggregates()["held"], 0)
        self.assertEqual(self.responder.status()["acknowledged_24h"], 2)


class FollowUpHarness(PilotHarness):
    """A session, a handset that acknowledges, and limits loose enough for a tour, as on the station."""

    limits = dict(dm_cooldown_seconds=0, user_per_10m=30, global_per_10m=30, global_per_day=1000)

    def setUp(self):
        super().setUp()
        self.session = PilotSession(self.client, self.responder)
        self.session.connected, self.session.generation = True, 1
        self.governor = self.responder.governor
        self.pages = self.governor.commands.tour_pages()
        self.assertEqual(len(self.pages), 4)     # link reports, held replies, mesh traffic, and the closing message
        if not self.welcome:
            self.governor.mark_welcomed()

    def texts(self, start):
        found = []
        for data in self.native.radio.wires[start:]:
            packet = Packet()
            packet.read_from(data)
            if packet.get_payload_type() == 2:
                found.append(packet)
        return found

    def acknowledge(self, packet):
        """The handset receives it and acknowledges. Returns the text it read."""
        self.assertTrue(packet.is_route_direct())
        self.received_ack.clear()
        self.run_async(self.phone.process_received_packet(packet))
        self.run_async(asyncio.wait_for(self.received_ack.wait(), 3))
        ack = self.frame()
        self.assertEqual(ack["type"], "ack")
        self.session.events.put_nowait((self.session.generation, time.monotonic(), ack))
        self.session.drain()
        return packet.decrypted["text"]

    def first_reply(self, event):
        before = len(self.native.radio.wires)
        self.session.events.put_nowait((self.session.generation, time.monotonic(), event))
        self.session.drain()
        self.run_async(asyncio.sleep(REQUEST_GRACE_SECONDS + 0.01))
        self.session.drain()
        self.assertEqual(self.session.last_decision, "IN_FLIGHT")
        (reply,) = self.texts(before)
        return reply

    def after(self, seconds):
        """Let time pass and give the session its turn. What it transmitted."""
        before = len(self.native.radio.wires)
        self.now += seconds
        self.session.drain()
        return self.texts(before)


class TourRoundTrip(FollowUpHarness):
    """One message, five transmissions: through the plugin, the reply guard and the radio."""

    def test_tour_is_the_introduction_and_four_messages_one_at_a_time_and_then_nothing(self):
        from mesh_edge.tour import GAP_SECONDS, follow_up_id
        commands = self.governor.commands
        event = self.request("tour")
        self.assertEqual((event["text"], event["follow_ups"]), ("TOUR", 4))
        got = [self.acknowledge(self.first_reply(event))]
        self.assertEqual(got, [commands.tour_intro()])
        for number in (1, 2, 3, 4):
            self.assertEqual(self.after(GAP_SECONDS - 1), [], number)      # not before the gap is over
            (message,) = self.after(1)
            # Until it is acknowledged, time alone sends nothing more. The receipt still comes in time.
            self.assertEqual(self.after(ACK_WINDOW - 1), [], number)
            got.append(self.acknowledge(message))
        self.assertEqual(got, [commands.tour_intro(), *self.pages])
        self.assertTrue(all(len(text.encode()) <= 120 for text in got))
        self.assertEqual(self.responder.status()["tour"]["last_end"], "completed")
        self.assertEqual(self.responder.status()["acknowledged_24h"], 5)
        # Every follow-up the station granted is spent, there is no fifth, and time sends nothing more.
        self.assertEqual(self.after(60), [])
        for number in (1, 2, 3, 4, 5):
            self.assertIsNone(self.sub.grants.available(follow_up_id(event["request_id"], number)), number)
        # The next message is an ordinary one: one reply.
        other = self.request("mesh")
        self.assertNotIn("follow_ups", other)
        self.assertIn("No traffic figures", self.acknowledge(self.first_reply(other)))
        self.assertEqual(self.after(GAP_SECONDS + 60), [])

    def test_a_message_from_the_person_ends_the_tour_in_the_worker_and_at_the_station(self):
        from mesh_edge.tour import GAP_SECONDS, follow_up_id
        event = self.request("tour")
        self.acknowledge(self.first_reply(event))
        (message,) = self.after(GAP_SECONDS)
        self.assertEqual(self.acknowledge(message), self.pages[0])
        other = self.request("link")
        self.assertIn("SNR", self.acknowledge(self.first_reply(other)))
        self.assertEqual(self.responder.status()["tour"]["last_end"], "superseded by a newer request")
        self.assertEqual(self.after(GAP_SECONDS + 60), [])
        # The station refuses by itself, whatever a worker asks: no quote for what was left.
        for number in (2, 3, 4):
            answer = self.client.quote(self.native.peer.hex(), "more", self.now,
                                       request_id=follow_up_id(event["request_id"], number))
            self.assertEqual(answer, {"learned_directed": False,
                                      "refusal": "authenticated command consumed or expired"}, number)
        self.assertEqual(self.after(5), [])

    def test_tour_messages_wait_while_the_repeater_has_used_half_of_its_minute(self):
        from mesh_edge.tour import GAP_SECONDS, RETRY_SECONDS
        event = self.request("tour")
        self.acknowledge(self.first_reply(event))
        manager = self.native.engine.airtime_mgr
        manager.record_tx(manager.get_stats()["max_airtime_ms"] * 0.5)      # the repeater has been forwarding
        self.assertEqual(self.after(GAP_SECONDS), [])
        for _ in range(4):
            self.assertEqual(self.after(RETRY_SECONDS), [])
        tour = self.responder.status()["tour"]
        self.assertEqual((tour["active"], tour["sent"]), (True, 0))
        # It waits in its own place: the one slot for a reply a person is waiting for stays free.
        self.assertIsNone(self.governor.deferred)
        # A minute later that traffic has left the window, and the tour carries on.
        (message,) = self.after(60)
        self.assertEqual(self.acknowledge(message), self.pages[0])


class FloodedFollowUpHarness(FollowUpHarness):
    """The station's clock moves with the worker's, and the reply to a flooded DM waits for the repeaters as on the station."""

    def setUp(self):
        super().setUp()
        from repeater import directed_reply
        from repeater.web import pilot_requests

        # Advance the station and the worker together, as PingFallbackRoundTrip does.
        clock = self.enterContext(patch.object(pilot_events, "time", wraps=time))
        for module in (pilot_requests, directed_reply):
            self.enterContext(patch.object(module, "time", clock))
        offset = time.monotonic() - self.now
        clock.monotonic.side_effect = lambda: self.now + offset
        self.native.daemon.path_helper = None
        self.native.engine.tx_delay_factor = 0
        self.settle_wait(True)

    def far_command(self, text, hashes):
        """A command that the handset flooded through those relays, with pages to follow its reply.

        Nothing leaves while the repeaters finish with the DM. Then the reply goes out as the DM
        came: one flood, and no directed packet. The clock stops at the second it went out.
        """
        self.receive_relayed_dm(self.phone, text, hashes)
        event = self.frame()
        self.assertEqual((event["text"], event["follow_ups"], event["observation"]["hops"]),
                         (text.upper(), 4, len(hashes)))
        self.session.events.put_nowait((self.session.generation, time.monotonic() - REQUEST_GRACE_SECONDS, event))
        sent = self.after(0)
        for _ in range(SETTLE_MIN - 1):
            sent += self.after(1)
        self.assertEqual(sent, [])
        for _ in range(3):
            sent = self.after(1)
            if sent:
                break
        (flood,) = sent
        self.assertEqual(self.session.last_decision, "IN_FLIGHT")
        self.assertTrue(flood.is_route_flood())
        return flood

    def receipt(self, flood, hashes):
        """The handset receives a flooded reply through those relays, and its receipt reaches the worker. What it read."""
        flood.set_path(b"".join(hashes), PathUtils.encode_path_len(len(hashes[0]), len(hashes)))
        text = self.read_flooded_reply(self.phone, flood)
        ack = self.frame()
        self.assertEqual(ack["type"], "ack")
        self.session.events.put_nowait((self.session.generation, time.monotonic(), ack))
        self.session.drain()
        return text

    def pages_read(self, route):
        """What the handset reads, and acknowledges, in the next two minutes: directed packets along that route."""
        got = []
        for _ in range(60):
            for message in self.after(2):
                self.assertEqual(message.get_path_hashes(), route)
                got.append(self.acknowledge(message))
        return got


class FloodedTourRoundTrip(FloodedFollowUpHarness):
    """TOUR sent as a flood, as a handset sends it on first contact, after Reset Path, or from far away."""

    def test_flooded_tour_gets_its_introduction_by_flood_and_then_its_four_messages(self):
        commands = self.governor.commands
        self.flood_dm(self.phone, "tour")
        event = self.frame()
        self.assertEqual((event["text"], event["follow_ups"], event["observation"]["route"]), ("TOUR", 4, "direct"))
        self.session.events.put_nowait((self.session.generation, time.monotonic() - REQUEST_GRACE_SECONDS, event))
        sent = self.after(0)
        for _ in range(SETTLE_MIN - 1):
            sent += self.after(1)
        self.assertEqual(sent, [])
        (intro,) = self.after(1) + self.after(1) + self.after(1)
        self.assertEqual(self.session.last_decision, "IN_FLIGHT")
        self.assertEqual(self.read_flooded_reply(self.phone, intro), commands.tour_intro())
        ack = self.frame()
        self.assertEqual(ack["type"], "ack")
        self.session.events.put_nowait((self.session.generation, time.monotonic(), ack))
        self.session.drain()
        self.assertEqual(self.responder.status()["acknowledged_24h"], 1)
        # The introduction arrived and was acknowledged, so the tour goes on, along the route
        # that the flood's PATH return taught the station.
        got = []
        for _ in range(60):
            for message in self.after(2):
                got.append(self.acknowledge(message))
        self.assertEqual(got, list(self.pages))
        self.assertEqual(self.responder.status()["tour"]["last_end"], "completed")
        self.assertEqual(self.responder.status()["acknowledged_24h"], 5)
        self.assertEqual([key for _, key in self.native.worker.floods], [self.native.peer])

    def test_far_tour_goes_on_with_its_four_messages_when_the_flooded_introduction_is_acknowledged_17_seconds_later(self):
        introduction = self.governor.commands.tour_intro()
        far = self.relays(12)
        flood = self.far_command("tour", far)
        stamp, attempt, text = self.plain(flood, self.phone)
        self.assertEqual((attempt, text), (0, introduction))
        # A full message through twelve relays: its receipt comes after 17 s. That is inside
        # the time it is given, and later than the ten seconds every flood's receipt once had
        # (ACK_WINDOW).
        self.assertTrue(ACK_WINDOW < 17 < self.receipt_time(flood, 12))
        self.assertEqual(self.second_by_second(17), [])
        self.assertEqual(self.states(), ["IN_FLIGHT"])
        self.assertEqual(self.receipt(flood, far[::-1]), introduction)
        self.assertEqual(self.states(), ["ACKNOWLEDGED"])
        self.assertTrue(self.responder.status()["tour"]["active"])
        # The introduction was acknowledged in time, so the tour goes on as it does next to the
        # station: four directed packets, along the route that the receipt taught. None is flooded.
        self.assertEqual(self.pages_read(far[::-1]), list(self.pages))
        self.assertEqual(self.responder.status()["tour"]["last_end"], "completed")
        self.assertEqual(self.responder.status()["acknowledged_24h"], 5)
        self.assertEqual(self.second_by_second(120), [])
        self.assertEqual([key for _, key in self.native.worker.floods], [self.native.peer])

    def test_far_tour_goes_on_when_the_introduction_that_was_flooded_once_more_is_the_one_acknowledged(self):
        introduction = self.governor.commands.tour_intro()
        far = self.relays(12)
        flood = self.far_command("tour", far)
        stamp, attempt, text = self.plain(flood, self.phone)
        self.assertEqual((attempt, text), (0, introduction))
        self.assertTrue(self.responder.status()["tour"]["active"])
        # No receipt in the time for twelve relays. The introduction goes out once more: the
        # same words and timestamp, as a second attempt.
        wait = math.ceil(self.receipt_time(flood, 12))
        self.assertEqual(self.second_by_second(wait - 1), [])
        (again,) = self.after(1)
        self.assertTrue(again.is_route_flood())
        self.assertEqual(self.plain(again, self.phone), (stamp, 1, introduction))
        # The first flood's time is over, and the tour has not ended with it: both floods are
        # the one introduction, and the tour waits for the second as it waited for the first.
        self.assertEqual(self.second_by_second(5), [])
        self.assertEqual(self.states(), ["UNKNOWN_DELIVERY", "IN_FLIGHT"])
        self.assertEqual(self.after(0), [])
        self.assertTrue(self.responder.status()["tour"]["active"])
        # This one arrives. The person has read the introduction, so the tour goes on: four
        # directed packets, along the route that the receipt taught. (A tour used to go on only
        # when the first sending of its introduction was acknowledged.)
        self.assertEqual(self.receipt(again, far[::-1]), introduction)
        self.assertEqual(self.states(), ["UNKNOWN_DELIVERY", "ACKNOWLEDGED"])
        self.assertEqual(self.pages_read(far[::-1]), list(self.pages))
        tour = self.responder.status()["tour"]
        self.assertEqual((tour["active"], tour["last_end"], tour["messages"]), (False, "completed", 4))
        self.assertEqual(self.second_by_second(120), [])
        self.assertEqual([key for _, key in self.native.worker.floods], [self.native.peer] * 2)

    def test_tour_goes_on_when_its_introduction_arrives_as_the_flood_that_follows_the_directed_packet(self):
        # A handset two relays away floods TOUR. The introduction goes back along those relays
        # as a directed packet, which the handset does not hear, and then once as a flood,
        # which it does. It is one reply, and the person has read it, so the four messages
        # follow. (The tour used to wait for the directed packet's receipt alone, and ended
        # in the pass in which the flood went out: the person got the introduction and no more.)
        introduction = self.governor.commands.tour_intro()
        near = self.relays(2)
        self.receive_relayed_dm(self.phone, "tour", near)
        event = self.frame()
        self.assertEqual((event["text"], event["follow_ups"], event["observation"]["hops"]), ("TOUR", 4, 2))
        self.session.events.put_nowait((self.session.generation, time.monotonic() - REQUEST_GRACE_SECONDS, event))
        sent = self.after(0)
        for _ in range(SETTLE_MIN - 1):
            sent += self.after(1)
        self.assertEqual(sent, [])
        for _ in range(3):
            sent = self.after(1)
            if sent:
                break
        (directed,) = sent
        self.assertTrue(directed.is_route_direct())
        self.assertEqual(directed.get_path_hashes(), near[::-1])
        stamp, attempt, text = self.plain(directed, self.phone)
        self.assertEqual((attempt, text), (0, introduction))
        # No receipt. When the directed packet's time is up, the same words go out as one flood.
        self.assertEqual(self.second_by_second(ACK_WINDOW - 1), [])
        (flood,) = self.after(1)
        self.assertTrue(flood.is_route_flood())
        self.assertEqual(self.plain(flood, self.phone), (stamp, 1, introduction))
        self.assertEqual(self.states(), ["UNKNOWN_DELIVERY", "IN_FLIGHT"])
        # The tour waits for the flood's receipt as it waited for the directed packet's.
        self.assertEqual(self.after(0), [])
        self.assertTrue(self.responder.status()["tour"]["active"])
        self.assertEqual(self.receipt(flood, near[::-1]), introduction)
        self.assertEqual(self.states(), ["UNKNOWN_DELIVERY", "ACKNOWLEDGED"])
        self.assertEqual(self.pages_read(near[::-1]), list(self.pages))
        tour = self.responder.status()["tour"]
        self.assertEqual((tour["active"], tour["last_end"], tour["messages"]), (False, "completed", 4))
        self.assertEqual(self.responder.status()["acknowledged_24h"], 5)
        self.assertEqual([key for _, key in self.native.worker.floods], [self.native.peer])


class FloodedWelcomeRoundTrip(FloodedFollowUpHarness):
    """The first ordinary message of a handset that has not had its welcome, sent as a flood from far away."""

    welcome = True

    def test_far_first_message_gets_its_welcome_when_the_flooded_answer_is_acknowledged_17_seconds_later(self):
        commands = self.governor.commands
        self.assertTrue(self.governor.welcome_owed())
        far = self.relays(12)
        flood = self.far_command("help", far)
        stamp, attempt, text = self.plain(flood, self.phone)
        self.assertEqual((attempt, text), (0, commands.help_text()))
        # Inside the time for twelve relays, and later than the ten seconds of a short route.
        self.assertTrue(ACK_WINDOW < 17 < self.receipt_time(flood, 12))
        self.assertEqual(self.second_by_second(17), [])
        self.assertEqual(self.receipt(flood, far[::-1]), commands.help_text())
        self.assertEqual(self.states(), ["ACKNOWLEDGED"])
        # The answer was acknowledged in time, so the welcome follows it as it does next to the
        # station: the tour's four messages as directed packets, the first one saying so.
        got = self.pages_read(far[::-1])
        self.assertEqual(got, commands.tour_pages(welcome=True))
        self.assertTrue(got[0].startswith("Welcome! Tour 1/4: "))
        self.assertEqual(self.responder.status()["tour"]["last_end"], "completed")
        self.assertFalse(self.governor.welcome_owed())
        self.assertEqual(self.second_by_second(120), [])
        self.assertEqual([key for _, key in self.native.worker.floods], [self.native.peer])

    def test_far_first_message_gets_no_welcome_when_neither_flood_of_its_answer_gets_a_receipt(self):
        commands = self.governor.commands
        far = self.relays(12)
        flood = self.far_command("help", far)
        stamp, attempt, text = self.plain(flood, self.phone)
        self.assertEqual((attempt, text), (0, commands.help_text()))
        wait = math.ceil(self.receipt_time(flood, 12))
        self.assertEqual(self.second_by_second(wait - 1), [])
        (again,) = self.after(1)
        self.assertTrue(again.is_route_flood())
        self.assertEqual(self.plain(again, self.phone), (stamp, 1, commands.help_text()))
        # The welcome waits for the second flood as it waited for the first: either receipt
        # would start it. None comes, and nothing of the welcome follows.
        self.assertEqual(self.second_by_second(5), [])
        self.assertTrue(self.responder.status()["tour"]["active"])
        self.assertEqual(self.second_by_second(195), [])
        # The pass that settles a reply whose time is up (states), and the session's next turn.
        self.assertEqual(self.states(), ["UNKNOWN_DELIVERY", "UNKNOWN_DELIVERY"])
        self.assertEqual(self.after(1), [])
        tour = self.responder.status()["tour"]
        self.assertEqual((tour["active"], tour["last_end"], tour["messages"]), (False, "not acknowledged", 0))
        # The welcome is not used up either: it counts as given once its first message has
        # been handed over, so the next message gets it.
        self.assertTrue(self.governor.welcome_owed())
        self.assertEqual(self.second_by_second(30), [])
        self.assertEqual([key for _, key in self.native.worker.floods], [self.native.peer] * 2)


class WelcomeRoundTrip(FollowUpHarness):
    """The first ordinary message of a handset that has not had its welcome."""

    welcome = True

    def test_first_message_gets_its_answer_and_then_the_tour_once(self):
        from mesh_edge.tour import GAP_SECONDS
        commands = self.governor.commands
        self.assertTrue(self.governor.welcome_owed())
        # Signing up is not the message that is welcomed, and it does not use the welcome up.
        consent = self.request("reg")
        self.assertNotIn("follow_ups", consent)
        self.assertIn("Save every @mention of you", self.acknowledge(self.first_reply(consent)))
        self.assertEqual(self.after(GAP_SECONDS + 5), [])
        self.assertTrue(self.governor.welcome_owed())
        event = self.request("help")
        self.assertEqual((event["text"], event["follow_ups"]), ("HELP", 4))
        got = [self.acknowledge(self.first_reply(event))]
        self.assertEqual(got, [commands.help_text()])
        for _ in self.pages:
            (message,) = self.after(GAP_SECONDS)
            got.append(self.acknowledge(message))
        self.assertEqual(got[1:], commands.tour_pages(welcome=True))
        self.assertTrue(got[1].startswith("Welcome! Tour 1/4: "))
        self.assertEqual(got[2:], self.pages[1:])
        self.assertFalse(self.governor.welcome_owed())
        self.assertEqual(self.after(60), [])
        # Later messages are ordinary ones.
        later = self.request("help")
        self.assertNotIn("follow_ups", later)
        self.acknowledge(self.first_reply(later))
        self.assertEqual(self.after(GAP_SECONDS + 60), [])


class VisitorHarness(PilotHarness):
    """A second handset that the station has not approved, and the worker's desk for such people."""

    linktest_scope = "dm"
    visitors = "open"
    limits = dict(dm_cooldown_seconds=0, user_per_10m=30, global_per_10m=30, global_per_day=1000)
    mesh = "Mesh here, last 10 min: 3.2 packets/min heard. Normal for this site."

    def setUp(self):
        super().setUp()
        from mesh_edge.linktest import LinkTest
        from mesh_edge.linktest_shadow import Shadow
        from mesh_edge.visitors import VisitorDesk

        native = self.native
        self.governor = self.responder.governor
        self.station = native.sender.hex()
        self.visitor_key = self.visitor_identity.get_public_key()
        self.visitor_ack = asyncio.Event()
        self.visitor = self.handset(self.visitor_identity, self.visitor_ack)
        # Built as the service builds it (mesh_edge/service.py): a formatter of the visitors'
        # own, and station facts that name nobody.
        clock = lambda: self.now
        linktest = None
        if self.visitors != "count":
            linktest = LinkTest(bot_name="console", clock=clock)
        self.desk = VisitorDesk(self.governor, self.client, self.station, linktest=linktest,
                                context=Shadow(self.db, {}, clock=clock).context,
                                mesh_summary=lambda: self.mesh, reference=lambda: None)
        # The desk keeps a second ledger in a database of its own, in memory. Closed with the
        # test, or every test of this harness leaves one open for the collector to report.
        self.addCleanup(self.desk.shadow.db.close)
        self.session = PilotSession(self.client, self.responder, self.commands.collect, visitors=self.desk,
                                    wywo=self.commands.wywo if self.dynamic_watches else None)
        self.session.connected, self.session.generation = True, 1
        if self.dynamic_watches:
            self.session.available_channels = sorted(self.client.wywo_available)
            self.session.drain()

    def handset(self, identity, acknowledged):
        """Somebody's handset: the station's companion holds it as a contact, with a route."""
        native = self.native

        async def sends_ack(pkt, **kwargs):
            self.assertTrue(pkt.is_route_direct())
            await native.bridge.process_received_packet(pkt)
            acknowledged.set()
            return True

        bridge = RepeaterCompanionBridge(identity, sends_ack)
        bridge.contacts.add(Contact(public_key=native.sender, out_path_len=0))
        native.bridge.contacts.add(Contact(public_key=identity.get_public_key(), out_path_len=0))
        return bridge

    def texts(self, start):
        found = []
        for data in self.native.radio.wires[start:]:
            packet = Packet()
            packet.read_from(data)
            if packet.get_payload_type() == 2:
                found.append(packet)
        return found

    def pump(self):
        """Pass what the station has ready to the worker's session, sorted as its listener sorts it."""
        session, kinds = self.session, []

        def sort(event):
            kind = event["type"]
            if kind == "visitor" or (kind == "channel" and "visitor_key" in event):
                session.visitor_events.put_nowait((session.generation, time.monotonic(), event))
            elif kind in ("ack", "visitor_ack"):
                session.queue_receipt(event)
            elif kind == "visitors":
                with session.lock:
                    for name in ("seen", "passed", "limited", "repeats"):
                        session.visitor_counts[name] = session.visitor_counts.get(name, 0) + event.get(name, 0)
            else:
                session.events.put_nowait((session.generation, time.monotonic(), event))
            kinds.append(kind)

        while not self.sub.queue.empty():
            event = self.frame()
            sort(event)
            if event["type"] == "visitors":
                # The numbers come on a frame of their own, ahead of the frame they were taken with.
                sort(self.frame())
        return kinds

    def says(self, text, sender=None, *, passed=True, advance=61):
        """A message from the visitor's handset reaches the station. What the worker's session was given.

        A minute and a second after whatever came before it, unless the test says how long after."""
        bridge = sender or self.visitor
        self.now += advance
        outgoing, expected_tag = PacketBuilder.create_text_message(
            contact=bridge.contacts.get_proxy_by_key(self.native.sender), local_identity=bridge._identity,
            message=text, message_type="direct", attempt=0, txt_type=0, timestamp=self.now,
        )
        wire_index = len(self.native.radio.wires)
        self.receive(outgoing, expect_event=passed)
        # The companion acknowledges every contact's message by itself, as it always did.
        self.run_async(asyncio.wait_for(self.wait_for_request_ack(wire_index, expected_tag), 5))
        kinds = self.pump()
        self.session.drain()
        return kinds

    def after(self, seconds):
        """Let time pass and give the session its turn. The text messages it transmitted."""
        before = len(self.native.radio.wires)
        self.now += seconds
        self.session.drain()
        return self.texts(before)

    def reads(self, packet, reader=None, acknowledged=None):
        """The visitor's handset receives a reply and acknowledges it. The text it read."""
        reader, acknowledged = reader or self.visitor, acknowledged or self.visitor_ack
        key = reader._identity.get_public_key()
        self.assertTrue(packet.is_route_direct())
        self.assertEqual(bytes(packet.get_payload()[:2]), bytes([key[0], self.native.sender[0]]))
        # The approved handset cannot read it and acknowledges nothing.
        copy = Packet()
        copy.read_from(packet.write_to())
        self.received_ack.clear()
        self.run_async(self.phone.process_received_packet(copy))
        self.assertFalse(self.received_ack.is_set())
        acknowledged.clear()
        self.run_async(reader.process_received_packet(packet))
        self.run_async(asyncio.wait_for(acknowledged.wait(), 3))
        # Marked as a visitor's by the station, and kept out of the approved handset's queue.
        self.assertEqual(self.pump(), ["visitor_ack"])
        self.session.drain()
        return packet.decrypted["text"]

    def approved_says(self, text):
        """A message from the approved handset a second later, left in the station's queue."""
        self.now += 1
        outgoing, _ = PacketBuilder.create_text_message(
            contact=self.phone.contacts.get_proxy_by_key(self.native.sender), local_identity=self.phone._identity,
            message=text, message_type="direct", attempt=0, txt_type=0, timestamp=self.now,
        )
        self.receive(outgoing)

    def today(self):
        return self.session.status()["visitors"]["today"]

    def stored(self):
        tables = [row[0] for row in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        return json.dumps({table: [tuple(row) for row in self.db.execute(f"SELECT * FROM {table}")]
                           for table in tables}, default=str)


class PingFallbackRoundTrip(VisitorHarness):
    """An approved handset and a visitor share the same station and fallback budget."""

    def setUp(self):
        super().setUp()
        from repeater import directed_reply
        from repeater.web import pilot_requests, visitor_events

        # Advance the station and the worker together without changing asyncio's clock.
        clock = self.enterContext(patch.object(pilot_events, "time", wraps=time))
        for module in (pilot_requests, directed_reply, visitor_events):
            self.enterContext(patch.object(module, "time", clock))
        offset = time.monotonic() - self.now
        clock.monotonic.side_effect = lambda: self.now + offset
        self.native.daemon.path_helper = None
        self.native.engine.tx_delay_factor = 0
        feature = LiveLinkTestRoundTrip.live_feature(self)
        self.session.linktest_live = feature.answer
        self.session.linktest_admitted = feature.admitted

    def approved_ping(self, advance=61):
        event = self.request("PING", advance=advance)
        self.assertEqual(event["text"], "LLM PING")
        arrived = time.monotonic() - REQUEST_GRACE_SECONDS
        self.session.events.put_nowait((self.session.generation, arrived, event))
        return self.after(0)

    def resent(self, direct, reader):
        """A directed reply got no receipt. The one flood that follows it, once its time is up."""
        self.assertTrue(direct.is_route_direct())
        stamp, attempt, text = self.plain(direct, reader)
        self.assertEqual(attempt, 0)
        self.assertEqual(self.after(ACK_WINDOW - 1), [])
        (fallback,) = self.after(1)
        # The same words and timestamp, counted as a second attempt.
        self.assertEqual(self.plain(fallback, reader), (stamp, 1, text))
        return fallback, text

    def flooded_again(self, flood, reader, relays=0):
        """A reply that was flooded in place of a directed packet got no receipt. The one flood
        that follows it, once a receipt has had its time to come back through that many relays."""
        self.assertTrue(flood.is_route_flood())
        stamp, attempt, text = self.plain(flood, reader)
        self.assertEqual(attempt, 0)
        wait = math.ceil(self.receipt_time(flood, relays))
        self.assertEqual(self.second_by_second(wait - 1), [])
        (again,) = self.after(1)
        self.assertTrue(again.is_route_flood())
        # The same words and timestamp, counted as a second attempt.
        self.assertEqual(self.plain(again, reader), (stamp, 1, text))
        return again, text

    def read_flood(self, packet, reader, text, learned=None):
        self.assertTrue(packet.is_route_flood())
        self.assertEqual(packet.get_path_hash_count(), 0)
        self.assertNotIn(b"Pong.", packet.write_to())
        # The receiving radio's PATH both carries its receipt and teaches the
        # station the route the encrypted Pong took to reach that radio.
        learned = learned or [b"AB", b"CD", b"EF", b"GH"]
        packet.set_path(b"".join(learned), PathUtils.encode_path_len(2, len(learned)))
        received = asyncio.Event()

        async def return_path(response, **kwargs):
            self.assertEqual(response.get_payload_type(), PAYLOAD_TYPE_PATH)
            await self.native.bridge.process_received_packet(response)
            received.set()
            return True

        handler = self.native.bridge._protocol_response_handler
        # The memory radio has only one copy. Skip waiting for better copies.
        with patch.object(reader, "_packet_injector", return_path), patch.object(handler.return_path_teacher, "_settle_s", 0):
            self.run_async(reader.process_received_packet(packet))
            self.run_async(asyncio.wait_for(received.wait(), 4))
            self.run_async(handler.wait_for_pending_reciprocals())
            self.run_async(handler.return_path_teacher.wait_for_pending())
        self.assertEqual(packet.decrypted["text"], text)
        self.assertEqual(self.pump(), ["visitor_ack" if reader is self.visitor else "ack"])
        self.session.drain()
        contact = self.native.bridge.contacts.get_by_key(reader._identity.get_public_key())
        self.assertEqual((contact.out_path_len, bytes(contact.out_path)), (packet.path_len, b"".join(learned)))
        return learned

    def test_visitor_missed_direct_reply_gets_one_flood_and_learns_next_direct_route(self):
        self.says("PING")
        (direct,) = self.after(2)
        fallback, text = self.resent(direct, self.visitor)
        self.assertIn("Pong. SNR", text)
        learned = self.read_flood(fallback, self.visitor, text)
        self.assertEqual([row[0] for row in self.db.execute("SELECT state FROM visitor_replies ORDER BY created")],
                         ["UNKNOWN_DELIVERY", "ACKNOWLEDGED"])
        self.assertEqual(self.after(60), [])  # No welcome pages follow the fallback.
        # Recovery is useful only if the next ordinary command gets through.
        self.says("HELP")
        (reply,) = self.after(2)
        self.assertTrue(reply.is_route_direct())
        self.assertEqual(reply.get_path_hashes(), learned)
        reply.set_path(b"", PathUtils.encode_path_len(2, 0))
        self.assertIn("HELP", self.reads(reply))
        self.assertEqual(self.today()["acknowledged"], 2)

    def test_approved_ping_without_ack_gets_one_flood_after_timeout(self):
        (direct,) = self.approved_ping()
        fallback, text = self.resent(direct, self.phone)
        self.assertIn("Pong. SNR", text)
        self.read_flood(fallback, self.phone, text)
        self.assertEqual(self.responder.status()["acknowledged_24h"], 1)
        self.assertEqual(self.after(60), [])

    def test_unknown_routes_flood_after_the_route_grace_and_share_the_rolling_limits(self):
        for key in (self.visitor_key, self.native.peer):
            self.native.bridge.contacts.update(Contact(public_key=key, out_path_len=-1, out_path=b""))

        def flooded(sent):
            """What follows a message once the PATH exchange has had its time, and nothing before."""
            self.assertEqual(sent + self.after(2), [])
            return self.after(2) + self.after(2) + self.after(2)

        self.says("PING")
        (fallback,) = flooded(self.after(2))
        self.assertTrue(fallback.is_route_flood())
        self.assertIn("Pong. SNR", self.plain(fallback, self.visitor)[2])
        self.assertEqual(self.after(ACK_WINDOW + 1), [])  # Losing the flood's ACK never starts another attempt.
        # FLOODS_PER_PEER floods to one key in ten minutes. The next reply is not flooded.
        for _ in range(FLOODS_PER_PEER):
            (approved,) = flooded(self.approved_ping())
            self.assertTrue(approved.is_route_flood())
        self.assertEqual(flooded(self.approved_ping()), [])
        self.assertEqual([key for _, key in self.native.worker.floods], [self.visitor_key] + [self.native.peer] * FLOODS_PER_PEER)
        # Someone else still has theirs, and the approved handset again once its oldest is ten minutes old.
        self.says("MESH")
        (fallback,) = flooded(self.after(2))
        self.assertEqual(self.plain(fallback, self.visitor)[1:], (0, self.mesh))
        (approved,) = flooded(self.approved_ping(advance=600))
        self.assertTrue(approved.is_route_flood())
        self.assertEqual(self.after(90), [])
        self.assertEqual(self.today()["reply_floods"], 2)

    # ------------------------------------------------------------------ a flooded DM is answered by flood

    def approved_flood(self, text="PING"):
        """The approved handset floods a DM, as after Reset Path. What the worker sent at once."""
        self.flood_dm(self.phone, text)
        event = self.frame()
        self.assertEqual(event["observation"]["route"], "direct")
        self.session.events.put_nowait((self.session.generation, time.monotonic() - REQUEST_GRACE_SECONDS, event))
        return self.after(0)

    def mirrored(self, sent):
        """What follows a flooded DM once the repeaters have had SETTLE_MIN seconds, and nothing before."""
        for _ in range(SETTLE_MIN - 1):
            sent = sent + self.after(1)
        self.assertEqual(sent, [])
        return self.after(1) + self.after(1) + self.after(1)

    def after_the_wait(self, quiet=SETTLE_MIN - 1):
        """Nothing while the repeaters finish with a flooded DM. Then the first thing sent, the second it is.

        With quiet given: nothing for that many seconds first, whatever the reply waits for."""
        for _ in range(quiet):
            self.assertEqual(self.after(1), [])
        for _ in range(3):
            sent = self.after(1)
            if sent:
                return sent
        return []

    def test_approved_flooded_dm_with_a_saved_route_is_answered_by_one_flood_and_no_directed_packet(self):
        # Heard weakly, with no relay between and none in any later copy: nothing says a
        # directed packet would arrive.
        self.settle_wait(True)
        peer = self.native.peer
        self.assertEqual(self.native.bridge.contacts.get_by_key(peer).out_path_len, 0)
        (flood,) = self.mirrored(self.approved_flood())
        self.assertTrue(flood.is_route_flood())
        stamp, attempt, text = self.plain(flood, self.phone)
        self.assertEqual(attempt, 0)      # the first sending of these words, not a resend
        self.assertIn("Pong, direct.", text)
        self.assertEqual([key for _, key in self.native.worker.floods], [peer])
        self.assertTrue(self.sub.bot_dm_grants.recovery.mirror)
        self.read_flood(flood, self.phone, text)
        status = self.responder.status()
        self.assertEqual((status["attempts_24h"], status["acknowledged_24h"]), (1, 1))
        # One transmission in all: no directed copy, and a lost receipt would start nothing either.
        self.assertEqual(self.after(ACK_WINDOW + 1), [])
        self.assertEqual(self.after(60), [])
        self.assertEqual(len(self.native.worker.floods), 1)

    def test_visitor_dm_flooded_through_relays_is_answered_along_its_reversed_path_and_then_by_one_flood(self):
        self.settle_wait(True)
        hashes = [b"AB", b"CD"]
        for saved in ((0, b""), (-1, b"")):
            with self.subTest(saved_route=saved[0]):
                self.native.bridge.contacts.update(Contact(
                    public_key=self.visitor_key, out_path_len=saved[0], out_path=saved[1]))
                self.receive_relayed_dm(self.visitor, "PING", hashes)
                self.assertEqual(self.pump(), ["visitors", "visitor"])
                self.session.drain()
                floods = len(self.native.worker.floods)
                # Nothing before the repeaters are done. Then one directed packet, back through them.
                (direct,) = self.after_the_wait()
                self.assertTrue(direct.is_route_direct())
                self.assertEqual(direct.get_path_hashes(), hashes[::-1])
                self.assertEqual(len(self.native.worker.floods), floods)
                if saved[0] == 0:
                    # It arrives, and its receipt ends the sequence: no flood is spent.
                    direct.set_path(b"", PathUtils.encode_path_len(2, 0))
                    self.assertIn("Pong via 2 repeaters", self.reads(direct))
                    for packet in self.after(ACK_WINDOW + 1) + self.after(60):
                        self.assertTrue(packet.is_route_direct())
                    self.assertEqual(len(self.native.worker.floods), floods)
                    continue
                # No receipt: the same words follow once as a flood, which teaches the route.
                fallback, text = self.resent(direct, self.visitor)
                # The welcome that followed the first exchange was not confirmed, so this reading
                # came in its shortest form (LINKTEST.md): three cipher blocks.
                self.assertEqual(text, "Pong via 4142>4344. Last hop SNR -3.5 dB.")
                self.assertEqual([key for _, key in self.native.worker.floods[floods:]], [self.visitor_key])
                self.read_flood(fallback, self.visitor, text)
                self.assertEqual(self.after(60), [])
                self.assertEqual(len(self.native.worker.floods), floods + 1)
        today = self.today()
        # Three transmissions for two messages: the second message's reply went out twice.
        self.assertEqual((today["answered"], today["reply_floods"]), (3, 1))

    # ------------------------------------------------------------------ a retry is the same request

    def retry(self, text, stamp, attempt, hashes=None, sender=None, *, passed=False):
        """A later attempt of the visitor's message reaches the station: the same words and timestamp.
        Of the approved handset's message when that handset is given as the sender.

        Nothing is passed to the worker for it. The station acknowledges it as it does every
        attempt, with a PATH return for a flood and an ACK otherwise. The text packets sent meanwhile.

        passed: the test expects the station to take this attempt for a request of its own. It
        is then given to the worker's session as far_dm gives a message."""
        self.native.daemon.path_helper = None
        sender = sender or self.visitor
        outgoing, tag = PacketBuilder.create_text_message(
            contact=sender.contacts.get_proxy_by_key(self.native.sender), local_identity=sender._identity,
            message=text, message_type="flood" if hashes else "direct", attempt=attempt, txt_type=0, timestamp=stamp)
        if hashes:
            outgoing.set_path(b"".join(hashes), PathUtils.encode_path_len(len(hashes[0]), len(hashes)))
        start = len(self.native.radio.wires)
        try:
            self.receive(outgoing, expect_event=passed)
        except TimeoutError:
            if not passed:
                raise
            self.fail("the station took this attempt for a repeat and passed nothing on")

        async def wait_for_path():
            while len(self.native.radio.wires) == start:
                await asyncio.sleep(0.005)
            await self.native.settled()

        self.run_async(asyncio.wait_for(wait_for_path() if hashes else self.wait_for_request_ack(start, tag), 5))
        if not passed:
            self.assertEqual(self.pump(), [])
        elif sender is self.visitor:
            self.assertEqual(self.pump(), ["visitors", "visitor"])
        else:
            event = self.frame()
            if hashes:
                self.assertEqual((event["observation"]["route"], event["observation"]["hops"]), ("relayed", len(hashes)))
            self.session.events.put_nowait((self.session.generation, time.monotonic() - REQUEST_GRACE_SECONDS, event))
        self.session.drain()
        return self.texts(start)

    def own_replies(self):
        return self.desk.ledger.own(self.desk._ref(self.visitor_key.hex()), self.now)

    def worker_floods(self):
        """The floods of these ten minutes in the worker's own count, which it holds against the limit for everyone."""
        row = self.db.execute("SELECT value FROM settings WHERE key='reply_floods'").fetchone()
        return sum(self.now - at < 600 for at, _ in json.loads(row[0])) if row else 0

    def test_direct_retries_of_one_message_get_one_reply_and_its_one_flood(self):
        self.says("PING")
        stamp = self.now
        (reply,) = self.after(2)
        self.assertTrue(reply.is_route_direct())
        words = self.plain(reply, self.visitor)
        # The handset saw no receipt and sends the same message twice more.
        for attempt in (1, 2):
            self.now += 3
            self.assertEqual(self.retry("PING", stamp, attempt), [])
            self.assertEqual(self.after(0), [])
        sent = []
        for _ in range(ACK_WINDOW):
            sent += self.after(1)
        # The one flood that follows a directed reply with no receipt, and nothing for the retries.
        (flood,) = sent
        self.assertTrue(flood.is_route_flood())
        self.assertEqual(self.plain(flood, self.visitor), (words[0], 1, words[2]))
        self.assertEqual(self.after(30) + self.after(30), [])
        # Two transmissions against this person's ten minutes and everyone's, one answer against their day.
        self.assertEqual(self.own_replies(), (2, 1))
        self.assertEqual([row[0] for row in self.db.execute("SELECT kind FROM visitor_replies ORDER BY created")],
                         ["reply", "resend"])
        self.says("MESH")           # the numbers travel with the next message
        today = self.today()
        self.assertEqual((today["reply_floods"], today["repeats"]), (1, 2))
        self.assertNotIn("refused:superseded by a newer message", today)

    def test_flooded_retries_of_one_message_get_one_reply_the_way_the_last_one_came(self):
        self.settle_wait(True)
        self.native.bridge.contacts.update(Contact(public_key=self.visitor_key, out_path_len=-1, out_path=b""))
        first, later = [b"AB", b"CD"], [b"EF", b"GH"]
        self.receive_relayed_dm(self.visitor, "PING", first)
        stamp = self.now
        self.assertEqual(self.pump(), ["visitors", "visitor"])
        self.session.drain()
        floods = len(self.native.worker.floods)
        sent = []
        for _ in range(SETTLE_MIN - 1):
            sent += self.after(1)
        # The handset's next attempt comes through other repeaters before the reply has left.
        sent += self.retry("PING", stamp, 1, later)
        for _ in range(SETTLE_MIN - 1):
            sent += self.after(1)
        self.assertEqual(sent, [])
        # The wait began again with that attempt. Then one directed packet, back through its repeaters.
        for _ in range(3):
            sent = self.after(1)
            if sent:
                break
        (direct,) = sent
        self.assertTrue(direct.is_route_direct())
        self.assertEqual(direct.get_path_hashes(), later[::-1])
        self.assertEqual(len(self.native.worker.floods), floods)
        fallback, text = self.resent(direct, self.visitor)
        self.assertIn("Pong via 2 repeaters (4142>4344)", text)     # the reading is of the message first heard
        self.assertTrue(fallback.is_route_flood())
        self.assertEqual(self.after(60), [])
        self.assertEqual(self.own_replies(), (2, 1))
        self.assertEqual(len(self.native.worker.floods), floods + 1)

    def test_flooded_dm_is_answered_by_a_directed_packet_when_that_radios_flood_limit_is_used_up(self):
        # The worker counts only the limit for everyone. The station also holds each radio to
        # FLOODS_PER_PEER, and with that used up it quotes the directed reply as it always did.
        self.use_up_floods()
        (direct,) = self.approved_flood()
        self.assertTrue(direct.is_route_direct())
        self.assertEqual(direct.get_path_hashes(), [])
        self.assertFalse(self.sub.bot_dm_grants.recovery.mirror)
        self.received_ack.clear()
        self.run_async(self.phone.process_received_packet(direct))
        self.run_async(asyncio.wait_for(self.received_ack.wait(), 3))
        self.assertEqual(self.pump(), ["ack"])
        self.session.drain()
        self.assertEqual(self.responder.status()["acknowledged_24h"], 1)
        self.assertEqual(self.after(ACK_WINDOW + 1), [])
        self.assertEqual(len(self.native.worker.floods), FLOODS_PER_PEER)
        # The same for a visitor whose flood came through relays: along the reversed path.
        self.use_up_floods(self.visitor_key)
        hashes = [b"AB", b"CD"]
        self.receive_relayed_dm(self.visitor, "PING", hashes)
        self.assertEqual(self.pump(), ["visitors", "visitor"])
        self.session.drain()
        (reply,) = self.after(2)
        self.assertTrue(reply.is_route_direct())
        self.assertEqual(reply.get_path_hashes(), hashes[::-1])
        self.assertEqual(len(self.native.worker.floods), 2 * FLOODS_PER_PEER)
        self.assertNotIn("reply_floods", self.today())

    def test_dm_that_arrived_as_a_directed_packet_is_answered_by_a_directed_packet(self):
        (direct,) = self.approved_ping()
        self.assertTrue(direct.is_route_direct())
        self.assertFalse(self.sub.bot_dm_grants.recovery.mirror)
        self.received_ack.clear()
        self.run_async(self.phone.process_received_packet(direct))
        self.run_async(asyncio.wait_for(self.received_ack.wait(), 3))
        self.assertEqual(self.pump(), ["ack"])
        self.session.drain()
        self.says("PING")
        (reply,) = self.after(2)
        self.assertTrue(reply.is_route_direct())
        self.assertIn("Pong", self.reads(reply))
        self.assertFalse(self.native.worker.floods)
        self.assertNotIn("reply_floods", self.today())

    def test_native_ack_cancels_fallback_even_when_worker_misses_receipt(self):
        (direct,) = self.approved_ping()
        self.assertTrue(direct.is_route_direct())
        self.run_async(self.phone.process_received_packet(direct))
        self.run_async(asyncio.wait_for(self.received_ack.wait(), 3))
        self.assertEqual(self.frame()["type"], "ack")  # Drop it before the worker sees it.
        self.assertEqual(self.after(ACK_WINDOW), [])
        self.assertEqual(self.after(60), [])

    # ------------------------------------------------------------------ a far radio is answered by flood, twice at most

    # Seconds from the arrival of a flooded DM to the flood that answers it, for a test that
    # says which second that is. The repeaters have their SETTLE_MIN seconds first. Then the
    # worker asks for the reply under the message's request id and is offered the flood in
    # its place, and it asks for that flood in its next turn, one second on.
    FLOOD_LEAVES = SETTLE_MIN + 1

    def far_dm(self, handset, hashes, text="PING", advance=61):
        """A DM that the handset flooded reaches the station through those relays, or with no
        relay between when none is given. What the worker sent at once."""
        start = len(self.native.radio.wires)
        self.receive_relayed_dm(handset, text, hashes, advance=advance)
        if handset is self.visitor:
            self.assertEqual(self.pump(), ["visitors", "visitor"])
        else:
            event = self.frame()
            self.assertEqual((event["observation"]["route"], event["observation"]["hops"]),
                             ("relayed" if hashes else "direct", len(hashes)))
            self.session.events.put_nowait((self.session.generation, time.monotonic() - REQUEST_GRACE_SECONDS, event))
        self.session.drain()
        return self.texts(start)

    def far_ping(self, handset, hashes):
        """PING, flooded by the handset through six or more relays, and the flood that answers it.

        Nothing leaves while the repeaters finish with the DM. Then the reply goes out as the DM
        came: one flood, the first sending of its words, and no directed packet. Returns the
        flood, its timestamp and its words.
        """
        self.assertEqual(self.far_dm(handset, hashes), [])
        (flood,) = self.after_the_wait()
        self.assertTrue(flood.is_route_flood())
        self.assertEqual(flood.get_path_hash_count(), 0)
        stamp, attempt, text = self.plain(flood, handset)
        # Three cipher blocks whatever the number of relays is here, so every such reply is
        # as long on air as the next, and the time for its receipt differs by the relays alone.
        self.assertEqual((attempt, text), (0, f"Pong, {len(hashes)} repeaters. Last hop SNR -3.5 dB."))
        # Counted at the station as that radio's flood, the newest of its list.
        self.assertEqual(self.native.worker.floods[-1][1], handset._identity.get_public_key())
        return flood, stamp, text

    def far_multi(self, hashes):
        """MULTI, flooded by the approved handset through those relays. The station collects the
        copies of a MULTI for six seconds, and only then opens its reply opportunity and
        passes the message on (bot_events.py). Returns what ends those six seconds, for the
        test to call when its own clock says they are over. That gives what the worker
        sent at once.

        The station's timer for the six seconds runs on asyncio's clock, which no test
        moves, so it is stopped here. What it was to do is done in its place and as it
        would have done it: in the timer's context, which holds the moment the message
        arrived (_receiving in pilot_events.py). The message then goes to the worker's
        session as far_dm gives one.
        """
        self.receive_relayed_dm(self.phone, "MULTI", hashes, expect_event=False)
        ((ident, (_, timer, _)),) = self.sub.bot.pending.items()
        context = timer.get_context()
        timer.cancel()

        def collected():
            context.run(self.sub.bot.finish, ident)
            self.assertFalse(self.sub.queue.empty(), "the station passed the MULTI on to nobody")
            event = self.frame()
            self.assertEqual((event["text"], [route["hops"] for route in event["routes"]]), ("LLM MULTI", [len(hashes)]))
            self.session.events.put_nowait((self.session.generation, time.monotonic() - REQUEST_GRACE_SECONDS, event))
            return self.after(0)

        return collected

    def flood_to_come(self, handset):
        """(the worker, the station): whether each still holds a flood that is to follow the last reply to that handset."""
        if handset is self.visitor:
            tables, worker = [self.sub.visitors.grants_for(self.visitor_key.hex())], bool(self.desk.fallbacks)
        else:
            tables = [self.sub.grants, self.sub.bot_dm_grants]
            worker = any(job is not None and job.get("flood_fallback")
                         for job in (self.governor.deferred, self.governor.standby))
        held = [grants.entries.get(ident) for grants in tables if grants.recovery
                for ident in (grants.recovery.fallback, grants.recovery.retry)]
        return worker, any(entry is not None and not entry.claimed for entry in held)

    def numbers(self):
        """The visitors' numbers of the last seven days: today's, for a test whose clock may pass midnight UTC."""
        return self.session.status()["visitors"]["last_7_days"]

    def refused(self):
        """What the worker has counted as refused or dropped, by reason: the "suppressed" numbers of its status."""
        return dict(self.db.execute("SELECT reason, n FROM suppression_counts").fetchall())

    def asked(self):
        """Every request the worker has named to the station so far, for a quote or to send, oldest first."""
        return [call.args[0].get("request_id") for call in self.client._post.call_args_list]

    def busy_radio(self):
        """Other traffic takes the transmitter, and the station refuses every quote. Returns what gives it back."""
        lock = self.native.engine._tx_lock
        self.run_async(lock.acquire())

        async def free():
            lock.release()

        return lambda: self.run_async(free())

    def test_approved_dm_flooded_through_twelve_relays_is_answered_by_one_flood_and_a_receipt_17_seconds_later_counts(self):
        # Six relays or more between the two radios (FAR_RELAYS): a directed packet is sent once,
        # and every one of them would have to pass it on. The reply goes out as the DM came.
        self.settle_wait(True)
        far = self.relays(12)
        flood, stamp, text = self.far_ping(self.phone, far)
        self.assertTrue(self.sub.bot_dm_grants.recovery.mirror)
        # Should no receipt come, the reply is flooded once more. Worker and station hold that ready.
        self.assertEqual(self.flood_to_come(self.phone), (True, True))
        # The receipt has the twelve relays to cross as well, and is given the time for them
        # (receipt_time). It is back after 17 s: inside that time, and later than the ten
        # seconds every flood's receipt was once given (ACK_WINDOW), which would have called
        # it lost.
        self.assertTrue(ACK_WINDOW < 17 < self.receipt_time(flood, 12))
        self.assertEqual(self.second_by_second(17), [])
        self.assertEqual(self.states(), ["IN_FLIGHT"])
        self.read_flood(flood, self.phone, text, far[::-1])
        self.assertEqual(self.states(), ["ACKNOWLEDGED"])
        status = self.responder.status()
        self.assertEqual((status["attempts_24h"], status["acknowledged_24h"]), (1, 1))
        # The reply arrived, so it is not flooded again: neither side holds a second flood now.
        self.assertEqual(self.flood_to_come(self.phone), (False, False))
        self.assertEqual(self.second_by_second(150), [])
        self.assertEqual((len(self.native.worker.floods), self.worker_floods()), (1, 1))

    def test_visitor_dm_flooded_through_sixteen_relays_is_answered_by_one_flood_and_a_receipt_25_seconds_later_starts_the_welcome(self):
        from mesh_edge import features
        from mesh_edge.tour import GAP_SECONDS
        self.settle_wait(True)
        far = self.relays(16)
        flood, stamp, text = self.far_ping(self.visitor, far)
        self.assertEqual(self.flood_to_come(self.visitor), (True, True))
        # Sixteen relays. The receipt comes after 25 s: inside the time for sixteen
        # (receipt_time), and later than the ten seconds of a short route (ACK_WINDOW).
        self.assertTrue(ACK_WINDOW < 25 < self.receipt_time(flood, 16))
        self.assertEqual(self.second_by_second(25), [])
        self.assertEqual(self.states(self.visitor), ["IN_FLIGHT"])
        route = self.read_flood(flood, self.visitor, text, far[::-1])
        self.assertEqual(self.states(self.visitor), ["ACKNOWLEDGED"])
        self.assertEqual(self.flood_to_come(self.visitor), (False, False))
        # The first reply was acknowledged in time, so the welcome goes on as it does next to
        # the station: its two messages, each after a gap, as directed packets along the
        # route that the receipt taught. A page is never flooded.
        got = []
        for _ in range(2):
            self.assertEqual(self.second_by_second(GAP_SECONDS - 1), [])
            (page,) = self.after(1)
            self.assertTrue(page.is_route_direct())
            self.assertEqual(page.get_path_hashes(), route)
            page.set_path(b"", PathUtils.encode_path_len(2, 0))     # every relay passed it on
            got.append(self.reads(page))
        self.assertEqual(got, features.visitor_pages(self.governor.config, welcome=True))
        self.assertEqual(self.second_by_second(150), [])
        numbers = self.numbers()
        self.assertEqual((numbers["answered"], numbers["reply_floods"], numbers["welcome_messages"],
                          numbers["acknowledged"], numbers["welcomes_completed"]), (1, 1, 2, 3, 1))
        self.assertEqual((len(self.native.worker.floods), self.worker_floods()), (1, 1))

    def test_dm_flooded_through_five_relays_is_still_answered_by_a_directed_packet_and_then_by_one_flood(self):
        # Five relays are not far (FAR_RELAYS is six): everything is as it was. The reply goes
        # back along the DM's own relays, one flood follows when no receipt comes, and nothing
        # follows that flood, because it is the reply's second transmission already.
        self.settle_wait(True)
        near = self.relays(5)
        for handset in (self.phone, self.visitor):
            with self.subTest(visitor=handset is self.visitor):
                floods = len(self.native.worker.floods)
                self.assertEqual(self.far_dm(handset, near), [])
                (direct,) = self.after_the_wait()
                self.assertTrue(direct.is_route_direct())
                self.assertEqual(direct.get_path_hashes(), near[::-1])
                self.assertEqual(len(self.native.worker.floods), floods)
                self.assertEqual(self.flood_to_come(handset), (True, True))
                fallback, text = self.resent(direct, handset)
                self.assertIn("Pong", text)
                self.assertTrue(fallback.is_route_flood())
                self.assertEqual(self.flood_to_come(handset), (False, False))
                # However long one waits.
                self.assertEqual(self.second_by_second(200), [])
                self.assertEqual(self.states(handset), ["UNKNOWN_DELIVERY", "UNKNOWN_DELIVERY"])
                self.assertEqual([key for _, key in self.native.worker.floods[floods:]],
                                 [handset._identity.get_public_key()])
        self.assertEqual([row[0] for row in self.db.execute("SELECT kind FROM visitor_replies ORDER BY created")],
                         ["reply", "resend"])
        self.assertEqual(self.worker_floods(), 2)

    def test_approved_far_reply_with_no_receipt_is_flooded_once_more_when_the_time_for_its_relays_is_up_and_never_again(self):
        self.settle_wait(True)
        peer = self.native.peer
        flood, stamp, text = self.far_ping(self.phone, self.relays(12))
        # A receipt through twelve relays is given more than the ten seconds of a short route
        # (ACK_WINDOW). Nothing while that time runs, and in the second in which it ends the
        # same words with the same timestamp, as a second attempt (flooded_again).
        self.assertGreater(self.receipt_time(flood, 12), ACK_WINDOW)
        again, _ = self.flooded_again(flood, self.phone, 12)
        # Each of the two is a transmission of its own: counted at the station against this
        # radio's floods and everyone's, counted by the worker, and a row in the ledger.
        self.assertEqual([key for _, key in self.native.worker.floods], [peer, peer])
        self.assertEqual(self.worker_floods(), 2)
        status = self.responder.status()
        self.assertEqual((status["attempts_24h"], status["acknowledged_24h"]), (2, 0))
        # Nothing follows a second transmission, however long its receipt stays away.
        self.assertEqual(self.flood_to_come(self.phone), (False, False))
        self.assertEqual(self.second_by_second(200), [])
        self.assertEqual(self.states(), ["UNKNOWN_DELIVERY", "UNKNOWN_DELIVERY"])
        self.assertEqual((len(self.native.worker.floods), self.worker_floods()), (2, 2))

    def test_visitor_far_reply_with_no_receipt_is_flooded_once_more_and_that_ends_the_welcome(self):
        self.settle_wait(True)
        flood, stamp, text = self.far_ping(self.visitor, self.relays(12))
        self.assertEqual(self.session.status()["visitors"]["welcomes_under_way"], 1)
        again, _ = self.flooded_again(flood, self.visitor, 12)
        self.assertEqual([key for _, key in self.native.worker.floods], [self.visitor_key] * 2)
        self.assertEqual(self.worker_floods(), 2)
        # Two transmissions against this person's ten minutes and everyone's, one answer against their day.
        self.assertEqual(self.own_replies(), (2, 1))
        self.assertEqual([row[0] for row in self.db.execute("SELECT kind FROM visitor_replies ORDER BY created")],
                         ["reply", "resend"])
        # The first reply was not acknowledged, so no page of the welcome follows. Neither
        # does a third transmission of the reply.
        self.assertEqual(self.flood_to_come(self.visitor), (False, False))
        self.assertEqual(self.second_by_second(200), [])
        self.assertEqual(self.states(self.visitor), ["UNKNOWN_DELIVERY", "UNKNOWN_DELIVERY"])
        numbers = self.numbers()
        self.assertEqual((numbers["answered"], numbers["reply_floods"], numbers["welcomes_stopped"]), (2, 2, 1))
        self.assertFalse({"acknowledged", "welcome_messages", "welcomes_completed"} & set(numbers))
        self.assertEqual(len(self.native.worker.floods), 2)

    def test_with_a_minute_between_replies_a_reply_that_was_flooded_is_not_flooded_a_second_time_and_nothing_stands_by_for_it(self):
        # As shipped, a minute lies between two replies to one radio, and every transmission is
        # a reply for that (this harness sets no such minute). A flood's receipt has 45 s at
        # most, so that minute always ends later than the second flood falls due, and a
        # second flood goes out when it is due or not at all. Here: not at all. The worker
        # keeps none standing by either. For that minute it would hold the one place in
        # which a reply is awaited, and everybody else's reply behind it. Nothing was asked
        # of the station, so nothing is counted as refused.
        self.governor.config.dm_cooldown_seconds = 60
        self.settle_wait(True)
        flood, stamp, text = self.far_ping(self.phone, self.relays(12))
        # The station offers the second flood, as it does to every worker. This one never asks for it.
        second = self.sub.bot_dm_grants.recovery.retry
        self.assertIn(second, self.sub.bot_dm_grants.entries)
        self.assertEqual(self.flood_to_come(self.phone), (False, True))
        self.assertEqual((self.governor.standby, self.governor.deferred), (None, None))
        self.assertEqual(self.second_by_second(200), [])
        self.assertNotIn(second, self.asked())
        self.assertEqual(self.refused(), {})
        self.assertEqual(self.states(), ["UNKNOWN_DELIVERY"])
        status = self.responder.status()
        self.assertEqual((status["attempts_24h"], status["acknowledged_24h"]), (1, 0))
        self.assertEqual((len(self.native.worker.floods), self.worker_floods()), (1, 1))

    def test_with_a_minute_between_replies_the_flood_after_a_directed_reply_still_goes_out_when_that_minute_is_over(self):
        # The flood that follows a directed reply is another matter. It is the only second
        # transmission that reply has, and it has always waited out the minute between two
        # replies. It still does.
        self.governor.config.dm_cooldown_seconds = 60
        self.settle_wait(True)
        near = self.relays(5)
        self.assertEqual(self.far_dm(self.phone, near), [])
        (direct,) = self.after_the_wait()
        self.assertTrue(direct.is_route_direct())
        self.assertEqual(direct.get_path_hashes(), near[::-1])
        stamp, attempt, text = self.plain(direct, self.phone)
        self.assertEqual(attempt, 0)
        # No receipt in its ten seconds. The flood stands by for the rest of the minute.
        self.assertEqual(self.second_by_second(59), [])
        self.assertEqual(self.flood_to_come(self.phone), (True, True))
        (fallback,) = self.after(1)
        self.assertTrue(fallback.is_route_flood())
        self.assertEqual(self.plain(fallback, self.phone), (stamp, 1, text))
        self.assertEqual(self.second_by_second(200), [])
        self.assertEqual(self.states(), ["UNKNOWN_DELIVERY", "UNKNOWN_DELIVERY"])
        self.assertEqual(self.refused(), {})
        self.assertEqual((len(self.native.worker.floods), self.worker_floods()), (1, 1))

    def test_with_a_minute_between_replies_the_answer_to_a_yes_gets_no_second_flood_either_and_the_persons_next_message_is_answered(self):
        # Two replies are not held to the minute between replies: the confirmation of a YES,
        # and the notice for a YES that came before its question was acknowledged
        # (mesh_edge/governor.py). A person answers a question sooner than a minute after
        # it, so the confirmation goes out inside the minute, as it always did. Its second
        # flood is another matter: while the minute is running no reply has one, these two
        # no more than any other. (They did have one. The confirmation was flooded a second
        # time, which used up the three replies a person has in ten minutes as shipped, and
        # the person's next message got no reply. This harness allows thirty replies in ten
        # minutes, and this test the three.)
        self.governor.config.dm_cooldown_seconds, self.governor.config.user_per_10m = 60, 3
        self.settle_wait(True)
        far = self.relays(12)
        self.assertEqual(self.far_dm(self.phone, far, text="REG"), [])
        (question,) = self.after_the_wait()
        asked, left = self.plain(question, self.phone)[2], self.now
        self.assertIn("Save every @mention of you on #austin for 24h?", asked)
        # The handset reads the question three seconds after it left, and the person
        # answers ten seconds later.
        self.assertEqual(self.second_by_second(3), [])
        self.read_flood(question, self.phone, asked, far[::-1])
        self.assertEqual(self.far_dm(self.phone, far, text="YES", advance=10), [])
        (confirmation,) = self.after_the_wait()
        self.assertTrue(confirmation.is_route_flood())
        attempt, words = self.plain(confirmation, self.phone)[1:]
        self.assertEqual(attempt, 0)
        self.assertIn("You are signed up.", words)
        # The question left less than a minute ago: this goes out inside the minute.
        self.assertLess(self.now - left, self.governor.config.dm_cooldown_seconds)
        # No receipt comes for it. The station offers its second flood, as it does to every
        # worker. This one keeps none standing by, and sends none.
        self.assertEqual(self.flood_to_come(self.phone), (False, True))
        self.assertEqual((self.governor.standby, self.governor.deferred), (None, None))
        self.assertEqual(self.second_by_second(61), [])
        # Two of the three replies are used. The person's next message, when the minute
        # is over, has the third.
        self.assertEqual(self.far_dm(self.phone, far, text="MESH", advance=1), [])
        (answer,) = self.after_the_wait()
        self.assertEqual((answer.is_route_flood(), self.plain(answer, self.phone)[1]), (True, 0))
        self.assertEqual(self.second_by_second(200), [])
        # Three messages, and one transmission for each.
        self.assertEqual(self.states(), ["ACKNOWLEDGED", "UNKNOWN_DELIVERY", "UNKNOWN_DELIVERY"])
        self.assertEqual(self.refused(), {})
        self.assertEqual((len(self.native.worker.floods), self.worker_floods()), (3, 3))

    def test_with_a_minute_between_replies_a_visitor_is_answered_as_soon_as_the_approved_handsets_one_flood_has_had_its_time(self):
        # One reply is awaited at a time, the approved handset's first, and a flood that
        # stands by keeps that place. A second flood that stood by for the minute between two
        # replies made every visitor wait out that minute: one who wrote a second after the
        # approved handset was answered more than a minute later, at the very end of the
        # 75 s in which a reply to them is sent at all. Nothing stands by now, and their
        # reply goes out when the receipt of the approved handset's one flood has had its time.
        self.governor.config.dm_cooldown_seconds = 60
        self.settle_wait(True)
        far, peer = self.relays(12), self.native.peer
        self.assertEqual(self.far_dm(self.phone, far), [])
        arrived = self.now
        # The visitor is near the station. Their message comes one second later, as a directed packet.
        self.says("PING", advance=1)
        (mine,) = self.after_the_wait()
        self.assertEqual(self.now - arrived, self.FLOOD_LEAVES)
        self.assertTrue(mine.is_route_flood())
        self.assertEqual(self.plain(mine, self.phone)[1], 0)
        # The receipt has the time for twelve relays. In the second in which that ends, the
        # visitor is answered: inside the minute, which a flood that stood by made them wait out.
        wait = math.ceil(self.receipt_time(mine, 12))
        self.assertEqual(self.second_by_second(wait - 1), [])
        (theirs,) = self.after(1)
        self.assertLess(self.now - arrived, self.governor.config.dm_cooldown_seconds)
        self.assertTrue(theirs.is_route_direct())
        self.assertEqual(self.plain(theirs, self.visitor)[1], 0)
        # No receipt for theirs either, and its one flood follows after the ten seconds of a
        # short route. A visitor's replies have no minute between them.
        _, text = self.resent(theirs, self.visitor)
        self.assertIn("Pong. SNR", text)
        self.assertEqual(self.second_by_second(200), [])
        # One transmission to the approved handset, two to the visitor, and nothing refused.
        self.assertEqual((self.states(), self.states(self.visitor)), (["UNKNOWN_DELIVERY"], ["UNKNOWN_DELIVERY"] * 2))
        self.assertEqual([key for _, key in self.native.worker.floods], [peer, self.visitor_key])
        self.assertEqual(self.worker_floods(), 2)
        self.assertEqual(self.refused(), {})
        numbers = self.numbers()
        self.assertEqual((numbers["answered"], numbers["reply_floods"]), (2, 1))
        self.assertNotIn("refused:expired before reply", numbers)

    def test_second_flood_that_meets_a_minute_between_replies_at_its_time_is_dropped_and_not_kept_for_later(self):
        # With no time between two replies a second flood stands by until it is due, as at
        # the station where the waits were measured. The operator can set that time while
        # the worker runs (dm_cooldown_seconds is one of the settings that can be changed
        # in service). Set to the shipped minute while the flood stands by, it stops that
        # flood at its time. The flood is sent at its time or not at all: it is dropped
        # and counted once. Kept for the rest of the minute, it would keep the visitor
        # behind it waiting for that minute as well.
        self.settle_wait(True)
        far, peer = self.relays(12), self.native.peer
        self.assertEqual(self.far_dm(self.phone, far), [])
        arrived = self.now
        self.says("PING", advance=1)
        (mine,) = self.after_the_wait()
        self.assertEqual(self.now - arrived, self.FLOOD_LEAVES)
        self.assertTrue(mine.is_route_flood())
        self.assertEqual(self.flood_to_come(self.phone), (True, True))
        # The operator sets the minute five seconds after the flood left. The second flood's
        # time is the second in which the time for a receipt through twelve relays ends.
        wait = math.ceil(self.receipt_time(mine, 12))
        self.assertEqual(self.second_by_second(5), [])
        self.governor.config.dm_cooldown_seconds = 60
        self.assertEqual(self.second_by_second(wait - 1 - 5), [])
        self.assertEqual(self.refused(), {})
        # That second. The flood is not sent, and the visitor's reply goes out in it: inside
        # the minute, and not at its end.
        (theirs,) = self.after(1)
        self.assertLess(self.now - arrived, self.governor.config.dm_cooldown_seconds)
        self.assertTrue(theirs.is_route_direct())
        self.assertEqual(self.plain(theirs, self.visitor)[1], 0)
        self.assertEqual(self.refused(), {"user cooldown": 1})
        self.assertEqual((self.governor.standby, self.governor.deferred), (None, None))
        self.assertFalse(self.flood_to_come(self.phone)[0])
        self.resent(theirs, self.visitor)
        self.assertEqual(self.second_by_second(200), [])
        self.assertEqual((self.states(), self.states(self.visitor)), (["UNKNOWN_DELIVERY"], ["UNKNOWN_DELIVERY"] * 2))
        self.assertEqual([key for _, key in self.native.worker.floods], [peer, self.visitor_key])
        self.assertEqual(self.refused(), {"user cooldown": 1})

    def test_second_flood_still_goes_out_at_its_time_when_the_time_between_replies_is_over_by_then(self):
        # A quarter of a minute between two replies: less than the time a receipt through
        # twelve relays is given, so it is over when the second flood falls due. That flood
        # is kept, and goes out at its time as it does with no time between replies at all.
        self.governor.config.dm_cooldown_seconds = 15
        self.settle_wait(True)
        flood, stamp, text = self.far_ping(self.phone, self.relays(12))
        self.assertLess(self.governor.config.dm_cooldown_seconds, self.receipt_time(flood, 12))
        self.assertEqual(self.flood_to_come(self.phone), (True, True))
        self.flooded_again(flood, self.phone, 12)
        self.assertEqual(self.second_by_second(200), [])
        self.assertEqual(self.states(), ["UNKNOWN_DELIVERY", "UNKNOWN_DELIVERY"])
        self.assertEqual(self.refused(), {})
        self.assertEqual((len(self.native.worker.floods), self.worker_floods()), (2, 2))

    def test_with_a_minute_between_replies_an_attempt_later_than_the_second_floods_time_is_answered_and_one_before_that_is_a_repeat(self):
        from repeater.web.pilot_requests import MESSAGE_SECONDS, RETRY_PATIENCE
        # The station offers the second flood and is never told that this worker will not ask
        # for it. While it expects that flood, a later attempt of the message is the same
        # request: its reply is about to go out again. It expects the flood until three
        # seconds after it was due (RETRY_PATIENCE). It used to expect it for as long as the
        # offer stood, the request's 90 s, and a person far away who went on sending their
        # message got nothing but the one flood they had missed.
        self.governor.config.dm_cooldown_seconds = 60
        self.settle_wait(True)
        far, peer = self.relays(20), self.native.peer
        self.assertEqual(self.far_dm(self.phone, far), [])
        written = self.now      # the timestamp the handset gave its message, which every attempt carries
        (flood,) = self.after_the_wait()
        stamp, attempt, text = self.plain(flood, self.phone)
        self.assertEqual((flood.is_route_flood(), attempt), (True, 0))
        flooded, first = self.now, self.sub.bot_dm_grants.recovery
        # The second flood is due when the time for a receipt through twenty relays ends, and
        # the station expects it until RETRY_PATIENCE seconds after that. In seconds after
        # the message, as the attempts below are counted:
        expected_until = flooded - written + self.receipt_time(flood, 20) + RETRY_PATIENCE
        self.assertTrue(MESSAGE_SECONDS < 38 < expected_until)
        for attempt, second in ((1, 23), (2, 38)):
            self.assertLess(second, expected_until)
            self.assertEqual(self.second_by_second(written + second - self.now), [])
            # The attempt after 38 s is later than the half minute within which a repeated
            # message is the same request whatever has been sent (MESSAGE_SECONDS). It is the
            # same request still. Nothing is passed to the worker for either, and nothing is sent.
            self.assertEqual(self.retry("PING", written, attempt, far, self.phone), [])
            self.assertEqual(self.flood_to_come(self.phone), (False, True))
        # The next comes later than that half minute and later than the second flood was
        # expected. That the attempt before it would have put the flood off for its own
        # repeaters does not make the station expect it any longer. It takes this one for
        # a request of its own and passes it on.
        self.assertGreater(43, max(MESSAGE_SECONDS, expected_until))
        self.assertEqual(self.second_by_second(written + 43 - self.now), [])
        self.assertEqual(self.retry("PING", written, 3, far, self.phone, passed=True), [])
        # Like any newer message it withdraws what was left of the reply before it.
        self.assertEqual(self.flood_to_come(self.phone), (False, False))
        # Its reply waits for the minute since the first flood, and goes out as that ends.
        self.assertEqual(self.second_by_second(flooded + 60 - 1 - self.now), [])
        (answer,) = self.second_by_second(3)
        self.assertTrue(answer.is_route_flood())
        newer, attempt, words = self.plain(answer, self.phone)
        self.assertEqual((attempt, words), (0, text))
        self.assertGreater(newer, stamp)
        # The first reply's second flood was never asked for, and at the shipped minute the
        # newer reply has none either: one transmission for each of the two requests.
        self.assertEqual(self.second_by_second(200), [])
        self.assertIn(first.fallback, self.asked())
        self.assertNotIn(first.retry, self.asked())
        self.assertEqual(self.states(), ["UNKNOWN_DELIVERY", "UNKNOWN_DELIVERY"])
        self.assertEqual([key for _, key in self.native.worker.floods], [peer, peer])
        self.assertEqual(self.worker_floods(), 2)
        self.assertEqual(self.refused(), {})

    def test_second_flood_that_a_busy_transmitter_holds_back_past_its_time_still_goes_out_when_the_transmitter_is_free(self):
        from repeater.web.pilot_requests import RETRY_PATIENCE
        # The second flood stays on offer for as long as the request does. A worker that
        # cannot send it at its time, because other traffic holds the transmitter, goes on
        # asking for it and sends it when it can: here more than RETRY_PATIENCE seconds late,
        # which is how long the station expects a second flood after it was last asked for.
        self.settle_wait(True)
        far = self.relays(12)
        for handset in (self.phone, self.visitor):
            with self.subTest(visitor=handset is self.visitor):
                wires, rows = len(self.native.radio.wires), len(self.states(handset))
                flood, stamp, text = self.far_ping(handset, far)
                left, due = self.now, self.receipt_time(flood, 12)
                self.assertEqual(self.second_by_second(math.ceil(due) - 1), [])
                # The second flood is due in the next second. The transmitter is busy until
                # more than RETRY_PATIENCE seconds after that.
                free = self.busy_radio()
                self.assertEqual(self.second_by_second(11), [])
                self.assertGreater(self.now - left, due + RETRY_PATIENCE)
                self.assertEqual(self.flood_to_come(handset), (True, True))
                free()
                (again,) = self.second_by_second(2)
                self.assertTrue(again.is_route_flood())
                self.assertEqual(self.plain(again, handset), (stamp, 1, text))
                self.assertEqual(self.flood_to_come(handset), (False, False))
                self.assertEqual(self.second_by_second(200), [])
                self.assertEqual([packet.is_route_flood() for packet in self.texts(wires)], [True, True])
                self.assertEqual(self.states(handset)[rows:], ["UNKNOWN_DELIVERY", "UNKNOWN_DELIVERY"])

    def test_receipt_that_comes_after_its_time_withdraws_the_second_flood_and_is_not_counted_as_delivered(self):
        # Between the end of the wait and the second flood lies more than a moment whenever
        # something holds that flood back. The time between two replies no longer does: a
        # second flood that would have to wait for it is not kept at all (the tests above).
        # Here the handset sends its message again by flood just before the wait ends, and
        # the second flood gives the repeaters of that attempt their SETTLE_MIN seconds first.
        self.settle_wait(True)
        far = self.relays(12)
        self.assertEqual(self.far_dm(self.phone, far), [])
        written = self.now      # the timestamp the handset gave its message, which every attempt carries
        (flood,) = self.after_the_wait()
        stamp, attempt, text = self.plain(flood, self.phone)
        self.assertEqual((flood.is_route_flood(), attempt), (True, 0))
        # The attempt comes in the last full second of the time for twelve relays.
        self.assertEqual(self.second_by_second(math.ceil(self.receipt_time(flood, 12)) - 1), [])
        self.assertEqual(self.retry("PING", written, 1, far, self.phone), [])
        # Two seconds on, that time has ended with no receipt and the second flood is due.
        # It is still to come: the attempt's repeaters have SETTLE_MIN seconds, which is more.
        self.assertLess(2, SETTLE_MIN)
        self.assertEqual(self.second_by_second(2), [])
        self.assertEqual(self.states(), ["UNKNOWN_DELIVERY"])
        self.assertEqual(self.flood_to_come(self.phone), (True, True))
        # Now the receipt comes. The reply did arrive, so it is not flooded again. The record
        # stays as it is: nothing is called delivered after the fact.
        self.read_flood(flood, self.phone, text, far[::-1])
        self.assertEqual(self.flood_to_come(self.phone), (False, False))
        self.assertEqual(self.second_by_second(200), [])
        self.assertEqual(self.states(), ["UNKNOWN_DELIVERY"])
        status = self.responder.status()
        self.assertEqual((status["attempts_24h"], status["acknowledged_24h"]), (1, 0))
        self.assertEqual((len(self.native.worker.floods), self.worker_floods()), (1, 1))

    def test_visitors_receipt_that_comes_after_its_time_withdraws_the_second_flood_a_busy_radio_held_back(self):
        self.settle_wait(True)
        far = self.relays(12)
        flood, stamp, text = self.far_ping(self.visitor, far)
        self.assertEqual(self.second_by_second(math.ceil(self.receipt_time(flood, 12)) - 1), [])
        # Other traffic holds the transmitter when the second flood falls due. It is asked for
        # again every other second.
        lock = self.native.engine._tx_lock
        self.run_async(lock.acquire())
        self.assertEqual(self.second_by_second(3), [])
        self.assertEqual(self.states(self.visitor), ["UNKNOWN_DELIVERY"])
        self.assertEqual(self.flood_to_come(self.visitor), (True, True))

        async def free():
            lock.release()

        self.run_async(free())
        # The receipt comes before the next try, later than the time it was given.
        self.now += 1
        self.read_flood(flood, self.visitor, text, far[::-1])
        self.assertEqual(self.flood_to_come(self.visitor), (False, False))
        self.assertEqual(self.second_by_second(200), [])
        self.assertEqual(self.states(self.visitor), ["UNKNOWN_DELIVERY"])
        numbers = self.numbers()
        self.assertEqual((numbers["answered"], numbers["reply_floods"]), (1, 1))
        self.assertFalse({"acknowledged", "welcome_messages"} & set(numbers))
        self.assertEqual((len(self.native.worker.floods), self.worker_floods()), (1, 1))

    def test_receipt_that_arrives_just_as_the_second_flood_falls_due_stops_it(self):
        self.settle_wait(True)
        far = self.relays(12)
        for handset in (self.phone, self.visitor):
            with self.subTest(visitor=handset is self.visitor):
                floods = len(self.native.worker.floods)
                flood, stamp, text = self.far_ping(handset, far)
                self.assertEqual(self.second_by_second(math.ceil(self.receipt_time(flood, 12)) - 1), [])
                # The time for the receipt ends before the worker has its next turn, so at that
                # turn the second flood is due. The receipt has come by then, and receipts are
                # settled before anything is sent: late for the record, and in time to stop the flood.
                self.now += 2
                self.read_flood(flood, handset, text, far[::-1])
                self.assertEqual(self.flood_to_come(handset), (False, False))
                self.assertEqual(self.second_by_second(200), [])
                self.assertEqual(self.states(handset), ["UNKNOWN_DELIVERY"])
                self.assertEqual(len(self.native.worker.floods), floods + 1)

    def test_first_floods_receipt_that_comes_after_the_second_flood_went_out_changes_nothing(self):
        self.settle_wait(True)
        far = self.relays(12)
        for handset in (self.phone, self.visitor):
            with self.subTest(visitor=handset is self.visitor):
                floods = len(self.native.worker.floods)
                flood, stamp, text = self.far_ping(handset, far)
                again, _ = self.flooded_again(flood, handset, 12)
                self.assertEqual(self.second_by_second(3), [])
                # The first flood did arrive, by a slow way, and its receipt comes only now.
                # Late, so its record stays as it is, and no flood is left to withdraw.
                self.read_flood(flood, handset, text, far[::-1])
                self.assertEqual(self.states(handset), ["UNKNOWN_DELIVERY", "IN_FLIGHT"])
                self.assertEqual(self.second_by_second(5), [])
                # The second flood arrives as well, inside its own time. That receipt counts.
                self.read_flood(again, handset, text, far[::-1])
                self.assertEqual(self.states(handset), ["UNKNOWN_DELIVERY", "ACKNOWLEDGED"])
                self.assertEqual(self.second_by_second(200), [])
                self.assertEqual(len(self.native.worker.floods), floods + 2)
        # The reply that had to be sent twice starts no welcome, though it was read in the end.
        self.assertNotIn("welcome_messages", self.numbers())

    def test_visitors_second_flood_waits_behind_the_approved_handsets_reply_and_each_reply_still_goes_out_twice(self):
        from mesh_edge.visitors import WAIT_SECONDS
        # One reply is awaited at a time, and the approved handset's comes before a visitor's.
        # With no receipt for anything, a far reply holds that place for as long as its
        # receipt is given. The visitor's second flood goes out late for that, and once.
        self.settle_wait(True)
        far, peer = self.relays(12), self.native.peer
        self.assertEqual(self.far_dm(self.visitor, far), [])
        arrived = self.now
        (first,) = self.after_the_wait()
        stamp, attempt, text = self.plain(first, self.visitor)
        self.assertEqual((first.is_route_flood(), attempt), (True, 0))
        self.assertEqual(self.second_by_second(2), [])
        # The approved handset writes, from as far away.
        self.assertEqual(self.far_dm(self.phone, far, advance=0), [])
        # Everything up to the last moment at which the visitor's reply may still be sent again.
        sent = self.second_by_second(arrived + WAIT_SECONDS - self.now)
        self.assertTrue(all(packet.is_route_flood() for packet in sent))
        # By the first byte of the key each is addressed to: the approved handset's reply and
        # its second flood, and only then the visitor's second flood.
        self.assertNotEqual(peer[0], self.visitor_key[0])
        self.assertEqual([packet.payload[0] for packet in sent], [peer[0], peer[0], self.visitor_key[0]])
        mine, again, theirs = sent
        self.assertEqual([self.plain(mine, self.phone)[1], self.plain(again, self.phone)[1]], [0, 1])
        self.assertEqual(self.plain(theirs, self.visitor), (stamp, 1, text))
        self.assertEqual(self.second_by_second(200), [])
        self.assertEqual((self.states(), self.states(self.visitor)), (["UNKNOWN_DELIVERY"] * 2,) * 2)
        self.assertEqual([key for _, key in self.native.worker.floods], [self.visitor_key, peer, peer, self.visitor_key])
        self.assertEqual(self.worker_floods(), 4)

    def test_visitors_second_flood_is_not_sent_when_its_turn_comes_later_than_75_seconds_after_the_message(self):
        from mesh_edge.visitors import WAIT_SECONDS
        from repeater.web.pilot_requests import HOLD_SECONDS
        # Through thirty relays a receipt is given 45 s, the most there is. The approved
        # handset's reply takes that long, and its second flood the rest of the 70 s since
        # that handset's message (HOLD_SECONDS). A visitor's reply is not sent again later
        # than 75 s after their message arrived (WAIT_SECONDS).
        self.settle_wait(True)
        far, peer = self.relays(30), self.native.peer
        self.far_ping(self.visitor, far)
        self.assertEqual(self.second_by_second(2), [])
        # The approved handset's message comes two seconds after the visitor's reply left,
        # which was SETTLE_MIN seconds or more after the visitor's message came. The 70 s
        # since the one end later than the 75 s since the other.
        self.assertGreater(SETTLE_MIN + 2 + HOLD_SECONDS, WAIT_SECONDS)
        self.assertEqual(self.far_dm(self.phone, far, advance=0), [])
        sent = self.second_by_second(300)
        self.assertTrue(all(packet.is_route_flood() for packet in sent))
        # Both are the approved handset's: its reply and that reply's second flood.
        self.assertNotEqual(peer[0], self.visitor_key[0])
        self.assertEqual([packet.payload[0] for packet in sent], [peer[0], peer[0]])
        self.assertEqual([self.plain(packet, self.phone)[1] for packet in sent], [0, 1])
        self.assertEqual((self.states(), self.states(self.visitor)), (["UNKNOWN_DELIVERY"] * 2, ["UNKNOWN_DELIVERY"]))
        self.assertEqual([key for _, key in self.native.worker.floods], [self.visitor_key, peer, peer])
        self.assertFalse(self.flood_to_come(self.visitor)[0])

    def test_far_approved_handset_that_sends_no_receipts_keeps_a_visitor_waiting_until_70_seconds_after_its_message_and_no_longer(self):
        from mesh_edge.visitors import WAIT_SECONDS
        from repeater.web.pilot_requests import HOLD_SECONDS
        # Through thirty relays the receipt of a flood is given 45 s, the most there is
        # (FLOOD_WAIT_MAX_MS), and then the reply is flooded once more. By its distance the
        # second flood's receipt would have as long again, and until a wait ends the worker
        # sends nothing else: in all that time a visitor's reply runs out of its own
        # (WAIT_SECONDS). Nothing follows a second transmission, so its wait decides only
        # what is recorded. It ends 70 s after the message came (HOLD_SECONDS), which leaves
        # the visitor's reply its turn.
        self.settle_wait(True)
        far, peer = self.relays(30), self.native.peer
        self.assertEqual(self.far_dm(self.phone, far), [])
        arrived = self.now
        # A visitor near the station writes one second later.
        self.says("PING", advance=1)
        (flood,) = self.after_the_wait()
        self.assertEqual(self.now - arrived, self.FLOOD_LEAVES)
        self.assertEqual(self.receipt_time(flood, 30), FLOOD_WAIT_MAX_MS / 1000)
        self.flooded_again(flood, self.phone, 30)
        # The second flood is out before the HOLD_SECONDS end. They end before the visitor's
        # WAIT_SECONDS do, and the wait that the distance would give ends after both.
        self.assertTrue(self.now < arrived + HOLD_SECONDS < arrived + 1 + WAIT_SECONDS
                        < self.now + self.receipt_time(flood, 30))
        # The second flood's receipt is awaited for what is left of the HOLD_SECONDS. The
        # visitor is answered in the second in which they end.
        self.assertEqual(self.second_by_second(arrived + HOLD_SECONDS - 1 - self.now), [])
        self.assertEqual(self.states(), ["UNKNOWN_DELIVERY", "IN_FLIGHT"])
        (theirs,) = self.after(1)
        self.assertEqual(self.now - arrived, HOLD_SECONDS)
        self.assertEqual(self.states(), ["UNKNOWN_DELIVERY", "UNKNOWN_DELIVERY"])
        self.assertTrue(theirs.is_route_direct())
        attempt, words = self.plain(theirs, self.visitor)[1:]
        self.assertEqual(attempt, 0)
        self.assertIn("Pong. SNR", words)
        self.assertLess(self.now, arrived + 1 + WAIT_SECONDS)
        # No receipt comes for theirs. Its flood would be due ten seconds on, later than
        # 75 s after their message, so there is none (the test above this one).
        self.assertEqual(self.second_by_second(200), [])
        # Twice to the approved handset and no more, and once to the visitor.
        self.assertEqual((self.states(), self.states(self.visitor)), (["UNKNOWN_DELIVERY"] * 2, ["UNKNOWN_DELIVERY"]))
        self.assertEqual([key for _, key in self.native.worker.floods], [peer, peer])
        self.assertEqual(self.worker_floods(), 2)
        numbers = self.numbers()
        self.assertEqual(numbers["answered"], 1)
        self.assertNotIn("refused:expired before reply", numbers)

    def far_tour_and_a_visitor(self, phase, interval=20):
        """The test above with TOUR in place of PING, and with the service's own pass made as the
        service makes it (tick in mesh_edge/service.py): every INTERVAL seconds, by a timer that
        knows nothing of the message. Here it comes PHASE seconds after the message and then
        every INTERVAL seconds.

        What went out, as (seconds after the TOUR, to whom, how), and when and why the tour ended.
        """
        self.governor.mark_welcomed()
        self.settle_wait(True)
        self.assertEqual(self.far_dm(self.phone, self.relays(30), text="TOUR"), [])
        arrived = self.now
        # A visitor near the station writes one second later.
        self.says("PING", advance=1)
        sent, ended = [], None
        for _ in range(160):
            self.now += 1
            if (self.now - arrived) % interval == phase:
                self.session.drain_receipts()
                self.commands.prune()
                self.governor.prune()
                self.session._visitors(self.desk.prune)
            before = len(self.native.radio.wires)
            self.session.drain()
            for packet in self.texts(before):
                who = "visitor" if packet.get_payload()[0] == self.visitor_key[0] else "approved"
                sent.append((self.now - arrived, who, "flood" if packet.is_route_flood() else "direct"))
            tour = self.responder.status()["tour"]
            if ended is None and tour["started"] and not tour["active"]:
                ended = (self.now - arrived, tour["last_end"])
        return sent, ended

    def a_far_tour_keeps_a_visitor_waiting_no_longer_than_a_far_ping_does(self, phase):
        from mesh_edge.visitors import WAIT_SECONDS
        from repeater.web.pilot_requests import HOLD_SECONDS
        # A tour waits for the receipt of whichever transmission of its introduction arrives
        # (mesh_edge/tour.py), so it is still under way while the second flood waits, and a
        # visitor's reply steps aside for a tour. The second flood's wait ends HOLD_SECONDS
        # after the message. The session settles it then, the tour ends, and the visitor is
        # answered in the session's next turn. Left to the service's tick, the tour would end
        # up to one interval later, after the visitor's WAIT_SECONDS.
        self.assertNotEqual(self.phone._identity.get_public_key()[0], self.visitor_key[0])
        sent, ended = self.far_tour_and_a_visitor(phase)
        self.assertEqual(sent, [(self.FLOOD_LEAVES, "approved", "flood"), (50, "approved", "flood"),
                                (HOLD_SECONDS + 1, "visitor", "direct")])
        # The tour ends in the turn after its last wait was settled, and the visitor's reply
        # goes out in that same turn.
        self.assertEqual(ended, (HOLD_SECONDS + 1, "not acknowledged"))
        self.assertLess(HOLD_SECONDS + 1, 1 + WAIT_SECONDS)
        numbers = self.numbers()
        self.assertEqual(numbers["answered"], 1)
        self.assertNotIn("refused:expired before reply", numbers)
        # The introduction went out twice and no tour message followed it.
        tour = self.responder.status()["tour"]
        self.assertEqual((tour["started"], tour["completed"], tour["stopped"], tour["messages"]), (1, 0, 1, 0))

    def test_far_tour_that_gets_no_receipts_keeps_a_visitor_waiting_no_longer_when_the_tick_comes_early(self):
        self.a_far_tour_keeps_a_visitor_waiting_no_longer_than_a_far_ping_does(9)

    def test_far_tour_that_gets_no_receipts_keeps_a_visitor_waiting_no_longer_when_the_tick_comes_late(self):
        self.a_far_tour_keeps_a_visitor_waiting_no_longer_than_a_far_ping_does(17)

    def test_flood_after_a_directed_reply_over_a_saved_route_of_thirty_relays_is_awaited_until_70_seconds_after_the_message_as_well(self):
        from openhop_core.companion.timing import calc_direct_timeout_ms_for_hops
        from repeater.web.pilot_requests import HOLD_SECONDS
        # The other way a reply is sent twice. A DM that arrives as a directed packet is
        # answered by a directed packet over the saved route, however long that is, and the
        # packet has the firmware's own time for thirty hops. The flood that follows it
        # would have 45 s by distance, the most there is (FLOOD_WAIT_MAX_MS). It is a second
        # transmission as well, so it is awaited until 70 s after the message
        # (HOLD_SECONDS), and the visitor is answered then.
        route, peer = self.relays(30), self.native.peer
        self.native.bridge.contacts.update(Contact(
            public_key=peer, out_path_len=PathUtils.encode_path_len(2, len(route)), out_path=b"".join(route)))
        (direct,) = self.approved_ping()
        arrived = self.now
        self.assertTrue(direct.is_route_direct())
        self.assertEqual(direct.get_path_hashes(), route)
        stamp, attempt, text = self.plain(direct, self.phone)
        self.assertEqual(attempt, 0)
        # A visitor near the station writes one second later.
        self.says("PING", advance=1)
        on_air = self.native.engine.airtime_mgr.calculate_airtime(len(direct.write_to()))
        wait = math.ceil(max(ACK_WINDOW, calc_direct_timeout_ms_for_hops(on_air, len(route)) / 1000))
        # The firmware's time for thirty hops is longer than the worker's ten seconds
        # (ACK_WINDOW), and it ends before the HOLD_SECONDS do.
        self.assertTrue(ACK_WINDOW < wait < HOLD_SECONDS)
        self.assertEqual(self.second_by_second(arrived + wait - 1 - self.now), [])
        (fallback,) = self.after(1)
        self.assertTrue(fallback.is_route_flood())
        self.assertEqual(self.plain(fallback, self.phone), (stamp, 1, text))
        self.assertEqual(self.receipt_time(fallback, len(route)), FLOOD_WAIT_MAX_MS / 1000)
        # The flood is out before the HOLD_SECONDS end, and the wait that thirty relays would
        # give it ends after them. It is awaited for what is left of them, and no longer.
        self.assertTrue(self.now < arrived + HOLD_SECONDS < self.now + self.receipt_time(fallback, len(route)))
        self.assertEqual(self.second_by_second(arrived + HOLD_SECONDS - 1 - self.now), [])
        self.assertEqual(self.states(), ["UNKNOWN_DELIVERY", "IN_FLIGHT"])
        (theirs,) = self.after(1)
        self.assertEqual(self.now - arrived, HOLD_SECONDS)
        self.assertEqual(self.states(), ["UNKNOWN_DELIVERY", "UNKNOWN_DELIVERY"])
        self.assertTrue(theirs.is_route_direct())
        self.assertEqual(self.plain(theirs, self.visitor)[1], 0)
        self.assertEqual(self.second_by_second(200), [])
        # A directed packet and one flood to the approved handset, and once to the visitor.
        self.assertEqual((self.states(), self.states(self.visitor)), (["UNKNOWN_DELIVERY"] * 2, ["UNKNOWN_DELIVERY"]))
        self.assertEqual([key for _, key in self.native.worker.floods], [peer])
        self.assertNotIn("refused:expired before reply", self.numbers())

    def test_persons_next_message_sent_while_the_second_floods_receipt_is_awaited_is_answered_70_seconds_after_their_first(self):
        from repeater.web.pilot_requests import HOLD_SECONDS
        # The same wait from the person's own side. They are thirty relays away and no receipt
        # of theirs gets back. Two seconds after the second flood they write again. That
        # reply waits for the receipt of the flood before it, like every reply: until 70 s
        # after the first message (HOLD_SECONDS), and not for the 45 s that thirty relays
        # would give the second flood, which end later than that.
        self.settle_wait(True)
        # Four transmissions to one visitor. The visitors' own limit is not what this is about.
        self.governor.config.visitor_limits = {"per_10m": 6}
        far = self.relays(30)
        for handset in (self.phone, self.visitor):
            with self.subTest(visitor=handset is self.visitor):
                # Ten minutes on, so that nothing sent before counts against these messages.
                self.now += 600
                key = handset._identity.get_public_key()
                wires, rows = len(self.native.radio.wires), len(self.states(handset))
                self.assertEqual(self.far_dm(handset, far), [])
                arrived = self.now
                (flood,) = self.after_the_wait()
                self.assertEqual(self.now - arrived, self.FLOOD_LEAVES)
                stamp = self.plain(flood, handset)[0]
                self.flooded_again(flood, handset, 30)
                # The person writes again two seconds on: before the HOLD_SECONDS end, which
                # is before the wait ends that thirty relays would give the second flood.
                self.assertTrue(self.now + 2 < arrived + HOLD_SECONDS < self.now + self.receipt_time(flood, 30))
                self.assertEqual(self.second_by_second(2), [])
                self.assertEqual(self.far_dm(handset, far, advance=0), [])
                wrote_again = self.now
                self.assertEqual(self.second_by_second(arrived + HOLD_SECONDS - 1 - self.now), [])
                self.assertEqual(self.states(handset)[rows:], ["UNKNOWN_DELIVERY", "IN_FLIGHT"])
                # The wait ends, and the newer reply is flooded in the second after: the
                # station is asked for it under the reply's own name first and then for its flood.
                (answer,) = self.second_by_second(2)
                self.assertEqual(self.now - arrived, HOLD_SECONDS + 1)
                self.assertTrue(answer.is_route_flood())
                newer, attempt = self.plain(answer, handset)[:2]
                self.assertEqual(attempt, 0)
                self.assertGreater(newer, stamp)
                # It is a first transmission again, with the time for thirty relays for its
                # receipt and its own second flood after that. That one's receipt would have
                # until HOLD_SECONDS after the second message, which is fewer seconds than
                # the firmware's own wait: ten seconds in the worker (ACK_WINDOW). No wait
                # is shorter than that.
                self.flooded_again(answer, handset, 30)
                self.assertLess(wrote_again + HOLD_SECONDS - self.now, ACK_WINDOW)
                self.assertEqual(self.second_by_second(ACK_WINDOW - 1), [])
                self.assertEqual(self.states(handset)[rows:], ["UNKNOWN_DELIVERY"] * 3 + ["IN_FLIGHT"])
                self.assertEqual(self.after(1), [])
                self.assertEqual(self.states(handset)[rows:], ["UNKNOWN_DELIVERY"] * 4)
                # Two messages, each answered twice and no more.
                self.assertEqual(self.second_by_second(200), [])
                self.assertEqual([packet.is_route_flood() for packet in self.texts(wires)], [True] * 4)
                self.assertEqual([self.plain(packet, handset)[1] for packet in self.texts(wires)], [0, 1, 0, 1])
                self.assertEqual([peer for _, peer in self.native.worker.floods[-4:]], [key] * 4)
                self.assertEqual(self.worker_floods(), 4)
                self.assertEqual(self.states(handset)[rows:], ["UNKNOWN_DELIVERY"] * 4)

    def test_second_floods_receipt_counts_until_70_seconds_after_the_message_and_is_late_after_that(self):
        from repeater.web.pilot_requests import HOLD_SECONDS
        # What the 70 s cost (HOLD_SECONDS). From about ten relays on, a second transmission
        # that goes out late is awaited for less time than its distance asks for, and its
        # receipt is late more often. Through thirty relays the second flood had 45 s of its
        # own; now it has what is left of the 70 s. A late receipt changes no record, as ever.
        self.settle_wait(True)
        far = self.relays(30)
        for handset in (self.phone, self.visitor):
            # A second before the HOLD_SECONDS end, and a second after.
            for second, counted in ((HOLD_SECONDS - 1, True), (HOLD_SECONDS + 1, False)):
                with self.subTest(visitor=handset is self.visitor, second=second):
                    # Ten minutes on, so that nothing sent before counts against this message.
                    self.now += 600
                    rows = len(self.states(handset))
                    self.assertEqual(self.far_dm(handset, far), [])
                    arrived = self.now
                    (flood,) = self.after_the_wait()
                    self.assertEqual(self.now - arrived, self.FLOOD_LEAVES)
                    again, text = self.flooded_again(flood, handset, 30)
                    # Either receipt comes inside the time that thirty relays would give the
                    # second flood: the HOLD_SECONDS alone decide whether it counts.
                    self.assertTrue(self.now < arrived + second < self.now + self.receipt_time(again, 30))
                    self.assertEqual(self.second_by_second(arrived + second - self.now), [])
                    # The second flood did arrive, and this is its receipt.
                    self.read_flood(again, handset, text, far[::-1])
                    self.assertEqual(self.states(handset)[rows:],
                                     ["UNKNOWN_DELIVERY", "ACKNOWLEDGED" if counted else "UNKNOWN_DELIVERY"])
                    self.assertEqual(self.second_by_second(200), [])
        # A reply that had to be sent twice starts no welcome, read or not.
        self.assertNotIn("welcome_messages", self.numbers())

    def test_second_flood_answering_a_far_multi_is_awaited_until_70_seconds_after_the_multi_arrived_and_not_after_it_was_opened(self):
        from mesh_edge.visitors import WAIT_SECONDS
        from repeater.web.pilot_requests import HOLD_SECONDS
        # The station collects the copies of a MULTI for six seconds before it opens the
        # reply opportunity, so that opportunity is six seconds younger than the message.
        # The 70 s after which a second transmission is no longer awaited count from the
        # moment the message arrived, as the worker's 75 s for it do. (They were counted
        # from the opening and ended 76 s after the message: too late for a reply to a
        # visitor who wrote when the MULTI came.)
        self.settle_wait(True)
        far, peer = self.relays(30), self.native.peer
        collected = self.far_multi(far)
        arrived = self.now
        # A visitor near the station writes in the same second, and is answered in the
        # next: the worker knows of no other message yet. No receipt comes for that
        # reply, and its one flood is due ten seconds on.
        self.says("PING", advance=0)
        (theirs,) = self.after(1)
        self.assertTrue(theirs.is_route_direct())
        stamp, attempt, words = self.plain(theirs, self.visitor)
        self.assertEqual(attempt, 0)
        collecting = 6      # the seconds for which the station collects a MULTI's copies (bot_events.py)
        self.assertEqual(self.second_by_second(arrived + collecting - self.now), [])
        # The six seconds are over, and the repeaters have long finished with the MULTI:
        # its reply is flooded at once. Thirty relays give the receipt 45 s, the most
        # (FLOOD_WAIT_MAX_MS).
        (flood,) = collected()
        self.assertEqual((flood.is_route_flood(), self.plain(flood, self.phone)[1]), (True, 0))
        self.assertEqual(self.receipt_time(flood, 30), FLOOD_WAIT_MAX_MS / 1000)
        self.flooded_again(flood, self.phone, 30)
        # The second flood is out before the HOLD_SECONDS since the message arrived end, and
        # the wait that thirty relays would give it ends after them. Its receipt is awaited
        # for what is left of them. The visitor's flood has its turn in the second they end.
        self.assertTrue(self.now < arrived + HOLD_SECONDS < self.now + self.receipt_time(flood, 30))
        self.assertEqual(self.second_by_second(arrived + HOLD_SECONDS - 1 - self.now), [])
        self.assertEqual(self.states(), ["UNKNOWN_DELIVERY", "IN_FLIGHT"])
        (fallback,) = self.after(1)
        self.assertEqual(self.now - arrived, HOLD_SECONDS)
        self.assertEqual(self.states(), ["UNKNOWN_DELIVERY", "UNKNOWN_DELIVERY"])
        self.assertTrue(fallback.is_route_flood())
        self.assertEqual(self.plain(fallback, self.visitor), (stamp, 1, words))
        # That is before a reply to that visitor is given up (WAIT_SECONDS). Counted from
        # the opening, the wait would have ended after it.
        self.assertTrue(self.now - arrived < WAIT_SECONDS < self.now - arrived + collecting)
        self.assertEqual(self.second_by_second(200), [])
        # Twice to the approved handset and twice to the visitor, and no more.
        self.assertEqual((self.states(), self.states(self.visitor)), (["UNKNOWN_DELIVERY"] * 2,) * 2)
        self.assertEqual([key for _, key in self.native.worker.floods], [peer, peer, self.visitor_key])
        self.assertEqual(self.worker_floods(), 3)

    def test_the_stop_switch_ends_a_second_flood_that_is_still_to_come_and_arming_again_does_not_revive_it(self):
        self.settle_wait(True)
        far = self.relays(12)
        for handset in (self.phone, self.visitor):
            with self.subTest(visitor=handset is self.visitor):
                floods = len(self.native.worker.floods)
                flood, stamp, text = self.far_ping(handset, far)
                self.assertEqual(self.second_by_second(3), [])
                self.assertEqual(self.flood_to_come(handset), (True, True))
                self.governor.kill()
                self.assertEqual(self.second_by_second(5), [])
                # Armed again well before the time for a receipt is over. The second flood
                # belonged to what the stop switch ended, and it stays unsent.
                self.assertLess(3 + 5, self.receipt_time(flood, 12))
                self.responder.arm()
                self.assertEqual(self.second_by_second(200), [])
                self.assertFalse(self.flood_to_come(handset)[0])
                self.assertEqual(self.states(handset), ["UNKNOWN_DELIVERY"])
                self.assertEqual(len(self.native.worker.floods), floods + 1)

    def test_native_receipt_withdraws_the_second_flood_even_when_the_worker_misses_it(self):
        self.settle_wait(True)
        far = self.relays(12)
        for handset in (self.phone, self.visitor):
            with self.subTest(visitor=handset is self.visitor):
                floods = len(self.native.worker.floods)
                flood, stamp, text = self.far_ping(handset, far)
                # The radio's receipt comes after 12 s, inside the time for twelve relays.
                self.assertLess(12, self.receipt_time(flood, 12))
                self.assertEqual(self.second_by_second(12), [])
                flood.set_path(b"".join(far[::-1]), PathUtils.encode_path_len(2, len(far)))
                self.assertEqual(self.read_flooded_reply(handset, flood), text)
                # Drop it before the worker sees it.
                self.assertEqual(self.frame()["type"], "visitor_ack" if handset is self.visitor else "ack")
                # The worker still holds its second flood and asks for it when the time is up.
                # The station has seen the receipt and gives it nothing to send.
                self.assertEqual(self.flood_to_come(handset), (True, False))
                self.assertEqual(self.second_by_second(200), [])
                self.assertEqual(self.states(handset), ["UNKNOWN_DELIVERY"])
                self.assertEqual(len(self.native.worker.floods), floods + 1)

    def test_retries_of_a_message_whose_reply_was_flooded_open_nothing_new_and_its_second_flood_waits_for_their_repeaters(self):
        from repeater.web.pilot_requests import MESSAGE_SECONDS
        self.settle_wait(True)
        far = self.relays(20)
        for handset in (self.phone, self.visitor):
            with self.subTest(visitor=handset is self.visitor):
                floods = len(self.native.worker.floods)
                self.assertEqual(self.far_dm(handset, far), [])
                written = self.now      # the timestamp the handset gave its message, which every attempt carries
                (flood,) = self.after_the_wait()
                stamp, attempt, text = self.plain(flood, handset)
                self.assertEqual((flood.is_route_flood(), attempt), (True, 0))
                # Twenty relays. The handset sees no reply while the receipt has its time, and
                # sends its message again by flood, three times. The last time is later than
                # the half minute within which a repeated message is the same request whatever
                # has been sent (MESSAGE_SECONDS). It is still the same request, because a
                # flood of its reply is still to come: the second flood falls due after that
                # attempt, and before the attempt's repeaters have had their SETTLE_MIN seconds.
                due = self.now - written + self.receipt_time(flood, 20)     # seconds after the message
                self.assertTrue(MESSAGE_SECONDS < 35 < due < 35 + SETTLE_MIN)
                for attempt, second in ((1, 12), (2, 23), (3, 35)):
                    self.assertEqual(self.second_by_second(written + second - self.now), [])
                    # Nothing is passed to the worker for it, and nothing is sent for it.
                    self.assertEqual(self.retry("PING", written, attempt, far, handset), [])
                    self.assertEqual(self.flood_to_come(handset), (True, True))
                # The second flood gives the repeaters of the last attempt their SETTLE_MIN
                # seconds first, as the reply gave the first attempt's.
                self.assertEqual(self.second_by_second(written + 35 + SETTLE_MIN - 1 - self.now), [])
                (again,) = self.second_by_second(3)
                self.assertTrue(again.is_route_flood())
                self.assertEqual(self.plain(again, handset), (stamp, 1, text))
                # One reply and its second flood, and no more.
                self.assertEqual(self.flood_to_come(handset), (False, False))
                self.assertEqual(self.second_by_second(200), [])
                self.assertEqual(len(self.native.worker.floods), floods + 2)
                self.assertEqual(self.states(handset), ["UNKNOWN_DELIVERY", "UNKNOWN_DELIVERY"])
        self.assertEqual(self.own_replies(), (2, 1))
        numbers = self.numbers()
        self.assertEqual((numbers["answered"], numbers["reply_floods"]), (2, 2))
        self.assertNotIn("refused:superseded by a newer message", numbers)

    def test_far_handset_that_keeps_sending_its_message_is_answered_twice_and_no_more_and_the_visitor_behind_it_is_answered_in_time(self):
        from mesh_edge.visitors import WAIT_SECONDS
        from repeater.web.pilot_requests import MESSAGE_SECONDS
        # A handset that hears no ACK sends its message again, about 23, 35 and 46 s after
        # the first time. Here no receipt gets back from twelve relays away, and no time
        # lies between two replies, as at the station where the waits were measured. The
        # reply is flooded, and flooded once more, and each time its receipt is given the
        # time for twelve relays. Every later attempt arrives inside one of those waits,
        # while a transmission of the reply still waits for its receipt: it is the same
        # request. After the second flood it is that in any case, wait or none: a far reply
        # that has gone out twice is finished (the test below this one).
        # (The attempt after 35 s used to be a request of its own, being later than the
        # half minute with no flood still to come. It was answered with two more floods as
        # soon as the wait ended. The one place in which a reply is awaited was taken
        # without a break for longer than a visitor's reply is kept, and the visitor's was
        # dropped unsent.)
        self.settle_wait(True)
        far, peer = self.relays(12), self.native.peer
        self.assertEqual(self.far_dm(self.phone, far), [])
        written = self.now      # the timestamp the handset gave its message, which every attempt carries
        # A visitor near the station writes one second later.
        self.says("PING", advance=1)
        (flood,) = self.after_the_wait()
        stamp, attempt, text = self.plain(flood, self.phone)
        self.assertEqual((flood.is_route_flood(), attempt), (True, 0))
        # The receipt has the time for twelve relays. The second attempt comes before that
        # ends. The second flood falls due while that attempt's repeaters have their
        # SETTLE_MIN seconds, and goes out when they have had them.
        due = self.now - written + self.receipt_time(flood, 12)     # seconds after the message
        self.assertTrue(23 < due < 23 + SETTLE_MIN)
        self.assertEqual(self.second_by_second(written + 23 - self.now), [])
        self.assertEqual(self.retry("PING", written, 1, far, self.phone), [])
        (again,) = self.after_the_wait()
        self.assertEqual(self.now - written, 23 + SETTLE_MIN)
        self.assertTrue(again.is_route_flood())
        self.assertEqual(self.plain(again, self.phone), (stamp, 1, text))
        # The second flood's receipt has the time for twelve relays as well. Both attempts
        # that are still to come arrive before that ends, later than the half minute within
        # which a repeated message is the same request whatever has been sent
        # (MESSAGE_SECONDS), and with no flood still to come.
        waited_until = self.now - written + self.receipt_time(again, 12)     # seconds after the message
        for number, second in ((2, 35), (3, 46)):
            self.assertTrue(MESSAGE_SECONDS < second < waited_until)
            self.assertEqual(self.second_by_second(written + second - self.now), [])
            self.assertEqual(self.flood_to_come(self.phone), (False, False))
            # Nothing is passed to the worker for it, and nothing is sent for it.
            self.assertEqual(self.retry("PING", written, number, far, self.phone), [])
            self.assertEqual(self.states(), ["UNKNOWN_DELIVERY", "IN_FLIGHT"])
        # The wait ends, and in that second the visitor is answered: well inside the 75 s
        # for which a reply to them is kept (WAIT_SECONDS).
        self.assertEqual(self.second_by_second(written + math.ceil(waited_until) - 1 - self.now), [])
        (theirs,) = self.after(1)
        self.assertEqual(self.now - written, math.ceil(waited_until))
        self.assertLess(self.now, written + 1 + WAIT_SECONDS)
        self.assertEqual(self.states(), ["UNKNOWN_DELIVERY", "UNKNOWN_DELIVERY"])
        # No receipt for theirs either, and its one flood follows after the ten seconds of
        # a short route.
        _, words = self.resent(theirs, self.visitor)
        self.assertIn("Pong. SNR", words)
        self.assertEqual(self.second_by_second(200), [])
        # One message, one reply, sent twice: two transmissions to the approved handset
        # for its four attempts, and two to the visitor.
        self.assertEqual((self.states(), self.states(self.visitor)), (["UNKNOWN_DELIVERY"] * 2,) * 2)
        self.assertEqual([key for _, key in self.native.worker.floods], [peer, peer, self.visitor_key])
        self.assertEqual(self.worker_floods(), 3)
        self.assertEqual(self.refused(), {})
        # The visitors' numbers: two transmissions, one of them a flood, and nothing dropped.
        numbers = self.numbers()
        self.assertEqual((numbers["answered"], numbers["reply_floods"]), (2, 1))
        self.assertNotIn("refused:expired before reply", numbers)

    def test_far_handset_still_sending_its_message_when_the_reply_has_arrived_or_gone_out_twice_is_not_answered_again(self):
        from repeater.web.pilot_requests import MESSAGE_SECONDS, RETRY_PATIENCE
        # A handset that hears no ACK for its message sends it again about 23, 35 and 46 s
        # after the first time, whether or not the reply has arrived: no reply supplies that
        # ACK. A reply to a far radio that has its receipt, or has gone out twice, is finished.
        # What the handset still sends of the message is the same request for as long as the
        # opportunity lasts, and no flood is spent on it.
        # (Such an attempt used to be a request of its own as soon as no receipt was waited
        # for, and was answered with two more floods. Six floods are all that one radio gets
        # in ten minutes, and they went on a single message.)
        self.settle_wait(True)
        far, peer = self.relays(8), self.native.peer
        # Which transmission of the reply gets a receipt, if any does.
        for receipt in (None, "the first flood's", "the second flood's"):
            with self.subTest(receipt=receipt):
                # Ten minutes on, so that nothing sent before counts against this message.
                self.now += 600
                wires, rows = len(self.native.radio.wires), len(self.states())
                self.assertEqual(self.far_dm(self.phone, far), [])
                written = self.now      # the timestamp the handset gave its message, which every attempt carries
                (flood,) = self.after_the_wait()
                stamp, _, text = self.plain(flood, self.phone)
                if receipt == "the first flood's":
                    self.assertEqual(self.second_by_second(8), [])
                    self.read_flood(flood, self.phone, text, far[::-1])
                    closed = ["ACKNOWLEDGED"]
                else:
                    again, _ = self.flooded_again(flood, self.phone, 8)
                    closed = ["UNKNOWN_DELIVERY", "UNKNOWN_DELIVERY"]
                    # With no receipt for it, the station goes on waiting for the second
                    # flood's until RETRY_PATIENCE seconds after its time is over. The last of
                    # the handset's attempts comes later than that, by more than the packet's
                    # time on air.
                    self.assertLess(self.now - written + self.receipt_time(again, 8) + RETRY_PATIENCE + 1, 46)
                    if receipt:
                        self.assertEqual(self.second_by_second(3), [])
                        self.read_flood(again, self.phone, text, far[::-1])
                        closed = ["UNKNOWN_DELIVERY", "ACKNOWLEDGED"]
                self.assertLess(self.now, written + 23)
                for number, second in enumerate((23, 35, 46), 1):
                    self.assertEqual(self.second_by_second(written + second - self.now), [])
                    self.assertEqual(self.flood_to_come(self.phone), (False, False))
                    # Nothing is passed to the worker for it, and nothing is sent for it.
                    self.assertEqual(self.retry("PING", written, number, far, self.phone), [])
                # The last two came later than the half minute within which a repeated message
                # is the same request whatever has been sent (MESSAGE_SECONDS), and the last
                # one with no receipt waited for any more in any of the three cases.
                self.assertGreater(35, MESSAGE_SECONDS)
                self.assertEqual(self.second_by_second(60), [])
                # One message, one reply: the transmissions it had before the attempts, and no more.
                sent = self.texts(wires)
                self.assertEqual([(packet.is_route_flood(), self.plain(packet, self.phone)[:2]) for packet in sent],
                                 [(True, (stamp, attempt)) for attempt in range(len(closed))])
                self.assertEqual(self.states()[rows:], closed)
                self.assertEqual([key for _, key in self.native.worker.floods[-len(closed):]], [peer] * len(closed))
                self.assertEqual(self.worker_floods(), len(closed))

    def test_three_far_replies_with_no_receipt_use_up_a_radios_six_floods_and_the_next_is_answered_directed(self):
        self.settle_wait(True)
        peer = self.native.peer
        # Six relays are far, and a receipt is given more time the more relays there are:
        # more through twelve than through six, and through thirty the most that is ever
        # given (FLOOD_WAIT_MAX_MS). Each reply is flooded again when its own time is up.
        given = {}
        for count in (6, 12, 30):
            with self.subTest(relays=count):
                flood, stamp, text = self.far_ping(self.phone, self.relays(count))
                given[count] = self.receipt_time(flood, count)
                self.flooded_again(flood, self.phone, count)
                self.assertEqual(self.second_by_second(60), [])
        self.assertTrue(given[6] < given[12] < given[30] == FLOOD_WAIT_MAX_MS / 1000, given)
        # Every one of the six was counted, at the station against this radio and by the worker.
        self.assertEqual([key for _, key in self.native.worker.floods], [peer] * FLOODS_PER_PEER)
        self.assertEqual(self.worker_floods(), FLOODS_PER_PEER)
        self.assertFalse(self.native.worker.flood_room(peer))
        # With them used up the next far DM is still answered, as before: by a directed packet
        # back through its twelve relays. No flood follows that one either.
        far = self.relays(12)
        self.assertEqual(self.far_dm(self.phone, far), [])
        (direct,) = self.after_the_wait()
        self.assertTrue(direct.is_route_direct())
        self.assertEqual(direct.get_path_hashes(), far[::-1])
        self.assertEqual(self.plain(direct, self.phone)[1:], (0, "Pong, 12 repeaters. Last hop SNR -3.5 dB."))
        self.assertEqual(self.second_by_second(200), [])
        # Seven transmissions in all: the six floods and that directed packet.
        self.assertEqual(self.states(), ["UNKNOWN_DELIVERY"] * (FLOODS_PER_PEER + 1))
        self.assertEqual(len(self.native.worker.floods), FLOODS_PER_PEER)

    def test_route_of_six_relays_that_the_radio_taught_after_its_dm_is_too_long_for_a_directed_reply_as_well(self):
        # The DM itself came through two relays. Before the reply leaves, the radio's own PATH
        # teaches the station a route, which a reply follows in place of the DM's relays.
        self.settle_wait(True)
        for count, handset in ((5, self.phone), (5, self.visitor), (6, self.phone), (6, self.visitor)):
            with self.subTest(relays=count, visitor=handset is self.visitor):
                # Ten minutes on, so that nothing sent before counts against this message.
                self.now += 600
                key, taught = handset._identity.get_public_key(), self.relays(count)[::-1]
                self.native.bridge.contacts.update(Contact(public_key=key, out_path_len=0, out_path=b""))
                self.assertEqual(self.far_dm(handset, self.relays(2)), [])
                self.native.bridge.contacts.update(Contact(
                    public_key=key, out_path_len=PathUtils.encode_path_len(2, count), out_path=b"".join(taught)))
                (reply,) = self.after_the_wait()
                self.assertEqual(self.plain(reply, handset)[1], 0)
                if count == 5:
                    # Five relays: a directed packet along the taught route, and then its one flood.
                    self.assertTrue(reply.is_route_direct())
                    self.assertEqual(reply.get_path_hashes(), taught)
                    self.resent(reply, handset)
                else:
                    # Six: flooded in place of the directed packet, and once more when the time
                    # for a receipt through six relays is up.
                    self.assertTrue(reply.is_route_flood())
                    self.assertGreater(self.receipt_time(reply, 6), ACK_WINDOW)
                    self.flooded_again(reply, handset, 6)
                self.assertEqual(self.second_by_second(200), [])

    def test_flood_after_a_directed_reply_over_a_saved_route_of_eight_relays_is_given_the_time_for_eight_relays_too(self):
        from openhop_core.companion.timing import calc_direct_timeout_ms_for_hops
        # A DM that arrives as a directed packet is answered by a directed packet whatever the
        # distance: how far it came is not known when it arrives. The one flood that follows a
        # directed reply waits for its receipt by the relays of the saved route.
        route = self.relays(8)
        for handset in (self.phone, self.visitor):
            with self.subTest(visitor=handset is self.visitor):
                floods = len(self.native.worker.floods)
                self.native.bridge.contacts.update(Contact(
                    public_key=handset._identity.get_public_key(),
                    out_path_len=PathUtils.encode_path_len(2, len(route)), out_path=b"".join(route)))
                if handset is self.visitor:
                    self.says("PING")
                    (direct,) = self.after(2)
                else:
                    (direct,) = self.approved_ping()
                self.assertTrue(direct.is_route_direct())
                self.assertEqual(direct.get_path_hashes(), route)
                stamp, attempt, text = self.plain(direct, handset)
                self.assertEqual(attempt, 0)
                # The directed packet has the firmware's own time for eight hops, as before.
                on_air = self.native.engine.airtime_mgr.calculate_airtime(len(direct.write_to()))
                wait = math.ceil(max(ACK_WINDOW, calc_direct_timeout_ms_for_hops(on_air, len(route)) / 1000))
                self.assertEqual(self.second_by_second(wait - 1), [])
                (fallback,) = self.after(1)
                self.assertTrue(fallback.is_route_flood())
                self.assertEqual(self.plain(fallback, handset), (stamp, 1, text))
                # The flood's receipt comes after 14 s: inside the time for eight relays, and
                # later than the ten seconds it once had (ACK_WINDOW).
                self.assertTrue(ACK_WINDOW < 14 < self.receipt_time(fallback, len(route)))
                self.assertEqual(self.second_by_second(14), [])
                self.assertEqual(self.states(handset), ["UNKNOWN_DELIVERY", "IN_FLIGHT"])
                self.read_flood(fallback, handset, text, route)
                self.assertEqual(self.states(handset), ["UNKNOWN_DELIVERY", "ACKNOWLEDGED"])
                # A flood that followed a directed reply is the second transmission. Nothing follows it.
                self.assertEqual(self.second_by_second(200), [])
                self.assertEqual(len(self.native.worker.floods), floods + 1)

    def test_reply_to_a_handset_heard_with_no_relay_between_is_one_flood_awaited_ten_seconds_though_a_route_of_eight_relays_is_saved(self):
        # A handset back from a trip. The station still holds the route of eight relays that
        # it saved while the handset was away. The handset floods its DM, as a radio does
        # whose own route has stopped working, and the station hears it with no relay
        # between. How far away a radio is that flooded its message, the copies of that
        # message show: a route saved before it is as old as the one the radio gave up.
        # (Counted by the greater of the two, this handset was a far radio: its receipt was
        # given the time for eight relays, and its reply was flooded a second time.)
        self.settle_wait(True)
        peer, old = self.native.peer, self.relays(8)
        saved = PathUtils.encode_path_len(2, len(old)), b"".join(old)
        self.native.bridge.contacts.update(Contact(public_key=peer, out_path_len=saved[0], out_path=saved[1]))
        self.assertEqual(self.far_dm(self.phone, []), [])
        # The saved route is not followed either: the reply is flooded, as the DM came.
        (flood,) = self.after_the_wait()
        self.assertTrue(flood.is_route_flood())
        self.assertIn("Pong, direct.", self.plain(flood, self.phone)[2])
        # Not a far radio: neither side holds a second flood for it.
        self.assertEqual(self.flood_to_come(self.phone), (False, False))
        # Eight relays would give its receipt more time. It has the ten seconds of a flood
        # whose DM showed no relay.
        self.assertGreater(self.receipt_time(flood, len(old)), ACK_WINDOW + 1)
        self.assertEqual(self.second_by_second(ACK_WINDOW - 1), [])
        self.assertEqual(self.states(), ["IN_FLIGHT"])
        self.assertEqual(self.after(1), [])
        self.assertEqual(self.states(), ["UNKNOWN_DELIVERY"])
        self.assertEqual(self.second_by_second(80), [])
        self.assertEqual([key for _, key in self.native.worker.floods], [peer])
        self.assertEqual(self.worker_floods(), 1)
        # The contact still holds the old route: no receipt came that could have replaced it.
        contact = self.native.bridge.contacts.get_by_key(peer)
        self.assertEqual((contact.out_path_len, bytes(contact.out_path)), saved)

    def test_reply_flooded_because_the_directed_reply_before_it_got_no_receipt_is_flooded_once_as_it_was_before(self):
        # Three relays are not far, so the first message is answered by a directed packet. No
        # receipt comes for it, and the person writes again within the minute
        # (ESCALATE_SECONDS): that reply is flooded in place of a directed packet. It is a
        # first transmission like the flood to a far radio, but to a near one. A flood
        # reaches a near radio about as well as anything will, and one more would be airtime
        # for little: it goes out once, as it did before far radios were answered twice.
        self.settle_wait(True)
        near = self.relays(3)
        for handset in (self.phone, self.visitor):
            with self.subTest(visitor=handset is self.visitor):
                floods = len(self.native.worker.floods)
                self.assertEqual(self.far_dm(handset, near), [])
                (direct,) = self.after_the_wait()
                self.assertTrue(direct.is_route_direct())
                self.assertEqual(direct.get_path_hashes(), near[::-1])
                first = self.plain(direct, handset)[0]
                self.assertEqual(self.second_by_second(5), [])
                # The newer message withdraws the flood that was to follow the directed reply.
                self.assertEqual(self.far_dm(handset, near, advance=1), [])
                (flood,) = self.after_the_wait()
                self.assertTrue(flood.is_route_flood())
                self.assertGreater(self.plain(flood, handset)[0], first)
                # Neither the worker nor the station holds a flood to follow it.
                self.assertEqual(self.flood_to_come(handset), (False, False))
                self.assertEqual(self.second_by_second(80), [])
                # Two transmissions for the two messages: a directed packet and a flood.
                self.assertEqual(len(self.native.worker.floods), floods + 1)
                self.assertEqual(self.states(handset), ["UNKNOWN_DELIVERY"] * 2)

    def test_repath_flooded_through_twelve_relays_is_given_the_time_for_twelve_relays_and_is_never_flooded_again(self):
        from mesh_edge.linktest_live import REPATH_REPLY
        # REPATH is answered by a flood whatever the distance, at once: the handset's PATH
        # return to it is what teaches the station a route. That flood stands in for no
        # directed packet, so nothing follows it. Its receipt has the twelve relays to cross.
        self.settle_wait(True)
        far = self.relays(12)
        (flood,) = self.far_dm(self.phone, far, text="REPATH")
        self.assertTrue(flood.is_route_flood())
        self.assertEqual(self.plain(flood, self.phone)[1:], (0, REPATH_REPLY))
        self.assertEqual(self.flood_to_come(self.phone), (False, False))
        # The receipt comes after 17 s: inside the time for twelve relays, and later than
        # the ten seconds of a short route (ACK_WINDOW).
        self.assertTrue(ACK_WINDOW < 17 < self.receipt_time(flood, 12))
        self.assertEqual(self.second_by_second(17), [])
        self.assertEqual(self.states(), ["IN_FLIGHT"])
        self.read_flood(flood, self.phone, REPATH_REPLY, far[::-1])
        self.assertEqual(self.states(), ["ACKNOWLEDGED"])
        self.assertEqual(self.second_by_second(200), [])
        # Ten minutes later the same, and no receipt comes.
        (flood,) = self.far_dm(self.phone, far, text="REPATH", advance=600)
        self.assertEqual(self.plain(flood, self.phone)[1:], (0, REPATH_REPLY))
        self.assertEqual(self.second_by_second(200), [])
        self.assertEqual(self.states(), ["ACKNOWLEDGED", "UNKNOWN_DELIVERY"])

    def visitors_far_tour(self, far):
        """TOUR, flooded by a visitor through those relays, and the flood that carries its introduction."""
        from mesh_edge import features
        self.assertEqual(self.far_dm(self.visitor, far, text="TOUR"), [])
        (flood,) = self.after_the_wait()
        self.assertTrue(flood.is_route_flood())
        stamp, attempt, text = self.plain(flood, self.visitor)
        self.assertEqual((attempt, text), (0, features.visitor_intro(self.governor.config)))
        self.assertEqual(self.session.status()["visitors"]["welcomes_under_way"], 1)
        return flood, text

    def test_visitors_far_tour_goes_on_with_its_two_messages_when_the_flooded_introduction_is_acknowledged_25_seconds_later(self):
        from mesh_edge import features
        from mesh_edge.tour import GAP_SECONDS
        self.settle_wait(True)
        far = self.relays(12)
        flood, text = self.visitors_far_tour(far)
        # The introduction is longer on air than a Pong, and through the same twelve relays
        # its receipt is given longer for that.
        self.assertGreater(self.receipt_time(flood, 12), 25)
        self.assertEqual(self.second_by_second(25), [])
        route = self.read_flood(flood, self.visitor, text, far[::-1])
        self.assertEqual(self.states(self.visitor), ["ACKNOWLEDGED"])
        got = []
        for _ in range(2):
            self.assertEqual(self.second_by_second(GAP_SECONDS - 1), [])
            (page,) = self.after(1)
            self.assertTrue(page.is_route_direct())
            self.assertEqual(page.get_path_hashes(), route)
            page.set_path(b"", PathUtils.encode_path_len(2, 0))     # every relay passed it on
            got.append(self.reads(page))
        self.assertEqual(got, features.visitor_pages(self.governor.config))
        self.assertEqual(self.second_by_second(150), [])
        self.assertEqual(len(self.native.worker.floods), 1)

    def test_visitors_far_tour_ends_when_its_flooded_introduction_gets_no_receipt_though_the_introduction_is_flooded_once_more(self):
        self.settle_wait(True)
        flood, text = self.visitors_far_tour(self.relays(12))
        self.flooded_again(flood, self.visitor, 12)
        # The second flood is the same introduction again. It starts nothing, arrive or not.
        self.assertEqual(self.session.status()["visitors"]["welcomes_under_way"], 0)
        self.assertEqual(self.second_by_second(200), [])
        self.assertEqual(self.states(self.visitor), ["UNKNOWN_DELIVERY", "UNKNOWN_DELIVERY"])
        numbers = self.numbers()
        self.assertEqual((numbers["reply_floods"], numbers["welcomes_stopped"]), (2, 1))
        self.assertFalse({"acknowledged", "welcome_messages", "welcomes_completed"} & set(numbers))
        self.assertEqual(len(self.native.worker.floods), 2)

    def test_far_dm_is_answered_by_a_directed_packet_when_the_workers_own_count_of_floods_is_full(self):
        from mesh_edge.live_help import FLOODS_ALL, mark_reply_flood
        # The worker keeps the count for everyone across a restart of the station's plugin, which
        # then starts from nothing. The station offers the flood, and the worker does not take it.
        self.settle_wait(True)
        with self.db:
            for number in range(FLOODS_ALL):
                mark_reply_flood(self.db, self.now, f"an earlier flood {number}")
        far = self.relays(12)
        for handset in (self.phone, self.visitor):
            with self.subTest(visitor=handset is self.visitor):
                self.assertEqual(self.far_dm(handset, far), [])
                # The station waits MIRROR_PATIENCE seconds for the flood to be taken. Then it
                # gives the directed way, as it always did.
                self.assertEqual(self.second_by_second(SETTLE_MIN + MIRROR_PATIENCE - 1), [])
                (direct,) = self.second_by_second(5)
                self.assertTrue(direct.is_route_direct())
                self.assertEqual(direct.get_path_hashes(), far[::-1])
                self.assertEqual(self.plain(direct, handset)[1], 0)
                self.assertEqual(self.second_by_second(200), [])
                self.assertEqual(self.states(handset), ["UNKNOWN_DELIVERY"])
        self.assertEqual(self.native.worker.floods, [])

    def test_a_far_reply_that_takes_the_last_flood_of_a_limit_is_not_flooded_again(self):
        from mesh_edge.live_help import FLOODS_ALL, mark_reply_flood
        from repeater import directed_reply
        self.settle_wait(True)
        far = self.relays(12)

        def this_radio(key):
            self.native.worker.floods += [(directed_reply.time.monotonic(), key)] * (FLOODS_PER_PEER - 1)

        def everyone(key):
            others = [bytes([0xA1]) * 32] * FLOODS_PER_PEER + [bytes([0xA2]) * 32] * (FLOODS_PER_PEER - 1)
            self.native.worker.floods += [(directed_reply.time.monotonic(), other) for other in others]

        def in_the_worker(key):
            with self.db:
                for number in range(FLOODS_ALL - 1):
                    mark_reply_flood(self.db, self.now, f"an earlier flood {number}")

        # The second flood is counted like the first, so it meets the same limits: the station's
        # for one radio and for everyone, and the worker's own for everyone.
        for handset in (self.phone, self.visitor):
            for one_left in (this_radio, everyone, in_the_worker):
                with self.subTest(visitor=handset is self.visitor, limit=one_left.__name__):
                    # Ten minutes on, nothing counted before is inside the window.
                    self.now += 600
                    one_left(handset._identity.get_public_key())
                    flood, stamp, text = self.far_ping(handset, far)
                    self.assertEqual(self.second_by_second(200), [])
        # One transmission for each of the three messages of either handset.
        self.assertEqual((self.states(), self.states(self.visitor)), (["UNKNOWN_DELIVERY"] * 3,) * 2)
        self.assertEqual([row[0] for row in self.db.execute("SELECT kind FROM visitor_replies ORDER BY created")],
                         ["reply"] * 3)

    def no_route_and_then_a_flooded_attempt(self, handset, hashes, busy=True):
        """PING comes as a directed packet from a radio the station holds no route to. Before
        the flood that is to answer it has left, the handset's next attempt comes by flood
        through those relays.

        busy: other traffic holds the transmitter for 21 s meanwhile, and the attempt comes as
        it is given back. Otherwise the attempt comes after three seconds, inside the
        ROUTE_GRACE seconds that such a flood waits for a PATH. Nothing is sent up to here.
        """
        key = handset._identity.get_public_key()
        self.native.bridge.contacts.update(Contact(public_key=key, out_path_len=-1, out_path=b""))
        if handset is self.visitor:
            self.says("PING")
        else:
            self.assertEqual(self.approved_ping(), [])
        written = self.now
        if busy:
            self.assertEqual(self.after(1), [])
            free = self.busy_radio()
            self.assertEqual(self.second_by_second(21), [])
            free()
        else:
            self.assertLess(3, ROUTE_GRACE)
            self.assertEqual(self.second_by_second(3), [])
        # The station still holds the flood it offered for want of a route.
        self.assertTrue(self.flood_to_come(handset)[1])
        self.assertEqual(self.retry("PING", written, 1, hashes, handset), [])
        return key

    def test_reply_that_waits_for_a_route_is_flooded_when_the_messages_next_attempt_comes_by_flood_from_far_away(self):
        # The station holds no route to the radio, so the reply's flood is on offer, and waits
        # ROUTE_GRACE seconds for a PATH and for as long as other traffic holds the
        # transmitter. Then the handset, which saw no receipt, sends its message again: by
        # flood, through eight relays. That is too far for a directed reply, and a flood
        # answers it. The flood that is on offer already is that flood. (The station used to
        # tell the worker to wait for the flood when it named the reply, and to send a
        # directed packet when it named the flood, by turns, and nothing was sent until
        # the reply's 75 s were over.)
        self.settle_wait(True)
        far = self.relays(8)
        for handset in (self.phone, self.visitor):
            for busy in (True, False):
                with self.subTest(visitor=handset is self.visitor, busy=busy):
                    # Ten minutes on, so that nothing sent before counts against this message.
                    self.now += 600
                    wires, rows = len(self.native.radio.wires), len(self.states(handset))
                    key = self.no_route_and_then_a_flooded_attempt(handset, far, busy)
                    # The repeaters of that attempt have their SETTLE_MIN seconds. Then the
                    # reply goes out as the attempt came: a flood, and no directed packet.
                    (flood,) = self.after_the_wait()
                    self.assertTrue(flood.is_route_flood())
                    self.assertIn("Pong. SNR", self.plain(flood, handset)[2])
                    self.assertEqual(self.flood_to_come(handset), (True, True))
                    # The first transmission of a far reply: its receipt has the time for
                    # eight relays, and with none it is flooded once more. Twice, and no more.
                    self.assertGreater(self.receipt_time(flood, 8), ACK_WINDOW)
                    self.flooded_again(flood, handset, 8)
                    self.assertEqual(self.flood_to_come(handset), (False, False))
                    self.assertEqual(self.second_by_second(200), [])
                    # Two transmissions in all, both floods and both counted as this radio's.
                    self.assertEqual([packet.is_route_flood() for packet in self.texts(wires)], [True, True])
                    self.assertEqual([peer for _, peer in self.native.worker.floods[-2:]], [key, key])
                    self.assertEqual(self.worker_floods(), 2)
                    self.assertEqual(self.states(handset)[rows:], ["UNKNOWN_DELIVERY"] * 2)

    def test_reply_that_waits_for_a_route_is_flooded_when_the_radio_then_teaches_a_route_of_seven_relays(self):
        # The other way into the same corner. The next attempt comes by flood through three
        # relays, which is not far. Before the reply leaves, the radio's own PATH teaches the
        # station a route of seven relays, and a reply follows that route in place of the
        # attempt's relays: too far for a directed packet. The flood on offer answers it.
        self.settle_wait(True)
        taught = self.relays(7)[::-1]
        for handset in (self.phone, self.visitor):
            with self.subTest(visitor=handset is self.visitor):
                wires, rows = len(self.native.radio.wires), len(self.states(handset))
                key = self.no_route_and_then_a_flooded_attempt(handset, self.relays(3))
                self.native.bridge.contacts.update(Contact(
                    public_key=key, out_path_len=PathUtils.encode_path_len(2, len(taught)), out_path=b"".join(taught)))
                (flood,) = self.after_the_wait()
                self.assertTrue(flood.is_route_flood())
                self.assertEqual(self.plain(flood, handset)[1], 0)
                self.assertGreater(self.receipt_time(flood, 7), ACK_WINDOW)
                self.flooded_again(flood, handset, 7)
                self.assertEqual(self.second_by_second(200), [])
                self.assertEqual([packet.is_route_flood() for packet in self.texts(wires)], [True, True])
                self.assertEqual([peer for _, peer in self.native.worker.floods[-2:]], [key, key])
                self.assertEqual(self.states(handset)[rows:], ["UNKNOWN_DELIVERY"] * 2)

    def test_reply_that_waits_for_a_route_goes_along_the_relays_of_the_next_attempt_when_they_are_few_and_then_by_its_one_flood(self):
        # Three relays are not far. The reply goes out as a directed packet along the reversed
        # relays of that attempt, and the flood that was on offer for want of a route follows
        # it once when no receipt comes: as it did before the far case above was mended.
        self.settle_wait(True)
        near = self.relays(3)
        for handset in (self.phone, self.visitor):
            with self.subTest(visitor=handset is self.visitor):
                wires, rows = len(self.native.radio.wires), len(self.states(handset))
                key = self.no_route_and_then_a_flooded_attempt(handset, near)
                (direct,) = self.after_the_wait()
                self.assertTrue(direct.is_route_direct())
                self.assertEqual(direct.get_path_hashes(), near[::-1])
                self.resent(direct, handset)
                self.assertEqual(self.flood_to_come(handset), (False, False))
                self.assertEqual(self.second_by_second(200), [])
                # The directed packet and its one flood.
                self.assertEqual([packet.is_route_flood() for packet in self.texts(wires)], [False, True])
                self.assertEqual(self.native.worker.floods[-1][1], key)
                self.assertEqual(self.states(handset)[rows:], ["UNKNOWN_DELIVERY"] * 2)

    def test_far_dm_is_answered_by_a_directed_packet_when_the_station_has_no_room_to_offer_its_flood(self):
        # The station keeps 128 opportunities at most in one table. A far DM that takes the
        # last place leaves none for the flood that would answer it. It is then answered as
        # it is when the flood limits are used up: by a directed packet along its reversed
        # relays. (It used to get no answer at all: the worker was told to wait for a flood
        # that nobody had offered.)
        self.settle_wait(True)
        far = self.relays(12)
        for handset in (self.phone, self.visitor):
            with self.subTest(visitor=handset is self.visitor):
                if handset is self.visitor:
                    # The station keeps a visitor's table from their first message on. That
                    # one is answered, and ten minutes pass.
                    self.says("HELP")
                    (first,) = self.after(2)
                    self.resent(first, self.visitor)
                    self.now += 600
                    grants = self.sub.visitors.grants_for(self.visitor_key.hex())
                else:
                    grants = self.sub.bot_dm_grants
                # 127 invented requests that are open, and nobody answers.
                for number in range(127):
                    self.assertTrue(grants.offer(f"{number:064x}"))
                wires, rows = len(self.native.radio.wires), len(self.states(handset))
                self.assertEqual(self.far_dm(handset, far), [])
                self.assertEqual(len(grants.entries), 128)
                self.assertFalse(self.flood_to_come(handset)[1])
                (direct,) = self.after_the_wait()
                self.assertTrue(direct.is_route_direct())
                self.assertEqual(direct.get_path_hashes(), far[::-1])
                self.assertEqual(self.plain(direct, handset)[1:], (0, "Pong, 12 repeaters. Last hop SNR -3.5 dB."))
                # No flood can follow it either. One transmission, and nothing else.
                self.assertEqual(self.second_by_second(200), [])
                self.assertEqual([packet.is_route_flood() for packet in self.texts(wires)], [False])
                self.assertEqual(self.states(handset)[rows:], ["UNKNOWN_DELIVERY"])


class VisitorInboxRoundTrip(VisitorHarness):
    """A contact opts in over encrypted DMs, receives a mention and leaves."""

    dynamic_watches = True
    visitor_wywo = True

    def test_same_name_radios_pair_over_dm_and_read_independent_mentions(self):
        for key in (self.native.peer, self.visitor_key):
            self.native.bridge.contacts.update(Contact(public_key=key, name="Tester", out_path_len=0))
        self.exchange(self.request("REG"))
        self.assertIn("signed up", self.exchange(self.request("YES")))
        feature = LiveLinkTestRoundTrip.live_feature(self)
        feature.pair_command = self.desk.pair_command
        self.session.linktest_live = feature.answer
        self.session.linktest_admitted = feature.admitted

        self.assertEqual(self.says("WYWO PAIR", self.phone), ["linktest_live"])
        self.run_async(asyncio.sleep(REQUEST_GRACE_SECONDS + 0.01))
        (invitation,) = self.after(2)
        self.received_ack.clear()
        self.run_async(self.phone.process_received_packet(invitation))
        self.run_async(asyncio.wait_for(self.received_ack.wait(), 3))
        self.assertEqual(self.pump(), ["ack"])
        self.session.drain()
        self.assertEqual(self.session.status()["last_delivery_state"], "ACKNOWLEDGED")
        code = re.search(r"\bWYWO PAIR [0-9A-F]{12}\b", invitation.decrypted["text"])
        self.assertIsNotNone(code)

        def ask(command):
            self.assertEqual(self.says(command), ["visitors", "visitor"])
            (reply,) = self.after(2)
            return self.reads(reply)

        self.assertIn("YES", ask(code.group()))
        self.assertFalse(self.desk.paired_channels())
        self.assertIn("Paired", ask("YES"))
        self.assertEqual(self.desk.paired_channels(), ("Public",))
        self.now += 1
        body = "@[Tester] meet at seven"
        packet = PacketBuilder.create_group_datagram(
            "Public", self.phone._identity, body, "Neighbor",
            [{"name": "Public", "secret": pilot_events._public_key("Public").hex()}], self.now)
        self.receive(packet)
        self.assertEqual(self.pump(), ["channel"])
        self.session.drain()
        self.assertEqual(self.commands.aggregates()["held"], 2)
        self.assertIn(body, ask("?"))
        self.assertEqual(self.commands.aggregates()["held"], 1)
        self.assertIn(body, self.exchange(self.request("?")))
        self.assertEqual(self.commands.aggregates()["held"], 0)

    def test_visitor_only_receives_matching_mentions_and_consumes_them_on_ack(self):
        self.native.bridge.contacts.update(Contact(public_key=self.visitor_key, name="Lake", out_path_len=0))
        key = self.visitor_key.hex()

        def ask(command):
            self.assertEqual(self.says(command), ["visitors", "visitor"])
            (reply,) = self.after(2)
            return self.reads(reply)

        def post(text, accepted=False):
            self.now += 1
            packet = PacketBuilder.create_group_datagram(
                self.channel, self.phone._identity, text, "Neighbor",
                [{"name": self.channel, "secret": self.channel_key.hex()}], self.now,
            )
            self.receive(packet, expect_event=accepted)
            if accepted:
                self.assertEqual(self.pump(), ["channel"])
                self.session.drain()
                self.assertIsNone(self.session.last_visitor_error)

        offer = ask("REG")
        self.assertIn("YES", offer)
        self.assertIn("Public", offer)
        self.assertNotIn(self.channel, offer)
        self.assertFalse(self.sub.visitor_watches)
        post("@[Lake] before signup")
        self.assertIn("mentions only", ask("YES"))
        self.assertEqual(self.sub.visitor_watches, {key: {"Public"}})
        post("@[Lake] before opting into Austin")
        self.assertIn("Added #austin", ask("WYWO ADD #austin"))
        self.assertEqual(self.sub.visitor_watches, {key: {"Public", self.channel}})
        self.now += 601  # REG, YES and ADD used the visitor's three replies in ten minutes.
        self.assertFalse(self.sub.watching)
        post("ordinary chat")
        post("@[Lake] skipped !nohold")
        post("@[Other] someone else")
        post("@[Lake] meet at seven", accepted=True)
        # A second authenticated key advertising the same name gets no part of
        # Lake's inbox. Future mentions are ambiguous until the collision ends.
        ack = asyncio.Event()
        other = self.handset(LocalIdentity(bytes(range(128, 160))), ack)
        duplicate = other._identity.get_public_key()
        self.native.bridge.contacts.update(Contact(public_key=duplicate, name="Lake", out_path_len=0))
        post("@[Lake] ambiguous")
        self.assertEqual(self.says("?", other), ["visitors", "visitor"])
        (reply,) = self.after(2)
        self.assertIn("REG", self.reads(reply, other, ack))
        self.assertIn("meet at seven", ask("?"))
        self.now += 601  # The default limit reserves three replies in ten minutes.
        self.assertIn("No held replies", ask("?"))
        ask("LEAVE")
        self.assertFalse(self.sub.visitor_watches)
        post("@[Lake] after leaving")
        self.assertNotIn(key, self.stored())


class VisitorRoundTrip(VisitorHarness):
    """Stage "open": a message from an unapproved handset, through the plugin, the desk, the reply guard and the radio."""

    def test_guest_chat_uses_one_directed_reply_and_grants_no_operator_access(self):
        from concurrent.futures import Future
        from unittest.mock import Mock
        from mesh_edge import features
        from mesh_edge.chat import Chat, GuestChat
        from mesh_edge.tour import GAP_SECONDS

        config = self.governor.config.updated({"ai": True, "visitor_limits": {"per_10m": 6}})
        self.governor.config = config
        pending = Future()
        model = Mock()
        model.submit.return_value = pending
        chat = Chat(self.db, model, clock=lambda: self.now, room=lambda: None)
        self.desk.chat = GuestChat(chat)
        relays = [b"AB", b"CD"]
        # With the flood limits used up, a relayed DM is answered along its reversed path.
        self.use_up_floods(self.visitor_key)

        def send_relayed(command):
            self.receive_relayed_dm(self.visitor, command, relays)
            self.assertEqual(self.pump(), ["visitors", "visitor"])
            self.session.drain()

        def read_reply():
            (reply,) = self.after(2)
            self.assertTrue(reply.is_route_direct())
            self.assertEqual(reply.get_path_hashes(), relays[::-1])
            reply.set_path(b"", PathUtils.encode_path_len(2, 0))  # Both relays forwarded it.
            return self.reads(reply)

        send_relayed("CHAT ON")
        self.assertIn("chat is on", read_reply().lower())
        self.assertEqual(self.after(GAP_SECONDS + 1), [])
        self.assertFalse(chat.on(self.visitor_key.hex()))
        self.assertEqual(self.commands.aggregates()["registrations"], 0)
        model.submit.assert_not_called()

        # Waiting for inference leaves the session free to process receipts.
        # Once ready, the answer has only this visitor's directed reply grant.
        question = "Invent a tiny moon adventure"
        send_relayed(question)
        self.assertEqual(self.after(2), [])
        model.submit.assert_called_once()
        self.assertEqual(model.submit.call_args.args[0][-1], {"role": "user", "content": question})
        line = "A fox found a lighthouse on the moon."
        pending.set_result(line)
        self.assertEqual(read_reply(), "AI: " + line)
        self.assertEqual(self.after(GAP_SECONDS + 1), [])

        send_relayed("LINK ON")
        self.assertEqual(read_reply(), features.visitor_approval(config))
        send_relayed("CHAT OFF")
        self.assertIn("chat is off", read_reply().lower())
        model.submit.assert_called_once()
        self.assertEqual(self.today()["acknowledged"], 4)
        self.assertEqual(self.governor.reply_budget()["used"], 0)
        for private in (self.visitor_key.hex(), question, line):
            self.assertNotIn(private, self.stored())

    def test_a_relayed_help_is_answered_along_its_own_relays_and_not_a_route_saved_before_it(self):
        from repeater.web import pilot_requests, visitor_events
        clock = self.enterContext(patch.object(pilot_events, "time", wraps=time))
        for module in (pilot_requests, visitor_events):
            self.enterContext(patch.object(module, "time", clock))
        offset = time.monotonic() - self.now
        clock.monotonic.side_effect = lambda: self.now + offset
        self.native.bridge.contacts.update(Contact(public_key=self.visitor_key, out_path_len=2, out_path=b"AB"))
        relays = [b"CD", b"EF", b"GH"]
        # With the flood limits used up, a relayed DM is answered by a directed packet.
        self.use_up_floods(self.visitor_key)
        for attempt in range(2):
            self.receive_relayed_dm(self.visitor, "HELP", relays)
            self.assertEqual(self.pump(), ["visitors", "visitor"])
            self.session.drain()
            (reply,) = self.after(2)
            self.assertTrue(reply.is_route_direct())
            # The radio flooded because the route it held stopped working, and the station's
            # saved route is as old. The reply goes back the way this DM came.
            self.assertEqual(reply.get_path_hashes(), relays[::-1])
            if not attempt:
                self.assertEqual(self.after(ACK_WINDOW + 1), [])
        reply.set_path(b"", PathUtils.encode_path_len(2, 0))
        self.assertIn("HELP", self.reads(reply))
        self.assertEqual(self.today()["acknowledged"], 1)
        self.assertEqual(self.today()["answered"], 2)
        # The saved contact is not rewritten: only the radio's own PATH does that.
        self.assertEqual(bytes(self.native.bridge.contacts.get_by_key(self.visitor_key).out_path), b"AB")

    def test_last_request_carries_the_wait_back_over_the_same_relays(self):
        from repeater.web import visitor_events
        hashes = [b"AB", b"CD", b"EF"]
        # With the flood limits used up, a relayed DM is answered along its reversed path.
        self.use_up_floods(self.visitor_key)
        with patch.object(visitor_events, "PER_KEY", 1):
            self.receive_relayed_dm(self.visitor, "Hi", hashes)
            self.assertEqual(self.pump(), ["visitors", "visitor"])
            self.session.drain()
            (reply,) = self.after(2)
            self.assertTrue(reply.is_route_direct())
            self.assertEqual(reply.get_path_hashes(), hashes[::-1])
            reply.set_path(b"", PathUtils.encode_path_len(2, 0))
            greeting = self.reads(reply)
            self.assertIn("Hi", greeting)
            self.assertIn("Request limit reached. Wait 10m.", greeting)
            self.assertEqual(self.today()["acknowledged"], 1)

    def test_visitor_hi_returns_over_ten_three_byte_hops(self):
        hashes = [bytes((i, 0x33, 0x44)) for i in range(1, 11)]
        # With the flood limits used up, a relayed DM is answered along its reversed path.
        self.use_up_floods(self.visitor_key)
        self.receive_relayed_dm(self.visitor, "Hi", hashes)
        self.assertEqual(self.pump(), ["visitors", "visitor"])
        self.session.drain()
        (reply,) = self.after(2)
        self.assertEqual(reply.get_path_hashes(), hashes[::-1])
        reply.set_path(b"", PathUtils.encode_path_len(3, 0))
        self.assertIn("Hi", self.reads(reply))

    def test_relayed_visitor_can_receive_a_reply_before_a_route_is_saved(self):
        key = self.visitor_key
        self.native.bridge.contacts.update(Contact(public_key=key, out_path_len=-1, out_path=b""))
        hashes = [b"AB", b"CD", b"EF", b"GH"]
        # With the flood limits used up, a relayed DM is answered along its reversed path.
        # While they have room it is answered by flood: PingFallbackRoundTrip has that case.
        self.use_up_floods(key)
        self.receive_relayed_dm(self.visitor, "PING", hashes)
        self.assertEqual(self.pump(), ["visitors", "visitor"])
        self.session.drain()
        (reply,) = self.after(2)
        self.assertTrue(reply.is_route_direct())
        self.assertEqual(reply.get_path_hashes(), hashes[::-1])
        reply.set_path(b"", PathUtils.encode_path_len(2, 0))
        self.assertIn("Pong", self.reads(reply))
        self.assertEqual(self.today()["acknowledged"], 1)
        self.assertEqual(self.native.bridge.contacts.get_by_key(key).out_path_len, -1)

    def test_visitor_directed_ping_uses_own_recent_relays_for_receipt_and_reply(self):
        hashes = [b"AB", b"CD"]
        # With the flood limits used up, a relayed DM is answered along its reversed path.
        self.use_up_floods(self.visitor_key)
        self.receive_relayed_dm(self.visitor, "PING", hashes)
        self.assertEqual(self.pump(), ["visitors", "visitor"])
        self.session.drain()
        (first,) = self.after(2)
        self.assertEqual(first.get_path_hashes(), hashes[::-1])
        first.set_path(b"", PathUtils.encode_path_len(2, 0))
        self.assertIn("Pong", self.reads(first))

        # The reciprocal PATH was lost. The next PING arrives with its hops consumed.
        start = len(self.native.radio.wires)
        self.assertEqual(self.says_soon("PING", step=5), ["visitors", "visitor"])
        (wire,) = self.native.radio.wires[start:]  # says_soon matched the request's ACK tag
        (reply,) = self.after(2)
        for kind, packet in (("receipt", self.packet(wire)), ("reply", reply)):
            with self.subTest(kind=kind):
                self.assertTrue(packet.is_route_direct())
                self.assertEqual(packet.get_path_hashes(), hashes[::-1])
        reply.set_path(b"", PathUtils.encode_path_len(2, 0))
        self.assertIn("Pong", self.reads(reply))
        self.assertEqual(self.today()["acknowledged"], 2)
        self.assertIsNone(self.sub.last_relayed_dm)
        saved = self.native.bridge.contacts.get_proxy_by_key(self.visitor_key)
        self.assertEqual((saved.out_path_len, bytes(saved.out_path)), (0, b""))

    def says_soon(self, text, sender=None, step=1):
        """As says(), a moment after the last message instead of a minute."""
        bridge = sender or self.visitor
        self.now += step
        outgoing, expected_tag = PacketBuilder.create_text_message(
            contact=bridge.contacts.get_proxy_by_key(self.native.sender), local_identity=bridge._identity,
            message=text, message_type="direct", attempt=0, txt_type=0, timestamp=self.now,
        )
        wire_index = len(self.native.radio.wires)
        self.receive(outgoing)
        self.run_async(asyncio.wait_for(self.wait_for_request_ack(wire_index, expected_tag), 5))
        kinds = self.pump()
        self.session.drain()
        return kinds

    def test_the_same_line_due_to_two_people_in_the_same_second_reaches_both(self):
        from mesh_edge import features
        other_ack = asyncio.Event()
        other = self.handset(LocalIdentity(bytes(range(128, 160))), other_ack)
        self.now += 61
        # A command that needs approval: one fixed line, the same for everybody, and no welcome.
        self.says_soon("reg", step=0)
        self.says_soon("reg", other, step=0)
        self.assertEqual(self.session.status()["visitors"]["waiting"], 2)
        start = len(self.native.radio.wires)
        self.now += 1.1
        self.session.drain()
        self.assertEqual(len(self.texts(start)), 1)
        # The worker's next pass falls in the same second. The same text with the same second
        # expects the same acknowledgement, so the station refuses the second reply for now.
        self.now += 0.2
        self.session.drain()
        self.assertEqual(len(self.texts(start)), 1)
        self.assertEqual(self.session.status()["visitors"]["waiting"], 1)
        # It is tried again, and goes with the next second's time.
        self.now += 2
        self.session.drain()
        first, second = self.texts(start)
        line = features.visitor_approval(self.governor.config)
        self.assertEqual(sorted((self.reads(first), self.reads(second, other, other_ack))), [line, line])
        today = self.today()
        self.assertEqual((today["answered"], today["acknowledged"]), (2, 2))
        self.assertFalse([name for name in today if name.startswith("refused")])

    def test_duplicate_ack_cannot_confirm_an_identical_reply_to_another_visitor(self):
        other_ack = asyncio.Event()
        other = self.handset(LocalIdentity(bytes(range(128, 160))), other_ack)
        self.now += 61
        self.says_soon("reg", step=0)
        self.says_soon("reg", other, step=0)
        start = len(self.native.radio.wires)
        (first,) = self.after(1.1)
        self.now += 0.2
        line = self.reads(first)
        # The first ACK has already cleared the bridge's pending entry. The
        # same message and second would still produce its tag for either peer.
        self.after(0.2)
        self.assertEqual(len(self.texts(start)), 1)
        self.assertEqual(self.session.status()["visitors"]["waiting"], 1)
        (second,) = self.after(2)
        first_tag, second_tag = (row[0] for row in self.db.execute(
            "SELECT ack_tag FROM visitor_replies ORDER BY created"))
        self.assertNotEqual(first_tag, second_tag)
        self.assertFalse(self.run_async(self.native.bridge._try_confirm_send(first_tag)))
        self.assertEqual(self.pump(), [])
        self.session.drain()
        self.assertEqual(self.today()["acknowledged"], 1)
        self.assertEqual(self.reads(second, other, other_ack), line)
        self.assertEqual(self.today()["acknowledged"], 2)

    def test_a_visitor_waits_while_the_approved_handsets_tour_runs(self):
        from mesh_edge.tour import GAP_SECONDS
        self.governor.mark_welcomed()
        event = self.request("tour")
        self.assertEqual(event["follow_ups"], 4)
        before = len(self.native.radio.wires)
        self.session.events.put_nowait((self.session.generation, time.monotonic(), event))
        self.session.drain()
        self.run_async(asyncio.sleep(REQUEST_GRACE_SECONDS + 0.01))
        self.session.drain()
        self.assertEqual(self.session.last_decision, "IN_FLIGHT")
        (intro,) = self.texts(before)
        self.received_ack.clear()
        self.run_async(self.phone.process_received_packet(intro))
        self.run_async(asyncio.wait_for(self.received_ack.wait(), 3))
        self.assertEqual(self.pump(), ["ack"])
        self.session.drain()
        acknowledged = self.now
        self.assertTrue(self.responder.status()["tour"]["active"])
        # A visitor writes before the tour's first message is due. Both use the repeater's
        # transmit minute, so the visitor waits for the approved handset's tour to end.
        start = len(self.native.radio.wires)
        self.assertEqual(self.says_soon("help"), ["visitors", "visitor"])
        self.assertEqual(self.after(2), [])
        self.assertEqual(self.session.status()["visitors"]["waiting"], 1)
        # The tour's first message goes out when it is due, not later.
        self.now = acknowledged + GAP_SECONDS
        self.session.drain()
        (page,) = self.texts(start)
        self.assertEqual(bytes(page.get_payload()[:2]), bytes([self.native.peer[0], self.native.sender[0]]))
        self.assertEqual(self.responder.status()["tour"]["sent"], 1)
        # Nothing went to the visitor while the tour was under way.
        self.assertEqual(self.session.status()["visitors"]["replies_10m"], 0)

    def test_a_visitor_is_answered_and_welcomed_and_the_approved_handset_is_served_as_before(self):
        from mesh_edge import features
        from mesh_edge.tour import GAP_SECONDS
        config = self.governor.config
        pages = features.visitor_pages(config, welcome=True)
        self.assertEqual(self.says("ping"), ["visitors", "visitor"])
        # The companion's own acknowledgement goes first. The reply follows a second later.
        (reply,) = self.after(2)
        first = self.reads(reply)
        self.assertIn("SNR -3.5 dB", first)
        self.assertLessEqual(len(first.encode()), 150)
        # The welcome: two more messages, each after the last was acknowledged and a gap.
        self.assertEqual(self.after(GAP_SECONDS - 1), [])
        (message,) = self.after(1)
        self.assertEqual(self.after(ACK_WINDOW - 1), [])            # unacknowledged: time alone sends nothing
        got = [self.reads(message)]
        (message,) = self.after(GAP_SECONDS)
        got.append(self.reads(message))
        self.assertEqual(got, pages)
        self.assertEqual(self.after(120), [])
        today = self.today()
        self.assertEqual((today["seen"], today["passed"], today["answered"], today["welcome_messages"],
                          today["acknowledged"], today["welcomes_completed"]), (1, 1, 1, 2, 3, 1))
        # The approved handset is served by the same session, from its own tables.
        self.assertIn("HELP", self.exchange(self.request("help"), session=self.session))
        self.assertEqual(self.responder.status()["acknowledged_24h"], 1)
        # A command that would store something is answered with one line, and stores nothing.
        self.assertEqual(self.says("reg"), ["visitors", "visitor"])
        (reply,) = self.after(2)
        self.assertEqual(self.reads(reply), features.visitor_approval(config))
        self.assertEqual(self.commands.aggregates()["registrations"], 0)
        self.assertFalse(self.db.execute("SELECT 1 FROM pending_consent").fetchone())
        # One welcome per person: nothing follows the later replies.
        self.assertEqual(self.after(GAP_SECONDS + 60), [])
        # MESH is the station's own figure. It is this visitor's third reply in ten minutes,
        # and includes a wait time without a fourth transmission.
        self.says("mesh")
        (reply,) = self.after(2)
        last = self.reads(reply)
        self.assertTrue(last.startswith(self.mesh + " Reply limit reached. Wait "))
        self.assertRegex(last, r"Wait [1-9]m\.$")
        self.assertEqual(self.says("help"), ["visitors", "visitor"])
        self.assertEqual(self.after(5), [])
        self.assertEqual(self.today()["refused:visitor limit"], 1)
        # Neither the key, nor a message, nor a reply is anywhere in the database.
        stored = self.stored()
        self.assertNotIn(self.visitor_key.hex(), stored)
        self.assertNotIn(first[:24], stored)
        self.assertEqual(self.db.execute("SELECT count(*) FROM visitor_replies").fetchone()[0], 5)
        # LEAVE deletes what names them, and is confirmed.
        self.now += 600
        self.says("leave")
        (reply,) = self.after(2)
        self.assertEqual(self.reads(reply), features.VISITOR_LEFT)
        self.assertEqual(self.db.execute("SELECT count(*) FROM visitor_known").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM visitor_welcomes").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM visitor_replies WHERE ref IS NOT NULL").fetchone()[0], 0)
        # Nothing a visitor did was counted against the approved handset.
        self.assertEqual(self.governor.reply_budget()["used"], 1)

    def test_visitor_reply_gets_more_airtime_than_the_automatic_welcome(self):
        from mesh_edge import features
        from mesh_edge.tour import GAP_SECONDS
        from mesh_edge.visitors import RETRY_SECONDS
        manager = self.native.engine.airtime_mgr
        limit = manager.get_stats()["max_airtime_ms"]
        # A share of the minute between the two: too full for the welcome, not for the reply.
        between = 0.60
        self.assertTrue(FOLLOW_UP_SHARE < between < VISITOR_REPLY_SHARE)
        self.says("ping")
        # The visitor's share of the minute is used, so the reply itself has no room.
        manager.record_tx(limit * VISITOR_REPLY_SHARE)
        self.assertEqual(self.after(2), [])
        self.assertEqual(self.after(46), [])
        self.assertEqual(self.session.status()["visitors"]["waiting"], 1)
        # The busy minute rolls off. The next minute is 60% used, so the reply
        # fits even though the original 45-second deadline would have passed.
        self.now += 12
        manager.record_tx(limit * between)
        (reply,) = self.after(RETRY_SECONDS)
        self.assertIn("SNR -3.5 dB", self.reads(reply))
        # The automatic welcome still needs half the minute free.
        self.assertEqual(self.after(GAP_SECONDS), [])
        self.assertEqual(self.today()["acknowledged"], 1)
        (page,) = self.after(60)
        self.assertEqual(self.reads(page), features.visitor_pages(self.governor.config, welcome=True)[0])

    def test_visitor_help_waits_for_a_route_and_is_not_flooded_when_one_arrives(self):
        from mesh_edge import features
        from mesh_edge.visitors import RETRY_SECONDS
        native = self.native
        # The station holds the contact and has not learned a route to it yet.
        native.bridge.contacts.update(Contact(public_key=self.visitor_key, out_path_len=-1, out_path=b""))
        self.says("help")
        self.assertEqual(self.after(2), [])
        self.assertEqual(self.after(RETRY_SECONDS), [])
        self.assertEqual(self.session.status()["visitors"]["waiting"], 1)
        # The two radios exchange their paths a moment later. The reply then goes along it.
        native.bridge.contacts.update(Contact(public_key=self.visitor_key, out_path_len=0, out_path=b""))
        (reply,) = self.after(RETRY_SECONDS)
        self.assertEqual(self.reads(reply), features.visitor_help(self.governor.config))
        # A route that never arrives is PingFallbackRoundTrip's subject: this class leaves the
        # station's clock alone, so its route grace would never end here.
        self.assertNotIn("reply_floods", self.today())
        self.assertFalse(native.worker.floods)

    def packet(self, wire):
        packet = Packet()
        packet.read_from(wire)
        return packet

    def test_the_approved_handset_is_answered_first_and_a_visitors_reply_waits_for_it(self):
        from mesh_edge import features
        # Both write within a second of each other.
        self.says("help")
        start = len(self.native.radio.wires)
        self.approved_says("help")
        self.assertEqual(self.pump(), ["dm"])
        self.now += 2
        self.session.drain()
        # The approved handset's reply is in its grace second. Nothing is sent to the visitor meanwhile.
        self.assertIsNotNone(self.session.pending_dm)
        self.assertEqual(self.texts(start), [])
        self.run_async(asyncio.sleep(REQUEST_GRACE_SECONDS + 0.01))
        self.session.drain()
        (mine,) = self.texts(start)
        self.assertEqual(bytes(mine.get_payload()[:2]), bytes([self.native.peer[0], self.native.sender[0]]))
        # Nor while that reply waits for its acknowledgement.
        self.session.drain()
        self.assertEqual(len(self.texts(start)), 1)
        self.received_ack.clear()
        self.run_async(self.phone.process_received_packet(mine))
        self.run_async(asyncio.wait_for(self.received_ack.wait(), 3))
        self.assertEqual(self.pump(), ["ack"])
        self.session.drain()
        self.assertEqual(self.session.status()["last_delivery_state"], "ACKNOWLEDGED")
        # Then the visitor's goes out.
        (_, theirs) = self.texts(start)
        self.assertEqual(self.reads(theirs), features.visitor_help(self.governor.config))

    def test_the_stop_switch_and_the_operators_pause_end_replies_to_visitors(self):
        self.says("help")
        self.governor.kill()
        self.assertEqual(self.after(2), [])
        self.responder.arm()
        self.assertEqual(self.after(5), [])                 # arming again does not revive it
        self.assertEqual(self.today()["refused:kill switch"], 1)
        self.desk.pause(True)
        self.assertEqual(self.says("help"), ["visitors", "visitor"])
        self.assertEqual(self.after(5), [])
        self.assertEqual(self.session.status()["visitors"]["paused"], True)
        # The approved handset is answered while visitors are paused.
        self.assertIn("HELP", self.exchange(self.request("help"), session=self.session))
        self.desk.pause(False)
        self.now += 600
        self.says("help")
        (reply,) = self.after(2)
        self.assertIn("Send HELP and a topic", self.reads(reply))


class NamedVisitorRoundTrip(VisitorHarness):
    """Stage "named": one listed key is answered. Everybody else is worked out and not answered."""

    visitors = "named"

    def test_the_listed_handset_is_answered_and_another_persons_message_is_only_counted(self):
        from mesh_edge import features
        other_ack = asyncio.Event()
        other = self.handset(LocalIdentity(bytes(range(128, 160))), other_ack)
        other_key = other._identity.get_public_key().hex()
        self.assertEqual(self.says("help", other), ["visitors", "visitor"])
        self.assertEqual(self.after(5), [])
        self.assertEqual(self.after(60), [])
        today = self.today()
        self.assertEqual((today["would_answer"], today["would_welcome"]), (1, 1))
        self.assertNotIn("answered", today)
        # Nothing about that person reached the database, and the station would refuse a reply to them.
        before = self.stored()
        self.assertNotIn(other_key, before)
        self.assertEqual(self.db.execute("SELECT count(*) FROM visitor_known").fetchone()[0], 0)
        with self.assertRaises(ValueError):
            self.client.quote(other_key, "hello", self.now, request_id="ab" * 32, visitor=True)
        self.assertIsNone(pilot_events.visitor_grants(self.native.bridge, other_key))
        # The listed handset is answered.
        self.assertEqual(self.says("help"), ["visitors", "visitor"])
        (reply,) = self.after(2)
        self.assertEqual(self.reads(reply), features.visitor_help(self.governor.config))
        self.assertEqual(self.today()["answered"], 1)


class ShadowVisitorRoundTrip(VisitorHarness):
    """Stage "shadow": every message is worked out, and nothing is transmitted or kept."""

    visitors = "shadow"

    def test_a_message_is_worked_out_and_nothing_is_sent_or_stored(self):
        before = self.stored()
        start = len(self.native.radio.wires)
        for text in ("ping", "how busy is the mesh?", "reg"):
            self.assertEqual(self.says(text), ["visitors", "visitor"])
            self.assertEqual(self.after(5), [])
        self.assertEqual(self.after(120), [])
        self.assertEqual(self.texts(start), [])
        today = self.today()
        self.assertEqual((today["seen"], today["passed"], today["would_answer"], today["would_welcome"]), (3, 3, 3, 1))
        # On disk: the day's numbers, and nothing else changed.
        after = json.loads(self.stored())
        earlier = json.loads(before)
        self.assertEqual(len(after.pop("visitor_counts")), 4)
        earlier.pop("visitor_counts")
        self.assertEqual(after, earlier)
        # Neither end would let a reply through.
        key = self.visitor_key.hex()
        with self.assertRaises(ValueError):
            self.client.quote(key, "hello", self.now, request_id="ab" * 32, visitor=True)
        self.assertIsNone(pilot_events.visitor_grants(self.native.bridge, key))
        refused = self.run_async(self.native.worker.process(
            self.native.daemon, self.native.bridge,
            dict(operation="quote", timestamp=self.now, text="hello", companion_name="console",
                 request_id="ab" * 32, visitor=True), self.native.sender, self.visitor_key))
        self.assertEqual(refused, {"sent": False, "reason": "authenticated command unavailable"})
        # The approved handset is served as before.
        self.assertIn("HELP", self.exchange(self.request("help"), session=self.session))


class CountVisitorRoundTrip(VisitorHarness):
    """Stage "count": one number reaches the worker."""

    visitors = "count"

    def test_only_a_number_reaches_the_worker(self):
        start = len(self.native.radio.wires)
        self.assertEqual(self.says("ping", passed=False), [])
        self.assertEqual(self.says("help", passed=False), [])
        self.assertEqual(self.after(60), [])
        # The numbers travel with the next frame. Here that is the approved handset's own command.
        self.approved_says("help")
        self.assertEqual(self.pump(), ["visitors", "dm"])
        self.session.drain()
        self.assertEqual(self.today(), {"seen": 2})
        self.assertEqual(self.session.status()["visitors"]["negotiated"], "count")
        self.assertEqual(self.db.execute("SELECT count(*) FROM visitor_known").fetchone()[0], 0)
        self.assertNotIn(self.visitor_key.hex(), self.stored())
        self.run_async(asyncio.sleep(REQUEST_GRACE_SECONDS + 0.01))
        self.session.drain()
        # One text message was transmitted: the approved handset's reply.
        (mine,) = self.texts(start)
        self.assertEqual(bytes(mine.get_payload()[:2]), bytes([self.native.peer[0], self.native.sender[0]]))


class ReviewedDeploymentRoundTrip(PilotHarness):
    hold_policy = "EXPLICIT_HOLD"
    deployment_review = "Synthetic approval of deterministic service for one specific test key."

    def test_reviewed_single_participant_directed_response_with_native_ack(self):
        self.assertIn("Send HELP and a topic: LINK", self.exchange(self.request("HELP")))
        self.assertEqual(self.responder.status()["acknowledged_24h"], 1)
        self.assertEqual(self.commands.config.hold_policy, "EXPLICIT_HOLD")


class PersonalChannelRoundTrip(PilotHarness):
    dynamic_watches = True

    def setUp(self):
        super().setUp()
        session = PilotSession(self.client, self.responder, self.commands.collect, wywo=self.commands.wywo)
        session.connected, session.generation = True, 1
        session.available_channels = sorted(self.client.wywo_available)
        session.drain()
        self.session = session

    def ask(self, text, *, immediate=False):
        self.now += 179
        event = self.request(text)
        return event, self.exchange(event, session=self.session, immediate=immediate)

    def broadcast(self, text, sender, *, accepted, channel="#testing"):
        self.now += 1
        packet = PacketBuilder.create_group_datagram(
            channel, self.phone._identity, text, sender,
            [{"name": channel, "secret": pilot_events._public_key(channel).hex()}], self.now,
        )
        self.receive(packet, expect_event=accepted)
        if accepted:
            event = self.frame()
            self.assertEqual(event["packet_id"], packet.calculate_packet_hash().hex())
            self.session.events.put_nowait((self.session.generation, time.monotonic(), event))
            self.session.drain()
            return event

    def test_negotiated_personal_watch_and_trial_from_radio_to_inbox(self):
        ask, broadcast = self.ask, self.broadcast
        channel = "#testing"
        self.assertIn("YES", ask("REG")[1])
        ask("YES", immediate=True)
        self.assertEqual(self.sub.watching, {self.channel})
        challenge, prompt = ask("WYWO TEST #testing")
        marker = f"@[Tester] WYWO {challenge['trial_token']}"
        self.assertIn(marker, prompt)
        broadcast("@[Tester] !hold before opt-in", "Neighbor", accepted=False)
        broadcast(marker, "Tester", accepted=True)
        broadcast(marker, "Tester", accepted=False)
        self.assertEqual(self.commands.aggregates()["held"], 1)
        self.assertIn("#testing", ask("?")[1])
        self.assertEqual(self.commands.aggregates()["held"], 0)

        self.assertIn(channel, ask("WYWO ADD #testing")[1])
        self.assertEqual(self.sub.watching, {self.channel, channel})
        self.assertEqual(self.client.wywo_watching, self.sub.watching)
        self.assertIn(channel, ask("WYWO CHANNELS")[1])
        # This station holds every mention of the person, so the channel they added needs no marker.
        broadcast("@[Tester] ordinary mention received after opt-in", "Neighbor", accepted=True)
        broadcast("@[Tester] !nohold kept out", "Neighbor", accepted=False)
        self.assertEqual(self.commands.aggregates()["held"], 1)
        ask("WYWO DELETE #testing", immediate=True)
        self.assertEqual(self.sub.watching, {self.channel})
        self.assertEqual(self.client.wywo_watching, self.sub.watching)
        broadcast("@[Tester] !hold after opt-out", "Neighbor", accepted=False)
        self.assertIn("received after opt-in", ask("?")[1])
        self.assertEqual(self.commands.aggregates()["held"], 0)

    def test_all_posts_follow_confirmed_consent_from_public_frame_to_directed_inbox(self):
        self.ask("REG")
        self.ask("YES", immediate=True)
        self.ask("WYWO ADD #testing")
        self.assertEqual(self.sub.all_post_watching, set())
        self.assertIn("Save all posts", self.ask("WYWO ALL")[1])
        self.broadcast("still waiting for consent", "Local label", accepted=False)
        self.ask("YES", immediate=True)
        self.assertEqual(self.sub.all_post_watching, {self.channel, "#testing"})
        self.broadcast("do not collect !nohold", "Local label", accepted=False)
        event = self.broadcast("evening net at seven", "Local label", accepted=True)
        self.assertTrue(event["all_posts"])
        self.assertEqual(event["watch_owner"], self.native.peer.hex())
        self.assertNotIn("public_key", event)
        self.assertEqual(self.commands.aggregates()["held"], 1)
        self.ask("WYWO MENTIONS", immediate=True)
        self.assertEqual(self.sub.all_post_watching, set())
        self.broadcast("subsequent ordinary post", "Local label", accepted=False)
        self.broadcast("@[Tester] !hold still watched", "Local label", accepted=True)
        answer = self.ask("?")[1]
        self.assertIn("#testing post (Local label)", answer)
        self.assertIn("evening net at seven", answer)
        self.assertEqual(self.commands.aggregates()["held"], 1)


class TestingChannelRoundTrip(PilotHarness):
    hold_policy = "EXPLICIT_HOLD"

    def test_testing_channel_challenge_delivers_only_the_authorized_post(self):
        challenge = self.request("WYWO TEST #testing")
        prompt = self.exchange(challenge)
        token = challenge["trial_token"]
        self.assertRegex(token, r"^[0-9a-f]{16}$")
        body = f"@[Tester] WYWO {token}"
        self.assertIn(body, prompt)

        def group_packet(text, sender="Tester"):
            return PacketBuilder.create_group_datagram(
                self.trial_channel,
                self.phone._identity,
                text,
                sender,
                [
                    {
                        "name": self.trial_channel,
                        "secret": pilot_events._public_key(self.trial_channel).hex(),
                    }
                ],
                self.now,
            )

        self.receive(group_packet(body + " extra"), expect_event=False)
        self.receive(group_packet(body, sender="Someone else"), expect_event=False)
        self.assertEqual(self.commands.aggregates()["held"], 0)
        packet = group_packet(body)
        self.receive(packet)
        event = self.frame()
        self.assertEqual(event["packet_id"], packet.calculate_packet_hash().hex())
        self.assertEqual(
            (event["channel"], event["text"], event["sender"]),
            ("#testing", body, "Tester"),
        )
        self.assertEqual(self.commands.collect(event), "held")
        self.receive(packet, expect_event=False)
        # A fresh packet with the published token has a different logical hash.
        self.now += 1
        self.receive(group_packet(body), expect_event=False)
        self.assertNotEqual(self.commands.collect(event), "held")
        self.assertEqual(self.commands.aggregates()["held"], 1)
        self.assertEqual(self.commands.aggregates()["registrations"], 0)
        self.assertFalse(self.db.execute("SELECT 1 FROM subscriptions").fetchone())
        self.assertEqual(self.responder.status()["attempts_24h"], 1)

        def check_reserved():
            item = self.db.execute("SELECT state,body FROM held_messages").fetchone()
            self.assertEqual(tuple(item), ("IN_FLIGHT", body))

        text = self.exchange(self.request("?"), before_ack=check_reserved)
        self.assertIn("#testing", text)
        self.assertIn(body, text)
        self.assertEqual(self.commands.aggregates()["held"], 0)
        self.assertEqual(self.responder.status()["acknowledged_24h"], 2)
        self.assertNotEqual(self.commands.collect(event), "held")


if __name__ == "__main__":
    unittest.main()
