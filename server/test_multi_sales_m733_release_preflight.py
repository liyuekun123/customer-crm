"""M733 offline release diagnostics only, never touches production services."""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from scripts.m733_iris_release_preflight import SOURCES,assess,M715_MARKER


class DisabledOnlyReleasePreflightTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix="m733-fict-release-")
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        for name in SOURCES:
            file=self.root/name
            file.parent.mkdir(parents=True,exist_ok=True)
            file.write_text("def safe_readonly():\n    return False\n",
                            encoding="utf-8")
        script=self.root/"scripts/restart_iris_bridge_m722_disabled_only.sh"
        script.parent.mkdir(parents=True,exist_ok=True)
        script.write_text(
            "M722_DRAIN_ launchctl kickstart -k "
            "crm_inbound_release_hold_m716 "
            "LANJING_M726_AUDIT_SUPERVISOR_ENABLED",encoding="utf-8")
        runtime=self.root/"runtime"
        runtime.mkdir(parents=True)
        (runtime/"alex_inbound_cutover_m715.active").write_text(
            M715_MARKER+"\n")
        db=self.root/"server/data/lanjing_crm.db"
        db.parent.mkdir(parents=True,exist_ok=True)
        self.db=db
        with sqlite3.connect(db) as c:
            c.execute("""CREATE TABLE email_account_sync_leases(
                lease_token TEXT,lease_expires_at INTEGER)""")
            c.execute("""CREATE TABLE worker_orchestrator_runs(status TEXT)""")
        self.queue=runtime/"iris_email_outbox.db"
        with sqlite3.connect(self.queue) as c:
            c.execute("CREATE TABLE outbox(id INTEGER)")

    def inspect(self,flags=None):
        return assess(self.root,flags={} if flags is None else flags)

    def test_empty_valid_queues_and_sources_still_never_authorize_restart(self):
        result=self.inspect()
        self.assertTrue(result["ok"])
        self.assertTrue(result["single_snapshot_preflight_clear"])
        self.assertEqual(result["blocking_conditions"],[])
        self.assertFalse(result["three_consecutive_drain_checks_completed"])
        self.assertFalse(result["host_release_permission_verified"])
        self.assertFalse(result["launchd_status_verified"])
        self.assertFalse(result["can_restart_4193"])
        self.assertFalse(result["can_retire_4192"])
        self.assertFalse(result["mailbox_credentials_read"])
        self.assertEqual(result["production_db_mutations"],0)
        self.assertEqual(result["smtp_operations"],0)
        self.assertEqual(result["imap_operations"],0)

    def test_signed_inbound_active_lease_blocks(self):
        with sqlite3.connect(self.db) as c:
            c.execute(
                "INSERT INTO email_account_sync_leases VALUES('lease',strftime('%s','now')+200)")
        result=self.inspect()
        self.assertEqual(result["active_signed_inbound_leases"],1)
        self.assertIn("live_signed_inbound_leases",result["blocking_conditions"])
        self.assertFalse(result["single_snapshot_preflight_clear"])

    def test_running_or_queued_orchestration_blocks(self):
        with sqlite3.connect(self.db) as c:
            c.execute("INSERT INTO worker_orchestrator_runs VALUES('queued')")
        result=self.inspect()
        self.assertIn("active_or_queued_orchestrations",
                      result["blocking_conditions"])

    def test_nonempty_physical_iris_queue_blocks(self):
        with sqlite3.connect(self.queue) as c:
            c.execute("INSERT INTO outbox VALUES(1)")
        result=self.inspect()
        self.assertEqual(result["iris_physical_queue_jobs"],1)
        self.assertIn("iris_physical_queue_not_empty",
                      result["blocking_conditions"])

    def test_existing_release_hold_blocks_even_without_db_activity(self):
        (self.root/"runtime/crm_inbound_release_hold_m716").write_text(
            "maintaining")
        self.assertIn("existing_maintenance_hold",
                      self.inspect()["blocking_conditions"])

    def test_signed_cutover_marker_missing_or_modified_blocks(self):
        marker=self.root/"runtime/alex_inbound_cutover_m715.active"
        marker.write_text("obsolete-global-scanner")
        self.assertIn("signed_m715_cutover_marker_missing_or_invalid",
                      self.inspect()["blocking_conditions"])
        marker.unlink()
        self.assertIn("signed_m715_cutover_marker_missing_or_invalid",
                      self.inspect()["blocking_conditions"])

    def test_explicitly_enabled_shadow_or_supervisor_blocks(self):
        result=self.inspect({"LANJING_M722_SHADOW_IMAP_ENABLED":"1",
                             "LANJING_M726_AUDIT_SUPERVISOR_ENABLED":"1"})
        self.assertIn("shadow_imap_enable_flag_in_current_process",
                      result["blocking_conditions"])
        self.assertIn("supervisor_enable_flag_in_current_process",
                      result["blocking_conditions"])

    def test_bad_syntax_or_missing_source_blocks(self):
        path=self.root/SOURCES[0]
        path.write_text("def incomplete(")
        result=self.inspect()
        self.assertIn("release_source_syntax_error",
                      result["blocking_conditions"])
        path.unlink()
        self.assertIn("release_source_missing_or_symlink",
                      self.inspect()["blocking_conditions"])

    def test_release_script_safety_gate_removed_blocks(self):
        file=self.root/"scripts/restart_iris_bridge_m722_disabled_only.sh"
        file.write_text("echo unsafe")
        self.assertIn("approved_release_script_safety_gate_missing",
                      self.inspect()["blocking_conditions"])

    def test_readonly_inspection_does_not_change_evidence_files(self):
        tracked=(self.db,self.queue,
                 self.root/"runtime/alex_inbound_cutover_m715.active")
        before={f:f.stat().st_mtime_ns for f in tracked}
        self.inspect()
        self.assertEqual(before,{f:f.stat().st_mtime_ns for f in tracked})

    def test_bad_sqlite_queue_refuses_closed(self):
        self.queue.unlink()
        result=self.inspect()
        self.assertIn("release_sqlite_evidence_unavailable",
                      result["blocking_conditions"])
        self.assertFalse(result["can_restart_4193"])


if __name__=="__main__":
    unittest.main()
