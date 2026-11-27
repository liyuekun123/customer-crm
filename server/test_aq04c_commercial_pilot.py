"""AQ-04C isolated first-touch preparation and post-promotion preflight."""
from __future__ import annotations
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import aq04c_commercial_pilot as C
import prospect_promotion_service as PPS
import prospect_category_promotion_service as PC
import router_discovery as RD

ROOT=Path(__file__).resolve().parent.parent
BASE=ROOT/"backups/aq04c_20261023_084203/lanjing_before.db"


class AQ04CCommercialPilotTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix="aq04c_tests_")
        self.dbfile=str(Path(self.temp.name)/"lanjing_qa.db")
        src=sqlite3.connect("file:"+str(BASE)+"?mode=ro",uri=True)
        d=sqlite3.connect(self.dbfile);src.backup(d);src.close()
        d.row_factory=sqlite3.Row
        C.ensure_schema(d)
        d.commit()
        self.db=d
        self.active=patch.object(C.CRS,"active_company",return_value="LANJING")
        self.active.start()

    def tearDown(self):
        self.active.stop();self.db.close();self.temp.cleanup()

    def counts(self):
        return {table:self.db.execute("SELECT COUNT(*) FROM "+table).fetchone()[0] for table in
                ("customers","contacts","tasks","email_outbox","whatsapp_outbox",
                 "prospect_candidates","prospect_product_matches","aq04b_feedback_reviews")}

    def test_three_frozen_roles_source_and_precise_draft_copy(self):
        out=C.get_all(self.db)
        self.assertEqual(out["cohort_size"],3)
        self.assertEqual({x["candidate_id"] for x in out["items"]},set(C.PILOT))
        for x in out["items"]:
            self.assertEqual(x["stage"],"needs_human_promotion")
            self.assertIn("Best regards,",x["full_body_preview"])
            self.assertIn("alex@lanjingchemical.com",x["full_body_preview"])
            self.assertNotIn("luoke",x["full_body_preview"].lower())
            self.assertFalse(x["outbound_authorized"])
            self.assertFalse(x["email_outbox_created"])
            self.assertEqual(x["revision"],0)
            self.assertTrue(x["evidence_url"].startswith("https://"))
        self.assertIn("THMP-AOX",out["items"][0]["evidence_summary"])
        self.assertIn("LSZH",out["items"][1]["evidence_summary"])
        self.assertIn("Presafer",out["items"][2]["evidence_summary"])

    def test_seed_idempotency_and_no_outbound_or_customer_side_effects(self):
        before=self.counts()
        result=C.seed(self.db)
        self.assertEqual(result["inserted"],list(C.PILOT))
        self.assertEqual(self.counts(),before)
        self.assertEqual(C.get_all(self.db)["drafts_persisted"],3)
        again=C.seed(self.db)
        self.assertEqual(again["inserted"],[])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM aq04c_review_proposals").fetchone()[0],3)
        self.assertEqual(self.counts(),before)

    def test_human_copy_revision_optimistic_concurrency(self):
        C.seed(self.db)
        x=C.get_one(self.db,"PRO-0020")
        subject="Technical evaluation of raw material stabilization for masterbatches"
        body=x["body_text"]+"\n\nMay I ask which colleague handles this topic?"
        out=C.revise(self.db,"PRO-0020",subject=subject,body=body,revision=x["revision"],
                     review_hash=x["review_hash"],policy_hash=x["policy_hash"])
        self.assertEqual(out["revision"],2)
        self.assertEqual(C.get_one(self.db,"PRO-0020")["subject"],subject)
        with self.assertRaises(ValueError):
            C.revise(self.db,"PRO-0020",subject=subject,body=body,revision=x["revision"],
                     review_hash=x["review_hash"],policy_hash=x["policy_hash"])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],26)

    def test_stale_evidence_or_unsafe_signature_rejected(self):
        C.seed(self.db)
        x=C.get_one(self.db,"PRO-0008")
        for overrides in (
            {"review_hash":"stale"},
            {"policy_hash":"stale"},
            {"subject":"short"},
            {"body":"very short"},
            {"body":x["body_text"]+"\nBest regards,\nAlex"},
            {"body":x["body_text"]+"\nQingdao Luoke Chemical"},
        ):
            data={"subject":x["subject"],"body":x["body_text"],"revision":1,
                  "review_hash":x["review_hash"],"policy_hash":x["policy_hash"]}
            data.update(overrides)
            with self.subTest(overrides=overrides),self.assertRaises(ValueError):
                C.revise(self.db,"PRO-0008",**data)
        self.assertEqual(C.get_one(self.db,"PRO-0008")["revision"],1)

    def test_promotion_and_mx_are_explicit_separate_steps(self):
        C.seed(self.db)
        gate=PPS.category_promotion_preflight(self.db,"PRO-0008")
        self.assertTrue(gate["eligible"])
        result=PPS.promote_candidate(
            self.db,"PRO-0008",actor="human_category_review",
            category_review_hash=gate["review_hash"],category_confirmation=PC.REQUIRED_CONFIRMATION,
            category_note="此仅是隔离数据库的人工晋升模拟，母粒配方适配并非已实际购买。")
        self.assertTrue(result["created"])
        self.assertEqual(C.get_one(self.db,"PRO-0008")["stage"],"needs_contact_verification")
        self.db.execute("UPDATE contacts SET verify_result='通过',email_mx=1,verified_at='2026-10-23 09:00:00' WHERE customer_id=? AND email='sales@thmasterplast.com'",(result["customer_id"],))
        self.assertEqual(C.get_one(self.db,"PRO-0008")["stage"],"ready_for_explicit_outbox_handoff")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],26)

    def test_neither_non_pilot_nor_luoke_scope_are_eligible(self):
        with self.assertRaises(ValueError):C.get_one(self.db,"PRO-0036")
        with patch.object(C.CRS,"active_company",return_value="LUOKE"):
            with self.assertRaises(ValueError):C.seed(self.db)

    def test_domain_or_contact_evidence_drift_fail_closed(self):
        C.seed(self.db)
        self.db.execute("UPDATE prospect_candidates SET domain='wrong.example' WHERE id='PRO-0020'")
        with self.assertRaises(ValueError):C.get_one(self.db,"PRO-0020")

    def test_router_revisions_cannot_create_email_outbox(self):
        C.seed(self.db)
        self.db.commit()
        def conn():
            tmp=sqlite3.connect(self.dbfile);tmp.row_factory=sqlite3.Row;return tmp
        with patch.object(RD,"get_conn",side_effect=conn):
            self.assertEqual(RD.get_aq04c_commercial_pilot()["cohort_size"],3)
            old=RD.get_aq04c_proposal("PRO-0026")
            body=RD.AQ04CProposalIn(subject=old["subject"],body_text=old["body_text"],
                  revision=old["revision"],review_hash=old["review_hash"],policy_hash=old["policy_hash"])
            res=RD.revise_aq04c_proposal("PRO-0026",body)
            self.assertTrue(res["saved"])
            self.assertFalse(res["outbox_created"])
            self.assertEqual(conn().execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],26)


if __name__=="__main__":
    unittest.main()
