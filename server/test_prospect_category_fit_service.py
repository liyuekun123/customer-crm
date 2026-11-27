import json
import sqlite3
import unittest
from pathlib import Path
from unittest import mock
import prospect_category_fit_service as F

ROOT=Path(__file__).resolve().parent.parent
REVIEW=ROOT/"docs/AQ02_B_COHORT_REVIEW_20261023.json"
FROZEN=ROOT/"backups/aq01_wa_decoupling_20261022_212319/aq02_b_grade_baseline.json"


class CategoryFitShadowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reviews=json.loads(REVIEW.read_text())["cohort"]
        cls.frozen=json.loads(FROZEN.read_text())["candidates"]

    def setUp(self):
        self.conn=sqlite3.connect(":memory:")
        self.conn.row_factory=sqlite3.Row
        self.conn.execute("CREATE TABLE prospect_candidates(id TEXT PRIMARY KEY,domain TEXT,website TEXT,crm_customer_id TEXT)")
        for c in self.frozen:
            self.conn.execute(
                "INSERT INTO prospect_candidates(id,domain,website,crm_customer_id) VALUES(?,?,?,NULL)",
                (c["id"],c["domain"],"https://"+c["domain"]+"/"),
            )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def test_fixed_ten_have_three_dispositions_and_no_purchase_evidence(self):
        result=F.persist_cohort(self.conn,self.frozen,self.reviews,"2026-10-23 06:15:00")
        self.assertEqual(len(result),10)
        self.assertEqual([x["verdict"] for x in result].count("can_develop"),3)
        self.assertEqual([x["verdict"] for x in result].count("needs_evidence"),6)
        self.assertEqual([x["verdict"] for x in result].count("not_target"),1)
        self.assertTrue(all(not x["purchase_proof"] and not x["sku_proof"] for x in result))
        self.assertTrue(all(not x["automatic_promotion"] for x in result))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM prospect_category_fit_shadow").fetchone()[0],10)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM prospect_candidates").fetchone()[0],10)

    def test_second_pass_is_idempotent(self):
        F.persist_cohort(self.conn,self.frozen,self.reviews,"2026-10-23 06:15:00")
        first=self.conn.execute("SELECT candidate_id,review_hash,reviewed_at FROM prospect_category_fit_shadow ORDER BY candidate_id").fetchall()
        F.persist_cohort(self.conn,self.frozen,self.reviews,"2026-10-23 06:19:00")
        second=self.conn.execute("SELECT candidate_id,review_hash,reviewed_at FROM prospect_category_fit_shadow ORDER BY candidate_id").fetchall()
        self.assertEqual([tuple(r) for r in first],[tuple(r) for r in second])

    def test_rejects_spoofed_url_and_fabricated_product_category(self):
        row=dict(self.reviews[0]);row["evidence"]=[dict(self.reviews[0]["evidence"][0])]
        row["evidence"][0]["url"]="https://thmasterplast.com.attacker.net/product"
        with self.assertRaises(ValueError):
            F.assess({"id":row["id"],"domain":row["domain"]},row)
        row["evidence"][0]["url"]="https://thmasterplast.com/product/"
        row["evidence"][0]["category"]="HALS"
        with self.assertRaises(ValueError):
            F.assess({"id":row["id"],"domain":row["domain"]},row)

    def test_uv_stabilizer_not_mislabeled_uv_absorber(self):
        r=next(x for x in self.reviews if x["id"]=="PRO-0020")
        out=F.assess({"id":r["id"],"domain":r["domain"]},r)
        self.assertIn("UV Stabilization",out["categories"])
        self.assertNotIn("UV Absorber",out["categories"])
        self.assertNotIn("HALS",out["categories"])
        r=next(x for x in self.reviews if x["id"]=="PRO-0002")
        out=F.assess({"id":r["id"],"domain":r["domain"]},r)
        self.assertIn("UV Absorber",out["categories"])

    def test_not_target_is_advisory_and_cannot_authorize_outbound(self):
        F.persist_cohort(self.conn,self.frozen,self.reviews,"2026-10-23 06:15:00")
        out=F.read_shadow(self.conn,"PRO-0036")
        self.assertEqual(out["verdict"],"not_target")
        self.assertFalse(out["automatically_promotable"])
        self.assertFalse(out["purchase_proof"])
        self.assertTrue(out["advisory_only"])

    def test_missing_shadow_table_has_no_side_effects(self):
        self.assertIsNone(F.read_shadow(self.conn,"PRO-0008"))
        self.assertFalse(self.conn.execute("SELECT 1 FROM sqlite_master WHERE name='prospect_category_fit_shadow'").fetchone())

    def test_fail_closed_for_mismatched_frozen_cohort(self):
        with self.assertRaises(ValueError):
            F.persist_cohort(self.conn,self.frozen[:9],self.reviews,"2026-10-23 06:15:00")
        self.conn.execute("UPDATE prospect_candidates SET domain='mismatch.example' WHERE id='PRO-0008'")
        with self.assertRaises(ValueError):
            F.persist_cohort(self.conn,self.frozen,self.reviews,"2026-10-23 06:15:00")


if __name__=="__main__":
    unittest.main()
