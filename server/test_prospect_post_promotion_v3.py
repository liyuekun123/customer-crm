import os,unittest
from unittest.mock import patch
import test_prospect_procurement_first_v3 as FIX
import prospect_post_promotion_v3 as P
import prospect_procurement_first_v3 as S
import prospect_first_touch_v3 as FT
import prospect_research_v2_worker as V2
import prospect_promotion_service as PROM
import lanjing_procurement_contact_research_service as R
import task_work_service as TASKS
import db

class PostPromotionTests(unittest.TestCase):
    setUp=FIX.ProcurementFirstTests.setUp
    tearDown=FIX.ProcurementFirstTests.tearDown
    _seed_promotable_candidate=FIX.ProcurementFirstTests._seed_promotable_candidate
    contact=FIX.ProcurementFirstTests.contact
    def set_flag(self):
        p=patch.dict(os.environ,{S.FLAG:"1","CRM_PROSPECT_POST_PROMOTION_V3":"1",V2.COHORT_FLAG:"",V2.ROLLOUT_FLAG:"",V2.FLAG:"1"})
        p.start();self.addCleanup(p.stop)
    def promote(self):
        self._seed_promotable_candidate()
        r=PROM.promote_candidate(self.conn,"PRO-P",actor="daily_acquisition")
        self.conn.commit()
        return r
    def task(self,r):
        return dict(self.conn.execute("SELECT * FROM tasks WHERE id=?",(r["task_id"],)).fetchone())
    def test_new_promotion_reuses_evidence_and_original_task(self):
        self.set_flag();r=self.promote()
        self.assertEqual(self.task(r)["task_type"],P.TYPE)
        self.assertEqual(self.task(r)["processing_state"],P.WAIT)
        self.assertTrue(P.evidence(self.conn,r["customer_id"])["ready"])
        self.assertEqual(P.preview(self.conn),[])
        self.assertEqual(P.reconcile(self.conn)["counts"],{})
        self.contact(r["customer_id"],"purchase",role="Procurement department",id="CON-P")
        self.assertEqual(P.reconcile(self.conn)["counts"]["converted_to_first_touch"],1)
        self.assertEqual(self.task(r)["task_type"],"first_touch")
        self.assertEqual(FT.outboxes(self.conn,r["customer_id"]),[])
    def test_old_task_retires_without_changing_outbox(self):
        self.set_flag()
        with patch.object(P,"enabled",return_value=False):r=self.promote()
        self.conn.execute("INSERT INTO email_outbox(id,customer_id,status,to_addr) VALUES('EML-X',?,'scheduled','info@promotable.example')",(r["customer_id"],))
        self.assertEqual(P.preview(self.conn)[0]["action"],"retire_redundant")
        self.assertEqual(P.reconcile(self.conn)["counts"]["retire_redundant"],1)
        self.assertEqual(self.task(r)["status"],"closed")
        self.assertEqual(self.conn.execute("SELECT status FROM email_outbox WHERE id='EML-X'").fetchone()[0],"scheduled")
    def test_canary_preserved(self):
        self.set_flag()
        with patch.object(P,"enabled",return_value=False):r=self.promote()
        with patch.object(V2,"cohort_allows",return_value=True):
            self.assertEqual(P.preview(self.conn)[0]["action"],"preserve_v2_canary")
            self.assertEqual(P.reconcile(self.conn)["counts"],{})
        self.assertEqual(self.task(r)["task_type"],V2.TASK_TYPE)
    def test_missing_evidence_uses_budgeted_business_path_not_procurement(self):
        self.set_flag()
        with patch.object(P,"enabled",return_value=False):r=self.promote()
        self.conn.execute("DELETE FROM prospect_evidence WHERE candidate_id='PRO-P'")
        self.conn.commit()
        self.assertEqual(P.reconcile(self.conn)["counts"]["business_research"],1)
        self.assertEqual(self.task(r)["processing_state"],P.DUE)
        self.assertTrue(P.blocks_business(self.conn,r["customer_id"]))
        self.assertEqual(S.assessment(self.conn,r["customer_id"])["state"],P.DUE)
        self.assertIsNone(R._next_customer(self.conn,db.now_str()))
        self.assertFalse(any(x["id"]==r["task_id"] for x in TASKS._load_open_tasks(self.conn)))
        self.contact(r["customer_id"],"purchase",role="Procurement department",id="CON-P")
        self.assertFalse(S.admission(self.conn,r["customer_id"],{"id":"CON-P"})["allowed"])
        self.conn.commit()
        import account_limit_config as C,prospect_research_continuity as B
        with patch.object(C,"enabled",return_value=True),patch.object(B,"eligible_items",return_value=[]):
            self.assertEqual(P.run_due(self.conn,fetch=lambda *a,**k:self.fail("quota exceeded"))["processed"],0)
        self.assertEqual(self.task(r)["processing_state"],P.DUE)
    def test_cached_evidence_reappears_and_releases_only_business_wait(self):
        self.set_flag();r=self.promote()
        self.conn.execute("UPDATE tasks SET processing_state=? WHERE id=?",(P.REVIEW,r["task_id"]))
        self.assertEqual(P.reconcile(self.conn)["counts"]["evidence_reused"],1)
        self.assertEqual(self.task(r)["processing_state"],P.WAIT)
        self.assertFalse(S.assessment(self.conn,r["customer_id"])["ready"])
    def test_human_category_keeps_separate_approved_copy_lane(self):
        self.set_flag();r=self.promote()
        self.conn.execute("UPDATE change_log SET actor='human_category_review' WHERE entity='prospect_candidates' AND entity_id='PRO-P' AND field='discovery_status'")
        self.contact(r["customer_id"],"purchase",role="Procurement department",id="CON-P")
        self.assertEqual(P.reconcile(self.conn)["counts"],{})
        self.assertEqual(self.task(r)["processing_state"],P.WAIT)
        self.assertEqual(FT.outboxes(self.conn,r["customer_id"]),[])

    def test_budgeted_official_supplement_recovers_evidence_without_paid_ai(self):
        self.set_flag()
        with patch.object(P,"enabled",return_value=False):r=self.promote()
        self.conn.execute("DELETE FROM prospect_evidence WHERE candidate_id='PRO-P'");self.conn.commit()
        P.reconcile(self.conn);self.conn.commit()
        import account_limit_config as C,prospect_research_continuity as B
        config={"defaults":{"email":25,"whatsapp":8,"procurement_daily":25,"prospect_daily":1},
                "modes":{k:"company" for k in C.KEYS}}
        with patch.object(C,"enabled",return_value=True),patch.object(C,"read",return_value=config):
            def fetch(website,products,max_pages):
                self.assertEqual(max_pages,6)
                return {"pages":[{"url":"https://promotable.example/products","page_type":"products","text":"Antioxidant 1010 for polymer compounds"},
                                 {"url":"https://unrelated.example/page","text":"fake external evidence"}]}
            out=P.run_due(self.conn,fetch=fetch)
            self.assertEqual(out["processed"],1)
            self.assertEqual(self.task(r)["processing_state"],P.WAIT)
            self.assertEqual(self.conn.execute("SELECT count(*) FROM prospect_evidence WHERE source_url LIKE '%unrelated.example%'").fetchone()[0],0)
            snap=B.budget_snapshot(self.conn,day=db.now_str()[:10],timezone="Asia/Shanghai",hard_cap=50)
            self.assertEqual(snap["chargeable_research_events"],1)
            self.assertEqual(snap["remaining_slots"],0)
            self.assertEqual(P.reserve_canary_round(self.conn,r["customer_id"],r["task_id"]),(None,None))
            self.assertEqual(FT.outboxes(self.conn,r["customer_id"]),[])
    def test_canary_shared_budget_reserves_then_counts_completed_round(self):
        self.set_flag();r=self.promote()
        import account_limit_config as C,prospect_research_continuity as B
        config={"defaults":{"email":25,"whatsapp":8,"procurement_daily":25,"prospect_daily":1},
                "modes":{k:"company" for k in C.KEYS}}
        with patch.object(C,"enabled",return_value=True),patch.object(C,"read",return_value=config):
            run,item=P.reserve_canary_round(self.conn,r["customer_id"],r["task_id"])
            self.assertTrue(run);self.assertEqual(item["source_ref"],"PRO-P")
            P.finish_canary_round(self.conn,run,item,"researched","verified_original_source_review")
            snap=B.budget_snapshot(self.conn,day=db.now_str()[:10],timezone="Asia/Shanghai",hard_cap=50)
            self.assertEqual(snap["chargeable_research_events"],1)
            self.assertEqual(P.reserve_canary_round(self.conn,r["customer_id"],r["task_id"]),(None,None))

    def test_bound_active_outbox_never_closes_its_own_task(self):
        self.set_flag()
        with patch.object(P,"enabled",return_value=False):r=self.promote()
        P.reconcile(self.conn);self.conn.commit()
        self.assertEqual(self.task(r)["status"],"open")
        self.assertEqual(self.task(r)["processing_state"],P.WAIT)
        self.conn.execute("""INSERT INTO email_outbox(id,customer_id,task_id,to_addr,status,approval_status,subject,body_text)
            VALUES('EML-BOUND',?,?,'buyer@promotable.example','awaiting_approval','awaiting_approval','hi','body')""",
            (r["customer_id"],r["task_id"]))
        self.conn.commit()
        out=P.reconcile(self.conn)
        self.assertEqual(out["counts"].get("preserved_bound_outbox"),1)
        self.assertEqual(self.task(r)["status"],"open")
        self.assertEqual(P.plan(self.conn,self.task(r))["action"],"preserve_bound_outbox")
