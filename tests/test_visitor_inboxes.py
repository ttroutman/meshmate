"""Exercise the live WYWO visitor queue without submitting anything to a radio."""

import unittest
from unittest.mock import patch

from mesh_edge import features
from mesh_edge.live_help import ACK_WINDOW
from mesh_edge.live_openhop import OpenHopPilot
from tests.test_visitors import CONSOLE, HANDSET, REVIEW, SECOND, VISITOR, DeskCase, config


class VisitorMail(DeskCase):
    def settings(self):
        return config(visitor_wywo=True, hold_policy="APPROVED_MENTIONS", community_review=REVIEW,
                      retention_hours=72, channels=("#austin", "Public", "#sanantonio"))

    def setUp(self):
        super().setUp()
        self.transport.visitor_wywo_negotiated = True

    def message(self, text, key=VISITOR, **fields):
        return super().message(text, key, **fields) | {"alias": "Lake" if key == VISITOR else "Hill"}

    def enroll(self, key=VISITOR):
        self.assertIn("YES", self.answered("REG", key))
        confirmation = self.answered("YES", key)
        self.assertIn("mentions only", confirmation)
        self.assertIn("Public", confirmation)
        self.assertIn("WYWO ADD", confirmation)
        self.assertEqual(self.desk.watches()[key], ["Public"])

    def post(self, text="meet at seven"):
        event = dict(type="channel", public_channel=True, channel="Public", visitor_key=VISITOR,
                     visitor_alias="Lake", sender="Neighbor", timestamp=self.now, packet_id="ef" * 32,
                     text="@[Lake] " + text)
        return self.desk.collect(event)

    def test_access_depends_on_station_policy_and_negotiation(self):
        self.assertFalse(config().visitor_wywo)
        for stage in ("off", "count", "shadow"):
            with self.assertRaises(ValueError):
                config(visitors=stage, visitor_review="", visitor_wywo=True)
        with self.assertRaises(ValueError):
            config(visitor_wywo=1)
        self.transport.visitor_wywo_negotiated = False
        self.assertIn("approval", self.answered("REG"))
        self.assertFalse(self.desk.community.pending)
        self.assertFalse(self.desk.status()["wywo_negotiated"])
        self.assertFalse(self.desk.watches())
        self.assertEqual(self.post(), "collection disabled")

    def test_user_facing_help_matches_permissions(self):
        for line in [features.visitor_help(self.cfg), *features.visitor_pages(self.cfg),
                     features.visitor_overview(self.cfg)]:
            self.assertTrue(line)
            self.assertLessEqual(len(line.encode()), 120)
        self.assertIn("WYWO", self.answered("HELP"))
        self.assertIn("REG", self.answered(question="how do i sign up for held replies"))
        self.assertIn("?", self.answered(question="any messages for me"))
        self.now += 601
        self.assertIn("approval", self.answered("LINK ON"))
        self.assertIn("switched off", self.answered(question="chat on"))
        self.assertIn("only", self.answered("WYWO ALL"))
        self.assertFalse(self.desk.watches())

    def test_two_digit_reply_limit_fits_the_welcome_and_keeps_tour_available(self):
        self.set_limits(per_10m=12, all_per_10m=20, per_day=20, all_per_day=120)
        for welcome in (False, True):
            pages = features.visitor_pages(self.cfg, welcome=welcome)
            self.assertEqual(len(pages), 2)
            self.assertIn("12 replies per 10 min", pages[-1])
            self.assertTrue(all(len(page.encode()) <= 120 for page in pages))
        self.assertIn("TOUR", self.answered("HELP"))

    def test_limit_warning_preserves_the_mail_page_and_only_its_ack_advances_it(self):
        self.enroll()
        self.assertEqual(self.post("a" * 120), "held")
        page = self.cmd.wywo.retrieve(VISITOR, self.now)
        self.assertIsNotNone(page.next_offset)
        decision, reply = self.say("?")
        self.assertEqual(decision, "IN_FLIGHT")
        self.assertTrue(reply.startswith(page.text + " Reply"))
        self.assertIn("Wait 10m.", reply)
        self.assertLessEqual(len(reply.encode()), 150)
        self.assertEqual(self.cmd.wywo.retrieve(VISITOR, self.now), page)
        self.assertTrue(self.ack())
        self.assertEqual(self.cmd.wywo.retrieve(VISITOR, self.now).held_offset, page.next_offset)
        self.assertEqual(self.say("M"), ("visitor limit", None))

    def test_notice_ack_cannot_approve_consent_that_would_expire_before_yes(self):
        self.set_limits(per_day=1)
        self.assertEqual(self.answered("REG"), "Daily reply limit reached. Wait 24h. Then send REG again.")
        self.assertFalse(self.desk.community.pending)
        self.assertFalse(self.desk.receipts)
        self.set_limits(per_day=20)
        self.assertIn("No confirmed", self.answered("YES"))
        self.assertFalse(self.desk.watches())

    def test_rounded_wait_must_leave_time_for_yes(self):
        self.set_limits(per_10m=2)
        self.answered("LLM PING")
        self.now += 10
        self.assertEqual(self.answered("REG"), "Reply limit reached. Wait 10m. Then send REG again.")
        self.assertFalse(self.desk.community.pending)
        self.now += 601
        self.enroll()

    def test_a_signup_question_keeps_its_wait_after_a_missed_reply(self):
        """A YES sent at once meets the limit. The question says how long to wait, even after a miss."""
        self.set_limits(per_10m=3)
        event = self.message("LLM PING")
        event["observation"].update(route="relayed", hops=2, path_hashes=["a57e", "06be"], snr_db=-3.5)
        self.assertEqual(self.desk.offer(event), "QUEUED")
        self.now += 1.1
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        # Neither the reply nor its flood is confirmed.
        self.now += ACK_WINDOW + 1
        self.assertEqual(self.desk.step(), "IN_FLIGHT")
        self.now += ACK_WINDOW + 1
        self.desk.step()
        self.now += 280
        question = self.answered("REG")
        self.assertIn("YES in 10 min.", question)
        self.assertTrue(question.endswith(" Reply limit. Wait 5m."), question)
        self.assertEqual(self.say("YES"), ("visitor limit", None))
        self.now += 300
        self.assertIn("mentions only", self.answered("YES"))

    def test_only_acknowledged_delivery_changes_one_inbox(self):
        self.enroll()
        self.enroll(SECOND)
        self.assertEqual(self.post(), "held")
        self.assertIn("No held", self.answered("?", SECOND))
        self.assertIn("meet at seven", self.say("?")[1])
        self.assertFalse(self.desk.acknowledge(42))
        self.now += 601
        self.desk.prune()
        self.assertFalse(self.desk.receipts)
        self.assertFalse(self.ack())
        self.assertIn("meet at seven", self.answered("M"))
        self.assertIn("No held", self.answered("?"))
        self.assertNotIn("Lake", str(self.desk.status()))

    def test_no_registration_after_unconfirmed_prompt_or_disconnect(self):
        self.assertIn("YES", self.say("REG")[1])
        self.desk.disconnected()
        self.assertFalse(self.ack())
        self.assertIn("REG", self.answered("YES"))
        self.assertFalse(self.desk.watches())
        self.assertFalse(self.desk.receipts)
        self.assertFalse(self.desk.community.pending)

    def test_delayed_ack_and_yes_use_their_actual_arrival_order(self):
        send = self.transport.send_directed

        def slow_send(*args, **kwargs):
            self.now += 2
            return send(*args, **kwargs)

        # The second ACK arrives while the station is still confirming the handoff.
        for key, offset, expected in ((VISITOR, 7, "No confirmed"), (SECOND, -1, "mentions only")):
            with patch.object(self.transport, "send_directed", side_effect=slow_send):
                self.assertIn("YES", self.say("REG", key)[1])
            handed = self.now
            self.now += 9
            self.assertTrue(self.desk.acknowledge(self.transport.sent[-1][3], handed + offset))
            yes = self.message("YES", key) | {"received_at": handed + 6}
            self.assertEqual(self.desk.offer(yes), "QUEUED")
            self.assertEqual(self.desk.step(), "IN_FLIGHT")
            self.assertIn(expected, self.transport.sent[-1][1])
            self.assertTrue(self.ack())
        self.assertEqual(self.desk.watches(), {SECOND: ["Public"]})

    def test_timely_ack_cannot_revive_a_prompt_that_expired_in_the_queue(self):
        self.assertIn("YES", self.say("REG")[1])
        arrived = self.now + 1
        self.now += 601
        self.assertTrue(self.desk.acknowledge(self.transport.sent[-1][3], arrived))
        self.assertIsNone(self.desk.community.pending[VISITOR].delivered)
        self.assertIn("No confirmed", self.answered("YES"))
        self.assertFalse(self.desk.watches())

    def test_ack_arriving_at_deadline_cannot_advance_mail_but_a_queued_timely_ack_can(self):
        self.enroll()
        self.assertEqual(self.post("x" * 120), "held")
        page = self.cmd.wywo.retrieve(VISITOR, self.now)
        self.assertIsNotNone(page.next_offset)
        self.assertEqual(self.say("?")[0], "IN_FLIGHT")
        handed = self.now
        self.now += ACK_WINDOW + 6
        self.assertFalse(self.desk.acknowledge(self.transport.sent[-1][3], handed + ACK_WINDOW))
        self.assertEqual(self.cmd.wywo.retrieve(VISITOR, self.now), page)
        self.now += 601
        self.assertEqual(self.say("M")[0], "IN_FLIGHT")
        tag, handed = self.transport.sent[-1][3], self.now
        self.now += ACK_WINDOW + 6
        self.assertTrue(self.desk.acknowledge(tag, handed + ACK_WINDOW - 1))
        self.assertFalse(self.desk.acknowledge(tag, handed + ACK_WINDOW - 1))
        self.assertEqual(self.cmd.wywo.retrieve(VISITOR, self.now).held_offset, page.next_offset)

    def test_revoke_or_pause_works_with_no_transmit_budget(self):
        self.enroll()
        self.assertEqual(self.post(), "held")
        self.assertIn("meet at seven", self.say("?")[1])
        self.assertEqual(self.say("CLEAR")[0], "visitor limit")
        self.assertTrue(self.ack())
        self.assertEqual(self.cmd.wywo.waiting(VISITOR, self.now), (True, 0))
        self.desk.pause(True)
        self.assertFalse(self.desk.watches())
        self.assertEqual(self.post(), "collection disabled")
        self.assertEqual(self.say("LEAVE")[0], "paused")
        self.desk.pause(False)
        self.assertFalse(self.desk.watches())
        self.assertEqual(self.cmd.wywo.waiting(VISITOR, self.now), (False, 0))

    def test_delayed_duplicate_clear_cannot_erase_newer_mail(self):
        self.enroll()
        event = self.message("CLEAR")
        self.assertEqual(self.desk.offer(event), "QUEUED")
        self.now += 65
        self.assertEqual(self.post(), "held")
        copy = event | {"received_at": self.now}
        self.assertEqual(self.desk.offer(copy), "duplicate request")
        self.desk.stale(copy)
        self.assertEqual(self.cmd.wywo.waiting(VISITOR, self.now), (True, 1))

    def test_cannot_send_a_queued_quote_after_operator_revocation(self):
        self.enroll()
        self.assertEqual(self.post(), "held")
        self.assertEqual(self.desk.offer(self.message("?")), "QUEUED")
        self.desk.revoke_wywo(VISITOR)
        self.now += 2
        self.assertIsNone(self.desk.step())
        self.assertFalse(self.desk.jobs)
        self.assertFalse(self.desk.watches())
        self.assertNotIn("meet at seven", str(self.transport.sent))


class VisitorScope(unittest.TestCase):
    def setUp(self):
        self.transport = OpenHopPilot("unused", "Demo-Relay", CONSOLE, HANDSET, live_commands=True,
                                      visitors="named", visitor_keys=(VISITOR,), visitor_wywo=True)
        self.hello = dict(type="connected", public_key=HANDSET, recipient_key=CONSOLE, verified_channels=[],
                          wywo_session="ff" * 16, available_channels=["Public"], visitors="named", visitor_wywo=True)
        self.frame = dict(type="channel", public_key=HANDSET, recipient_key=CONSOLE, packet_id="ee" * 32,
                          channel="Public", text="@[Lake] message", sender="Hill", public_channel=True,
                          timestamp=1800000000, visitor_key=VISITOR, visitor_alias="Lake")

    def test_visitor_cannot_expand_scope_or_inherit_the_approved_handsets_watches(self):
        t = self.transport
        t._event(self.hello)
        t.wywo_watching = {"Public"}
        self.assertIsNone(t._event(self.frame))
        matching = {VISITOR: ["Public"]}
        received = dict(watching=[], available_channels=["Public"], visitor_watches=matching)
        with patch.object(t, "_post", return_value=received):
            t.sync_wywo([], visitor_watches=matching)
        self.assertEqual(t._event(self.frame)["visitor_key"], VISITOR)
        self.assertIsNone(t._event({k: v for k, v in self.frame.items() if not k.startswith("visitor_")}))
        for change in (dict(visitor_key=HANDSET), dict(visitor_key=SECOND), dict(visitor_alias=""),
                       dict(all_posts=True), dict(trial_token="ab" * 8)):
            with self.assertRaises(ValueError):
                t._event(self.frame | change)
        with patch.object(t, "_post", return_value=received), self.assertRaises(ValueError):
            t.sync_wywo([], visitor_watches={})
        self.assertFalse(t.visitor_watches)
