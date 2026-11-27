"""AQ-02C fixed-cohort safety acceptance on a private SQLite in-memory copy."""
import sqlite3
import unittest
from pathlib import Path
from unittest import mock

import prospect_promotion_service as PPS
import prospect_category_promotion_service as CPS

BACKUP = (Path(__file__).resolve().parent.parent /
          "backups/aq02c_20261023_063121/lanjing_before.db")
TEN = ("PRO-0002","PRO-0008","PRO-0010","PRO-0011","PRO-0017",
       "PRO-0020","PRO-0026","PRO-0032","PRO-0034","PRO-0036")
APPROVED = {"PRO-0008","PRO-0020","PRO-0026"}


class AQ02CCategoryPromotionTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(BACKUP.is_file(), "AQ-02C immutable baseline missing")
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        src = sqlite3.connect(str(BACKUP))
        src.backup(self.conn)
        src.close()
        self.patch = mock.patch.object(CPS.CRS, "active_company", return_value="LANJING")
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.conn.close()

    def counts(self):
        return {t:self.conn.execute("SELECT COUNT(*) FROM "+t).fetchone()[0]
                for t in ("customers","contacts","tasks","email_outbox","whatsapp_outbox")}

    def approve(self, candidate="PRO-0008", **overrides):
        gate = PPS.category_promotion_preflight(self.conn, candidate)
        data = dict(
            actor="human_category_review",
            category_review_hash=gate["review_hash"],
            category_confirmation=CPS.REQUIRED_CONFIRMATION,
            category_note="经官网与国家主体核验，产品类别适配合理，但没有实际 SKU 采购证据",
        )
        data.update(overrides)
        return PPS.promote_candidate(self.conn, candidate, **data)

    def test_ten_fixed_review_cases_only_three_eligible(self):
        verdicts = {}
        for cid in TEN:
            p = PPS.category_promotion_preflight(self.conn, cid)
            verdicts[cid] = p["eligible"]
            self.assertFalse(p["automatic_promotion"])
            self.assertFalse(p["outbound_authorized"])
        self.assertEqual({cid for cid, yes in verdicts.items() if yes}, APPROVED)
        self.assertNotIn("PCO-15a6e8529805", PPS.category_promotion_preflight(
            self.conn,"PRO-0008")["eligible_contact_ids"])

    def test_other_seven_remain_blocked_even_with_human_confirmation(self):
        before = self.counts()
        for cid in TEN:
            if cid in APPROVED: continue
            with self.assertRaises(PPS.PromotionError):
                self.approve(cid)
        self.assertEqual(self.counts(), before)

    def test_human_category_promotion_isolated_from_outbound_and_fake_skus(self):
        before = self.counts()
        result = self.approve("PRO-0008")
        self.assertTrue(result["category_promotion"])
        self.assertFalse(result["outbound_authorized"])
        self.assertTrue(result["created"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],before["email_outbox"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0],before["whatsapp_outbox"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0],before["tasks"])
        customer = self.conn.execute("SELECT notes FROM customers WHERE id=?",(result["customer_id"],)).fetchone()
        self.assertIn("具体 SKU 采购未证实",customer["notes"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM prospect_product_matches WHERE candidate_id='PRO-0008'").fetchone()[0],0)
        contacts = [dict(x) for x in self.conn.execute(
            "SELECT email,whatsapp FROM contacts WHERE customer_id=?",(result["customer_id"],))]
        self.assertEqual([c["email"] for c in contacts],["sales@thmasterplast.com"])
        self.assertTrue(all(c["whatsapp"] is None for c in contacts))
        with self.assertRaises(PPS.PromotionError):
            # A review token cannot turn the legacy actor into a category human.
            self.approve("PRO-0020",actor="agent")

    def test_wrong_hash_stale_note_or_actor_cannot_promote(self):
        before = self.counts()
        changes = [
            {"category_review_hash":"incorrect"},
            {"category_confirmation":""},
            {"category_note":"too short"},
            {"actor":"daily_acquisition"},
            {"actor":"web"},
            {"override":True},
            {"confirm_mixed":True},
        ]
        for kw in changes:
            with self.subTest(kw=kw), self.assertRaises(PPS.PromotionError):
                self.approve("PRO-0026",**kw)
        self.assertEqual(before,self.counts())

    def test_human_manual_hold_and_identity_drift_fail_closed(self):
        cid = "PRO-0020"
        self.conn.execute(
            "UPDATE prospect_candidates SET hold_reason='manual_hold',contact_research_outcome='manual_hold' WHERE id=?",
            (cid,),
        )
        self.assertFalse(PPS.category_promotion_preflight(self.conn,cid)["eligible"])
        with self.assertRaises(PPS.PromotionError):
            self.approve(cid)
        self.conn.execute(
            "UPDATE prospect_candidates SET discovery_status='qualified',country_validation_status='mismatch' WHERE id=?",
            (cid,),
        )
        self.assertFalse(PPS.category_promotion_preflight(self.conn,cid)["eligible"])

    def test_legacy_automatic_promotion_is_not_unblocked(self):
        before = self.counts()
        with self.assertRaises(PPS.PromotionError):
            PPS.promote_candidate(self.conn,"PRO-0008",actor="agent")
        self.assertEqual(before,self.counts())

    def test_duplicate_customer_blocks_category_promotion(self):
        cid="PRO-0026"
        self.conn.execute(
            """INSERT INTO customers(id,name,norm_name,domain,created_at,updated_at)
               VALUES('CUS-AQ02C-DUP','Duplicate','duplicate','monchy.com','2026-10-23','2026-10-23')"""
        )
        self.assertFalse(PPS.category_promotion_preflight(self.conn,cid)["eligible"])
        with self.assertRaises(PPS.PromotionError):
            self.approve(cid)


class AQ02CCategoryRouterTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.dir = tempfile.TemporaryDirectory(prefix="aq02c-router-")
        self.path = str(Path(self.dir.name) / "sandbox.db")
        src = sqlite3.connect(str(BACKUP))
        dst = sqlite3.connect(self.path)
        src.backup(dst)
        src.close()
        dst.close()
        self.scope = mock.patch.object(CPS.CRS, "active_company", return_value="LANJING")
        self.scope.start()
        import router_discovery as RD
        self.router = RD
        def conn():
            c = sqlite3.connect(self.path)
            c.row_factory = sqlite3.Row
            return c
        self.get_conn_patch = mock.patch.object(RD, "get_conn", side_effect=conn)
        self.get_conn_patch.start()

    def tearDown(self):
        self.get_conn_patch.stop()
        self.scope.stop()
        self.dir.cleanup()

    def test_http_handler_requires_explicit_confirmation(self):
        from fastapi import HTTPException
        with self.assertRaises(HTTPException) as err:
            self.router.promote_category("PRO-0008", self.router.CategoryPromoteIn(
                review_hash="stale", confirmation="bad", review_note="本次通过人工验证了主体与官网信息"))
        self.assertEqual(err.exception.status_code,409)
        gate = self.router.category_promotion_preflight("PRO-0008")
        self.assertTrue(gate["eligible"])
        self.assertTrue(gate["review_hash"])
        with self.assertRaises(HTTPException):
            self.router.promote_category("PRO-0017",self.router.CategoryPromoteIn(
                review_hash=gate["review_hash"],confirmation=CPS.REQUIRED_CONFIRMATION,
                review_note="主体及采购角色尚未证实，不可以被人工强行晋升"))
        conn=sqlite3.connect(self.path)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM prospect_candidates WHERE discovery_status='promoted_to_crm'").fetchone()[0],0)
        conn.close()

    def test_http_handler_promotes_only_after_valid_human_payload(self):
        gate=self.router.category_promotion_preflight("PRO-0026")
        self.assertTrue(gate["eligible"])
        before=sqlite3.connect(self.path)
        b=[before.execute("SELECT COUNT(*) FROM "+t).fetchone()[0] for t in ("email_outbox","whatsapp_outbox","tasks")]
        before.close()
        result=self.router.promote_category("PRO-0026",self.router.CategoryPromoteIn(
            review_hash=gate["review_hash"],confirmation=CPS.REQUIRED_CONFIRMATION,
            review_note="De Monchy 官方产品类别和邮箱核验完毕，仅做供应商渠道机会准备"))
        self.assertTrue(result["category_promotion"])
        db=sqlite3.connect(self.path)
        self.assertEqual(db.execute("SELECT name FROM customers WHERE id=?",(result["customer_id"],)).fetchone()[0],
                         "De Monchy International B.V.")
        a=[db.execute("SELECT COUNT(*) FROM "+t).fetchone()[0] for t in ("email_outbox","whatsapp_outbox","tasks")]
        self.assertEqual(a,b)
        db.close()


if __name__ == "__main__":
    unittest.main()
