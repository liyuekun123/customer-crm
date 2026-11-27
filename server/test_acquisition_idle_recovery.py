"""P3 watchdog: durable cooldown, real output only, no duplicate work."""
import datetime as dt
import sqlite3
import unittest
from unittest.mock import patch

import db
import acquisition_idle_recovery as W


class IdleRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        self.clock=dt.datetime(2026,10,25,10,0,0)
        self.daily={
            "deficits":{"discovered":20},
            "decision":{"next_lane":"discovery","stop_reason":None},
            "inventory":{"discovery_backlog":0},
        }
        for index,stamp in enumerate(("2026-10-25 07:00:00","2026-10-25 07:20:00")):
            self.conn.execute(
                """INSERT INTO worker_orchestrator_runs
                    (id,mode,status,requested_limit,requested_by,started_at,
                     completed_steps,created_at,updated_at)
                   VALUES(?,'execute','completed',5,'test',?,11,?,?)""",
                (f"ORC-T{index}",stamp,stamp,stamp),
            )
        self.conn.commit()

    def test_candidate_discovery_without_conversion_does_not_reset_stall(self):
        with patch.object(W.DAS,"preview",return_value=self.daily):
            self.assertTrue(W.inspect(self.conn,current=self.clock)["stalled"])
            self.conn.execute(
                """INSERT INTO prospect_candidates(
                     id,company_name,discovery_status,created_at,updated_at
                   ) VALUES('PRO-T','new','discovered','2026-10-25 09:50:00','2026-10-25 09:50:00')"""
            )
            out=W.inspect(self.conn,current=self.clock)
            self.assertTrue(out["stalled"])
            self.assertTrue(out["activity_detected"])
            self.assertFalse(out["commercial_progress_detected"])
            self.assertTrue(out["candidate_activity_detected"])
            self.assertFalse(out["safe_recovery_eligible"])
            self.conn.execute(
                """INSERT INTO prospect_candidates(
                     id,company_name,discovery_status,created_at,updated_at
                   ) VALUES('PRO-Q','qualified','qualified','2026-10-25 09:55:00','2026-10-25 09:55:00')"""
            )
            out=W.inspect(self.conn,current=self.clock)
        self.assertFalse(out["stalled"])
        self.assertEqual(out["metrics"]["new_candidates"],2)
        self.assertTrue(out["commercial_progress_detected"])
        self.assertEqual(out["commercial_progress"]["qualified_candidates"],1)

    def test_recent_candidate_activity_does_not_trigger_another_discovery(self):
        self.conn.execute(
            """INSERT INTO prospect_candidates(
                 id,company_name,discovery_status,created_at,updated_at
               ) VALUES('PRO-RECENT','recent','discovered',
                        '2026-10-25 09:50:00','2026-10-25 09:50:00')"""
        )
        with patch.object(W.DAS,"preview",return_value=self.daily):
            out=W.reconcile(
                self.conn,current=self.clock,
                retry_fn=lambda:self.fail("must not start another discovery without conversion"),
            )
        self.assertTrue(out["stalled"])
        self.assertTrue(out["candidate_activity_detected"])
        self.assertFalse(out["safe_recovery_eligible"])
        self.assertEqual(out["action"],"no_safe_research_lane")

    def test_guarded_recovery_only_once_per_two_hours(self):
        calls=[]
        with patch.object(W.DAS,"preview",return_value=self.daily):
            first=W.reconcile(self.conn,current=self.clock,
                 retry_fn=lambda:(calls.append(1) or {"action":"discovery_started","ok":True}))
            self.conn.commit()
            second=W.reconcile(self.conn,current=self.clock+dt.timedelta(minutes=12),
                 retry_fn=lambda:calls.append(2))
            self.conn.commit()
        self.assertEqual(calls,[1])
        self.assertEqual(first["action"],"discovery_started")
        self.assertEqual(second["action"],"cooldown")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM acquisition_idle_recovery"
        ).fetchone()[0],1)
        self.assertFalse(first["auto_send"])

    def test_active_discovery_blocks_extra_recovery(self):
        self.conn.execute(
            """INSERT INTO discovery_runs(id,status,started_at)
               VALUES('DRN-T','running','2026-10-25 09:00:00')"""
        )
        with patch.object(W.DAS,"preview",return_value=self.daily):
            out=W.reconcile(self.conn,current=self.clock,
                retry_fn=lambda: self.fail("should not start another discovery"))
        self.assertEqual(out["action"],"active_discovery_in_flight")
        self.assertEqual(out["active_discovery"],1)


    def test_research_quality_cap_blocks_idle_retry(self):
        capped={
            "deficits":{"qualified":5},
            "decision":{"next_lane":None,"stop_reason":"research_quality_cap_reached"},
            "inventory":{"research_backlog":4},
        }
        with patch.object(W.DAS,"preview",return_value=capped):
            out=W.reconcile(
                self.conn,current=self.clock,
                retry_fn=lambda:self.fail("must not bypass the research hard cap"),
            )
        self.assertTrue(out["stalled"])
        self.assertFalse(out["safe_recovery_eligible"])
        self.assertEqual(out["action"],"research_quality_cap_reached")


if __name__=="__main__":
    unittest.main()
