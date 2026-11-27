"""V3-07 regression: synthetic SQLite only, no research/send/provider."""
import os,json,unittest,sqlite3
from unittest.mock import patch
import db
import prospect_product_readiness_v3 as V
import prospect_promotion_service as P
import prospect_inventory_v3 as INV
import daily_acquisition_controller as DAC
import agent_work_service as AWS
import luoke_business_context as LBC
import test_prospect_category_production as FIXTURE

class ProductReadinessTests(unittest.TestCase):
    setUp=FIXTURE.ProductionCategoryTests.setUp
    def prospect(self):
        return dict(self.conn.execute("SELECT * FROM prospect_candidates WHERE id='PRO-PROD'").fetchone())
    def preflight(self):
        return P.category_promotion_preflight(self.conn,"PRO-PROD")
    def test_category_fit_and_full_catalogue(self):
        d=V.offer_context(self.conn,self.prospect())
        self.assertEqual({x["code"] for x in d["sellable_catalogue"]},{x["code"] for x in LBC.allowed_products(self.conn)})
        self.assertEqual({x["code"] for x in d["ranking"]},{x["code"] for x in d["sellable_catalogue"]})
        self.assertFalse(d["current_purchase_proven"])
        self.assertTrue(all(not x["purchase_proof"] for x in d["ranking"]))
        self.assertTrue(self.preflight()["eligible"])
        with patch.dict(os.environ,{"CRM_PROSPECT_CATEGORY_RESEARCH_V2":"0"}):
            self.assertFalse(P.promotion_guard(self.conn,"PRO-PROD")["automatic_can_promote"])
        with patch.dict(os.environ,{"CRM_PROSPECT_CATEGORY_RESEARCH_V2":"1"}):
            self.assertTrue(P.promotion_guard(self.conn,"PRO-PROD")["automatic_can_promote"])
            self.assertIn("PRO-PROD",DAC._promotable_ids(self.conn,10))
            self.assertEqual(DAC._promotable_ids(self.conn,0),[])
            r=P.promote_candidate(self.conn,"PRO-PROD",actor="daily_acquisition")
            self.assertTrue(r["research_only_admission"])
            self.assertFalse(r["outbound_authorized"])
            self.assertTrue(V.research_only_admission(self.conn,r["customer_id"]))
            self.assertNotIn("PRO-PROD",INV.first_touch_candidates(self.conn)["candidates"])
            self.assertEqual(self.conn.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)
    def test_semantic_original_quote_and_nonbuyer(self):
        quote="Our facility extrudes insulated electrical conductors for industrial equipment."
        self.conn.execute("UPDATE prospect_evidence SET raw_text=? WHERE id='PEV-PROD'",(quote,))
        self.assertEqual(AWS._category_evidence_handoff(self.conn,self.prospect()),"review_triage")
        verdict={"decision":"relevant_buyer","auto_relevant":True,"evidence_refs":[{"source_url":"https://atlasmasterbatch.example/products","excerpt":quote}]}
        self.conn.execute("""INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,raw_text,provenance,created_at)
           VALUES('PEV-AI','PRO-PROD','provider_triage','https://atlasmasterbatch.example/products',?,'agent_provider_triage_v1',?)""",(json.dumps(verdict),db.now_str()))
        self.assertTrue(V.semantic_category_evidence(self.conn,self.prospect()))
        self.assertEqual(AWS._category_evidence_handoff(self.conn,self.prospect()),"category_review")
        self.assertTrue(self.preflight()["eligible"],self.preflight()["reasons"])
        with patch.dict(os.environ,{"CRM_PROSPECT_CATEGORY_RESEARCH_V2":"1"}):
            self.assertFalse(P.promotion_guard(self.conn,"PRO-PROD")["automatic_can_promote"])
        self.conn.execute("UPDATE prospect_evidence SET raw_text='Different page content' WHERE id='PEV-PROD'")
        self.assertIsNone(V.semantic_verdict(self.conn,self.prospect()))
        self.conn.execute("UPDATE prospect_evidence SET raw_text=? WHERE id='PEV-PROD'",(quote,))
        verdict.update(decision="nonbuyer",auto_relevant=False,auto_nonbuyer=True)
        self.conn.execute("UPDATE prospect_evidence SET raw_text=? WHERE id='PEV-AI'",(json.dumps(verdict),))
        self.assertFalse(self.preflight()["eligible"])
    def test_derived_and_cross_domain_are_not_original(self):
        self.conn.execute("UPDATE prospect_evidence SET evidence_type='website_product_match' WHERE id='PEV-PROD'")
        self.assertEqual(V.original_pages(self.conn,self.prospect()),[])
        self.assertFalse(self.preflight()["eligible"])
        self.conn.execute("UPDATE prospect_evidence SET evidence_type='website_page',source_url='https://third-party.example/products' WHERE id='PEV-PROD'")
        self.assertEqual(V.original_pages(self.conn,self.prospect()),[])
        self.assertFalse(self.preflight()["eligible"])
    def test_stale_match_is_not_purchase_and_real_listing_revalidated(self):
        code="UV-328"
        self.conn.execute("""INSERT INTO prospect_product_matches(id,candidate_id,product_code,match_type,match_score,reason,evidence_count,created_at,updated_at)
            VALUES('PM-V307','PRO-PROD',?,'strong',90,'synthetic',0,?,?)""",(code,db.now_str(),db.now_str()))
        self.assertFalse(V.grade_profile(self.conn,self.prospect())["explicit_grade_verified"])
        self.assertTrue(self.preflight()["eligible"])
        self.conn.execute("UPDATE prospect_evidence SET raw_text='Our product UV-328 ultraviolet absorber for polymer compounding.',source_url='https://foreign.example/products' WHERE id='PEV-PROD'")
        self.assertFalse(V.grade_profile(self.conn,self.prospect())["explicit_grade_verified"])
        self.conn.execute("UPDATE prospect_evidence SET source_url='https://atlasmasterbatch.example/products' WHERE id='PEV-PROD'")
        grade=V.grade_profile(self.conn,self.prospect())
        self.assertEqual(grade["explicit_official_grade_codes"],[code])
        self.assertFalse(grade["current_purchase_proven"])
        self.assertFalse(grade["official_grade_evidence"][0]["purchase_proof"])
        self.assertFalse(self.preflight()["eligible"])
    def test_actual_writer_context_has_full_catalogue_and_nonpurchase_offers(self):
        import initial_outreach_ai as I
        import ai_commercial_context_service as CONTEXT
        self.conn.execute("INSERT INTO products(code,name,category,applications) VALUES('UV-328','UV-328','UV Stabilization','polymer UV stabilization')")
        self.conn.execute("INSERT INTO products(code,name,category,applications) VALUES('AO-1010','AO-1010','Antioxidant','polymer stabilization')")
        self.conn.execute("UPDATE prospect_evidence SET raw_text=raw_text || ' We also distribute UV-328 ultraviolet absorber.' WHERE id='PEV-PROD'")
        r=FIXTURE.ProductionCategoryTests.promote(self)
        c=dict(self.conn.execute("SELECT * FROM customers WHERE id=?",(r["customer_id"],)).fetchone())
        contact=dict(self.conn.execute("SELECT * FROM contacts WHERE customer_id=?",(c["id"],)).fetchone())
        with patch.object(I.LFTP,"personalize_from_legacy",return_value={}):
            context,_=I.build_context(self.conn,"PRO-PROD",c,contact,"email",True)
        self.assertEqual({x["code"] for x in context["allowed_products"]},{x["code"] for x in LBC.allowed_products(self.conn)})
        self.assertTrue(all(not x["purchase_proof"] for x in context["product_offer_decision_v3"]["ranking"]))
        self.conn.execute("UPDATE customers SET owner_user_id='usr_alex' WHERE id=?",(c["id"],))
        typed=CONTEXT.build(self.conn,c["id"],contact_id=contact["id"],owner_user_id="usr_alex",as_of=db.now_str())
        self.assertTrue(typed.seller_catalogue)
        self.assertTrue(all(not x.get("buyer_purchase_confirmed") for x in typed.seller_offer_candidates))
        self.assertTrue(any(x.get("basis")=="official_application_or_listing_not_purchase" for x in typed.seller_offer_candidates))
    def test_hold_scope(self):
        p=self.prospect()
        p.update(discovery_status="on_hold",contact_research_outcome="relevant_gateway_guard_blocked")
        for reason in ("缺少产品匹配证据","缺少具体产品匹配或已核实的官网业务类别证据"):
            p["hold_reason"]="Promotion Guard 尚未满足："+reason+"。转 30 天低频复核。"
            self.assertTrue(V.is_category_only_hold(p))
            p["hold_reason"]="Promotion Guard 尚未满足："+reason+"；客户已拒绝联系"
            self.assertFalse(V.is_category_only_hold(p))
if __name__=="__main__":unittest.main()
