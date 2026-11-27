"""Dynamic weekday/weekend external search budgets and CRM Provider auditing."""
import datetime as dt
import os
import tempfile
import unittest
from zoneinfo import ZoneInfo
import db
import acquisition_provider_monitor as MON
import qg09_independent_evidence as Q


class DynamicBudgetTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path=os.path.join(temp.name,"crm.db")
        self.conn=db.get_conn(self.path)
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        self.now=dt.datetime(2026,10,26,10,0,tzinfo=ZoneInfo("Asia/Shanghai"))
        self.conn.execute(Q.DDL)
        self.conn.commit()

    def add_run(self,number,status="completed",hints=0,stamp=None):
        stamp=stamp or self.now.strftime("%Y-%m-%d %H:%M:%S")
        self.conn.execute(
            """INSERT INTO qg09_external_research_runs
               (id,candidate_id,status,query_json,query_count,
                new_lead_count,created_at)
               VALUES(?,?,?,'[]',3,?,?)""",
            (f"D-{number}",f"PRO-{number}",status,hints,stamp),
        )
        self.conn.commit()

    def test_weekday_and_weekend_in_beijing(self):
        weekday=Q.budget(self.conn,as_of=self.now)
        weekend=Q.budget(self.conn,as_of=self.now+dt.timedelta(days=5))
        self.assertEqual(weekday["effective_daily_cap"],8)
        self.assertEqual(weekend["effective_daily_cap"],12)
        self.assertEqual(weekday["per_cycle_cap"],2)
        self.assertEqual(weekday["query_cap_per_company"],3)
        self.assertEqual(weekday["timezone"],"Asia/Shanghai")

    def test_day_cap_and_reserved_query_slots(self):
        for n in range(8):self.add_run(n,hints=1)
        result=Q.budget(self.conn,as_of=self.now)
        self.assertEqual(result["daily_remaining"],0)
        self.assertEqual(result["query_slots_reserved_today"],24)
        self.assertFalse(result["source_failed_consecutively"])

    def test_zero_yield_triggers_only_after_six_observations(self):
        for n in range(5):self.add_run(n,hints=0)
        self.assertEqual(Q.budget(self.conn,as_of=self.now)["effective_daily_cap"],8)
        self.add_run(5,hints=0)
        result=Q.budget(self.conn,as_of=self.now)
        self.assertEqual(result["effective_daily_cap"],4)
        self.assertEqual(result["per_cycle_cap"],1)
        self.assertEqual(result["circuit_reason"],"repeated_zero_new_hints")

    def test_three_source_failures_break_then_retry_one_after_six_hours(self):
        for n in range(3):self.add_run(n,status="source_unavailable")
        paused=Q.budget(self.conn,as_of=self.now)
        self.assertEqual(paused["effective_daily_cap"],0)
        self.assertEqual(paused["per_cycle_cap"],0)
        recovered=Q.budget(self.conn,as_of=self.now+dt.timedelta(hours=7))
        self.assertEqual(recovered["effective_daily_cap"],1)
        self.assertEqual(recovered["per_cycle_cap"],1)
        self.assertEqual(recovered["circuit_reason"],"source_error_recovery_probe")

    def _audit(self,index,status="completed",task="classify_prospect_relevance_v1"):
        self.conn.execute(
            """INSERT INTO provider_call_audit(
               id,task_name,prompt_version,provider_mode,model,status,
               skill_routing_version,skill_routing_json,
               skills_loaded_json,skill_manifests_json,jev_policy_json,
               started_at,finished_at,created_at)
               VALUES(?,?,'v1','codex','test-model',?,'v1','{}','[]','[]','{}',?,?,?)""",
            (f"PCA-TEST-{index}",task,status,
             "2026-10-26 09:00:00","2026-10-26 09:00:04",
             "2026-10-26 09:00:00"),
        )
        self.conn.commit()

    def test_provider_audit_known_calls_not_invented_cost(self):
        for n,state in enumerate(("completed","failed","completed")):
            self._audit(n,status=state)
        result=MON.report(self.conn,as_of=self.now)
        self.assertEqual(result["today_calls"],3)
        self.assertEqual(result["today_completed"],2)
        self.assertEqual(result["today_failed"],1)
        self.assertEqual(result["latest_model"],"test-model")
        self.assertTrue(result["background_classification_allowed"])
        self.assertFalse(result["cost_data_available"])
        self.assertIsNone(result["observed_cost_usd"])
        self.assertIsNone(result["observed_token_input"])

    def test_no_artificial_ai_daily_cap_without_provider_failures(self):
        for n in range(40):
            self._audit(n,task="generate_customer_followup_v1")
        result=MON.report(self.conn,as_of=self.now)
        self.assertTrue(result["background_classification_allowed"])
        self.assertIsNone(result["background_soft_cap"])
        self.assertIsNone(result["daily_provider_call_limit"])
        self.assertTrue(result["other_customer_facing_tasks_unchanged"])


if __name__=="__main__":
    unittest.main()
