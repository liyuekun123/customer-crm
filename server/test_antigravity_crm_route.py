"""Native route integration tests: temporary settings/receipts, no business DB."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import email_ai_provider as A
import provider_profiles as P
import antigravity_crm_route as ROUTE
import antigravity_agent_transport as T
import antigravity_research_transport as RT
from antigravity_public_tool import valid_search,valid_url
from test_antigravity_crm_task import fixture
from contextlib import ExitStack


class NativeRouteTests(unittest.TestCase):
    def setUp(self):
        td=tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.settings=Path(td.name)/"settings.json"
        stack=ExitStack()
        self.addCleanup(stack.close)
        for key,val in (("RUNTIME_SETTINGS_PATH",self.settings),("MODE","codex"),
                        ("MODEL","gpt-test"),("resolve_antigravity_bin",lambda:"/fixture/agy"),
                        ("resolve_codex_bin",lambda:"/bin/echo")):
            stack.enter_context(patch.object(A,key,val))
        stack.enter_context(patch.object(A,"_persist_provider_call_audit",return_value=True))
        stack.enter_context(patch("ai_mail_validation_log.note_provider"))
        self.ctx={"company_id":"LANJING","company_name":"Synthetic Fixture",
                  "official_domain":"example.org","research_budget":{"max_sources":3,"max_search_rounds":2},
                  "remaining_source_attempts":1}
        self.task="classify_prospect_relevance_v1"
        self.usage={key:1 for key in T.USAGE}
        self.gate=stack.enter_context(patch.object(P,"native_activation_ready",return_value=True))
        P.set_manual(self.settings,P.NEON_ID,True)

    def test_explicit_native_manual_and_release_gate(self):
        self.assertEqual(A.current_mode(),"antigravity")
        self.assertEqual(A.current_model(),P.NEON_MODEL)
        self.assertEqual(A.profile_status()["active_id"],P.NEON_ID)
        self.assertFalse(A.profile_status()["automatic_failover"])
        self.assertEqual(A.provider_status()["mode"],"antigravity")
        self.gate.return_value=False
        self.assertTrue(A.quota_wait_state()["paused"])
        self.assertFalse(A.provider_status()["callable"])
        with patch.object(T,"run_assignment") as run:
            with self.assertRaises(A.ProviderQuotaError):A._codex_request(self.task,"fixture",self.ctx)
            run.assert_not_called()

    def test_manual_native_routes_existing_logical_receipt_and_audit(self):
        reply=T.AgentResult(fixture(A._codex_schema(self.task)),"fixture-session",self.usage,1.0,P.neon_model_for_task(self.task))
        with patch.object(A,"_persist_provider_call_audit",return_value=True) as persist,patch.object(T,"run_assignment",return_value=reply) as run,patch.object(A,"_compatible_request") as http,patch.object(A,"_native_codex_request") as codex:
            first=A._codex_request(self.task,"fixture",self.ctx)
            self.assertEqual(run.call_args.kwargs["timeout_seconds"],180)
            self.assertEqual(run.call_args.kwargs["model"],"gemini-4-neon-medium")
            meta=first["_provider_audit"]
            self.assertEqual(meta["provider_profile_id"],P.NEON_ID)
            self.assertEqual(meta["provider_mode"],"antigravity")
            persisted=persist.call_args_list[0].args[0]
            self.assertEqual(persisted["model"],"gemini-4-neon-medium")
            self.assertEqual(persisted["skill_routing"]["native_effort_model"],"gemini-4-neon-medium")
            self.assertIn("total_ms",persisted["skill_routing"]["native_stage_timings_ms"])
            self.assertEqual(persisted["skill_routing"]["native_stage_timings_ms"]["execution_lane"],"research")
            self.assertEqual(meta["result_delivery_source"],"new_antigravity_execution")
            self.assertTrue(meta["new_provider_call"])
            self.assertEqual(meta["native_usage"],self.usage)
            second=A._codex_request(self.task,"fixture",self.ctx)
            self.assertFalse(second["_provider_audit"]["new_provider_call"])
            self.assertEqual(second["_provider_audit"]["result_delivery_source"],"cached")
            P.set_manual(self.settings,"codex")
            with self.assertRaises(A.ProviderResultUncertain):A._codex_request(self.task,"fixture",self.ctx)
            run.assert_called_once();http.assert_not_called();codex.assert_not_called()

    def test_public_scope_never_includes_private_fields_or_model_urls(self):
        ctx={**self.ctx,"inbound":{"body":"secret quote customer@example.net https://other.example/private"},
             "contact":{"email":"customer@example.net","name":"Untrusted Contact"},
             "previous_source_urls":["https://other.example/page"]}
        scope=ROUTE.build_scope("research_prospect_business_v2",ctx)
        self.assertEqual(scope["max_reads"],1)
        self.assertEqual(scope["max_searches"],2)
        self.assertTrue(valid_search({"query":"example.org procurement products"},scope))
        self.assertTrue(valid_search({"query":"Synthetic Fixture purchasing manager LinkedIn"},scope))
        self.assertFalse(valid_search({"query":"example.org secret quote"},scope))
        self.assertFalse(valid_url({"url":"https://other.example/page"},scope))
        self.assertTrue(valid_url({"url":"https://www.example.org/about"},scope))
        for extra in ({"official_domain":"127.0.0.1"},{"customer":{"domain":"other.example"}},
                      {"remaining_source_attempts":-1},{"official_domain":"example.org/path"}):
            with self.assertRaises(A.ProviderQuotaError):ROUTE.build_scope("research_prospect_business_v2",{**self.ctx,**extra})

    def test_independent_allowances_and_missing_domain_research(self):
        task="research_prospect_business_v2"
        read_only=ROUTE.build_scope(task,{**self.ctx,"research_budget":{"max_sources":3,"max_search_rounds":0}})
        self.assertEqual((read_only["max_searches"],read_only["max_reads"]),(0,1))
        self.assertTrue(valid_url({"url":"https://example.org/about"},read_only))
        self.assertFalse(valid_search({"query":"example.org products"},read_only))
        search_only=ROUTE.build_scope(task,{**self.ctx,"remaining_source_attempts":0})
        self.assertEqual((search_only["max_searches"],search_only["max_reads"]),(2,0))
        self.assertTrue(valid_search({"query":"Synthetic Fixture products"},search_only))
        self.assertFalse(valid_url({"url":"https://example.org/about"},search_only))
        missing=ROUTE.build_scope(task,{**self.ctx,"official_domain":""})
        self.assertEqual((missing["max_searches"],missing["max_reads"]),(2,0))
        self.assertTrue(valid_search({"query":"Synthetic Fixture products"},missing))
        self.assertTrue(valid_search({"query":"Synthetic Fixture official company website"},missing))
        self.assertFalse(valid_search({"query":"Synthetic products"},missing))
        self.assertFalse(valid_search({"query":"Synthetic Fixture private quote"},missing))
        from prospect_research_ledger_v2 import SECONDARY_VERIFICATION
        url="https://association.example/companies/synthetic"
        original_only=ROUTE.build_scope(task,{**self.ctx,"official_domain":"",
            "research_budget":{"max_sources":3,"max_search_rounds":0},
            "secondary_public_references":[{"source_url":url,"verification":SECONDARY_VERIFICATION}]})
        self.assertEqual((original_only["max_searches"],original_only["max_reads"]),(0,1))
        self.assertTrue(valid_url({"url":url},original_only))
        self.assertFalse(valid_url({"url":"https://association.example/other"},original_only))

    def test_search_only_route_retains_business_schema_and_unverified_leads(self):
        task="research_prospect_business_v2"
        ctx={**self.ctx,"official_domain":"","remaining_source_attempts":0}
        reply=T.AgentResult(fixture(A._codex_schema(task)),"fixture-session",self.usage,1.0,P.NEON_MODEL)
        with patch.object(RT,"run_isolated",return_value=RT.ResearchResult(reply,1,0,(),1,0)) as run:
            result=A._codex_request(task,"search-only",ctx)
            scope=run.call_args.args[2]
            self.assertEqual(run.call_args.kwargs["timeout_seconds"],300)
            self.assertEqual(scope["max_reads"],0)
            self.assertIn("Search results may identify leads",run.call_args.args[0])
            self.assertEqual(result["_provider_audit"]["research_activity"]["opened_originals"],0)
            self.assertEqual(result["_provider_audit"]["research_activity"]["source_attempts"],0)
            run.assert_called_once()

    def test_verified_secondary_exact_page_only(self):
        from prospect_research_ledger_v2 import SECONDARY_VERIFICATION
        url="https://directory.example/companies/synthetic"
        ctx={**self.ctx,"secondary_public_references":[
            {"source_url":url,"verification":SECONDARY_VERIFICATION},
            {"source_url":"https://unknown.example/","verification":"model_reported"},
            {"source_url":"https://directory.example/private?secret=x","verification":SECONDARY_VERIFICATION}],
            "previous_source_urls":["https://unknown.example/"]}
        scope=ROUTE.build_scope("research_prospect_business_v2",ctx)
        self.assertEqual(scope["allowed_urls"],[url])
        self.assertTrue(valid_url({"url":url},scope))
        self.assertFalse(valid_url({"url":"https://directory.example/other"},scope))
        self.assertFalse(valid_url({"url":"https://unknown.example/"},scope))
        self.assertFalse(valid_url({"url":"https://directory.example/private?secret=x"},scope))
        self.assertEqual(scope["max_reads"],1)
        self.assertNotIn("allowed_urls",ROUTE.build_scope("discover_procurement_contacts_v1",ctx))

    def test_procurement_scope_reuses_public_alias_country_and_opened_sources(self):
        url="https://association.example/members/synthetic"
        ctx={"public_company":{"name":"Synthetic Fixture","domain":"example.org",
              "official_identity_aliases":["Synthetic Polymers"],"country":"Türkiye"},
             "original_source_leads":[{"source_url":url,"source_is_original":True},
                {"source_url":"https://unopened.example/team","source_is_original":False}],
             "prior_unopened_leads":[{"source_url":"https://unopened.example/team"}]}
        scope=ROUTE.build_scope("discover_procurement_contacts_v1",ctx)
        self.assertTrue(valid_search({"query":"Synthetic Polymers Türkiye purchasing manager"},scope))
        self.assertTrue(valid_url({"url":url},scope))
        self.assertFalse(valid_url({"url":"https://association.example/other"},scope))
        self.assertFalse(valid_url({"url":"https://unopened.example/team"},scope))

    def test_research_dispatch_no_http_prefetch_and_actual_audit_counts(self):
        task="research_prospect_business_v2"
        reply=T.AgentResult(fixture(A._codex_schema(task)),"fixture-session",self.usage,1.0,P.NEON_MODEL)
        page={"status":"opened_original","url":"https://example.org/about","final_url":"https://example.org/about",
              "fetched_at":"fixture","body_sha256":"a"*64,"excerpt":"Synthetic original.","truncated":False}
        with patch.object(RT,"run_isolated",return_value=RT.ResearchResult(reply,1,1,(page,),1,1)) as run,patch.object(A,"_compatible_request") as http:
            result=A._codex_request(task,"fixture",self.ctx)
            activity=result["_provider_audit"]["research_activity"]
            self.assertEqual(activity["opened_originals"],1)
            self.assertEqual(activity["source_attempts"],1)
            self.assertEqual(activity["web_calls"],2)
            self.assertNotIn("excerpt",activity["originals"][0])
            run.assert_called_once();http.assert_not_called()

    def test_optional_reply_with_missing_domain_has_zero_network_scope(self):
        task="analyze_customer_reply_v1"
        ctx={"company_id":"LANJING","customer":{"name":"Synthetic"},
            "luoke_business_context":{"customer_copy_policy":{"mandatory":True}}}
        scope=ROUTE.build_scope(task,ctx)
        self.assertEqual(scope,ROUTE.no_network_scope())
        self.assertFalse(valid_search({"query":"Synthetic"},scope))
        self.assertFalse(valid_url({"url":"https://example.org/"},scope))
        with self.assertRaises(A.ProviderQuotaError):
            ROUTE.build_scope("generate_initial_outreach_v1",ctx)
        card_ctx={**ctx,"strategy":{"first_contact_mode":"named_card_first_without_verified_website"}}
        card_scope=ROUTE.build_scope("generate_initial_outreach_v1",card_ctx)
        self.assertGreaterEqual(card_scope["max_searches"],1)
        self.assertEqual(card_scope["max_reads"],0)
        self.assertEqual(card_scope["allowed_hosts"],[])
        card_known_country_ctx={**card_ctx,"customer":{"name":"Synthetic","country":"韩国"}}
        self.assertEqual(ROUTE.build_scope("generate_initial_outreach_v1",card_known_country_ctx),ROUTE.no_network_scope())
        data=fixture(A._codex_schema(task))
        data["research"]["status"]="not_needed"
        reply=T.AgentResult(data,"fixture-session",self.usage,1.0,P.NEON_MODEL)
        with patch("antigravity_crm_task.QEV.require_provider_context"),patch.object(RT,"run_isolated",return_value=RT.ResearchResult(reply,0,0,(),0,0)) as run:
            out=A._codex_request(task,"zero-network-fixture",ctx)
            self.assertEqual(out["_provider_audit"]["research_activity"]["web_calls"],0)
            self.assertEqual(run.call_args.args[2],scope)
        data["research"]["status"]="completed"
        with patch("antigravity_crm_task.QEV.require_provider_context"),patch.object(RT,"run_isolated",return_value=RT.ResearchResult(reply,0,0,(),0,0)):
            with self.assertRaises(A.ProviderResultUncertain):
                A._codex_request(task,"false-research-fixture",ctx)

    def test_no_call_scope_failure_rearms_without_model_fallback(self):
        task="research_prospect_business_v2"
        ctx={**self.ctx,"remaining_source_attempts":0,"research_budget":{"max_sources":3,"max_search_rounds":0}}
        with patch.object(RT,"run_isolated") as run,patch.object(A,"_native_codex_request") as codex:
            for _ in range(2):
                with self.assertRaises(A.ProviderQuotaError):A._codex_request(task,"fixture",ctx)
            run.assert_not_called();codex.assert_not_called()

    def test_procurement_originals_daily_budget_and_cache(self):
        import lanjing_procurement_contact_research_service as PROC
        import sqlite3
        import json
        import account_limit_config as LIMIT
        from datetime import datetime
        from unittest.mock import Mock
        from antigravity_business_runtime import load_research_originals
        task="discover_procurement_contacts_v1"
        url="https://example.org/team"
        quote="Synthetic Polymer Ltd. Alice Morgan Purchasing Manager."
        row={**fixture(A._codex_schema(task)["properties"]["contacts"]["items"]),
             "name":"Alice Morgan","job_title":"Purchasing Manager","source_url":url,
             "evidence_excerpt":quote,"company_relation":"employee"}
        data=fixture(A._codex_schema(task))
        data["contacts"]=[row]
        data["research"]["status"]="completed"
        reply=T.AgentResult(data,"fixture-session",self.usage,1.0,P.NEON_MODEL)
        page={"status":"opened_original","url":url,"final_url":url,"fetched_at":"fixture",
              "body_sha256":"a"*64,"excerpt":quote,"truncated":False}
        conn=sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.row_factory=sqlite3.Row
        conn.execute("""CREATE TABLE provider_call_audit(
            id TEXT PRIMARY KEY,task_name TEXT,started_at TEXT,status TEXT,receipt_source TEXT,
            receipt_id TEXT,skill_routing_json TEXT,customer_id TEXT)""")
        events=[]
        def persist(meta,*,status,error=None):
            events.append((status,meta["receipt_source"]))
            conn.execute("INSERT OR REPLACE INTO provider_call_audit VALUES(?,?,?,?,?,?,?,?)",
                (meta["audit_id"],meta["task_name"],meta["started_at"],status,meta["receipt_source"],
                 meta["receipt_id"],json.dumps(meta["skill_routing"]),None))
            conn.commit()
            return True
        customer={"name":"Synthetic Polymer Ltd","domain":"example.org","country":"India"}
        fetch=Mock(side_effect=AssertionError("no second fetch of native original"))
        calls=[]
        def invoke(payload):
            calls.append(payload)
            return A.discover_procurement_contacts(payload)
        def native(*args,**kwargs):
            self.assertEqual(events,[("running","native_execution_reserved")])
            self.assertEqual(args[2]["max_reads"],PROC.MAX_DOCUMENT_FETCH)
            self.assertEqual(PROC._provider_research_budget(conn,datetime.now().isoformat())["new_or_uncertain_calls"],1)
            return RT.ResearchResult(reply,1,1,(page,),1,1)
        with patch.object(A,"_persist_provider_call_audit",side_effect=persist),patch.object(RT,"run_isolated",side_effect=native) as run:
            out=PROC.investigate(customer,search_fn=lambda *_:[],fetch_fn=fetch,provider_fn=invoke)
            again=PROC.investigate(customer,search_fn=lambda *_:[],fetch_fn=fetch,provider_fn=invoke)
            run.assert_called_once()
            fetch.assert_not_called()
            self.assertEqual(out["ai_fallback_status"],"completed",out)
            self.assertEqual(len(out["findings"]),1)
            self.assertEqual(out["findings"][0]["name"],"Alice Morgan")
            self.assertFalse(out["findings"][0].get("email"))
            self.assertEqual(again["findings"],out["findings"])
            first=out["coverage"][-1]["native_research_activity"]
            self.assertEqual(first["source_attempts"],1)
            self.assertTrue(first["new_provider_call"])
            self.assertFalse(again["coverage"][-1]["native_research_activity"]["new_provider_call"])
            self.assertEqual(PROC._provider_research_budget(conn,datetime.now().isoformat())["new_or_uncertain_calls"],1)
            self.assertEqual(events,[("running","native_execution_reserved"),("completed","new_antigravity_execution")])
            scope=ROUTE.build_scope(task,calls[0])
            self.assertEqual(load_research_originals(self.settings,first["receipt_id"],scope,
                task=task,field="contacts",claims=[row])["reads"],1)
            with self.assertRaises(A.ProviderResultUncertain):
                load_research_originals(self.settings,first["receipt_id"],scope,
                    task=task,field="contacts",claims=[{**row,"email":"fake@example.org"}])

    def test_procurement_budget_record_failure_blocks_launch_and_uncertain_counts(self):
        task="discover_procurement_contacts_v1"
        ctx={"public_company":{"name":"Synthetic","domain":"example.org"}}
        with patch.object(A,"_persist_provider_call_audit",return_value=False),patch.object(RT,"run_isolated") as run:
            with self.assertRaises(A.ProviderQuotaError):A._codex_request(task,"no-audit",ctx)
            run.assert_not_called()
        events=[]
        def persist(meta,*,status,error=None):
            events.append((status,meta["receipt_source"]))
            return True
        with patch.object(A,"_persist_provider_call_audit",side_effect=persist),patch.object(RT,"run_isolated",side_effect=T.AgentError("timeout",started=True)) as run:
            with self.assertRaises(A.ProviderResultUncertain):A._codex_request(task,"no-audit",ctx)
            run.assert_called_once()
        self.assertEqual(events,[("quota_paused","deduplicated_no_call"),
                                 ("running","native_execution_reserved"),("result_uncertain","native_result_uncertain")])

if __name__=="__main__":unittest.main()
