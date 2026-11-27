"""AQ-04 buyer-role and additive evidence shadow regression on private SQLite clone."""
from __future__ import annotations
import json
import sqlite3
import unittest
from pathlib import Path
from unittest.mock import patch
from fastapi import HTTPException

import aq04_buyer_product_strategy as AQ
import prospect_promotion_service as PPS
import router_discovery as RD

ROOT=Path(__file__).resolve().parent.parent
SNAPSHOT=ROOT/"backups/aq04_20261023_080103/lanjing_before.db"


class AQ04BuyerProductTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(SNAPSHOT.is_file())
        src=sqlite3.connect("file:"+str(SNAPSHOT)+"?mode=ro",uri=True)
        self.db=sqlite3.connect(":memory:")
        self.db.row_factory=sqlite3.Row
        src.backup(self.db)
        src.close()

    def tearDown(self):
        self.db.close()

    def _counts(self):
        return {t:self.db.execute("SELECT COUNT(*) FROM "+t).fetchone()[0] for t in
                ("customers","contacts","tasks","email_outbox","whatsapp_outbox",
                 "prospect_product_matches","prospect_category_fit_shadow")}

    def test_ten_company_cohort_and_development_decisions(self):
        out=AQ.cohort(self.db)
        self.assertEqual(out["cohort_size"],10)
        self.assertEqual(out["human_preparation_count"],3)
        self.assertEqual(out["blocked_count"],7)
        ready={x["candidate_id"] for x in out["items"] if x["ready_for_human_development_preparation"]}
        self.assertEqual(ready,{"PRO-0008","PRO-0020","PRO-0026"})
        for x in out["items"]:
            self.assertFalse(x["outbound_authorized"])
            self.assertFalse(x["auto_promote"])
            self.assertTrue(x["shadow_only"])
            self.assertFalse(x["exact_sku_purchase_proven"])
            self.assertEqual(x["sku_product_matches_added"],0)
            self.assertTrue(all(not z["sku_recommendation_allowed"] and not z["purchase_proven"]
                                for z in x["category_topics"]))

    def test_masterbatch_and_distributor_roles_are_not_conflated(self):
        th=AQ.evaluate(self.db,"PRO-0008")
        de=AQ.evaluate(self.db,"PRO-0026")
        self.assertEqual(th["company_type_recorded"],"distributor")
        self.assertEqual(th["business_role"],"masterbatch_producer")
        self.assertEqual(de["business_role"],"additive_distributor")
        self.assertEqual(de["strategy"],"complementary_portfolio")
        self.assertEqual(AQ.evaluate(self.db,"PRO-0034")["business_role"],"additive_supplier_peer")
        self.assertFalse(AQ.evaluate(self.db,"PRO-0034")["ready_for_human_development_preparation"])

    def test_uv_stabilization_does_not_invent_absorber_or_hals(self):
        x=AQ.evaluate(self.db,"PRO-0020")
        topics={v["application"]:v for v in x["category_topics"]}
        self.assertIn("UV Stabilization",topics)
        self.assertNotIn("UV Absorber",topics)
        self.assertNotIn("HALS",topics)
        self.assertEqual(topics["UV Stabilization"]["technical_screening_examples"],[])
        self.assertTrue(any("HALS" in r for r in topics["UV Stabilization"]["risk_notes"]))
        self.assertEqual(topics["Antioxidant"]["technical_screening_examples"],["AO-1010","AO-168","AO-1076"])
        self.assertFalse(topics["Antioxidant"]["sku_recommendation_allowed"])

    def test_lszh_ath_mdh_and_incumbent_fr_block_false_sku_suggestion(self):
        p=AQ.evaluate(self.db,"PRO-0020")
        fr=next(x for x in p["category_topics"] if x["application"]=="Flame Retardant")
        self.assertEqual(fr["technical_screening_examples"],[])
        self.assertTrue(any("BDP" in x and "DBDPE" in x for x in fr["risk_notes"]))
        de=AQ.evaluate(self.db,"PRO-0026")
        fr2=next(x for x in de["category_topics"] if x["application"]=="Flame Retardant")
        self.assertTrue(any("Presafer" in x for x in fr2["risk_notes"]))

    def test_no_product_evidence_no_sku_fabrication(self):
        for cid in ["PRO-0010","PRO-0032","PRO-0036"]:
            result=AQ.evaluate(self.db,cid)
            self.assertEqual(result["category_topics"],[])
            self.assertFalse(result["ready_for_human_development_preparation"])

    def test_rejected_and_unverified_hold_even_with_official_email(self):
        for cid in ("PRO-0036","PRO-0017","PRO-0034","PRO-0011"):
            out=AQ.evaluate(self.db,cid)
            self.assertFalse(out["ready_for_human_development_preparation"])
        self.assertEqual(AQ.evaluate(self.db,"PRO-0036")["next_action"],"not_target_or_terminal")
        self.assertFalse(AQ.evaluate(self.db,"PRO-0002")["official_contact_summary"]["source_verified"])

    def test_domain_drift_blocks_recommendation(self):
        self.db.execute("UPDATE prospect_candidates SET domain='spoofed.example' WHERE id='PRO-0020'")
        x=AQ.evaluate(self.db,"PRO-0020")
        self.assertFalse(x["ready_for_human_development_preparation"])
        self.assertEqual(x["category_topics"],[])
        self.assertIn("官网域名与冻结身份不一致",x["unresolved_gaps"])

    def test_read_only_no_side_effects_and_legacy_guard_unchanged(self):
        before=self._counts()
        guards={i:PPS.promotion_guard(self.db,i)["can_promote"] for i in ("PRO-0008","PRO-0020","PRO-0026")}
        self.db.execute("PRAGMA query_only=ON")
        x=AQ.cohort(self.db)
        for item in x["items"]:
            AQ.evaluate(self.db,item["candidate_id"])
        self.assertEqual(before,self._counts())
        self.db.execute("PRAGMA query_only=OFF")
        self.assertEqual(guards,{i:PPS.promotion_guard(self.db,i)["can_promote"] for i in guards})
        self.assertTrue(all(not v for v in guards.values()))

    def test_official_purchase_evidence_is_not_exact_sku_purchase(self):
        x=AQ.evaluate(self.db,"PRO-0008")
        self.assertFalse(x["exact_sku_purchase_proven"])
        self.assertEqual(x["product_purchase_proof"],"no_independent_trade_purchase_proof")

    def test_api_route_outputs_only_shadows(self):
        def fresh_connection():
            fresh=sqlite3.connect(":memory:")
            fresh.row_factory=sqlite3.Row
            self.db.backup(fresh)
            return fresh
        with patch.object(RD,"get_conn",side_effect=fresh_connection):
            out=RD.get_aq04_buyer_product_audit()
            self.assertEqual(out["cohort_size"],10)
            single=RD.get_aq04_buyer_product_fit("PRO-0020")
            self.assertEqual(single["business_role"],"masterbatch_producer")
            self.assertTrue(single["shadow_only"])
            with self.assertRaises(HTTPException):
                RD.get_aq04_buyer_product_fit("PRO-NONEXISTENT")


if __name__=="__main__":
    unittest.main()
