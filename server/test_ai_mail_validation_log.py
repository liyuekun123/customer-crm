import tempfile
import datetime as dt
import unittest
from pathlib import Path
from unittest.mock import patch
import ai_mail_validation_log as LOG
import email_generation_preflight as PRE
import router_admin_mail_gate as ROUTER

class MailValidationLogTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.now=dt.datetime.now(LOG.TZ)
        for p in (patch.object(LOG,"ROOT",self.root),patch.object(LOG,"production_enabled",return_value=True)):
            p.start();self.addCleanup(p.stop)
    def test_pre_and_post_provider_distinct_real_and_reused(self):
        @LOG.audited("first_touch")
        def pre(conn=None,customer=None):
            return {"ok":False,"blocked":"contact_not_verified"}
        @LOG.audited("first_touch")
        def post(conn=None,customer=None):
            LOG.note_provider({"audit_id":"PCA-X","receipt_source":"new_http_execution","model":"test"})
            LOG.note_provider({"audit_id":"PCA-Y","receipt_source":"verified_prior_provider_receipt_replay"})
            return {"ok":False,"blocked":"invalid_claim","metadata":{"risk_flags":["unknown_grade"]}}
        pre(customer={"id":"CUS-A"})
        post(customer={"id":"CUS-B"})
        result=LOG.snapshot(root=self.root,now=self.now)
        self.assertEqual(result["total"],2)
        a=LOG.snapshot(root=self.root,search="CUS-A")["rows"][0]
        b=LOG.snapshot(root=self.root,search="PCA-X")["rows"][0]
        self.assertEqual((a["stage"],a["real_calls"]),("pre_provider",0))
        self.assertEqual((b["stage"],b["real_calls"]),("post_provider",1))
        self.assertIn("unknown_grade",b["reasons"])
        self.assertEqual(len(b["provider_receipts"]),2)
    def test_persist_failure_unknown_and_rollback_independent(self):
        import sqlite3
        conn=sqlite3.connect(":memory:")
        conn.execute("create table customers(id text,owner_user_id text)")
        conn.execute("insert into customers values('CUS-A','usr_alex')")
        LOG.record(conn,lane="outbox",stage="draft_persist",reasons=["signature mismatch buyer@demo.test"],customer_id="CUS-A")
        conn.rollback()
        row=LOG.snapshot(root=self.root)["rows"][0]
        self.assertEqual(row["owner_user_id"],"usr_alex")
        self.assertIsNone(row["real_calls"])
        self.assertNotIn("buyer@demo.test",str(row))
        conn.close()
    def test_reused_block_not_duplicate_and_read_only(self):
        @LOG.audited("followup")
        def reuse():return {"status":"needs_review","reused":True}
        reuse()
        self.assertEqual(LOG.snapshot(root=self.root)["total"],0)
        LOG.record(lane="test",stage="pre_provider",reasons=["gate"],calls=[],at=self.now)
        before=list(self.root.glob("*.jsonl"))[0].read_bytes()
        self.assertEqual(LOG.snapshot(root=self.root,page_size=1)["total"],1)
        self.assertEqual(list(self.root.glob("*.jsonl"))[0].read_bytes(),before)
    def test_admin_endpoint_requires_verified_admin(self):
        with patch.object(ROUTER.ADMIN,"_admin",return_value="usr_alex") as guard:
            res=ROUTER.list_ai_validation_failures(object())
        guard.assert_called_once()
        self.assertEqual(res.status_code,200)

class PreflightTests(unittest.TestCase):
    def test_missing_contact_never_calls_model(self):
        import sqlite3, initial_outreach_ai as IO
        c=sqlite3.connect(":memory:");c.row_factory=sqlite3.Row
        c.executescript("create table customers(id text,owner_user_id text);create table crm_users(id text,status text);create table contacts(id text,customer_id text,email text);insert into customers values('CUS-A','usr_alex');insert into crm_users values('usr_alex','active');")
        with patch.object(PRE.SENDER,"native_employee_drafts_enabled",return_value=True),patch.object(IO.AIP,"generate_initial_outreach") as model:
            res=IO.generate(c,"",{"id":"CUS-A"},{"id":"CON-MISSING","email":"buyer@demo.test"},"email",False)
        self.assertEqual(res["blocked"],"pre_provider_contact_changed_or_missing")
        self.assertEqual(res["provider_attempts"],0)
        model.assert_not_called()
        c.close()
    def test_real_mailbox_signature_probe_and_capacity_gate(self):
        import sqlite3
        import luoke_business_context as BRAND
        import multi_sales_mailbox as MAIL
        from contextlib import ExitStack
        c=sqlite3.connect(":memory:");c.row_factory=sqlite3.Row
        c.executescript("""create table customers(id text,owner_user_id text);
            create table crm_users(id text,status text);
            create table contacts(id text,customer_id text,email text,source text,verify_result text,email_mx int,verified_at text,is_do_not_send int);
            insert into customers values('CUS-A','usr_alex');
            insert into crm_users values('usr_alex','active');
            insert into contacts values('CON-A','CUS-A','buyer@demo.test','fixture','通过',1,'2026-11-25',0);""")
        sig={"signature_text":"Synthetic Sender\nQingdao Lanjing Chemical","signature_html":"<p>Synthetic Sender</p>","snapshot_hash":"hash"}
        sender={"user_id":"usr_alex","mailbox_account_id":"MAIL-A","signature_hash":"hash","signature":sig}
        with ExitStack() as st:
            for p in (patch.object(PRE.SENDER,"native_employee_drafts_enabled",return_value=True),
                      patch.object(PRE.SENDER,"ai_sender_context",return_value=sender),
                      patch.object(PRE.LIFE,"automatic_outreach_guard",return_value={"allowed":True}),
                      patch.object(PRE.GENERIC,"before_new_cold_draft",return_value={"allowed":True}),
                      patch.object(PRE.FIRST,"_active_draft",return_value=None),
                      patch.object(BRAND,"PUBLIC_BRAND","lanjing"),
                      patch.object(MAIL,"signature_snapshot",return_value=sig)):
                st.enter_context(p)
            budget=st.enter_context(patch.object(PRE.BUDGET,"check",return_value={"allowed":True}))
            customer={"id":"CUS-A","owner_user_id":"usr_alex"}
            contact={"id":"CON-A","email":"buyer@demo.test"}
            self.assertTrue(PRE.new_first_touch(c,customer,contact)["allowed"])
            budget.return_value={"allowed":False}
            self.assertEqual(PRE.new_first_touch(c,customer,contact)["blocked"],"approval_cap_reached")
        c.close()
    def test_late_precondition_is_flagged_but_unknown_not_invented(self):
        findings=LOG.timing_findings(["approval_cap_reached","arbitrary_other_reason"],"draft_persist")
        self.assertTrue(findings[0]["timing_review"])
        self.assertEqual(findings[1]["rule"],"UNMAPPED")
        self.assertIsNone(findings[1]["expected_stage"])

    def test_activation_signature_gate_always_passes_connection(self):
        import ast
        tree=ast.parse((Path(__file__).parent/"lanjing_development_activation_service.py").read_text())
        calls=[n for n in ast.walk(tree) if isinstance(n,ast.Call) and isinstance(n.func,ast.Attribute) and n.func.attr=="signature_payload_consistent"]
        self.assertGreaterEqual(len(calls),2)
        self.assertTrue(all(len(n.args)>=2 or any(k.arg=="conn" for k in n.keywords) for n in calls))

if __name__=="__main__":unittest.main()
