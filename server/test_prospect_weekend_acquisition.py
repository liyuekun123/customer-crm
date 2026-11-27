"""Weekend discovery exploration is bounded and evidence-driven."""
import datetime as dt
import json
import sqlite3
import unittest
from zoneinfo import ZoneInfo

import db
import prospect_weekend_acquisition as W
import prospect_discovery_run_service as RUN
import prospect_discovery_settings as PSET
import prospect_discovery_service as DISCOVERY


class WeekendDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(":memory:")
        self.conn.row_factory=sqlite3.Row
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        self.sun=dt.datetime(2026,10,25,11,0,tzinfo=ZoneInfo("Asia/Shanghai"))
        self.mon=dt.datetime(2026,10,26,11,0,tzinfo=ZoneInfo("Asia/Shanghai"))
        self.source="SRC-TEST-NL"
        self.base={
            "country":"Netherlands","product_codes":["HALS-622"],
            "learning_overlay":{
                "source_pilot":{"enabled":True,"source_ids":[self.source],
                                "max_queries_total":1,"source_first":True},
            },
            "supply_recovery":{"provider":"pilot_source",
                               "source_id":self.source,"web_search_only":False},
        }

    def add(self, index, *, new=0, existing=5, bad=5):
        strategy={"supply_recovery":{"source_id":self.source}}
        self.conn.execute(
            """INSERT INTO discovery_runs(
                 id,created_by,status,started_at,country_scope,product_scope,
                 found_companies,new_candidates,qualified_candidates,
                 funnel_stats_json,intent_stats_json,progress_json
               ) VALUES(?,'daily_acquisition','completed',?,
                         '["Netherlands"]','["HALS-622"]',12,?,0,?,?,?)""",
            (f"DRN-TEST-{index}",f"2026-10-{20+index:02d} 10:00:00",new,
             json.dumps({"existing_prospect_already_matched":existing,
                         "noncommercial_result":bad}),
             json.dumps({"buyer_strategy":{"search_results":12,
                 "website_researched":3,"candidates_created":new}}),
             json.dumps({"strategy_context":strategy})),
        )
        self.conn.commit()

    def test_two_weak_runs_switch_to_capped_web_experiment(self):
        self.add(1);self.add(2)
        card=W.report(self.conn,as_of=self.sun)
        score=card["sources"][0]
        self.assertTrue(score["needs_alternate_source"])
        self.assertEqual(score["new"],0)
        self.assertEqual(score["runs"],2)
        self.assertEqual(card["outcomes"]["qualified_candidates"],0)
        scope=W.configure(self.conn,self.base,as_of=self.sun)
        self.assertTrue(scope["supply_recovery"]["web_search_only"])
        self.assertEqual(scope["supply_recovery"]["fallback_from_source_id"],self.source)
        self.assertNotIn("source_pilot",scope["learning_overlay"])
        self.assertEqual(scope["learning_overlay"]["weekend_experiment"]["query_limit"],4)
        self.assertEqual(scope["country"],"Netherlands")
        self.assertEqual(scope["product_codes"],["HALS-622"])
        self.assertEqual(W.configure(self.conn,self.base,as_of=self.mon),self.base)

    def test_first_source_probe_keeps_pilot_and_uses_two_intents(self):
        self.add(1)
        scope=W.configure(self.conn,self.base,as_of=self.sun)
        self.assertEqual(scope["learning_overlay"]["source_pilot"]["max_queries_total"],2)
        self.assertEqual(scope["learning_overlay"]["weekend_experiment"]["query_limit"],2)
        self.assertEqual(scope["supply_recovery"]["source_id"],self.source)
        self.assertFalse(scope["supply_recovery"]["web_search_only"])

    def test_actual_progress_prevents_premature_source_switch(self):
        self.add(1,new=1);self.add(2)
        scope=W.configure(self.conn,self.base,as_of=self.sun)
        self.assertNotIn("source_blocked",scope["supply_recovery"])
        self.assertIn("source_pilot",scope["learning_overlay"])

    def test_weekend_does_not_modify_qualification_or_outbox(self):
        before=[self.conn.execute("SELECT COUNT(*) FROM "+t).fetchone()[0]
                for t in ("prospect_candidates","email_outbox","discovery_source_registry")]
        W.configure(self.conn,self.base,as_of=self.sun)
        W.report(self.conn,as_of=self.sun)
        after=[self.conn.execute("SELECT COUNT(*) FROM "+t).fetchone()[0]
               for t in ("prospect_candidates","email_outbox","discovery_source_registry")]
        self.assertEqual(before,after)


if __name__=="__main__":
    unittest.main()
