"""RF-silent checks for upgrades of an existing commissioned release."""

import json
import stat
from pathlib import Path
import tempfile
import unittest

from deploy.live.check_command_policy import validate_config
from deploy.live.check_runtime import ready
from mesh_edge.config import Config


class CommissionedPolicyTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.staged = self.root / "staged"
        self.staged.mkdir()
        self.channels = ["#austin", "Public", "#sanantonio"]
        key, station = "ab" * 32, "cd" * 32
        self.cfg = {
            "mode": "PILOT",
            "users": {key: "Tester"},
            "channels": self.channels,
            "live_help": True,
            "live_commands": True,
            "operator_approved": True,
            "pilot_companion_name": "Demo-Relay",
            "pilot_companion_key": station,
        }
        self.policy = {
            "mode": "commands-v1",
            "live_commands": True,
            "peer": key,
            "alias": "Tester",
            "station": station,
            "name": "Demo-Relay",
            "channels": self.channels,
            "token": "synthetic",
        }
        (self.root / "openhop-token").write_text("synthetic")
        self.review = self.root / "review"
        self.review.write_text("Synthetic decision for the three commissioned public channels.")
        self.write_configs()

    def write_configs(self):
        for name, data in (("commands.json", self.cfg), ("command-policy.json", self.policy)):
            (self.root / name).write_text(json.dumps(data))

    def test_code_only_accepts_legacy_policy_and_preserves_configuration(self):
        validate_config(self.root, self.staged)
        self.assertEqual(json.loads((self.staged / "commands.json").read_text()), self.cfg)
        self.assertEqual(json.loads((self.staged / "command-policy.json").read_text()), self.policy)

    def test_visitor_inboxes_need_wywo_an_answering_stage_and_explicit_scope(self):
        self.policy["linktest_live"] = self.cfg["linktest_live"] = "dm"
        self.write_configs()
        open_stage = dict(visitors="open", channels=[self.review])
        with self.assertRaises(ValueError):
            validate_config(self.root, self.staged, visitor_wywo="on", **open_stage)
        self.cfg["wywo"] = True
        self.write_configs()
        for extra in ({}, {"visitors": "count"}, {"visitors": "shadow"}, {"visitors": "open"},
                      {"linktest_live": "dm"}, {"channels": self.channels}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                validate_config(self.root, self.staged, visitor_wywo="on", **extra)
        self.assertEqual(list(self.staged.iterdir()), [])

        def apply(**options):
            validate_config(self.root, self.staged, **options)
            for name in ("commands.json", "command-policy.json"):
                (self.staged / name).replace(self.root / name)
            validate_config(self.root)  # The boot-time check reads the same files.
            return [json.loads((self.root / n).read_text()) for n in ("commands.json", "command-policy.json")]

        named = dict(visitors="named", channels=["ef" * 32])
        for data in apply(visitor_wywo="on", **named):
            self.assertIs(data["visitor_wywo"], True)
        with self.assertRaises(ValueError):
            apply(**open_stage)  # No implicit expansion to everyone or loss of inboxes.
        for data in apply(**named):
            self.assertIs(data["visitor_wywo"], True)
        for data in apply(visitor_wywo="off", **open_stage):
            self.assertNotIn("visitor_wywo", data)
        for data in apply(visitor_wywo="on"):
            self.assertIs(data["visitor_wywo"], True)
        for data in apply():
            self.assertIs(data["visitor_wywo"], True)
        for data in apply(visitor_wywo="off"):
            self.assertNotIn("visitor_wywo", data)
            self.assertEqual(data["visitors"], "open")
        self.cfg, self.policy = apply(visitor_wywo="on", **open_stage)
        for value in (False, 1, "true"):
            self.policy["visitor_wywo"] = value
            self.write_configs()
            with self.assertRaises(ValueError):
                validate_config(self.root)

    def test_visitor_inbox_handshake_is_required_before_activation(self):
        policy = dict(visitors="open", visitor_wywo=True)
        status = dict(mode="PILOT", connected=True, armed=False, wywo_watches=dict(negotiated=True, synced=True))
        for value in (None, 1, "true", False, True):
            status["visitors"] = dict(negotiated="open", wywo_negotiated=value)
            self.assertIs(ready(status, disarmed=True, policy=policy), value is True)
        self.assertFalse(ready(status, disarmed=True, policy={"visitors": "open"}))
        status["wywo_watches"]["synced"] = False
        self.assertFalse(ready(status, disarmed=True, policy=policy))

    def test_trial_has_independent_scope_and_can_be_removed(self):
        validate_config(self.root, self.staged, trial_channel="#testing")
        for name, original in (("commands.json", self.cfg), ("command-policy.json", self.policy)):
            staged = json.loads((self.staged / name).read_text())
            self.assertEqual(staged, original | {"trial_channel": "#testing"})
            (self.root / name).write_text(json.dumps(staged))
            (self.staged / name).unlink()
        validate_config(self.root, self.staged, trial_channel="off")
        self.assertEqual(json.loads((self.staged / "commands.json").read_text()), self.cfg)
        self.assertEqual(json.loads((self.staged / "command-policy.json").read_text()), self.policy)

    def test_trial_does_not_expand_to_other_channels_or_ignore_disagreement(self):
        with self.assertRaises(ValueError):
            validate_config(self.root, trial_channel="#austin")
        self.policy["trial_channel"] = "#testing"
        self.write_configs()
        with self.assertRaises(ValueError):
            validate_config(self.root)

    def test_exact_review_is_applied_to_both_components(self):
        validate_config(self.root, self.staged, self.review, list(reversed(self.channels)))
        for name in ("commands.json", "command-policy.json"):
            data = json.loads((self.staged / name).read_text())
            self.assertEqual(data["hold_policy"], "APPROVED_MENTIONS")
            self.assertEqual(data["community_review"], self.review.read_text())
            self.assertEqual(data["channels"], self.channels)

    def test_manual_discovery_requires_matching_distinct_capability(self):
        validate_config(self.root, self.staged, manual_discovery="on")
        data = json.loads((self.staged / "commands.json").read_text())
        key = data["manual_advert_key"]
        self.assertRegex(key, r"^[0-9a-f]{64}$")
        self.assertNotEqual(key, self.policy["token"])
        self.assertNotIn(key, repr(Config(**data)))
        for name in ("commands.json", "command-policy.json"):
            path = self.staged / name
            data = json.loads(path.read_text())
            self.assertIs(data["allow_manual_advert"], True)
            self.assertTrue(data["manual_advert_key"] == key)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            (self.root / name).write_text(path.read_text())
            path.unlink()
        validate_config(self.root, self.staged, manual_discovery="off")
        for name in ("commands.json", "command-policy.json"):
            disabled = json.loads((self.staged / name).read_text())
            self.assertNotIn("manual_advert_key", disabled)
            self.assertFalse(disabled["allow_manual_advert"])
        self.cfg["allow_manual_advert"] = True
        self.policy["allow_manual_advert"] = True
        self.write_configs()
        with self.assertRaises(ValueError):
            validate_config(self.root)
        self.cfg["manual_advert_key"], self.policy["manual_advert_key"] = "ef"*32, "be"*32
        self.write_configs()
        with self.assertRaises(ValueError):
            validate_config(self.root)

    def test_reviewed_deployment_binds_both_configs_and_preserves_channel_policy(self):
        self.cfg["trial_channel"] = self.policy["trial_channel"] = "#testing"
        self.write_configs()
        validate_config(self.root, self.staged, enable_review=self.review)
        app = json.loads((self.staged / "commands.json").read_text())
        scope = json.loads((self.staged / "command-policy.json").read_text())
        self.assertEqual(app["mode"], "ENABLED")
        self.assertEqual(scope["service_mode"], "ENABLED")
        self.assertEqual(scope["mode"], "commands-v1")
        self.assertEqual(scope["deployment_review"], app["deployment_review"])
        self.assertEqual(app["users"], self.cfg["users"])
        for data in (app, scope):
            self.assertNotIn("trial_channel", data)
            self.assertNotIn("community_review", data)
            self.assertEqual(data["channels"], self.channels)
        self.cfg, self.policy = app, scope
        self.write_configs()
        validate_config(self.root)
        self.policy.pop("service_mode")
        self.write_configs()
        with self.assertRaises(ValueError):
            validate_config(self.root)

    def test_partial_extra_and_duplicate_scope_rejected_before_writing(self):
        for scope in (self.channels[:1], self.channels + ["#extra"], self.channels + ["Public"]):
            with self.subTest(scope=scope), self.assertRaises(ValueError):
                validate_config(self.root, self.staged, self.review, scope)
        self.assertEqual(list(self.staged.iterdir()), [])

    def test_blank_review_and_mismatched_credential_fail_closed(self):
        self.review.write_text("   ")
        with self.assertRaises(ValueError):
            validate_config(self.root, self.staged, self.review, self.channels)
        self.policy["hold_policy"] = "APPROVED_MENTIONS"
        self.write_configs()
        with self.assertRaises(ValueError):
            validate_config(self.root, self.staged)
        self.assertEqual(list(self.staged.iterdir()), [])
