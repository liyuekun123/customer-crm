"""QG-06 executed query novelty, bounded fallback, existing-agent priorities."""
import datetime as dt
import json
import sqlite3
import unittest
from zoneinfo import ZoneInfo

import db
import qg06_novelty_conversion as Q
import prospect_discovery_run_service as RUN
import agent_work_service as AGENT


class QG06Tests(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(":memory:")
        self.conn.row_factory=sqlite3.Row
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        self.now=dt.datetime(2026,10,25,21,35,tzinfo=ZoneInfo("Asia/Shanghai"))

    def insert_run(self,index,queries,*,processed=None,country="Italy",product="AO-168",
                   started="2026-10-25 21:10:00",status="completed",new=0):
        rid=f"DRN-Q6-{index}"
        self.conn.execute(
            """INSERT INTO discovery_runs
                (id,created_by,status,started_at,completed_at,
                 country_scope,product_scope,queries_json,progress_json,
                 found_companies,new_candidates,funnel_stats_json)
               VALUES(?,'daily_acquisition',?,?,?,?,?,?,?,30,?,
                      '{"duplicate_domain_in_run":15}')""",
            (rid,status,started,started,json.dumps([country]),json.dumps([product]),
             json.dumps([{"query":text,"query_type":"application"} for text in queries]),
             json.dumps({"processed_queries":len(queries) if processed is None else processed}),
             new),
        )
        self.conn.commit()

    def test_only_executed_queries_count_not_whole_unexecuted_plan(self):
        self.insert_run(1,["alpha","beta","gamma"],processed=1)
        result=Q.query_decision(self.conn,country="Italy",product_codes=["AO-168"],
            queries=[{"query":"alpha"},{"query":"beta"},{"query":"gamma"}],as_of=self.now)
        self.assertEqual(result["novel_count"],2)
        self.assertEqual(result["queries"][0]["query"],"beta")
        self.assertEqual(result["queries"][1]["query"],"gamma")
        self.assertEqual(result["recently_used_count"],1)

    def test_failed_and_other_scope_runs_do_not_block_queries(self):
        self.insert_run(1,["same"],status="failed")
        self.insert_run(2,["same"],country="France")
        self.insert_run(3,["different"],product="AO-B215")
        sample=Q.query_decision(self.conn,country="Italy",product_codes=["AO-168"],
            queries=[{"query":"same"}],as_of=self.now)
        self.assertEqual(sample["novel_count"],1)
        self.assertFalse(sample["all_recently_searched"])

    def test_exhausted_recent_queries_limit_to_one_probe(self):
        self.insert_run(1,["alpha","beta"],processed=2)
        x=Q.query_decision(self.conn,country="Italy",product_codes=["AO-168"],
            queries=[{"query":"alpha"},{"query":"beta"}],as_of=self.now)
        self.assertTrue(x["all_recently_searched"])
        self.assertEqual(x["max_probe_queries"],1)
        self.assertEqual(x["novel_count"],0)

    def test_old_queries_leave_cooldown_without_resetting_contact_caps(self):
        self.insert_run(1,["alpha"],started="2026-10-22 10:00:00")
        x=Q.query_decision(self.conn,country="Italy",product_codes=["AO-168"],
            queries=[{"query":"alpha"}],as_of=self.now)
        self.assertEqual(x["novel_count"],1)

    def test_real_discovery_create_run_persists_query_novelty_and_hard_cap(self):
        self.conn.execute("UPDATE discovery_products SET is_active=1 WHERE product_code='AO-168'")
        strategy={"qg04_quality":{"enabled":True,"search_query_cap":3},
            "qg05_feedback":{"enabled":True,"search_query_cap":3},
            "qg06_novelty":{"enabled":True}}
        first=RUN.create_run(self.conn,product_codes=["AO-168"],country="Italy",
            strategy_context=strategy,created_by="daily_acquisition",candidate_limit=2)
        recent=(dt.datetime.now(ZoneInfo("Asia/Shanghai"))-dt.timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
        # Exhaust Wave-0 and any unlocked extra sub-niche waves so novelty cooldown engages.
        seen_all=[]
        for wave_idx in range(1, 5):
            cur=RUN.create_run(self.conn,product_codes=["AO-168"],country="Italy",
                strategy_context=strategy,created_by="daily_acquisition",candidate_limit=2)
            batch=[x["query"] for x in cur["queries"] if x["query"] not in seen_all]
            if not batch:
                break
            seen_all.extend(batch)
            self.insert_run(wave_idx,batch,processed=len(batch),started=recent)
        second=RUN.create_run(self.conn,product_codes=["AO-168"],country="Italy",
            strategy_context=strategy,created_by="daily_acquisition",candidate_limit=2)
        self.assertTrue(second["strategy_context"]["qg06_novelty"]["all_recently_searched"])
        self.assertEqual(second["strategy_context"]["qg06_novelty"]["search_query_cap"],1)
        searches=[]
        out=RUN.execute_run(self.conn,second["id"],
            searcher=lambda q,limit=12:(searches.append(q) or []),
            researcher=lambda *_:self.fail("no research without results"))
        self.assertEqual(out["status"],"completed")
        self.assertEqual(out["progress"]["processed_queries"],1)
        self.assertEqual(searches,[])
        self.assertEqual(out["progress"]["v3_query_outcomes"][0]["status"],"deferred_cooldown")
        self.assertEqual(self.conn.execute("select count(*) from email_outbox").fetchone()[0],0)

    def test_research_priority_only_changes_order_inside_existing_research_lane(self):
        strong={
            "state":"deep_research","buyer_fit":"target_buyer",
            "country_validation_status":"confirmed",
            "website":"https://firm.example","domain":"firm.example",
            "contact_research_attempts":0,"review_priority":30,
            "company_name":"High Relevance",
        }
        weak={
            "state":"deep_research","buyer_fit":"unknown",
            "country_validation_status":"unknown",
            "contact_research_attempts":1,"review_priority":90,
            "company_name":"Unknown Prospect",
        }
        self.assertLess(AGENT._priority_key(strong),AGENT._priority_key(weak))
        self.assertEqual(Q.research_priority(dict(strong,state="recommended")),0)
        self.assertEqual(Q.research_priority(dict(strong,contact_research_attempts=2)),0)
        self.assertLess(AGENT._priority_key(dict(weak,state="recommended")),
                        AGENT._priority_key(strong))

    def test_report_excludes_identity_risk_from_research_recommendations(self):
        stamp="2026-10-25 20:00:00"
        self.conn.execute(
            """INSERT INTO prospect_candidates(
               id,company_name,country,domain,website,buyer_fit,
               country_validation_status,discovery_status,contact_research_attempts,
               review_priority,created_at,updated_at)
               VALUES('PRO-Q6-SEO',
               'The reputable Vietnamese distributor of plastic additives since 2008',
               'Vietnam','en.vutran.com.vn','https://en.vutran.com.vn/',
               'distributor_buyer','confirmed','discovered',0,90,?,?)""",
            (stamp,stamp),
        )
        self.conn.commit()
        state=Q.report(self.conn,as_of=self.now)
        self.assertEqual(state["version"],"qg06-search-novelty-v2-identity-gate")
        self.assertNotIn("PRO-Q6-SEO",[x["id"] for x in state["top_research"]])
        self.assertEqual(state["candidate_states"]["identity_repair_required"],1)

    def test_report_does_not_mutate_or_restart_held_candidates(self):
        before=self.conn.total_changes
        state=Q.report(self.conn,as_of=self.now)
        self.assertEqual(state["completed_runs"],0)
        self.assertTrue(state["safety"]["on_hold_unchanged"])
        self.assertEqual(self.conn.total_changes,before)


if __name__=="__main__":
    unittest.main()
