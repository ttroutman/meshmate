"""WYWO pairing commands on the approved handset's authenticated plain-DM path."""

import os
import unittest
from unittest.mock import Mock, patch

from deploy.openhop.bot_events import command
from deploy.openhop.pilot_events import canonical
from mesh_edge.linktest_live import LiveLinkTest, PAIR_HELP, PAIR_UNAVAILABLE
from mesh_edge.service import Platform
from mesh_edge.storage import connect
from tests.test_live_linktest_service import PEER, config, request


def ask(text):
    return request("LLM ASK", "dm") | {"question": text}


class PairOperator(unittest.TestCase):
    def setUp(self):
        self.shadow = Mock()
        self.shadow.clock.return_value = 1_800_000_000
        self.callback = Mock(return_value="Paired radio disconnected.")
        self.live = LiveLinkTest(self.shadow, config(), {}, Mock(), Mock(), chat=Mock(), welcome=Mock(),
                                 topic_shadow=Mock(), pair_command=self.callback)

    def assert_no_chat(self):
        self.shadow.context.assert_not_called()
        for component in (self.live.chat, self.live.topic_shadow, self.live.model, self.live.welcome):
            self.assertFalse(component.mock_calls)

    def test_operator_commands_reach_the_desk_without_chat_or_a_welcome(self):
        for typed in ("WYWO PAIR", "wywo unpair"):
            self.assertIsNone(canonical(typed))
            frame = command(typed, "Demo-Relay", "dm")
            self.assertEqual(frame, {"text": "LLM ASK", "question": typed})
            event = request("LLM ASK", "dm") | frame | {"follow_ups": 4}
            answer = self.live.answer(event)
            self.callback.assert_called_once_with(event)
            self.callback.reset_mock()
            self.assertEqual(answer, self.callback.return_value)
            self.assertNotIn("follow_ups", event)
            with patch.object(self.live.worker.router, "with_hint") as hint:
                self.live.admitted(event, answer)
                hint.assert_not_called()
        self.assert_no_chat()

    def test_never_pair_from_public_stale_or_unverified_input(self):
        base = ask("WYWO PAIR")
        for change in (
            {"type": "linktest_shadow"}, {"public_key": "ef" * 32}, {"verified": False},
            {"recipient_key": "ef" * 32}, {"shadow": True}, {"public_channel": True},
            {"received_at": 1_799_999_975}, {"received_at": 1_800_000_001},
            {"observation": base["observation"] | {"source": "archive"}},
            {"packet_id": "aa" * 32}, {"reception_id": "aa" * 16},
        ):
            self.assertIsNone(self.live.answer(base | change), change)
        self.assertIsNone(self.live.answer(request("LLM ASK", "channel") | {"question": "WYWO UNPAIR"}))
        self.callback.assert_not_called()
        self.assert_no_chat()

    def test_wrong_radio_or_malformed_pairing_gets_fixed_help(self):
        for typed in ("WYWO PAIR?", "WYWO UNPAIR?", "WYWO PAIR 12", "WYWO UNPAIR all",
                      "WYWO PAIR 123456789ABC", "123456789abc"):
            self.assertEqual(self.live.answer(ask(typed)), PAIR_HELP, typed)
        self.callback.assert_not_called()
        self.live.pair_command = None
        self.assertEqual(self.live.answer(ask("WYWO PAIR")), PAIR_UNAVAILABLE)
        self.assert_no_chat()

    def test_suppression_and_invalid_responses_stay_silent(self):
        for value in (None, "line\nbreak", "é" * 76):
            self.callback.return_value = value
            self.assertIsNone(self.live.answer(ask("WYWO PAIR")))
        self.assert_no_chat()

    def platform(self):
        db = connect()
        self.addCleanup(db.close)
        cfg = config().updated(dict(visitors="open", visitor_wywo=True, visitor_review="Offline test review",
                                    wywo=True, channels=("Public",)))
        with patch.dict(os.environ, MESH_EDGE_PILOT_TOKEN_FILE="unused"):
            platform = Platform(db, cfg, clock=self.shadow.clock, linktest_settings={})
        self.addCleanup(platform.worker.shutdown)
        self.addCleanup(platform.linktest_model.close)
        pilot = platform.pilot
        self.addCleanup(pilot.visitors.shadow.db.close)
        transport = pilot.transport
        transport._session, transport.live_negotiated = object(), "dm"
        transport.visitors_negotiated, transport.visitor_wywo_negotiated = "open", True
        with db:
            platform.commands.wywo.register_mentions(PEER, cfg.users[PEER], self.shadow.clock(),
                                                      initial_channels=("Public",))
        return platform

    def test_platform_uses_the_current_armed_session(self):
        platform = self.platform()
        pilot = platform.pilot
        transport = pilot.transport
        event = transport._live_event(ask("WYWO PAIR"))
        self.assertIsNone(pilot.linktest_live(event))
        pilot.responder.arm()
        transport.visitor_wywo_negotiated = False
        self.assertEqual(pilot.linktest_live(event), PAIR_UNAVAILABLE)
        transport.visitor_wywo_negotiated = True
        invitation = r"\bWYWO PAIR [0-9A-F]{12}\b"
        line = pilot.linktest_live(event)
        self.assertRegex(line, invitation)
        self.assertLessEqual(len(line.encode()), 150)
        self.assertNotRegex(pilot.linktest_live(event) or "", invitation)
        transport._session = object()
        self.assertIsNone(pilot.linktest_live(event))
        platform.pilot = None
        self.assertEqual(pilot.linktest_live(event), PAIR_UNAVAILABLE)

    def test_owner_leave_cancels_unused_code_and_unconfirmed_consent(self):
        for claimed in (False, True):
            platform = self.platform()
            community = platform.pilot.visitors.community
            now = self.shadow.clock()
            community.pair_command(PEER, "WYWO PAIR", now)
            self.assertIsNotNone(community.invite)
            if claimed:
                offer = community.handle(dict(type="visitor", text="WYWO PAIR", verified=True,
                                              public_key="de" * 32, recipient_key=platform.config.pilot_companion_key,
                                              pair_code=community.invite[-1], received_at=now), now)
                self.assertIn("YES", offer.text)
                self.assertTrue(community.pending)
            platform.commands.dispatch(request("LEAVE", "dm") | {"type": "dm"})
            self.assertIsNone(community.invite)
            self.assertFalse(community.pending)
