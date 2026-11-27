"""AQ-02C API contract tests; exercise endpoints against an independent QA copy."""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from fastapi import HTTPException

import db
import router_discovery as R
import prospect_category_promotion_service as CPS

PROJECT=Path(__file__).resolve().parent.parent
BASELINE=PROJECT/"backups/aq02c_20261023_063121/lanjing_before.db"
REVIEW_NOTE="经核实官网类别适用性，此次仅以开发对象建档，不代表任何具体牌号实际采购。"


class CategoryPromotionRouterTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix="aq02c-router-")
        self.dbpath=Path(self.temp.name)/"copy.db"
        src=sqlite3.connect("file:"+str(BASELINE)+"?mode=ro",uri=True)
        dst=sqlite3.connect(str(self.dbpath))
        src.backup(dst);src.close();dst.close()
        self.patches=[
            mock.patch.object(R,"get_conn",side_effect=lambda:db.get_conn(str(self.dbpath))),
            mock.patch.object(CPS.CRS,"active_company",return_value="LANJING")
        ]
        [patch.start() for patch in self.patches]

    def tearDown(self):
        [patch.stop() for patch in reversed(self.patches)]
        self.temp.cleanup()

    def counts(self):
        con=sqlite3.connect(self.dbpath)
        out={t:con.execute("SELECT COUNT(*) FROM "+t).fetchone()[0]
             for t in ("customers","contacts","tasks","email_outbox","whatsapp_outbox")}
        con.close()
        return out

    def test_get_is_readable_and_excludes_template_vendor_contact(self):
        result=R.category_promotion_preflight("PRO-0008")
        self.assertTrue(result["eligible"])
        self.assertEqual(result["version"],CPS.VERSION)
        self.assertEqual(len(result["eligible_contact_ids"]),1)
        self.assertEqual(len(result["excluded_accepted_contact_ids"]),1)
        self.assertFalse(result["outbound_authorized"])

    def test_post_human_approved_creates_only_customer(self):
        before=self.counts()
        g=R.category_promotion_preflight("PRO-0008")
        body=R.CategoryPromoteIn(review_hash=g["review_hash"],
            confirmation=g["acknowledgement"],review_note=REVIEW_NOTE)
        result=R.promote_category("PRO-0008",body)
        self.assertTrue(result["created"])
        self.assertTrue(result["category_promotion"])
        after=self.counts()
        self.assertEqual(after["customers"]-before["customers"],1)
        self.assertEqual(after["contacts"]-before["contacts"],1)
        for name in ("tasks","email_outbox","whatsapp_outbox"):
            self.assertEqual(before[name],after[name])
        with self.assertRaises(HTTPException) as error:
            R.promote_category("PRO-0008",body)
        self.assertEqual(error.exception.status_code,409)
        self.assertEqual(self.counts(),after)

    def test_other_seven_cannot_promote_with_same_confirmation(self):
        for cid in ("PRO-0002","PRO-0010","PRO-0011","PRO-0017",
                    "PRO-0032","PRO-0034","PRO-0036"):
            with self.subTest(cid=cid):
                g=R.category_promotion_preflight(cid)
                self.assertFalse(g["eligible"])
                with self.assertRaises(HTTPException) as e:
                    R.promote_category(cid,R.CategoryPromoteIn(
                        review_hash=g["review_hash"] or "missing",
                        confirmation=CPS.REQUIRED_CONFIRMATION,review_note=REVIEW_NOTE))
                self.assertEqual(e.exception.status_code,409)
        self.assertEqual(self.counts()["customers"],286)

    def test_bad_confirmation_does_not_create(self):
        g=R.category_promotion_preflight("PRO-0020")
        with self.assertRaises(HTTPException) as e:
            R.promote_category("PRO-0020",R.CategoryPromoteIn(
                review_hash=g["review_hash"],confirmation="yes",review_note=REVIEW_NOTE))
        self.assertEqual(e.exception.status_code,409)
        self.assertEqual(self.counts()["customers"],286)


if __name__=="__main__":
    unittest.main()
