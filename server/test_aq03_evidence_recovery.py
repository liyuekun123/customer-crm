"""AQ-03A/B policy and historical run ledger regression."""
import datetime as dt
import json
import sqlite3
import sys
import unittest
from pathlib import Path

import aq03_evidence_recovery_policy as P

PROJECT=Path(__file__).resolve().parent.parent
sys.path.insert(0,str(PROJECT/"scripts"))
import aq03b_recover_stale_agent_run as REC
BASE=PROJECT/"backups/aq03ab_20261023_070612/lanjing_before.db"


class AQ03EvidencePolicyTests(unittest.TestCase):
    def test_purchase_p1_derived_never_confirmed(self):
        row={"evidence_type":"purchase_signal","provenance":"hq03:purchase:v1","source_url":"https://buyer.example/about",
             "observed_at":"2026-10-23","metadata_json":json.dumps({"level":"P3","has_confirmed_trade_buyer":True})}
        result=P.classify_evidence(row,"buyer.example",now=dt.datetime(2026,10,23))
        self.assertFalse(result["purchase_verified"])
        self.assertEqual(result["tier"],"derived_purchase_claim")

    def test_search_and_website_never_direct_purchase(self):
        for typ in ("web_search_result","category_opportunity","website_page","association_directory","application_signal"):
            with self.subTest(kind=typ):
                r=P.classify_evidence({"evidence_type":typ,"source_url":"https://buyer.example/a",
                     "created_at":"2026-10-23"},"buyer.example",now=dt.datetime(2026,10,23))
                self.assertFalse(r["purchase_verified"])

    def test_buyer_trade_requires_date_product_relation_https(self):
        valid={"evidence_type":"manual_trade_public","source_url":"https://example.gov/entry",
               "observed_at":"2026-10-23","metadata_json":json.dumps({
                   "relation":"importer","shipment_date":"2026-10-01","product_description":"antioxidant"})}
        self.assertTrue(P.classify_evidence(valid,"buyer.example",now=dt.datetime(2026,10,23))["purchase_verified"])
        for invalid in (
            {"relation":"supplier","shipment_date":"2026-10-01","product_description":"antioxidant"},
            {"relation":"importer","shipment_date":"2026-10-01","product_description":""},
            {"relation":"importer","shipment_date":None,"product_description":"antioxidant"},
        ):
            row=dict(valid,metadata_json=json.dumps(invalid))
            self.assertFalse(P.classify_evidence(row,"buyer.example",now=dt.datetime(2026,10,23))["purchase_verified"])

    def test_stale_invalid_trade_or_foreign_site_not_trusted(self):
        row={"evidence_type":"manual_trade_public","source_url":"https://example.gov/entry",
               "observed_at":"2020-01-01","metadata_json":json.dumps({
                   "relation":"importer","shipment_date":"2020-01-01","product_description":"AO-1010"})}
        result=P.classify_evidence(row,"buyer.example",now=dt.datetime(2026,10,23))
        self.assertTrue(result["stale"])
        self.assertFalse(result["purchase_verified"])

    def test_terminal_and_wa_hold_never_auto_return(self):
        now=dt.datetime(2026,10,23,19,0,0)
        base={"discovery_status":"on_hold","contact_research_outcome":"wa_lookup_retry",
              "next_contact_review_at":"2026-10-22 08:00:00","contact_research_attempts":2}
        self.assertFalse(P.recovery_decision(base,wa_ready=False,now=now)["automatic"])
        self.assertFalse(P.recovery_decision(dict(base,discovery_status="rejected"),now=now)["automatic"])
        self.assertFalse(P.recovery_decision(dict(base,next_contact_review_at="2026-11-02"),now=now)["automatic"])

    def test_no_evidence_refresh_no_duplicate_research(self):
        current=dt.datetime(2026,11,23)
        for outcome in P.LOW_FREQUENCY:
            candidate={"discovery_status":"on_hold","contact_research_outcome":outcome,
                       "next_contact_review_at":"2026-11-20","contact_research_attempts":2}
            self.assertEqual(P.recovery_decision(candidate,new_evidence=False,now=current)["state"],"await_new_evidence")
        candidate={"discovery_status":"on_hold","contact_research_outcome":"relevant_no_verified_contact",
                   "next_contact_review_at":"2026-11-20","contact_research_attempts":2}
        self.assertTrue(P.recovery_decision(candidate,new_evidence=True,now=current)["automatic"])

    def test_not_due_is_silent_not_human_backlog(self):
        import agent_work_service as AWS
        item={"discovery_status":"on_hold","review_due":False,
              "aq03_recovery":{"state":"not_due","automatic":False}}
        self.assertEqual(AWS._review_lane(item),"deferred")
        item["aq03_recovery"]={"state":"await_new_evidence","automatic":False}
        self.assertEqual(AWS._review_lane(item),"recovery_deferred")

    def test_provider_recovery_exhausted(self):
        candidate={"discovery_status":"on_hold","contact_research_outcome":"provider_retry",
                   "next_contact_review_at":"2026-10-20","contact_research_attempts":3}
        self.assertFalse(P.recovery_decision(candidate,now=dt.datetime(2026,10,23))["automatic"])

    def test_live_evidence_45_candidates_zero_trade_purchase(self):
        db=sqlite3.connect("file:"+str(BASE)+"?mode=ro",uri=True)
        db.row_factory=sqlite3.Row
        reports=[P.candidate_audit(db,r["id"],now=dt.datetime(2026,10,23))
                 for r in db.execute("SELECT id FROM prospect_candidates").fetchall()]
        self.assertTrue(len(reports)>=40)
        self.assertFalse(any(r["independent_trade_purchase_verified"] for r in reports))
        db.close()


class AQ03LedgerTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp=tempfile.TemporaryDirectory(dir=PROJECT/"backups",prefix="aq03ab_test_")
        self.path=Path(self.tmp.name)/"lanjing_test.db"
        source=sqlite3.connect("file:"+str(BASE)+"?mode=ro",uri=True)
        target=sqlite3.connect(str(self.path))
        source.backup(target);source.close();target.close()

    def tearDown(self):
        self.tmp.cleanup()

    def test_orphan_dry_run_and_safe_closure(self):
        now=dt.datetime(2026,10,23,8)
        preview=REC.recover(self.path,apply=False,now=now)
        self.assertEqual(preview["new_status"],"interrupted")
        c=sqlite3.connect(self.path)
        self.assertEqual(c.execute("SELECT status FROM agent_work_runs WHERE id='AWR-0009'").fetchone()[0],"running")
        c.close()
        actual=REC.recover(self.path,apply=True,now=now)
        self.assertFalse(actual["replayed"])
        c=sqlite3.connect(self.path)
        row=c.execute("SELECT status,result_json FROM agent_work_runs WHERE id='AWR-0009'").fetchone()
        self.assertEqual(row[0],"interrupted")
        self.assertFalse(json.loads(row[1])["replayed"])
        c.close()
        with self.assertRaises(ValueError):
            REC.recover(self.path,apply=True,now=now)

    def test_orphan_refuse_active_work(self):
        c=sqlite3.connect(self.path)
        c.execute("UPDATE email_outbox SET status='sending' WHERE id=(SELECT id FROM email_outbox LIMIT 1)")
        c.commit();c.close()
        with self.assertRaises(ValueError):
            REC.recover(self.path,apply=True,now=dt.datetime(2026,10,23,8))

    def test_orphan_refuse_recent(self):
        with self.assertRaises(ValueError):
            REC.recover(self.path,apply=True,now=dt.datetime(2026,10,22,1))

    def test_legacy_denied(self):
        with self.assertRaises(ValueError):
            REC.recover(REC.LEGACY,apply=True,now=dt.datetime(2026,10,23,8))


if __name__=="__main__":
    unittest.main()
