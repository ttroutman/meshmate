"""Routing of an explicitly paired inbox over the existing openHop watch protocol."""

import time
import unittest
from unittest.mock import Mock

from mesh_edge.commands import Commands
from mesh_edge.live_openhop import OpenHopPilot
from mesh_edge.pilot import PilotSession
from mesh_edge.storage import connect
from tests.test_visitors import CONSOLE, HANDSET, REVIEW, SECOND, config


class PairCapture(unittest.TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.now = 1800000000
        cfg = config(visitor_wywo=True, channels=("Public", "#austin"),
                     hold_policy="APPROVED_MENTIONS", community_review=REVIEW)
        cmd = Commands(self.db, cfg, lambda: self.now)
        self.store = cmd.wywo
        self.store.register_mentions(HANDSET, "Tester", self.now, initial_channels=("#austin",))
        self.transport = OpenHopPilot("unused", "Demo-Relay", CONSOLE, HANDSET, live_commands=True,
                                     visitors="open", visitor_wywo=True, trial_channel="#testing")
        catalog = ["Public", "#austin", "#testing"]
        self.transport._event(dict(type="connected", public_key=HANDSET, recipient_key=CONSOLE,
                                   verified_channels=[], wywo_session="ff" * 16, available_channels=catalog,
                                   visitors="open", visitor_wywo=True, wywo_all_posts=True))
        self.transport._post = lambda body, endpoint: dict(
            watching=body["channels"], all_posts=body["all_posts"], available_channels=catalog,
            visitor_watches=body.get("visitor_watches", {}))
        self.desk = Mock(paused=False, watch_revision=0)
        self.desk.wywo_ready.return_value = True
        self.desk.busy.return_value = False
        self.desk.watches.return_value = {SECOND: ["Public"]}
        self.desk.paired_channels.return_value = ("Public",)
        self.session = PilotSession(self.transport, Mock(), cmd.collect, wywo=self.store, visitors=self.desk)
        self.session.connected, self.session.generation = True, 1
        self.seq = 0

    def post(self, channel="Public", text="@[Tester] hello", **fields):
        self.seq += 1
        event = self.transport._event(dict(
            type="channel", public_channel=True, public_key=HANDSET, recipient_key=CONSOLE,
            channel=channel, text=text, sender="Alex", timestamp=self.now, packet_id=f"{self.seq:064x}", **fields))
        self.assertIsNotNone(event)
        queue = self.session.visitor_events if "visitor_key" in event else self.session.events
        queue.put_nowait((1, time.monotonic(), event))
        return event

    def test_pair_watch_is_independent_of_approved_channels_and_pause(self):
        self.store.set_all_posts(HANDSET, True, self.now)
        self.session.drain()
        self.assertEqual(self.transport.wywo_watching, {"#austin", "Public"})
        self.assertEqual(self.transport.wywo_all_post_watching, {"#austin"})
        self.db.execute("UPDATE registrations SET paused=1 WHERE public_key=?", (HANDSET,))
        self.session.drain()
        self.assertEqual(self.transport.wywo_watching, {"Public"})
        self.assertFalse(self.transport.wywo_all_post_watching)
        event = self.post()
        self.session.drain()
        self.desk.collect_paired.assert_called_once_with(event)
        self.assertEqual(self.store.waiting(HANDSET, self.now), (True, 0))
        # The owner can unlink a radio without changing the visitor watch revision.
        self.desk.paired_channels.return_value = ()
        self.session.drain()
        self.assertFalse(self.transport.wywo_watching)
        self.assertEqual(self.transport.visitor_watches, {SECOND: {"Public"}})

    def test_all_post_copy_requires_an_independent_mention_and_a_separate_watch(self):
        self.store.set_all_posts(HANDSET, True, self.now)
        self.desk.paired_channels.return_value = ("#austin", "#testing")
        self.session.drain()
        for text in ("ordinary post", "@[Alex] hello", "@[Tester] hello @[Alex]", "@[Tester] !nohold hello"):
            self.post("#austin", text, all_posts=True)
        mention = self.post("#austin", "@[tester] hello", all_posts=True)
        self.post("#testing", trial_token="ab" * 8)
        visitor = self.post("Public", "@[Lake] hello", visitor_key=SECOND, visitor_alias="Lake")
        self.session.drain()
        self.desk.collect_paired.assert_called_once_with(mention)
        self.assertIs(mention["all_posts"], True)
        self.desk.collect.assert_called_once_with(visitor)
        self.assertEqual(self.store.waiting(HANDSET, self.now), (True, 4))

    def test_visitor_controls_keep_their_order_even_when_the_visitor_queue_is_full(self):
        self.session.drain()
        order = []
        self.desk.offer.side_effect = lambda event: order.append(event["text"])
        self.desk.collect_paired.side_effect = lambda event: order.append("mention")
        size = self.session.visitor_events.maxsize
        for i in range(size):
            command = "PAUSE" if i == 0 else "HELP"
            self.session.visitor_events.put_nowait((1, time.monotonic(), dict(type="visitor", text=command)))
        self.post()
        self.session.drain()
        self.assertEqual(order, ["PAUSE"] + ["HELP"] * (size - 1) + ["mention"])

    def test_station_pause_or_loss_of_negotiation_stops_only_the_paired_copy(self):
        self.desk.paired_channels.return_value = ("Public", "#austin")
        self.session.drain()
        self.post("#austin")
        self.desk.paused = True
        self.session.drain()
        self.assertEqual(self.transport.wywo_watching, {"#austin"})
        self.desk.paused = False
        self.desk.wywo_ready.return_value = False
        self.post("#austin")
        self.session.drain()
        self.assertEqual(self.transport.wywo_watching, {"#austin"})
        self.desk.collect_paired.assert_not_called()
        self.assertEqual(self.store.waiting(HANDSET, self.now), (True, 2))
