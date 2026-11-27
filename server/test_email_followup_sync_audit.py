import json
import os
import tempfile
import unittest
from datetime import datetime,timedelta
from unittest.mock import patch

import db
import email_followup_sync as SYNC
import services as SV


class EmailFollowupSyncAuditTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="followup-sync-audit-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        conn = db.get_conn(self.path)
        db.init_db(conn)
        now = "2026-09-29 10:00:00"
        conn.execute(
            """INSERT INTO customers(id,name,status,created_at,updated_at)
               VALUES('CUS-FS1','Followup Audit','已发邮件',?,?)""",
            (now, now),
        )
        conn.execute(
            """INSERT INTO tasks(
                 id,customer_id,action,due_date,status,kind,is_send,created_at,updated_at
               ) VALUES(
                 'TSK-FS1','CUS-FS1','若无回复，简短跟进',
                 '2026-09-29 09:00:00','open','follow_up',1,?,?
               )""",
            (now, now),
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        if os.path.exists(self.path):
            os.unlink(self.path)

    def _conn(self):
        return db.get_conn(self.path)

    def test_generate_due_stamps_task_source_evidence(self):
        def generate(conn, task_id, create_draft=True):
            SV.log_change(
                conn,
                "tasks",
                task_id,
                "processing_state",
                "idle",
                "audit_probe",
                reason="audit wrapper probe",
                actor="system",
            )
            return {"status": "blocked", "created_draft": False}

        with (
            patch.object(SYNC, "get_conn", side_effect=self._conn),
            patch.object(SYNC.AIP, "provider_status", return_value={"configured": True}),
            patch.object(SYNC.EFS, "generate_for_task", side_effect=generate),
        ):
            out = SYNC.generate_due(limit=5)

        self.assertEqual(out["checked"], 1)
        conn = self._conn()
        try:
            row = conn.execute(
                """SELECT * FROM change_log
                   WHERE entity='tasks' AND entity_id='TSK-FS1'
                   ORDER BY id DESC LIMIT 1"""
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertTrue(row["worker_run_id"].startswith("email-followup-sync:TSK-FS1:"))
            evidence = json.loads(row["evidence_json"])
            self.assertEqual(evidence["worker"], "email_followup_sync")
            self.assertEqual(evidence["task_id"], "TSK-FS1")
            self.assertEqual(evidence["customer_id"], "CUS-FS1")
        finally:
            conn.close()

    def test_sync_respects_backoff_and_human_or_claimed_state(self):
        conn=self._conn()
        try:
            future=(datetime.now()+timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
            conn.execute("UPDATE tasks SET next_worker_at=? WHERE id='TSK-FS1'",(future,))
            self.assertEqual(SYNC.due_candidates(conn),[])
            for state in ("needs_human","claimed","loop_frozen"):
                conn.execute("UPDATE tasks SET next_worker_at=NULL,processing_state=? WHERE id='TSK-FS1'",(state,))
                self.assertEqual(SYNC.due_candidates(conn),[])
            conn.execute("UPDATE tasks SET processing_state='idle' WHERE id='TSK-FS1'")
            self.assertEqual(len(SYNC.due_candidates(conn)),1)
        finally:conn.close()

    def test_explicit_midnight_d7_cadence_is_due_but_ambiguous_midnight_is_not(self):
        due=(datetime.now()-timedelta(days=1)).strftime("%Y-%m-%d")+" 00:00:00"
        conn=self._conn()
        try:
            for tid,task_type,marker,trigger_at in (
                ("TSK-CADENCE-D7","no_reply_followup",
                 "【系统节奏任务 customer-cadence-v2】",due),
                ("TSK-AMBIGUOUS","no_reply_followup","Manual reminder",due),
                ("TSK-NORMAL-MIDNIGHT","other",
                 "【系统节奏任务 customer-cadence-v2】",due),
            ):
                conn.execute("""INSERT INTO tasks(id,customer_id,action,status,kind,
                    is_send,task_type,note,due_date,trigger_type,trigger_at)
                    VALUES(?,'CUS-FS1','Synthetic email follow-up','open',
                           'follow_up',1,?,?,?,'no_reply_at',?)""",
                    (tid,task_type,marker,due,trigger_at))
            conn.commit()
            found={x["task_id"] for x in SYNC.due_candidates(conn)}
            self.assertIn("TSK-CADENCE-D7",found)
            self.assertNotIn("TSK-AMBIGUOUS",found)
            self.assertNotIn("TSK-NORMAL-MIDNIGHT",found)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
