"""A05 synthetic contracts, no real customers, model calls or CRM DB writes."""
import json
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import antigravity_crm_task as N
import antigravity_agent_transport as T
import email_ai_provider as A
import provider_usage_policy as P
from agent_provider_adapter import validate_value


def fixture(schema):
    if "enum" in schema:return schema["enum"][0]
    kind=schema["type"]
    if kind=="object":return {k:fixture(v) for k,v in schema["properties"].items()
                               if k in schema.get("required",())}
    if kind=="array":return []
    if kind=="string":return ""
    if kind in ("integer","number"):return schema.get("minimum",0)
    if kind=="boolean":return False
    if kind=="null":return None
    raise AssertionError(kind)


class NativeCRMTaskTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.settings=Path(tmp.name)/"settings.json"
        for name,value in (("RUNTIME_SETTINGS_PATH",self.settings),("MODE","codex")):
            mock=patch.object(A,name,value)
            mock.start();self.addCleanup(mock.stop)
        self.ctx={"company_id":"LANJING","customer":{"id":"fixture","name":"Synthetic"},
            "contact":{"id":"fixture","email":"fixture@example.invalid","role":"purchasing"},
            "luoke_business_context":{"customer_copy_policy":{"mandatory":True}},
            "allowed_products":["AO-1010"],"inbound":{"body":"Synthetic buyer asks for AO-1010."},
            "official_evidence":[{"source_url":"https://example.invalid","excerpt":"Synthetic"}],
            "strategy":{"intro_product_categories_only":False}}

    def test_every_allowlisted_task_uses_existing_contract(self):
        self.assertEqual(T.TASKS,set(P.status()["allowed_tasks"]))
        for task in sorted(T.TASKS):
            with self.subTest(task=task),patch.object(N.QEV,"require_provider_context") as qev:
                before=deepcopy(self.ctx)
                prepared=N.prepare(task,"a05-fixture",self.ctx)
                route,bundle,manifests,schema,prompt,version=A._assemble_sealed_provider_task(
                    task,"a05-fixture",deepcopy(self.ctx))
                self.assertEqual(prepared.schema,A._codex_schema(task))
                self.assertEqual(prepared.prompt,prompt)
                self.assertEqual(prepared.skill_route,route)
                self.assertEqual(self.ctx,before)
                self.assertIn("Human approval",prepared.prompt)
                self.assertIn("Synthetic buyer asks for AO-1010.",prepared.prompt)
                self.assertEqual(prepared.research_mode,"crm_supplied_evidence")
                qev.assert_called_once_with(task,self.ctx)
                expected=fixture(prepared.schema)
                validate_value(expected,prepared.schema)
                simulated=T.AgentResult(expected,"synthetic-conversation",
                    {"input_tokens":10,"output_tokens":2,"thinking_tokens":1,
                     "cache_read_tokens":0,"total_tokens":12},1.0,prepared.model)
                with patch.object(T,"run_assignment",return_value=simulated) as call:
                    result,meta=N.execute_isolated(prepared,executable="/synthetic/agy")
                self.assertEqual(result,expected)
                self.assertFalse(meta["production_eligible"])
                self.assertEqual(meta["provider_mode"],"antigravity")
                self.assertEqual(meta["usage"]["total_tokens"],12)
                call.assert_called_once()
                self.assertEqual(call.call_args.args[:3],(task,prompt,schema))

    def test_qev_and_customer_policy_before_assembly(self):
        task="generate_initial_outreach_v1"
        with patch.object(N.QEV,"require_provider_context",side_effect=N.QEV.VerificationBlocked("fixture")):
            with patch.object(A,"_assemble_sealed_provider_task") as assemble:
                with self.assertRaises(N.QEV.VerificationBlocked):N.prepare(task,"v",self.ctx)
                assemble.assert_not_called()
        with patch.object(N.QEV,"require_provider_context"):
            with patch.object(A,"_assemble_sealed_provider_task") as assemble:
                with self.assertRaises(A.EmailAIError):N.prepare(task,"v",{})
                assemble.assert_not_called()

    def test_unknown_and_paused(self):
        with self.assertRaises(P.ProviderUsagePolicyError):N.prepare("send_email","v",{})
        with patch.object(A,"require_provider_enabled",side_effect=A.ProviderPausedError("fixture")):
            with self.assertRaises(A.ProviderPausedError):N.prepare("classify_prospect_relevance_v1","v",{})

    def test_unresolved_reference_fails_before_transport(self):
        ctx={**self.ctx,"full_history":{"_full_reference":"fixture"}}
        with patch.object(N.QEV,"require_provider_context"),patch.object(T,"run_assignment") as call:
            with self.assertRaises(A.EmailAIError):N.prepare("classify_prospect_relevance_v1","v",ctx)
            call.assert_not_called()

    def test_long_authorized_history_is_inline_not_a_local_pointer(self):
        history=[{"body":"Earlier synthetic correspondence "+("x"*10000)+" END "+str(i)}
                 for i in range(12)]
        ctx={**self.ctx,"full_historical_relationship":{
            "chronological_events_most_recent_first":history}}
        task="analyze_customer_reply_v1"
        scope={"allowed_hosts":[],"search_queries":[],"max_searches":0,"max_reads":0}
        with patch.object(N.QEV,"require_provider_context"):
            prepared=N.prepare_research(task,"long-history",ctx,scope=scope)
        for row in history:
            self.assertIn(row["body"],prepared.prompt)
        self.assertGreater(prepared.context_sources["inline_context_bytes"],120000)
        self.assertEqual(prepared.context_sources["reference_count"],0)
        self.assertEqual(len(prepared.context_sources["source_hash"]),64)
        self.assertNotIn("Earlier synthetic",json.dumps(prepared.context_sources))

    def test_timeout_not_retried(self):
        task="classify_prospect_relevance_v1"
        with patch.object(N.QEV,"require_provider_context"):
            prepared=N.prepare(task,"v",self.ctx)
        with patch.object(T,"run_assignment",side_effect=T.AgentError("agent_timeout",started=True)) as call:
            with self.assertRaises(T.AgentError) as exc:
                N.execute_isolated(prepared,executable="/synthetic/agy")
            self.assertFalse(exc.exception.fallback_safe)
            call.assert_called_once()

    def test_internal_task_context_compaction_preserves_original_and_shrinks_prompt(self):
        big_catalog=[{"code":f"AO-{i}","name":f"AO-{i}","cas":f"100-{i}-1",
                      "category":"抗氧化剂" if i%2==0 else "光稳定剂","source":"目录"}
                     for i in range(60)]
        ctx={**self.ctx,
             "luoke_business_context":{
                 "company":{"name":"Qingdao Lanjing Chemical Co., Ltd."},
                 "public_brand":"lanjing",
                 "customer_copy_policy":{"mandatory":True,"writing_rules":["rule "*40]*10},
                 "outreach_policy":{"rules":["outreach "*30]*10},
                 "expert_routing":{"required_sequence":["step"]*8,"skill_status":{"ok":True}},
                 "product_policy":{"sellable_product_count":60,"sellable_product_catalog":big_catalog,
                                   "rules":["rule1","rule2"]}}}
        before=deepcopy(ctx)
        with patch.object(N.QEV,"require_provider_context"):
            triage=N.prepare("classify_prospect_relevance_v1","v",ctx)
            inbound=N.prepare("classify_inbound_inquiry_v1","v",ctx)
        self.assertEqual(ctx,before)
        self.assertNotIn("writing_rules",triage.prompt)
        self.assertIn("sellable_product_groups",triage.prompt)
        self.assertNotIn("sellable_product_catalog",triage.prompt)
        self.assertNotIn("AO-59",inbound.prompt)


if __name__=="__main__":
    unittest.main()
