import unittest
from pathlib import Path

from deploy.live.check_runtime import ready
from deploy.live.linktest_units import OPENHOP, SETTING, SYSTEM, render


class LinkTestDeployment(unittest.TestCase):
    def test_enable_upgrade_resume_and_disable(self):
        old, active, upgrade = map(Path, ("/opt/old", "/opt/active", "/opt/upgrade"))
        for archive in (False, True):
            command = "archive_export" if archive else "serve"
            unit = (f"[Service]\nEnvironment=OTHER=x\nExecStart={SYSTEM} -m mesh_edge.{command}\n"
                    "[Install]\nWantedBy=multi-user.target\n")
            enabled = render(unit, active, old, archive=archive, enabled=True)
            self.assertIn(f"{SETTING}{active}/linktest-shadow.json\n", enabled)
            self.assertEqual(OPENHOP in enabled, archive)
            self.assertEqual(enabled, render(unit, active, active, archive=archive, enabled=True))
            updated = render(enabled, upgrade, active, archive=archive, enabled=True)
            self.assertNotIn(str(active), updated)
            self.assertIn(f"{SETTING}{upgrade}/linktest-shadow.json\n", updated)
            self.assertEqual(unit, render(updated, old, upgrade, archive=archive, enabled=False))

    def test_foreign_configuration_is_preserved(self):
        unit = "[Service]\nExecStart=/custom/exporter\n"
        self.assertEqual(unit, render(unit, "/r", "/old", archive=True, enabled=False))
        with self.assertRaises(ValueError):
            render(unit, "/r", "/old", archive=True, enabled=True)
        with self.assertRaises(ValueError):
            render(f"[Service]\n{SETTING}/custom/config\n", "/r", "/old", archive=False, enabled=True)

    def test_native_negotiation_needed_only_for_commissioned_modes(self):
        state = {"mode": "PILOT", "connected": True, "armed": False}
        self.assertFalse(ready(state, linktest_shadow=True))
        state["linktest_shadow_negotiated"] = True
        self.assertTrue(ready(state, disarmed=True, linktest_shadow=True))
        state["linktest_shadow_error"] = "ValueError"
        self.assertFalse(ready(state, linktest_shadow=True))
        self.assertTrue(ready({"mode": "SHADOW", "enabled": False, "killed": True}, linktest_shadow=True))
