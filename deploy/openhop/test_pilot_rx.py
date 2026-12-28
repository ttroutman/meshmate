"""Offline receive-path tests against the staged G3 openHop source and synthetic identities."""

import asyncio
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from openhop_core.companion.models import Contact
from openhop_core.protocol import LocalIdentity, Packet, PacketBuilder
from openhop_core.protocol.constants import (
    PAYLOAD_TYPE_ACK, PAYLOAD_TYPE_MULTIPART, PAYLOAD_TYPE_PATH, TXT_TYPE_CLI_DATA, TXT_TYPE_SIGNED_PLAIN,
)
from repeater.companion.bridge import RepeaterCompanionBridge
from repeater.packet_router import _deliver_received as deliver_received
from repeater.web.pilot_events import Subscription
from repeater.web.pilot_events import _public_key
from repeater.web.pilot_events import visitor_grants
from openhop_core.node.dispatcher import Dispatcher


class Frame(bytes):
    pass


class ReceiveTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.peer = LocalIdentity(bytes(range(32)))
        self.station = LocalIdentity(bytes(reversed(range(32))))
        self.counter = 1800000000

        self.injected = []

        async def memory_only_injector(packet, *args, **kwargs):
            self.injected.append(packet)
            return True

        self.injector = memory_only_injector
        self.bridge = RepeaterCompanionBridge(self.station, memory_only_injector)
        self.bridge.contacts.add(Contact(public_key=self.peer.get_public_key(), out_path_len=0))
        self.origin = RepeaterCompanionBridge(self.peer, memory_only_injector)
        self.origin.contacts.add(Contact(public_key=self.station.get_public_key(), out_path_len=0))
        self.dispatcher = Dispatcher(
            SimpleNamespace(
                get_last_snr=lambda: 99, get_last_rssi=lambda: -2, set_rx_callback=lambda cb: None
            )
        )
        self.policy = dict(
            mode="commands-v1",
            live_commands=True,
            channels=["Public", "#austin", "#sanantonio"],
            alias="Alex",
        )
        await self.subscribe(self.policy)
        self.dispatcher.register_fallback_handler(
            lambda packet: deliver_received(self.bridge, packet)
        )

    async def subscribe(self, policy, *, shadow=False, live=None, watches=False, all_posts=False, welcome=False,
                        visitors=None, visitor_wywo=False):
        if hasattr(self, "sub"):
            await self.sub.detach()
        self.sub = Subscription(
            self.bridge,
            self.peer.get_public_key().hex(),
            self.station.get_public_key().hex(),
            lambda: True,
            self.dispatcher,
            policy,
            linktest_shadow=shadow, linktest_live=live, wywo_watches=watches, wywo_all_posts=all_posts, welcome=welcome,
            visitors=visitors, visitor_wywo=visitor_wywo,
        )
        await self.sub.attach()

    async def asyncTearDown(self):
        await self.sub.detach()

    def dm(self, command):
        self.counter += 1
        proxy = self.origin.contacts.get_proxy_by_key(self.station.get_public_key())
        return PacketBuilder.create_text_message(
            contact=proxy, local_identity=self.peer, message=command, timestamp=self.counter
        )[0]

    def group(self, name, text, slot, secret):
        self.counter += 1
        self.bridge.set_channel(slot, name, secret)
        return PacketBuilder.create_group_datagram(
            name, self.peer, text, "Joe", [{"name": name, "secret": secret.hex()}], self.counter
        )

    def public_test_packet(self, name, key, text):
        # Build on the synthetic sender; leave every receiving channel slot alone.
        self.counter += 1
        return PacketBuilder.create_group_datagram(name, self.peer, text, "Joe",
                                                   [{"name": name, "secret": key}], self.counter)

    async def arrive(self, packet, metrics=(-92.0, -3.75)):
        data = Frame(packet.write_to())
        data.edge_rx_metrics = metrics
        await self.dispatcher._process_received_packet(data)
        await asyncio.sleep(0.005)  # TXT handler schedules publication on its own task.

    async def receive(self, packet, metrics=(-92.0, -3.75)):
        await self.arrive(packet, metrics)
        return self.sub.queue.get_nowait() if not self.sub.queue.empty() else None

    async def test_connecting_restores_a_lost_rule_for_a_full_contact_list(self):
        for before, after in ((0, 3), (1, 3), (30, 31), (31, 31)):
            with self.subTest(before=before):
                self.bridge.prefs.autoadd_config = before
                with patch.object(self.bridge, "_save_prefs") as stored:
                    await self.subscribe(self.policy)
                self.assertEqual(self.bridge.get_autoadd_config(), after)
                stored.assert_not_called()

    async def test_a_newcomer_is_saved_although_the_contact_list_is_full(self):
        def handset(number):
            return LocalIdentity(bytes([number]) * 32)

        async def saved_after_advert(number):
            await self.arrive(PacketBuilder.create_advert(handset(number), f"new {number}"))
            return self.bridge.contacts.get_by_key(handset(number).get_public_key()) is not None

        self.bridge.contacts.add(Contact(public_key=handset(40).get_public_key(), adv_type=1, lastmod=1))
        self.bridge.contacts._max_contacts = self.bridge.contacts.get_count()
        self.bridge.set_autoadd_config(0)
        self.assertFalse(await saved_after_advert(41))
        await self.subscribe(self.policy)
        self.assertTrue(await saved_after_advert(42))
        self.assertIsNone(self.bridge.contacts.get_by_key(handset(40).get_public_key()))

    # ------------------------------------------------------------------ people the station has not approved

    def person(self, number, name=""):
        """Somebody else: an identity the station's companion holds as a contact, and that can write to it."""
        identity = LocalIdentity(bytes([number]) + bytes(range(31)))
        self.bridge.contacts.add(Contact(public_key=identity.get_public_key(), out_path_len=0, name=name))
        origin = RepeaterCompanionBridge(identity, self.injector)
        origin.contacts.add(Contact(public_key=self.station.get_public_key(), out_path_len=0))
        return identity, origin

    def dm_from(self, person, text, *, flood=None):
        identity, origin = person
        self.counter += 1
        proxy = origin.contacts.get_proxy_by_key(self.station.get_public_key())
        packet = PacketBuilder.create_text_message(
            contact=proxy, local_identity=identity, message=text, timestamp=self.counter
        )[0]
        if flood is not None:
            packet.header = (packet.header & ~3) | 1
            packet.set_path(flood)
        return packet

    async def visitors(self, stage, keys=None):
        policy = self.policy | {"linktest_live": "dm", "name": "Sample Station", "visitors": stage}
        if keys is not None:
            policy["visitor_keys"] = keys
        # What the worker names when it connects: the stage, and with the named stage its keys.
        from repeater.web.visitor_events import scope
        await self.subscribe(policy, live="dm", visitors=scope(stage, keys or []))
        # The stream registers its connection, and a reply finds the visitor's opportunities
        # through that registration (visitor_grants). These tests attach without a stream.
        from repeater.web import pilot_events
        slot = (id(self.bridge), self.peer.get_public_key().hex())
        pilot_events._sessions[slot] = self.sub
        self.addCleanup(pilot_events._sessions.pop, slot, None)
        return self.sub.visitors

    async def test_visitors_exist_only_when_the_policy_and_the_worker_name_the_same_stage(self):
        stranger = self.person(64)
        key = stranger[0].get_public_key().hex()
        # As commissioned until now: no stage. A message from another contact reaches nothing here.
        self.assertIsNone(self.sub.visitors)
        self.assertIsNone(await self.receive(self.dm_from(stranger, "help")))
        policy = self.policy | {"linktest_live": "dm", "name": "Sample Station"}
        for stage, asked in (("open", None), ("open", "shadow"), ("off", "open"), ("off", "off"), ("shadow", True),
                             ("count", "COUNT"), (None, "open")):
            staged = policy | ({"visitors": stage} if stage else {})
            await self.subscribe(staged, live="dm", visitors=asked)
            self.assertIsNone(self.sub.visitors, (stage, asked))
            self.assertIsNone(await self.receive(self.dm_from(stranger, "help")))
            self.assertIsNone(visitor_grants(self.bridge, key))
        # Never on the earlier, narrower command scope.
        legacy = {k: v for k, v in self.policy.items() if k != "live_commands"} | {"visitors": "open"}
        await self.subscribe(legacy, visitors="open")
        self.assertIsNone(self.sub.visitors)
        # The named stage is agreed with its list of keys. A worker that names the stage alone,
        # or holds another list, gets no visitors at all, and its connection is not ended later
        # by a message it would have judged differently from the station.
        from repeater.web.visitor_events import scope
        other = self.person(128)[0].get_public_key().hex()
        named = policy | {"visitors": "named", "visitor_keys": [key]}
        for asked in ("named", scope("named", [other]), scope("named", [key, other]), scope("named", []), "named:"):
            await self.subscribe(named, live="dm", visitors=asked)
            self.assertIsNone(self.sub.visitors, asked)
            self.assertIsNone(await self.receive(self.dm_from(stranger, "help")))
        await self.subscribe(named, live="dm", visitors=scope("named", [key]))
        self.assertEqual((self.sub.visitors.stage, self.sub.visitors.keys), ("named", frozenset({key})))
        self.assertEqual(scope("named", [other, key]), scope("named", [key, other]))
        self.assertEqual([scope(stage, []) for stage in ("count", "shadow", "open", "off", "everyone")],
                         ["count", "shadow", "open", None, None])
        self.assertIsNone(scope("named", key))
        # Keys that do not fit the stage are refused outright.
        peer, station = self.peer.get_public_key().hex(), self.station.get_public_key().hex()
        for stage, keys in (("named", []), ("named", [peer]), ("named", [station]), ("named", [key[:12]]),
                            ("named", [key, key]), ("named", [f"{n:02x}" * 32 for n in range(1, 6)]),
                            ("open", [key]), ("shadow", [key]), ("count", [key])):
            with self.subTest(stage=stage, keys=keys), self.assertRaises(ValueError):
                Subscription(self.bridge, peer, station, lambda: True, self.dispatcher,
                             policy | {"visitors": stage, "visitor_keys": keys}, linktest_live="dm",
                             visitors=scope(stage, keys))
        # The approved handset is served as before throughout.
        self.assertEqual((await self.receive(self.dm("help")))["type"], "dm")

    async def test_visitor_wywo_needs_matching_policy_worker_and_eligible_sender(self):
        from repeater.web.visitor_events import scope
        person, other = self.person(64, "River"), self.person(128, "Creek")
        key, other_key = person[0].get_public_key().hex(), other[0].get_public_key().hex()
        policy = self.policy | dict(name="Sample Station", visitors="open", visitor_wywo=True)
        for change, requested, watches in (({}, False, True), ({"visitor_wywo": False}, True, True),
                                           ({"visitor_wywo": 1}, True, True), ({}, True, False),
                                           ({"visitors": "shadow"}, True, True),
                                           ({"hold_policy": "DISABLED"}, True, True)):
            await self.subscribe(policy | change, visitors=change.get("visitors", "open"),
                                 watches=watches, visitor_wywo=requested)
            self.assertFalse(self.sub.visitor_wywo)
            self.assertNotIn("alias", await self.receive(self.dm_from(person, "reg")))
            with self.assertRaises(ValueError):
                await self.sub.update_watches(self.sub.watch_session, [], visitor_watches={key: ["Public"]})

        await self.subscribe(policy | dict(visitors="named", visitor_keys=[key]), visitors=scope("named", [key]),
                             watches=True, visitor_wywo=True)
        self.assertTrue(self.sub.visitor_wywo)
        event = await self.receive(self.dm_from(other, "reg"))
        self.assertTrue(event["shadow"])
        self.assertNotIn("alias", event)
        event = await self.receive(self.dm_from(person, "wywo add #" + "a" * 31))
        self.assertEqual((event["alias"], event["text"]), ("River", "WYWO ADD #" + "a" * 31))
        for bad in ([], {key: "Public"}, {key: ["Public", "Public"]}, {key: ["private"]},
                    {key[:24]: ["Public"]}, {self.sub.peer: []}, {self.sub.station: []}, {other_key: []},
                    {f"{n:064x}": [] for n in range(65)}):
            with self.assertRaises(ValueError):
                await self.sub.update_watches(self.sub.watch_session, [], visitor_watches=bad)
        self.assertEqual(self.sub.visitor_watches, {})

    async def test_visitor_mentions_use_only_the_current_unique_contact_and_its_watches(self):
        person, other = self.person(64, "River"), self.person(128, "Creek")
        key, other_key = person[0].get_public_key().hex(), other[0].get_public_key().hex()
        policy = self.policy | dict(name="Sample Station", visitors="open", visitor_wywo=True,
                                    trial_channel="#testing", hold_policy="APPROVED_MENTIONS",
                                    community_review="reviewed")
        await self.subscribe(policy, visitors="open", visitor_wywo=True, watches=True, all_posts=True)
        for slot, name in enumerate(("Public", "#austin", "#testing", "#private")):
            self.bridge.set_channel(slot, name, _public_key(name) if slot != 3 else b"x" * 16)

        async def post(name, text, *, metrics=(-85, 3)):
            return await self.receive(self.public_test_packet(name, _public_key(name).hex(), text), metrics)

        self.assertIsNone(await post("Public", "@[River] before signup"))
        self.assertEqual((await self.receive(self.dm_from(person, "reg")))["alias"], "River")
        watches = {key: ["Public", "#testing", "#private"], other_key: ["#austin"]}
        result = await self.sub.update_watches(self.sub.watch_session, ["#austin"], [], watches)
        self.assertEqual(result["watching"], ["#austin"])
        self.assertEqual(result["visitor_watches"], {key: ["#testing", "Public"], other_key: ["#austin"]})
        for name, text in (("Public", "before @[River]"), ("Public", "unaddressed"), ("Public", "@[Alex] owner"),
                           ("Public", "@[Creek] wrong watch"), ("#austin", "@[River] wrong watch"),
                           ("Public", "@[River] @[Creek] both"), ("Public", "@[River] opt out !nohold"),
                           ("#testing", "@[River] WYWO 0123456789abcdef"), ("#private", "@[River] private")):
            self.assertIsNone(await post(name, text), (name, text))
        self.assertIsNone(await post("Public", "@[River] synthetic", metrics=None))
        mention = await post("#testing", "@[RIVER], try the ridge.")
        self.assertEqual((mention["visitor_key"], mention["visitor_alias"], mention["public_key"],
                          mention["recipient_key"]), (key, "River", self.sub.peer, self.sub.station))
        self.assertTrue({"trial_token", "all_posts", "watch_owner"}.isdisjoint(mention))
        self.assertNotIn("visitor_key", await post("#austin", "@[Alex] approved"))
        # An approved all-post watch and a visitor mention can apply to the same reception.
        await self.sub.update_watches(self.sub.watch_session, ["#austin"], ["#austin"], watches)
        owner = await post("#austin", "@[Creek] hello")
        self.assertTrue(owner["all_posts"])
        self.assertNotIn("visitor_key", owner)
        visitor = self.sub.queue.get_nowait()
        self.assertEqual((visitor["visitor_key"], visitor["packet_id"]), (other_key, owner["packet_id"]))
        self.assertNotIn("all_posts", visitor)
        self.assertTrue((await post("#austin", "unaddressed post"))["all_posts"])
        self.assertTrue(self.sub.queue.empty())

        # Ambiguity even outside the watch list invalidates the contact. A change of
        # name, removal or later re-use of the name never transfers that person's key.
        impostor = self.person(192, "river")
        self.assertNotIn("alias", await self.receive(self.dm_from(person, "yes")))
        self.assertIsNone(await post("Public", "@[River] ambiguous"))
        self.bridge.contacts.remove(impostor[0].get_public_key())
        self.assertEqual((await post("Public", "@[River] clear"))["visitor_key"], key)
        for name in ("alex", "Sample Station", " Bad ", "Bad]", ""):
            self.bridge.contacts.update(Contact(public_key=bytes.fromhex(key), out_path_len=0, name=name))
            self.assertNotIn("alias", await self.receive(self.dm_from(person, "reg")), name)
        self.bridge.contacts.remove(bytes.fromhex(key))
        self.person(193, "River")
        self.assertIsNone(await post("Public", "@[River] changed identity"))
        await self.sub.update_watches(self.sub.watch_session, [], [], {})
        self.assertIsNone(await post("#austin", "@[Creek] left"))

    async def test_visitor_mentions_respect_explicit_hold_and_leave_room_in_the_queue(self):
        person = self.person(64, "River")
        key = person[0].get_public_key().hex()
        policy = self.policy | dict(name="Sample Station", visitors="open", visitor_wywo=True)
        await self.subscribe(policy, visitors="open", visitor_wywo=True, watches=True)
        self.bridge.set_channel(1, "#austin", _public_key("#austin"))
        await self.sub.update_watches(self.sub.watch_session, [], visitor_watches={key: ["#austin"]})
        self.assertIsNone(await self.receive(self.group("#austin", "@[River] no marker", 1, _public_key("#austin"))))
        for n in range(6):
            await self.arrive(self.group("#austin", f"@[River] !hold {n}", 1, _public_key("#austin")))
        self.assertEqual(self.sub.queue.qsize(), 4)
        await self.arrive(self.dm("help"))
        self.assertEqual(self.sub.queue.qsize(), 5)
        self.assertFalse(self.sub.overflow.is_set())

    async def test_count_stage_tells_the_worker_a_number_and_nothing_else(self):
        ingress = await self.visitors("count")
        self.dispatcher.dedupe_enabled = False
        first, second = self.person(64), self.person(128)
        packet = self.dm_from(first, "help", flood=b"")
        self.assertIsNone(await self.receive(packet))
        # Another copy of one message, by another route, is the same message.
        copy = Packet()
        copy.read_from(packet.write_to())
        copy.set_path(bytes.fromhex("0d"))
        self.assertIsNone(await self.receive(copy))
        self.assertIsNone(await self.receive(self.dm_from(second, "what is the weather where you are today?")))
        self.assertEqual(ingress.take(), {"seen": 2, "passed": 0, "limited": 0})
        self.assertIsNone(ingress.take())
        # Nobody is remembered, no reception is kept, and nobody can be answered.
        self.assertEqual(ingress.people, {})
        wire = Frame(packet.write_to())
        wire.edge_rx_metrics = (-92.0, -3.75)
        self.sub.on_raw(packet, wire, {})
        self.assertEqual(self.sub.receptions, {})
        for person in (first, second):
            self.assertIsNone(visitor_grants(self.bridge, person[0].get_public_key().hex()))
        self.assertFalse(ingress.replies)
        # The approved handset's commands arrive as before.
        self.assertEqual((await self.receive(self.dm("help")))["type"], "dm")
        self.assertIsNone(ingress.take())

    async def test_shadow_stage_passes_each_message_and_opens_no_reply(self):
        ingress = await self.visitors("shadow")
        person = self.person(64)
        key, station = person[0].get_public_key().hex(), self.station.get_public_key().hex()
        event = await self.receive(self.dm_from(person, "ping", flood=bytes.fromhex("12ab")))
        self.assertEqual((event["type"], event["text"], event["public_key"], event["recipient_key"]),
                         ("visitor", "LLM PING", key, station))
        self.assertIs(event["shadow"], True)
        self.assertIs(event["verified"], True)
        observation = event["observation"]
        self.assertEqual((observation["public_key"], observation["route"], observation["hops"],
                          observation["snr_db"], observation["rssi_dbm"], observation["path_hashes"]),
                         (key, "relayed", 2, -3.75, -92, ["12", "ab"]))
        self.assertEqual((observation["source"], observation["verified"]), ("sx1262_rx", True))
        self.assertEqual(observation["reception_id"], event["reception_id"])
        self.assertEqual({event["request_id"], event["packet_id"], observation["request_id"],
                          observation["packet_id"]}, {event["request_id"]})
        # No opportunity to reply exists anywhere: not under their key, not among the approved handset's.
        self.assertNotIn("follow_ups", event)
        self.assertIsNone(visitor_grants(self.bridge, key))
        self.assertIsNone(ingress.grants_for(key))
        self.assertFalse(ingress.people[key]["grants"].open())
        self.assertIsNone(self.sub.grants.available(event["request_id"]))
        self.assertIsNone(self.sub.bot_dm_grants.available(event["request_id"]))
        # A command arrives by its name, without the route it does not need. A longer message
        # arrives as a question, and only its first 80 characters.
        named = await self.receive(self.dm_from(person, "Help", flood=bytes.fromhex("12ab")))
        self.assertEqual((named["text"], named["shadow"]), ("HELP", True))
        self.assertNotIn("path_hashes", named["observation"])
        self.assertNotIn("question", named)
        asked = await self.receive(self.dm_from(person, "how well do you hear me from the ridge? " + "x" * 80))
        self.assertEqual(asked["text"], "LLM ASK")
        self.assertEqual(asked["question"], ("how well do you hear me from the ridge? " + "x" * 80)[:80])
        # A link test or a question is answered from the reception of that very message.
        # Without the radio's own reading of it, it is not passed. A command is.
        await self.dispatcher._process_received_packet(bytes(self.dm_from(person, "ping").write_to()))
        await asyncio.sleep(0.005)
        self.assertTrue(self.sub.queue.empty())
        await self.dispatcher._process_received_packet(bytes(self.dm_from(person, "mesh").write_to()))
        await asyncio.sleep(0.005)
        bare = self.sub.queue.get_nowait()
        self.assertEqual(bare["text"], "MESH")
        self.assertNotIn("observation", bare)
        self.assertEqual(ingress.take(), {"seen": 5, "passed": 4, "limited": 0})
        # The approved handset's commands arrive as before, with their opportunity.
        mine = await self.receive(self.dm("help"))
        self.assertEqual(mine["type"], "dm")
        self.assertIsNotNone(self.sub.grants.claim(mine["request_id"]))

    async def test_open_stage_gives_a_message_its_reply_under_the_senders_own_key(self):
        from repeater.web.pilot_requests import VISITOR_FOLLOW_UPS, follow_up_id
        ingress = await self.visitors("open")
        first, second = self.person(64), self.person(128)
        a, b = first[0].get_public_key().hex(), second[0].get_public_key().hex()
        hello = await self.receive(self.dm_from(first, "help"))
        self.assertEqual((hello["type"], hello["text"], hello["public_key"], hello["follow_ups"]),
                         ("visitor", "HELP", a, VISITOR_FOLLOW_UPS))
        self.assertNotIn("shadow", hello)
        grants = visitor_grants(self.bridge, a)
        self.assertIs(grants, ingress.grants_for(a))
        self.assertIsNotNone(grants.available(hello["request_id"]))
        follow = [follow_up_id(hello["request_id"], n) for n in range(1, VISITOR_FOLLOW_UPS + 1)]
        self.assertTrue(all(grants.available(value) and grants.is_follow_up(value) for value in follow))
        self.assertIsNone(grants.available(follow_up_id(hello["request_id"], VISITOR_FOLLOW_UPS + 1)))
        # Nothing of it is among the approved handset's opportunities, or under anybody else's key.
        self.assertIsNone(self.sub.grants.available(hello["request_id"]))
        self.assertIsNone(self.sub.bot_dm_grants.available(hello["request_id"]))
        self.assertIsNone(visitor_grants(self.bridge, b))
        other = await self.receive(self.dm_from(second, "ping"))
        self.assertEqual((other["text"], other["public_key"]), ("LLM PING", b))
        theirs = visitor_grants(self.bridge, b)
        self.assertIsNot(theirs, grants)
        self.assertIsNone(theirs.available(hello["request_id"]))
        self.assertIsNone(grants.available(other["request_id"]))
        # The approved handset and the station itself are never visitors.
        for key in (self.peer.get_public_key().hex(), self.station.get_public_key().hex(), "f0" * 32, a[:12]):
            self.assertIsNone(visitor_grants(self.bridge, key))
        # Anything new from a person withdraws what was left of their welcome. Each message
        # keeps its own reply, and the same person is given no second set within ten minutes.
        again = await self.receive(self.dm_from(first, "mesh"))
        self.assertNotIn("follow_ups", again)
        self.assertFalse(any(grants.available(value) for value in follow))
        self.assertIsNotNone(grants.available(hello["request_id"]))
        self.assertIsNotNone(grants.available(again["request_id"]))
        # A command that stores, deletes or asks for consent never carries follow-ups.
        third = self.person(192)
        for text in ("reg", "leave", "link on", "yes", "wywo all"):
            self.assertNotIn("follow_ups", await self.receive(self.dm_from(third, text)), text)
        self.assertEqual((await self.receive(self.dm_from(third, "hello?")))["follow_ups"], VISITOR_FOLLOW_UPS)
        # The approved handset is served as before, from its own table.
        mine = await self.receive(self.dm("help"))
        self.assertEqual(mine["type"], "dm")
        self.assertIsNone(grants.available(mine["request_id"]))
        self.assertIsNotNone(self.sub.grants.claim(mine["request_id"]))
        self.assertEqual(ingress.take(), {"seen": 9, "passed": 9, "limited": 0})
        # When the worker's connection ends, every opportunity ends with it.
        await self.sub.detach()
        self.assertIsNone(visitor_grants(self.bridge, a))
        self.assertIsNone(visitor_grants(self.bridge, b))

    async def test_named_stage_answers_the_listed_key_and_keeps_everybody_else_in_shadow(self):
        listed, other = self.person(64), self.person(128)
        a, b = listed[0].get_public_key().hex(), other[0].get_public_key().hex()
        ingress = await self.visitors("named", [a])
        event = await self.receive(self.dm_from(listed, "help"))
        self.assertNotIn("shadow", event)
        self.assertEqual(event["follow_ups"], 2)
        self.assertIsNotNone(visitor_grants(self.bridge, a).available(event["request_id"]))
        quiet = await self.receive(self.dm_from(other, "help"))
        self.assertIs(quiet["shadow"], True)
        self.assertNotIn("follow_ups", quiet)
        self.assertIsNone(visitor_grants(self.bridge, b))
        self.assertIsNone(ingress.grants_for(b))
        self.assertFalse(ingress.people[b]["grants"].open())

    async def test_the_stations_own_limits_drop_and_count_and_never_end_the_connection(self):
        from repeater.web import visitor_events
        self.assertEqual((visitor_events.PER_KEY, visitor_events.ALL_KEYS, visitor_events.WINDOW), (24, 72, 600))
        ingress = await self.visitors("open")
        people = [self.person(number) for number in (64, 100, 136, 172)]
        clock = self.enterContext(patch.object(visitor_events, "time", wraps=time))
        self.dispatcher.dedupe_enabled = False
        for i, start in enumerate((100, 150, 200)):
            clock.monotonic.return_value = start
            for index in range(23):
                event = await self.receive(self.dm_from(people[i], "help"))
                self.assertNotIn("request_retry_after", event)
                if i == 0:
                    clock.monotonic.return_value = 110
            if i == 2:
                # Both full. This radio waits 550 s even though a shared
                # slot will be free in 450 s. Round up the fraction.
                clock.monotonic.return_value = 250.25
            last = self.dm_from(people[i], "help")
            event = await self.receive(last)
            self.assertEqual(event["request_retry_after"], (590, 600, 550)[i])
            self.assertIs(type(event["request_retry_after"]), int)
            self.assertIsNone(await self.receive(last))  # A repeated copy adds no request.
            blocked = self.dm_from(people[i], "help")
            self.assertIsNone(await self.receive(blocked))
            grants = ingress.grants_for(event["public_key"])
            self.assertIsNone(grants.available(blocked.calculate_packet_hash().hex()))
            self.assertEqual(ingress.take(), {"seen": 25, "passed": 24, "limited": 1})
        # A fourth radio waits for the first shared slot, even without a prior request.
        key = people[3][0].get_public_key().hex()
        clock.monotonic.return_value = 699.99
        self.assertIsNone(await self.receive(self.dm_from(people[3], "help")))
        self.assertEqual(ingress.take(), {"seen": 1, "passed": 0, "limited": 1})
        self.assertNotIn(key, ingress.people)
        self.assertIsNone(visitor_grants(self.bridge, key))
        clock.monotonic.return_value = 700
        event = await self.receive(self.dm_from(people[3], "help"))
        self.assertEqual(event["request_retry_after"], 10)  # Only the shared limit is full.
        self.assertIsNone(await self.receive(self.dm_from(people[3], "help")))
        clock.monotonic.return_value = 710
        self.assertNotIn("request_retry_after", await self.receive(self.dm_from(people[3], "help")))
        self.assertFalse(self.sub.overflow.is_set())
        self.assertEqual((await self.receive(self.dm("help")))["type"], "dm")
        # Ingress counters are scoped to the stream. Reconnection starts a fresh window.
        self.assertIsNone(await self.receive(self.dm_from(people[2], "help")))
        restarted = await self.visitors("open")
        self.assertNotIn("request_retry_after", await self.receive(self.dm_from(people[2], "help")))
        self.assertEqual(restarted.take(), {"seen": 1, "passed": 1, "limited": 0})

    async def test_no_request_wait_disclosed_in_shadow_or_count(self):
        from repeater.web import visitor_events
        person = self.person(64)
        self.enterContext(patch.object(visitor_events, "PER_KEY", 1))
        for stage in ("shadow", "count"):
            ingress = await self.visitors(stage)
            event = await self.receive(self.dm_from(person, "help"))
            if stage == "count":
                self.assertIsNone(event)
            else:
                self.assertTrue(event["shadow"])
                self.assertNotIn("request_retry_after", event)
            self.assertIsNone(ingress.grants_for(person[0].get_public_key().hex()))

    async def test_a_visitors_message_gives_way_to_a_queue_the_worker_has_not_read(self):
        ingress = await self.visitors("open")
        people = [self.person(number) for number in (64, 100, 136, 172, 208)]
        for person in people[:4]:
            await self.arrive(self.dm_from(person, "help"))
        self.assertEqual(self.sub.queue.qsize(), 4)
        await self.arrive(self.dm_from(people[4], "help"))
        self.assertEqual(self.sub.queue.qsize(), 4)
        self.assertEqual(ingress.take(), {"seen": 5, "passed": 4, "limited": 1})
        self.assertIsNone(visitor_grants(self.bridge, people[4][0].get_public_key().hex()))
        # The approved handset's command still has its place, and the connection stays up.
        await self.arrive(self.dm("help"))
        self.assertEqual(self.sub.queue.qsize(), 5)
        self.assertFalse(self.sub.overflow.is_set())
        events = [self.sub.queue.get_nowait() for _ in range(5)]
        self.assertEqual([event["type"] for event in events], ["visitor"] * 4 + ["dm"])

    async def test_acknowledgements_of_visitor_replies_never_take_the_approved_handsets_places(self):
        from repeater.web import pilot_events
        await self.visitors("open")
        person, stranger = self.person(64), self.person(128)
        key, peer = person[0].get_public_key().hex(), self.peer.get_public_key().hex()
        await self.receive(self.dm_from(person, "help"))
        # More replies to visitors than the table holds are waiting for their acknowledgement.
        failures = pilot_events.ack_counts()["ack_registration_failures"]
        for tag in range(1, 40):
            self.assertEqual(bool(pilot_events.track_quote(self.bridge, key, tag)), tag <= 16)
        self.assertEqual(pilot_events.ack_counts()["ack_registration_failures"] - failures, 23)
        self.assertEqual(len(self.sub.visitor_tags), 16)
        self.assertEqual(self.sub.tags, {})
        # The approved handset still has every place of its own.
        for tag in range(101, 117):
            pilot_events.track_quote(self.bridge, peer, tag)
        self.assertEqual(len(self.sub.tags), 16)
        # Each acknowledgement reaches the worker once, whoever the reply was for.
        with patch("time.time", return_value=1800000001.25):
            for tag in (1, 101, 1, 39):
                self.sub.on_ack(tag)
        self.assertEqual([self.sub.queue.get_nowait() for _ in range(2)],
                         [{"type": "ack", "tag": 1, "visitor": True, "received_at": 1800000001.25},
                          {"type": "ack", "tag": 101, "received_at": 1800000001.25}])
        self.assertTrue(self.sub.queue.empty())
        # Even a full command queue leaves room for every registered receipt.
        for n in range(16):
            self.sub.put({"type": "dm", "order": n})
        self.assertEqual(sorted(self.sub.visitor_tags), list(range(2, 17)))
        self.assertIsNotNone(pilot_events.track_quote(self.bridge, key, 17))
        self.assertIsNotNone(pilot_events.track_quote(self.bridge, peer, 117))
        for tag in [*range(2, 18), *range(102, 118)]:
            self.sub.on_ack(tag)
        self.assertEqual(self.sub.queue.qsize(), 48)
        self.assertEqual(self.sub.visitor_tags, {})
        self.assertEqual(self.sub.tags, {})
        # A backlogged stream cannot accept new reservations until drained.
        self.assertIsNone(pilot_events.track_quote(self.bridge, key, 18))
        self.assertIsNone(pilot_events.track_quote(self.bridge, peer, 118))
        self.assertFalse(self.sub.overflow.is_set())
        for tag in [*range(2, 18), *range(102, 118)]:
            self.assertEqual(self.sub.queue.get_nowait()["tag"], tag)
        self.assertIsNotNone(pilot_events.track_quote(self.bridge, key, 18))
        self.assertIsNotNone(pilot_events.track_quote(self.bridge, peer, 118))
        for n in range(16):
            self.assertEqual(self.sub.queue.get_nowait(), {"type": "dm", "order": n})
        # A key that no message of its own opened anything for registers nothing.
        pilot_events.track_quote(self.bridge, stranger[0].get_public_key().hex(), 500)
        self.assertNotIn(500, self.sub.visitor_tags | self.sub.tags)

    async def test_ack_expiry_cancellation_and_queue_failure_are_bounded_and_scoped(self):
        from repeater.web import pilot_events
        import queue
        await self.visitors("open")
        person = self.person(64)
        key, peer = person[0].get_public_key().hex(), self.peer.get_public_key().hex()
        await self.receive(self.dm_from(person, "help"))
        old = pilot_events.track_quote(self.bridge, key, 22)
        self.assertIsNone(pilot_events.track_quote(self.bridge, peer, 22))
        pilot_events.release_ack(old)
        self.assertIsNotNone(pilot_events.track_quote(self.bridge, key, 22))
        pilot_events.release_ack(old)
        self.assertIn(22, self.sub.visitor_tags)
        drops = pilot_events.ack_counts()["ack_drops"]
        with patch.object(self.sub.queue, "put_nowait", side_effect=queue.Full):
            self.sub.on_ack(22)
        self.assertFalse(self.sub.overflow.is_set())
        self.assertEqual(pilot_events.ack_counts()["ack_drops"], drops + 1)
        for tag in range(1, 17):
            self.assertIsNotNone(pilot_events.track_quote(self.bridge, peer, tag))
        with patch.object(pilot_events, "time", monotonic=lambda: time.monotonic() + 181):
            self.assertIsNotNone(pilot_events.track_quote(self.bridge, peer, 23))
        self.sub.on_ack(1)
        self.assertTrue(self.sub.queue.empty())
        self.assertEqual(list(self.sub.tags), [23])

    async def test_follow_ups_are_given_to_a_bounded_number_of_messages_an_hour(self):
        from repeater.web import visitor_events
        await self.visitors("open")
        given = 0
        for number in range(visitor_events.FOLLOW_UP_GRANTS + 2):
            event = await self.receive(self.dm_from(self.person(32 + number), "help"))
            given += "follow_ups" in event
        self.assertEqual(given, visitor_events.FOLLOW_UP_GRANTS)
        self.assertNotIn("follow_ups", event)

    async def test_copies_of_a_visitors_flooded_message_are_answered_once_where_visitors_are_answered(self):
        # The daemon runs its dispatcher with duplicate filtering off, so every relayed copy
        # of a flood reaches the companion (see the test for the approved handset below).
        self.dispatcher.dedupe_enabled = False
        person = self.person(64)
        returns = {}
        for stage in (None, "shadow", "open"):
            if stage:
                await self.visitors(stage)
            before = len([p for p in self.injected if p.get_payload_type() == 8])
            base = self.dm_from(person, "help", flood=b"")
            events = []
            for path in (b"", bytes.fromhex("0d"), bytes.fromhex("a57e")):
                copy = Packet()
                copy.read_from(base.write_to())
                copy.set_path(path)
                event = await self.receive(copy)
                if event:
                    events.append(event)
            for _ in range(60):
                await asyncio.sleep(0.05)
            returns[stage] = len([p for p in self.injected if p.get_payload_type() == 8]) - before
            # However many copies arrive, the worker is told of one message.
            self.assertEqual(len(events), 1 if stage else 0, stage)
        # Where nobody new is answered, what the companion does with a stranger's message is
        # what it did before this stage existed. Where visitors are answered, one path return.
        self.assertEqual(returns["shadow"], returns[None])
        self.assertEqual(returns["open"], 1)
        self.assertGreaterEqual(returns[None], 1)

    async def test_live_channel_scope_and_same_frame_addressed_alive(self):
        policy = self.policy | {"linktest_live": "#bot", "name": "Sample Station"}
        for scope in ("dm", "#bot"):
            await self.subscribe(policy, live=scope)
            pkt = self.public_test_packet("#bot", _public_key("#bot"), "!@[Sample Station] alive")
            pkt.set_path(bytes.fromhex("12ab"))
            event = await self.receive(pkt)
            if scope == "dm":
                self.assertIsNone(event)
                continue
            self.assertEqual((event["type"], event["via"], event["text"], event["sender"]),
                             ("linktest_live", "channel", "LLM ALIVE", "Joe"))
            self.assertEqual(event["observation"]["path_hashes"], ["12", "ab"])
            self.assertEqual(event["observation"]["snr_db"], -3.75)
            self.assertNotIn("public_key", event)
            self.assertIsNone(self.sub.grants.claim(event["request_id"]))
            self.assertIsNone(self.sub.bot_dm_grants.claim(event["request_id"]))
            self.assertIsNotNone(self.sub.bot.claim_channel(event["request_id"], "@[Joe] Online."))
            self.assertIsNone(self.sub.bot.claim_channel(event["request_id"], "@[Joe] Online."))
        for bad in ("ping", "is anyone alive?", "@[Other] llm ping"):
            self.assertIsNone(await self.receive(self.public_test_packet("#bot", _public_key("#bot"), bad)))
        self.assertIsNone(await self.receive(self.public_test_packet("#bot", b"x"*16, "llm ping")))
        unknown = await self.receive(self.public_test_packet("#bot", _public_key("#bot"), "llm strange secret"))
        self.assertEqual(unknown["text"], "LLM HELP")
        self.assertNotIn("secret", str(unknown))
        await self.subscribe(policy | {"linktest_live":"dm"}, live="#bot")
        self.assertIsNone(self.sub.bot)

    async def test_queued_dm_cannot_become_a_route_trial_while_waiting(self):
        from repeater.web import pilot_requests

        ingress = await self.visitors("open")
        clock = self.enterContext(patch.object(pilot_requests, "time", wraps=time))
        for sender in ((self.peer, self.origin), self.person(64)):
            with self.subTest(approved=sender[0] is self.peer):
                # The DM arrives before the second receipt deadline. By grant
                # creation six seconds later (as for MULTI), both have elapsed.
                arrival = time.monotonic()
                clock.monotonic.return_value = arrival + 6
                dm = await self.receive(self.dm_from(sender, "HELP", flood=b"CD"))
                grants = (self.sub.grants if sender[0] is self.peer
                          else ingress.grants_for(sender[0].get_public_key().hex()))
                for offset in (-42, -17):
                    clock.monotonic.return_value = arrival + offset
                    grants.routes.sent(2, b"AB", SimpleNamespace(acknowledged=False), 20000)
                clock.monotonic.return_value = arrival + 6
                self.assertTrue(grants.routes.missed_twice(arrival + 6))
                self.assertEqual(grants.return_path(dm["request_id"]), (b"D", b"C"))
                self.assertFalse(grants.alternate(dm["request_id"], 2, b"AB"))

    async def test_live_multi_records_distinct_prefilter_routes_in_six_seconds(self):
        await self.subscribe(self.policy | {"linktest_live": "#bot", "name": "Sample Station"}, live="#bot")
        pkt = self.public_test_packet("#bot", _public_key("#bot"), "llm multi")
        for path in (b"", bytes.fromhex("1234"), bytes.fromhex("1234")):
            pkt.set_path(path)
            self.assertIsNone(await self.receive(pkt))
        await asyncio.sleep(6.05)
        result = self.sub.queue.get_nowait()
        self.assertEqual(result["routes"], [{"route": "direct", "hops": 0},
                                            {"route": "relayed", "hops": 2, "path_hashes":["12","34"]}])
        self.assertTrue(result["multi_complete"])
        self.assertEqual(result["text"], "LLM MULTI")
        self.assertIsNone(await self.receive(pkt))

    async def test_live_dm_scope_separate_grant_and_question_privacy(self):
        await self.subscribe(self.policy | {"linktest_live": "#bot", "name":"Sample Station"}, live="dm")
        for text, cmd in (("llm ping","LLM PING"), ("hello?","LLM ASK"), ("llm about","LLM ABOUT")):
            ev = await self.receive(self.dm(text))
            self.assertEqual((ev["type"],ev["via"],ev["text"]), ("linktest_live","dm",cmd))
            if cmd == "LLM ASK":
                self.assertEqual(ev["question"], "hello?")
            self.assertIsNone(self.sub.grants.claim(ev["request_id"]))
            self.assertIsNotNone(self.sub.bot_dm_grants.claim(ev["request_id"]))
        old = await self.receive(self.dm("HELP"))
        self.assertEqual(old["type"], "dm")
        self.assertIsNone(self.sub.bot_dm_grants.claim(old["request_id"]))
        self.assertIsNotNone(self.sub.grants.claim(old["request_id"]))

    async def test_tour_and_one_welcomed_first_message_may_be_answered_more_than_once(self):
        from repeater.web.pilot_requests import FOLLOW_UPS, follow_up_id
        grants = self.sub.grants

        def follow_ups(event):
            return [follow_up_id(event["request_id"], n) for n in range(1, FOLLOW_UPS + 1)]

        # No welcome was asked for: an ordinary command has its one reply.
        plain = await self.receive(self.dm("help"))
        self.assertNotIn("follow_ups", plain)
        self.assertFalse(any(grants.available(value) for value in follow_ups(plain)))
        tour = await self.receive(self.dm("Tour?"))
        self.assertEqual((tour["type"], tour["text"], tour["follow_ups"]), ("dm", "TOUR", FOLLOW_UPS))
        self.assertTrue(all(grants.available(value) and grants.is_follow_up(value) for value in follow_ups(tour)))
        self.assertIsNone(grants.claim(follow_up_id(tour["request_id"], FOLLOW_UPS + 1)))
        # Anything new from the person withdraws what was left of them. Each message keeps its own reply.
        after = await self.receive(self.dm("mesh"))
        self.assertNotIn("follow_ups", after)
        self.assertFalse(any(grants.available(value) for value in follow_ups(tour)))
        self.assertIsNotNone(grants.claim(tour["request_id"]))
        self.assertIsNotNone(grants.claim(after["request_id"]))

        # A welcome was asked for. A command that stores, deletes or consents does not use it up.
        await self.subscribe(self.policy | {"linktest_live": "#bot", "name": "Sample Station"}, live="dm", welcome=True)
        grants = self.sub.grants
        for text in ("reg", "?", "pause", "link on", "yes"):
            self.assertNotIn("follow_ups", await self.receive(self.dm(text)), text)
        self.assertTrue(self.sub.welcome)
        # A plain message is the first one welcomed. Its own reply is the link-test bot's, and
        # the follow-ups are command replies.
        packet = self.dm_from((self.peer, self.origin), "hello?", flood=bytes.fromhex("102030"))
        hello = await self.receive(packet)
        path = (b"\x30", b"\x20", b"\x10")
        self.assertEqual(self.sub.bot_dm_grants.return_path(hello["request_id"]), path)
        self.assertTrue(all(grants.return_path(value) == path for value in follow_ups(hello)))
        self.assertEqual((hello["type"], hello["text"], hello["follow_ups"]), ("linktest_live", "LLM ASK", FOLLOW_UPS))
        self.assertFalse(self.sub.welcome)
        self.assertTrue(all(grants.available(value) for value in follow_ups(hello)))
        self.assertFalse(any(self.sub.bot_dm_grants.available(value) for value in follow_ups(hello)))
        self.assertIsNotNone(self.sub.bot_dm_grants.claim(hello["request_id"]))
        # One welcome for one connection: the next plain message and the next command are ordinary.
        again = await self.receive(self.dm("hello again?"))
        self.assertNotIn("follow_ups", again)
        self.assertFalse(any(grants.return_path(value) for value in follow_ups(hello)))
        self.assertFalse(any(grants.available(value) for value in follow_ups(hello)))
        self.assertNotIn("follow_ups", await self.receive(self.dm("link")))

        # Without the full command set nothing is ever marked.
        await self.subscribe({k: v for k, v in self.policy.items() if k != "live_commands"}, welcome=True)
        self.assertFalse(self.sub.welcome)
        legacy = await self.receive(self.dm("help"))
        self.assertNotIn("follow_ups", legacy or {})

    async def test_native_directed_last_hop_not_attributed(self):
        ev = await self.receive(self.dm("link"))
        self.assertEqual(
            (ev["text"], ev["observation"]["route"], ev["observation"]["hops"]),
            ("LINK", "unknown", None),
        )
        self.assertEqual((ev["observation"]["rssi_dbm"], ev["observation"]["snr_db"]), (-92, -3.75))
        self.assertEqual(ev["observation"]["reception_id"], ev["reception_id"])

    async def test_negotiated_shadow_uses_this_authenticated_frame_without_grant(self):
        self.assertIsNone(await self.receive(self.dm("ping")))
        await self.subscribe(self.policy | {"name": "Sample Station"}, shadow=True)
        for verb in ("ping", "!LLM ping", "@[Sample Station] llm path", "path"):
            packet = self.dm(verb)
            packet.header = (packet.header & ~3) | 1
            packet.set_path(b"\xab\xcd")
            event = await self.receive(packet)
            self.assertEqual(event["type"], "linktest_shadow")
            self.assertEqual(event["text"], "LLM " + verb.split()[-1].upper())
            self.assertEqual(event["observation"]["path_hashes"], ["ab", "cd"])
            self.assertEqual(event["observation"]["packet_id"], event["request_id"])
            self.assertIsNone(self.sub.grants.claim(event["request_id"]))
            self.sub.shadow_pending.clear()  # Normally cleared by the SSE consumer.
        for body in ("@[Another Station] ping", "ping extra text", "llm health", "why?", "llm"):
            self.assertIsNone(await self.receive(self.dm(body)))
        await self.dispatcher._process_received_packet(bytes(self.dm("llm ping").write_to()))
        await asyncio.sleep(0.005)
        self.assertTrue(self.sub.queue.empty())
        normal = await self.receive(self.dm("HELP"))
        self.assertEqual(normal["type"], "dm")
        self.assertIsNotNone(self.sub.grants.claim(normal["request_id"]))

    async def test_shadow_ping_from_encrypted_frame_to_existing_edge_database(self):
        from mesh_edge.config import Config
        from mesh_edge.service import Platform
        from mesh_edge.storage import connect

        await self.subscribe(self.policy, shadow=True)
        packet = self.dm("llm ping")
        packet.header = (packet.header & ~3) | 1
        packet.set_path(bytes.fromhex("1234"))
        event = await self.receive(packet)
        key = self.peer.get_public_key().hex()
        config = Config(mode="SHADOW", users={key: "Tester"},
                        pilot_companion_key=self.station.get_public_key().hex())
        db = connect()
        self.addCleanup(db.close)
        platform = Platform(db, config, clock=lambda: event["received_at"], linktest_settings={})
        self.addCleanup(platform.worker.shutdown)
        platform.admin("linktest_history", {"operation": "enable", "public_key": key,
                                            "participant_consented": True})
        platform.linktest.native(event)
        row = platform.admin("linktest_status", {})["recent"][0]
        self.assertIn("SNR -3.75 dB is 34's signal, not yours", row["would_send"])
        self.assertEqual(row["rf_transmissions"], 0)
        self.assertIsNone(self.sub.grants.claim(event["request_id"]))
        history = platform.linktest.store.history(key, event["received_at"])
        self.assertEqual((history[0]["path_hashes"], history[0]["snr_db"]), (["12", "34"], -3.75))

    async def test_reading_carries_the_radio_modulation_label_when_the_driver_reports_one(self):
        from repeater.web.pilot_events import radio_profile

        self.assertNotIn("profile", (await self.receive(self.dm("LINK")))["observation"])
        radio = self.dispatcher.radio
        radio.spreading_factor, radio.bandwidth, radio.coding_rate = 7, 62500, 5
        self.assertEqual(radio_profile(self.dispatcher), "sx1262:sf7:bw62500:cr5")
        event = await self.receive(self.dm("LINK"))
        self.assertEqual(event["observation"]["profile"], "sx1262:sf7:bw62500:cr5")
        self.assertEqual(event["observation"]["snr_db"], -3.75)
        radio.spreading_factor = 99
        self.assertNotIn("profile", (await self.receive(self.dm("LINK")))["observation"])
        # The label is optional. A driver that cannot report its settings costs the label only.
        from types import SimpleNamespace

        class Unreadable:
            @property
            def spreading_factor(self):
                raise RuntimeError("radio not ready")

        self.assertIsNone(radio_profile(SimpleNamespace(radio=Unreadable())))
        self.assertIsNone(radio_profile(SimpleNamespace()))
        self.assertIsNone(radio_profile(None))
        # Both ways the driver may hold the coding rate give one label, and odd values give none.
        for stored, label in ((1, "sx1262:sf7:bw62500:cr5"), (8, "sx1262:sf7:bw62500:cr8"), (4, "sx1262:sf7:bw62500:cr8"),
                              (9, None), (5.0, None), (True, None)):
            self.assertEqual(radio_profile(SimpleNamespace(radio=SimpleNamespace(
                spreading_factor=7, bandwidth=62500.0, coding_rate=stored))), label, stored)

    async def test_native_flood_and_missing_measurements(self):
        for path, expected in ((b"", "direct"), (bytes([1, 2]), "relayed")):
            packet = self.dm("LINK PATH")
            packet.header = (packet.header & ~3) | 1
            packet.set_path(path)
            ev = await self.receive(packet, (None, None))
            self.assertEqual(
                (ev["observation"]["route"], ev["observation"]["hops"]), (expected, len(path))
            )
            self.assertIsNone(ev["observation"]["snr_db"])

    async def test_traversed_hashes_follow_authenticated_path_request_only(self):
        for width in (1, 2, 3):
            raw = bytes(range(1, 2 * width + 1))
            packet = self.dm("LINK PATH")
            packet.header = (packet.header & ~3) | 1
            packet.set_path(raw, ((width - 1) << 6) | 2)
            obs = (await self.receive(packet))["observation"]
            self.assertEqual(obs["hops"], 2)
            self.assertEqual(obs["path_hashes"], [raw[:width].hex(), raw[width:].hex()])
        packet = self.dm("LINK")
        packet.header = (packet.header & ~3) | 1
        packet.set_path(bytes.fromhex("1234"))
        self.assertNotIn("path_hashes", (await self.receive(packet))["observation"])
        self.assertNotIn("path_hashes", (await self.receive(self.dm("LINK PATH")))["observation"])

    async def test_competing_physical_copies_and_unmarked_input(self):
        p = self.dm("LINK")
        a, b = Packet(), Packet()
        a.read_from(p.write_to())
        b.read_from(p.write_to())
        for packet, metrics in ((a, (-94, 2)), (b, (-115, -13))):
            wire = Frame(packet.write_to())
            wire.edge_rx_metrics = metrics
            self.sub.on_raw(packet, wire, {})
        await deliver_received(self.bridge, b)
        await asyncio.sleep(0.005)
        ev = self.sub.queue.get_nowait()
        self.assertEqual(ev["observation"]["snr_db"], -13)
        self.assertNotEqual(ev["reception_id"], self.sub.receptions[id(a)][3]["reception_id"])
        await self.dispatcher._process_received_packet(bytes(self.dm("LINK ADVICE").write_to()))
        await asyncio.sleep(0.005)
        self.assertNotIn("observation", self.sub.queue.get_nowait())

    async def planned_acks(self, packet, *, marked=True):
        # Inspect exactly what the native handler schedules, including delay.
        handler = self.bridge._get_text_handler()
        with patch.object(handler, "_send_delayed_ack") as send:
            await self.arrive(packet, metrics=(-92, 2) if marked else None)
            return [(call.args[0], call.args[1]) for call in send.await_args_list]

    async def test_ack_hint_requires_a_physical_dm_from_the_authenticated_handset(self):
        await self.visitors("open")
        phone = (self.peer, self.origin)
        (path,) = await self.planned_acks(self.dm_from(phone, "HELP", flood=b"AB"))
        self.assertEqual(path[0].get_payload_type(), PAYLOAD_TYPE_PATH)
        self.assertIsNotNone(self.sub.last_relayed_dm)
        # A synthetic contact whose one-byte address matches the approved one.
        other = LocalIdentity((569).to_bytes(32, "little"))
        key = other.get_public_key()
        self.assertEqual(key[:1], self.peer.get_public_key()[:1])
        self.assertNotEqual(key, self.peer.get_public_key())
        self.bridge.contacts.add(Contact(public_key=key, out_path_len=0))
        for stranger in (self.person(64), (other, self.origin)):
            (receipt,) = await self.planned_acks(self.dm_from(stranger, "HELP"))
            self.assertEqual(receipt[0].get_path_hashes(), [])
        tampered = self.dm("HELP")
        tampered.payload[2] ^= 1
        self.assertEqual(await self.planned_acks(tampered), [])
        (unmarked,) = await self.planned_acks(self.dm("HELP"), marked=False)
        self.assertEqual(unmarked[0].get_path_hashes(), [])
        with patch.object(self.sub, "active", return_value=False):
            (inactive,) = await self.planned_acks(self.dm("HELP"))
            self.assertEqual(inactive[0].get_path_hashes(), [])
        (directed,) = await self.planned_acks(self.dm("HELP"))
        self.assertEqual(directed[0].get_path_hashes(), [b"B", b"A"])
        await self.sub.detach()
        self.assertNotIn("_build_ack_responses", vars(self.bridge._get_text_handler()))
        (detached,) = await self.planned_acks(self.dm("HELP"))
        self.assertEqual(detached[0].get_path_hashes(), [])

    async def test_ack_hint_preserves_native_policy_routes_and_multi_ack_timing(self):
        handler = self.bridge._get_text_handler()
        original = self.dm_from((self.peer, self.origin), "HELP", flood=b"ABCDEF")
        original.set_path(b"ABCDEF", 0x82)  # Two three-byte relay hashes.
        await self.planned_acks(original)
        key = self.peer.get_public_key()
        for n, raw in ((-1, b""), (255, b""), (0x41, b"xy"), (0, b""), (64, b""), (128, b"")):
            self.bridge.contacts.update(Contact(public_key=key, out_path_len=n, out_path=raw))
            (receipt,) = await self.planned_acks(self.dm("HELP"))
            ack, delay = receipt
            self.assertEqual((ack.get_payload_type(), delay), (PAYLOAD_TYPE_ACK, 0.2))
            self.assertTrue(ack.is_route_direct())
            self.assertEqual(ack.get_path_hashes(), [raw] if raw else [b"DEF", b"ABC"])
            saved = self.bridge.contacts.get_by_key(key)
            self.assertEqual((saved.out_path_len, bytes(saved.out_path)), (n, raw))
        with patch.object(handler, "_should_ack", return_value=False):
            self.assertEqual(await self.planned_acks(self.dm("HELP")), [])
        for kind in (TXT_TYPE_CLI_DATA, TXT_TYPE_SIGNED_PLAIN):
            self.counter += 1
            packet, _ = PacketBuilder.create_text_message(
                self.origin.contacts.get_proxy_by_key(self.station.get_public_key()),
                self.peer, "HELP", txt_type=kind, timestamp=self.counter)
            scheduled = await self.planned_acks(packet)
            self.assertEqual([ack.get_path_hashes() for ack, _ in scheduled],
                             [] if kind == TXT_TYPE_CLI_DATA else [[]])
        handler.set_multi_acks(1)
        (multi, first), (ack, second) = await self.planned_acks(self.dm("HELP"))
        self.assertEqual((multi.get_payload_type(), first), (PAYLOAD_TYPE_MULTIPART, 0.2))
        self.assertEqual((ack.get_payload_type(), second), (PAYLOAD_TYPE_ACK, 0.5))
        self.assertEqual(multi.payload[1:], ack.payload)
        self.assertEqual(multi.get_path_hashes(), ack.get_path_hashes())
        self.assertEqual(ack.get_path_hashes(), [b"DEF", b"ABC"])

    async def test_only_a_literal_approved_repath_dm_grants_one_route_check(self):
        await self.visitors("open")
        self.assertIsNone(await self.receive(self.dm_from(self.person(64), "REPATH")))
        grants = self.sub.bot_dm_grants
        for text in ("repath?", "llm repath", "please repath"):
            other = await self.receive(self.dm(text))
            self.assertFalse(grants.is_repath(other["request_id"]))
        first = await self.receive(self.dm("REPATH"))
        request = first["request_id"]
        self.assertTrue(grants.is_repath(request))
        self.assertEqual(self.sub.grants.offer_follow_ups(request, grants), 0)
        self.assertIsNotNone(grants.claim(request))
        self.assertIsNone(await self.receive(self.dm("REPATH")))
        self.assertTrue(grants.release(request))
        self.assertIsNotNone(grants.claim(request))
        self.assertFalse(self.sub.grants.is_repath(request))

    async def test_repath_hint_stays_private_and_ends_on_leave_direct_flood_or_disconnect(self):
        phone = (self.peer, self.origin)
        other = self.person(64)
        for end in ("LEAVE", "zero-hop", "disconnect"):
            with self.subTest(end=end):
                await self.visitors("open")
                await self.receive(self.dm_from(phone, "REPATH", flood=b"AB"))
                ping = await self.receive(self.dm("PING"))
                self.assertTrue(ping["short_ping"])
                self.assertNotIn("path_hashes", ping["observation"])
                self.assertEqual(self.sub.bot_dm_grants.return_path(ping["request_id"]), (b"B", b"A"))
                visitor = await self.receive(self.dm_from(other, "PING"))
                self.assertNotIn("short_ping", visitor)
                self.assertEqual(visitor_grants(self.bridge, visitor["public_key"]).return_path(
                    visitor["request_id"]), ())
                if end == "disconnect":
                    previous = self.sub
                    await self.subscribe(self.policy | {"linktest_live": "dm", "name": "Sample Station"},
                                         live="dm")
                    self.assertIsNone(previous.last_relayed_dm)
                elif end == "zero-hop":
                    await self.receive(self.dm_from(phone, "LINK", flood=b""))
                else:
                    await self.receive(self.dm("LEAVE"))
                self.assertIsNone(self.sub.last_relayed_dm)
                self.assertNotIn("short_ping", await self.receive(self.dm("PING")))

    async def test_better_relay_copy_changes_only_the_return_path_before_quote(self):
        from repeater.web.pilot_requests import follow_up_id
        await self.subscribe(self.policy | {"linktest_live": "dm", "name": "Sample Station"},
                             live="dm", welcome=True)
        self.dispatcher.dedupe_enabled = False
        packet = self.dm_from((self.peer, self.origin), "Hi", flood=bytes.fromhex("1133"))
        event = await self.receive(packet, (-105, 0))
        request = event["request_id"]
        grants = self.sub.bot_dm_grants
        page = follow_up_id(request, 1)
        for raw, snr in (("4455", 11), ("012345", 13), ("efef", 14)):
            packet.set_path(bytes.fromhex(raw))
            self.assertIsNone(await self.receive(packet, (-85, snr)))
        best = (b"\x55", b"\x44")
        self.assertEqual(event["observation"]["snr_db"], 0)
        self.assertEqual(event["observation"]["path_hashes"], ["11", "33"])
        self.assertEqual(grants.return_path(request), best)
        self.assertEqual(self.sub.grants.return_path(page), best)
        self.assertIsNotNone(grants.claim(request))
        packet.set_path(b"\x65")
        self.assertIsNone(await self.receive(packet, (-70, 14)))
        self.assertTrue(grants.release(request))
        self.assertEqual(grants.return_path(request), best)
        self.assertEqual(self.sub.grants.return_path(page), best)

    async def test_flood_fallback_belongs_to_one_received_dm_and_ends_on_a_new_one(self):
        visitors = await self.visitors("open")
        alice, bob = self.person(64, "Same"), self.person(65, "Same")
        first = await self.receive(self.dm_from(alice, "PING"))
        grants = visitors.grants_for(first["public_key"])
        request = first["request_id"]
        self.assertTrue(grants.recoverable(request))
        # Any command's reply has it, each under its own sender's key.
        other = await self.receive(self.dm_from(bob, "HELP PING"))
        theirs = visitors.grants_for(other["public_key"])
        self.assertTrue(theirs.recoverable(other["request_id"]))
        self.assertFalse(theirs.recoverable(request) or grants.recoverable(other["request_id"]))
        self.assertTrue(grants.recoverable(request))
        leave = await self.receive(self.dm_from(alice, "LEAVE"))
        self.assertFalse(grants.recoverable(request))
        self.assertTrue(grants.recoverable(leave["request_id"]))
        self.assertTrue(theirs.recoverable(other["request_id"]))
        # The approved handset's link tests and plain commands are held in two tables. A new
        # message ends the older one's recovery in whichever held it.
        owner = await self.receive(self.dm("PING"))
        self.assertTrue(self.sub.bot_dm_grants.recoverable(owner["request_id"]))
        plain = await self.receive(self.dm("HELP"))
        self.assertFalse(self.sub.bot_dm_grants.recoverable(owner["request_id"]))
        self.assertTrue(self.sub.grants.recoverable(plain["request_id"]))
        await self.receive(self.dm("PING"))
        self.assertIsNone(self.sub.grants.recovery)

    async def test_visitor_copy_stays_with_the_original_grant(self):
        await self.visitors("open")
        person = self.person(64)
        packet = self.dm_from(person, "help", flood=bytes.fromhex("123456"))
        event = await self.receive(packet)
        request = event["request_id"]
        grants = visitor_grants(self.bridge, event["public_key"])
        packet.set_path(bytes.fromhex("7890"))
        self.assertIsNone(await self.receive(packet))
        self.assertEqual(grants.return_path(request), (b"\x90", b"\x78"))
        self.assertEqual(self.sub.grants.return_path(request), ())
        self.assertNotIn("path_hashes", event["observation"])

    async def test_visitor_paths_stay_with_one_full_key_and_the_original_reception(self):
        visitors = await self.visitors("open")
        alice, bob = self.person(64, "Same"), self.person(65, "Same")
        await self.receive(self.dm_from(alice, "HELP", flood=b"AB"))
        await self.receive(self.dm_from(bob, "HELP", flood=b"CD"))
        key = alice[0].get_public_key().hex()
        stamp, origin = visitors.people[key]["last_flood"]
        for who, expected in ((alice, [b"B", b"A"]), (bob, [b"D", b"C"])):
            (ack,) = await self.planned_acks(self.dm_from(who, "PING"))
            self.assertEqual(ack[0].get_path_hashes(), expected)
            event = self.sub.queue.get_nowait()
            grants = visitor_grants(self.bridge, event["public_key"])
            self.assertEqual(grants.return_path(event["request_id"]), tuple(expected))
        self.assertIsNone(self.sub.last_relayed_dm)
        self.assertEqual(visitors.people[key]["last_flood"], (stamp, origin))
        visitors.people[key]["last_flood"] = (stamp - 60, origin)
        (ack,) = await self.planned_acks(self.dm_from(alice, "PING"))
        self.assertEqual(ack[0].get_path_hashes(), [])
        event = self.sub.queue.get_nowait()
        self.assertEqual(visitors.grants_for(key).return_path(event["request_id"]), ())
        self.assertTrue(await self.sub.registered())
        self.assertNotIn("last_flood", visitors.people[key])
        self.assertEqual(visitors.recent_path(bob[0].get_public_key().hex()), (b"D", b"C"))
        await self.sub.detach()
        self.assertFalse(visitors.people)

    async def test_visitor_hint_requires_a_listed_radio_and_physical_reception(self):
        visitor, other = self.person(64), self.person(65)
        key = visitor[0].get_public_key().hex()
        visitors = await self.visitors("named", [key])
        await self.receive(self.dm_from(other, "HELP", flood=b"CD"))
        self.assertEqual(visitors.recent_path(other[0].get_public_key().hex()), ())
        await self.receive(self.dm_from(visitor, "HELP", flood=b"AB"))
        (unmarked,) = await self.planned_acks(self.dm_from(visitor, "HELP"), marked=False)
        self.assertEqual(unmarked[0].get_path_hashes(), [])
        event = self.sub.queue.get_nowait()
        self.assertEqual(visitors.grants_for(key).return_path(event["request_id"]), ())
        await self.receive(self.dm_from(visitor, "HELP", flood=b"XY"))
        self.assertEqual(visitors.recent_path(key), (b"Y", b"X"))
        await self.receive(self.dm_from(visitor, "LEAVE"))
        self.assertEqual(visitors.recent_path(key), ())
        await self.receive(self.dm_from(visitor, "HELP", flood=b"EF"))
        await self.receive(self.dm_from(visitor, "HELP", flood=b""))
        self.assertEqual(visitors.recent_path(key), ())

    async def test_one_path_return_for_every_copy_of_one_flooded_dm(self):
        # The repeater daemon runs its dispatcher with duplicate filtering off
        # (repeater.dispatcher_dedupe_enabled defaults to false), so every relayed
        # copy of a flood reaches the companion.
        self.dispatcher.dedupe_enabled = False
        base = self.dm("HELP")
        base.header = (base.header & ~3) | 1
        events = []
        for path in (b"", bytes.fromhex("0d"), bytes.fromhex("a57e")):
            copy = Packet()
            copy.read_from(base.write_to())
            copy.set_path(path)
            event = await self.receive(copy)
            if event:
                events.append(event)
        for _ in range(60):
            await asyncio.sleep(0.05)
        returns = [p for p in self.injected if p.get_payload_type() == 8]
        self.assertEqual(len(returns), 1)
        self.assertEqual(len(events), 1)
        self.assertEqual((events[0]["text"], events[0]["observation"]["route"]), ("HELP", "direct"))
        # A second message is a different packet and is answered as usual.
        other = self.dm("HELP")
        other.header = (other.header & ~3) | 1
        self.assertEqual((await self.receive(other))["text"], "HELP")
        for _ in range(60):
            await asyncio.sleep(0.05)
        self.assertEqual(len([p for p in self.injected if p.get_payload_type() == 8]), 2)

    async def test_bounded_explicit_holds_from_exact_verified_public_keys(self):
        for name, slot in (("Public", 0), ("#austin", 1), ("#sanantonio", 2)):
            text = "@[Alex] !hold Try the hill."
            ev = await self.receive(self.group(name, text, slot, _public_key(name)))
            self.assertEqual((ev["sender"], ev["channel"], ev["text"]), ("Joe", name, text))
        for text in (
            "@[Alex] !hold !nohold declined",
            "@[Someone] !hold other",
            "Unaddressed",
            "@[Alex] missing",
        ):
            self.assertIsNone(
                await self.receive(self.group("#austin", text, 1, _public_key("#austin")))
            )
        self.assertIsNone(
            await self.receive(
                self.group("#unauthorized", "@[Alex] !hold x", 3, _public_key("#unauthorized"))
            )
        )
        self.assertIsNone(
            await self.receive(self.group("#austin", "@[Alex] !hold private", 1, b"x" * 16))
        )
        self.assertIsNone(
            await self.receive(
                self.group("Public", "@[Alex] !hold shadowed", 4, _public_key("Public"))
            )
        )

    async def test_managed_public_watches_withhold_unsubscribed_and_private_slot_traffic(self):
        policy = self.policy | {"trial_channel": "#testing", "hold_policy": "APPROVED_MENTIONS",
                                "community_review": "reviewed"}
        await self.subscribe(policy, watches=True)
        for slot, name, key in [(0, "Public", _public_key("Public")), (1, "#austin", _public_key("#austin")),
                                (2, "#Upper", _public_key("#Upper")), (3, "#testing", _public_key("#testing")),
                                (4, "#private-key", b"X" * 16)]:
            self.bridge.set_channel(slot, name, key)
        self.assertEqual(await self.sub.available_channels(), ["#Upper", "#austin", "#testing", "Public"])
        async def deliver(name, message):
            return await self.receive(self.public_test_packet(name, _public_key(name).hex(), message))
        self.assertIsNone(await deliver("#Upper", "@[Alex] !hold before opt-in"))
        with self.assertRaises(ValueError):
            await self.sub.update_watches("bad session", ["#Upper"])
        result = await self.sub.update_watches(self.sub.watch_session, ["#austin", "#Upper", "#testing", "#private-key"])
        self.assertEqual(result["watching"], ["#Upper", "#austin", "#testing"])
        self.assertIsNotNone(await deliver("#austin", "@[Alex] reviewed automatic mention"))
        # The reviewed rule covers every channel on the person's own list, added ones included.
        self.assertEqual((await deliver("#Upper", "@[Alex] a plain mention"))["channel"], "#Upper")
        self.assertIsNone(await deliver("#Upper", "@[Alex] a plain mention !nohold"))
        self.assertIsNone(await deliver("#Upper", "@[Other] !hold wrong person"))
        self.assertIsNone(await deliver("#Upper", "@[Alex] !hold withheld !nohold"))
        self.assertEqual((await deliver("#Upper", "@[Alex] !hold requested"))["channel"], "#Upper")
        normal = await deliver("#testing", "@[Alex] !hold ordinary held mail")
        self.assertNotIn("trial_token", normal)
        self.assertIsNone(await deliver("#testing", "@[Alex] WYWO bbbbbbbbbbbbbbbb !hold"))
        await self.sub.update_watches(self.sub.watch_session, [])
        self.assertIsNone(await deliver("#austin", "@[Alex] !hold after pause"))
        self.assertIsNone(await deliver("#testing", "@[Alex] !hold after deletion"))

    async def test_opted_all_posts_require_physical_verified_slot_and_keep_trials_separate(self):
        policy = self.policy | {"trial_channel": "#testing"}
        await self.subscribe(policy, watches=True)
        names = ["#testing", "#Upper"]
        for slot, name in enumerate(names, 1):
            self.bridge.set_channel(slot, name, _public_key(name))
        with self.assertRaises(ValueError):
            await self.sub.update_watches(self.sub.watch_session, names, ["#testing"])
        await self.subscribe(policy, watches=True, all_posts=True)
        async def send(name, line, *, key=None, physical=True):
            pkt = self.public_test_packet(name, (key or _public_key(name)).hex(), line)
            return await self.receive(pkt, metrics=(-80.0, 2.25) if physical else None)
        async def set_watches(personal):
            return await self.sub.update_watches(self.sub.watch_session, names, personal)
        self.assertIsNone(await send("#testing", "before consent"))
        for bad in (["#other"], ["#testing", "#testing"], "all", [False]):
            with self.assertRaises(ValueError):
                await set_watches(bad)
        self.assertEqual((await set_watches(["#testing"]))["all_posts"], ["#testing"])
        self.assertIsNone(await send("#testing", "local UI event", physical=False))
        self.assertIsNone(await send("#testing", "different key", key=b"x" * 16))
        self.assertIsNone(await send("#Upper", "unaddressed on mentions-only slot"))
        self.assertIsNone(await send("#testing", "keep this private !NoHold"))
        self.assertIsNone(await send("#testing", "please do not !hold."))
        self.assertIsNone(await send("#testing", "@[Alex] WYWO 0123456789abcdef"))
        for body in ("Anyone up for a walk?", "@[Someone else] hi!", "👩‍🔬", "Rain\nthen sun"):
            evt = await send("#testing", body)
            self.assertEqual((evt["public_key"], evt["text"], evt["all_posts"]),
                             (self.sub.peer, body, True))
            self.assertNotIn("trial_token", evt)
        trial = await self.receive(self.dm("WYWO TEST #testing"))
        body = f"@[Alex] WYWO {trial['trial_token']}"
        self.assertIsNone(await send("#testing", body))  # Joe cannot present Alex's one-use token.
        self.counter += 1
        pkt = PacketBuilder.create_group_datagram("#testing", self.peer, body, "Alex",
                [{"name": "#testing", "secret": _public_key("#testing")}], self.counter)
        separate = await self.receive(pkt)
        self.assertEqual(separate["trial_token"], trial["trial_token"])
        self.assertNotIn("all_posts", separate)
        await set_watches([])
        self.assertIsNone(await send("#testing", "after switching back"))
        self.assertNotIn("all_posts", await send("#testing", "@[Alex] !hold address-only"))
        await self.sub.update_watches(self.sub.watch_session, [], [])
        self.assertIsNone(await send("#testing", "@[Alex] !hold stopped"))

    async def test_reviewed_mentions_match_only_current_single_addressee_on_public_keys(self):
        def packet(name, text, slot, secret=None):
            return self.group(name, text, slot, secret or _public_key(name))

        previous = packet("Public", "@[Alex] Before policy change", 0)
        self.assertIsNone(await self.receive(previous))
        await self.subscribe(
            self.policy
            | {"hold_policy": "APPROVED_MENTIONS", "community_review": "Recorded channel review"}
        )
        self.assertTrue(self.sub.queue.empty())
        for name, slot in (("Public", 0), ("#austin", 1), ("#sanantonio", 2)):
            text = "@[ALEX], try the north antenna."
            event = await self.receive(packet(name, text, slot))
            self.assertEqual(
                (event["channel"], event["text"], event["sender"]), (name, text, "Joe")
            )
        for text in (
            "@[Alex] correction !NoHold",
            "@[Alex] please do not !hold.",
            "@[AlexX] other recipient",
            "@[Alex]Peter",
            "Heard from @[Alex]",
            "@[Alex] @[Jo] group message",
            "@[Alex]!",
            "@[Alex] !hold",
        ):
            self.assertIsNone(await self.receive(packet("#austin", text, 1)), text)
        self.assertIsNone(await self.receive(packet("#austin", "@[Alex] private", 1, b"x" * 16)))
        self.assertIsNone(await self.receive(packet("#public", "@[Alex] different channel", 3)))

    async def test_review_requires_explicit_policy_and_documented_acceptance(self):
        for update in (
            {},
            {"community_review": "An unrelated review"},
            {"hold_policy": "APPROVED_MENTIONS"},
            {"hold_policy": "APPROVED_MENTIONS", "community_review": "  "},
            {"hold_policy": "APPROVED_MENTIONS", "community_review": True},
            {"hold_policy": "EXPLICIT_HOLD", "community_review": "Historical review"},
        ):
            await self.subscribe(self.policy | update)
            self.assertIsNone(
                await self.receive(self.group("Public", "@[Alex] test", 0, _public_key("Public")))
            )
            event = await self.receive(
                self.group("Public", "@[Alex] !hold test", 0, _public_key("Public"))
            )
            self.assertEqual(event["text"], "@[Alex] !hold test")
        for value in ("DISABLED", "unknown"):
            await self.subscribe(self.policy | {"hold_policy": value, "community_review": "Review"})
            self.assertIsNone(
                await self.receive(
                    self.group("Public", "@[Alex] !hold test", 0, _public_key("Public"))
                )
            )


    async def test_one_post_trial_enforces_public_slot_exact_text_and_sender(self):
        name = "#testing"
        key = _public_key(name)
        await self.subscribe(self.policy | {"trial_channel": name})
        self.bridge.set_channel(6, name, key)
        self.assertNotIn(name, await self.sub.channel_names())
        self.assertEqual(await self.sub.verified_trial_channel(), name)

        def post(text, sender="Alex", secret=key):
            self.counter += 1
            return PacketBuilder.create_group_datagram(
                name, self.peer, text, sender, [{"name": name, "secret": secret}], self.counter
            )

        trial = await self.receive(self.dm("WYWO TEST #testing"))
        body = f"@[Alex] WYWO {trial['trial_token']}"
        for packet in (post(body + " !nohold"), post(body, sender="Joe"), post(body, secret=b"x"*16)):
            self.assertIsNone(await self.receive(packet))
        self.bridge.set_channel(4, name, key)
        self.assertIsNone(await self.sub.verified_trial_channel())
        self.assertIsNone(await self.receive(post(body)))
        self.bridge.set_channel(4, "#other", _public_key("#other"))
        self.assertEqual((await self.receive(post(body)))["trial_token"], trial["trial_token"])
        self.assertIsNone(await self.receive(post(body)))
        next_trial = await self.receive(self.dm("WYWO TEST #testing"))
        await self.receive(self.dm("LEAVE"))
        self.assertIsNone(await self.receive(post(f"@[Alex] WYWO {next_trial['trial_token']}")))

    # ------------------------------------------------------------------ a handset's own retries

    def retry(self, person, text, attempt, *, flood=None):
        """The handset's retry of the message dm_from built last: its words and timestamp, another attempt number."""
        identity, origin = person
        proxy = origin.contacts.get_proxy_by_key(self.station.get_public_key())
        packet = PacketBuilder.create_text_message(
            contact=proxy, local_identity=identity, message=text, timestamp=self.counter, attempt=attempt)[0]
        if flood is not None:
            packet.header = (packet.header & ~3) | 1
            packet.set_path(flood)
        return packet

    async def test_a_visitors_retry_is_the_same_request_and_withdraws_nothing(self):
        ingress = await self.visitors("open")
        person = self.person(64)
        first = self.dm_from(person, "help")
        event = await self.receive(first)
        self.assertEqual(event["request_id"], first.calculate_packet_hash().hex())
        grants = ingress.grants_for(event["public_key"])
        recovery = grants.recovery
        for attempt in (1, 2, 5):
            again = self.retry(person, "help", attempt)
            self.assertNotEqual(again.calculate_packet_hash(), first.calculate_packet_hash())
            self.assertIsNone(await self.receive(again))                     # nothing for the worker
            self.assertIs(grants.recovery, recovery)                         # the reply keeps its recovery
            self.assertIsNone(grants.available(again.calculate_packet_hash().hex()))   # no second opportunity
            self.assertTrue(ingress.accepted(again.calculate_packet_hash().hex()))     # its copies are set aside
        self.assertIsNotNone(grants.available(event["request_id"]))
        self.assertEqual(ingress.take(), {"seen": 4, "passed": 1, "limited": 0, "repeats": 3})
        self.assertEqual(len(ingress.people[event["public_key"]]["times"]), 1)   # one message against the limit
        # Other words, or the same words with another timestamp, are another message.
        other = await self.receive(self.dm_from(person, "help"))
        self.assertEqual(other["request_id"], grants.recovery.source)
        self.assertIsNot(grants.recovery, recovery)

    async def test_a_late_retry_is_a_request_again_only_once_the_reply_has_run_its_course(self):
        from repeater.web import pilot_requests, visitor_events
        ingress = await self.visitors("open")
        person = self.person(64)
        clock = self.enterContext(patch.object(visitor_events, "time", wraps=time))
        clock.monotonic.return_value = 1000
        first = await self.receive(self.dm_from(person, "help"))
        grants = ingress.grants_for(first["public_key"])
        late = 1000 + pilot_requests.MESSAGE_SECONDS + 1
        # Within the time a retry ladder takes: the same request, whatever became of the reply.
        clock.monotonic.return_value = late - 2
        self.assertIsNone(await self.receive(self.retry(person, "help", 1)))
        # Later, with the reply still to be sent (a busy radio, a full minute): the same request.
        clock.monotonic.return_value = late
        self.assertTrue(grants.unsettled(first["request_id"]))
        self.assertIsNone(await self.receive(self.retry(person, "help", 2)))
        # Later, with the reply sent and its one flood still to come: the same request.
        self.assertIsNotNone(grants.claim(first["request_id"]))
        grants.recovery.ack = 7
        grants.offer_flood_fallback(first["request_id"], timeout_ms=1000)
        self.assertTrue(grants.unsettled(first["request_id"]))
        recovery = grants.recovery
        self.assertIsNone(await self.receive(self.retry(person, "help", 3)))
        self.assertIs(grants.recovery, recovery)
        # Later, with the reply and its flood both sent: whoever still sends it is answered again.
        grants.recovery.ready = 0                        # the receipt's time is up
        self.assertIsNotNone(grants.claim(grants.recovery.fallback))
        # Every flood of a reply is reported to the table when it goes to the radio (directed_reply.py).
        # Only for a reply flooded first to a far radio does that flood's receipt wait keep a
        # later attempt the same request (awaiting in pilot_requests.py). (While it did so for
        # every reply, a near handset that was still trying was answered again later or never.)
        flood = grants.recovery.fallback
        grants.flood_handed(flood, 8, pilot_requests.reply_digest("Help.", 1900000000), grants.far(flood, 0, b""))
        grants.awaiting(flood, 8, 1000, 0)
        self.assertFalse(grants.unsettled(first["request_id"]))
        again = self.retry(person, "help", 5)
        event = await self.receive(again)
        self.assertEqual(event["request_id"], again.calculate_packet_hash().hex())
        # And that attempt is now the one its own retries belong to.
        self.assertIsNone(await self.receive(self.retry(person, "help", 6)))
        self.assertEqual(ingress.take(), {"seen": 6, "passed": 2, "limited": 0, "repeats": 4})

    async def test_nothing_of_a_message_is_remembered_past_its_opportunity(self):
        from repeater.web import pilot_requests, visitor_events
        await self.visitors("open")
        person = self.person(64)
        clock = self.enterContext(patch.object(visitor_events, "time", wraps=time))
        clock.monotonic.return_value = 1000
        first = await self.receive(self.dm_from(person, "help"))
        clock.monotonic.return_value = 1000 + pilot_requests.GRANT_SECONDS + 1
        late = self.retry(person, "help", 1)
        event = await self.receive(late)                 # the reply was never quoted, and still
        self.assertEqual(event["request_id"], late.calculate_packet_hash().hex())
        self.assertNotEqual(event["request_id"], first["request_id"])

    async def test_a_message_that_was_given_nothing_is_not_remembered(self):
        from repeater.web import visitor_events
        ingress = await self.visitors("open")
        person = self.person(64)
        self.enterContext(patch.object(visitor_events, "PER_KEY", 0))
        self.assertIsNone(await self.receive(self.dm_from(person, "help")))      # over this side's limit
        self.enterContext(patch.object(visitor_events, "PER_KEY", 24))
        again = self.retry(person, "help", 1)
        event = await self.receive(again)                                        # its retry is the first request
        self.assertEqual(event["request_id"], again.calculate_packet_hash().hex())
        self.assertNotIn("repeats", ingress.take())

    async def test_the_approved_handsets_retry_is_the_same_request(self):
        first = self.dm("help")
        event = await self.receive(first)
        self.assertEqual(event["request_id"], first.calculate_packet_hash().hex())
        recovery = self.sub.grants.recovery
        proxy = self.origin.contacts.get_proxy_by_key(self.station.get_public_key())
        again = PacketBuilder.create_text_message(
            contact=proxy, local_identity=self.peer, message="help", timestamp=self.counter, attempt=1)[0]
        self.assertIsNone(await self.receive(again))
        self.assertIs(self.sub.grants.recovery, recovery)
        self.assertIsNone(self.sub.grants.available(again.calculate_packet_hash().hex()))
        self.assertIsNotNone(await self.receive(self.dm("help")))                # a new message is a new request

    async def test_a_flooded_retry_restarts_the_wait_and_gives_the_reply_its_own_way_back(self):
        from repeater.web import pilot_events, pilot_requests, visitor_events
        ingress = await self.visitors("open")
        person = self.person(64)
        clock = self.enterContext(patch.object(visitor_events, "time", wraps=time))
        for module in (pilot_requests, pilot_events):
            self.enterContext(patch.object(module, "time", clock))
        clock.monotonic.return_value = 1000
        event = await self.receive(self.dm_from(person, "help", flood=b"\x11\x22"))
        source = event["request_id"]
        grants = ingress.grants_for(event["public_key"])
        route = grants.entries[source].route
        self.assertEqual(grants.return_path(source), (b"\x22", b"\x11"))
        clock.monotonic.return_value = 1000 + pilot_requests.SETTLE_MAX
        self.assertEqual(grants.settle_wait(source), 0)
        # Twelve seconds on the handset sends it again, and this time it comes through other relays.
        clock.monotonic.return_value = 1012
        again = self.retry(person, "help", 1, flood=b"\x33\x44")
        self.assertIsNone(await self.receive(again))
        self.assertIs(grants.entries[source].route, route)                      # the same request
        self.assertEqual(grants.return_path(source), (b"\x44", b"\x33"))        # the newer way back
        self.assertEqual(grants.settle_wait(source), pilot_requests.SETTLE_MIN) # its repeaters are busy now
        # Later copies of the retry refine the path. Late copies of the first attempt no longer do.
        better = dict(route="relayed", hops=2, path_hashes=["55", "66"], snr_db=30.0, rssi_dbm=-40)
        grants.observe_copy(source, better)
        self.assertEqual(grants.return_path(source), (b"\x44", b"\x33"))
        grants.observe_copy(again.calculate_packet_hash().hex(), better)
        self.assertEqual(grants.return_path(source), (b"\x66", b"\x55"))
        clock.monotonic.return_value = 1012 + pilot_requests.SETTLE_MAX
        self.assertEqual(grants.settle_wait(source), 0)

    async def test_a_flooded_retry_holds_back_the_flood_that_follows_a_directed_reply(self):
        from repeater.web import pilot_events, pilot_requests, visitor_events
        ingress = await self.visitors("open")
        person = self.person(64)
        clock = self.enterContext(patch.object(visitor_events, "time", wraps=time))
        for module in (pilot_requests, pilot_events):
            self.enterContext(patch.object(module, "time", clock))
        clock.monotonic.return_value = 1000
        event = await self.receive(self.dm_from(person, "help", flood=b"\x11\x22"))
        source = event["request_id"]
        grants = ingress.grants_for(event["public_key"])
        clock.monotonic.return_value = 1005
        self.assertIsNotNone(grants.claim(source))                              # the directed reply is quoted
        grants.recovery.ack = 7                                                 # and handed to the radio
        grants.offer_flood_fallback(source, timeout_ms=1000)
        self.assertEqual(grants.recovery.ready, 1005 + pilot_requests.ACK_FLOOR)
        # A directed retry changes nothing.
        clock.monotonic.return_value = 1008
        self.assertIsNone(await self.receive(self.retry(person, "help", 1)))
        self.assertEqual((grants.recovery.ready, grants.recovery.hold), (1015, None))
        # A flooded retry just before the flood is due: the flood waits for its repeaters.
        clock.monotonic.return_value = 1013
        self.assertIsNone(await self.receive(self.retry(person, "help", 2, flood=b"\x33\x44")))
        self.assertEqual((grants.recovery.ready, grants.recovery.hold), (1013 + pilot_requests.SETTLE_MIN, 1013))
        clock.monotonic.return_value = 1016.5
        grants.heard_exchange()
        self.assertEqual(grants.recovery.ready, 1016.5 + pilot_requests.SETTLE_QUIET)
        # Never longer than SETTLE_MAX after that attempt.
        clock.monotonic.return_value = 1022.9
        grants.heard_exchange()
        self.assertEqual(grants.recovery.ready, 1013 + pilot_requests.SETTLE_MAX)
        self.assertIsNone(grants.available(grants.recovery.fallback))
        clock.monotonic.return_value = 1023
        self.assertIsNotNone(grants.available(grants.recovery.fallback))


    async def test_flooded_retries_hold_a_reply_back_only_within_a_retry_ladder_of_the_first(self):
        from repeater.web import pilot_events, pilot_requests, visitor_events
        ingress = await self.visitors("open")
        person = self.person(64)
        clock = self.enterContext(patch.object(visitor_events, "time", wraps=time))
        for module in (pilot_requests, pilot_events):
            self.enterContext(patch.object(module, "time", clock))
        clock.monotonic.return_value = 1000
        event = await self.receive(self.dm_from(person, "help", flood=b"\x11\x22"))
        source = event["request_id"]
        grants = ingress.grants_for(event["public_key"])
        # A radio that keeps flooding the same words restarts the wait only within RETRY_SPAN
        # of its first attempt. Past that, the reply waits for the attempt's copies to end.
        late = 1000 + pilot_requests.RETRY_SPAN + 5
        clock.monotonic.return_value = late
        self.assertIsNone(await self.receive(self.retry(person, "help", 1, flood=b"\x33\x44")))
        self.assertEqual(grants.entries[source].route.settle, 1000 + pilot_requests.RETRY_SPAN)
        self.assertEqual(grants.settle_wait(source), pilot_requests.SETTLE_QUIET)
        # With the reply handed over, a later flooded attempt cannot hold the flood that
        # follows it past its time either.
        self.assertIsNotNone(grants.claim(source))
        grants.recovery.ack = 7
        grants.offer_flood_fallback(source, timeout_ms=1000)
        due = grants.recovery.ready
        clock.monotonic.return_value = late + 2
        self.assertIsNone(await self.receive(self.retry(person, "help", 2, flood=b"\x55\x66")))
        self.assertEqual((grants.recovery.hold, grants.recovery.ready), (1000 + pilot_requests.RETRY_SPAN, due))
        grants.heard_exchange()
        self.assertEqual(grants.recovery.ready, due)

    async def test_a_flooded_retry_is_the_way_back_kept_for_a_visitors_next_directed_dms(self):
        ingress = await self.visitors("open")
        person = self.person(64)
        key = person[0].get_public_key().hex()
        # The first attempt came directed: no relay path is kept for this radio.
        event = await self.receive(self.dm_from(person, "help"))
        grants = ingress.grants_for(event["public_key"])
        self.assertEqual(ingress.recent_path(key), ())
        # Its flooded retry is the newest evidence of the way back, as a new flood would be.
        self.assertIsNone(await self.receive(self.retry(person, "help", 1, flood=b"\x33\x44")))
        self.assertEqual(ingress.recent_path(key), (b"\x44", b"\x33"))
        # With the reply handed over, a later flooded attempt still replaces it,
        self.assertIsNotNone(grants.claim(event["request_id"]))
        self.assertIsNone(await self.receive(self.retry(person, "help", 2, flood=b"\x55\x66")))
        self.assertEqual(ingress.recent_path(key), (b"\x66", b"\x55"))
        # and one heard with no repeater between leaves none.
        self.assertIsNone(await self.receive(self.retry(person, "help", 3, flood=b"")))
        self.assertEqual(ingress.recent_path(key), ())
        self.assertEqual(ingress.take()["repeats"], 3)

    async def test_a_flooded_retry_is_the_way_back_kept_for_the_handsets_next_directed_dms(self):
        self.assertIsNotNone(await self.receive(self.dm("help")))
        self.assertIsNone(self.sub.last_relayed_dm)
        proxy = self.origin.contacts.get_proxy_by_key(self.station.get_public_key())

        def attempt(number, flood):
            packet = PacketBuilder.create_text_message(
                contact=proxy, local_identity=self.peer, message="help", timestamp=self.counter, attempt=number)[0]
            packet.header = (packet.header & ~3) | 1
            packet.set_path(flood)
            return packet

        self.assertIsNone(await self.receive(attempt(1, b"\x33\x44")))
        self.assertEqual(self.sub.last_relayed_dm[1].path, (b"\x44", b"\x33"))
        # The next message comes directed: its receipt and its reply may go back that way.
        later = await self.receive(self.dm("help"))
        self.assertEqual(self.sub.grants.return_path(later["request_id"]), (b"\x44", b"\x33"))
        # A flooded retry of it heard with no repeater between leaves no relay path.
        self.assertIsNone(await self.receive(attempt(1, b"")))
        self.assertIsNone(self.sub.last_relayed_dm)

    async def test_a_handsets_message_given_no_opportunity_is_not_remembered(self):
        await self.subscribe(self.policy | {"linktest_live": "dm", "name": "Sample Station"}, live="dm")
        for _ in range(4):
            self.sub.queue.put_nowait({"type": "filler"})
        first = self.dm("PING")
        await self.arrive(first)
        # Dropped: the worker has four events to read. No opportunity was opened for it.
        self.assertEqual(self.sub.queue.qsize(), 4)
        self.assertNotIn(first.calculate_packet_hash().hex(), self.sub.bot_dm_grants.entries)
        while not self.sub.queue.empty():
            self.sub.queue.get_nowait()
        # Its retry is the first request for that message.
        proxy = self.origin.contacts.get_proxy_by_key(self.station.get_public_key())
        again = PacketBuilder.create_text_message(
            contact=proxy, local_identity=self.peer, message="PING", timestamp=self.counter, attempt=1)[0]
        event = await self.receive(again)
        self.assertEqual(event["request_id"], again.calculate_packet_hash().hex())

    async def test_a_multi_given_no_opportunity_when_its_copies_are_in_is_not_remembered(self):
        await self.subscribe(self.policy | {"linktest_live": "dm", "name": "Sample Station"}, live="dm")
        proxy = self.origin.contacts.get_proxy_by_key(self.station.get_public_key())

        def attempt(number):
            return PacketBuilder.create_text_message(
                contact=proxy, local_identity=self.peer, message="multi", timestamp=self.counter, attempt=number)[0]

        first = self.dm("multi")
        source = first.calculate_packet_hash().hex()
        await self.arrive(first)
        self.assertIn(source, self.sub.bot.pending)
        # While its copies come in, a retry is the same request.
        self.assertIsNone(await self.receive(attempt(1)))
        self.assertEqual(list(self.sub.bot.pending), [source])
        # Its six seconds end while the worker has four events to read: no opportunity.
        for _ in range(4):
            self.sub.queue.put_nowait({"type": "filler"})
        self.sub.bot.pending[source][1].cancel()
        self.sub.bot.finish(source)
        self.assertNotIn(source, self.sub.bot_dm_grants.entries)
        while not self.sub.queue.empty():
            self.sub.queue.get_nowait()
        # Its next retry is the first request for that message.
        again = attempt(2)
        await self.arrive(again)
        self.assertIn(again.calculate_packet_hash().hex(), self.sub.bot.pending)
        # One that was given its opportunity stays the request its retries belong to.
        self.sub.bot.pending[again.calculate_packet_hash().hex()][1].cancel()
        self.sub.bot.finish(again.calculate_packet_hash().hex())
        self.assertEqual(self.sub.queue.get_nowait()["request_id"], again.calculate_packet_hash().hex())
        self.assertIsNone(await self.receive(attempt(3)))
        self.assertEqual(list(self.sub.bot.pending), [])

    async def test_a_receipt_for_the_handsets_last_directed_reply_clears_a_miss_in_either_table(self):
        event = await self.receive(self.dm("help"))
        grants = self.sub.grants
        self.assertIsNotNone(grants.claim(event["request_id"]))
        grants.recovery.ack, grants.recovery.handed = 6, time.monotonic()
        self.sub.bot_dm_grants.missed = (time.monotonic() - 5, 5)
        self.sub.on_ack(6)
        self.assertEqual((grants.missed, self.sub.bot_dm_grants.missed, grants.recovery), (None, None, None))

    async def test_a_flooded_retry_of_leave_keeps_no_way_back(self):
        # LEAVE clears the relay path kept for a radio (PRIVACY.md). Its retry is the same
        # LEAVE, and brings none back for the next directed DM's receipt or reply.
        ingress = await self.visitors("open")
        for person in ((self.peer, self.origin), self.person(64)):
            key = person[0].get_public_key().hex()
            approved = key == self.sub.peer

            def kept():
                if approved:
                    return self.sub.last_relayed_dm and self.sub.last_relayed_dm[1].path
                return ingress.recent_path(key)

            with self.subTest(approved=approved):
                self.assertEqual((await self.receive(self.dm_from(person, "LEAVE", flood=b"\x11\x22")))["text"],
                                 "LEAVE")
                self.assertFalse(kept())
                self.assertIsNone(await self.receive(self.retry(person, "LEAVE", 1, flood=b"\x33\x44")))
                self.assertFalse(kept())
                (ack,) = await self.planned_acks(self.dm_from(person, "HELP"))
                self.assertEqual(ack[0].get_path_hashes(), [])
                self.assertEqual(self.sub.queue.get_nowait()["text"], "HELP")

    async def test_a_flooded_retry_of_repath_keeps_its_way_back_as_long_as_a_repath(self):
        from repeater.web.pilot_requests import REPATH_SECONDS
        await self.subscribe(self.policy | {"linktest_live": "dm", "name": "Sample Station"}, live="dm")
        phone = (self.peer, self.origin)
        await self.receive(self.dm_from(phone, "REPATH", flood=b"\x11\x22"))
        self.assertEqual(self.sub.last_relayed_dm[2], REPATH_SECONDS)
        self.assertIsNone(await self.receive(self.retry(phone, "REPATH", 1, flood=b"\x33\x44")))
        self.assertEqual((self.sub.last_relayed_dm[1].path, self.sub.last_relayed_dm[2]),
                         ((b"\x44", b"\x33"), REPATH_SECONDS))

    # ------------------------------------------------------------------ a reply that was flooded first

    seven_relays = bytes(range(0x31, 0x38))

    def one_clock(self, moment):
        """One clock for the subscription, its visitors and their tables. It stands where a test puts it."""
        from repeater.web import pilot_events, pilot_requests, visitor_events
        clock = self.enterContext(patch.object(visitor_events, "time", wraps=time))
        for module in (pilot_requests, pilot_events):
            self.enterContext(patch.object(module, "time", clock))
        clock.monotonic.return_value = moment
        return clock

    def flooded_first(self, grants, source, *, tag=7, timeout_ms=1000):
        """The reply to this message, which came through seven relays, went out as a flood in place of
        the directed packet, quoted with this receipt wait, and its handoff was confirmed
        (directed_reply.py). Returns the ids of that flood and of the one that may follow it."""
        from repeater.web.pilot_requests import flood_fallback_id, flood_retry_id, reply_digest
        flood, again = flood_fallback_id(source), flood_retry_id(source)
        self.assertEqual((grants.recovery.fallback, grants.recovery.retry), (flood, again))
        grants.offer_flood_fallback(source, mirror=True)
        self.assertIsNotNone(grants.claim(flood))
        # What the ingress noted of the message makes this a far radio, whose flood one more may follow.
        far = grants.far(flood, -1, b"")
        self.assertTrue(far)
        grants.flood_handed(flood, tag, reply_digest("Help.", 1900000000), far)
        grants.awaiting(flood, tag, timeout_ms, 0)
        grants.offer_flood_retry(flood, timeout_ms=timeout_ms)
        self.assertIn(again, grants.entries)
        return flood, again

    async def test_the_relays_a_flooded_dm_crossed_say_how_far_away_its_radio_is(self):
        ingress = await self.visitors("open")
        # The contact each of these messages comes from is saved as a neighbour (person).
        for number, (relays, directed) in enumerate(((5, True), (6, False), (9, False))):
            with self.subTest(relays=relays):
                path = bytes(range(0x31, 0x31 + relays))
                event = await self.receive(self.dm_from(self.person(64 + number), "help", flood=path))
                grants, source = ingress.grants_for(event["public_key"]), event["request_id"]
                self.assertEqual(grants.return_path(source), tuple(bytes([relay]) for relay in reversed(path)))
                self.assertEqual((grants.distance(source, -1, b""), grants.distance(source, 0, b"")),
                                 (relays, relays))
                # Six relays or more: the reply is flooded in place of the directed packet, and
                # that flood is the one another may follow.
                self.assertEqual(grants.directed_first(source, 0, b""), directed)
                grants.offer_flood_fallback(source, mirror=True)
                self.assertEqual(grants.far(grants.recovery.fallback, 0, b""), not directed)
        # The approved handset's messages are measured the same way.
        phone = (self.peer, self.origin)
        event = await self.receive(self.dm("help"))                     # a directed packet says nothing
        self.assertEqual(self.sub.grants.distance(event["request_id"], -1, b""), 0)
        event = await self.receive(self.dm_from(phone, "help", flood=self.seven_relays))
        self.assertEqual(self.sub.grants.distance(event["request_id"], -1, b""), 7)
        self.assertFalse(self.sub.grants.directed_first(event["request_id"], 0, b""))
        # The next directed message borrows that way back for its reply, and is that far away too.
        event = await self.receive(self.dm("help"))
        self.assertEqual(len(self.sub.grants.return_path(event["request_id"])), 7)
        self.assertEqual(self.sub.grants.distance(event["request_id"], -1, b""), 7)

    async def test_late_retries_are_the_same_request_from_a_far_replys_first_flood_until_its_opportunity_ends(self):
        from repeater.web import pilot_requests
        ingress = await self.visitors("open")
        clock = self.one_clock(1000)
        for number, who in enumerate(("a visitor", "the approved handset")):
            with self.subTest(who=who):
                start = 1000 + 500 * number
                clock.monotonic.return_value = start
                person = self.person(64) if who == "a visitor" else (self.peer, self.origin)
                first = await self.receive(self.dm_from(person, "help", flood=self.seven_relays))
                source = first["request_id"]
                grants = ingress.grants_for(first["public_key"]) if who == "a visitor" else self.sub.grants
                # Five seconds on the reply goes out as a flood. Over seven relays its receipt may
                # take a while: the same words stand by for half a minute.
                clock.monotonic.return_value = start + 5
                flood, again = self.flooded_first(grants, source, timeout_ms=30000)
                self.assertEqual(grants.recovery.retry_ready, start + 35)
                recovery = grants.recovery
                async def is_the_same_request(attempt):
                    """The worker is not given this attempt: nothing is opened and nothing withdrawn."""
                    packet = self.retry(person, "help", attempt)
                    self.assertIsNone(await self.receive(packet))
                    self.assertIs(grants.recovery, recovery)
                    self.assertIn(again, grants.entries)
                    self.assertIsNone(grants.available(packet.calculate_packet_hash().hex()))
                # Later than a retry ladder takes, the handset still sends the message. It is the
                # same request while that flood is still to come.
                clock.monotonic.return_value = start + pilot_requests.MESSAGE_SECONDS + 1
                await is_the_same_request(1)
                # The receipt's time is up, and the second flood goes out (directed_reply.py).
                clock.monotonic.return_value = start + 35
                self.assertIsNotNone(grants.claim(again))
                grants.awaiting(again, 8, 30000, 0)
                grants.flooded_twice(again)
                # Eleven seconds later the handset tries once more, as one that has heard no ACK
                # for its message does until about 46 s after it. No reply supplies that ACK, so
                # the attempt says nothing about what arrived. Before, it was a request of its
                # own and was answered with two more floods: four for one message, and six floods
                # are all that one radio gets in ten minutes.
                clock.monotonic.return_value = start + 46
                await is_the_same_request(2)
                # The reply has gone out twice, and nothing follows a second transmission. With
                # that flood's receipt no longer waited for either, the message is still not
                # answered again while its opportunity lasts (finished in pilot_requests.py).
                clock.monotonic.return_value = start + 35 + 30 + pilot_requests.RETRY_PATIENCE + 1
                self.assertFalse(grants.unsettled(source))
                await is_the_same_request(3)
                clock.monotonic.return_value = start + pilot_requests.GRANT_SECONDS - 0.01
                await is_the_same_request(4)
                # After that, whoever still sends the message is answered again.
                clock.monotonic.return_value = start + pilot_requests.GRANT_SECONDS
                later = self.retry(person, "help", 5)
                event = await self.receive(later)
                self.assertEqual(event["request_id"], later.calculate_packet_hash().hex())
                self.assertIsNot(grants.recovery, recovery)
                self.assertEqual(grants.recovery.source, event["request_id"])
        # The visitor's six packets: the message and its last attempt were passed on.
        self.assertEqual(ingress.take(), {"seen": 6, "passed": 2, "limited": 0, "repeats": 4})

    async def test_a_second_flood_the_worker_never_asks_for_does_not_keep_later_retries_from_being_answered(self):
        # The worker does not always send the second flood the station offers (the spacing between
        # its replies, its own count of floods), and nothing tells the station. A companion's
        # retries come about 23, 35 and 46 s after the message (RETRY_SPAN). Here the reply was
        # flooded 28 s after it, so the second flood may be asked for from 38 s on. The station
        # expects it for three seconds more (RETRY_PATIENCE), whatever the retries move meanwhile.
        from repeater.web import pilot_requests
        ingress = await self.visitors("open")
        clock = self.one_clock(1000)
        for number, who in enumerate(("a visitor", "the approved handset")):
            with self.subTest(who=who):
                start = 1000 + 500 * number
                clock.monotonic.return_value = start
                person = self.person(64) if who == "a visitor" else (self.peer, self.origin)
                first = await self.receive(self.dm_from(person, "help", flood=self.seven_relays))
                source = first["request_id"]
                grants = ingress.grants_for(first["public_key"]) if who == "a visitor" else self.sub.grants
                clock.monotonic.return_value = start + 28
                flood, again = self.flooded_first(grants, source)
                recovery = grants.recovery
                due = start + 28 + pilot_requests.ACK_FLOOR
                expected_until = due + pilot_requests.RETRY_PATIENCE
                self.assertEqual((recovery.retry_ready, recovery.retry_until), (due, expected_until))
                # The retry at 35 s, by flood. The second flood is still to come, so it is the same
                # request, and the flood waits for this retry's repeaters.
                clock.monotonic.return_value = start + 35
                self.assertIsNone(await self.receive(self.retry(person, "help", 1, flood=b"\x41\x42")))
                self.assertIs(grants.recovery, recovery)
                self.assertEqual((recovery.hold, recovery.retry_ready),
                                 (start + 35, start + 35 + pilot_requests.SETTLE_MIN))
                self.assertEqual(recovery.retry_until, expected_until)
                # The retry at 46 s. The station hears its packet before it asks whose it is, and
                # that moves the flood's time to a second before now (heard_exchange). Counted
                # from there the flood would still be expected, and every retry would be taken
                # for a repeat. This one is a request of its own, and the worker is given it.
                clock.monotonic.return_value = start + 46
                later = self.retry(person, "help", 2, flood=b"\x41\x42")
                event = await self.receive(later)
                self.assertEqual(recovery.retry_ready, start + 35 + pilot_requests.SETTLE_MAX)
                self.assertLess(start + 46, recovery.retry_ready + pilot_requests.RETRY_PATIENCE)
                self.assertEqual(recovery.retry_until, expected_until)
                self.assertIsNotNone(event)
                self.assertEqual(event["request_id"], later.calculate_packet_hash().hex())
                self.assertIsNot(grants.recovery, recovery)
                self.assertEqual(grants.recovery.source, event["request_id"])
        # The visitor's three packets: the message and its last retry were passed on.
        self.assertEqual(ingress.take(), {"seen": 3, "passed": 2, "limited": 0, "repeats": 1})

    async def test_a_flooded_retry_holds_back_the_second_flood_as_it_holds_the_flood_after_a_directed_reply(self):
        from repeater.web import pilot_requests
        ingress = await self.visitors("open")
        person = self.person(64)
        clock = self.one_clock(1000)
        event = await self.receive(self.dm_from(person, "help", flood=self.seven_relays))
        source = event["request_id"]
        grants = ingress.grants_for(event["public_key"])
        clock.monotonic.return_value = 1005
        flood, again = self.flooded_first(grants, source)                       # the reply went out as a flood
        self.assertEqual((grants.recovery.ready, grants.recovery.retry_ready), (1005, 1005 + pilot_requests.ACK_FLOOR))
        # A directed retry changes nothing.
        clock.monotonic.return_value = 1008
        self.assertIsNone(await self.receive(self.retry(person, "help", 1)))
        self.assertEqual((grants.recovery.retry_ready, grants.recovery.hold), (1015, None))
        # A flooded retry just before the second flood is due: it waits for that attempt's
        # repeaters (the table's own tests walk the rest of that wait, test_pilot_auth.py).
        clock.monotonic.return_value = 1013
        self.assertIsNone(await self.receive(self.retry(person, "help", 2, flood=b"\x41\x42")))
        self.assertEqual((grants.recovery.retry_ready, grants.recovery.hold), (1013 + pilot_requests.SETTLE_MIN, 1013))
        self.assertEqual(grants.recovery.ready, 1005)                           # the first flood's time is its own
        clock.monotonic.return_value = 1015
        self.assertIsNone(grants.available(again))
        clock.monotonic.return_value = 1013 + pilot_requests.SETTLE_MIN
        self.assertIsNotNone(grants.available(again))

    async def test_flooded_retries_hold_a_second_flood_back_only_within_a_retry_ladder_of_the_first(self):
        from repeater.web import pilot_requests
        ingress = await self.visitors("open")
        person = self.person(64)
        clock = self.one_clock(1000)
        event = await self.receive(self.dm_from(person, "help", flood=self.seven_relays))
        source = event["request_id"]
        grants = ingress.grants_for(event["public_key"])
        # The reply waited out a busy minute and was flooded forty seconds after the message.
        clock.monotonic.return_value = 1040
        flood, again = self.flooded_first(grants, source)
        due = grants.recovery.retry_ready
        self.assertEqual(due, 1040 + pilot_requests.ACK_FLOOR)
        # A radio that keeps flooding the same words holds the second flood only as an attempt
        # at the end of the ladder would: RETRY_SPAN after the first, and not from now.
        ladder = 1000 + pilot_requests.RETRY_SPAN
        clock.monotonic.return_value = ladder + 4
        self.assertIsNone(await self.receive(self.retry(person, "help", 1, flood=b"\x41\x42")))
        self.assertEqual((grants.recovery.hold, grants.recovery.retry_ready), (ladder, due))
        # While its copies are heard the flood waits for quiet, and never past SETTLE_MAX after the ladder.
        clock.monotonic.return_value = ladder + 4.5
        grants.heard_exchange()
        self.assertEqual(grants.recovery.retry_ready, ladder + 4.5 + pilot_requests.SETTLE_QUIET)
        for moment, held in ((ladder + 9.9, True), (ladder + 20, False)):
            clock.monotonic.return_value = moment
            grants.heard_exchange()
            self.assertEqual(grants.recovery.retry_ready, ladder + pilot_requests.SETTLE_MAX)
            # What the worker would be told if it asked for the flood now.
            self.assertEqual(grants.available(again) is None, held)

    async def test_the_receipt_of_a_far_replys_first_flood_withdraws_the_second_and_finishes_the_message(self):
        from repeater.web import pilot_requests
        ingress = await self.visitors("open")
        clock = self.one_clock(1000)
        for number, who in enumerate(("a visitor", "the approved handset")):
            with self.subTest(who=who):
                start, tag = 1000 + 500 * number, 7 + number
                clock.monotonic.return_value = start
                person = self.person(64) if who == "a visitor" else (self.peer, self.origin)
                first = await self.receive(self.dm_from(person, "help", flood=self.seven_relays))
                source = first["request_id"]
                grants = ingress.grants_for(first["public_key"]) if who == "a visitor" else self.sub.grants
                clock.monotonic.return_value = start + 5
                flood, again = self.flooded_first(grants, source, tag=tag, timeout_ms=30000)
                # Earlier directed replies to this radio that got no receipt, one in each table
                # that answers it: the approved handset's link tests have a table of their own.
                tables = (grants,) if who == "a visitor" else (grants, self.sub.bot_dm_grants)
                misses = [(start - 10 - n, 3 - n) for n in range(len(tables))]
                for table, miss in zip(tables, misses):
                    table.missed = miss
                # The receipt is fifteen seconds on its way: later than the worker used to wait, and in time.
                clock.monotonic.return_value = start + 20
                self.assertTrue(grants.unsettled(source))
                self.sub.on_ack(tag)
                # The flood arrived, so it is not sent again. That says nothing about a directed route.
                self.assertNotIn(again, grants.entries)
                self.assertEqual([table.missed for table in tables], misses)
                self.assertFalse(grants.unsettled(source))
                # The person has the reply. A radio that goes on sending the message does so for
                # want of the station's ACK: its attempts are the same request while the
                # opportunity lasts, and no more floods are spent on them (finished).
                recovery = grants.recovery
                moments = (start + pilot_requests.MESSAGE_SECONDS + 1, start + 46,
                           start + pilot_requests.GRANT_SECONDS - 0.01)
                for attempt, moment in enumerate(moments, 1):
                    clock.monotonic.return_value = moment
                    self.assertIsNone(await self.receive(self.retry(person, "help", attempt)))
                    self.assertIs(grants.recovery, recovery)
                # After that, whoever still sends it is answered again.
                clock.monotonic.return_value = start + pilot_requests.GRANT_SECONDS
                later = self.retry(person, "help", 4)
                event = await self.receive(later)
                self.assertEqual(event["request_id"], later.calculate_packet_hash().hex())
        self.assertEqual(ingress.take(), {"seen": 5, "passed": 2, "limited": 0, "repeats": 3})

    async def test_a_new_message_withdraws_both_floods_of_the_reply_before_it(self):
        ingress = await self.visitors("open")
        person = self.person(64)
        first = await self.receive(self.dm_from(person, "help", flood=self.seven_relays))
        grants = ingress.grants_for(first["public_key"])
        flood, again = self.flooded_first(grants, first["request_id"])
        newer = await self.receive(self.dm_from(person, "help"))       # the same words with another timestamp
        self.assertEqual(grants.recovery.source, newer["request_id"])
        for derived in (flood, again):
            self.assertNotIn(derived, grants.entries)
            self.assertIsNone(grants.available(derived))
        # The approved handset's link tests and plain commands are held in two tables. A new
        # message ends the older reply's floods in whichever table held them.
        ping = await self.receive(self.dm_from((self.peer, self.origin), "PING", flood=self.seven_relays))
        tests = self.sub.bot_dm_grants
        self.assertTrue(tests.recoverable(ping["request_id"]))
        flood, again = self.flooded_first(tests, ping["request_id"])
        plain = await self.receive(self.dm("HELP"))
        self.assertIsNone(tests.recovery)
        for derived in (flood, again):
            self.assertNotIn(derived, tests.entries)
        self.assertTrue(self.sub.grants.recoverable(plain["request_id"]))

    async def test_the_receipt_of_a_far_reply_that_a_newer_message_has_overtaken_still_finishes_its_message(self):
        ingress = await self.visitors("open")
        clock = self.one_clock(1000)
        people = {"a visitor": self.person(64), "the approved handset": (self.peer, self.origin)}
        cases = [(who, receipt) for who in people for receipt in (True, False)]
        for number, (who, receipt) in enumerate(cases):
            with self.subTest(who=who, receipt=receipt):
                start, tag, person = 1000 + 500 * number, 7 + 2 * number, people[who]
                clock.monotonic.return_value = start
                older = await self.receive(self.dm_from(person, "help", flood=self.seven_relays))
                # A handset that hears no ACK sends its message again. These attempts arrive below, at 35 and 46 s.
                attempts = [self.retry(person, "help", attempt, flood=self.seven_relays) for attempt in (2, 3)]
                grants = ingress.grants_for(older["public_key"]) if who == "a visitor" else self.sub.grants
                clock.monotonic.return_value = start + 5
                self.flooded_first(grants, older["request_id"], tag=tag, timeout_ms=30000)
                # The person writes again before that flood's receipt is back. The newer message
                # withdraws the older reply's second flood, and is answered by flood as well.
                clock.monotonic.return_value = start + 25
                newer = await self.receive(self.dm_from(person, "mesh", flood=self.seven_relays))
                clock.monotonic.return_value = start + 27
                if receipt:
                    self.sub.on_ack(tag)                 # 22 s after its flood: the older reply arrived
                clock.monotonic.return_value = start + 30
                _, again = self.flooded_first(grants, newer["request_id"], tag=tag + 1, timeout_ms=30000)
                recovery = grants.recovery
                clock.monotonic.return_value = start + 35
                event = await self.receive(attempts[0])
                if not receipt:
                    # No receipt came for the older reply: its message is a request again, as before.
                    self.assertEqual(event["request_id"], attempts[0].calculate_packet_hash().hex())
                    continue
                # The receipt finished the older message as it would have with no newer one: its
                # attempts are the same request, and the newer reply keeps the second flood that
                # a new request withdraws. (The tag of an overtaken reply's flood was forgotten,
                # so its message was answered again, at the cost of the newer reply's second flood.)
                self.assertIsNone(event)
                clock.monotonic.return_value = start + 46
                self.assertIsNone(await self.receive(attempts[1]))
                self.assertIs(grants.recovery, recovery)
                clock.monotonic.return_value = start + 60
                self.assertIsNotNone(grants.available(again))
                if who == "a visitor":
                    self.assertEqual(ingress.take(), {"seen": 4, "passed": 2, "limited": 0, "repeats": 2})


if __name__ == "__main__":
    unittest.main()
