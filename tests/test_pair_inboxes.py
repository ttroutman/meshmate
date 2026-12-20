"""Exercise pairing through the worker with synthetic keys, a simulated clock and no radio."""

import re

from mesh_edge import visitors
from mesh_edge.tour import GAP_SECONDS
from mesh_edge.community_wywo import CommunityWYWO
from tests.test_visitors import CONSOLE, HANDSET, REVIEW, SECOND, VISITOR, DeskCase, config


PAIR = re.compile(r"\bWYWO PAIR [0-9a-fA-F]{12}\b")


class PairedInboxes(DeskCase):
    def settings(self):
        return config(visitor_wywo=True, hold_policy="APPROVED_MENTIONS", community_review=REVIEW,
                      retention_hours=72, channels=("#austin", "Public", "#sanantonio"))

    def setUp(self):
        super().setUp()
        self.transport.visitor_wywo_negotiated = True
        self.set_limits(per_10m=6, per_day=20, all_per_10m=12, all_per_day=120)
        self.mail = self.cmd.wywo
        with self.db:
            self.mail.register_mentions(HANDSET, self.cfg.users[HANDSET], self.now,
                                        initial_channels=("Public", "#sanantonio"))

    def owner(self, question="WYWO PAIR", **changes):
        event = self.message(None, HANDSET, question=question)
        return self.desk.pair_command(event | dict(type="linktest_live", via="dm") | changes)

    def command(self, text):
        return self.cmd.dispatch(self.message(text, HANDSET) | {"type": "dm"}).text

    def invitation(self):
        reply = self.owner()
        self.assertRegex(reply, PAIR)
        invite = PAIR.search(reply).group()
        self.assertNotIn(invite.split()[-1], self.stored())
        self.assertNotIn(invite.split()[-1], str(self.desk.status()))
        return invite

    def accept(self):
        # The companion cannot supply a unique alias when both handsets share a name.
        terms = self.answered(question=self.invitation())
        self.assertIn("YES", terms)
        self.assertIn("Public", terms)
        self.assertIn("@[Tester]", terms)
        self.assertIsNone(self.mail.saved_channels(VISITOR))
        self.assertIn("Paired", self.answered("YES"))
        self.assertEqual(self.mail.saved_channels(VISITOR), ("Public",))
        self.assertEqual(self.desk.paired_channels(), ("Public",))
        self.assertEqual(self.cfg.users, {HANDSET: "Tester"})

    def packet(self, text="@[Tester] meet at seven", **changes):
        self.sequence += 1
        return dict(type="channel", public_channel=True, channel="Public", text=text,
                    sender="Neighbor", timestamp=self.now, packet_id=f"{self.sequence:064x}") | changes

    def receive(self, event):
        self.cmd.collect(event)
        self.desk.collect_paired(event)

    def waiting(self, key):
        return self.mail.waiting(key, self.now)

    def test_only_registered_approved_handset_can_issue_invitation_by_dm(self):
        for fields in (dict(public_key=VISITOR), dict(public_key=CONSOLE), dict(recipient_key=SECOND),
                       dict(verified=False), dict(via="#bot"), dict(type="visitor")):
            with self.subTest(fields=fields):
                self.assertNotRegex(self.owner(**fields) or "", PAIR)
        self.command("LEAVE")
        self.assertNotRegex(self.owner() or "", PAIR)
        self.assertFalse(self.desk.paired_channels())

    def test_duplicate_name_can_pair_without_a_welcome_consuming_the_reply_budget(self):
        self.set_limits(per_10m=3, all_per_10m=6)
        self.assertIn("WYWO PAIR", self.answered("REG"))
        terms = self.answered(question=self.invitation().lower(), follow_ups=2)
        self.assertIn("YES", terms)
        self.assertFalse(self.desk.status()["welcomes_under_way"])
        self.answered("YES")
        self.assertEqual(self.desk.paired_channels(), ("Public",))

    def test_the_owners_second_radio_has_the_owners_limits_and_leaves_the_guests_theirs(self):
        self.set_limits(per_10m=12, all_per_10m=20, per_day=20, all_per_day=120)
        self.cfg = self.gov.config = self.cfg.updated({"user_per_10m": 8})
        ref = self.desk._ref(VISITOR)
        self.answered("LLM PING", follow_ups=2)
        for _ in range(2):
            self.assertIsNone(self.desk.step())
            self.now += GAP_SECONDS
            self.assertEqual(self.desk.step(), "IN_FLIGHT")
            self.assertTrue(self.ack())
        self.answered("HELP")
        # Until it is paired it is a guest like any other, inside the limits for all visitors.
        self.assertEqual(self.desk._caps(VISITOR), visitors.guest_caps(self.cfg))
        self.assertIsNone(self.desk._apart())
        self.assertEqual(self.desk.status()["replies_10m"], 4)
        self.assertIsNone(self.desk.status()["second_radio_10m"])
        self.accept()
        # Paired, it is the owner's own radio: the approved handset's numbers, counted apart.
        self.assertEqual(self.desk._caps(VISITOR), visitors.owner_caps(self.cfg))
        self.assertEqual(self.desk._caps(SECOND), visitors.guest_caps(self.cfg))
        self.assertEqual(self.desk._apart(), ref)
        # What it was sent as a guest stays in the guests' count.
        guests = self.desk.status()["replies_10m"]
        self.assertGreaterEqual(guests, 4)
        self.answered("WYWO ADD #austin")
        self.receive(self.packet())
        self.assertIn("meet at seven", self.answered("?"))
        self.assertNotIn("limit", self.answered("?"))
        # Its eighth answer in ten minutes is the approved handset's limit (user_per_10m), not a guest's twelfth.
        self.assertEqual((self.desk.ledger.own(ref, self.now), self.desk.ledger.sent(ref, self.now)), ((7, 7), (9, 9)))
        self.assertIn("Reply limit reached", self.answered("?"))
        self.assertEqual(self.say("?")[0], "visitor limit")
        # None of it used the guests' limits: another person registers and has a guest's twelve.
        self.assertEqual(self.desk.status()["replies_10m"], guests)
        self.assertEqual(self.desk.status()["second_radio_10m"], 9 + guests - 4)
        for command in ("REG", "YES"):
            request = self.message(command, SECOND) | {"alias": "Neighbor"}
            self.assertEqual(self.desk.offer(request), "QUEUED")
            self.now += 1.1
            self.assertEqual(self.desk.step(), "IN_FLIGHT")
            self.assertTrue(self.ack())
        self.assertEqual(self.mail.saved_channels(SECOND), ("Public",))
        for _ in range(9):
            self.assertNotIn("limit", self.answered("?", SECOND))
        self.assertIn("Reply limit reached", self.answered("?", SECOND))
        self.assertEqual(self.say("?", SECOND)[0], "visitor limit")
        self.assertEqual(self.desk.status()["replies_10m"], guests + 12)
        # Pausing its mentions does not make it a guest again. Unpairing does.
        self.now += 601
        self.answered("PAUSE")
        self.assertEqual(self.desk._caps(VISITOR), visitors.owner_caps(self.cfg))
        day = self.desk.status()["replies_24h"]
        self.owner("WYWO UNPAIR")
        self.assertEqual(self.desk._caps(VISITOR), visitors.guest_caps(self.cfg))
        self.assertIsNone(self.desk._apart())
        # What it was sent while paired stays out of the guests' count after the pairing ends.
        self.assertEqual(self.desk.status()["replies_24h"], day)
        self.assertIsNone(self.desk.status()["second_radio_24h"])

    def test_the_owners_second_radio_is_held_to_the_owners_transmissions_and_never_to_the_guests(self):
        self.set_limits(per_10m=3, all_per_10m=6, per_day=10, all_per_day=60)
        self.cfg = self.gov.config = self.cfg.updated({"user_per_10m": 30, "global_per_10m": 7})
        self.accept()
        ledger, ref, other = self.desk.ledger, self.desk._ref(VISITOR), self.desk._ref(SECOND)
        caps = self.desk._caps(VISITOR)
        self.assertEqual(ledger.sent(ref, self.now), (2, 2))
        before = ledger.pool(self.now)

        def refusal(who, kind="reply", **fields):
            return ledger.refusal(who, kind, self.now, self.cfg, **fields)

        with self.db:
            for n in range(6):
                ledger.record(f"guest{n}", other if n < 3 else None, None, self.now, "ACKNOWLEDGED", 300, None, "reply")
        # The guests' ten minutes are full. The owner's radio is answered all the same.
        self.assertEqual(refusal(other), "visitor limit")
        self.assertEqual(refusal(None, "welcome"), "all visitors limit")
        self.assertIsNone(refusal(ref, caps=caps))
        with self.db:
            for n in range(4):
                ledger.record(f"owner{n}", ref, None, self.now, "UNKNOWN_DELIVERY", 300, None,
                              "reply" if n % 2 else "resend", owner=True)
        # Six transmissions to it, of seven: four answers, two of them sent twice.
        self.assertEqual((ledger.own(ref, self.now), ledger.sent(ref, self.now)), ((6, 4), (6, 6)))
        self.assertIsNone(refusal(ref, caps=caps))
        self.assertIsNone(refusal(ref, "resend", caps=caps))
        # The seventh is the last one for these ten minutes, and says so.
        self.assertEqual(ledger.limit_wait(ref, "reply", self.now, self.cfg, (), 0, caps), ("Reply", 600))
        self.assertEqual(ledger.limit_wait(None, "welcome", self.now, self.cfg, (), 0, None), ("Shared reply", 600))
        with self.db:
            ledger.record("owner4", ref, None, self.now, "UNKNOWN_DELIVERY", 300, None, "reply", owner=True)
        self.assertEqual(refusal(ref, caps=caps), "owner limit")
        self.assertEqual(refusal(ref, "resend", caps=caps), "owner limit")
        # And the guests' count never moved, though its airtime counts for everyone.
        self.assertEqual(ledger.pool(self.now)[:3], (before[0] + 6, before[1] + 6, before[2] + 11 * 300))
        # Nor does it once the pairing ends, or the radio leaves.
        self.owner("WYWO UNPAIR")
        self.assertEqual(ledger.pool(self.now)[:2], (before[0] + 6, before[1] + 6))
        with self.db:
            ledger.forget(ref)
        self.assertEqual(ledger.pool(self.now)[:2], (before[0] + 6, before[1] + 6))

    def test_restarting_preserves_accepted_pair_only(self):
        invitation = self.invitation()
        self.desk.community = CommunityWYWO(self.mail)
        self.assertNotIn("YES", self.answered(question=invitation))
        self.accept()
        self.desk.community = CommunityWYWO(self.mail)
        self.assertEqual(self.desk.paired_channels(), ("Public",))
        self.receive(self.packet())
        self.assertIn("meet at seven", self.answered("?"))

    def test_guessed_code_does_not_create_an_inbox(self):
        invite = self.invitation()
        wrong = invite[:-1] + ("0" if invite[-1] != "0" else "1")
        self.answered(question=wrong)
        self.answered("YES")
        self.assertIsNone(self.mail.saved_channels(VISITOR))

    def test_expired_code_does_not_create_an_inbox(self):
        invite = self.invitation()
        self.now += 600
        self.desk.prune()
        self.answered(question=invite)
        self.answered("YES")
        self.assertIsNone(self.mail.saved_channels(VISITOR))
        self.assertFalse(self.desk.paired_channels())

    def test_owner_can_cancel_a_pending_pair_before_confirmation(self):
        self.assertIn("YES", self.answered(question=self.invitation()))
        self.owner("WYWO UNPAIR")
        self.answered("YES")
        self.assertIsNone(self.mail.saved_channels(VISITOR))
        self.assertFalse(self.desk.paired_channels())

    def test_only_the_claiming_key_can_confirm_and_the_code_is_single_use(self):
        invite = self.invitation()
        self.assertIn("YES", self.answered(question=invite))
        self.answered(question=invite, key=SECOND)
        self.answered("YES", SECOND)
        self.assertIsNone(self.mail.saved_channels(SECOND))
        self.assertIsNone(self.mail.saved_channels(VISITOR))
        self.answered("YES")
        self.assertEqual(self.mail.saved_channels(VISITOR), ("Public",))
        self.answered(question=invite, key=SECOND)
        self.answered("YES", SECOND)
        self.assertIsNone(self.mail.saved_channels(SECOND))
        self.receive(self.packet())
        self.assertIn("meet at seven", self.answered("?"))
        self.assertNotIn("meet at seven", self.answered("?", SECOND))

    def test_missing_ack_or_expired_terms_cannot_be_confirmed(self):
        self.assertIn("YES", self.say(question=self.invitation())[1])
        self.now += 121
        self.desk.prune()
        self.assertFalse(self.ack())
        self.answered("YES")
        self.assertIsNone(self.mail.saved_channels(VISITOR))
        self.assertIn("YES", self.answered(question=self.invitation()))
        self.now += 600
        self.desk.prune()
        self.answered("YES")
        self.assertIsNone(self.mail.saved_channels(VISITOR))
        self.assertFalse(self.desk.paired_channels())

    def test_no_backfill_and_each_handset_reads_its_own_copy(self):
        old = self.packet("@[Tester] before pairing")
        self.receive(old)
        self.now += 5
        self.accept()
        self.assertEqual(self.waiting(VISITOR), (True, 0))
        self.desk.collect_paired(old)
        self.assertEqual(self.waiting(VISITOR), (True, 0))
        self.receive(self.packet())
        self.assertEqual(self.waiting(HANDSET), (True, 2))
        self.assertEqual(self.waiting(VISITOR), (True, 1))
        self.assertIn("meet at seven", self.answered("?"))
        self.assertEqual(self.waiting(VISITOR), (True, 0))
        self.assertEqual(self.waiting(HANDSET), (True, 2))
        self.assertIn("before pairing", self.command("?"))

    def test_owner_leaving_revokes_future_copies_without_erasing_the_partner_inbox(self):
        self.accept()
        self.receive(self.packet())
        self.command("LEAVE")
        self.assertFalse(self.desk.paired_channels())
        self.assertIsNone(self.mail.saved_channels(HANDSET))
        self.receive(self.packet("@[Tester] after leaving"))
        self.assertEqual(self.waiting(VISITOR), (True, 1))
        self.assertIn("meet at seven", self.answered("?"))

    def test_partner_adds_a_channel_while_the_approved_handset_is_paused(self):
        self.accept()
        self.command("PAUSE")
        self.assertFalse(self.mail.active_watches(HANDSET))
        self.receive(self.packet(channel="#sanantonio"))
        earlier = self.packet(channel="#austin")
        self.receive(earlier)
        self.now += 5
        self.assertIn("Added #austin", self.answered("WYWO ADD #austin"))
        self.assertEqual(set(self.desk.paired_channels()), {"Public", "#austin"})
        self.assertNotIn("#austin", self.mail.saved_channels(HANDSET))
        self.desk.collect_paired(earlier)
        self.assertEqual(self.waiting(VISITOR), (True, 0))
        self.receive(self.packet(channel="#austin"))
        self.assertEqual(self.waiting(VISITOR), (True, 1))
        self.assertEqual(self.waiting(HANDSET), (True, 0))
        self.answered("WYWO DEL #austin")
        self.receive(self.packet(channel="#austin"))
        self.assertEqual(self.desk.paired_channels(), ("Public",))
        self.assertEqual(self.waiting(VISITOR), (True, 1))

    def test_all_posts_never_transfers_and_sender_veto_applies(self):
        with self.db:
            self.mail.set_all_posts(HANDSET, True, self.now)
        self.accept()
        self.answered("WYWO ALL")
        self.assertFalse(self.mail.all_post_consent(VISITOR))
        scope = dict(all_posts=True, watch_owner=HANDSET)
        for text in ("ordinary conversation", "@[Tester] !nohold skip", "@[Lake] other person",
                     "@[Tester] hello @[Lake]"):
            self.receive(self.packet(text, **scope))
        self.assertEqual(self.waiting(HANDSET), (True, 3))
        self.assertEqual(self.waiting(VISITOR), (True, 0))
        packet = self.packet("@[TeStEr] hello", **scope)
        self.receive(packet)
        self.receive(packet)
        self.assertEqual(self.waiting(VISITOR), (True, 1))
        self.assertIn("hello", self.answered("?"))
        self.assertEqual(self.waiting(HANDSET), (True, 4))

    def test_only_public_channel_mentions_are_eligible(self):
        self.accept()
        for fields in (dict(public_channel=False), dict(type="dm"), dict(channel="#extra"),
                       dict(trial_token="ab" * 8), dict(visitor_key=SECOND, visitor_alias="Tester"),
                       dict(all_posts=True, watch_owner=SECOND), dict(text="@[Tester] !nohold hello")):
            with self.subTest(fields=fields):
                self.desk.collect_paired(self.packet(**fields))
                self.assertEqual(self.waiting(VISITOR), (True, 0))

    def test_partner_privacy_commands_cannot_modify_owner_mail(self):
        self.accept()
        self.answered("PAUSE")
        self.assertFalse(self.desk.paired_channels())
        self.receive(self.packet())
        self.assertEqual(self.waiting(VISITOR), (True, 0))
        self.answered("RESUME")
        self.receive(self.packet())
        self.assertEqual(self.waiting(VISITOR), (True, 1))
        self.answered("CLEAR")
        self.assertEqual(self.waiting(VISITOR), (True, 0))
        self.receive(self.packet())
        self.answered("LEAVE")
        self.assertIsNone(self.mail.saved_channels(VISITOR))
        self.assertFalse(self.desk.paired_channels())
        self.assertEqual(self.waiting(HANDSET), (True, 3))

    def test_unpair_stops_new_copies_and_preserves_existing_mail(self):
        self.accept()
        self.receive(self.packet())
        self.owner("WYWO UNPAIR")
        self.assertFalse(self.desk.paired_channels())
        self.receive(self.packet("@[Tester] after unpair"))
        self.assertEqual(self.waiting(HANDSET), (True, 2))
        self.assertEqual(self.waiting(VISITOR), (True, 1))
        self.assertIn("meet at seven", self.answered("?"))
        self.assertEqual(self.waiting(VISITOR), (True, 0))

    def test_replacing_a_partner_never_transfers_previous_posts(self):
        self.accept()
        self.receive(self.packet("@[Tester] first partner"))
        self.assertNotRegex(self.owner(), PAIR)
        self.owner("WYWO UNPAIR")
        self.assertIn("YES", self.answered(question=self.invitation(), key=SECOND))
        self.assertIn("Paired", self.answered("YES", SECOND))
        self.receive(self.packet("@[Tester] second partner"))
        self.assertEqual(self.waiting(VISITOR), (True, 1))
        self.assertEqual(self.waiting(SECOND), (True, 1))
        self.assertIn("first partner", self.answered("?", VISITOR))
        self.assertIn("second partner", self.answered("?", SECOND))
