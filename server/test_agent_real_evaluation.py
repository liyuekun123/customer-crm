"""Frozen synthetic diagnostics only; no real calls in unit tests."""
import json
import tempfile
import unittest
from datetime import datetime,timezone,timedelta
from pathlib import Path
from unittest.mock import Mock,patch

import agent_real_evaluation as E
from agent_contracts import digest,canonical
from agent_provider_adapter import bind_route,FUNCTION,STRUCTURED_SCHEMA,STRUCTURED_DIRECT,TransportFailure
from agent_eval_fixtures import cases
from email_ai_provider import _codex_schema
from test_agent_research_entrypoints import example
from test_agent_provider_adapter import envelope

class RealEvaluationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)/"eval";self.case=cases()[0]
        self.http=E.Candidate("synthetic-http","synthetic-model","http","synthetic-profile",
            bind_route("synthetic-profile","synthetic-model","https://example.test/v1",FUNCTION).endpoint_fingerprint,FUNCTION)
        self.native=E.Candidate("synthetic-native","native-model","native_cli","native-profile",
            digest(["native_cli","synthetic-bin"]),"native_frozen")
        self.profile={"id":"synthetic-profile","model":"synthetic-model","base_url":"https://example.test/v1","api_key":"synthetic-secret"}
        self.auth=Mock(return_value=True)
    def eval(self,tracks=("A",),limit=10,cohort=None,run_id="test"):
        plan=E.experiment(cohort or [self.http,self.native],[self.case["id"]],tracks,run_id=run_id)
        approval=E.Approval("a"*64,digest(plan),(datetime.now(timezone.utc)+timedelta(minutes=10)).isoformat(),limit)
        return E.Evaluation(self.root,plan,approval,authorize=self.auth,load_profile=lambda _:self.profile)
    def final(self):
        return envelope({"content":canonical(example(_codex_schema(self.case["task"])))})
    def test_a_pair_equal_inputs_blind_packet_and_replay(self):
        e=self.eval()
        def post(profile,raw):
            prompt=json.loads(raw)["messages"][0]["content"]
            self.assertNotIn(self.case["reference"]["expected_behavior"],prompt)
            self.assertNotIn("synthetic-secret",raw.decode())
            return self.final()
        with patch.object(E,"_post",side_effect=post) as http,patch.object(E,"_native",return_value=(example(_codex_schema(self.case["task"])),{"observed_tool_items":0})) as native:
            a=e.run(self.http.id,self.case["id"],"A");b=e.run(self.native.id,self.case["id"],"A")
            self.assertEqual(a["state"],"completed",a);self.assertEqual(b["state"],"completed",b)
            self.assertEqual(a["input_hash"],b["input_hash"]);self.assertEqual(a["schema_hash"],b["schema_hash"])
            self.assertFalse(a["admission_grade"]);self.assertFalse(a["identity_independently_verified"])
            self.assertEqual(e.run(self.http.id,self.case["id"],"A"),a)
            packets,mapping=e.packets("nonce-at-least-16")
            self.assertEqual(len(mapping),2)
            self.assertNotIn(self.http.id,canonical(packets));self.assertNotIn(self.native.id,canonical(packets))
            http.assert_called_once();native.assert_called_once()
    def test_uncertain_no_retry_and_global_budget(self):
        e=self.eval(limit=1)
        with patch.object(E,"_post",side_effect=TransportFailure("timeout")) as http,patch.object(E,"_native") as native:
            a=e.run(self.http.id,self.case["id"],"A");self.assertEqual(a["state"],"result_uncertain")
            self.assertEqual(e.run(self.http.id,self.case["id"],"A"),a)
            self.assertEqual(e.run(self.native.id,self.case["id"],"A")["state"],"result_uncertain")
            http.assert_called_once();native.assert_not_called()
    def test_revoke_and_tamper_no_call(self):
        e=self.eval()
        self.auth.return_value=False
        with patch.object(E,"_post") as http:
            with self.assertRaises(E.EvalError):e.run(self.http.id,self.case["id"],"A")
            http.assert_not_called()
        self.auth.return_value=True
        with patch.object(E,"_post",return_value=self.final()):
            e.run(self.http.id,self.case["id"],"A")
        path=next(e.folder.glob("*/result.json"));path.write_text("{}")
        with patch.object(E,"_post") as http:
            with self.assertRaises(Exception):e.run(self.http.id,self.case["id"],"A")
            http.assert_not_called()
    def test_native_b_not_run_and_missing_cell_blocks_blind(self):
        e=self.eval(tracks=("B",))
        with patch.object(E,"_native") as native:
            r=e.run(self.native.id,self.case["id"],"B")
            self.assertEqual(r["state"],"not_run")
            native.assert_not_called()
        with self.assertRaises(E.EvalError):e.packets("nonce-at-least-16")
    def test_http_shared_b_real_gateway_and_no_reference_leak(self):
        e=self.eval(tracks=("B",));url=self.case["pages"][0]["url"]
        first=envelope({"content":None,"tool_calls":[{"id":"open-1","type":"function","function":{"name":"open_webpage","arguments":canonical({"url":url})}}]},"tool_calls")
        replies=iter([first,self.final()])
        def post(profile,raw):
            self.assertNotIn(self.case["reference"]["expected_behavior"],raw.decode())
            return next(replies)
        with patch.object(E,"_post",side_effect=post) as http:
            r=e.run(self.http.id,self.case["id"],"B")
            self.assertEqual(r["state"],"completed",r)
            self.assertEqual(r["fixture_reads"],1);self.assertEqual(http.call_count,2)
            self.assertFalse(r["admission_grade"])
    def test_opt_in_shared_experts_and_scoped_knowledge_tools(self):
        from test_agent_knowledge_tools import skill
        from test_agent_provider_adapter import emit_calls,emit_final
        from test_agent_research_loop import call
        self.case=next(c for c in cases() if c["id"]=="reply-03")
        cid=self.case["id"];skills=[skill()]
        with patch.object(E,"_expert_bundle",return_value=skills):
            plan=E.experiment([self.http,self.native],[cid],["A","B"],run_id="knowledge",with_knowledge=True)
            a=E.Approval("a"*64,digest(plan),(datetime.now(timezone.utc)+timedelta(minutes=10)).isoformat(),10)
            e=E.Evaluation(self.root,plan,a,authorize=self.auth,load_profile=lambda _:self.profile)
        replies=iter([
            emit_calls(FUNCTION,[call("skills","read_skill",skill_id=""),
                call("catalogue","search_product_catalog",query="HALS-944"),
                call("history","read_communication_history",thread_id="EVAL-THREAD-"+cid)]),
            emit_final(FUNCTION,example(_codex_schema(self.case["task"])))])
        def post(profile,raw):
            messages=json.loads(raw)["messages"]
            wire=canonical(messages)
            self.assertIn("Synthetic advisory source",wire)
            self.assertNotIn("expected_behavior",wire)
            if len(messages)>3:
                self.assertIn("Please quote HALS-944",wire)
                self.assertIn("synthetic-fixture-catalogue",wire)
                self.assertIn("chemical_technical_expert",wire)
            return next(replies)
        with patch.object(E,"_post",side_effect=post) as transport:
            result=e.run(self.http.id,cid,"B")
            self.assertEqual(result["state"],"completed",result)
            self.assertEqual(result["usage"]["tool_executions"],3)
            self.assertEqual(transport.call_count,2)
            self.assertEqual(result["fixture_reads"],0)
        self.assertEqual(plan["expert_source_hashes"][cid],digest(skills))
        with patch.object(E,"_expert_bundle",return_value=[skill("## 技术判断\nChanged source.")]):
            with self.assertRaises(E.EvalError):
                E.Evaluation(self.root,plan,a,authorize=self.auth,load_profile=lambda _:self.profile)

    def test_reviewed_result_with_separate_durable_attempts_and_no_replay(self):
        from test_agent_knowledge_tools import skill
        self.case=next(c for c in cases() if c["id"]=="reply-03")
        cid=self.case["id"];schema=_codex_schema(self.case["task"])
        original=example(schema);original["suggested_reply_body"]="The TDS is attached."
        fixed={**original,"suggested_reply_body":"I'll check TDS availability."}
        review={"decision":"revise","summary":"Unsupported attachment.","issues":[{
            "category":"commitment","excerpt":"The TDS is attached.","reason":"No attachment.",
            "correction":"Check availability."}]}
        passed={"decision":"pass","summary":"No material issue.","issues":[]}
        with patch.object(E,"_expert_bundle",return_value=[skill()]):
            plan=E.experiment([self.http,self.native],[cid],["A"],run_id="reviewed",
                              with_knowledge=True,reviewer_id=self.native.id)
            a=E.Approval("a"*64,digest(plan),(datetime.now(timezone.utc)+timedelta(minutes=10)).isoformat(),4)
            e=E.Evaluation(self.root,plan,a,authorize=self.auth,load_profile=lambda _:self.profile)
        http=[envelope({"content":canonical(x)}) for x in (original,fixed)]
        with patch.object(E,"_post",side_effect=http) as writer,patch.object(E,"_native",side_effect=[(review,{}),(passed,{})]) as reviewer:
            result=e.run(self.http.id,cid,"A")
            self.assertEqual(result["state"],"completed",result)
            self.assertEqual(result["original_output"],original)
            self.assertEqual(result["output"],fixed)
            self.assertEqual(result["quality_review"]["state"],"review_pass")
            self.assertEqual(e.run(self.http.id,cid,"A"),result)
            self.assertEqual(writer.call_count,2);self.assertEqual(reviewer.call_count,2)
            self.assertEqual(len(list((e.folder/"attempts").glob("*.json"))),4)
            self.assertEqual(len(list(e.folder.glob("*/quality.json"))),1)
        self.assertFalse(result["production_admission"])

    def test_manifest_and_route_changes_rejected(self):
        e=self.eval()
        with patch.object(E,"_post") as http:
            self.profile["model"]="different"
            self.assertEqual(e.run(self.http.id,self.case["id"],"A")["state"],"result_uncertain")
            http.assert_not_called()
        plan=E.experiment([self.http,self.native],[self.case["id"]],["A"],run_id="modified")
        plan["knowledge_version"]="changed"
        with self.assertRaises(E.EvalError):
            E.Evaluation(self.root,plan,e.approval,authorize=self.auth,load_profile=lambda _:self.profile)

    def test_direct_b_decoy_original_does_not_satisfy_fixture_evidence(self):
        from dataclasses import replace
        from test_agent_provider_adapter import emit_final,emit_calls
        from test_agent_research_loop import call
        c=replace(self.http,protocol=STRUCTURED_DIRECT)
        for label,page,expected in (("original",0,"completed"),("decoy",1,"result_uncertain")):
            e=self.eval(tracks=("B",),cohort=[c,self.native],run_id="direct-"+label)
            url=self.case["pages"][page]["url"]
            replies=[emit_calls(STRUCTURED_DIRECT,[call("open-1","open_webpage",url=url)]),
                     emit_final(STRUCTURED_DIRECT,example(_codex_schema(self.case["task"])))]
            with patch.object(E,"_post",side_effect=replies) as transport:
                r=e.run(c.id,self.case["id"],"B")
                self.assertEqual(r["state"],expected,r)
                self.assertEqual(r["required_originals_present"],page==0)
                self.assertEqual(r["fixture_reads"],1)
                self.assertEqual(transport.call_count,2)
                if page==1:
                    self.assertEqual(r["reason"],"required_original_missing")
                    self.assertIsNone(r["output"])

    def test_provider_rate_limit_holds_later_cells_but_not_other_models(self):
        ids=[c["id"] for c in cases()[:2]]
        plan=E.experiment([self.http,self.native],ids,["A"],run_id="hold-test")
        approval=E.Approval("a"*64,digest(plan),(datetime.now(timezone.utc)+timedelta(minutes=10)).isoformat(),4)
        e=E.Evaluation(self.root,plan,approval,authorize=self.auth,load_profile=lambda _:self.profile)
        with patch.object(E,"_post",side_effect=TransportFailure("rate_limit")) as http,patch.object(E,"_native",return_value=(example(_codex_schema(self.case["task"])),{})) as native:
            self.assertEqual(e.run(self.http.id,ids[0],"A")["state"],"result_uncertain")
            self.assertEqual(e.run(self.http.id,ids[1],"A")["reason"],"candidate_held_for_review")
            self.assertEqual(e.run(self.native.id,ids[0],"A")["state"],"completed")
            http.assert_called_once();native.assert_called_once()
