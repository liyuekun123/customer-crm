"""Synthetic regression for first-touch supplier offers; no production mutations."""
import json
import sqlite3
import unittest

import first_touch_evidence_brief as BRIEF
import first_touch_commercial_writing as WRITING
import lanjing_intake_research_service as RESEARCH
import lanjing_verified_research_outreach_service as OUT


class TentativeSupplierOfferTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(":memory:")
        self.db.row_factory=sqlite3.Row
        self.db.executescript("""
          CREATE TABLE crm_customer_intake(
            customer_id TEXT, source TEXT, status TEXT, created_at TEXT,
            products_json TEXT
          );
          CREATE TABLE products(code TEXT,name TEXT,category TEXT,cas TEXT,
            applications TEXT,aliases TEXT,source TEXT);
          CREATE TABLE discovery_products(
            product_code TEXT,category TEXT,is_active INTEGER,
            application_keywords_json TEXT,generic_keywords_json TEXT);
          CREATE TABLE customers(id TEXT,domain TEXT,profile_md TEXT);
          CREATE TABLE crm_intake_research_jobs(
            customer_id TEXT,status TEXT,updated_at TEXT,id TEXT,result_json TEXT);
        """)
        for code in ("HALS-770","HALS-944","HALS-622","AO-1010"):
            self.db.execute(
                "INSERT INTO products(code,category) VALUES(?,?)",
                (code,"受阻胺光稳定剂" if code.startswith("HALS") else "抗氧剂"))
            self.db.execute(
                "INSERT INTO discovery_products(product_code,category,is_active) VALUES(?,?,1)",
                (code,"HALS" if code.startswith("HALS") else "Antioxidant"))
        self.db.execute("INSERT INTO customers(id,domain) VALUES('CUS-9001','synthetic-mb.example')")
        self.db.execute(
            "INSERT INTO crm_customer_intake VALUES(?,?,?,?,?)",
            ("CUS-9001","external_agent","created_hold","2026-11-11",
             json.dumps(["HALS-770","HALS-944","HALS-622",
                         "HALS-5050 (supplier availability unconfirmed)"])))
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def test_preselected_seller_grades_survive_without_buyer_role(self):
        catalog={r["code"]:dict(r) for r in self.db.execute(
            "SELECT * FROM products")}
        got=OUT._intake_sellable_offer_hints(
            self.db,{"id":"CUS-9001"},catalog)
        self.assertEqual([x["code"] for x in got],
                         ["HALS-770","HALS-944","HALS-622"])
        self.assertTrue(all(x["buyer_purchase_confirmed"] is False for x in got))
        self.assertEqual(got[0]["source"],"crm_customer_intake")
        self.assertNotIn("HALS-5050",[x["code"] for x in got])
        person=WRITING.brief({"name":"Synthetic Dev",
                              "role_class":"销售","role":"Business Development"},
                             recipient_grade_verified=False,
                             allowed_products=got)
        self.assertEqual(person["recipient_role"],"named_business_contact")
        self.assertIn("grade",person["primary_call_to_action"])
        self.assertIn("business conversation",person["primary_call_to_action"])
        self.assertIn("referral",person["primary_call_to_action"])

    def test_exact_nonnumeric_flame_retardants_survive_as_seller_hints(self):
        for code in ("DBDPE","APP","PCTP"):
            self.db.execute("INSERT INTO products(code,category) VALUES(?,?)",
                            (code,"flame_retardant"))
        self.db.execute(
            "INSERT INTO crm_customer_intake VALUES(?,?,?,?,?)",
            ("CUS-9001","external_agent","created_hold","2026-11-12",
             json.dumps(["DBDPE","APP (source comparison)","PCTP",
                         "MDH (not authorized)","unknown descriptions",
                         "Please ask about DBDPE"])) )
        self.db.commit()
        catalog={r["code"]:dict(r) for r in self.db.execute("SELECT * FROM products")}
        got=OUT._intake_sellable_offer_hints(
            self.db,{"id":"CUS-9001"},catalog)
        self.assertEqual([x["code"] for x in got[:3]],
                         ["DBDPE","APP","PCTP"])
        self.assertFalse(any(x["code"]=="MDH" for x in got))
        self.assertTrue(all(x["buyer_purchase_confirmed"] is False for x in got))

    def _draft(self,code,allowed=None):
        return dict(
            ai_provider="codex",customer_id="CUS-9001",contact_id="CON-9001",
            subject="Light stabilizer options for synthetic UV masterbatch",
            body_text=("Dear Team, we supply "+code+
              " as one possible polymer additive offering. "
              "Would this grade be relevant to your sourcing plans?"),
            ai_metadata_json=json.dumps({
                "trial_inquiry_only":True,
                "grounded_copy_evidence":{
                    "seller_offer_candidates":allowed or ["HALS-770","HALS-944","HALS-622"],
                    "preselected_offer_policy":"owner_intake_tentative_supplier_offer_v1",
                    "preselected_offer_codes":["HALS-770","HALS-944","HALS-622"],
                    "evidence_confidence_policy":"first_touch_grade_evidence_confidence_v2"
                }
            }))

    def test_approval_accepts_intake_seller_offer_not_proven_recipe(self):
        self.assertEqual(
            BRIEF.approval_grade_errors(self.db,self._draft("HALS-770")),[])

    def test_unknown_supplier_grade_is_not_authorized(self):
        problems=BRIEF.approval_grade_errors(
            self.db,self._draft("HALS-5050"))
        self.assertTrue(problems,problems)
        self.assertIn("HALS-5050"," ".join(problems))

    def test_model_metadata_cannot_self_authorize_unsourced_grade(self):
        # A seller may introduce a real SKU without proof that a buyer uses it.
        self.assertEqual(BRIEF.approval_grade_errors(
            self.db,self._draft("AO-1010",allowed=["AO-1010"])),[])

    def test_model_cannot_authorize_unproven_ptmeg_technical_offer(self):
        self.db.execute(
            "INSERT INTO products(code,category) VALUES('AO-264','抗氧剂')")
        self.db.execute(
            "INSERT INTO discovery_products(product_code,category,is_active) "
            "VALUES('AO-264','Antioxidant',1)")
        self.db.commit()
        offer=OUT._technical_supplier_hypothesis_offers(
            self.db,{"id":"CUS-9001"},{"AO-264":{"category":"抗氧剂"}})
        self.assertEqual(offer,[])
        draft=self._draft("AO-264",allowed=["AO-264"])
        draft["ai_metadata_json"]=json.dumps({
            "trial_inquiry_only":True,
            "grounded_copy_evidence":{
                "seller_offer_candidates":["AO-264"],
                "technical_hypothesis_offer_codes":["AO-264"],
                "evidence_confidence_policy":"first_touch_grade_evidence_confidence_v2"}})
        self.assertEqual(BRIEF.approval_grade_errors(self.db,draft),[])

    def test_research_compaction_retains_uv_application_cue(self):
        excerpt=("Skip to content Home About Products " * 35)+(
            "UV stabilizer masterbatches for agricultural films and "
            "outdoor plastics "+("Product details " * 20))
        salient=RESEARCH._salient_first_party_excerpt(excerpt)
        self.assertLessEqual(len(salient),650)
        self.assertIn("UV stabilizer masterbatches",salient)


if __name__=="__main__":
    unittest.main()
