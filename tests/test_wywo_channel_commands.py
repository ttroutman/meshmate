"""Exercise personal channel commands through the live worker with no radio."""

import unittest

from tests import test_live_commands as live
from tests.test_live_help import CONSOLE, HANDSET


class PersonalChannelCommands(unittest.TestCase):
    def setUp(self):
        self.station = live.LiveCommandTests()
        self.station.setUp()
        self.addCleanup(self.station.doCleanups)
        self.station.cfg.trial_channel = "#testing"
        self.station.cmd.wywo.available_channels = frozenset(
            (*self.station.cfg.channels, "#testing", "#field")
        )
        self.serial = 0
        self.assertIn("YES", self.send("REG"))
        self.send("YES")

    def send(self, text, **fields):
        if text == "YES":
            self.station.now += 61
        else:
            self.station.wait()
        return self.station.send(text, **fields)

    def watches(self):
        return set(self.station.cmd.wywo.active_watches(HANDSET))

    def channel(self, name, text, **fields):
        self.serial += 1
        event = dict(
            type="channel", public_channel=True, channel=name, sender="Axel",
            text=text, packet_id=f"{self.serial:064x}", timestamp=self.station.now,
        )
        event.update(fields)
        return self.station.cmd.collect(event)

    def held(self):
        records = self.station.db.execute(
            "SELECT id, channel, body, state, expires FROM held_messages "
            "WHERE public_key=? ORDER BY id", (HANDSET,),
        )
        return [tuple(record) for record in records]

    def test_add_remove_list_and_preserve_existing_holds(self):
        defaults = set(self.station.cfg.channels)
        self.assertEqual(self.watches(), defaults)
        listing = self.send("WYWO CHANNELS")
        self.assertIn("#austin", listing)
        self.assertIn("Public", listing)
        self.assertEqual(self.send("WYWO CHANNELS 1"), listing)
        self.assertEqual(self.channel("#austin", "@[Tester] !hold existing"), "held")
        existing = self.held()

        self.send("WYWO ADD #testing")
        self.send("WYWO ADD #testing")
        self.assertEqual(self.watches(), defaults | {"#testing"})
        self.assertIn("#testing", self.send("WYWO CHANNELS"))
        self.assertNotEqual(self.channel("#testing", "@[Tester] no hold marker"), "held")
        self.assertNotEqual(self.channel("#testing", "@[Elsewhere] !hold wrong recipient"), "held")
        self.assertEqual(self.channel("#testing", "@[Tester] !hold keep this too"), "held")
        self.assertEqual(self.held()[:1], existing)
        before_removals = self.held()

        self.send("WYWO DEL #testing")
        self.send("WYWO DELETE #testing")
        self.send("WYWO ADD #missing")
        self.assertEqual(self.watches(), defaults)
        self.assertNotEqual(self.channel("#testing", "@[Tester] !hold no longer subscribed"), "held")
        self.assertEqual(self.held(), before_removals)

        self.send("WYWO DELETE #austin")
        self.assertNotIn("#austin", self.watches())
        self.assertNotEqual(self.channel("#austin", "@[Tester] !hold unsubscribed"), "held")
        self.send("WYWO ADD #austin")
        self.assertEqual(self.watches(), defaults)
        self.assertEqual(self.held(), before_removals)
        self.assertEqual(self.channel("#austin", "@[Tester] !hold subscribed again"), "held")

    def test_added_channel_follows_the_station_hold_rule_and_needs_an_active_recipient(self):
        self.send("LEAVE")
        self.station.cfg.hold_policy = "APPROVED_MENTIONS"
        self.station.cfg.community_review = "fixture community approval"
        self.send("REG")
        self.send("YES")
        self.assertEqual(self.channel("#austin", "@[Tester] ordinary commissioned mention"), "held")
        added = self.send("WYWO ADD #field")
        self.assertIn("#field", self.watches())
        self.assertNotIn("!hold", added)
        self.assertIn("No !hold needed", self.send("WYWO CHANNELS"))
        # Where the operator holds every mention, a channel the person adds needs no marker either.
        self.assertEqual(self.channel("#field", "@[Tester] mere mention"), "held")
        self.assertNotEqual(self.channel("#field", "@[Tester] !nohold keep this out"), "held")
        self.assertNotEqual(self.channel("#field", "@[Elsewhere] mention of someone else"), "held")
        self.assertNotEqual(self.channel("#unlisted", "@[Tester] channel not on the list"), "held")
        self.assertNotEqual(
            self.channel("#field", "@[Tester] !hold not verified public", public_channel=False), "held",
        )
        self.assertEqual(self.channel("#field", "@[Tester] !hold addressed"), "held")
        stored = self.held()
        self.send("PAUSE")
        self.assertNotEqual(self.channel("#field", "@[Tester] !hold paused"), "held")
        self.assertEqual(self.held(), stored)

    def test_sign_up_made_under_the_marker_rule_keeps_it_until_renewed(self):
        # setUp signed up while the station required !hold. The operator then lifts the requirement.
        self.send("WYWO ADD #testing")
        self.station.cfg.hold_policy = "APPROVED_MENTIONS"
        self.station.cfg.community_review = "fixture operator decision"
        self.assertNotEqual(self.channel("#testing", "@[Tester] before renewing"), "held")
        self.assertNotEqual(self.channel("#austin", "@[Tester] before renewing"), "held")
        self.assertIn("need !hold", self.send("WYWO CHANNELS"))
        question = self.send("REG")
        self.assertIn("YES", question)
        self.assertNotIn("!hold", question)
        self.send("YES")
        self.assertIn("#testing", self.watches())
        self.assertEqual(self.channel("#testing", "@[Tester] after renewing"), "held")
        self.assertEqual(self.channel("#austin", "@[Tester] after renewing"), "held")
        self.assertIn("No !hold needed", self.send("WYWO CHANNELS"))

    def test_unsubscribed_one_use_trial_never_enables_ordinary_collection(self):
        token = "18" * 8
        prompt = self.send("WYWO TEST #testing", trial_token=token)
        trial_text = f"@[Tester] WYWO {token}"
        self.assertIn(trial_text, prompt)
        self.assertNotIn("#testing", self.watches())
        self.assertNotEqual(self.channel("#testing", "@[Tester] !hold ordinary traffic"), "held")
        trial = dict(sender="Tester", public_key=HANDSET, recipient_key=CONSOLE)
        self.assertNotEqual(
            self.channel("#testing", trial_text, trial_token="99" * 8, **trial), "held",
        )
        self.assertEqual(self.channel("#testing", trial_text, trial_token=token, **trial), "held")
        self.assertNotEqual(self.channel("#testing", trial_text, trial_token=token, **trial), "held")
        self.assertEqual(len(self.held()), 1)
        self.assertNotIn("#testing", self.watches())

    def test_one_use_trial_preserves_personal_subscription(self):
        self.send("WYWO ADD #testing")
        subscribed = self.watches()
        self.assertIn("#testing", subscribed)
        token = "a7" * 8
        marker = f"@[Tester] WYWO {token}"
        self.assertIn(marker, self.send("WYWO TEST #testing", trial_token=token))
        trial = dict(sender="Tester", public_key=HANDSET, recipient_key=CONSOLE, trial_token=token)
        self.assertEqual(self.channel("#testing", marker, **trial), "held")
        self.assertNotEqual(self.channel("#testing", marker, **trial), "held")
        self.assertNotEqual(self.channel("#testing", "@[Tester] no marker"), "held")
        self.assertEqual(self.channel("#testing", "@[Tester] !hold standard collection"), "held")
        self.assertEqual(len(self.held()), 2)
        self.assertEqual(self.watches(), subscribed)

    def test_readding_a_channel_excludes_observations_from_before_renewed_consent(self):
        self.send("WYWO ADD #field")
        old_watch = self.station.now
        self.send("WYWO DEL #field")
        while_off = self.station.now + 1
        self.send("WYWO ADD #field")
        for observed in (old_watch, while_off, self.station.now - 1):
            self.assertNotEqual(self.channel("#field", "@[Tester] !hold delayed", timestamp=observed), "held")
        self.assertEqual(self.held(), [])
        self.assertEqual(self.channel("#field", "@[Tester] !hold new arrival"), "held")

    def test_registration_renewal_preserves_personal_list_and_existing_messages(self):
        self.send("WYWO DEL Public")
        self.send("WYWO ADD #field")
        self.assertEqual(self.channel("#field", "@[Tester] !hold pending"), "held")
        intended, stored = self.watches(), self.held()
        self.assertIn("YES", self.send("REG"))
        self.send("YES")
        self.assertEqual(self.watches(), intended)
        self.assertEqual(self.held(), stored)

    def test_killed_removal_takes_effect_without_transmitting(self):
        self.send("WYWO ADD #field")
        self.assertEqual(self.channel("#field", "@[Tester] !hold retained"), "held")
        before = self.held()
        self.station.gov.kill()
        sent = len(self.station.transport.handoffs)
        self.assertEqual(self.station.live.handle(self.station.dm("WYWO DELETE #field")), "kill switch")
        self.assertNotIn("#field", self.watches())
        self.assertEqual(len(self.station.transport.handoffs), sent)
        self.assertEqual(self.held(), before)

    def test_list_pagination_reports_each_saved_channel(self):
        extra = [f"#neighborhood-coverage-station-{i}" for i in range(5)]
        self.station.cmd.wywo.available_channels |= frozenset(extra)
        for channel in extra:
            self.send(f"WYWO ADD {channel}")
        pages = [self.send("WYWO CHANNELS")]
        for page in range(2, 10):
            if f"WYWO CHANNELS {page}" not in pages[-1]:
                break
            pages.append(self.send(f"WYWO CHANNELS {page}"))
        self.assertGreater(len(pages), 1)
        for name in (*extra, *self.station.cfg.channels):
            self.assertEqual(sum(chunk.count(name) for chunk in pages), 1, name)


if __name__ == "__main__":
    unittest.main()
