"""Single-click customer pool additions on an independent Lanjing QA snapshot.

Tests never access the production database or send emails/WhatsApp.
"""
from __future__ import annotations
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from fastapi import HTTPException

import db
import router_discovery as ROUTER
import prospect_category_promotion_service as CPS
import aq04b_feedback_calibration as FB

BASE = Path(__file__).resolve().parents[1]/"backups/aq02c_one_click_pool_20261023_093810/lanjing_before.db"
THREE=("PRO-0008","PRO-0020","PRO-0026")
BLOCKED=("PRO-0002","PRO-0010","PRO-0011","PRO-0017",
         "PRO-0032","PRO-0034","PRO-0036")


class PoolOneClickTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="oneclick-pool-")
        self.path=Path(self.tmp.name)/"lanjing_qa.db"
        source=sqlite3.connect("file:"+str(BASE)+"?mode=ro",uri=True)
        dest=sqlite3.connect(str(self.path))
        source.backup(dest);dest.close();source.close()
        self.patches=[
            patch.object(ROUTER,"get_conn",side_effect=lambda:db.get_conn(str(self.path))),
            patch.object(CPS.CRS,"active_company",return_value="LANJING"),
        ]
        for item in self.patches:item.start()

    def tearDown(self):
        for item in reversed(self.patches):item.stop()
        self.tmp.cleanup()

    def _connect(self):
        c=sqlite3.connect(self.path);c.row_factory=sqlite3.Row;return c

    def _counts(self):
        c=self._connect()
        x={t:c.execute("SELECT COUNT(*) FROM "+t).fetchone()[0] for t in
           ("customers","contacts","tasks","email_outbox","whatsapp_outbox",
            "prospect_product_matches","aq04c_review_proposals","aq04b_feedback_reviews")}
        c.close()
        return x

    def test_each_pilot_one_click_creates_crm_without_outbound(self):
        before=self._counts()
        for cid in THREE:
            with self.subTest(cid=cid):
                result=ROUTER.add_to_customer_pool(cid)
                self.assertTrue(result["created"])
                self.assertFalse(result["outbound_authorized"])
                self.assertTrue(result["category_promotion"])
                c=self._connect()
                cust=c.execute("SELECT source_primary,source_ref,notes FROM customers WHERE id=?",
                               (result["customer_id"],)).fetchone()
                self.assertEqual(cust["source_primary"],"Prospect Discovery")
                self.assertEqual(cust["source_ref"],cid)
                self.assertIn("具体 SKU 采购未证实",cust["notes"])
                self.assertEqual(c.execute("SELECT COUNT(*) FROM prospect_product_matches WHERE candidate_id=?",(cid,)).fetchone()[0],0)
                audit=c.execute(
                    """SELECT reason FROM change_log WHERE entity='prospect_candidates' AND entity_id=?
                       AND field='discovery_status' AND actor='human_category_review'
                       ORDER BY id DESC LIMIT 1""",(cid,)).fetchone()
                self.assertIn("AQ-02C",audit[0])
                self.assertIn("用户点击",audit[0])
                c.close()
        after=self._counts()
        self.assertEqual(after["customers"]-before["customers"],3)
        self.assertEqual(after["contacts"]-before["contacts"],3)
        for t in ("tasks","email_outbox","whatsapp_outbox",
                  "prospect_product_matches","aq04c_review_proposals","aq04b_feedback_reviews"):
            self.assertEqual(after[t],before[t],t)

    def test_repeat_request_returns_same_customer_without_duplicates(self):
        a=ROUTER.add_to_customer_pool("PRO-0008")
        before=self._counts()
        b=ROUTER.add_to_customer_pool("PRO-0008")
        self.assertFalse(b["created"])
        self.assertTrue(b["already_in_pool"])
        self.assertEqual(b["customer_id"],a["customer_id"])
        self.assertEqual(self._counts(),before)

    def test_seven_non_qualified_remain_blocked(self):
        before=self._counts()
        for cid in BLOCKED:
            with self.subTest(cid=cid):
                with self.assertRaises(HTTPException) as err:
                    ROUTER.add_to_customer_pool(cid)
                self.assertEqual(err.exception.status_code,409)
        self.assertEqual(self._counts(),before)

    def test_deleted_candidate_404_not_added(self):
        before=self._counts()
        with self.assertRaises(HTTPException) as err:
            ROUTER.add_to_customer_pool("PRO-NOT-EXIST")
        self.assertEqual(err.exception.status_code,404)
        self.assertEqual(self._counts(),before)

    def test_duplicate_customer_identity_blocks_add(self):
        conn=self._connect()
        conn.execute("INSERT INTO customers(id,name,source_primary,source_ref,domain) VALUES(?,?,?,?,?)",
                     ("CUS-COLLISION","TH MasterPlast Company Limited","Manual","elsewhere","thmasterplast.com"))
        conn.commit();conn.close()
        before=self._counts()
        with self.assertRaises(HTTPException) as err:
            ROUTER.add_to_customer_pool("PRO-0008")
        self.assertEqual(err.exception.status_code,409)
        self.assertEqual(self._counts(),before)

    def test_other_company_scope_blocks_add(self):
        before=self._counts()
        with patch.object(CPS.CRS,"active_company",return_value="LUOKE"):
            with self.assertRaises(HTTPException) as err:
                ROUTER.add_to_customer_pool("PRO-0008")
            self.assertEqual(err.exception.status_code,409)
        self.assertEqual(self._counts(),before)

    def test_other_company_cannot_read_already_promoted_customer(self):
        ROUTER.add_to_customer_pool("PRO-0008")
        with patch.object(CPS.CRS,"active_company",return_value="LUOKE"):
            with self.assertRaises(HTTPException) as err:
                ROUTER.add_to_customer_pool("PRO-0008")
        self.assertEqual(err.exception.status_code,409)

    def test_rogue_domain_change_blocks_add(self):
        c=self._connect()
        c.execute("UPDATE prospect_candidates SET domain='unauthorised.example' WHERE id='PRO-0020'")
        c.commit();c.close()
        with self.assertRaises(HTTPException) as err:
            ROUTER.add_to_customer_pool("PRO-0020")
        self.assertEqual(err.exception.status_code,409)

    def test_idempotency_cannot_mask_different_previous_promotion(self):
        c=self._connect()
        c.execute("UPDATE prospect_candidates SET discovery_status='promoted_to_crm',crm_customer_id='CUS-0001' WHERE id='PRO-0008'")
        c.commit();c.close()
        with self.assertRaises(HTTPException) as err:
            ROUTER.add_to_customer_pool("PRO-0008")
        self.assertEqual(err.exception.status_code,409)

    def test_normal_promotion_guard_still_restricts_sku_and_automation(self):
        c=self._connect()
        try:
            import prospect_promotion_service as PPS
            for cid in THREE:
                g=PPS.promotion_guard(c,cid)
                self.assertFalse(g["can_promote"])
            self.assertFalse(FB.read_cohort(c)["calibration"]["ready_for_automatic_weight_change"])
        finally:c.close()


if __name__=="__main__":
    unittest.main()
