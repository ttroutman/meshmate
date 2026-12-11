"""Self-service mention inboxes on the same worker and database as the approved handset."""

import unittest
from unittest.mock import patch

from mesh_edge.commands import Commands
from mesh_edge.community_wywo import FULL, MAX_MEMBERS, UNAVAILABLE, CommunityWYWO, purge_unlisted
from mesh_edge.storage import connect
from mesh_edge.wywo_channels import valid_alias
from tests.test_visitors import CONSOLE, HANDSET, REVIEW, SECOND, VISITOR, config


class Inboxes(unittest.TestCase):
    def setUp(self):
        self.now = 1800000000
        self.serial = 0
        self.db = connect()
        self.addCleanup(self.db.close)
        self.cfg = config(visitor_wywo=True, hold_policy="APPROVED_MENTIONS", community_review=REVIEW,
                          retention_hours=72, channels=("Public", "#austin"))
        self.commands = Commands(self.db, self.cfg, lambda: self.now)
        self.wywo = self.commands.wywo
        self.wywo.available_channels = frozenset(("Public", "#austin", "#testing", "#extra"))
        self.mail = CommunityWYWO(self.wywo)

    def dm(self, text, key=VISITOR, alias="Alex", **changes):
        event = dict(type="visitor", verified=True, public_key=key, recipient_key=CONSOLE,
                     received_at=self.now, text=text, alias=alias)
        answer = self.mail.handle(event | changes, self.now)
        if answer is not None:
            self.assertLessEqual(len(answer.text.encode()), 150)
            self.assertTrue(answer.text.isprintable())
        self.assertFalse(self.db.in_transaction)
        return answer

    def enroll(self, key=VISITOR, alias="Alex"):
        question = self.dm("REG", key, alias)
        self.assertIsNotNone(question.consent, question.text)
        self.assertTrue(self.mail.ack(key, question, self.now))
        self.assertIn("Signed up", self.dm("YES", key, alias).text)

    def post(self, text="@[Alex] Hello", key=VISITOR, alias="Alex", **changes):
        self.serial += 1
        event = dict(type="channel", sender="Sender", public_channel=True, channel="Public",
                     visitor_key=key, visitor_alias=alias, text=text,
                     timestamp=self.now, packet_id=f"{self.serial:064x}")
        return self.mail.collect(event | changes, self.now)

    def count(self, table, key=VISITOR):
        return self.db.execute(f"SELECT count(*) FROM {table} WHERE public_key=?", (key,)).fetchone()[0]

    def test_authorization_and_command_boundaries(self):
        for change in (dict(verified=False), dict(verified=1), dict(type="dm"), dict(recipient_key=HANDSET),
                       dict(shadow=True), dict(key=HANDSET), dict(key=CONSOLE), dict(key="abcd")):
            with self.subTest(change=change):
                self.assertIsNone(self.dm("REG", **change))
        for command in ("LINK ON", "LINK", "CHAT ON", "WYWO TEST", "WYWO TEST #TESTING", "LEAVE",
                        "WYWO DEL #", "WYWO ADD private", "WYWO CHANNELS 0", "? Alex", "REG Alex"):
            self.assertFalse(self.mail.handles(command))
            self.assertIsNone(self.dm(command))
        self.assertFalse(self.mail.pending)
        self.cfg.visitors, self.cfg.visitor_keys = "named", (VISITOR,)
        self.assertIsNone(self.dm("REG", SECOND))
        self.enroll()
        self.assertEqual(self.cfg.users, {HANDSET: "Tester"})
        self.cfg.visitor_wywo = False
        self.assertIsNone(self.dm("?"))
        self.assertFalse(self.mail.watches())
        self.assertNotEqual(self.post(), "held")

    def test_consent_requires_same_key_terms_and_delivered_prompt(self):
        self.assertIn("REG", self.dm("YES").text)
        question = self.dm("REG")
        self.assertIn("key/name", question.text)
        self.assertIn("72h", question.text)
        self.assertIn("public @mentions", question.text)
        self.assertIn("LEAVE", question.text)
        self.assertFalse(self.mail.ack(SECOND, question, self.now))
        self.assertIn("REG", self.dm("YES").text)
        self.assertFalse(self.mail.ack(VISITOR, question, self.now))
        self.assertFalse(self.mail.watches())
        self.assertEqual(self.count("registrations"), 0)
        for change in ("identity", "age", "policy", "retention", "stale_yes", "restart", "leave", "all"):
            with self.subTest(change=change):
                question = self.dm("REG")
                self.assertTrue(self.mail.ack(VISITOR, question, self.now))
                self.assertIn("REG", self.dm("YES", SECOND, "Robin").text)
                kwargs = {}
                if change == "identity":
                    kwargs["alias"] = "Alex changed"
                if change == "policy":
                    self.cfg.hold_policy = "EXPLICIT_HOLD"
                if change == "retention":
                    self.cfg.retention_hours = 24
                if change == "age":
                    self.now += 600
                if change == "stale_yes":
                    kwargs["received_at"] = self.now - 1
                if change == "restart":
                    self.mail = CommunityWYWO(self.wywo)
                if change == "leave":
                    self.mail.leave(VISITOR)
                if change == "all":
                    self.dm("WYWO ALL")
                self.assertIn("REG", self.dm("YES", **kwargs).text)
                self.assertEqual(self.count("registrations"), 0)
        self.enroll()
        self.assertEqual(self.mail.watches(), {VISITOR: ["Public"]})

    def test_aliases_cannot_steal_an_inbox(self):
        for name in ("", " a", " b ", "[]", "x]\n", "x[y", None, 1, "💡" * 13, "\ud800"):
            self.assertFalse(valid_alias(name))
            self.assertEqual(self.dm("REG", alias=name).text, UNAVAILABLE)
        for reserved in ("teSter", "DEMO-RELAY"):
            self.assertEqual(self.dm("REG", alias=reserved).text, UNAVAILABLE)
        self.assertTrue(valid_alias("💡" * 12))
        second = self.dm("REG", SECOND, "aLex")
        self.assertTrue(self.mail.ack(SECOND, second, self.now))
        self.enroll()
        self.assertEqual(self.dm("YES", SECOND, "aLex").text, UNAVAILABLE)
        self.assertEqual(self.dm("REG", SECOND, "Alex").text, UNAVAILABLE)
        self.assertNotEqual(self.post("@[Changed] fake", alias="Changed"), "held")
        self.assertNotEqual(self.post("@[Alex] fake", alias="Changed"), "held")
        self.assertEqual(self.post("@[aLeX] first"), "held")
        self.assertIn("first", self.dm("?", alias=None).text)
        self.assertNotIn("first", self.dm("?", SECOND, "Alex").text)
        self.enroll(VISITOR, "New name")
        self.assertNotEqual(self.post(), "held")
        self.assertEqual(self.post("@[New name] second", alias="New name"), "held")

    def test_only_single_verified_public_watched_mentions_after_signup(self):
        self.assertNotEqual(self.post(), "held")
        self.enroll()
        for fields in (dict(text="ordinary post"), dict(text="@[Alex] x @[Robin] y"),
                       dict(text="@[Alex] !nohold skip"), dict(text="@[Alex] letter, don't !hold"),
                       dict(text="@[Robin] wrong"), dict(text="@[Alex] ..."), dict(text="also @[Alex]"),
                       dict(public_channel=False), dict(channel="#extra"), dict(type="dm"),
                       dict(visitor_key=HANDSET), dict(visitor_key=SECOND), dict(visitor_alias="Tester"),
                       dict(all_posts=True, watch_owner=HANDSET), dict(trial_token="99" * 8),
                       dict(timestamp=None), dict(timestamp=self.now - 1), dict(timestamp=self.now + 2)):
            with self.subTest(fields=fields):
                self.assertNotEqual(self.post(**fields), "held")
        self.assertIn("only", self.dm("WYWO ALL").text)
        self.assertIn("REG", self.dm("YES").text)
        self.assertFalse(self.wywo.all_post_consent(VISITOR))
        self.assertNotEqual(self.post("ordinary post"), "held")
        self.assertEqual(self.post(packet_id="b1" * 32), "held")
        self.assertNotEqual(self.post(packet_id="b1" * 32), "held")
        self.assertEqual(self.count("held_messages"), 1)

    def test_community_starts_on_public_only_until_a_channel_is_added(self):
        self.cfg.channels = ("#austin", "Public", "#sanantonio")
        self.wywo.available_channels |= {"#sanantonio", "#public"}
        for command in ("WYWO CHANNELS", "WYWO CHANNELS 1", "REG"):
            reply = self.dm(command).text
            self.assertIn("Public", reply)
            self.assertNotIn("#austin", reply)
            self.assertNotIn("#sanantonio", reply)
        self.enroll()
        self.assertEqual(self.wywo.saved_channels(VISITOR), ("Public",))
        self.assertEqual(self.mail.watches(), {VISITOR: ["Public"]})
        self.assertEqual(self.post(), "held")
        for channel in ("#austin", "#sanantonio", "#public"):
            self.assertNotEqual(self.post(channel=channel), "held")

        self.now += 5
        self.assertIn("Added #austin", self.dm("WYWO ADD #austin").text)
        self.assertNotEqual(self.post(channel="#austin", timestamp=self.now - 1), "held")
        self.assertEqual(self.post(channel="#austin"), "held")
        self.assertNotEqual(self.post(channel="#sanantonio"), "held")
        with self.db:
            self.wywo.register(HANDSET, self.now)
        self.assertEqual(set(self.wywo.saved_channels(HANDSET)), set(self.cfg.channels))

    def test_missing_public_never_falls_back_to_another_channel(self):
        for source, field in ((self.cfg, "channels"), (self.wywo, "available_channels")):
            with self.subTest(field=field):
                question = self.dm("REG")
                self.assertTrue(self.mail.ack(VISITOR, question, self.now))
                with patch.object(source, field, ("#austin", "#public")):
                    self.dm("YES")
                    self.assertIsNone(self.wywo.saved_channels(VISITOR))
                    self.assertIsNone(self.dm("REG").consent)
                    self.assertNotIn("#austin", self.dm("WYWO CHANNELS").text)

    def test_empty_watch_list_survives_repeat_signup_but_leave_resets_it(self):
        self.enroll()
        self.dm("WYWO DEL Public")
        self.enroll()
        self.assertEqual(self.wywo.saved_channels(VISITOR), ())
        self.assertFalse(self.mail.watches())
        self.mail.leave(VISITOR)
        self.enroll()
        self.assertEqual(self.wywo.saved_channels(VISITOR), ("Public",))

    def test_individual_channels_pausing_and_reception_time(self):
        self.enroll()
        self.enroll(SECOND, "Robin")
        self.dm("WYWO ADD #austin")
        self.dm("WYWO DEL Public")
        self.dm("WYWO ADD #extra")
        self.dm("WYWO ADD #missing")
        self.assertIn("#extra", self.dm("WYWO CHANNELS").text)
        self.assertEqual(self.mail.watches(), {VISITOR: ["#austin", "#extra"], SECOND: ["Public"]})
        self.assertEqual(self.post(channel="#extra"), "held")
        self.assertNotEqual(self.post("@[Robin] hi", SECOND, "Robin", channel="#extra"), "held")
        self.dm("PAUSE")
        self.assertEqual(self.mail.watches(), {SECOND: ["Public"]})
        self.assertNotEqual(self.post(channel="#austin"), "held")
        self.now += 5
        self.dm("RESUME")
        self.assertNotEqual(self.post(channel="#austin", timestamp=self.now - 3), "held")
        self.dm("WYWO DEL #extra")
        self.assertNotEqual(self.post(channel="#extra"), "held")
        self.now += 5
        self.dm("WYWO ADD #extra")
        self.assertNotEqual(self.post(channel="#extra", timestamp=self.now - 2), "held")
        self.enroll()
        self.assertEqual(self.mail.watches()[VISITOR], ["#austin", "#extra"])
        self.assertEqual(self.count("held_messages"), 1)
        self.wywo.available_channels = {"#austin"}
        self.assertEqual(self.mail.watches(), {VISITOR: ["#austin"]})

    def test_hold_marker_persists_through_policy_changes(self):
        self.cfg.hold_policy = "EXPLICIT_HOLD"
        self.assertIn("!hold", self.dm("REG").text)
        self.enroll()
        self.assertNotEqual(self.post(), "held")
        self.assertEqual(self.post("@[Alex] !hold hello"), "held")
        self.cfg.hold_policy = "APPROVED_MENTIONS"
        self.assertNotEqual(self.post(), "held")
        self.enroll()
        self.assertEqual(self.post(), "held")

    def test_pagination_requires_acknowledgement_for_matching_recipient_and_chunk(self):
        self.enroll()
        self.enroll(SECOND, "Robin")
        self.assertEqual(self.post("@[Alex] Pines " + "🌲" * 115), "held")
        self.post("@[Robin] something else", SECOND, "Robin")
        first = self.dm("?")
        self.assertEqual(self.dm("M"), first)  # no ACK yet
        self.assertFalse(self.mail.ack(SECOND, first, self.now))
        self.assertTrue(self.mail.ack(VISITOR, first, self.now))
        self.assertFalse(self.mail.valid(VISITOR, first, self.now))
        self.assertFalse(self.mail.ack(VISITOR, first, self.now))
        pieces = [first.text]
        for _ in range(10):
            reply = self.dm("M")
            self.assertEqual(reply.held_id, first.held_id)
            self.assertTrue(self.mail.ack(VISITOR, reply, self.now))
            pieces.append(reply.text)
            if reply.next_offset is None:
                break
        self.assertEqual("".join(pieces).count("🌲"), 115)
        self.assertEqual(self.count("held_messages"), 0)
        self.assertIn("No held", self.dm("?").text)
        self.assertIn("something else", self.dm("?", SECOND, "Robin").text)
        self.assertEqual(self.count("held_messages", SECOND), 1)
        self.assertNotEqual(self.post(packet_id=f"{1:064x}"), "held")

    def test_caps_and_expiry_are_per_person(self):
        self.enroll()
        self.enroll(SECOND, "Robin")
        for _ in range(20):
            self.assertEqual(self.post(), "held")
        self.assertNotEqual(self.post(), "held")
        self.now += 1
        self.assertEqual(self.post("@[Robin] later", SECOND, "Robin"), "held")
        self.now += 72 * 3600 - 2
        reply = self.dm("?")
        self.assertTrue(self.mail.valid(VISITOR, reply, self.now))
        self.now += 1
        self.assertFalse(self.mail.valid(VISITOR, reply, self.now))
        self.assertIn("No held", self.dm("?").text)
        self.commands.prune()
        self.assertEqual(self.count("held_messages"), 0)
        self.assertEqual(self.count("held_seen"), 0)
        self.assertEqual(self.count("held_messages", SECOND), 1)
        self.assertEqual(self.count("registrations"), 1)

    def test_clear_leave_revoke_and_recommission_do_not_cross_recipients(self):
        self.enroll()
        self.enroll(SECOND, "Robin")
        with self.db:
            self.wywo.register(HANDSET, self.now)
        self.post()
        reply = self.dm("?")
        self.dm("CLEAR")
        self.assertFalse(self.mail.valid(VISITOR, reply, self.now))
        self.assertEqual(self.count("subscriptions"), 1)
        self.assertEqual(self.count("held_messages"), 0)
        self.assertEqual(self.count("held_seen"), 0)
        self.post()
        self.dm("WYWO ADD #extra")
        prompt = self.dm("REG")
        self.mail.leave(VISITOR)
        self.mail.leave(HANDSET)
        self.assertFalse(self.mail.ack(VISITOR, prompt, self.now))
        for table in ("community_wywo", "registrations", "subscriptions", "subscription_starts",
                      "held_messages", "held_seen", "held_seen_age"):
            self.assertEqual(self.count(table), 0, table)
        self.enroll()
        self.commands.delete_user(VISITOR)
        self.assertFalse(self.count("community_wywo"))
        self.enroll()
        self.post()
        named = self.cfg.updated(dict(visitors="named", visitor_keys=[SECOND], visitor_review=""))
        purge_unlisted(self.wywo, named)
        self.assertEqual(self.count("held_messages"), 0)
        self.assertEqual(self.mail.watches(), {SECOND: ["Public"]})
        purge_unlisted(self.wywo, self.cfg.updated(dict(visitor_wywo=False)))
        self.assertFalse(self.mail.watches())
        self.assertEqual(self.count("registrations", HANDSET), 1)

    def test_bounded_registration_and_prompt_capacity(self):
        for i in range(MAX_MEMBERS):
            self.assertIsNotNone(self.dm("REG", f"{i:064x}", f"Person {i}").consent)
        self.assertEqual(self.dm("REG").text, FULL)
        self.now += 600
        self.mail.prune(self.now)
        self.assertFalse(self.mail.pending)
        for i in range(MAX_MEMBERS):
            self.enroll(f"{i:064x}", f"Person {i}")
        self.assertEqual(len(self.mail.watches()), MAX_MEMBERS)
        self.assertEqual(self.dm("REG").text, FULL)
        self.mail.leave(f"{0:064x}")
        self.enroll()

    def test_new_signup_cannot_claim_a_formerly_approved_mailbox(self):
        with self.db:
            self.wywo.register_mentions(VISITOR, "Former", self.now, initial_channels=self.cfg.channels)
        self.assertEqual(self.dm("REG", alias="Former").text, UNAVAILABLE)
        self.assertIsNone(self.dm("?", alias="Former").held_id)
        self.mail.leave(VISITOR)
        self.assertEqual(self.count("registrations"), 1)

    def test_terms_and_help_fit_even_for_long_channel_names(self):
        self.cfg.channels = ("Public",) + tuple("#" + str(i) * 24 for i in range(4))
        for policy in ("APPROVED_MENTIONS", "EXPLICIT_HOLD"):
            self.cfg.hold_policy = policy
            for command in ("REG", "WYWO CHANNELS"):
                text = self.dm(command).text
                self.assertIn("Public", text)
                for channel in self.cfg.channels[1:]:
                    self.assertNotIn(channel, text)
        for command in ("HELP WYWO", "HELP WYWO MORE", "HELP WYWO MODE", "HELP WYWO CHANNELS"):
            self.assertIsNotNone(self.dm(command))


if __name__ == "__main__":
    unittest.main()
