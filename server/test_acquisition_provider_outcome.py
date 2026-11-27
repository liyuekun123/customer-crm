"""Synthetic, no-real-Provider tests for audited call-to-evidence ROI."""
import datetime as dt
import json
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

import db
import email_ai_provider as AIP
import agent_work_service as AWS
import acquisition_provider_monitor as MON
import acquisition_provider_outcome as OUTCOME
import daily_acquisition_service as DAS


class ProspectProviderOutcomeTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path=os.path.join(self.tmp.name,"test.db")
        self.previous=db.DB_PATH
        db.DB_PATH=self.path
        self.addCleanup(lambda:setattr(db,"DB_PATH",self.previous))
        self.conn=db.get_conn(self.path)
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        now="2026-10-27 08:00:00"
        self.conn.execute(
            """INSERT INTO prospect_candidates(id,company_name,discovery_status,
               domain,website,country_validation_status,buyer_fit,created_at,updated_at)
               VALUES('PRO-MOCK','Mock Polymer','discovered',
               'mock-polymer.example','https://mock-polymer.example',
               'confirmed','target_buyer',?,?)""",(now,now),
        )
        self.conn.commit()
        self.as_of=dt.datetime(2026,10,27,9,tzinfo=ZoneInfo("Asia/Shanghai"))

    def audit(self,rid,*,candidate="PRO-MOCK",status="completed",task=OUTCOME.TASK,
              stamp="2026-10-27 08:00:00"):
        self.conn.execute(
            """INSERT INTO provider_call_audit(
               id,task_name,prompt_version,provider_mode,model,status,
               prospect_candidate_id,skill_routing_version,skill_routing_json,
               skills_loaded_json,skill_manifests_json,jev_policy_json,
               started_at,finished_at,created_at)
               VALUES(?,?,'mock','codex','mock-model',?,'PRO-MOCK','mock',
               '{}','[]','[]','{}',?,?,?)""".replace("'PRO-MOCK','mock'","?,'mock'"),
            (rid,task,status,candidate,stamp,stamp,stamp),
        )
        self.conn.commit()

    def triage(self,rid,*,decision="relevant_buyer",quote=True):
        value={
            "decision":decision,"confidence":0.91,"evidence_refs":(
                [{"source_url":"https://mock-polymer.example/products",
                  "excerpt":"Our polymer compounds and masterbatch"}] if quote else []
            ),
        }
        self.conn.execute(
            """INSERT INTO prospect_evidence(
               id,candidate_id,evidence_type,source_url,raw_text,
               metadata_json,created_at)
               VALUES(?,'PRO-MOCK','provider_triage',
               'https://mock-polymer.example',?,?,?)""",
            ("EV-"+rid,json.dumps(value),json.dumps({"provider_audit_id":rid}),
             "2026-10-27 08:05:00"),
        )
        self.conn.commit()

    def test_existing_legacy_calls_are_not_falsely_linked(self):
        self.audit("PCA-LEGACY",candidate=None)
        self.conn.execute(
            """INSERT INTO prospect_evidence(
               id,candidate_id,evidence_type,source_url,raw_text,metadata_json,created_at)
               VALUES('EV-LEGACY','PRO-MOCK','provider_triage',
               'https://mock-polymer.example','{"decision":"relevant_buyer"}','{}',
               '2026-10-27 08:05:00')"""
        )
        self.conn.commit()
        out=OUTCOME.report(self.conn,as_of=self.as_of)
        self.assertEqual(out["classification_calls_today"],1)
        self.assertEqual(out["linked_calls_today"],0)
        self.assertEqual(out["historical_unlinked_calls_today"],1)
        self.assertEqual(out["historical_unlinked_evidence_7d"],1)
        self.assertIsNone(out["attributable_grounding_rate"])
        self.assertIsNone(out["cost_usd"])

    def test_existing_legacy_provider_audit_table_upgrades_without_losing_rows(self):
        with tempfile.TemporaryDirectory() as folder:
            path=os.path.join(folder,"legacy.db")
            old=sqlite3.connect(path)
            old.execute(
                """CREATE TABLE provider_call_audit(
                   id TEXT PRIMARY KEY,task_name TEXT NOT NULL,
                   prompt_version TEXT NOT NULL,provider_mode TEXT NOT NULL,
                   model TEXT,status TEXT NOT NULL,customer_id TEXT,
                   crm_task_id TEXT,event_id TEXT,inbound_id TEXT,
                   skill_routing_version TEXT NOT NULL,
                   skill_routing_json TEXT NOT NULL DEFAULT '{}',
                   skills_loaded_json TEXT NOT NULL DEFAULT '[]',
                   skill_manifests_json TEXT NOT NULL DEFAULT '[]',
                   jev_policy_json TEXT NOT NULL DEFAULT '{}',
                   error TEXT,started_at TEXT,finished_at TEXT,created_at TEXT)"""
            )
            old.execute(
                """INSERT INTO provider_call_audit(
                   id,task_name,prompt_version,provider_mode,status,
                   skill_routing_version,created_at)
                   VALUES('PCA-OLD','classify_prospect_relevance_v1',
                   'v1','codex','completed','v1','2026-10-26 07:00:00')"""
            )
            old.commit()
            db.init_db(old)
            fields={r[1] for r in old.execute("PRAGMA table_info(provider_call_audit)")}
            self.assertIn("prospect_candidate_id",fields)
            self.assertEqual(
                old.execute("SELECT COUNT(*) FROM provider_call_audit").fetchone()[0],1
            )
            self.assertIsNone(old.execute(
                "SELECT prospect_candidate_id FROM provider_call_audit WHERE id='PCA-OLD'"
            ).fetchone()[0])
            old.close()

    def test_exact_audit_candidate_and_evidence_link_not_timestamp_match(self):
        self.audit("PCA-MOCK-1")
        self.triage("PCA-MOCK-1")
        self.audit("PCA-MOCK-2",candidate="PRO-OTHER")
        self.triage("PCA-MOCK-2")
        out=OUTCOME.report(self.conn,as_of=self.as_of)
        self.assertEqual(out["linked_calls_today"],1)
        self.assertEqual(out["linked_grounded_today"],1)
        self.assertEqual(out["historical_unlinked_calls_today"],1)
        self.assertEqual(out["attributed_calls_missing_result_today"],1)
        self.assertEqual(out["attributable_grounding_rate"],1.0)
        self.assertEqual(out["linked_decisions_today"]["relevant_buyer"],1)
        self.assertFalse(out["quality_circuit_tripped"])

    def test_retained_provider_work_is_not_fake_new_prospect_waste(self):
        self.audit("PCA-PROSPECT")
        self.triage("PCA-PROSPECT")
        self.conn.execute(
            """INSERT INTO provider_call_audit(
                id,task_name,prompt_version,provider_mode,model,status,
                customer_id,crm_task_id,skill_routing_version,started_at,created_at)
               VALUES('PCA-RETAINED','classify_prospect_relevance_v1','mock',
                 'codex','mock','completed','CUS-SYN','TSK-SYN','mock',
                 '2026-10-27 08:00:00','2026-10-27 08:00:00')"""
        )
        self.conn.commit()
        outcome=OUTCOME.report(self.conn,as_of=self.as_of)
        self.assertEqual(outcome["classification_calls_today"],2)
        self.assertEqual(outcome["linked_calls_today"],1)
        self.assertEqual(outcome["retained_customer_classification_calls_today"],1)
        self.assertEqual(outcome["historical_unlinked_calls_today"],0)
        self.assertEqual(outcome["unattributed_classification_calls_today"],0)

    def test_eight_genuine_unproductive_attributed_calls_pause_only_optional_ai(self):
        for i in range(8):
            self.audit("PCA-LOW-"+str(i),status="failed")
        out=MON.report(self.conn,as_of=self.as_of)
        self.assertFalse(out["background_classification_allowed"])
        self.assertEqual(out["background_gate_reason"],"low_grounded_provider_yield")
        self.assertTrue(out["other_customer_facing_tasks_unchanged"])
        self.assertTrue(out["prospect_outcome_attribution"]["quality_circuit_tripped"])
        self.assertFalse(out["cost_data_available"])

    def test_first_party_evidence_yield_clears_quality_circuit(self):
        for i in range(8):
            rid="PCA-GOOD-"+str(i)
            self.audit(rid)
            self.triage(rid)
        out=MON.report(self.conn,as_of=self.as_of)
        self.assertTrue(out["background_classification_allowed"])
        self.assertEqual(out["prospect_outcome_attribution"]["linked_grounded_today"],8)

    def test_aip_writes_candidate_ref_and_agent_evidence_links_audit_id(self):
        route={"version":"test","jev_routing":{}}
        context={"prospect":{"candidate_id":"PRO-MOCK"}}
        self.assertEqual(AIP._audit_refs(context)["prospect_candidate_id"],"PRO-MOCK")
        meta=AIP._provider_audit_meta(
            OUTCOME.TASK,"mock",context,route,[],"2026-10-27 08:00:00"
        )
        persisted=AIP._finish_provider_audit(
            {"decision":"relevant_buyer"},meta,
        )["_provider_audit"]
        self.assertTrue(persisted["audit_persisted"])
        self.assertEqual(
            self.conn.execute(
                "SELECT prospect_candidate_id FROM provider_call_audit WHERE id=?",
                (meta["audit_id"],),
            ).fetchone()[0],"PRO-MOCK",
        )
        with patch.object(AWS.AIP,"provider_status",return_value={"mode":"mock","model":"mock"}):
            AWS._persist_provider_triage(
                self.conn,"PRO-MOCK",
                {"decision":"relevant_buyer","confidence":0.91,
                 "evidence_refs":[
                     {"source_url":"https://mock-polymer.example/products",
                      "excerpt":"Our polymer compounds and masterbatch"}],
                 "_provider_audit":persisted},
                "evidence-hash",
            )
        self.conn.commit()
        ev=self.conn.execute(
            "SELECT metadata_json,raw_text FROM prospect_evidence WHERE evidence_type='provider_triage'"
        ).fetchone()
        self.assertEqual(json.loads(ev["metadata_json"])["provider_audit_id"],meta["audit_id"])
        self.assertNotIn("_provider_audit",json.loads(ev["raw_text"]))

    def test_daily_preview_exposes_outcomes_without_business_mutations(self):
        self.audit("PCA-TEST-ONE")
        before=self.conn.total_changes
        with patch.object(DAS.AGENT_WORK,"queue_snapshot",return_value={
            "counts":{"contacts":0,"deep_research":0,"review_triage":0,
                      "cached_channel_verification":0,"review_backlog":0}
        }):
            out=DAS.preview(self.conn,as_of=self.as_of)
        self.assertEqual(self.conn.total_changes,before)
        self.assertEqual(
            out["provider_usage_and_outcomes"]["prospect_outcome_attribution"]
            ["classification_calls_today"],1
        )
        self.assertFalse(out["safety"]["auto_send"])


if __name__=="__main__":
    unittest.main()
