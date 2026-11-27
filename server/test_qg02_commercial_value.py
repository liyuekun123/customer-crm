"""QG-02 bounded commercial-value research bias and exact-grade protection."""
import datetime as dt
import json
import sqlite3
import unittest
from zoneinfo import ZoneInfo

import db
import qg02_commercial_value as Q
import prospect_exact_grade_evidence as EXACT


class QG02Tests(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(":memory:")
        self.conn.row_factory=sqlite3.Row
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        self.clock=dt.datetime(2026,10,25,20,15,tzinfo=ZoneInfo("Asia/Shanghai"))
        for code in ("AO-168","AO-B215","UV-234","UV-328"):
            self.conn.execute(
                """INSERT OR IGNORE INTO discovery_products(product_code,category,is_active)
                   VALUES(?, 'Antioxidant',1)""",(code,))
            self.conn.execute("UPDATE discovery_products SET is_active=1 WHERE product_code=?",(code,))
        self.conn.execute(
            """INSERT INTO customers(id,name,source_primary)
               VALUES('CUS-REAL','Direct Importer','Email Inquiry')"""
        )
        self.conn.execute(
            """INSERT INTO customers(id,name,source_primary)
               VALUES('CUS-OLD','Legacy Account','shared_knowledge_luoke')"""
        )
        for idx,customer,product in (
            (1,"CUS-REAL","AO-168"),(2,"CUS-REAL","AO-B215"),
            (3,"CUS-OLD","UV-234")):
            self.conn.execute(
                """INSERT INTO quotes(id,customer_id,product_code,product_name,created_at)
                   VALUES(?,?,?,?,?)""",
                (f"QUO-T{idx}",customer,product,product,"2026-10-21 12:00:00"))
        self.conn.commit()

    def _scope(self,history):
        return Q.choose_search_scope(
            self.conn,["UV-328"],["AO-168","AO-B215","UV-234","UV-328"],
            "India",history,now=self.clock,
        )

    def _record(self,i,code):
        return {"created_by":"daily_acquisition",
          "product_scope":json.dumps([code]),"country_scope":'["India"]',
          "started_at":f"2026-10-24 1{i}:00:00"}

    def test_direct_quote_beats_legacy_even_when_legacy_more_recent(self):
        p=Q.demand_signals(self.conn,now=self.clock)
        self.assertEqual(set(p["lanjing_focus_codes"]),{"AO-168","AO-B215"})
        self.assertEqual(p["historical_reference_codes"],["UV-234"])
        self.assertEqual(p["confidence"],"low_sample")
        self.assertFalse(p["signals"][0]["sufficient_for_purchase_proof"])

    def test_three_focus_one_explore_and_country_never_changed(self):
        selected,why=self._scope([])
        self.assertIn(selected[0],{"AO-168","AO-B215"})
        self.assertEqual(why["mode"],"direct_quote_focus")
        selected,why=self._scope([
            self._record(1,"AO-168"),self._record(2,"AO-B215"),
            self._record(3,"AO-168")])
        self.assertEqual(why["mode"],"explore")
        self.assertEqual(selected,["UV-328"])
        selected,why=self._scope([
            self._record(1,"AO-168"),self._record(2,"AO-B215"),
            self._record(3,"UV-328")])
        self.assertEqual(why["mode"],"direct_quote_focus")
        self.assertTrue(why["country_priority_unchanged"])
        self.assertFalse(why["no_quality_gate_change"] is False)

    def test_no_lanjing_direct_signal_does_not_force_legacy(self):
        self.conn.execute("UPDATE customers SET source_primary='shared_knowledge_luoke'")
        out,why=self._scope([])
        self.assertEqual(out,["UV-328"])
        self.assertEqual(why["reason"],"no_recent_lanjing_direct_quote")

    def test_exact_grade_vs_generic_category(self):
        self.assertFalse(EXACT.explicit_grade_in_text("UV stabilizer and polymer masterbatch","UV-328"))
        self.assertFalse(EXACT.explicit_grade_in_text("PVC masterbatch and antioxidant","AO-168"))
        self.assertFalse(EXACT.explicit_grade_in_text("UV 3289","UV-328"))
        self.assertTrue(EXACT.explicit_grade_in_text("Available AO-168 pellets","AO-168"))
        self.assertTrue(EXACT.explicit_grade_in_text("available HALS 944 granules","HALS-944"))
        self.assertTrue(EXACT.evidence_mentions_grade(json.dumps(
            {"matched_terms":["AO-168","UV stabilizer"]}),"AO-168"))
        self.assertFalse(EXACT.evidence_mentions_grade(json.dumps(
            {"matched_terms":["UV stabilizer","masterbatch"]}),"UV-328"))

    def test_read_only_report_and_no_promotion(self):
        before={
            t:self.conn.execute("SELECT COUNT(*) FROM "+t).fetchone()[0]
            for t in ("customers","email_outbox","prospect_candidates","discovery_runs")}
        info=Q.report(self.conn,now=self.clock)
        self.assertEqual(info["research_eligible_count"],0)
        self.assertTrue(info["learning_policy"]["no_automatic_promotion_or_sending"])
        self.assertEqual(before,{t:self.conn.execute(
            "SELECT COUNT(*) FROM "+t).fetchone()[0] for t in before})


if __name__=="__main__":
    unittest.main()
