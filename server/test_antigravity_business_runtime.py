"""A08 real receipt/lock tests; synthetic model replies, no CRM DB writes."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import antigravity_business_runtime as B
import antigravity_crm_task as N
import antigravity_agent_transport as T
import email_ai_provider as A
import provider_efficiency_guard as G
import provider_profiles as P
from test_antigravity_crm_task import fixture


class NativeAdmissionTests(unittest.TestCase):
    def setUp(self):
        td=tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.settings=Path(td.name)/"settings.json"
        for module,name,value in ((A,"RUNTIME_SETTINGS_PATH",self.settings),(A,"MODE","codex")):
            p=patch.object(module,name,value);p.start();self.addCleanup(p.stop)
        self.quota=P.quota_settings(self.settings,P.NEON_PROFILE)
        self.task="classify_prospect_relevance_v1"
        self.context={"company_id":"LANJING","customer":{"name":"Synthetic"},
                      "official_evidence":[]}
        self.prepared=N.prepare(self.task,"fixture-v1",self.context)
        self.reply=T.AgentResult(fixture(self.prepared.schema),"fixture-session",
            {"input_tokens":10,"output_tokens":2,"thinking_tokens":1,"cache_read_tokens":0,"total_tokens":12},
            1.0,P.NEON_MODEL)

    def run_task(self,prepared=None):
        return B.execute_admitted(prepared or self.prepared,settings=self.settings,executable="/fixture/agy")

    def test_receipt_commits_and_reuses_exact_result_with_quota_wait(self):
        with patch.object(T,"run_assignment",return_value=self.reply) as run:
            result,meta=self.run_task()
            self.assertEqual(result,self.reply.result)
            self.assertTrue(meta["new_provider_call"])
            G.trip(self.quota,"quota exhausted")
            cached,again=self.run_task()
            self.assertEqual(cached,result)
            self.assertFalse(again["new_provider_call"])
            self.assertEqual(again["receipt_id"],meta["receipt_id"])
            self.assertEqual(again["usage"],meta["usage"])
            self.assertEqual(again["receipt_source"],"cached")
            run.assert_called_once()
        self.assertEqual(len(list((self.quota.parent/"receipts").glob("*/receipt.json"))),1)

    def test_all_three_semantic_contracts(self):
        with patch.object(N.QEV,"require_provider_context"):
            for task in sorted(T.TASKS):
                if B.RESEARCH.enabled(task):continue
                prepared=N.prepare(task,"fixture-all",self.context)
                reply=T.AgentResult(fixture(prepared.schema),"fixture-session",self.reply.usage,1,P.NEON_MODEL)
                with patch.object(T,"run_assignment",return_value=reply) as run:
                    result,meta=self.run_task(prepared)
                    self.assertEqual(result,reply.result)
                    self.assertEqual(meta["task_name"],task)
                    run.assert_called_once()

    def test_research_not_downgraded(self):
        prepared=N.prepare("research_prospect_business_v2","fixture",self.context)
        with patch.object(T,"run_assignment") as run:
            with self.assertRaises(A.EmailAIError):self.run_task(prepared)
            run.assert_not_called()

    def test_started_timeout_and_bad_schema_never_replayed(self):
        with patch.object(T,"run_assignment",side_effect=T.AgentError("agent_timeout",started=True)) as run:
            for _ in range(2):
                with self.assertRaises(A.ProviderResultUncertain):self.run_task()
            run.assert_called_once()
        prepared=N.prepare(self.task,"different-version",self.context)
        bad=T.AgentResult({},self.reply.conversation_id,self.reply.usage,1,P.NEON_MODEL)
        with patch.object(T,"run_assignment",return_value=bad) as run:
            for _ in range(2):
                with self.assertRaises(A.ProviderResultUncertain):self.run_task(prepared)
            run.assert_called_once()

    def test_busy_lock_is_definitive_no_call_then_manual_recovery(self):
        with patch.object(T,"run_assignment",return_value=self.reply) as run:
            with B.singleflight(self.quota):
                with self.assertRaises(A.ProviderQuotaError):self.run_task()
                run.assert_not_called()
            self.run_task()
            run.assert_called_once()

    def test_unavailable_and_pause(self):
        with patch.object(T,"run_assignment",side_effect=T.AgentError("agent_executable_unavailable",started=False)) as run:
            with self.assertRaises(A.ProviderQuotaError):self.run_task()
            run.assert_called_once()
        with patch.object(T,"run_assignment",return_value=self.reply) as run:
            self.run_task()
            run.assert_called_once()
        A.save_provider_enabled(False)
        with patch.object(T,"run_assignment") as run:
            with self.assertRaises(A.ProviderPausedError):self.run_task()
            run.assert_not_called()

    def test_quota_wait_does_not_call_other_provider(self):
        G.trip(self.quota,"quota exhausted")
        with patch.object(T,"run_assignment") as run,patch.object(A,"_compatible_chat") as http,patch.object(A,"_native_codex_request") as codex:
            with self.assertRaises(A.ProviderQuotaError):self.run_task()
            run.assert_not_called();http.assert_not_called();codex.assert_not_called()

    def test_manual_connectivity_shares_native_execution_lock(self):
        with patch.object(A,"resolve_antigravity_bin",return_value="/fixture/agy"),patch.object(T,"run_assignment") as run:
            with B.singleflight(self.quota):
                result=A.test_saved_profile_connectivity(P.NEON_ID)
                self.assertFalse(result["ok"])
                self.assertEqual(result["kind"],"test_not_executed")
                run.assert_not_called()


if __name__=="__main__":
    unittest.main()
