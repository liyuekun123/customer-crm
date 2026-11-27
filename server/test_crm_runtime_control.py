import os
import tempfile
import unittest
from pathlib import Path

import crm_runtime_control as RC


class CrmRuntimeControlTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory(prefix="crm-runtime-control-")
        self.old_path = RC.STATE_PATH
        RC.STATE_PATH = Path(self.td.name) / "runtime.json"

    def tearDown(self):
        RC.STATE_PATH = self.old_path
        self.td.cleanup()

    def test_default_is_running_and_pause_persists(self):
        self.assertTrue(RC.automation_enabled())
        self.assertFalse(RC.status()["paused"])
        paused = RC.save_automation_enabled(False, actor="test")
        self.assertFalse(paused["automation_enabled"])
        self.assertTrue(paused["paused"])
        self.assertEqual(paused["updated_by"], "test")
        self.assertFalse(RC.automation_enabled())
        resumed = RC.save_automation_enabled(True, actor="test")
        self.assertTrue(resumed["automation_enabled"])
        self.assertFalse(resumed["paused"])

    def test_paused_result_is_successful_skip_not_failure(self):
        out = RC.paused_result(source="unit-test")
        self.assertTrue(out["ok"])
        self.assertTrue(out["paused"])
        self.assertEqual(out["skipped"], "crm_paused")
        self.assertEqual(out["source"], "unit-test")


if __name__ == "__main__":
    unittest.main()
