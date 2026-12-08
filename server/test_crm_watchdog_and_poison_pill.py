"""Integration tests for bounce poison-pill quarantine, P1 Web Push alerts, and AI self-healing watchdog."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SERVER_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = SERVER_DIR.parent / "scripts"
for p in (str(SERVER_DIR), str(SCRIPTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)


class TestPoisonPillAndAlerting(unittest.TestCase):
    def test_bounce_poison_pill_quarantines_after_threshold_and_advances_cursor(self) -> None:
        import db
        import email_bounce_sync as SYNC
        import web_push_service as WPS

        tmp = tempfile.NamedTemporaryFile(prefix="lanjing-poison-", suffix=".db", delete=False)
        tmp.close()
        db_path = Path(tmp.name)
        try:
            init_conn = db.get_conn(str(db_path))
            db.init_db(init_conn, _force_sqlite_reference=True)
            init_conn.close()

            SYNC._POISON_FAIL_COUNTS.clear()

            def fake_conn():
                return db.get_conn(str(db_path))

            def fake_scan(*, folder, after_uid, limit):
                # UID 4096 always crashes; UID 4097 is healthy ordinary mail
                recs = []
                if after_uid < 4096:
                    recs.append({
                        "uid": "4096",
                        "kind": "bounce",
                        "bounces": [{"recipient": "bad@example.com"}],
                    })
                if after_uid < 4097:
                    recs.append({"uid": "4097", "kind": "ordinary"})
                return {"folder": folder, "uidvalidity": "2", "records": recs}

            with mock.patch.object(SYNC, "get_conn", side_effect=fake_conn), \
                 mock.patch.object(SYNC, "_POISON_THRESHOLD", 3), \
                 mock.patch.object(SYNC, "retry_due_once", return_value={"checked": 0}), \
                 mock.patch.object(SYNC, "finalize_ready_once", return_value={"processed": 0}), \
                 mock.patch.object(SYNC.EMC, "imap_bootstrap", return_value={"uidvalidity": "2", "after_uid": 0}), \
                 mock.patch.object(SYNC.EMC, "bounce_scan", side_effect=fake_scan), \
                 mock.patch.object(SYNC.EBS, "ingest_bounce", side_effect=AttributeError("PGCompatRow has no get")):
                # Attempts 1 & 2: fail-closed (transient protection)
                r1 = SYNC.sync_once(limit=10)
                self.assertFalse(r1["ok"])
                self.assertEqual(r1["last_uid"], 0)

                r2 = SYNC.sync_once(limit=10)
                self.assertFalse(r2["ok"])
                self.assertEqual(r2["last_uid"], 0)

                # Attempt 3: quarantines poison UID 4096, alerts, advances to 4097 cleanly!
                r3 = SYNC.sync_once(limit=10)
                self.assertTrue(r3["ok"])
                self.assertEqual(r3["last_uid"], 4097)
                self.assertEqual(len(r3["poison_uids_quarantined"]), 1)
                self.assertEqual(r3["poison_uids_quarantined"][0]["uid"], 4096)

            # Verify notification was persisted AND picked up as P1 Web Push source!
            chk = db.get_conn(str(db_path))
            try:
                note = chk.execute(
                    "SELECT kind, severity, title FROM crm_notifications WHERE kind='email_bounce_poison_pill' AND is_resolved=0"
                ).fetchone()
                self.assertIsNotNone(note)
                self.assertEqual(note["severity"], "error")
                sources = WPS._active_sources(chk)
                p1_keys = [k for k, v in sources.items() if v.get("category") == "p1"]
                self.assertTrue(any("supply:" in k for k in p1_keys))
            finally:
                chk.close()
        finally:
            db_path.unlink(missing_ok=True)

    def test_watchdog_detects_outage_enforces_cooldown_and_resolves(self) -> None:
        import crm_health_ai_watchdog as WD

        with tempfile.TemporaryDirectory(prefix="crm-watchdog-test-") as td:
            sp = Path(td) / "state.json"
            healthy_probe = {
                "reachable": True,
                "payload": {
                    "runtime_control": {"automation_enabled": True},
                    "orchestrator_supervisor": {"health": "healthy"},
                    "orchestrator_runs": [{"id": "ORC-1", "status": "completed"}],
                    "gemini_decision": {"enabled": True, "calls": 3, "ok": 3, "errors": 0},
                },
            }
            broken_ouyuan = {
                "reachable": True,
                "payload": {
                    "runtime_control": {"automation_enabled": True},
                    "orchestrator_supervisor": {"health": "consecutive_failures", "last_error": "bounce sync failed"},
                    "orchestrator_runs": [
                        {"id": "ORC-10", "status": "failed", "stopped_after": "bounce_sync", "error": "bounce sync failed"},
                        {"id": "ORC-9", "status": "failed", "stopped_after": "bounce_sync", "error": "bounce sync failed"},
                        {"id": "ORC-8", "status": "failed", "stopped_after": "bounce_sync", "error": "bounce sync failed"},
                    ],
                    "failed_steps": [{"step_name": "bounce_sync", "error": "UID 4096: AttributeError"}],
                },
                "crm_log_tail": ["ERROR bounce sync failed"],
            }

            # 1) First detection triggers wake (dry_run)
            res1 = WD.run_watchdog(
                dry_run=True, state_path=sp,
                lanjing_probe=healthy_probe, ouyuan_probe=broken_ouyuan, now_ts=1000.0,
            )
            self.assertFalse(res1["ok"])
            self.assertTrue(res1["reports"]["LANJING"]["healthy"])
            self.assertFalse(res1["reports"]["OUYUAN"]["healthy"])
            self.assertEqual(res1["actions"][0]["action"], "wake_result")
            self.assertTrue(res1["actions"][0]["wake"]["dry_run"])

            # 2) Same fingerprint within 60 min is cooldown-suppressed (no alert storm)
            res2 = WD.run_watchdog(
                dry_run=True, state_path=sp,
                lanjing_probe=healthy_probe, ouyuan_probe=broken_ouyuan, now_ts=1600.0,
            )
            self.assertEqual(res2["actions"][0]["action"], "cooldown_suppressed")

            # 3) Recovery clears active_incidents cleanly
            res3 = WD.run_watchdog(
                dry_run=True, state_path=sp,
                lanjing_probe=healthy_probe, ouyuan_probe=healthy_probe, now_ts=2000.0,
            )
            self.assertTrue(res3["ok"])
            self.assertEqual(res3["actions"][0]["action"], "resolved")


if __name__ == "__main__":
    unittest.main()
