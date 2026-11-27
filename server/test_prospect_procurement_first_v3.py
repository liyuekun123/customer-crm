"""Isolated procurement-first regression, no live provider or transport."""
import json
import os
import unittest
from unittest.mock import patch
import db
import prospect_procurement_first_v3 as S
import prospect_first_touch_v3 as FT
import prospect_promotion_service as PPS
import prospect_inventory_v3 as INV
import lanjing_generic_recipient_review as GENERIC
import lanjing_contact_research_context as CONTEXT
import lanjing_procurement_contact_research_service as R
import agent_work_service as AWS
import test_daily_acquisition_controller as FIX

class ProcurementFirstTests(unittest.TestCase):
    setUp=FIX.DailyAcquisitionControllerTests.setUp
    tearDown=FIX.DailyAcquisitionControllerTests.tearDown
    _seed_promotable_candidate=FIX.DailyAcquisitionControllerTests._seed_promotable_candidate
    def enable(self):
        flag=patch.dict(os.environ,{S.FLAG:"1"})
        flag.start();self.addCleanup(flag.stop)
    def promote(self):
        self.enable()
        self._seed_promotable_candidate()
        r=PPS.promote_candidate(self.conn,"PRO-P",actor="daily_acquisition")
        self.conn.commit()
        return r
    def contact(self,cid,kind="info",name=None,role=None,source=None,note=None,verified=True,id="CON-S"):
        email=kind+"@promotable.example"
        source=source or "Agent官网研究:https://promotable.example/contact"
        self.conn.execute("""INSERT INTO contacts(id,customer_id,name,role,email,email_type,source,notes,
             verify_note,email_mx,verify_result,verified_at,is_do_not_send)
             VALUES(?,?,?,?,?,?,?,?,?,?,?,?,0)""",(id,cid,name,role,email,"personal" if name else "general",source,
                "Official published address "+email+" "+str(name or "")+" "+str(role or ""),note,1 if verified else None,
                "通过" if verified else "待核验",db.now_str() if verified else None))
        return dict(self.conn.execute("SELECT * FROM contacts WHERE id=?",(id,)).fetchone())
    def completed(self,cid,coverage=None):
        coverage=coverage or [{"category":"first_party_or_known_sources","matching_sources":2,"status":"fetched"},{"category":"ai_live_public_source","status":"completed"}]
        self.conn.execute("UPDATE crm_procurement_research SET status='done_no_buyer',queries_json=?,next_due_at='2099-01-01 00:00:00' WHERE customer_id=?",(json.dumps(coverage),cid))
    def test_promotion_seeds_and_never_writes_before_ready(self):
        r=self.promote();cid=r["customer_id"]
        self.assertEqual(r["next_action"],"research")
        self.assertEqual(self.conn.execute("SELECT status FROM crm_procurement_research WHERE customer_id=?",(cid,)).fetchone()[0],"deferred")
        self.assertFalse(FT.state(self.conn,cid)["eligible"])
        self.assertEqual(INV.first_touch_candidates(self.conn)["tasks"],[])
        self.assertEqual(FT.outboxes(self.conn,cid),[])
        S.seed(self.conn,cid)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM crm_procurement_research WHERE customer_id=?",(cid,)).fetchone()[0],1)
    def test_info_and_unknown_cannot_skip_research(self):
        r=self.promote();cid=r["customer_id"]
        x=self.contact(cid)
        self.assertFalse(GENERIC.before_new_cold_draft(self.conn,cid,x["email"])["allowed"])
        y=self.contact(cid,"somebox",id="CON-U")
        self.assertFalse(GENERIC.before_new_cold_draft(self.conn,cid,y["email"])["allowed"])
        self.completed(cid,[{"category":"ai_live_public_source","status":"completed"}])
        self.assertFalse(S.assessment(self.conn,cid)["ready"])
    def test_true_buyer_route_wins_and_reuses_research_task(self):
        r=self.promote();cid=r["customer_id"]
        self.contact(cid)
        # Remove historical ambiguous fixture role; insert independently
        # verified same-domain original purchasing department.
        x=self.contact(cid,"purchase",role="Procurement department",id="CON-P")
        a=S.assessment(self.conn,cid)
        self.assertEqual(a["state"],"buyer_route_ready")
        self.assertEqual(a["selected_contact_id"],x["id"])
        self.assertFalse(a["named_buyer_verified"])
        self.assertTrue(S.admission(self.conn,cid,x)["allowed"])
        self.assertFalse(S.admission(self.conn,cid,{"id":"CON-S"})["allowed"])
        self.assertEqual(AWS._formal_contact_options(self.conn,cid,"PRO-P","recommended",None)[0]["formal"]["id"],x["id"])
        self.assertEqual(S.reconcile(self.conn)["converted"],1)
        self.assertEqual(S.reconcile(self.conn)["converted"],0)
        self.assertEqual([t["id"] for t in FT.tasks(self.conn,cid)],[r["task_id"]])
        self.assertEqual(FT.outboxes(self.conn,cid),[])
    def test_verified_mx_without_role_proof_is_not_buyer(self):
        r=self.promote();cid=r["customer_id"]
        x=self.contact(cid,"jane",name="Jane Example",role="Procurement Manager",source="External Agent API:public_procurement_research:https://promotable.example/team")
        self.assertFalse(S.admission(self.conn,cid,x)["allowed"])
        self.conn.execute("UPDATE contacts SET verify_note='current_first_party_named_role_and_mx_verified' WHERE id=?",(x["id"],))
        x=dict(self.conn.execute("SELECT * FROM contacts WHERE id=?",(x["id"],)).fetchone())
        self.assertTrue(S.admission(self.conn,cid,x)["allowed"])
        self.assertTrue(S.assessment(self.conn,cid)["named_buyer_verified"])
    def test_fallback_after_credible_research_only_no_pending_buyer(self):
        r=self.promote();cid=r["customer_id"]
        self.conn.execute("DELETE FROM contacts WHERE customer_id=?",(cid,))
        x=self.contact(cid)
        self.completed(cid)
        self.assertTrue(S.admission(self.conn,cid,x)["allowed"])
        self.assertEqual(S.assessment(self.conn,cid)["state"],"referral_ready")
        self.contact(cid,"maybe",name="Jane Example",role="Procurement Manager",verified=False,id="CON-B")
        self.assertFalse(S.admission(self.conn,cid,x)["allowed"])
        self.assertEqual(S.assessment(self.conn,cid)["state"],"buyer_verification_pending")
    def test_research_context_reuses_first_party_prospect_source(self):
        r=self.promote();cid=r["customer_id"]
        c=dict(self.conn.execute("SELECT * FROM customers WHERE id=?",(cid,)).fetchone())
        pack=CONTEXT.compact_context(self.conn,c)
        self.assertIn("https://promotable.example/products",pack["existing_source_urls"])
        self.assertTrue(pack["research_only"])
    def test_new_pre_provider_no_paid_call(self):
        import email_generation_preflight as PRE
        r=self.promote();cid=r["customer_id"]
        x=self.contact(cid)
        c=dict(self.conn.execute("SELECT * FROM customers WHERE id=?",(cid,)).fetchone())
        with patch.object(PRE.SENDER,"native_employee_drafts_enabled",return_value=True),patch.object(PRE.BUDGET.CONFIG,"active_owner",return_value=True):
            out=PRE.new_first_touch(self.conn,c,x,check_lifecycle=False)
        self.assertFalse(out["allowed"])
        self.assertIn("procurement_first",out["blocked"])
        self.assertFalse(out["provider_called"])
    def test_no_auto_retarget_sent_or_existing_mail(self):
        r=self.promote();cid=r["customer_id"]
        self.contact(cid,"purchase",role="Procurement department",id="CON-P")
        self.conn.execute("INSERT INTO email_outbox(id,customer_id,status,to_addr) VALUES('EML-SYN',?,'scheduled','info@promotable.example')",(cid,))
        self.assertEqual(S.reconcile(self.conn)["converted"],0)
        self.assertEqual(self.conn.execute("SELECT to_addr FROM email_outbox WHERE id='EML-SYN'").fetchone()[0],"info@promotable.example")
    def test_enabled_scheduler_respects_due_and_reuses_verified_buyer(self):
        r=self.promote();cid=r["customer_id"]
        self.conn.execute("UPDATE crm_procurement_research SET next_due_at='2000-01-01 00:00:00' WHERE customer_id=?",(cid,))
        self.conn.commit()
        self.assertEqual(R._next_customer(self.conn,db.now_str())["id"],cid)
        self.conn.execute("UPDATE crm_procurement_research SET status='done',next_due_at='2099-01-01 00:00:00' WHERE customer_id=?",(cid,))
        self.conn.commit()
        self.assertIsNone(R._next_customer(self.conn,db.now_str()))
        self.conn.execute("UPDATE crm_procurement_research SET next_due_at='2000-01-01 00:00:00' WHERE customer_id=?",(cid,))
        self.contact(cid,"purchase",role="Procurement department",id="CON-P")
        self.conn.commit()
        self.assertEqual(R._next_customer(self.conn,db.now_str())["id"],cid)
        def no_network(*args,**kwargs):
            raise AssertionError("verified buyer route must not use network/provider")
        out=R._run_one(self.conn,search_fn=no_network,fetch_fn=no_network,provider_fn=no_network,current=db.now_str())
        self.assertEqual(out["action"],"reused_verified_buyer_route")
        self.assertFalse(out["provider_called"])
        self.assertEqual(FT.outboxes(self.conn,cid),[])
    def test_report_is_read_only(self):
        r=self.promote()
        self.conn.commit()
        before=self.conn.total_changes
        d=S.report(self.conn)
        self.assertEqual(d["counts"]["customers"],1)
        self.assertEqual(self.conn.total_changes,before)
        self.assertFalse(d["role_learning"]["auto_apply"])
if __name__=="__main__":unittest.main()
