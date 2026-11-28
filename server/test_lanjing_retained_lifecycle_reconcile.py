"""Lifecycle self-healing using only synthetic customers and offline SQLite."""
import json
import os
import tempfile
import unittest
import datetime
from unittest import mock
import db
import services as SV
import lanjing_retained_lifecycle_reconcile as L
import lanjing_existing_remediation_service as R


class RetainedLifecycleTests(unittest.TestCase):
    def setUp(self):
        f,self.path=tempfile.mkstemp(prefix="retained-cycle-",suffix=".db")
        os.close(f)
        self.addCleanup(lambda:os.path.exists(self.path) and os.unlink(self.path))
        self.conn=db.get_conn(self.path)
        self.addCleanup(self.conn.close)
        db.init_db(self.conn)
        self.conn.execute("""CREATE TABLE IF NOT EXISTS lanjing_history_links(
            lanjing_customer_id TEXT PRIMARY KEY,legacy_customer_id TEXT)""")
        for suffix,stage in (("A","待开发"),("B","暂停"),("C","待开发")):
            cid="CUS-"+suffix
            self.conn.execute("""INSERT INTO customers(id,name,domain,status,
                excluded,created_at,updated_at)
                VALUES(?,?,'synthetic.test',?,0,'2026-10-21','2026-10-21')""",
                (cid,"Synthetic "+suffix+" Buyer",stage))
            self.conn.execute(
                "INSERT INTO lanjing_history_links VALUES(?,?)",
                (cid,"OLD-"+suffix))
        self.conn.commit()

    def task(self,ident,cid,state="awaiting_email_approval",action="审核官网新客户首封开发邮件"):
        self.conn.execute("""INSERT INTO tasks(id,customer_id,task_type,
          status,processing_state,action,kind,priority,due_date,
          created_at,updated_at,requires_approval,is_send)
          VALUES(?,?,'first_touch','open',?,?,'waiting','A',
          '2026-10-22 10:00:00','2026-10-22 09:00:00',
          '2026-10-22 09:00:00',1,0)""",(ident,cid,state,action))
        self.conn.commit()

    def test_missing_draft_returns_to_safe_worker_queue(self):
        self.task("TSK-A","CUS-A")
        before=L.reconcile(self.conn,apply=False)
        self.assertEqual(before["issues"],1)
        self.assertEqual(self.conn.execute(
            "SELECT processing_state FROM tasks WHERE id='TSK-A'"
            ).fetchone()[0],"awaiting_email_approval")
        changed=L.reconcile(self.conn,apply=True)
        self.assertEqual(changed["items"][0]["decision"],"requeue_contact_preflight")
        row=self.conn.execute(
            "SELECT task_type,processing_state,status FROM tasks WHERE id='TSK-A'"
            ).fetchone()
        self.assertEqual(row[:],("lanjing_development_activate",
                                 "needs_contact_replacement","open"))
        self.assertEqual(L.reconcile(self.conn,apply=True)["issues"],0)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_paused_customer_does_not_get_new_outreach(self):
        self.task("TSK-B","CUS-B")
        L.reconcile(self.conn,apply=True)
        self.assertEqual(self.conn.execute(
            "SELECT processing_state FROM tasks WHERE id='TSK-B'"
            ).fetchone()[0],"needs_human")

    def test_real_review_email_does_not_get_requeued(self):
        self.task("TSK-C","CUS-C")
        self.conn.execute("""INSERT INTO email_outbox(
          id,customer_id,task_id,status,approval_status,subject,
          to_addr,created_at,updated_at)
          VALUES('EML-C','CUS-C','TSK-C','awaiting_approval',
          'awaiting_approval','Synthetic review','buyer@synthetic.test',
          '2026-10-22','2026-10-22')""")
        self.conn.commit()
        self.assertEqual(L.reconcile(self.conn,apply=True)["issues"],0)
        self.assertEqual(self.conn.execute(
            "SELECT processing_state FROM tasks WHERE id='TSK-C'"
            ).fetchone()[0],"awaiting_email_approval")

    def test_approved_mail_survives_reconciliation_even_with_prior_sent_message(self):
        self.task("TSK-APPROVED","CUS-C")
        self.conn.execute("""INSERT INTO email_outbox(
          id,customer_id,task_id,status,approval_status,subject,
          to_addr,created_at,updated_at)
          VALUES('EML-OLD','CUS-C',NULL,'sent','approved',
          'Synthetic earlier contact','old@synthetic.test',
          '2026-10-22','2026-10-22')""")
        self.conn.execute("""INSERT INTO email_outbox(
          id,customer_id,task_id,status,approval_status,subject,
          to_addr,created_at,updated_at)
          VALUES('EML-APPROVED','CUS-C','TSK-APPROVED','approved','approved',
          'Synthetic approved second contact','new@synthetic.test',
          '2026-10-23','2026-10-23')""")
        self.conn.commit()
        first=L.reconcile(self.conn,apply=True)
        second=L.reconcile(self.conn,apply=True)
        self.assertIn("approved_waiting_manual_dispatch",
            [x["decision"] for x in first["items"]])
        self.assertEqual(second["issues"],0)
        self.assertEqual(tuple(self.conn.execute(
            "SELECT status,processing_state FROM tasks WHERE id='TSK-APPROVED'"
            ).fetchone()),("open","approved_waiting_manual_dispatch"))
        self.assertEqual(self.conn.execute(
            "SELECT status FROM email_outbox WHERE id='EML-APPROVED'"
            ).fetchone()[0],"approved")

    def test_only_exact_auto_cancelled_approved_task_can_be_restored(self):
        self.task("TSK-AUTO","CUS-C")
        self.conn.execute("""UPDATE tasks SET status='cancelled',
            processing_state='superseded_by_existing_outbox',
            note='已有真实邮件/触达；旧假待审任务关闭。'
            WHERE id='TSK-AUTO'""")
        self.conn.execute("""INSERT INTO email_outbox(
          id,customer_id,task_id,status,approval_status,
          approved_at,content_hash,approved_content_hash,subject,
          to_addr,created_at,updated_at)
          VALUES('EML-AUTO','CUS-C','TSK-AUTO','approved','approved',
          '2026-11-24 06:55:00',?,?, 'Synthetic approved draft',
          'buyer@synthetic.test','2026-11-24','2026-11-24')""",
          ("a"*64,"a"*64))
        self.conn.commit()
        row=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-AUTO'").fetchone())
        self.assertTrue(L.restore_auto_cancelled_approved_task(self.conn,row))
        self.assertEqual(tuple(self.conn.execute(
            "SELECT status,processing_state FROM tasks WHERE id='TSK-AUTO'"
            ).fetchone()),("open","approved_waiting_manual_dispatch"))
        self.assertFalse(L.restore_auto_cancelled_approved_task(self.conn,row))
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox WHERE task_id='TSK-AUTO'"
            ).fetchone()[0],1)

    def test_manual_cancellation_or_competing_draft_cannot_be_restored(self):
        self.task("TSK-NO","CUS-C")
        self.conn.execute("""UPDATE tasks SET status='cancelled',
            processing_state='cancelled_by_owner' WHERE id='TSK-NO'""")
        self.conn.execute("""INSERT INTO email_outbox(
          id,customer_id,task_id,status,approval_status,approved_at,
          content_hash,approved_content_hash,created_at,updated_at)
          VALUES('EML-NO','CUS-C','TSK-NO','approved','approved',
          '2026-11-24',?,?, '2026-11-24','2026-11-24')""",
          ("b"*64,"b"*64))
        row=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-NO'").fetchone())
        self.assertFalse(L.restore_auto_cancelled_approved_task(self.conn,row))
        self.conn.execute("""UPDATE tasks SET processing_state='superseded_by_existing_outbox',
            note='已有真实邮件/触达；旧假待审任务关闭。' WHERE id='TSK-NO'""")
        self.conn.execute("""INSERT INTO email_outbox(
          id,customer_id,status,created_at,updated_at)
          VALUES('EML-COMPETING','CUS-C','awaiting_approval',
          '2026-11-24','2026-11-24')""")
        self.assertFalse(L.restore_auto_cancelled_approved_task(self.conn,row))
        self.assertEqual(self.conn.execute(
            "SELECT status FROM tasks WHERE id='TSK-NO'"
            ).fetchone()[0],"cancelled")

    def test_existing_scheduled_mail_changes_only_task_label(self):
        self.task("TSK-SCHED","CUS-C")
        self.conn.execute("""INSERT INTO email_outbox(
          id,customer_id,task_id,status,approval_status,
          email_mcp_msgid,subject,created_at,updated_at)
          VALUES('EML-SCHED','CUS-C','TSK-SCHED',
          'scheduled','approved','MCP-SYNTHETIC','Synthetic scheduled',
          '2026-10-22','2026-10-22')""")
        self.conn.commit()
        result=L.reconcile(self.conn,apply=True)
        self.assertEqual(result["items"][0]["decision"],
                         "already_scheduled_not_waiting_for_approval")
        self.assertEqual(self.conn.execute(
            "SELECT status,processing_state FROM tasks WHERE id='TSK-SCHED'"
            ).fetchone()[:],("open","awaiting_scheduled_send"))
        self.assertEqual(self.conn.execute(
            "SELECT status,approval_status FROM email_outbox WHERE id='EML-SCHED'"
            ).fetchone()[:],("scheduled","approved"))

    def test_delivery_unknown_never_creates_duplicate_draft(self):
        self.task("TSK-UNKNOWN","CUS-C")
        self.conn.execute("""INSERT INTO email_outbox(
          id,customer_id,task_id,status,approval_status,subject,
          created_at,updated_at)
          VALUES('EML-UNKNOWN','CUS-C','TSK-UNKNOWN',
          'delivery_unconfirmed','revoked','Synthetic delivery unknown',
          '2026-10-22','2026-10-22')""")
        self.conn.commit()
        L.reconcile(self.conn,apply=True)
        self.assertEqual(self.conn.execute(
            "SELECT processing_state FROM tasks WHERE id='TSK-UNKNOWN'"
            ).fetchone()[0],"needs_human")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],1)

    def test_prior_deleted_review_recovered_from_exact_human_audit(self):
        self.task("TSK-PRIOR","CUS-A","needs_human",
                  "核对历史明确转介的采购联系人和旧联系限制")
        SV.log_change(self.conn,"email_outbox","EML-OLD","deleted",
                      "Initial sourcing for Synthetic A Buyer",None,
                      reason="Deleted by customer reviewer",actor="web")
        self.conn.commit()
        result=L.reconcile(self.conn,apply=True)
        self.assertEqual(result["items"][0]["decision"],
                         "confirmed_prior_review_deletion")
        row=self.conn.execute(
            "SELECT task_type,processing_state FROM tasks WHERE id='TSK-PRIOR'"
            ).fetchone()
        self.assertEqual(row[:],("lanjing_development_activate",
                                 "needs_contact_replacement"))
        self.assertEqual(L.reconcile(self.conn,apply=True)["issues"],0)

    def test_exhausted_research_resumes_only_for_material_evidence_change(self):
        self.conn.execute("""INSERT INTO tasks(id,customer_id,task_type,
          status,processing_state,attempt_index,action,due_date,
          created_at,updated_at)
          VALUES('TSK-R','CUS-A','lanjing_existing_contact_replacement',
           'open','research_paused_no_new_evidence',3,'Find real buyer',
           '2030-01-01','2026-10-27','2026-10-27')""")
        initial=R._source_fingerprint(self.conn,"CUS-A")
        self.conn.execute("UPDATE tasks SET policy_json=? WHERE id='TSK-R'",
            (json.dumps({"retained_research_source_hash":initial}),))
        self.conn.commit()
        self.assertEqual(R.resume_paused_on_source_change(self.conn)["resumed"],0)
        # A mere timestamp refresh is NOT new research evidence.
        self.conn.execute("UPDATE customers SET updated_at='2026-10-27 22:00:00' WHERE id='CUS-A'")
        self.conn.commit()
        self.assertEqual(R.resume_paused_on_source_change(self.conn)["resumed"],0)
        self.conn.execute("UPDATE customers SET domain='new-synthetic.test' WHERE id='CUS-A'")
        self.conn.commit()
        self.assertEqual(R.resume_paused_on_source_change(self.conn)["resumed"],1)
        row=self.conn.execute(
            "SELECT processing_state,attempt_index FROM tasks WHERE id='TSK-R'"
            ).fetchone()
        self.assertEqual(row[:],("research_due",0))

    def _paused_research(self, task_id, customer_id="CUS-A", due="2026-11-01 09:00:00"):
        policy={
            "retained_research_source_hash":R._source_fingerprint(self.conn,customer_id),
            "retained_research_paused_reason":"no_new_verifiable_source_after_three_attempts",
        }
        self.conn.execute("""INSERT INTO tasks(id,customer_id,task_type,status,
           processing_state,attempt_index,action,due_date,policy_json,
           created_at,updated_at,requires_approval,is_send)
           VALUES(?,?,'lanjing_existing_product_application_research',
             'open','research_paused_no_new_evidence',3,'Research again only if due',
             ?,?,'2026-10-01','2026-10-01',0,0)""",
           (task_id,customer_id,due,json.dumps(policy)))
        self.conn.commit()

    def test_periodic_recheck_only_after_existing_due_date_and_flag(self):
        self._paused_research("TSK-PERIODIC")
        self._paused_research("TSK-FUTURE",due="2026-12-20 09:00:00")
        now=datetime.datetime(2026,11,15,12)
        flag={"CRM_LANJING_RETAINED_RESEARCH_PERIODIC_RECHECK_ENABLED":"1"}
        self.assertEqual(R.resume_paused_on_periodic_due(self.conn,now=now)["resumed"],0)
        with mock.patch.dict(os.environ,flag):
            result=R.resume_paused_on_periodic_due(self.conn,now=now)
            repeat=R.resume_paused_on_periodic_due(self.conn,now=now)
        self.assertEqual(result["resumed"],1)
        self.assertEqual(repeat["resumed"],0)
        rows={r[0]:(r[1],r[2]) for r in self.conn.execute(
            "SELECT id,processing_state,attempt_index FROM tasks WHERE id LIKE 'TSK-%'")}
        self.assertEqual(rows["TSK-PERIODIC"],("research_due",2))
        self.assertEqual(rows["TSK-FUTURE"],("research_paused_no_new_evidence",3))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_periodic_recheck_is_bounded_per_batch_not_per_day(self):
        for n in range(6):self._paused_research(f"TSK-MONTHLY-{n}")
        flag={"CRM_LANJING_RETAINED_RESEARCH_PERIODIC_RECHECK_ENABLED":"1"}
        with mock.patch.dict(os.environ,flag):
            first=R.resume_paused_on_periodic_due(self.conn,
                now=datetime.datetime(2026,11,15,12))
            second=R.resume_paused_on_periodic_due(self.conn,
                now=datetime.datetime(2026,11,15,13))
        self.assertEqual(first["resumed"],5)
        self.assertEqual(second["resumed"],1)
        self.assertIsNone(first["daily_limit"])
        self.assertEqual(first["batch_limit"],5)
        self.assertEqual(self.conn.execute("""SELECT COUNT(*) FROM tasks
            WHERE processing_state='research_paused_no_new_evidence'""").fetchone()[0],0)
        with mock.patch.dict(os.environ,flag):
            self.assertEqual(R.resume_paused_on_periodic_due(self.conn,
                now=datetime.datetime(2026,11,15,14))["resumed"],0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_periodic_wait_never_resets_retries_for_changed_source(self):
        self._paused_research("TSK-CHANGED")
        self.conn.execute("UPDATE customers SET domain='changed-source.test' WHERE id='CUS-A'")
        self.conn.commit()
        with mock.patch.dict(os.environ,{
            "CRM_LANJING_RETAINED_RESEARCH_PERIODIC_RECHECK_ENABLED":"1"}):
            result=R.resume_paused_on_periodic_due(self.conn,
                now=datetime.datetime(2026,11,15,12))
        self.assertEqual(result["resumed"],0)
        self.assertEqual(R.resume_paused_on_source_change(self.conn)["resumed"],1)
        self.assertEqual(self.conn.execute(
            "SELECT attempt_index FROM tasks WHERE id='TSK-CHANGED'").fetchone()[0],0)


if __name__=="__main__":
    unittest.main()
