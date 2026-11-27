"""Synthetic first-touch technical evidence confidence policy regression.

No external lookups, send, approval, provider cost, or production DB edits.
"""
import json
import sqlite3
import unittest
from unittest.mock import patch

import db
import first_touch_evidence_brief as BRIEF
import first_touch_grade_confidence as CONF
import email_outbox_service as EOS


class GradeEvidenceConfidenceTests(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(":memory:")
        self.conn.row_factory=sqlite3.Row
        db.init_db(self.conn)
        self.cid="CUS-CONFIDENCE-SYNTH"
        self.domain="polymer-fixtures.example"
        self.conn.execute("""INSERT INTO customers (id,name,domain,status,excluded)
            VALUES(?, 'Synthetic Extrusion Inc.',?,'待开发',0)""",
            (self.cid,self.domain))
        self.conn.execute("""INSERT INTO crm_customer_intake
            (id,customer_id,owner_user_id,source,status,request_key,created_at,updated_at)
            VALUES('INT-CONF',?,'usr_alex','manual','accepted','grade-confidence',
                   '2026-11-10','2026-11-10')""",(self.cid,))
        self.conn.execute("""INSERT INTO crm_intake_research_jobs
            (id,intake_id,customer_id,status,attempts,due_at,result_json,
             created_at,updated_at)
            VALUES('IRJ-CONF','INT-CONF',?,'done',1,'2026-11-10','{}',
                   '2026-11-10','2026-11-10')""",(self.cid,))
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def update(self,code,matched,text="",url=None):
        url=url or "https://polymer-fixtures.example/products"
        data={"official_findings":[{"site":"https://polymer-fixtures.example",
            "application_page_excerpts":([{"source_url":url,"excerpt":text}]
                                         if text else []),
            "product_matches":[{"product_code":code,"match_type":"medium",
               "evidence":[{"source_url":url,"matched_terms":matched,
                            "match_type":"medium"}]}]}]}
        self.conn.execute("UPDATE crm_intake_research_jobs SET result_json=? "
                          "WHERE customer_id=?",(json.dumps(data),self.cid))
        return BRIEF.from_research(self.conn,self.cid,self.domain)

    def score(self,code,matched,text,url=None):
        result=self.update(code,matched,text,url)
        decisions=CONF.evaluate(self.conn,self.cid,self.domain,
                                result["application_fit_products"])
        self.assertEqual(len(decisions),1,result)
        return decisions[0]

    def test_pvc_electrical_conduit_is_category_not_uv_p(self):
        s=self.score("UV-P",["PVC"],
                     "uPVC electrical conduits and fittings for building wiring.")
        self.assertEqual(s["level"],"category_only")
        self.assertEqual(s["confidence"],0.66)
        self.assertEqual(s["reason"],"missing_product_or_uv_exposure")

    def test_outdoor_uv_resistant_pvc_conduit_qualifies_uv_p(self):
        s=self.score("UV-P",["PVC"],
                     "Outdoor UV-resistant uPVC electrical conduits and fittings.")
        self.assertTrue(s["allowed"])
        self.assertGreaterEqual(s["confidence"],CONF.MIN_GRADE_CONFIDENCE)
        self.assertFalse(s["buyer_purchase_confirmed"])

    def test_hdpe_pipe_antioxidant_qualifies_specific_grade(self):
        for code in ("AO-1010","AO-168"):
            with self.subTest(code=code):
                s=self.score(code,["polyethylene"],
                    "Our polyethylene HDPE pipes and fittings are made by extrusion.")
                self.assertTrue(s["allowed"])

    def test_polyethylene_without_end_product_is_not_grade_confidence(self):
        s=self.score("AO-1010",["polyethylene"],"We serve polyethylene customers.")
        self.assertFalse(s["allowed"])

    def test_pp_outdoor_hals_qualified_indoor_hals_category(self):
        self.assertFalse(self.score("HALS-770",["polypropylene"],
           "Polypropylene injection moulded chairs and crates for indoor use.")["allowed"])
        self.assertTrue(self.score("HALS-770",["polypropylene"],
           "Polypropylene moulded outdoor chairs designed for UV resistance.")["allowed"])

    def test_flame_retardants_require_explicit_end_use_requirement(self):
        indoor=CONF.judge("FR-245","Flame Retardant",
           "https://polymer-fixtures.example/products",["PVC"],
           "PVC electrical conduit fittings")
        self.assertFalse(indoor["allowed"])
        qualified=CONF.judge("FR-245","Flame Retardant",
           "https://polymer-fixtures.example/products",["PVC"],
           "PVC electrical conduits and fittings certified to UL94 V0 fire resistance.")
        self.assertTrue(qualified["allowed"])

    def test_specialized_clarifier_and_rubber_grades(self):
        self.assertFalse(CONF.judge("3988","Clarifier","https://polymer-fixtures.example",
            ["polypropylene"],"Polypropylene containers")["allowed"])
        self.assertTrue(CONF.judge("3988","Clarifier","https://polymer-fixtures.example",
            ["polypropylene"],"Transparent polypropylene injection moulded containers")["allowed"])
        self.assertFalse(CONF.judge("6PPD","Rubber","https://polymer-fixtures.example",
            ["rubber"],"Rubber products for industrial applications")["allowed"])
        self.assertTrue(CONF.judge("6PPD","Rubber","https://polymer-fixtures.example",
            ["rubber"],"Rubber tire retreading tread compounds for ozone resistance.")["allowed"])

    def test_unrelated_page_cannot_supply_missing_uv_evidence(self):
        self.update("UV-P",["PVC"],"PVC electrical conduits and fittings",
                    "https://polymer-fixtures.example/pvc")
        data=json.loads(self.conn.execute(
            "SELECT result_json FROM crm_intake_research_jobs WHERE customer_id=?",
            (self.cid,)).fetchone()[0])
        data["official_findings"][0]["application_page_excerpts"].append({
            "source_url":"https://polymer-fixtures.example/outdoor",
            "excerpt":"Outdoor UV-resistant polyethylene garden chairs."})
        self.conn.execute("UPDATE crm_intake_research_jobs SET result_json=? "
                          "WHERE customer_id=?",(json.dumps(data),self.cid))
        offers=BRIEF.from_research(self.conn,self.cid,self.domain)
        decisions=CONF.evaluate(self.conn,self.cid,self.domain,
                               offers["application_fit_products"])
        self.assertFalse(decisions[0]["allowed"])

    def test_untrusted_site_and_user_submitted_profile_do_not_pass(self):
        self.conn.execute("""UPDATE customers SET profile_md=?
             WHERE id=?""",("Buyer says outdoor UV-resistant PVC conduit "
                             "and buys UV-P",self.cid))
        self.update("UV-P",["PVC"],"Outdoor UV-resistant PVC conduits.",
                    "https://unrelated-supplier.example/products")
        self.assertEqual(CONF.evaluate(self.conn,self.cid,self.domain,
                         [{"code":"UV-P","source_url":
                           "https://unrelated-supplier.example/products",
                           "application_terms":["PVC"]}]),[])

    def test_missing_excerpts_fall_back_to_category(self):
        s=self.score("UV-P",["PVC"],"")
        self.assertFalse(s["allowed"])
        self.assertEqual(s["reason"],"no_official_product_page_excerpt")

    def test_keyword_separated_from_specific_product_is_not_joined(self):
        text=("uPVC electrical conduits and fittings are made for buildings. "
              +("Catalog details and factory information. "*14)+
              "Outdoor UV resistant PP chairs are also available.")
        s=self.score("UV-P",["PVC"],text)
        self.assertFalse(s["allowed"])

    def test_approval_rechecks_current_source_not_metadata_confidence(self):
        self.update("UV-P",["PVC"],"uPVC electrical conduits and fittings.")
        row={"id":"EML-SYNTH","customer_id":self.cid,"ai_provider":"codex",
             "subject":"UV-P for electrical PVC conduit",
             "body_text":"We can offer UV-P as a candidate for technical review.",
             "ai_metadata_json":json.dumps({
               "trial_inquiry_only":True,
               "grounded_copy_evidence":{
                  "official_application_terms":["PVC"],
                  "seller_offer_candidates":["UV-P"],
                  "provider_confidence":0.99}})}
        with patch.object(EOS.LBC,"PUBLIC_BRAND","lanjing"):
            errs=EOS.mandatory_ai_source_errors(row,self.conn)
            # Real seller SKU alone does not prove buyer consumption, but
            # the prescreened grade-confidence score cannot veto the draft.
            self.assertEqual(errs,[])
            self.update("UV-P",["PVC"],
                "Outdoor UV resistant uPVC electrical conduits and fittings.")
            self.assertEqual(EOS.mandatory_ai_source_errors(row,self.conn),[])

    def test_technical_qualified_still_not_proven_purchase(self):
        s=self.score("UV-P",["PVC"],
                     "Outdoor UV-resistant uPVC electrical conduits and fittings.")
        self.assertTrue(s["allowed"])
        self.assertFalse(s["buyer_purchase_confirmed"])

    def test_sales_gateway_may_receive_tentative_supported_grade(self):
        self.update("UV-P",["PVC"],
                    "Outdoor UV resistant uPVC electrical conduits and fittings.")
        self.conn.execute("""INSERT INTO contacts
            (id,customer_id,email,role_class,role,source,verify_result)
            VALUES('CON-GRADE-SYNTH',?,'sales@polymer-fixtures.example',
                   '销售','EXPORT','Agent官网研究:https://polymer-fixtures.example',
                   '通过')""",(self.cid,))
        row={"id":"EML-SYNTH","customer_id":self.cid,
             "contact_id":"CON-GRADE-SYNTH","ai_provider":"codex",
             "subject":"UV-P for outdoor PVC conduit",
             "body_text":"We can offer UV-P as a candidate for technical review.",
             "ai_metadata_json":json.dumps({
                "trial_inquiry_only":True,
                "grounded_copy_evidence":{
                   "official_application_terms":["PVC"],
                   "seller_offer_candidates":["UV-P"],
                   "evidence_confidence_policy":CONF.VERSION}})}
        with patch.object(EOS.LBC,"PUBLIC_BRAND","lanjing"):
            errs=EOS.mandatory_ai_source_errors(row,self.conn)
            self.assertEqual(errs,[],
                "Source-backed tentative seller offer must not require a purchasing title")
            self.conn.execute("""UPDATE contacts SET role_class='采购',role='BUYER'
                              WHERE id='CON-GRADE-SYNTH'""")
            self.assertEqual(EOS.mandatory_ai_source_errors(row,self.conn),[])

    def test_role_class_precedence_does_not_upgrade_export_sales(self):
        self.assertFalse(CONF.verified_recipient_for_grades(
            "销售","HEAD OF SALES and purchasing support"))
        self.assertFalse(CONF.verified_recipient_for_grades("销售","EXPORT"))
        self.assertFalse(CONF.verified_recipient_for_grades(None,""))
        self.assertTrue(CONF.verified_recipient_for_grades("采购","BUYER"))
        self.assertTrue(CONF.verified_recipient_for_grades("R&D","technical"))
        self.assertFalse(CONF.verified_recipient_for_grades("采购","EXPORT SALES"))

if __name__=="__main__":
    unittest.main()
