"""AQ-02C human category lane: fixed real-cohort backup, isolated test DB only."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import prospect_category_promotion_service as CPS
import prospect_promotion_service as PPS

PROJECT = Path(__file__).resolve().parent.parent
BASELINE = PROJECT / "backups/aq02c_20261023_063121/lanjing_before.db"
PROSPECT_IDS = {"PRO-0002","PRO-0008","PRO-0010","PRO-0011","PRO-0017",
                "PRO-0020","PRO-0026","PRO-0032","PRO-0034","PRO-0036"}
APPROVED = {"PRO-0008","PRO-0020","PRO-0026"}
NOTE = "经人工核对真实官网与助剂类别应用，确认仅建立潜客档案，不声明其采购具体牌号。"


class CategoryPromotionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="aq02c-category-test-")
        self.dest = Path(self.tmp.name)/"isolated.db"
        src = sqlite3.connect("file:"+str(BASELINE)+"?mode=ro",uri=True)
        dst = sqlite3.connect(str(self.dest))
        src.backup(dst)
        src.close()
        self.conn = dst
        self.conn.row_factory = sqlite3.Row
        self.patch_scope = mock.patch.object(CPS.CRS,"active_company", return_value="LANJING")
        self.patch_scope.start()

    def tearDown(self):
        self.patch_scope.stop()
        self.conn.close()
        self.tmp.cleanup()

    def get(self, cid="PRO-0008"):
        return PPS.category_promotion_preflight(self.conn,cid)

    def promote(self,cid="PRO-0008",**overrides):
        opts=dict(actor="human_category_review",
                  category_review_hash=self.get(cid)["review_hash"],
                  category_confirmation=CPS.REQUIRED_CONFIRMATION,
                  category_note=NOTE)
        opts.update(overrides)
        return PPS.promote_candidate(self.conn,cid,**opts)

    def table_counts(self):
        return {t:self.conn.execute("SELECT COUNT(*) FROM "+t).fetchone()[0]
                for t in ("customers","contacts","tasks","email_outbox","whatsapp_outbox")}

    def test_exact_ten_cohort_includes_three_eligible_and_seven_blocked(self):
        rows=[dict(r) for r in self.conn.execute(
            "SELECT candidate_id,verdict FROM prospect_category_fit_shadow")]
        self.assertEqual({r["candidate_id"] for r in rows},PROSPECT_IDS)
        allowed={r["candidate_id"] for r in rows if self.get(r["candidate_id"])["eligible"]}
        self.assertEqual(allowed, APPROVED)

    def test_three_promotions_create_only_customer_and_official_email_contact(self):
        before=self.table_counts()
        for cid in sorted(APPROVED):
            p=self.get(cid)
            self.assertTrue(p["eligible"])
            self.assertTrue(p["review_hash"])
            result=self.promote(cid)
            self.conn.commit()
            self.assertTrue(result["category_promotion"])
            self.assertFalse(result["outbound_authorized"])
            self.assertFalse(result["guard"]["can_promote"])  # Legacy guard deliberately blocks SKU-less candidates
            # Duplicate category confirmation must fail closed, never create another customer.
            with self.assertRaises(PPS.PromotionError):
                self.promote(cid)
            contacts=[dict(c) for c in self.conn.execute(
                "SELECT email,whatsapp FROM contacts WHERE customer_id=?", (result["customer_id"],))]
            self.assertEqual(len(contacts),1)
            self.assertIsNone(contacts[0]["whatsapp"])
            self.assertTrue(contacts[0]["email"].endswith("@"+(
                "thmasterplast.com" if cid=="PRO-0008"
                else "polymerasia.com" if cid=="PRO-0020" else "monchy.com"
            )))
            if cid == "PRO-0026":
                official=self.conn.execute(
                    "SELECT name FROM customers WHERE id=?", (result["customer_id"],)
                ).fetchone()["name"]
                self.assertEqual(official,"De Monchy International B.V.")
            summary=self.conn.execute("SELECT notes FROM customers WHERE id=?",
                                     (result["customer_id"],)).fetchone()["notes"]
            self.assertIn("具体 SKU 采购未证实",summary)
        after=self.table_counts()
        self.assertEqual(after["customers"]-before["customers"],3)
        self.assertEqual(after["contacts"]-before["contacts"],3)
        for k in ("tasks","email_outbox","whatsapp_outbox"):
            self.assertEqual(before[k],after[k])

    def test_canonical_company_name_duplicate_blocks_promotion(self):
        from importers import common as C
        self.conn.execute(
            """INSERT INTO customers(id,name,norm_name,domain,created_at,updated_at)
               VALUES(?,?,?,?,?,?)""",
            ("CUS-AQ02C-DUP", "De Monchy International B.V.",
             C.norm_name("De Monchy International B.V."),
             "other-company.example", "2026-10-23 06:00:00", "2026-10-23 06:00:00"),
        )
        result=self.get("PRO-0026")
        self.assertFalse(result["eligible"])
        self.assertTrue(any("主体在 CRM 已存在" in x for x in result["reasons"]))
        with self.assertRaises(PPS.PromotionError):
            self.promote("PRO-0026")


    def test_template_email_removed_from_thmasterplast(self):
        p=self.get()
        self.assertEqual(len(p["eligible_contact_ids"]),1)
        self.assertEqual(len(p["excluded_accepted_contact_ids"]),1)
        self.assertFalse(p["outbound_authorized"])

    def test_automated_actor_and_generic_override_cannot_use_category_lane(self):
        for actor in ("agent","daily_acquisition","worker","web"):
            with self.subTest(actor=actor),self.assertRaises(PPS.PromotionError):
                self.promote(actor=actor)
        with self.assertRaises(PPS.PromotionError):
            self.promote(override=True,override_reason="人工强制入库")
        self.assertEqual(self.table_counts()["email_outbox"],26)

    def test_explicit_confirmation_note_and_hash_all_required(self):
        for overrides in (
            {"category_confirmation":""},
            {"category_confirmation":"我同意"},
            {"category_note":"简短理由"},
            {"category_review_hash":"stale-hash"},
        ):
            with self.subTest(overrides=overrides),self.assertRaises(PPS.PromotionError):
                self.promote(**overrides)
        self.assertEqual(self.table_counts()["customers"],286)

    def test_ordinary_promotion_still_requires_a_true_product_match(self):
        with self.assertRaises(PPS.PromotionError):
            PPS.promote_candidate(self.conn,"PRO-0008",actor="web")
        self.assertEqual(self.table_counts()["customers"],286)

    def test_other_hold_reason_not_bypassed(self):
        self.conn.execute(
            "UPDATE prospect_candidates SET hold_reason=?,contact_research_outcome=? WHERE id='PRO-0008'",
            ("已明确拒绝接洽，禁止自动恢复","needs_manual_review"))
        p=self.get()
        self.assertFalse(p["eligible"])
        with self.assertRaises(PPS.PromotionError):
            self.promote()
        self.assertEqual(self.table_counts()["customers"],286)

    def test_rejected_candidate_never_promoted(self):
        self.conn.execute(
            "UPDATE prospect_candidates SET discovery_status='rejected' WHERE id='PRO-0008'")
        self.assertFalse(self.get()["eligible"])
        with self.assertRaises(PPS.PromotionError):
            self.promote()

    def test_no_official_domain_email_no_promotion(self):
        self.conn.execute(
            "UPDATE prospect_contacts SET email='template@wedesignthemes.com' WHERE candidate_id='PRO-0008'")
        p=self.get()
        self.assertFalse(p["eligible"])
        self.assertIn("缺少独立 accepted 且域名一致的官网邮箱转介/业务联系人",p["reasons"])
        with self.assertRaises(PPS.PromotionError):
            self.promote()

    def test_changed_buyer_role_or_country_blocks(self):
        self.conn.execute(
            "UPDATE prospect_candidates SET buyer_fit='supplier_peer' WHERE id='PRO-0008'")
        self.assertFalse(self.get()["eligible"])
        self.conn.execute(
            "UPDATE prospect_candidates SET buyer_fit='distributor_buyer',country_validation_status='mismatch' WHERE id='PRO-0008'")
        self.assertFalse(self.get()["eligible"])

    def test_changed_score_or_unsupported_cohort_not_allowed(self):
        self.conn.execute(
            "UPDATE prospect_quality_scores SET grade='C' WHERE candidate_id='PRO-0008'")
        self.assertFalse(self.get()["eligible"])

    def test_existing_outbox_and_other_candidate_counts_unchanged_after_reject(self):
        before=self.table_counts()
        with self.assertRaises(PPS.PromotionError):
            self.promote("PRO-0036")
        self.assertEqual(self.table_counts(),before)

    def test_no_luoke_active_scope(self):
        with mock.patch.object(CPS.CRS,"active_company",return_value="LUOKE"):
            self.assertFalse(self.get()["eligible"])
            with self.assertRaises(PPS.PromotionError):
                self.promote()


if __name__ == "__main__":
    unittest.main()
