"""AQ-03C audit-only funnel: source lineage cannot be inferred from unrelated CRM history."""
from __future__ import annotations
import sqlite3
import unittest
from pathlib import Path
from fastapi import HTTPException

import aq03_conversion_funnel as F
import prospect_growth_readiness as PGR
import router_discovery as RD
from unittest.mock import patch

ROOT=Path(__file__).resolve().parent.parent
BASE=ROOT/"backups/aq03c_20261023_074152/lanjing_before.db"


class AQ03RealConversionTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(BASE.exists())
        self.conn=sqlite3.connect(":memory:")
        self.conn.row_factory=sqlite3.Row
        source=sqlite3.connect("file:"+str(BASE)+"?mode=ro",uri=True)
        source.backup(self.conn)
        source.close()

    def tearDown(self):
        self.conn.close()

    def test_historical_customers_replies_and_quotes_are_not_source_conversion(self):
        x=F.calculate(self.conn,"2026-10-23")
        self.assertEqual(x["source_cohort"]["discovered"],45)
        self.assertEqual(x["source_cohort"]["human_promoted"],0)
        self.assertEqual(x["source_cohort"]["sent"],0)
        self.assertEqual(x["source_cohort"]["replied"],0)
        self.assertEqual(x["source_cohort"]["quoted"],0)
        self.assertEqual(x["source_cohort"]["sampled"],0)
        self.assertGreaterEqual(x["operations_not_attributed"]["historical_knowledge_customers"],280)
        self.assertGreater(x["operations_not_attributed"]["sent_outbox_total"],0)
        self.assertTrue(x["safety"]["legacy_imports_excluded_from_funnel"])
        self.assertTrue(x["safety"]["source_roi_snapshots_not_commercial_proof"])

    def test_per_source_and_today_candidate_counts_reconcile(self):
        x=F.calculate(self.conn,"2026-10-23")
        self.assertEqual(x["new_candidate_cohort_today"]["discovered"],4)
        self.assertEqual(sum(s["all_time"]["discovered"] for s in x["sources"]),45)
        self.assertEqual(sum(s["created_today"]["discovered"] for s in x["sources"]),4)
        self.assertEqual(x["source_cohort"]["verified_official_channel"],sum(
            s["all_time"]["verified_official_channel"] for s in x["sources"]))

    def test_funnel_does_not_modify_database(self):
        self.conn.execute("PRAGMA query_only=ON")
        before=self.conn.total_changes
        x=F.calculate(self.conn,"2026-10-22")
        self.assertEqual(self.conn.total_changes,before)
        self.assertTrue(x["safety"]["read_only"])
        self.assertTrue(x["safety"]["no_outbound_side_effects"])

    def test_invalid_date_is_rejected(self):
        for value in ("2026-13-01","2026-02-30","today","2026-10-23;DROP"):
            with self.assertRaises(ValueError):
                F.calculate(self.conn,value)

    def _linked_promotion(self, *, legacy=False, human=True):
        cid="PRO-0008"
        customer_id="CUS-AQ03-TEST"
        self.conn.execute("INSERT INTO customers(id,name,source_primary,source_ref) VALUES(?,?,?,?)",
                          (customer_id,"AQ03 synthetic customer",
                           "shared_knowledge_luoke" if legacy else "Prospect Discovery",cid))
        self.conn.execute(
            "UPDATE prospect_candidates SET discovery_status='promoted_to_crm',crm_customer_id=? WHERE id=?",
            (customer_id,cid))
        if human:
            self.conn.execute(
                """INSERT INTO change_log(id,entity,entity_id,field,new_value,actor,changed_at)
                   VALUES('999999','prospect_candidates',?,'crm_customer_id',?,?,'2026-10-23 08:00:00')""",
                (cid,customer_id,"human_category_review"))
        return customer_id

    def test_requires_auditable_human_promotion_link(self):
        customer_id=self._linked_promotion(human=False)
        result=F.calculate(self.conn)
        self.assertEqual(result["source_cohort"]["human_promoted"],0)
        self.conn.execute(
            """INSERT INTO change_log(id,entity,entity_id,field,new_value,actor)
               VALUES('999999','prospect_candidates','PRO-0008','crm_customer_id',?,'worker')""",
            (customer_id,))
        self.assertEqual(F.calculate(self.conn)["source_cohort"]["human_promoted"],0)
        self.conn.execute("UPDATE change_log SET actor='human_category_review' WHERE id='999999'")
        self.assertEqual(F.calculate(self.conn)["source_cohort"]["human_promoted"],1)
        self.conn.execute("UPDATE customers SET source_primary='shared_knowledge_luoke' WHERE id=?",(customer_id,))
        self.assertEqual(F.calculate(self.conn)["source_cohort"]["human_promoted"],0)

    def test_real_linked_commercial_artifacts_count_once(self):
        customer=self._linked_promotion()
        self.conn.execute(
            """INSERT INTO email_outbox(id,customer_id,status,sent_at)
               VALUES('EOB-AQ03',?,'sent','2026-10-23 08:10:00')""",(customer,))
        self.conn.execute(
            """INSERT INTO email_outbox(id,customer_id,status)
               VALUES('EOB-AQ03-DRAFT',?,'awaiting_approval')""",(customer,))
        self.conn.execute(
            """INSERT INTO email_inbound(id,imap_folder,imap_uid,kind,match_status,customer_id,received_at_bj)
               VALUES('EIN-AQ03','INBOX','101','reply','applied',?,'2026-10-23 08:25:00')""",(customer,))
        self.conn.execute(
            """INSERT INTO email_inbound(id,imap_folder,imap_uid,kind,match_status,customer_id)
               VALUES('EIN-AQ03-MAILBOX','INBOX','102','mailbox_only','mailbox_only',?)""",(customer,))
        self.conn.execute(
            "INSERT INTO quotes(id,customer_id,product_code,created_at) VALUES('QUO-AQ03',?,'AO-1010','2026-10-23 08:45:00')",(customer,))
        self.conn.execute(
            """INSERT INTO opportunity_samples(id,opportunity_id,customer_id,status,created_at,updated_at)
               VALUES('SAM-AQ03','OPP-0001',?,'awaiting_details','2026-10-23','2026-10-23')""",(customer,))
        # Synthetic activity is dated 2026-10-23; never depend on wall-clock
        # today when asserting the activity_on_day bucket.
        out=F.calculate(self.conn,"2026-10-23")
        for key in ("human_promoted","sent","replied","quoted","sampled"):
            self.assertEqual(out["source_cohort"][key],1,key)
        self.assertEqual(out["source_cohort"]["discovered"],45)
        for key in ("human_promoted","sent","replied","quoted","sampled"):
            self.assertEqual(out["activity_on_day"][key],1,key)
            self.assertEqual(F.calculate(self.conn,"2026-10-22")["activity_on_day"][key],0,key)

    def test_v3_inferred_timing_cannot_unlock_timing_expansion(self):
        self.conn.execute("UPDATE prospect_quality_scores SET timing_score=5 WHERE grade IN ('A','B')")
        a=PGR.calculate(self.conn)
        self.assertEqual(a["timing"]["threshold"]["dated_timing_signals"]["actual"],0)
        self.assertFalse(a["timing"]["ready"])
        self.assertFalse(a["lookalike"]["ready"])

    def test_route_calls_read_only_funnel(self):
        with patch.object(RD,"get_conn",return_value=self.conn):
            x=RD.get_discovery_conversion_funnel("2026-10-23")
            self.assertEqual(x["source_cohort"]["human_promoted"],0)
            with self.assertRaises(HTTPException) as err:
                RD.get_discovery_conversion_funnel("garbage")
            self.assertEqual(err.exception.status_code,400)


if __name__=="__main__":
    unittest.main()
