"""Worker and delivery-ledger checks for personal all-post enrollment."""

import unittest

from mesh_edge.commands import Commands
from tests import test_live_commands as live
from tests.test_live_help import HANDSET, OTHER


class AllPostTests(unittest.TestCase):
    def setUp(self):
        self.s = live.LiveCommandTests()
        self.s.setUp()
        self.addCleanup(self.s.doCleanups)
        self.s.cfg.trial_channel = "#testing"
        self.s.cmd.wywo.available_channels = frozenset((*self.s.cfg.channels, "#testing"))
        self.sequence = 0

    def dm(self, message, **kwargs):
        self.s.now += 61 if message == "YES" else 601
        return self.s.send(message, **kwargs)

    def post(self, body, **kwargs):
        self.sequence += 1
        event = dict(type="channel", public_channel=True, channel="#austin", sender="Radio label",
                     text=body, packet_id=f"{self.sequence:064x}", timestamp=self.s.now,
                     all_posts=True, watch_owner=HANDSET)
        event.update(kwargs)
        return self.s.cmd.collect(event)

    def saved(self, key=HANDSET):
        return [tuple(row) for row in self.s.db.execute(
            "SELECT channel,body,all_post FROM held_messages WHERE public_key=? ORDER BY id", (key,))]

    def enroll(self):
        self.assertIn("all posts", self.dm("WYWO ALL"))
        self.assertIn("All posts are on", self.dm("YES"))

    def test_acknowledged_enrollment_starts_only_on_yes_and_can_enroll_new_handset(self):
        received = self.s.now
        self.assertIn("!nohold", self.dm("WYWO ALL"))
        self.assertNotEqual(self.post("during the consent question"), "held")
        self.dm("YES")
        self.assertEqual(set(self.s.cmd.wywo.active_all_post_watches(HANDSET)), set(self.s.cfg.channels))
        self.assertNotEqual(self.post("arrived before YES", timestamp=received), "held")
        self.assertNotEqual(self.post("missing receive time", timestamp=None), "held")
        self.assertNotEqual(self.post("private", public_channel=False), "held")
        self.assertNotEqual(self.post("out of scope", channel="#testing"), "held")
        self.assertNotEqual(self.post("not this owner", watch_owner=OTHER), "held")
        self.assertNotEqual(self.post("no authenticated watch scope", all_posts=False), "held")
        self.assertNotEqual(self.post("@[Someone] !NoHold please"), "held")
        self.assertEqual(self.post("@[Someone] about lunch"), "held")
        self.assertEqual(self.post("🌻"), "held")
        self.assertIn("post (Radio label)", self.dm("?"))
        self.assertEqual(len(self.saved()), 1)

    def test_unacknowledged_or_changed_consent_never_broadens_saving(self):
        self.dm("WYWO ALL", acknowledge=False)
        self.assertIsNone(self.s.cmd.wywo.all_post_consent(HANDSET))
        self.s.now += 61
        self.s.live.handle(self.s.dm("YES"))
        self.assertIsNone(self.s.cmd.wywo.all_post_consent(HANDSET))
        self.assertNotEqual(self.post("unacknowledged"), "held")

    def test_legacy_receiver_never_confirms_unsupported_all_post_capture(self):
        self.s.cmd.wywo.all_posts_available = False
        self.assertIn("unavailable", self.dm("WYWO ALL"))
        self.assertIsNone(self.s.cmd.wywo.all_post_consent(HANDSET))
        self.s.cmd.wywo.all_posts_available = True
        self.dm("WYWO ALL")
        self.s.cmd.wywo.all_posts_available = False
        self.assertIn("cannot", self.dm("YES"))
        self.assertIsNone(self.s.cmd.wywo.all_post_consent(HANDSET))

    def test_enrollment_binds_saved_channels_and_retention_to_prompt(self):
        self.dm("REG")
        self.dm("YES")
        self.dm("WYWO ALL")
        self.s.cfg.retention_hours = 12
        self.s.now += 61
        self.s.live.handle(self.s.dm("YES"))
        self.assertIsNone(self.s.cmd.wywo.all_post_consent(HANDSET))
        self.dm("WYWO ALL")
        self.s.cmd.wywo.change_channel(HANDSET, "#austin", add=False, now=self.s.now)
        self.assertIsNone(self.s.cmd.confirm(HANDSET, self.s.now))
        self.assertIsNone(self.s.cmd.wywo.all_post_consent(HANDSET))

    def test_preexisting_retention_limit_and_packet_dedup_survive_mode_changes(self):
        self.s.cfg.retention_hours = 2
        self.dm("REG")
        self.dm("YES")
        self.s.cfg.retention_hours = 24
        self.assertIn("2h", self.dm("WYWO ALL"))
        self.dm("YES")
        packet = "13" * 32
        self.assertEqual(self.post("from the morning net", packet_id=packet), "held")
        self.assertNotEqual(self.post("from the morning net", packet_id=packet), "held")
        created, expires = self.s.db.execute("SELECT created,expires FROM held_messages").fetchone()
        self.assertEqual(expires - created, 2 * 3600)
        self.dm("WYWO MENTIONS")
        self.assertEqual(len(self.saved()), 1)
        self.s.now = expires
        self.s.cmd.prune()
        self.assertEqual(self.saved(), [])

    def test_existing_registration_and_management_keep_holds_but_close_collection_immediately(self):
        self.dm("REG")
        self.dm("YES")
        self.dm("WYWO DEL Public")
        self.dm("WYWO ADD #testing")
        self.dm("PAUSE")
        self.enroll()
        self.assertEqual(self.s.cmd.wywo.active_all_post_watches(HANDSET), ())
        self.assertNotEqual(self.post("paused"), "held")
        while_paused = self.s.now
        self.dm("RESUME")
        self.assertNotEqual(self.post("paused replay", timestamp=while_paused), "held")
        self.assertNotEqual(self.post("not chosen", channel="Public"), "held")
        self.assertEqual(self.post("regular test channel post", channel="#testing"), "held")
        self.assertNotEqual(self.post("@[Tester] WYWO " + "af" * 8, channel="#testing"), "held")
        self.dm("WYWO DEL #testing")
        self.assertNotEqual(self.post("after removal", channel="#testing"), "held")
        self.dm("WYWO ADD #testing")
        self.assertNotEqual(self.post("before new watch", channel="#testing", timestamp=self.s.now - 1), "held")
        self.assertIn("all posts", self.dm("REG"))
        self.dm("YES")
        self.assertNotIn("Public", self.s.cmd.wywo.active_all_post_watches(HANDSET))
        self.assertEqual(self.post("stored as all-post"), "held")
        before = self.saved()
        self.s.gov.kill()
        self.assertEqual(self.s.live.handle(self.s.dm("WYWO MENTIONS")), "kill switch")
        self.assertEqual(self.s.cmd.wywo.active_all_post_watches(HANDSET), ())
        self.assertNotEqual(self.post("stale broad native filter"), "held")
        self.assertEqual(self.saved(), before)

    def test_other_participant_has_independent_rules_and_limits(self):
        self.enroll()
        self.s.cfg.users[OTHER] = "Other"
        self.s.cmd.wywo.register(OTHER, self.s.now)
        self.assertEqual(self.post("ordinary"), "held")
        self.assertEqual(self.post("@[Other] unmarked"), "held")
        self.assertEqual(self.saved(OTHER), [])
        self.assertEqual(self.post("@[Other] !hold addressed"), "held")
        self.assertEqual(self.saved(OTHER), [("#austin", "@[Other] !hold addressed", 0)])
        for i in range(17):
            self.assertEqual(self.post(f"post {i}"), "held")
        self.assertNotEqual(self.post("past capacity"), "held")
        self.assertEqual(len(self.saved()), 20)
        self.s.cmd.wywo.leave(HANDSET)
        self.assertEqual(self.saved(), [])
        self.assertIsNone(self.s.cmd.wywo.all_post_consent(HANDSET))
        self.assertEqual(len(self.saved(OTHER)), 1)

    def test_local_instruction_is_narrow_idempotent_and_persistent(self):
        with self.assertRaises(ValueError):
            self.s.cmd.set_wywo_all_posts(HANDSET, True)
        self.dm("REG")
        self.dm("YES")
        self.s.cmd.set_wywo_all_posts(HANDSET, True)
        since = self.s.cmd.wywo.all_post_consent(HANDSET)[0]
        self.s.now += 5
        self.s.cmd.set_wywo_all_posts(HANDSET, True)
        reopened = Commands(self.s.db, self.s.cfg, self.s.clock)
        self.assertEqual(reopened.wywo.all_post_consent(HANDSET)[0], since)
        self.assertEqual(set(reopened.wywo.active_all_post_watches(HANDSET)), set(self.s.cfg.channels))
        with self.assertRaises(ValueError):
            reopened.set_wywo_all_posts(OTHER, True)
        self.assertEqual(self.post("multiline\nhello\t👩\u200d🚀"), "held")
        self.assertNotEqual(self.post("bidi\u202econtrol"), "held")
        self.assertEqual(self.saved()[0][1], "multiline\nhello\t👩\u200d🚀")
        self.assertTrue(reopened.wywo.retrieve(HANDSET, self.s.now).text.isprintable())
        reopened.set_wywo_all_posts(HANDSET, False)
        self.assertEqual(reopened.wywo.active_all_post_watches(HANDSET), ())
        self.assertEqual(len(self.saved()), 1)
