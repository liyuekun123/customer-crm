import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from fastapi import HTTPException

import db
import multi_sales_original_draft_m632 as DRAFT
from db import IdGen


class IntakeDeleteRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/"customer.sqlite"
        with db.get_conn(str(self.path)) as c:
            db.init_db(c)
            c.execute("""INSERT INTO customers(
              id,name,status,source_primary,excluded,created_at,updated_at)
              VALUES('CUS-SYNTH','Synthetic Masterbatch India',
                     '待开发','Customer Intake',0,'2026-11-12 09:00:00',
                     '2026-11-12 09:00:00')""")
            c.execute("""INSERT INTO tasks(
              id,customer_id,action,due_date,kind,priority,status,
              task_type,processing_state,created_at,updated_at)
              VALUES('TSK-SYNTH','CUS-SYNTH','Review','2026-11-12',
                     'waiting','B','open','first_touch',
                     'awaiting_email_approval','2026-11-12 09:00:00',
                     '2026-11-12 09:00:00')""")
            c.execute("""INSERT INTO contacts(
              id,customer_id,email,verify_result,email_mx,verified_at,
              is_do_not_send,source)
              VALUES('CON-SYNTH','CUS-SYNTH','info@synthetic.example',
                     '通过',1,'2026-11-12 09:00:00',0,
                     'Agent官网研究:https://synthetic.example/')""")
            c.execute("""INSERT INTO email_outbox(
              id,customer_id,contact_id,task_id,to_addr,
              status,approval_status,subject,body_text,ai_metadata_json,
              created_at,updated_at)
              VALUES('EML-0433','CUS-SYNTH','CON-SYNTH','TSK-SYNTH',
                     'info@synthetic.example','awaiting_approval',
                     'awaiting_approval','Old review','This is a synthetic draft',
                     '{"workflow":"lanjing-intake-timeboxed-first-touch-v1"}',
                     '2026-11-12 09:00:00','2026-11-12 09:00:00')""")
            c.execute("""INSERT INTO crm_intake_trial_jobs(
              customer_id,stage,attempts,next_attempt_at,last_error,
              contact_id,outbox_id,updated_at)
              VALUES('CUS-SYNTH','awaiting_approval',0,
                     '2026-11-12 09:03:00','','CON-SYNTH',
                     'EML-0433','2026-11-12 09:00:00')""")
            c.commit()

    def _mine(self,conn,uid,email_id):
        if uid!="usr_alex":
            raise HTTPException(403,"Wrong employee")
        row=conn.execute("SELECT * FROM email_outbox WHERE id=?",(email_id,)).fetchone()
        if not row:raise HTTPException(404,"No email")
        return dict(row),{"id":"synthetic_personal_mailbox"}

    def test_delete_cancels_old_audit_and_requeues_released_customer(self):
        with patch.object(DRAFT,"_mine",side_effect=self._mine):
            output=DRAFT.delete(self.path,"usr_alex","EML-0433")
        self.assertTrue(output["ok"])
        self.assertTrue(output["audit_retained"])
        self.assertTrue(output["first_touch_recovery"]["requeued"])
        with db.get_conn(str(self.path)) as c:
            old=c.execute("SELECT * FROM email_outbox WHERE id='EML-0433'").fetchone()
            self.assertEqual(old["status"],"cancelled")
            self.assertEqual(old["approval_status"],"revoked")
            self.assertIsNone(old["approved_at"])
            self.assertIsNone(old["scheduled_at"])
            job=c.execute("SELECT * FROM crm_intake_trial_jobs WHERE customer_id='CUS-SYNTH'").fetchone()
            self.assertEqual(job["stage"],"manual_first_touch_authorized")
            self.assertIsNone(job["outbox_id"])
            self.assertIsNone(job["contact_id"])
            prior=c.execute("SELECT status,processing_state FROM tasks WHERE id='TSK-SYNTH'").fetchone()
            self.assertEqual(tuple(prior),("done","owner_deleted_review_requeued"))
            self.assertEqual(IdGen(c,"email_outbox","EML").next(),"EML-0434")
            self.assertTrue(c.execute("SELECT 1 FROM change_log "
                "WHERE entity_id='EML-0433' AND field='deleted'").fetchone())
            self.assertEqual(c.execute("SELECT count(*) FROM email_outbox").fetchone()[0],1)

    def test_owner_only_backlog_exception_exactly_once_after_old_cancelled(self):
        import lanjing_deleted_first_touch_recovery as RECOVERY
        with patch.object(DRAFT,"_mine",side_effect=self._mine):
            DRAFT.delete(self.path,"usr_alex","EML-0433")
        with db.get_conn(str(self.path)) as c:
            c.execute("""INSERT INTO tasks(
                id,customer_id,action,due_date,kind,priority,status,
                task_type,created_at,updated_at)
                VALUES('TSK-NEW','CUS-SYNTH','review fresh mail','2026-11-12',
                'waiting','B','open','first_touch',
                '2026-11-12 10:00:00','2026-11-12 10:00:00')""")
            self.assertFalse(RECOVERY.owner_requested_review_slot(
                c,'CUS-SYNTH','TSK-NEW','EML-WRONG'))
            self.assertTrue(RECOVERY.owner_requested_review_slot(
                c,'CUS-SYNTH','TSK-NEW','EML-0433'))
            c.execute("""INSERT INTO change_log(
                entity,entity_id,field,old_value,new_value,actor,changed_at)
                VALUES('email_outbox','EML-0434',
                'owner_deleted_first_touch_review_cap_exception',
                'EML-0433','EML-0434','owner_requested_intake_redraft',
                '2026-11-12 10:00:00')""")
            self.assertFalse(RECOVERY.owner_requested_review_slot(
                c,'CUS-SYNTH','TSK-NEW','EML-0433'))

    def test_denied_employee_cannot_delete(self):
        with patch.object(DRAFT,"_mine",side_effect=self._mine):
            with self.assertRaises(HTTPException) as ctx:
                DRAFT.delete(self.path,"usr_iris","EML-0433")
        self.assertEqual(ctx.exception.status_code,403)
        with db.get_conn(str(self.path)) as c:
            self.assertEqual(c.execute("SELECT status FROM email_outbox WHERE id='EML-0433'").fetchone()[0],
                             "awaiting_approval")

    def test_approved_draft_is_not_deletable(self):
        with db.get_conn(str(self.path)) as c:
            c.execute("UPDATE email_outbox SET approval_status='approved',approved_at=? WHERE id='EML-0433'",
                      ("2026-11-12 09:01:00",))
            c.commit()
        with patch.object(DRAFT,"_mine",side_effect=self._mine):
            with self.assertRaises(HTTPException) as ctx:
                DRAFT.delete(self.path,"usr_alex","EML-0433")
        self.assertEqual(ctx.exception.status_code,409)
        with db.get_conn(str(self.path)) as c:
            self.assertEqual(c.execute("SELECT status FROM email_outbox WHERE id='EML-0433'").fetchone()[0],
                             "awaiting_approval")

    def test_state_conflict_rolls_back_cancellation(self):
        with db.get_conn(str(self.path)) as c:
            c.execute("UPDATE crm_intake_trial_jobs SET stage='needs_human' WHERE customer_id='CUS-SYNTH'")
            c.commit()
        with patch.object(DRAFT,"_mine",side_effect=self._mine):
            with self.assertRaises(HTTPException) as ctx:
                DRAFT.delete(self.path,"usr_alex","EML-0433")
        self.assertEqual(ctx.exception.status_code,409)
        with db.get_conn(str(self.path)) as c:
            self.assertEqual(c.execute("SELECT status FROM email_outbox WHERE id='EML-0433'").fetchone()[0],
                             "awaiting_approval")


if __name__=="__main__":
    unittest.main()
