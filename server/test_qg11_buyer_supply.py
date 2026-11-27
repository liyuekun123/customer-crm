"""QG-11 observes true buyer yield and safely rotates query intent."""
import datetime as dt
import json
import sqlite3
import unittest
from zoneinfo import ZoneInfo

import db
import qg11_buyer_supply as Q
import prospect_discovery_run_service as RUN


class QG11Tests(unittest.TestCase):
    def setUp(self):
        self.c=sqlite3.connect(":memory:")
        self.c.row_factory=sqlite3.Row
        db.init_db(self.c)
        self.addCleanup(self.c.close)
        self.now=dt.datetime.now(ZoneInfo("Asia/Shanghai")).replace(microsecond=0)
        self.c.execute("UPDATE discovery_products SET is_active=1 WHERE product_code='AO-168'")
        self.c.commit()

    def add_run(self,index,*,new=0,found=20,queries=None,country="Italy",product="AO-168"):
        time=(self.now-dt.timedelta(minutes=2*index+1)).strftime("%Y-%m-%d %H:%M:%S")
        queries=queries or [{"query":f"ordinary query {index}","query_type":"application"}]
        self.c.execute(
            """INSERT INTO discovery_runs (
              id,created_by,status,started_at,completed_at,
              country_scope,product_scope,queries_json,progress_json,
              found_companies,new_candidates,qualified_candidates,funnel_stats_json)
              VALUES(?,'daily_acquisition','completed',?,?,?,?,?,?,?, ?,0,?)""",
            (f"DRN-Q11-{index}",time,time,json.dumps([country]),json.dumps([product]),
             json.dumps(queries),json.dumps({"processed_queries":len(queries)}),
             found,new,json.dumps({"existing_prospect_already_matched":9,
                                   "duplicate_domain_in_run":2})),
        )
        self.c.commit()

    def test_six_zero_runs_activate_local_buyer_probe(self):
        for i in range(6):self.add_run(i)
        r=Q.report(self.c,as_of=self.now)
        self.assertEqual(r["consecutive_zero_yield_runs"],6)
        self.assertEqual(r["last_12_results"],120)
        self.assertTrue(r["retrieval_stagnant"])
        initial={"country":"Italy","product_codes":["AO-168"],"learning_overlay":{}}
        configured=Q.configure(self.c,initial,as_of=self.now)
        self.assertTrue(configured["learning_overlay"]["qg11_buyer_supply"]["enabled"])
        self.assertEqual(initial["learning_overlay"],{})

    def test_no_pilot_when_low_sample_or_recent_success(self):
        for i in range(4):self.add_run(i)
        self.assertFalse(Q.report(self.c,as_of=self.now)["retrieval_stagnant"])
        self.add_run(4,new=1)
        self.add_run(5,new=0)
        r=Q.report(self.c,as_of=self.now)
        self.assertEqual(r["consecutive_zero_yield_runs"],4)
        self.assertFalse(r["retrieval_stagnant"])

    def test_queries_rotate_only_when_already_executed_and_budget_never_grows(self):
        query_list=[{"query":"old A","query_type":"application"},
                    {"query":"old B","query_type":"buyer_type"}]
        first,first_meta=Q.diversify_queries(
            self.c,country="Italy",product_codes=["AO-168"],
            queries=query_list,as_of=self.now,
        )
        self.assertTrue(first_meta["applied"])
        self.assertEqual(len(first),len(query_list))
        self.assertEqual(query_list[0]["query"],"old A")
        self.assertTrue(first[0]["qg11_source_probe"])
        self.assertEqual(first[0]["country"],"Italy")
        self.assertEqual(first[0]["product_code"],"AO-168")
        self.add_run(1,queries=[first[0]])
        second,meta=Q.diversify_queries(
            self.c,country="Italy",product_codes=["AO-168"],
            queries=query_list,as_of=self.now,
        )
        self.assertTrue(meta["applied"])
        self.assertNotEqual(first[0]["query"],second[0]["query"])
        self.add_run(2,queries=[second[0]])
        exhausted,meta=Q.diversify_queries(
            self.c,country="Italy",product_codes=["AO-168"],
            queries=query_list,as_of=self.now,
        )
        self.assertFalse(meta["applied"])
        self.assertEqual(exhausted,query_list)

    def test_real_create_run_uses_local_probe_under_existing_query_cap(self):
        for i in range(6):self.add_run(i)
        scope=Q.configure(
            self.c,{"country":"Italy","product_codes":["AO-168"],"learning_overlay":{
                "qg04_quality":{"enabled":True,"search_query_cap":2},
                "qg05_feedback":{"enabled":True,"search_query_cap":2},
                "qg06_novelty":{"enabled":True}}},
            as_of=self.now,
        )
        run=RUN.create_run(
            self.c,product_codes=["AO-168"],country="Italy",candidate_limit=2,
            created_by="daily_acquisition",strategy_context=scope["learning_overlay"],
        )
        self.assertEqual(run["queries"][0]["intent_version"],"buyer-icp-v3")
        self.assertEqual(run["queries"][0]["language"],"it")
        self.assertFalse(run["strategy_context"]["qg11_buyer_supply"]["actual_probe"]["applied"])
        self.assertEqual(run["strategy_context"]["qg11_buyer_supply"]["actual_probe"]["reason"],"superseded_by_v3_scene_rotation")
        outgoing=[]
        outcome=RUN.execute_run(
            self.c,run["id"],searcher=lambda query,limit=12: (outgoing.append(query) or []),
            researcher=lambda *_:self.fail("No company result should start research"),
        )
        self.assertEqual(outcome["status"],"completed")
        self.assertLessEqual(len(outgoing),3)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_third_party_source_matches_never_claim_purchase(self):
        self.c.execute(
            """CREATE TABLE IF NOT EXISTS qg10_source_checks(
              evidence_id TEXT,candidate_id TEXT,checked_url TEXT,status TEXT,
              evidence_level TEXT,source_excerpt TEXT,source_digest TEXT,
              network_status INTEGER,error TEXT,checked_at TEXT)""",
        )
        self.c.execute(
            """INSERT INTO qg10_source_checks(
              evidence_id,status,evidence_level,checked_at)
              VALUES('SRC1','company_page_matched','trade_portal_company_page_only',?)""",
            (self.now.strftime("%Y-%m-%d %H:%M:%S"),),
        )
        r=Q.report(self.c,as_of=self.now)
        self.assertEqual(r["independent_source_verification"]["company_profile_matched"],1)
        self.assertEqual(r["independent_source_verification"]["confirmed_purchase"],0)
        self.assertFalse(r["safety"]["no_outbound"] is False)


if __name__=="__main__":
    unittest.main()
