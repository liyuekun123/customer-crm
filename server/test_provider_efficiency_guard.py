"""No live provider, mail, or business database access."""
import datetime as dt
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import email_ai_provider as AIP
import provider_efficiency_guard as G


class ProviderSpendGuardTests(unittest.TestCase):
    def setUp(self):
        self.folder=tempfile.TemporaryDirectory(prefix="provider-guard-")
        self.addCleanup(self.folder.cleanup)
        self.settings=Path(self.folder.name)/"email_settings.json"
        p=patch.object(AIP,"RUNTIME_SETTINGS_PATH",self.settings)
        p.start();self.addCleanup(p.stop)

    def test_subscription_reset_is_parsed_and_persists_between_checks(self):
        now=dt.datetime(2026,10,27,18,57,tzinfo=G.SHANGHAI)
        msg="You've hit your usage limit. Upgrade to Pro or try again at 7:20 PM."
        self.assertTrue(G.exhausted(msg))
        self.assertTrue(G.trip(self.settings,msg,now=now))
        self.assertEqual(G.circuit_state(self.settings,now=now)["until"],
                         "2026-10-27T19:20:00+08:00")
        self.assertTrue(G.circuit_state(self.settings,now=now)["paused"])
        self.assertTrue(G.circuit_state(self.settings,now=now+dt.timedelta(minutes=24))["paused"])
        self.assertEqual(G.circuit_state(self.settings,now=now+dt.timedelta(minutes=25))["phase"],"half_open")
        self.assertFalse(AIP._is_retryable_initial_provider_error(AIP.EmailAIError(msg)))

    def test_quota_failure_opens_circuit_and_next_request_does_not_spawn(self):
        real_mode=AIP.MODE
        with patch.object(AIP,"MODE","codex"),\
             patch.object(AIP,"CODEX_BIN","/bin/echo"),\
             patch.object(AIP,"CODEX_CWD",self.folder.name),\
             patch.object(AIP,"resolve_codex_bin",return_value="/bin/echo"),\
             patch.object(AIP,"require_provider_enabled",return_value=None),\
             patch.object(AIP,"_persist_provider_call_audit",return_value=True),\
             patch.object(AIP.subprocess,"run",return_value=SimpleNamespace(
                 returncode=1,stderr="ERROR: You've hit your usage limit. "
                                     "Try again at 7:20 PM")) as run:
            with self.assertRaisesRegex(AIP.EmailAIError,"usage limit"):
                AIP._codex_request("classify_prospect_relevance_v1",
                                   "test-triage",{"prospect":{"company_name":"Synthetic"}})
            self.assertEqual(run.call_count,1)
            self.assertTrue(G.circuit_state(self.settings)["paused"])
            with self.assertRaises(AIP.ProviderPausedError):
                AIP._codex_request("classify_prospect_relevance_v1",
                                   "test-triage",{"prospect":{"company_name":"Synthetic"}})
            self.assertEqual(run.call_count,1)
        self.assertEqual(real_mode,AIP.MODE)

    def test_identical_rejection_blocks_until_source_or_policy_changes(self):
        c=sqlite3.connect(":memory:");c.row_factory=sqlite3.Row
        try:
            old=G.evidence_digest({"id":"CUS-S","updated_at":"a"},
                 {"id":"CON-X"}, {"events":["evidence a"]},prompt_version="v1")
            self.assertTrue(G.can_attempt(c,"CUS-S",old))
            G.mark(c,"CUS-S",old,"provider_copy_rejected",
                   reason="repeated_completed_referral")
            self.assertFalse(G.can_attempt(c,"CUS-S",old))
            row=c.execute("SELECT last_outcome,reason,rejected_count "
                          "FROM provider_copy_yield").fetchone()
            self.assertEqual(row["reason"],"repeated_completed_referral")
            self.assertEqual(row["rejected_count"],1)
            changed=G.evidence_digest({"id":"CUS-S","updated_at":"a"},
                 {"id":"CON-X"}, {"events":["new incoming referral"]},
                 prompt_version="v1")
            self.assertTrue(G.can_attempt(c,"CUS-S",changed))
            G.mark(c,"CUS-S",changed,"draft_created")
            self.assertEqual(c.execute(
                "SELECT drafted_count FROM provider_copy_yield").fetchone()[0],1)
        finally:c.close()

    def test_provider_failure_has_cooldown_not_permanent_block(self):
        c=sqlite3.connect(":memory:");c.row_factory=sqlite3.Row
        try:
            G.mark(c,"CUS-S","hash1","provider_error",
                   now="2026-10-27 18:00:00")
            self.assertFalse(G.can_attempt(c,"CUS-S","hash1",
                                           now="2026-10-27 18:10:00"))
            self.assertTrue(G.can_attempt(c,"CUS-S","hash1",
                                          now="2026-10-27 18:31:00"))
        finally:c.close()

    def test_source_backed_skills_keep_core_and_original_specialist_policy(self):
        route={"task_name":"generate_initial_outreach_v1",
               "skills":["luoke_crm_maintain","foreign_trade_expert",
                         "contact_research","chemical_technical_expert"]}
        body,manifests=AIP._load_routed_skills(route)
        self.assertLess(len(body.encode()),35000)
        self.assertIn("Lanjing is an independent",body)
        self.assertIn("Never invent contacts",body)
        self.assertIn("先过外贸专家门禁",body)
        self.assertIn("澜晶初次开发",body)
        self.assertIn("Pre-Outreach Contact Recheck",body)
        self.assertEqual(len(manifests),5)
        self.assertTrue(all(m["source_backed_sections"] for m in manifests))
        self.assertTrue(all(m["source_sha256"] and m["selected_sections"]
                            for m in manifests))
        self.assertGreater(manifests[0]["source_bytes"],manifests[0]["bytes"])

    def test_obsolete_connection_failure_one_bounded_retry_not_fact_bypass(self):
        c=sqlite3.connect(":memory:");c.row_factory=sqlite3.Row
        try:
            digest="known-synthetic-digest"
            G.mark(c,"CUS-S",digest,"approval_policy",
                   reason=G.RETIRED_TECHNICAL_APPROVAL_ERROR,
                   now="2026-11-22 12:00:00")
            row=c.execute("SELECT * FROM provider_copy_yield").fetchone()
            self.assertFalse(G.attempt_allowed_for_row(row,digest,
                             now="2026-11-22 17:59:59"))
            self.assertTrue(G.attempt_allowed_for_row(row,digest,
                            now="2026-11-22 18:00:00"))
            self.assertTrue(G.can_attempt(c,"CUS-S",digest,
                            now="2026-11-22 18:00:00"))
            G.mark(c,"CUS-S",digest,"approval_policy",
                   reason=G.RETIRED_TECHNICAL_APPROVAL_ERROR,
                   now="2026-11-22 18:00:00")
            self.assertFalse(G.can_attempt(c,"CUS-S",digest,
                             now="2026-11-23 18:00:00"))
            G.mark(c,"CUS-S",digest,"provider_copy_rejected",
                   reason="asserted_unverified_customer_demand",
                   now="2026-11-24 12:00:00")
            self.assertFalse(G.can_attempt(c,"CUS-S",digest,
                             now="2026-11-27 12:00:00"))
            self.assertTrue(G.can_attempt(c,"CUS-S","new-evidence-digest"))
        finally:c.close()

    def test_retired_lexical_buyer_label_can_recover_only_once(self):
        c=sqlite3.connect(":memory:");c.row_factory=sqlite3.Row
        try:
            G.mark(c,"CUS-S","same-input","provider_copy_rejected",
                   reason=G.RETIRED_LEXICAL_BUYER_ERROR,
                   task_name="generate_initial_outreach_v1:central_copy_gate",
                   now="2026-11-19 09:00:00")
            self.assertTrue(G.can_attempt(c,"CUS-S","same-input",
                task_name="generate_initial_outreach_v1:central_copy_gate",
                now="2026-11-23 10:00:00"))
            G.mark(c,"CUS-S","same-input","provider_copy_rejected",
                   reason=G.RETIRED_LEXICAL_BUYER_ERROR,
                   task_name="generate_initial_outreach_v1:central_copy_gate",
                   now="2026-11-23 10:00:00")
            self.assertFalse(G.can_attempt(c,"CUS-S","same-input",
                task_name="generate_initial_outreach_v1:central_copy_gate",
                now="2026-11-24 10:00:00"))
        finally:c.close()

    def test_skill_revision_change_unblocks_identical_rejected_copy(self):
        c=sqlite3.connect(":memory:");c.row_factory=sqlite3.Row
        try:
            kwargs=dict(prompt_version="v1",model="gpt-mock")
            before=G.evidence_digest({"id":"CUS-S"},{"id":"CON-S"},
                  {"history":["same"]},skill_source_revision="rev1",**kwargs)
            after=G.evidence_digest({"id":"CUS-S"},{"id":"CON-S"},
                  {"history":["same"]},skill_source_revision="rev2",**kwargs)
            G.mark(c,"CUS-S",before,"provider_copy_rejected",
                   reason="previous_source_rule_rejected")
            self.assertFalse(G.can_attempt(c,"CUS-S",before))
            self.assertTrue(G.can_attempt(c,"CUS-S",after))
        finally:c.close()

    def test_metrics_zero_token_claim_and_customer_attribution(self):
        c=sqlite3.connect(":memory:");c.row_factory=sqlite3.Row
        try:
            c.executescript("""
                CREATE TABLE provider_call_audit(
                  customer_id TEXT,task_name TEXT,status TEXT,started_at TEXT);
                CREATE TABLE email_outbox(
                  customer_id TEXT,created_at TEXT,ai_provider TEXT,status TEXT);
                INSERT INTO provider_call_audit VALUES(
                   'CUS-S','generate_initial_outreach_v1','completed','2026-10-27 12:00:00');
                INSERT INTO email_outbox VALUES(
                   'CUS-S','2026-10-27 12:03:00','codex','awaiting_approval');
            """)
            report=G.summary(c,since="2026-10-27",limit=10)
            self.assertEqual(report["by_customer"][0]["calls"],1)
            self.assertEqual(report["by_customer"][0]["ai_drafts_created"],1)
            self.assertFalse(report["exact_tokens_available"])
        finally:c.close()


if __name__=="__main__":
    unittest.main()
