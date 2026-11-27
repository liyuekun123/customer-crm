"""Mock-only recovery of 4192 falsely classified Provider retries."""
from __future__ import annotations
import datetime as dt
import json
import os
import tempfile
import unittest
from unittest.mock import patch

import db
import lanjing_legacy_followup_retry_reconcile as REPAIR
import multi_sales_email_policy as POLICY
import task_work_service as TWS


class LegacyRetryRepairTests(unittest.TestCase):
    def setUp(self):
        f,self.path=tempfile.mkstemp(prefix="lanjing-4192-false-retry-",suffix=".db")
        os.close(f)
        self.addCleanup(lambda:os.path.exists(self.path) and os.unlink(self.path))
        self.c=db.get_conn(self.path)
        self.addCleanup(self.c.close)
        db.init_db(self.c)
        self.c.execute("""INSERT OR IGNORE INTO customers(
            id,name,owner_user_id,status,created_at)
            VALUES('CUS-SYN','Synthetic buyer','usr_alex','已发邮件','2026-10-20')""")
        self.c.execute("""INSERT INTO contacts(
            id,customer_id,email,name)
            VALUES('CON-SYN','CUS-SYN','buyer@synthetic.example','Buyer')""")
        self.c.execute("""UPDATE channel_accounts SET
            verification_status='verified',enabled=1
            WHERE id='mail_alex_lanjing'""")
        self.c.execute("""INSERT OR IGNORE INTO crm_users(
            id,username,display_name,role,status)
            VALUES('usr_iris','synthetic-iris','Synthetic Iris','sales','active')""")
        self.c.execute("""INSERT INTO email_outbox(
            id,customer_id,contact_id,to_addr,status,approval_status,
            sales_owner_user_id,mailbox_account_id,subject,body_text,
            smtp_status,delivery_status,archive_status,
            smtp_message_id,email_mcp_msgid,sent_at,created_at)
            VALUES('EML-SYN','CUS-SYN','CON-SYN','buyer@synthetic.example',
                   'sent','approved',NULL,NULL,'Synthetic first contact',
                   'We can supply synthetic antioxidant samples safely.',
                   'sent','smtp_accepted_all','archived',
                   '<synthetic-verified@lanjingchemical.com>',
                   'synthetic-4192-job','2026-11-02 10:00:00','2026-11-02')""")
        self.note=("【系统节奏任务 customer-cadence-v2】第7天。\n"+
                   "【跟进Provider自动重试】第1次：Provider错误\n"+
                   "【跟进Provider自动重试】第2次：Provider错误")
        self.c.execute("""INSERT INTO tasks(
            id,customer_id,task_type,kind,is_send,status,processing_state,
            assigned_user_id,action,due_date,next_worker_at,note,attempt_index)
            VALUES('TSK-SYN','CUS-SYN','no_reply_followup','follow_up',1,
                   'open','idle',NULL,'第7天跟进','2026-11-09 10:00',
                   '2026-11-09 22:07:00',?,2)""",(self.note,))
        self.run_detail={"action":"provider_retry_scheduled",
                         "failure_kind":"provider_error",
                         "reason":REPAIR.FALSE_RETRY_REASON,
                         "next_worker_at":"2026-11-09 22:07:00",
                         "retry_attempt":2}
        self._save_run()
        self.c.commit()
        self.now=dt.datetime(2026,11,9,20,30)
        self.sender={"user_id":"usr_alex",
                     "mailbox_account_id":"mail_alex_lanjing"}

    def _save_run(self,detail=None):
        payload={"steps":[{"name":"general_task_worker",
                           "result":{"draft_result":{"items":[
                               {"id":"TSK-SYN","draft_mode":
                                detail if detail is not None else self.run_detail}]}}}]}
        self.c.execute("""INSERT INTO worker_orchestrator_runs(
            id,mode,status,requested_by,started_at,finished_at,
            result_json,completed_steps,requested_limit,created_at,updated_at)
            VALUES('ORC-SYN','execute','completed','orchestrator_background',
                   '2026-11-09 20:07:00','2026-11-09 20:08:00',?,12,4,
                   '2026-11-09 20:07:00','2026-11-09 20:08:00')""",
            (json.dumps(payload),))

    def project(self,*,dry_run=False):
        with patch.object(POLICY,"ai_sender_context",return_value=self.sender):
            return REPAIR.reconcile(self.c,now=self.now,dry_run=dry_run)

    def test_readonly_preview_never_updates_task(self):
        before=dict(self.c.execute("SELECT * FROM tasks WHERE id='TSK-SYN'").fetchone())
        projected=self.project(dry_run=True)
        self.assertEqual(projected["recovered"],["TSK-SYN"])
        self.assertTrue(projected["dry_run"])
        after=dict(self.c.execute("SELECT * FROM tasks WHERE id='TSK-SYN'").fetchone())
        self.assertEqual(before,after)


    def test_proven_misclassification_recovers_once_without_sending(self):
        first=self.project()
        self.assertEqual(first["recovered"],["TSK-SYN"],first)
        row=self.c.execute("""SELECT next_worker_at,attempt_index,note,status,
                              processing_state FROM tasks WHERE id='TSK-SYN'""").fetchone()
        self.assertEqual(row["next_worker_at"],"2026-11-09 20:30:00")
        self.assertEqual(row["attempt_index"],0)
        self.assertIn(REPAIR.RESET_MARKER,row["note"])
        self.assertEqual(row["status"],"open")
        self.assertEqual(row["processing_state"],"idle")
        self.assertEqual(self.project()["recovered"],[])
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],1)

    def test_only_exact_failure_receipt_recovers(self):
        self.c.execute("DELETE FROM worker_orchestrator_runs WHERE id='ORC-SYN'")
        self._save_run({**self.run_detail,"reason":"actual provider timeout"})
        self.c.commit()
        self.assertEqual(self.project()["recovered"],[])
        row=self.c.execute("SELECT next_worker_at FROM tasks WHERE id='TSK-SYN'").fetchone()
        self.assertEqual(row["next_worker_at"],"2026-11-09 22:07:00")

    def test_unverified_or_wrong_sender_never_auto_recovers(self):
        for column,value in (
                ("archive_status","not_archived"),
                ("delivery_status","delivery_unknown"),
                ("sales_owner_user_id","usr_iris"),
        ):
            with self.subTest(field=column):
                self.c.execute("UPDATE email_outbox SET "+column+"=?",(value,))
                self.c.commit()
                self.assertEqual(self.project()["recovered"],[])
                original={"archive_status":"archived",
                          "delivery_status":"smtp_accepted_all",
                          "sales_owner_user_id":None}[column]
                self.c.execute("UPDATE email_outbox SET "+column+"=?",(original,))
                self.c.commit()

    def test_corrected_retry_does_not_count_old_false_provider_attempts(self):
        task={"id":"TSK-SYN","customer_id":"CUS-SYN",
              "task_type":"no_reply_followup",
              "note":self.note+"\n"+REPAIR.RESET_MARKER,
              "claimed_by":"synthetic-worker"}
        with (patch.object(TWS,"_now",return_value=self.now),
              patch.object(TWS,"now_str",return_value="2026-11-09 20:30:00"),
              patch.object(TWS,"release_task",return_value=True),
              patch.object(TWS.NS,"resolve_notification"),
              patch.object(TWS.SV,"log_change")):
            result=TWS._schedule_cadence_provider_retry(
                self.c,task=task,worker_id="synthetic-worker",
                run_id="RUN-SYN",error="genuine transient timeout")
        self.assertEqual(result["retry_attempt"],1)
        self.assertFalse(result["sent"])


if __name__=="__main__":
    unittest.main()
