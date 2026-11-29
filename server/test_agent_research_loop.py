"""AG-05 isolated tests. No real network, model or CRM records."""
import json
import tempfile
import time
import unittest
from dataclasses import replace
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import Mock

from agent_contracts import Budget, Capability, Status, canonical
from agent_provider_adapter import FUNCTION, STRUCTURED_SCHEMA, STRUCTURED_OBJECT, STRUCTURED_DIRECT, TransportFailure
from agent_research_loop import ResearchLoop, ToolGateway, SessionJournal, LoopError
from agent_runtime import AgentRuntime
from agent_web_tools import WebTools
from test_agent_contracts import request
from test_agent_provider_adapter import route, emit_calls, emit_final
from test_agent_knowledge_tools import fixture, gateway
from test_agent_web_tools import page, URL


def req(protocol=FUNCTION,**kw):
    fields={"deadline":datetime.now(timezone.utc)+timedelta(minutes=10),
            "provider_route":replace(route(protocol),capability=Capability.SUPPORTED),
            "budget":Budget(8,12,5,5,40),"sender_account":"MAIL-SYN"}
    return request(**{**fields,**kw})


def call(id,name,**args):
    return {"id":id,"type":"function","function":{"name":name,"arguments":json.dumps(args)}}


def response(protocol,id,name,**args):
    return emit_calls(protocol,[call(id,name,**args)])


def build_tools(r,*,web=True,knowledge=True,search_status="hits",web_policy=None):
    backend=Mock()
    backend.search.return_value={"status":search_status,"hits":[
        {"url":URL,"title":"Synthetic polymer buyer","snippet":"Unverified search clue"}] if search_status=="hits" else [],
        "attempts":[]}
    transport=Mock()
    transport.fetch.return_value=page(body=b"<p>Synthetic Buyer manufactures polymer compounds, not rubber.</p>")
    w=WebTools(r,transport=transport,search_backend=backend,
               authorize=web_policy or (lambda *a:True),isolated_test_enabled=True) if web else None
    if knowledge:
        _,a,s=fixture(r)
        k=gateway(r,a,s)
    else:k=None
    return ToolGateway(r,web=w,knowledge=k),backend,transport


class Crash(BaseException):pass


class ResearchLoopTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)/"synthetic-journal"

    def loop(self,r,transport,tools,**kw):
        return ResearchLoop(journal_root=self.root,mock_transport=transport,gateway=tools,
            **{"authorize":lambda *a:True,"project_context":lambda _:{"hypothesis":"rubber"},
               "isolated_test_enabled":True,**kw})

    def run_loop(self,r,transport,tools,**kw):
        return AgentRuntime(research_loop=self.loop(r,transport,tools,**kw),
                            isolated_test_enabled=True).run(r)

    def test_shared_business_intent_all_protocols_and_only_declared_tools(self):
        from provider_research_policy import gateway_instructions
        from email_ai_provider import _task_instruction
        for proto in (FUNCTION,STRUCTURED_SCHEMA,STRUCTURED_OBJECT,STRUCTURED_DIRECT):
            r=req(proto,task_id="TASK-shared-"+proto)
            tools,backend,fetch=build_tools(r,knowledge=False)
            def model(payload):
                text=payload["messages"][1]["content"]
                self.assertIn(_task_instruction(r.task_name,{}),text)
                self.assertIn("Before a first-contact draft",text)
                self.assertIn("Use open_webpage",text)
                self.assertNotIn("Use read_communication_history",text)
                return emit_final(proto,{"summary":"ok"})
            result=self.run_loop(r,model,tools)
            self.assertEqual(result.status,Status.COMPLETED,result.error_code)
            fetch.fetch.assert_not_called()
        text=gateway_instructions("analyze_customer_reply_v1",{"read_communication_history"})
        self.assertIn("Do not invent a research need",text)
        self.assertIn("Use read_communication_history",text)
        self.assertNotIn("Use web_search",text)

    def test_autonomous_research_and_final_all_protocols(self):
        for proto in (FUNCTION,STRUCTURED_SCHEMA,STRUCTURED_OBJECT,STRUCTURED_DIRECT):
            with self.subTest(proto=proto):
                r=req(proto,task_id="TASK-"+proto)
                tools,backend,fetch=build_tools(r)
                messages=[]
                def mock(body):
                    messages.append(body)
                    n=len(messages)
                    serialized=canonical(body)
                    if n==1:
                        self.assertIn("rubber",serialized)
                        return response(proto,"a","web_search",query="Synthetic Buyer")
                    if n==2:
                        self.assertIn("Unverified search clue",serialized)
                        return response(proto,"b","open_webpage",url=URL)
                    if n==3:
                        self.assertIn("not rubber",serialized)
                        return emit_calls(proto,[call("c","search_product_catalog",query="UV-531"),
                                                 call("d","read_customer_context",sections=["company"])])
                    if n==4:
                        self.assertIn("BP-12",serialized)
                        self.assertIn("Synthetic Buyer",serialized)
                        return emit_final(proto,{"summary":"Corrected: compounds, not rubber. Ask about UV grade."})
                    self.fail("unexpected inference")
                result=self.run_loop(r,mock,tools)
                self.assertEqual(result.status,Status.COMPLETED,result.error_code)
                self.assertIn("Corrected",result.business_result["summary"])
                self.assertEqual(result.usage["model_rounds"],4)
                self.assertEqual(result.usage["tool_requests"],4)
                self.assertEqual(result.usage["tool_executions"],4)
                self.assertEqual(result.usage["search_calls"],1)
                self.assertEqual(result.usage["page_reads"],1)
                self.assertTrue(result.research["source_index"])
                backend.search.assert_called_once()
                fetch.fetch.assert_called_once()
                with SessionJournal(self.root,r) as j:
                    phases=[x["phase"] for x in j.events]
                    self.assertEqual(phases.count("model_pending"),4)
                    self.assertEqual(phases.count("model_received"),4)
                    self.assertEqual(phases.count("tool_pending"),4)
                    self.assertEqual(phases.count("tool_completed"),4)
                    self.assertEqual(phases[-1],"terminal")
                    self.assertEqual(j.folder.stat().st_mode & 0o777,0o700)
                    self.assertEqual((j.folder/"000001.json").stat().st_mode & 0o777,0o600)
                replay=Mock()
                again=self.run_loop(r,replay,tools)
                self.assertEqual(again.business_result,result.business_result)
                replay.assert_not_called()

    def test_no_tool_direct_final_even_with_tools_available(self):
        r=req()
        tools,backend,fetch=build_tools(r)
        model=Mock(return_value=emit_final(FUNCTION,{"summary":"Sufficient supplied evidence"}))
        result=self.run_loop(r,model,tools)
        self.assertEqual(result.status,Status.COMPLETED)
        self.assertEqual(result.usage["tool_requests"],0)
        backend.search.assert_not_called()
        fetch.fetch.assert_not_called()
        model.assert_called_once()

    def test_classification_stays_tool_free(self):
        r=req(task_name="classify_inbound_inquiry_v1")
        tools,_,_=build_tools(r)
        self.assertEqual(tools.specs,{})
        model=Mock(return_value=emit_final(FUNCTION,{"summary":"classification"}))
        result=self.run_loop(r,model,tools)
        self.assertEqual(result.status,Status.COMPLETED)
        self.assertNotIn("tools",model.call_args.args[0])

    def test_repeated_tool_and_no_progress_stops(self):
        r=req()
        tools,backend,_=build_tools(r,search_status="empty")
        model=Mock(side_effect=[response(FUNCTION,"a","web_search",query="same"),
                                response(FUNCTION,"b","web_search",query="same")])
        result=self.run_loop(r,model,tools)
        self.assertEqual(result.status,Status.NO_EVIDENCE,result.error_code)
        self.assertEqual(result.usage["tool_requests"],2)
        self.assertEqual(result.usage["tool_executions"],1)
        self.assertEqual(result.usage["model_rounds"],2)
        backend.search.assert_called_once()
        self.assertIsNone(result.business_result)

    def test_repeated_success_not_new_progress(self):
        r=req()
        tools,_,fetch=build_tools(r)
        model=Mock(side_effect=[response(FUNCTION,i,"open_webpage",url=URL) for i in ("a","b","c")])
        result=self.run_loop(r,model,tools)
        self.assertEqual(result.status,Status.DEFERRED)
        self.assertEqual(result.completion_reason,"no_progress")
        self.assertEqual(result.usage["model_rounds"],3)
        fetch.fetch.assert_called_once()

    def test_batch_budget_before_any_tool_execution(self):
        for n,budget in enumerate((Budget(4,1,2,2,30),Budget(4,3,0,2,30),
                                   Budget(4,3,2,0,30),Budget(1,3,2,2,30))):
            r=req(task_id="TASK-budget-"+str(n),budget=budget)
            tools,backend,fetch=build_tools(r)
            model=Mock(return_value=emit_calls(FUNCTION,[call("a","web_search",query="test"),
                                                         call("b","open_webpage",url=URL)]))
            result=self.run_loop(r,model,tools)
            self.assertEqual(result.status,Status.BUDGET_EXHAUSTED,result.error_code)
            self.assertEqual(result.usage["tool_executions"],0)
            backend.search.assert_not_called()
            fetch.fetch.assert_not_called()
            model.assert_called_once()

    def test_model_sees_actual_remaining_budget_and_last_round(self):
        r=req(budget=Budget(2,2,1,1,30))
        tools,backend,fetch=build_tools(r,knowledge=False)
        seen=[]
        def model(body):
            seen.append(body["messages"][1]["content"])
            return (response(FUNCTION,"a","open_webpage",url=URL) if len(seen)==1
                    else emit_final(FUNCTION,{"summary":"done"}))
        result=self.run_loop(r,model,tools)
        self.assertEqual(result.status,Status.COMPLETED)
        self.assertIn(canonical({"model_rounds_including_this":2,"tool_calls":2,"search_calls":1,"page_reads":1}),seen[0])
        self.assertIn(canonical({"model_rounds_including_this":1,"tool_calls":1,"search_calls":1,"page_reads":0}),seen[1])
        fetch.fetch.assert_called_once()
        backend.search.assert_not_called()

    def test_budget_exhausted_not_fabricated_final(self):
        r=req(budget=Budget(2,2,2,2,30))
        tools,backend,_=build_tools(r)
        model=Mock(side_effect=[response(FUNCTION,"a","web_search",query="one"),
                                response(FUNCTION,"b","web_search",query="two")])
        result=self.run_loop(r,model,tools)
        self.assertEqual(result.status,Status.BUDGET_EXHAUSTED)
        self.assertIsNone(result.business_result)
        backend.search.assert_called_once()

    def test_safe_checkpoint_resume_without_model_replay(self):
        r=req()
        tools,backend,_=build_tools(r)
        first=Mock(return_value=response(FUNCTION,"a","web_search",query="one"))
        checkpoints=[]
        def crash(phase):
            if phase=="checkpoint":
                checkpoints.append(phase)
                if len(checkpoints)==2:raise Crash
        with self.assertRaises(Crash):
            self.run_loop(r,first,tools,checkpoint_hook=crash)
        first.assert_called_once()
        backend.search.assert_called_once()
        second=Mock(return_value=emit_final(FUNCTION,{"summary":"Resumed"}))
        result=self.run_loop(r,second,tools)
        self.assertEqual(result.status,Status.COMPLETED,result.error_code)
        self.assertEqual(result.usage["model_rounds"],2)
        self.assertIn("Unverified search clue",canonical(second.call_args.args[0]))
        backend.search.assert_called_once()

    def test_pending_phase_crash_never_replayed(self):
        for phase in ("model_pending","model_received","tool_pending","tool_completed"):
            r=req(task_id="TASK-crash-"+phase)
            tools,backend,_=build_tools(r)
            model=Mock(return_value=response(FUNCTION,"a","web_search",query="one"))
            def crash(p):
                if p==phase:raise Crash
            with self.assertRaises(Crash):
                self.run_loop(r,model,tools,checkpoint_hook=crash)
            replay=Mock()
            result=self.run_loop(r,replay,tools)
            self.assertEqual(result.status,Status.RESULT_UNCERTAIN,result.error_code)
            self.assertEqual(result.error_code,"interrupted_pending_phase")
            replay.assert_not_called()
            self.assertLessEqual(backend.search.call_count,1)

    def test_transport_failure_no_retry_unknown_usage(self):
        for kind,status in (("quota_refused",Status.QUOTA_REFUSED),("rate_limit",Status.DEFERRED),
                            ("refused",Status.REJECTED),("timeout",Status.RESULT_UNCERTAIN),
                            ("uncertain",Status.RESULT_UNCERTAIN)):
            r=req(task_id="TASK-fail-"+kind)
            tools,_,_=build_tools(r)
            model=Mock(side_effect=TransportFailure(kind))
            result=self.run_loop(r,model,tools)
            self.assertEqual(result.status,status,result.error_code)
            self.assertEqual(result.usage["round_usage"],[None])
            self.assertFalse(result.usage["usage_complete"])
            self.assertEqual(result.usage["actual_cost"],"unknown")
            model.assert_called_once()
            self.run_loop(r,model,tools)
            model.assert_called_once()

    def test_unauthorized_tool_and_invalid_parameters_never_execute(self):
        for idx,c in enumerate((call("a","send_email",to="x"),
                                call("a","read_customer_context",sections=["company"],customer_id="OTHER"),
                                call("a","open_webpage",url="https://synthetic.example/",extra=True))):
            r=req(task_id="TASK-unsafe-"+str(idx))
            tools,backend,fetch=build_tools(r)
            model=Mock(return_value=emit_calls(FUNCTION,[c]))
            result=self.run_loop(r,model,tools)
            self.assertNotEqual(result.status,Status.COMPLETED)
            self.assertEqual(result.usage["tool_executions"],0)
            backend.search.assert_not_called()
            fetch.fetch.assert_not_called()

    def test_rejected_business_json_preserves_reported_usage_without_replay(self):
        from test_agent_provider_adapter import envelope
        for idx,raw in enumerate((
            envelope({"content":'{"summary":"one","summary":"two"}'}),
            response(FUNCTION,"a","verify_evidence",evidence_ids=["synthetic"],claim="role",claim_kind="employment",scope="employment"),
        )):
            r=req(task_id="TASK-rejected-usage-"+str(idx))
            tools,backend,fetch=build_tools(r)
            model=Mock(return_value=raw)
            result=self.run_loop(r,model,tools)
            self.assertEqual(result.status,Status.RESULT_UNCERTAIN)
            self.assertIn(result.error_code,("duplicate_json_key","schema_enum_mismatch"))
            self.assertEqual(result.usage["round_usage"],[{"prompt_tokens":11,"completion_tokens":7,"total_tokens":18}])
            self.assertTrue(result.usage["usage_complete"])
            self.assertEqual(result.usage["tool_executions"],0)
            self.assertIsNone(result.business_result)
            self.run_loop(r,model,tools)
            model.assert_called_once()
            backend.search.assert_not_called()
            fetch.fetch.assert_not_called()

    def test_permission_rechecked_on_cached_read(self):
        r=req()
        allowed=[True]
        tools,_,fetch=build_tools(r,web_policy=lambda *a:allowed[0])
        n=[0]
        def model(body):
            n[0]+=1
            if n[0]==2:allowed[0]=False
            if n[0]<3:return response(FUNCTION,str(n[0]),"open_webpage",url=URL)
            self.assertIn("url_not_authorized",canonical(body))
            return emit_final(FUNCTION,{"summary":"No further authorized reading"})
        result=self.run_loop(r,model,tools)
        self.assertEqual(result.status,Status.COMPLETED,result.error_code)
        fetch.fetch.assert_called_once()

    def test_egress_policy_blocks_initial_and_tool_request(self):
        r=req()
        tools,backend,_=build_tools(r)
        model=Mock()
        result=self.run_loop(r,model,tools,authorize=lambda r,k,v:k!="initial_context")
        self.assertEqual(result.status,Status.REJECTED)
        model.assert_not_called()
        r=req(task_id="TASK-egress")
        tools,backend,_=build_tools(r)
        model=Mock(return_value=response(FUNCTION,"a","web_search",query="private synthetic body"))
        result=self.run_loop(r,model,tools,authorize=lambda r,k,v:k!="tool_request")
        self.assertEqual(result.status,Status.REJECTED)
        backend.search.assert_not_called()
        model.assert_called_once()

    def test_verify_evidence_does_not_confirm_claim(self):
        r=req()
        tools,_,_=build_tools(r)
        seen=[]
        def model(body):
            seen.append(body)
            if len(seen)==1:return response(FUNCTION,"a","open_webpage",url=URL)
            if len(seen)==2:
                toolmsg=[m for m in body["messages"] if m["role"]=="tool"][-1]
                sid=json.loads(toolmsg["content"])["data"]["source_id"]
                return response(FUNCTION,"b","verify_evidence",evidence_ids=[sid,"fake"],claim="buys UV")
            self.assertIn("unknown_source",canonical(body))
            self.assertIn("not_assessed",canonical(body))
            return emit_final(FUNCTION,{"summary":"Not verified"})
        result=self.run_loop(r,model,tools)
        self.assertEqual(result.status,Status.COMPLETED,result.error_code)
        self.assertEqual(result.business_result["summary"],"Not verified")

    def test_journal_corruption_and_binding_change_fail_closed(self):
        r=req()
        tools,_,_=build_tools(r)
        result=self.run_loop(r,Mock(return_value=emit_final(FUNCTION,{"summary":"done"})),tools)
        self.assertEqual(result.status,Status.COMPLETED)
        changed=replace(r,budget=Budget(4,4,4,4,40))
        newtools,_,_=build_tools(changed)
        model=Mock()
        result=self.run_loop(changed,model,newtools)
        self.assertEqual(result.error_code,"session_binding_changed")
        model.assert_not_called()
        path=self.root/r.logical_request_id/"000001.json"
        path.write_text("{}",encoding="utf-8")
        result=self.run_loop(r,model,tools)
        self.assertEqual(result.error_code,"journal_corrupt")
        model.assert_not_called()

    def test_same_session_lock_and_default_disabled(self):
        r=req()
        tools,_,_=build_tools(r)
        model=Mock()
        self.assertEqual(self.loop(r,model,tools,isolated_test_enabled=False).run(r).status,Status.REJECTED)
        with SessionJournal(self.root,r):
            result=self.run_loop(r,model,tools)
            self.assertEqual(result.error_code,"session_busy")
        model.assert_not_called()

    def test_model_timeout_no_replay(self):
        r=req(budget=Budget(4,4,4,4,1))
        tools,_,_=build_tools(r)
        def slow(_):
            time.sleep(1.15)
            return emit_final(FUNCTION,{"summary":"late"})
        model=Mock(side_effect=slow)
        result=self.run_loop(r,model,tools)
        self.assertEqual(result.status,Status.RESULT_UNCERTAIN,result.error_code)
        self.assertEqual(result.error_code,"model_timeout")
        self.run_loop(r,model,tools)
        model.assert_called_once()

    def test_checkpoint_rejects_changed_projection_or_knowledge_scope(self):
        r=req()
        tools,backend,_=build_tools(r)
        model=Mock(return_value=response(FUNCTION,"a","web_search",query="one"))
        checkpoints=[]
        def crash(phase):
            if phase=="checkpoint":
                checkpoints.append(phase)
                if len(checkpoints)==2:raise Crash
        with self.assertRaises(Crash):
            self.run_loop(r,model,tools,checkpoint_hook=crash)
        replay=Mock()
        result=self.run_loop(r,replay,tools,project_context=lambda _:{"hypothesis":"changed"})
        self.assertEqual(result.error_code,"session_binding_changed")
        other,_,_=build_tools(r,knowledge=False)
        self.assertEqual(self.run_loop(r,replay,other).error_code,"session_binding_changed")
        replay.assert_not_called()
        backend.search.assert_called_once()

    def test_tool_timeout_quarantines_and_never_replays(self):
        r=req()
        tools,_,fetch=build_tools(r)
        fetch.fetch.side_effect=TimeoutError
        model=Mock(return_value=response(FUNCTION,"a","open_webpage",url=URL))
        result=self.run_loop(r,model,tools)
        self.assertEqual(result.status,Status.RESULT_UNCERTAIN)
        self.assertEqual(result.error_code,"tool_timeout")
        self.assertEqual(result.usage["tool_executions"],1)
        self.run_loop(r,model,tools)
        fetch.fetch.assert_called_once()
        model.assert_called_once()
