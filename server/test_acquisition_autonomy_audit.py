"""Engineer observes autonomous acquisition; tests NEVER develop real leads."""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
import unittest
from pathlib import Path

import acquisition_autonomy_audit as AUDIT
import db


class AutonomyAuditTests(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(":memory:")
        self.conn.row_factory=sqlite3.Row
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        self.now=dt.datetime(2026,10,26,12,0,0)
        t="2026-10-26 10:00:00"
        for run_id,origin,new,qualified in (
            ("DRN-AUTO","daily_acquisition",2,0),
            ("DRN-HUMAN","manual_api",1,1),
        ):
            self.conn.execute(
                """INSERT INTO discovery_runs(
                   id,created_by,status,started_at,completed_at,
                   found_companies,new_candidates,qualified_candidates)
                   VALUES(?,?,'completed',?,?,12,?,?)""",
                (run_id,origin,t,t,new,qualified),
            )
        for candidate_id,name,run,fit,domain in (
            ("PRO-CRM-1","Atlas Polymer Ltd","DRN-AUTO","target_buyer","atlaspolymer.example"),
            ("PRO-CRM-2","Search News Contact Welcome Plastic","DRN-AUTO","target_buyer","badheading.example"),
            ("PRO-MANUAL-1","Manual Introduced Ltd","DRN-HUMAN","target_buyer","manualintroduce.example"),
        ):
            self.conn.execute(
                """INSERT INTO prospect_candidates(
                   id,discovery_run_id,company_name,country,domain,website,
                   buyer_fit,country_validation_status,discovery_status,
                   created_at,updated_at)
                   VALUES(?,?,?,'Thailand',?,?,
                          ?,'confirmed','discovered',?,?)""",
                (candidate_id,run,name,domain,"https://"+domain,fit,t,t),
            )
        self.conn.execute(
            """INSERT INTO prospect_contacts(
                 id,candidate_id,email,source_type,source_url,verification_status,
                 is_gateway,confidence,created_at,updated_at)
               VALUES('C-AUTO','PRO-CRM-1','info@atlaspolymer.example',
                 'company_contact_page','https://atlaspolymer.example/contact',
                 'accepted',1,0.95,?,?)""",(t,t),
        )
        for run_id,actor in (
            ("ORC-ENG-1","orchestrator_background"),
            ("ORC-ENG-2","orchestrator_background"),
            ("ORC-MANUAL","web"),
        ):
            self.conn.execute(
                """INSERT INTO worker_orchestrator_runs(
                   id,mode,status,requested_by,started_at,created_at,updated_at)
                   VALUES(?,'execute','completed',?,?,?,?)""",
                (run_id,actor,t,t,t),
            )
        for i in range(2):
            self.conn.execute(
                """INSERT INTO agent_work_runs(
                   id,actor,status,started_at,result_json)
                   VALUES(?,'daily_acquisition','completed',?,?)""",
                ("AWR-TEST-"+str(i),t,json.dumps({
                    "results":[{"item":{"source_ref":"PRO-CRM-1"}}],
                })),
            )
        for i,task,status in (
            (1,"classify_prospect_relevance_v1","completed"),
            (2,"generate_customer_followup_v1","error"),
        ):
            self.conn.execute(
                """INSERT INTO provider_call_audit(
                  id,task_name,prompt_version,provider_mode,status,
                  skill_routing_version,started_at)
                  VALUES(?,?,'v1','codex',?,'route-v1',?)""",
                ("PROVIDER-"+str(i),task,status,t),
            )
        self.conn.commit()

    def test_manual_api_candidates_do_not_inflate_autonomous_quality(self):
        before=self.conn.total_changes
        self.conn.execute("PRAGMA query_only=ON")
        report=AUDIT.report(self.conn,now=self.now)
        self.assertEqual(before,self.conn.total_changes)
        self.assertTrue(report["ok"])
        self.assertEqual(report["orchestration"]["background_cycles"],2)
        self.assertEqual(report["orchestration"]["non_background_cycles"],1)
        self.assertEqual(report["discovery"]["controller_runs_completed"],1)
        self.assertEqual(report["discovery"]["manual_api_runs"],1)
        self.assertEqual(report["discovery"]["crm_controller_new_candidates_reported"],2)
        self.assertEqual(report["discovery"]["crm_controller_directly_qualified_reported"],0)
        cohort=report["crm_sourced_24h"]
        self.assertEqual(cohort["crm_controller_discovered_candidates"],2)
        self.assertEqual(cohort["identity_buyer_country_verified"],1)
        self.assertEqual(cohort["identity_buyer_country_pct"],50.)
        self.assertEqual(cohort["official_domain_verified_contact"],1)
        self.assertEqual(cohort["company_identity_suspicious"],1)
        self.assertEqual(report["provider"]["total_audited_calls_24h"],2)
        self.assertEqual(report["provider"]["acquisition_named_calls_24h"],1)
        self.assertEqual(report["provider"]["non_completed_calls_24h"],1)
        self.assertFalse(report["provider"]["token_or_spend_amount_available"])
        self.assertEqual(report["research_efficiency"]["candidates_touched_at_least_twice"],1)
        self.assertEqual(report["research_efficiency"]["extra_candidate_work_cycles"],1)
        self.assertTrue(any(w["code"]=="manual_discovery_mixed_with_background"
                            for w in report["warnings"]))
        self.assertTrue(report["boundary"]["assistant_prospect_development_forbidden"])
        self.assertTrue(report["boundary"]["no_outbound"])

    def test_periods_and_empty_window_have_truthful_rates(self):
        report=AUDIT.report(self.conn,now=self.now+dt.timedelta(days=20))
        self.assertEqual(report["discovery"]["controller_runs_completed"],0)
        self.assertEqual(report["crm_sourced_24h"]["crm_controller_discovered_candidates"],0)
        self.assertEqual(report["crm_sourced_24h"]["official_contact_pct"],None)
        self.assertEqual(report["discovery"]["new_candidates_per_10_completed_runs"],None)
        self.assertEqual(report["orchestration"]["background_cycles"],0)
        self.assertEqual(report["provider"]["total_audited_calls_24h"],0)

    def test_project_charter_prohibits_manual_sales_work(self):
        charter=(Path(__file__).parent.parent/"AGENTS.md").read_text()
        self.assertIn("PROHIBITED for engineering assistants",charter)
        self.assertIn("read-only analysis",charter)
        self.assertIn("No evidence-free SKU purchase claims",charter)
        self.assertIn("CRM itself",charter)
        self.assertIn("manual_api",charter)


if __name__=="__main__":
    unittest.main()
