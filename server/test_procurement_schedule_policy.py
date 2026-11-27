"""No live providers, customer data or transport; test durable scheduling."""
import tempfile,unittest
from pathlib import Path
from unittest.mock import patch
import db
import procurement_schedule_policy as S
import lanjing_procurement_contact_research_service as P
import lanjing_manual_info_followup as F
import lanjing_manual_buyer_research as M

NOW="2026-11-26 20:05:00"
def budget(used=0,cap=25):
    return {"max_new_provider_calls":cap,"new_or_uncertain_calls":used,"eligible":used<cap}

class ProcurementScheduleTests(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory();self.addCleanup(t.cleanup)
        self.c=db.get_conn(str(Path(t.name)/"synthetic.sqlite"));self.addCleanup(self.c.close)
        db.init_db(self.c);P.ensure_schema(self.c);F.ensure_schema(self.c);M.ensure_schema(self.c)
        for cid in ("CUS-MANUAL","CUS-AUTO"):
            self.c.execute("""INSERT INTO customers(id,name,domain,status,owner_user_id,excluded,created_at)
              VALUES(?,?,?,'已发邮件','usr_alex',0,?)""",(cid,cid+" Fictional Chemicals",cid.lower()+".example",NOW))
            S.defer(self.c,cid,NOW,"queued",NOW)
        self.c.execute("""INSERT INTO email_outbox(id,customer_id,to_addr,status,approval_status)
            VALUES('EML-MANUAL','CUS-MANUAL','info@fictional.example','sent','approved')""")
        self.c.execute("""INSERT INTO lanjing_manual_info_followup_requests
            (email_id,customer_id,requested_by,original_recipient,requested_at,deadline_date,mode,max_contacts,state,updated_at)
            VALUES('EML-MANUAL','CUS-MANUAL','usr_alex','info@fictional.example','2026-11-26 14:41:16','2026-12-01','parallel',3,'research',?)""",(NOW,))
        self.c.commit()
    def test_parallel_is_priority_and_owner_scoped(self):
        self.assertEqual(P._next_customer(self.c,NOW)["id"],"CUS-MANUAL")
        self.c.execute("UPDATE lanjing_manual_info_followup_requests SET requested_by='other'")
        self.assertIsNone(S.next_manual(self.c,NOW))
    def test_reserve_and_exhaustion(self):
        self.assertTrue(S.reserve_budget(budget(19),False)["eligible"])
        self.assertTrue(S.reserve_budget(budget(20),False)["eligible"])
        self.assertTrue(S.reserve_budget(budget(20),True)["eligible"])
        self.assertFalse(S.reserve_budget(budget(25),True)["eligible"])
        self.assertEqual(S.reserve_budget(budget(20),False)["manual_reserved"],0)
        self.assertFalse(S.reserve_budget(budget(25),False)["eligible"])
    def test_budget_exhausted_defers_without_attempt_or_call(self):
        with patch.object(P,"_provider_research_budget",return_value=budget(25)):
            r=P._run_one(self.c,current=NOW,search_fn=lambda *_:self.fail("no research"),provider_fn=lambda *_:self.fail("no call"))
        self.assertEqual(r["next_due_at"],"2026-11-27 00:00:00")
        row=self.c.execute("SELECT * FROM crm_procurement_research WHERE customer_id='CUS-MANUAL'").fetchone()
        self.assertEqual((row["status"],row["attempt_count"],row["last_error"]),("deferred",0,"daily_budget_exhausted"))
    def test_recovery_preserves_count_and_budget_and_email(self):
        self.c.execute("UPDATE crm_procurement_research SET status='running',attempt_count=8,updated_at='2026-11-26 14:41:53' WHERE customer_id='CUS-MANUAL'")
        before=dict(self.c.execute("SELECT * FROM email_outbox WHERE id='EML-MANUAL'").fetchone())
        self.c.commit()
        with S.worker_lock(self.c) as held:
            self.assertTrue(held)
            with S.worker_lock(self.c) as other:self.assertFalse(other)
            with patch.object(P,"_provider_research_budget",return_value=budget(25)):
                r=S.recover_interrupted(self.c,NOW)
        self.assertEqual(r[0]["next_due_at"],"2026-11-27 00:00:00")
        self.assertEqual(self.c.execute("SELECT attempt_count FROM crm_procurement_research WHERE customer_id='CUS-MANUAL'").fetchone()[0],8)
        self.assertEqual(before,dict(self.c.execute("SELECT * FROM email_outbox WHERE id='EML-MANUAL'").fetchone()))
        self.assertEqual(S.recover_interrupted(self.c,NOW),[])
    def test_completed_receipt_is_not_automatically_repurchased(self):
        self.c.execute("UPDATE crm_procurement_research SET status='running',attempt_count=8,updated_at='2026-11-26 14:41:53' WHERE customer_id='CUS-MANUAL'")
        row={"customer_id":"CUS-MANUAL","receipt_source":"new_codex_execution","status":"completed","receipt_id":"fixture"}
        with S.worker_lock(self.c):
            with patch("provider_efficiency_guard.audit_rows",return_value=[row]):
                r=S.recover_interrupted(self.c,NOW)
        self.assertEqual(r[0]["reason"],"completed_receipt_requires_review")
        self.assertEqual(tuple(self.c.execute("SELECT status,next_due_at,attempt_count FROM crm_procurement_research WHERE customer_id='CUS-MANUAL'").fetchone()),("result_review",None,8))
        self.assertNotEqual(P._next_customer(self.c,NOW)["id"],"CUS-MANUAL")
    def test_recovery_with_uncertain_paid_call_waits(self):
        self.c.execute("UPDATE crm_procurement_research SET status='running',attempt_count=8,updated_at='2026-11-26 14:41:53' WHERE customer_id='CUS-MANUAL'")
        row={"customer_id":"CUS-MANUAL","receipt_source":None,"status":"result_uncertain"}
        with S.worker_lock(self.c):
            with patch.object(P,"_provider_research_budget",return_value=budget()),patch("provider_efficiency_guard.audit_rows",return_value=[row]):
                r=S.recover_interrupted(self.c,NOW)
        self.assertEqual(r[0]["reason"],"interrupted_provider_outcome_wait")
        self.assertEqual(r[0]["next_due_at"],"2026-11-27 00:00:00")
    def test_view_uses_real_budget_wait_and_next_day(self):
        row=dict(self.c.execute("SELECT * FROM crm_procurement_research WHERE customer_id='CUS-MANUAL'").fetchone())
        with patch.object(P,"_provider_research_budget",return_value=budget(25)):
            w=S.worker_snapshot(self.c,"CUS-MANUAL",row,NOW)
        self.assertEqual(w["display_status"],"budget_wait")
        self.assertEqual(w["next_due_at"],"2026-11-27 00:00:00")
        self.assertEqual(w["budget_used"],25)
