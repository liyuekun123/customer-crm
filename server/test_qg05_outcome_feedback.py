"""QG-05 same-market comparison, conservative research probe feedback."""
import datetime as dt
import json
import sqlite3
import unittest
from zoneinfo import ZoneInfo

import db
import qg05_outcome_feedback as Q
import prospect_discovery_run_service as DISCOVERY


class QG05Tests(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(":memory:")
        self.conn.row_factory=sqlite3.Row
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        self.current=dt.datetime(2026,10,25,21,30,tzinfo=ZoneInfo("Asia/Shanghai"))
        self.scope={
            "country":"Italy","product_codes":["AO-168"],
            "learning_overlay":{
                "qg04_quality":{"enabled":True,"search_query_cap":3,
                    "query_priority":Q.PRIORITY["application_first"]}
            },
            "supply_recovery":{"provider":"web_search","web_search_only":True},
        }

    def add_run(self,index,*,market="Italy",product="AO-168",
                enhanced=True,probe="application_first",new=0,
                qualified=0):
        run_id=f"DRN-QG05-{index}"
        stamp=f"2026-10-25 20:{index:02d}:00"
        ctx={
            "qg04_quality":{"enabled":True,"search_query_cap":3,
                             "probe_order":probe} if enhanced else {},
        }
        progress={
            "strategy_context":ctx,
            "processed_queries":3,
            "retry_count":0,
        }
        self.conn.execute(
            """INSERT INTO discovery_runs(
                 id,status,created_by,started_at,completed_at,country_scope,
                 product_scope,found_companies,new_candidates,
                 qualified_candidates,progress_json,funnel_stats_json
               ) VALUES(?, 'completed','daily_acquisition',?,?,?,
                        ?,30,?,?,?,'{"duplicate_domain_in_run":12}')""",
            (run_id,stamp,stamp,json.dumps([market]),json.dumps([product]),
             new,qualified,json.dumps(progress)),
        )
        self.conn.commit()
        return run_id

    def test_unmatched_before_after_never_proves_improvement(self):
        for index in range(1,6):
            self.add_run(index,enhanced=False,market="France")
        for index in range(6,10):
            self.add_run(index,enhanced=True,market="Italy")
        report=Q.report(self.conn,as_of=self.current)
        self.assertEqual(report["baseline"]["runs"],5)
        self.assertEqual(report["qg04"]["runs"],4)
        self.assertEqual(report["matched_scopes"],0)
        self.assertTrue(report["notes"]["before_after_not_causal"])
        self.assertTrue(all(not x["causal_lift_valid"] for x in report["comparisons"]))

    def test_same_scope_minimum_runs_is_descriptive_not_causal(self):
        for n in range(1,5):self.add_run(n,enhanced=False)
        for n in range(5,9):self.add_run(n,enhanced=True)
        report=Q.report(self.conn,as_of=self.current)
        self.assertEqual(report["matched_scopes"],1)
        sample=report["comparisons"][0]
        self.assertEqual(sample["sample_status"],"matched_descriptive_sample")
        self.assertFalse(sample["causal_lift_valid"])
        self.assertEqual(sample["baseline"]["queries"],12)
        self.assertEqual(sample["qg04"]["queries"],12)

    def test_alternates_only_same_country_and_product_runs(self):
        self.add_run(1,market="France")
        first=Q.configure(self.conn,self.scope,as_of=self.current)
        self.assertEqual(first["learning_overlay"]["qg05_feedback"]["probe_order"],"application_first")
        self.add_run(2)
        second=Q.configure(self.conn,self.scope,as_of=self.current)
        self.assertEqual(second["learning_overlay"]["qg05_feedback"]["probe_order"],"buyer_first")
        self.add_run(3,market="Italy",product="AO-B215")
        third=Q.configure(self.conn,self.scope,as_of=self.current)
        self.assertEqual(third["learning_overlay"]["qg05_feedback"]["probe_order"],"buyer_first")
        self.assertEqual(third["country"],"Italy")
        self.assertEqual(third["product_codes"],["AO-168"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_backfill_avoids_repeating_prior_single_intent(self):
        self.add_run(1,probe="application_first")
        self.add_run(2,probe="application_first")
        decided=Q.configure(self.conn,self.scope,as_of=self.current)
        self.assertEqual(decided["learning_overlay"]["qg05_feedback"]["probe_order"],
                         "buyer_first")

    def test_four_zero_runs_reduce_not_raise_budget(self):
        for i in range(1,5):self.add_run(i)
        tuned=Q.configure(self.conn,self.scope,as_of=self.current)
        decision=tuned["learning_overlay"]["qg05_feedback"]
        self.assertTrue(decision["zero_value_streak"])
        self.assertEqual(decision["search_query_cap"],2)
        self.assertEqual(self.scope["learning_overlay"]["qg04_quality"]["search_query_cap"],3)
        self.scope["learning_overlay"]["qg04_quality"]["search_query_cap"]=1
        tuned=Q.configure(self.conn,self.scope,as_of=self.current)
        self.assertEqual(tuned["learning_overlay"]["qg05_feedback"]["search_query_cap"],1)

    def test_no_base_budget_does_not_invent_one_without_evidence(self):
        self.scope["learning_overlay"]["qg04_quality"]["search_query_cap"]=None
        tuned=Q.configure(self.conn,self.scope,as_of=self.current)
        self.assertIsNone(tuned["learning_overlay"]["qg05_feedback"]["search_query_cap"])

    def test_larger_n_quality_preference_keeps_exploration(self):
        rows=[]
        for n in range(8):
            mode="application_first" if n%2==0 else "buyer_first"
            rows.append({
                "arm":"qg04","probe_order":mode,
                "new_candidates":2 if mode=="application_first" else 0,
                "qualified_candidates":0,"current_buyer_icp":2 if mode=="application_first" else 0,
                "current_verified_contacts":2 if mode=="application_first" else 0,
                "current_promoted":0,"found_companies":15,"query_count":2,
                "retry_count":0,"duplicates":1,"noncommercial":2,
            })
        result=Q._decide(rows)
        self.assertEqual(result["mode"],"provisional_quality_preference")
        self.assertEqual(result["probe_order"],"application_first")
        rows.append(dict(rows[0],probe_order="application_first"))
        rows[0]=dict(rows[0],probe_order="buyer_first")
        # Restore balanced counts while increasing the experiment iteration.
        self.assertFalse(result["zero_value_streak"])

    def test_discovery_run_honors_feedback_order_cap_and_does_not_send(self):
        self.conn.execute(
            "UPDATE discovery_products SET is_active=1 WHERE product_code='AO-168'"
        )
        strategy={
            "qg04_quality":{"enabled":True,"search_query_cap":3,
              "query_priority":Q.PRIORITY["application_first"]},
            "qg05_feedback":{"enabled":True,"search_query_cap":2,
              "query_priority":Q.PRIORITY["buyer_first"],
              "probe_order":"buyer_first"},
        }
        run=DISCOVERY.create_run(
            self.conn,product_codes=["AO-168"],country="Italy",
            strategy_context=strategy,created_by="daily_acquisition",
            candidate_limit=2,
        )
        self.assertEqual(run["queries"][0]["query_type"],"buyer_type")
        searches=[]
        out=DISCOVERY.execute_run(
            self.conn,run["id"],
            searcher=lambda query,limit=12:(searches.append(query) or []),
            researcher=lambda *_:self.fail("nothing to research"),
        )
        self.assertEqual(out["status"],"completed")
        self.assertEqual(out["progress"]["processed_queries"],2)
        self.assertLessEqual(len(searches),3)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)


if __name__=="__main__":
    unittest.main()
