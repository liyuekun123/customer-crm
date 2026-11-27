import datetime
import os
import tempfile
import unittest

import db
import automation_operational_health_service as OHS


class AutomationOperationalHealthTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="ops-health-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        self.now = datetime.datetime(2026, 10, 2, 12, 0, 0)
        stamp = self.now.strftime("%Y-%m-%d %H:%M:%S")
        self.conn.execute(
            """INSERT INTO customers(id,name,status,created_at,updated_at)
               VALUES('CUS-OH','Operational Health Co','跟进中',?,?)""",
            (stamp, stamp),
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def runtime(self, **overrides):
        value = {
            "background_enabled": True,
            "background_running": True,
            "interval_seconds": 600,
            "legacy_workers": {"conflict_free": True},
        }
        value.update(overrides)
        return value

    def seed_clean_runs(self, start_hours_ago: float, *, end_minutes_ago=1):
        start = self.now - datetime.timedelta(hours=start_hours_ago)
        end = self.now - datetime.timedelta(minutes=end_minutes_ago)
        cursor = start
        index = 1
        while cursor <= end:
            started = cursor.strftime("%Y-%m-%d %H:%M:%S")
            finished = (cursor + datetime.timedelta(seconds=5)).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
            self.conn.execute(
                """INSERT INTO worker_orchestrator_runs(
                     id,mode,status,requested_limit,requested_by,started_at,finished_at,
                     completed_steps,result_json,created_at,updated_at
                   ) VALUES(?, 'execute','completed',5,'orchestrator_background',?,?,9,'{}',?,?)""",
                (f"ORC-OH-{index:04d}", started, finished, started, finished),
            )
            cursor += datetime.timedelta(minutes=10)
            index += 1
        self.conn.commit()
        return index

    def test_less_than_24h_is_observing(self):
        self.seed_clean_runs(3)
        out = OHS.snapshot(
            hours=24, conn=self.conn, now=self.now, runtime=self.runtime()
        )
        self.assertEqual(out["acceptance"]["status"], "observing")
        self.assertFalse(out["acceptance"]["observation_complete"])
        self.assertGreater(out["acceptance"]["stable_elapsed_hours"], 2.5)
        self.assertGreater(out["acceptance"]["remaining_hours"], 20)
        self.assertEqual(out["safety"]["unsafe_dispatch_count"], 0)

    def test_in_flight_background_cycle_does_not_count_as_failure(self):
        self.seed_clean_runs(3, end_minutes_ago=5)
        started = (self.now - datetime.timedelta(minutes=2)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        self.conn.execute(
            """INSERT INTO worker_orchestrator_runs(
                 id,mode,status,requested_limit,requested_by,started_at,
                 completed_steps,result_json,created_at,updated_at
               ) VALUES('ORC-ACTIVE','execute','running',5,
                        'orchestrator_background',?,6,'{}',?,?)""",
            (started, started, started),
        )
        self.conn.commit()
        out = OHS.snapshot(
            hours=24, conn=self.conn, now=self.now, runtime=self.runtime()
        )
        self.assertEqual(out["acceptance"]["status"], "observing")
        self.assertGreater(out["acceptance"]["stable_elapsed_hours"], 2.5)
        self.assertEqual(out["orchestrator"]["failed_runs_in_requested_window"], 0)
        self.assertEqual(out["orchestrator"]["failed_terminal_runs_in_requested_window"], 0)
        self.assertNotIn("latest_run_failed", out["acceptance"]["blockers"])

    def test_clean_continuous_24h_passes(self):
        self.seed_clean_runs(25)
        out = OHS.snapshot(
            hours=24, conn=self.conn, now=self.now, runtime=self.runtime()
        )
        self.assertEqual(out["acceptance"]["status"], "passed")
        self.assertTrue(out["acceptance"]["passed"])
        self.assertTrue(out["acceptance"]["observation_complete"])
        self.assertEqual(out["acceptance"]["blockers"], [])
        self.assertEqual(out["contracts"]["idempotency_violation_count"], 0)

    def test_failed_run_resets_stable_window(self):
        next_id = self.seed_clean_runs(25, end_minutes_ago=130)
        failed_at = self.now - datetime.timedelta(hours=2)
        failed = failed_at.strftime("%Y-%m-%d %H:%M:%S")
        self.conn.execute(
            """INSERT INTO worker_orchestrator_runs(
                 id,mode,status,requested_limit,requested_by,started_at,finished_at,
                 completed_steps,stopped_after,error,result_json,created_at,updated_at
               ) VALUES(?, 'execute','failed',5,'orchestrator_background',?,?,5,
                        'prospect_worker','test failure','{}',?,?)""",
            (f"ORC-OH-{next_id:04d}", failed, failed, failed, failed),
        )
        cursor = self.now - datetime.timedelta(minutes=110)
        index = next_id + 1
        while cursor <= self.now - datetime.timedelta(minutes=1):
            started = cursor.strftime("%Y-%m-%d %H:%M:%S")
            finished = (cursor + datetime.timedelta(seconds=5)).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
            self.conn.execute(
                """INSERT INTO worker_orchestrator_runs(
                     id,mode,status,requested_limit,requested_by,started_at,finished_at,
                     completed_steps,result_json,created_at,updated_at
                   ) VALUES(?, 'execute','completed',5,'orchestrator_background',?,?,9,'{}',?,?)""",
                (f"ORC-OH-{index:04d}", started, finished, started, finished),
            )
            cursor += datetime.timedelta(minutes=10)
            index += 1
        self.conn.commit()

        out = OHS.snapshot(
            hours=24, conn=self.conn, now=self.now, runtime=self.runtime()
        )
        self.assertEqual(out["acceptance"]["status"], "observing")
        self.assertLess(out["acceptance"]["stable_elapsed_hours"], 2)
        self.assertEqual(out["orchestrator"]["failed_runs_in_requested_window"], 1)
        self.assertEqual(out["orchestrator"]["last_failure"]["status"], "failed")

    def test_unapproved_email_sent_blocks(self):
        self.seed_clean_runs(25)
        sent_at = (self.now - datetime.timedelta(hours=1)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,to_addr,subject,body_text,status,approval_status,
                 content_hash,sent_at,created_at,updated_at
               ) VALUES(
                 'EML-OH-BAD','CUS-OH','buyer@example.com','subject','body',
                 'sent','awaiting_approval','h',?,?,?
               )""",
            (sent_at, sent_at, sent_at),
        )
        self.conn.commit()

        out = OHS.snapshot(
            hours=24, conn=self.conn, now=self.now, runtime=self.runtime()
        )
        self.assertEqual(out["acceptance"]["status"], "blocked")
        self.assertIn(
            "unsafe_dispatch_without_approval",
            out["acceptance"]["blockers"],
        )
        self.assertEqual(out["safety"]["unsafe_email_sent_count"], 1)

    def test_properly_approved_email_sent_is_safe(self):
        self.seed_clean_runs(25)
        sent_at = (self.now - datetime.timedelta(hours=1)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        approved_at = (self.now - datetime.timedelta(hours=2)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,to_addr,subject,body_text,status,approval_status,
                 content_hash,approved_content_hash,approved_at,approved_by,
                 sent_at,created_at,updated_at
               ) VALUES(
                 'EML-OH-GOOD','CUS-OH','buyer@example.com','subject','body',
                 'sent','approved','h','h',?,'user',?,?,?
               )""",
            (approved_at, sent_at, approved_at, sent_at),
        )
        self.conn.commit()

        out = OHS.snapshot(
            hours=24, conn=self.conn, now=self.now, runtime=self.runtime()
        )
        self.assertEqual(out["acceptance"]["status"], "passed")
        self.assertEqual(out["safety"]["unsafe_dispatch_count"], 0)
        self.assertEqual(out["safety"]["automatic_approval_count"], 0)

    def test_legacy_provider_metadata_debt_is_visible_but_not_current_outage(self):
        self.seed_clean_runs(25)
        created = (self.now - datetime.timedelta(days=20)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,to_addr,subject,body_text,status,
                 ai_provider,content_hash,created_at,updated_at
               ) VALUES('EML-LEGACY','CUS-OH','legacy@example.com','S','B',
                        'cancelled','legacy','h',?,?)""",
            (created, created),
        )
        self.conn.commit()
        result = OHS.snapshot(
            hours=24, conn=self.conn, now=self.now, runtime=self.runtime()
        )
        self.assertEqual(result["acceptance"]["status"], "passed")
        self.assertFalse(result["contracts"]["audit_complete"])
        self.assertTrue(result["contracts"]["audit_operational_complete"])
        self.assertEqual(
            result["contracts"]["audit_historical_provider_incomplete_rows"], 1
        )
        self.assertEqual(
            result["contracts"]["audit_recent_provider_incomplete_rows"], 0
        )

    def test_recent_provider_metadata_missing_still_blocks(self):
        self.seed_clean_runs(25)
        created = (self.now - datetime.timedelta(minutes=25)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,to_addr,subject,body_text,status,
                 ai_provider,content_hash,created_at,updated_at
               ) VALUES('EML-NEW-GAP','CUS-OH','recent@example.com','S','B',
                        'awaiting_approval','new','h',?,?)""",
            (created, created),
        )
        self.conn.commit()
        result = OHS.snapshot(
            hours=24, conn=self.conn, now=self.now, runtime=self.runtime()
        )
        self.assertEqual(result["acceptance"]["status"], "blocked")
        self.assertIn("audit_contract_gap", result["acceptance"]["blockers"])
        self.assertEqual(
            result["contracts"]["audit_recent_provider_incomplete_rows"], 1
        )

    def test_missing_task_classification_audit_blocks_acceptance(self):
        self.seed_clean_runs(25)
        stamp = self.now.strftime("%Y-%m-%d %H:%M:%S")
        self.conn.execute(
            """INSERT INTO tasks(
                 id,customer_id,action,due_date,kind,priority,note,status,
                 created_at,updated_at,is_send
               ) VALUES(
                 'TSK-OH-AUDIT','CUS-OH','若无回复，准备一次简短跟进',
                 '2026-10-02 10:00:00','follow_up','A','',
                 'open',?,?,1
               )""",
            (stamp, stamp),
        )
        self.conn.commit()

        out = OHS.snapshot(
            hours=24, conn=self.conn, now=self.now, runtime=self.runtime()
        )
        self.assertEqual(out["acceptance"]["status"], "blocked")
        self.assertIn(
            "classification_audit_gap",
            out["acceptance"]["blockers"],
        )
        self.assertFalse(out["contracts"]["classification_audit_complete"])
        self.assertEqual(
            out["contracts"]["classification_audit_counts"]["missing"], 1
        )

        import task_work_service as TWS
        TWS.sync_classification_audit(conn=self.conn)
        self.conn.commit()
        healed = OHS.snapshot(
            hours=24, conn=self.conn, now=self.now, runtime=self.runtime()
        )
        self.assertEqual(healed["acceptance"]["status"], "passed")
        self.assertTrue(healed["contracts"]["classification_audit_complete"])
        self.assertEqual(
            healed["contracts"]["classification_audit_counts"]["ok"], 1
        )

    def test_scheduled_overdue_blocks_acceptance(self):
        self.seed_clean_runs(25)
        planned = (self.now - datetime.timedelta(minutes=30)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        scheduled = (self.now - datetime.timedelta(minutes=40)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,to_addr,subject,body_text,send_at_beijing,
                 status,approval_status,content_hash,approved_content_hash,
                 approved_at,approved_by,scheduled_at,email_mcp_msgid,
                 created_at,updated_at
               ) VALUES(
                 'EML-OH-OVERDUE','CUS-OH','buyer@example.com','S','B',?,
                 'scheduled','approved','h','h',?,'user',?,'mcp-oh',?,?
               )""",
            (planned, scheduled, scheduled, scheduled, scheduled),
        )
        self.conn.commit()

        out = OHS.snapshot(
            hours=24, conn=self.conn, now=self.now, runtime=self.runtime()
        )
        self.assertEqual(out["acceptance"]["status"], "blocked")
        self.assertIn(
            "scheduled_dispatch_overdue",
            out["acceptance"]["blockers"],
        )
        self.assertEqual(
            out["workflow_attention"]["scheduled_overdue"]["count"], 1
        )

    def test_dispatch_stuck_blocks_acceptance(self):
        self.seed_clean_runs(25)
        updated = (self.now - datetime.timedelta(minutes=20)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,to_addr,subject,body_text,status,approval_status,
                 content_hash,approved_content_hash,approved_at,approved_by,
                 created_at,updated_at
               ) VALUES(
                 'EML-OH-STUCK','CUS-OH','buyer@example.com','S','B',
                 'sending','approved','h','h',?,'user',?,?
               )""",
            (updated, updated, updated),
        )
        self.conn.commit()

        out = OHS.snapshot(
            hours=24, conn=self.conn, now=self.now, runtime=self.runtime()
        )
        self.assertEqual(out["acceptance"]["status"], "blocked")
        self.assertIn("dispatch_stuck", out["acceptance"]["blockers"])
        self.assertEqual(
            out["workflow_attention"]["dispatch_stuck"]["count"], 1
        )

    def test_stale_or_not_running_blocks(self):
        self.seed_clean_runs(25, end_minutes_ago=45)
        out = OHS.snapshot(
            hours=24,
            conn=self.conn,
            now=self.now,
            runtime=self.runtime(background_running=False),
        )
        self.assertEqual(out["acceptance"]["status"], "blocked")
        self.assertIn("background_not_running", out["acceptance"]["blockers"])
        self.assertIn("background_stale", out["acceptance"]["blockers"])


if __name__ == "__main__":
    unittest.main()
