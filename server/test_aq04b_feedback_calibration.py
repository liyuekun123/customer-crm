"""AQ-04B safety acceptance: real feedback only from linked CRM evidence."""
from __future__ import annotations
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from fastapi import HTTPException

import aq04b_feedback_calibration as FB
import router_discovery as RD

ROOT=Path(__file__).resolve().parent.parent
BASE=ROOT/"backups/aq04b_20261023_082535/lanjing_before.db"


class AQ04BFeedbackTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="aq04b-test-")
        self.path=str(Path(self.tmp.name)/"test.db")
        source=sqlite3.connect("file:"+str(BASE)+"?mode=ro",uri=True)
        dest=sqlite3.connect(self.path)
        source.backup(dest)
        source.close()
        dest.row_factory=sqlite3.Row
        FB.ensure_schema(dest)
        dest.commit()
        self.conn=dest
        self.scope=patch.object(FB.CRS,"active_company",return_value="LANJING")
        self.scope.start()

    def tearDown(self):
        self.scope.stop()
        self.conn.close()
        self.tmp.cleanup()

    def counts(self):
        return {t:self.conn.execute("SELECT COUNT(*) FROM "+t).fetchone()[0] for t in
                ("customers","contacts","tasks","email_outbox","whatsapp_outbox",
                 "prospect_product_matches","quotes","prospect_candidates")}

    def manual(self,cid="PRO-0008",**change):
        r=FB.read_one(self.conn,cid)
        data={"category":"Antioxidant","signal":"fit_reviewed",
              "source_kind":"manual_review",
              "note":"官网说明该企业有母粒配方场景，但是否外购原料仍需核验",
              "review_hash":r["aq04_review_hash"],"policy_hash":r["policy_hash"]}
        data.update(change)
        return FB.add_human_feedback(self.conn,cid,**data)

    def _make_linked_customer(self,cid="PRO-0008"):
        customer="CUS-AQ04B-TEST"
        self.conn.execute("INSERT INTO customers(id,name,source_primary,source_ref) VALUES(?,?,?,?)",
                          (customer,"AQ04B isolated test buyer","Prospect Discovery",cid))
        self.conn.execute("UPDATE prospect_candidates SET crm_customer_id=?,discovery_status='promoted_to_crm' WHERE id=?",
                          (customer,cid))
        self.conn.execute("""INSERT INTO change_log(entity,entity_id,field,new_value,actor,changed_at)
                             VALUES('prospect_candidates',?,'crm_customer_id',?,'human_category_review','2026-10-23 09:00:00')""",
                          (cid,customer))
        return customer

    def test_baseline_is_real_zero_feedback_not_negative_signal(self):
        x=FB.read_cohort(self.conn)
        self.assertEqual(x["cohort_size"],3)
        self.assertEqual(x["actual"],
                         {"promoted":0,"sent":0,"replies":0,"quotes_recorded":0,
                          "samples_recorded":0,"human_review_notes":0})
        self.assertEqual(x["calibration"]["state"],"waiting_for_real_customer_feedback")
        self.assertFalse(x["calibration"]["data_sufficient_for_human_review"])
        self.assertFalse(x["calibration"]["ready_for_automatic_weight_change"])
        self.assertTrue(all(i["metrics"]["no_verified_reply_does_not_mean_rejection"] for i in x["items"]))

    def test_manual_record_does_not_count_as_actual_reply(self):
        before=self.counts()
        out=self.manual()
        self.conn.commit()
        self.assertTrue(out["saved"])
        x=FB.read_cohort(self.conn)
        self.assertEqual(x["actual"]["human_review_notes"],1)
        self.assertEqual(x["actual"]["replies"],0)
        self.assertEqual(x["actual"]["promoted"],0)
        self.assertFalse(x["calibration"]["data_sufficient_for_human_review"])
        self.assertEqual(before,self.counts())

    def test_manual_cannot_claim_interest_or_quote_request(self):
        for signal in ("interested","quote_requested","sample_requested","technical_question"):
            with self.subTest(signal=signal),self.assertRaises(ValueError):
                self.manual(signal=signal)
        self.assertEqual(FB.read_cohort(self.conn)["actual"]["human_review_notes"],0)

    def test_reply_annotation_requires_own_verified_inbound(self):
        review=FB.read_one(self.conn,"PRO-0008")
        with self.assertRaises(ValueError):
            self.manual(category="Antioxidant",source_kind="crm_inbound_reply",
                        source_ref="EIN-UNKNOWN",signal="quote_requested")
        customer=self._make_linked_customer()
        self.conn.execute(
            """INSERT INTO email_inbound(id,imap_folder,imap_uid,customer_id,kind,match_status,received_at_bj)
               VALUES('INB-AQ04B-TRUE','INBOX','999',?,'reply','applied','2026-10-23 09:30:00')""",
            (customer,))
        # Mailbox-only or another customer must be rejected.
        self.conn.execute(
            """INSERT INTO email_inbound(id,imap_folder,imap_uid,customer_id,kind,match_status)
               VALUES('INB-AQ04B-MAILBOX','INBOX','998',?,'reply','mailbox_only')""",
            (customer,))
        with self.assertRaises(ValueError):
            self.manual(source_kind="crm_inbound_reply",source_ref="INB-AQ04B-MAILBOX",
                        signal="quote_requested")
        out=self.manual(source_kind="crm_inbound_reply",source_ref="INB-AQ04B-TRUE",
                        signal="quote_requested")
        self.assertEqual(out["source_kind"],"crm_inbound_reply")
        x=FB.read_cohort(self.conn)
        self.assertEqual(x["actual"]["replies"],1)
        self.assertEqual(x["actual"]["quotes_recorded"],0) # a request is NOT an issued quote
        self.assertFalse(x["calibration"]["data_sufficient_for_human_review"])

    def test_stale_review_hash_policy_and_category_rejected(self):
        for overrides in (
            {"review_hash":"stale"},
            {"policy_hash":"stale"},
            {"category":"HALS"},
            {"category":"UV Absorber"},
            {"note":"too short"},
        ):
            with self.subTest(overrides=overrides),self.assertRaises(ValueError):
                self.manual(**overrides)
        self.assertEqual(FB.read_one(self.conn,"PRO-0008")["reviews"],[])

    def test_no_cross_company_or_nonpilot_entries(self):
        with patch.object(FB.CRS,"active_company",return_value="LUOKE"):
            with self.assertRaises(ValueError):
                self.manual()
        with self.assertRaises(ValueError):
            FB.read_one(self.conn,"PRO-0036")
        with self.assertRaises(ValueError):
            FB.read_one(self.conn,"PRO-0002")

    def test_append_only_and_repeat_schema_unchanged(self):
        a=self.manual()
        self.conn.commit()
        FB.ensure_schema(self.conn)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM aq04b_feedback_reviews").fetchone()[0],1)
        with self.assertRaises(sqlite3.DatabaseError):
            self.conn.execute("UPDATE aq04b_feedback_reviews SET signal='not_fit' WHERE id=?",(a["id"],))
        with self.assertRaises(sqlite3.DatabaseError):
            self.conn.execute("DELETE FROM aq04b_feedback_reviews WHERE id=?",(a["id"],))
        self.conn.rollback()

    def test_readonly_does_not_create_tables_or_write(self):
        self.conn.execute("PRAGMA query_only=ON")
        before=self.conn.total_changes
        x=FB.read_cohort(self.conn)
        self.assertEqual(x["cohort_size"],3)
        self.assertEqual(self.conn.total_changes,before)
        self.conn.execute("PRAGMA query_only=OFF")

    def test_router_accepts_human_note_only_and_rejects_forgery(self):
        def openconn():
            c=sqlite3.connect(self.path)
            c.row_factory=sqlite3.Row
            return c
        with patch.object(RD,"get_conn",side_effect=openconn):
            cohort=RD.get_aq04b_feedback_cohort()
            self.assertEqual(cohort["cohort_size"],3)
            one=RD.get_aq04b_feedback("PRO-0008")
            body=RD.AQ04BFeedbackIn(
                category="Antioxidant",signal="fit_reviewed",source_kind="manual_review",
                note="技术审核注意母粒不等于外采抗氧剂，后续询问采购负责人",
                review_hash=one["aq04_review_hash"],policy_hash=one["policy_hash"])
            result=RD.save_aq04b_feedback("PRO-0008",body)
            self.assertTrue(result["saved"])
            self.assertEqual(RD.get_aq04b_feedback_cohort()["actual"]["human_review_notes"],1)
            with self.assertRaises(HTTPException) as exc:
                RD.save_aq04b_feedback("PRO-0008",body.model_copy(update={"signal":"quote_requested"}))
            self.assertEqual(exc.exception.status_code,409)


if __name__=="__main__":
    unittest.main()
