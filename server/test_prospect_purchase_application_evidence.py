import json
import pathlib
import sqlite3
import unittest

import db
import prospect_purchase_application_evidence as H


class HQ03EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript((pathlib.Path(__file__).parent / "schema.sql").read_text())
        self.conn.execute(
            """INSERT INTO prospect_candidates(
               id,company_name,normalized_name,country,target_country,country_validation_status,
               website,domain,company_type,buyer_fit,description,email,discovery_status,total_score,
               created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "PRO-BLUE", "Bluestar", "bluestar", "Vietnam", "Vietnam", "likely",
                "https://bluestar.example/", "bluestar.example", "compounder", "target_buyer",
                "PVC compound maker", "info@bluestar.example", "discovered", 25,
                db.now_str(), db.now_str(),
            ),
        )
        self.conn.execute(
            """INSERT INTO discovery_products(
               product_code,category,exact_keywords_json,generic_keywords_json,
               application_keywords_json,buyer_type_keywords_json,negative_keywords_json,
               is_active,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,1,?,?)""",
            (
                "UV-531","UV Absorber",'["UV-531"]','["UV absorber"]',
                '["PVC","masterbatch"]','["plastic compounder"]','[]',db.now_str(),db.now_str(),
            ),
        )
        self.conn.execute(
            """INSERT INTO discovery_products(
               product_code,category,exact_keywords_json,generic_keywords_json,
               application_keywords_json,buyer_type_keywords_json,negative_keywords_json,
               is_active,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,1,?,?)""",
            (
                "DBDPE","Flame Retardant",'["DBDPE"]','["flame retardant"]',
                '["wire and cable","ABS"]','["cable compound manufacturer"]','[]',db.now_str(),db.now_str(),
            ),
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def test_packaging_application_classifier_is_strong_for_pp_woven_and_bopp(self):
        a=H.classify_application_text("We manufacture polypropylene BOPP films for flexible packaging.")
        self.assertEqual(a["strength"],"strong")
        self.assertIn("PP",a["resins"])
        self.assertIn("film",a["applications"])
        b=H.classify_application_text("Manufacturer of PP woven sacks, FIBC and BOPP laminated bags.")
        self.assertEqual(b["strength"],"strong")
        self.assertIn("PP",b["resins"])
        self.assertIn("packaging",b["applications"])

    def researcher(self, website, products, max_pages=5):
        return {
            "pages":[{
                "url":"https://bluestar.example/products",
                "page_type":"products",
                "text":"We manufacture virgin PVC compound granules for electric wire and cable. "
                       "Products include flame retardant PVC compound and flexible PVC gasket material. "
                       "We also trade plastic additives.",
                "links":[],
            }],
            "errors":[],
        }

    def test_official_application_creates_p1_and_product_hypotheses_without_product_match(self):
        before = {
            t:self.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            for t in ("customers","email_outbox","whatsapp_outbox")
        }
        out=H.research_candidate(self.conn,"PRO-BLUE",researcher=self.researcher,searcher=lambda *_a,**_k:[])
        app=out["profile"]["application"]; purchase=out["profile"]["purchase"]
        self.assertEqual(app["strength"],"strong")
        self.assertIn("PVC",app["resins"])
        self.assertIn("wire and cable",app["applications"])
        self.assertEqual({x["product_code"] for x in app["candidate_products"]},{"UV-531"})
        self.assertIn("Flame Retardant",app["category_hypotheses"])
        self.assertTrue(all(x["purchase_proof"] is False for x in app["candidate_products"]))
        self.assertEqual(purchase["level"],"P1")
        self.assertEqual(purchase["purchase_score"],15)
        self.assertIn("澜晶",purchase["strongest"]["reason"])
        self.assertIn("应用推断",purchase["strongest"]["reason"])
        self.assertNotIn("洛可",purchase["strongest"]["reason"])
        self.assertNotIn("直接配方兼容性",purchase["strongest"]["reason"])
        stored=self.conn.execute(
            "SELECT raw_text,metadata_json FROM prospect_evidence "
            "WHERE candidate_id='PRO-BLUE' AND provenance='hq03:purchase:v1'"
        ).fetchone()
        self.assertIn("澜晶",stored["raw_text"])
        self.assertNotIn("洛可",stored["metadata_json"])
        self.assertTrue(out["profile"]["application_ready"])
        self.assertFalse(out["profile"]["purchase_verified"])
        self.assertTrue(out["profile"]["needs_purchase_evidence"])
        self.assertTrue(out["profile"]["needs_evidence"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM prospect_product_matches").fetchone()[0],0)
        self.assertEqual(out["v3_score"]["grade"],"B")
        self.assertTrue(out["v3_score"]["shadow_only"])
        self.assertTrue(out["safety"]["v2_unchanged"])
        self.assertTrue(out["safety"]["status_unchanged"])
        after={t:self.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in before}
        self.assertEqual(before,after)

    def test_trade_buyer_exact_recent_china_maps_p3(self):
        self.conn.execute(
            """INSERT INTO prospect_evidence(
               id,candidate_id,evidence_type,source_url,raw_text,confidence,metadata_json,provenance,observed_at,created_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (
                "PEV-T","PRO-BLUE","manual_trade_public","https://trade.example/record","Bluestar imports UV-531 from Qingdao",.9,
                json.dumps({"relation":"buyer_importer","product_description":"UV-531",
                            "shipment_date":str(__import__("datetime").date.today()),"source_country":"China",
                            "access_basis":"public_original","access_authorized":True,"record_ref":"SYN-1","buyer_name":"Bluestar","buyer_domain":"bluestar.example","direction":"import","loading_port":"Qingdao"}),
                "manual:web",db.now_str(),db.now_str(),
            ),
        )
        self.conn.commit()
        out=H.research_candidate(self.conn,"PRO-BLUE",researcher=self.researcher,searcher=lambda *_a,**_k:[])
        self.assertEqual(out["profile"]["purchase"]["level"],"P3")
        self.assertEqual(out["profile"]["purchase"]["purchase_score"],30)
        self.assertTrue(out["profile"]["purchase"]["has_confirmed_trade_buyer"])
        self.assertTrue(out["profile"]["purchase_verified"])
        self.assertFalse(out["profile"]["needs_purchase_evidence"])
        self.assertGreater(out["v3_score"]["purchase_score"],15)
        self.assertGreater(out["v3_score"]["total_score"],68)
        self.assertEqual(out["v3_score"]["grade"],"A")

    def test_search_snippet_is_p0_only(self):
        weak=lambda *_a,**_k:[{
            "url":"https://volza.com/company/bluestar","title":"Bluestar import data",
            "description":"Bluestar importer and buyer profile","provider":"test",
        }]
        out=H.research_candidate(self.conn,"PRO-BLUE",researcher=lambda *_a,**_k:{"pages":[],"errors":[]},searcher=weak)
        self.assertEqual(out["profile"]["purchase"]["level"],"P0")
        self.assertEqual(out["profile"]["purchase"]["purchase_score"],0)
        self.assertTrue(out["profile"]["purchase"]["search_snippets_are_weak_only"])
        self.assertLessEqual(out["v3_score"]["total_score"],49)

    def test_generic_plastics_site_cannot_become_b(self):
        generic=lambda *_a,**_k:{
            "pages":[{
                "url":"https://bluestar.example/about",
                "page_type":"about",
                "text":"We are a plastics and chemicals company serving industrial customers.",
                "links":[],
            }],
            "errors":[],
        }
        out=H.research_candidate(self.conn,"PRO-BLUE",researcher=generic,searcher=lambda *_a,**_k:[])
        self.assertEqual(out["profile"]["purchase"]["level"],"P0")
        self.assertEqual(out["profile"]["candidate_products"],[])
        self.assertLess(out["v3_score"]["total_score"],50)
        self.assertEqual(out["v3_score"]["grade"],"D")

    def test_trade_only_refresh_preserves_application_and_v2(self):
        H.research_candidate(
            self.conn,"PRO-BLUE",researcher=self.researcher,
            searcher=lambda *_a,**_k:[]
        )
        app_before=self.conn.execute(
            """SELECT id,metadata_json FROM prospect_evidence
               WHERE candidate_id='PRO-BLUE' AND provenance='hq03:application:v1'"""
        ).fetchone()
        candidate_before=dict(self.conn.execute(
            "SELECT discovery_status,total_score,crm_customer_id FROM prospect_candidates WHERE id='PRO-BLUE'"
        ).fetchone())
        product_matches_before=self.conn.execute(
            "SELECT COUNT(*) FROM prospect_product_matches WHERE candidate_id='PRO-BLUE'"
        ).fetchone()[0]
        self.conn.execute(
            """INSERT INTO prospect_evidence(
               id,candidate_id,evidence_type,source_url,raw_text,confidence,metadata_json,
               provenance,observed_at,created_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (
                "PEV-TRADE-ONLY","PRO-BLUE","manual_trade_public",
                "https://trade.example/uv531","Bluestar imports UV-531 from Qingdao",.95,
                json.dumps({
                    "relation":"buyer_importer","product_description":"UV-531",
                    "shipment_date":str(__import__("datetime").date.today()),
                    "source_country":"China","access_basis":"public_original","access_authorized":True,"record_ref":"SYN-2",
                    "buyer_name":"Bluestar","buyer_domain":"bluestar.example","direction":"import","loading_port":"Qingdao",
                }),
                "manual:web",db.now_str(),db.now_str(),
            ),
        )
        self.conn.commit()
        out=H.research_trade_only(self.conn,"PRO-BLUE",searcher=lambda *_a,**_k:[])
        app_after=self.conn.execute(
            """SELECT id,metadata_json FROM prospect_evidence
               WHERE candidate_id='PRO-BLUE' AND provenance='hq03:application:v1'"""
        ).fetchone()
        candidate_after=dict(self.conn.execute(
            "SELECT discovery_status,total_score,crm_customer_id FROM prospect_candidates WHERE id='PRO-BLUE'"
        ).fetchone())
        self.assertEqual(app_before["id"],app_after["id"])
        self.assertEqual(app_before["metadata_json"],app_after["metadata_json"])
        self.assertEqual(out["profile"]["purchase"]["level"],"P3")
        self.assertTrue(out["profile"]["purchase_verified"])
        self.assertEqual(candidate_before,candidate_after)
        self.assertEqual(
            product_matches_before,
            self.conn.execute("SELECT COUNT(*) FROM prospect_product_matches WHERE candidate_id='PRO-BLUE'").fetchone()[0],
        )
        self.assertTrue(out["safety"]["v2_unchanged"])
        self.assertTrue(out["safety"]["status_unchanged"])
        self.assertTrue(out["safety"]["promotion_unchanged"])

    def test_research_is_idempotent_for_generated_signals(self):
        for _ in range(2):
            H.research_candidate(self.conn,"PRO-BLUE",researcher=self.researcher,searcher=lambda *_a,**_k:[])
        rows=self.conn.execute(
            """SELECT evidence_type,COUNT(*) n FROM prospect_evidence
               WHERE candidate_id='PRO-BLUE' AND provenance LIKE 'hq03:%'
               GROUP BY evidence_type"""
        ).fetchall()
        self.assertEqual({r["evidence_type"]:r["n"] for r in rows},{"application_signal":1,"purchase_signal":1})
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM prospect_quality_scores WHERE candidate_id='PRO-BLUE'"
        ).fetchone()[0],1)


if __name__=="__main__":
    unittest.main()
