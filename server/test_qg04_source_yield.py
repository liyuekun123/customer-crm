"""QG-04: run-origin attribution, reversible throttles and no outbound side effects."""
import datetime as dt
import json
import sqlite3
import unittest
from zoneinfo import ZoneInfo

import db
import qg04_source_yield as Q
import prospect_discovery_run_service as RUN


class QG04Tests(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(":memory:")
        self.conn.row_factory=sqlite3.Row
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        self.now=dt.datetime(2026,10,25,21,0,tzinfo=ZoneInfo("Asia/Shanghai"))
        self.sid="SRC-IT-ASSOC-DEMO"
        self.scope={
            "country":"Italy","product_codes":["AO-168"],
            "learning_overlay":{"source_pilot":{"enabled":True,"source_ids":[self.sid],
                "max_queries_total":1,"source_first":True}},
            "supply_recovery":{"source_id":self.sid,"provider":"pilot_source",
                               "web_search_only":False},
        }

    def add_run(self,index,*,fetched=0,mode="not_pilot_ready",
                found=30,started_at=None,source_id=None):
        sid=source_id or self.sid
        stamp=started_at or f"2026-10-25 20:{index:02d}:00"
        progress={"strategy_context":{"supply_recovery":{"source_id":sid},
                    "source_pilot":{"enabled":True,"source_ids":[sid]}},
                  "source_pilot_stats":{sid:{"fetched":fetched,"mode":mode,
                       "candidate_created":0}}}
        self.conn.execute(
            """INSERT INTO discovery_runs
                (id,created_by,status,started_at,country_scope,product_scope,
                 found_companies,new_candidates,progress_json)
               VALUES(?,'daily_acquisition','completed',?,
                      '["Italy"]','["AO-168"]',?,0,?)""",
            (f"DRN-QG04-{index}",stamp,found,json.dumps(progress)),
        )
        self.conn.commit()
        return f"DRN-QG04-{index}"

    def add_candidate(self, run_id, *, source_id=None, candidate_id="PRO-Q04"):
        now=db.now_str()
        self.conn.execute(
            """INSERT INTO prospect_candidates
                (id,discovery_run_id,company_name,domain,website,buyer_fit,
                 country_validation_status,discovery_status,created_at,updated_at)
               VALUES(?,?,'Italian Compounds Srl','compound.example',
                      'https://compound.example','target_buyer','confirmed',
                      'discovered',?,?)""",(candidate_id,run_id,now,now),
        )
        evidence_type="association_directory" if source_id else "web_search_result"
        payload={"source_id":source_id,"provider":"web_search"}
        self.conn.execute(
            """INSERT INTO prospect_evidence
                (id,candidate_id,evidence_type,source_url,raw_text,created_at)
               VALUES(?,?,?,'https://compound.example',
                      ?,?)""",("PEV-"+candidate_id,candidate_id,evidence_type,json.dumps(payload),now),
        )
        self.conn.execute(
            """INSERT INTO prospect_contacts
                (id,candidate_id,email,role_type,is_gateway,
                 verification_status,source_type,source_url,created_at,updated_at)
               VALUES(?,?,'info@compound.example','general',1,
                      'accepted','company_contact_page','https://compound.example/contact',?,?)""",
            ("PC-"+candidate_id,candidate_id,now,now),
        )
        self.conn.commit()

    def test_unready_source_never_gets_web_candidates_as_credit(self):
        run_id=self.add_run(1)
        self.add_candidate(run_id)
        state=Q.report(self.conn,as_of=self.now)
        byid={x["source_id"]:x for x in state["sources"]}
        self.assertEqual(byid[self.sid]["attempts"],1)
        self.assertEqual(byid[self.sid]["new_candidates"],0)
        self.assertEqual(byid[self.sid]["actual_fetched"],0)
        self.assertEqual(byid[self.sid]["advisory_reason"],"source_not_pilot_ready")
        self.assertEqual(byid["web_search"]["new_candidates"],1)
        self.assertEqual(byid["web_search"]["verified_official_contacts"],1)
        changed=Q.configure(self.conn,self.scope,as_of=self.now)
        self.assertFalse(changed["supply_recovery"]["source_id"])
        self.assertTrue(changed["supply_recovery"]["web_search_only"])
        self.assertEqual(changed["learning_overlay"]["qg04_quality"]["search_query_cap"],2)
        self.assertEqual(changed["country"],"Italy")
        self.assertEqual(changed["product_codes"],["AO-168"])
        self.assertNotIn("source_pilot",changed["learning_overlay"])
        self.assertTrue(self.scope["learning_overlay"]["source_pilot"]["enabled"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_actual_directory_attribution_not_web(self):
        run_id=self.add_run(1,fetched=30,mode="ready")
        self.add_candidate(run_id,source_id=self.sid)
        state=Q.report(self.conn,as_of=self.now)
        byid={x["source_id"]:x for x in state["sources"]}
        self.assertEqual(byid[self.sid]["new_candidates"],1)
        self.assertEqual(byid[self.sid]["buyer_icp"],1)
        self.assertEqual(byid[self.sid]["verified_official_contacts"],1)
        self.assertEqual(byid["web_search"]["new_candidates"],0)
        self.assertEqual(byid["web_search"]["mixed_run_results_unattributed"],30)
        self.assertFalse(byid[self.sid]["cooldown_advisory"])

    def test_repeated_registry_fetches_without_new_candidates_are_cooled(self):
        for n in range(4):self.add_run(n+1,fetched=25,mode="ready")
        entry={x["source_id"]:x for x in Q.report(self.conn,as_of=self.now)["sources"]}[self.sid]
        self.assertEqual(entry["advisory_reason"],"repeated_registry_source_zero_yield")
        self.assertTrue(entry["cooldown_advisory"])
        self.assertEqual(entry["recent_attempts"],3)
        self.assertEqual(entry["recent_new_candidates"],0)
        changed=Q.configure(self.conn,self.scope,as_of=self.now)
        self.assertEqual(changed["learning_overlay"]["qg04_quality"]["reason"],
                         "repeated_registry_source_zero_yield")
        self.assertFalse(changed["learning_overlay"]["qg04_quality"]["never_disable_registry"] is False)

    def test_historical_success_does_not_mask_three_recent_zero_yield_attempts(self):
        first=self.add_run(1,fetched=25,mode="ready")
        self.add_candidate(first,source_id=self.sid)
        for n in (2,3,4):self.add_run(n,fetched=25,mode="ready")
        entry={x["source_id"]:x for x in Q.report(self.conn,as_of=self.now)["sources"]}[self.sid]
        self.assertEqual(entry["new_candidates"],1)
        self.assertEqual(entry["recent_attempts"],3)
        self.assertEqual(entry["recent_new_candidates"],0)
        self.assertTrue(entry["cooldown_advisory"])
        self.assertEqual(entry["advisory_reason"],"repeated_registry_source_zero_yield")
        changed=Q.configure(self.conn,self.scope,as_of=self.now)
        self.assertTrue(changed["supply_recovery"]["web_search_only"])
        self.assertEqual(changed["supply_recovery"]["fallback_from_source_id"],self.sid)

    def test_recent_registry_success_prevents_zero_yield_cooldown(self):
        for n in (1,2,3):self.add_run(n,fetched=25,mode="ready")
        last=self.add_run(4,fetched=25,mode="ready")
        self.add_candidate(last,source_id=self.sid)
        entry={x["source_id"]:x for x in Q.report(self.conn,as_of=self.now)["sources"]}[self.sid]
        self.assertEqual(entry["recent_attempts"],3)
        self.assertEqual(entry["recent_new_candidates"],1)
        self.assertFalse(entry["cooldown_advisory"])

    def test_after_cooldown_old_unready_source_can_be_sampled_again(self):
        self.add_run(1,started_at="2026-10-22 20:00:00")
        tuned=Q.configure(self.conn,self.scope,as_of=self.now)
        self.assertIn("source_pilot",tuned["learning_overlay"])
        self.assertFalse(tuned["learning_overlay"]["qg04_quality"]["source_changed"])

    def test_sustained_zero_web_runs_limit_search_without_mutating_database(self):
        for n in range(4):self.add_run(n+1,fetched=0,found=40)
        before=self.conn.total_changes
        scope=dict(self.scope,learning_overlay={},supply_recovery={
            "provider":"web_search","web_search_only":True,"source_id":None
        })
        tuned=Q.configure(self.conn,scope,as_of=self.now)
        self.assertEqual(tuned["learning_overlay"]["qg04_quality"]["reason"],
                         "web_search_low_yield_probe")
        self.assertEqual(tuned["learning_overlay"]["qg04_quality"]["search_query_cap"],2)
        self.assertEqual(self.conn.total_changes,before)

    def test_search_execution_obeys_qg04_cap_and_no_external_send(self):
        for code in ("AO-168",):
            self.conn.execute(
                "UPDATE discovery_products SET is_active=1 WHERE product_code=?",(code,)
            )
        run=RUN.create_run(self.conn,product_codes=["AO-168"],country="Italy",
            strategy_context={"qg04_quality":{"enabled":True,"search_query_cap":2,
               "query_priority":["application","buyer_type","exact"],"extra_retry_cap":1}},
            candidate_limit=2,created_by="daily_acquisition")
        queries=[]
        result=RUN.execute_run(self.conn,run["id"],
            searcher=lambda query,limit=12:(queries.append(query) or []),
            researcher=lambda *_:self.fail("empty search result should not research"))
        self.assertEqual(result["status"],"completed")
        self.assertLessEqual(len(queries),3)
        self.assertEqual(result["progress"]["processed_queries"],2)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)


if __name__=="__main__":
    unittest.main()
