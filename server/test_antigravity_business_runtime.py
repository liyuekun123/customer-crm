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

    def test_all_nine_native_research_task_contracts_and_receipts(self):
        from antigravity_research_transport import ResearchResult
        context={**self.context,"contact":{"name":"Synthetic","email":"fixture@example.invalid"},
            "luoke_business_context":{"customer_copy_policy":{"mandatory":True}},
            "strategy":{"intro_product_categories_only":False},"allowed_products":["AO-1010"]}
        scope={"allowed_hosts":["www.iana.org"],"search_queries":["IANA","Example Domains"],
               "dynamic_queries":True,"max_searches":1,"max_reads":1}
        tasks=[task for task in sorted(T.TASKS) if B.RESEARCH.enabled(task)]
        self.assertEqual(len(tasks),9)
        with patch.object(N.QEV,"require_provider_context"),patch.object(T,"run_assignment") as sealed:
            for task in tasks:
                with self.subTest(task=task):
                    prepared=N.prepare_research(task,"research-fixture",context,scope=scope)
                    self.assertEqual(prepared.schema,A._codex_schema(task))
                    self.assertIn("mcp_lanjing_public_read_public_original",prepared.prompt)
                    self.assertNotIn("No tools, live search or filesystem access",prepared.prompt)
                    self.assertEqual(prepared.research_scope,scope)
                    data=fixture(prepared.schema)
                    if "research" in data:
                        data["research"]["status"]="not_needed"
                    reply=T.AgentResult(data,"fixture-session",self.reply.usage,1,P.NEON_MODEL)
                    outcome=ResearchResult(reply,0,0,(),0,0)
                    with patch.object(B.RESEARCH_TRANSPORT,"run_isolated",return_value=outcome) as run:
                        result,meta=self.run_task(prepared)
                        again,cached=self.run_task(prepared)
                        self.assertEqual(result,data)
                        self.assertEqual(again,result)
                        self.assertEqual(meta["research_activity"]["read_attempts"],0)
                        self.assertEqual(meta["receipt_id"],cached["receipt_id"])
                        self.assertFalse(cached["new_provider_call"])
                        run.assert_called_once()
            sealed.assert_not_called()

    def test_research_scope_and_original_claim_binding(self):
        from antigravity_research_transport import ResearchResult
        scope={"allowed_hosts":["www.iana.org"],"search_queries":["IANA","Example Domains"],
               "dynamic_queries":True,"max_searches":1,"max_reads":1}
        ctx={**self.context,"contact":{"name":"Synthetic","email":"fixture@example.invalid"},
            "luoke_business_context":{"customer_copy_policy":{"mandatory":True}}}
        task="discover_procurement_contacts_v1"
        with patch.object(N.QEV,"require_provider_context"):
            with self.assertRaises(T.AgentError):
                N.prepare_research(task,"budget",{**ctx,"remaining_source_attempts":0},scope=scope)
            prepared=N.prepare_research(task,"original",ctx,scope=scope)
        url="https://www.iana.org/help/example-domains"
        original={"status":"opened_original","url":url,"final_url":url,"fetched_at":"fixture",
                  "body_sha256":"a"*64,"excerpt":"Literal original. More.", "truncated":False}
        data=fixture(prepared.schema)
        data["research"]["sources"]=[{"url":url,"title":"Original","excerpt":"Literal original.","finding":"fixture"}]
        reply=T.AgentResult(data,"fixture-session",self.reply.usage,1,P.NEON_MODEL)
        with patch.object(B.RESEARCH_TRANSPORT,"run_isolated",return_value=ResearchResult(reply,1,1,(original,),1,1)) as run:
            result,meta=self.run_task(prepared)
            self.assertEqual(meta["research_activity"]["reads"],1)
            self.assertNotIn("excerpt",meta["research_activity"]["originals"][0])
            self.run_task(prepared)
            run.assert_called_once()
        with patch.object(N.QEV,"require_provider_context"):
            other=N.prepare_research(task,"unbound",ctx,scope=scope)
        data["research"]["sources"][0]["excerpt"]="Invented claim."
        with patch.object(B.RESEARCH_TRANSPORT,"run_isolated",return_value=ResearchResult(reply,1,1,(original,),1,1)) as run:
            for _ in range(2):
                with self.assertRaises(A.ProviderResultUncertain):self.run_task(other)
            run.assert_called_once()
        # Multiple verbatim segments joined by '...' from the opened page are accepted,
        # while any ungrounded segment still triggers ProviderResultUncertain.
        with patch.object(N.QEV,"require_provider_context"):
            ellipsed_ok=N.prepare_research(task,"ellipsed-ok",ctx,scope=scope)
            ellipsed_bad=N.prepare_research(task,"ellipsed-bad",ctx,scope=scope)
        multi_orig={**original,"excerpt":"First verified section on homepage. Middle filler text. Second verified section here."}
        data["research"]["sources"][0]={"url":url.rstrip("/"),"title":"Original",
            "excerpt":"First verified section on homepage. ... Second verified section here.","finding":"fixture"}
        reply_ok=T.AgentResult(data,"fixture-session",self.reply.usage,1,P.NEON_MODEL)
        with patch.object(B.RESEARCH_TRANSPORT,"run_isolated",return_value=ResearchResult(reply_ok,1,1,(multi_orig,),1,1)):
            res,_=self.run_task(ellipsed_ok)
            self.assertEqual(res["research"]["sources"][0]["title"],"Original")
        bad_data=fixture(ellipsed_bad.schema)
        bad_data["research"]["sources"]=[{"url":url,"title":"Original",
            "excerpt":"First verified section on homepage. ... Invented segment.","finding":"fixture"}]
        reply_bad=T.AgentResult(bad_data,"fixture-session",self.reply.usage,1,P.NEON_MODEL)
        with patch.object(B.RESEARCH_TRANSPORT,"run_isolated",return_value=ResearchResult(reply_bad,1,1,(multi_orig,),1,1)):
            with self.assertRaises(A.ProviderResultUncertain):self.run_task(ellipsed_bad)

    def test_upstream_resource_refusal_waits_without_replaying_or_switching(self):
        from antigravity_agent_transport import AgentError
        with patch.object(T,"run_assignment",side_effect=AgentError("agent_upstream_resource_exhausted",started=True)) as run:
            with self.assertRaises(A.ProviderResultUncertain):self.run_task()
            with self.assertRaises(A.ProviderResultUncertain):self.run_task()
            run.assert_called_once()
        state=G.circuit_state(self.quota)
        self.assertTrue(state["paused"])

    def test_session_preview_is_receipt_bound_and_non_destructive(self):
        import antigravity_session_maintenance as S
        from dataclasses import replace
        from pathlib import Path
        cid="12345678-1234-1234-1234-123456789abc"
        with patch.object(T,"run_assignment",return_value=replace(self.reply,conversation_id=cid)):
            _,meta=self.run_task()
        with patch.object(S,"_run",return_value=(0,"Would delete 1 conversation "+cid)) as cli:
            out=S.preview(self.settings,meta["receipt_id"],executable=Path("/usr/bin/true"))
            self.assertTrue(out["matched_exactly_one"])
            self.assertTrue(out["dry_run_only"])
            cli.assert_called_once_with(Path("/usr/bin/true"),["--dry-run",cid])
            with self.assertRaises(A.ProviderResultUncertain):
                S.preview(self.settings,"0"*20,executable=Path("/usr/bin/true"))
            cli.assert_called_once()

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

    def test_dual_lane_concurrency_allows_research_and_interactive_together(self):
        with B.lane_slot(self.quota,task_name="classify_prospect_relevance_v1",wait_seconds=0) as r_lane:
            self.assertEqual(r_lane,"research")
            with B.lane_slot(self.quota,task_name="generate_customer_followup_v1",wait_seconds=0) as i_lane:
                self.assertEqual(i_lane,"interactive")
                with B.lane_slot(self.quota,task_name="generate_initial_outreach_v1",wait_seconds=0) as i_lane2:
                    self.assertEqual(i_lane2,"interactive")
                    with self.assertRaises(B.G.QuotaAdmissionPaused):
                        with B.lane_slot(self.quota,task_name="analyze_customer_reply_v1",wait_seconds=0):
                            pass
                    with self.assertRaises(B.G.QuotaAdmissionPaused):
                        with B.singleflight(self.quota):
                            pass
            with self.assertRaises(B.G.QuotaAdmissionPaused):
                with B.lane_slot(self.quota,task_name="research_prospect_business_v2",wait_seconds=0):
                    pass


if __name__=="__main__":
    unittest.main()
