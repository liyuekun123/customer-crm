"""AG-09 isolated receipt and interruption tests."""
import tempfile
import unittest
from pathlib import Path
from datetime import datetime,timezone,timedelta
from unittest.mock import Mock,patch
from dataclasses import replace
from agent_contracts import Budget,Status
from agent_budget import BudgetPolicy
from agent_session_receipt import SessionReceipts,ReceiptError,ApplicationReceipt,fallback_safe,legacy_circuit_admission
from agent_research_loop import ResearchLoop,SessionJournal
from agent_provider_adapter import TransportFailure,FUNCTION
from test_agent_provider_adapter import emit_final
from test_agent_research_loop import req,build_tools,response,Crash
import provider_result_receipt as R


def policy(r,**kw):
    return BudgetPolicy(**{"remaining":r.budget,"provider":r.budget,
       "worker_deadline":r.deadline,"source_attempts":12,
       "proposed_canary_caps":False,**kw})


class AgentReceiptTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.r=req()
        self.admit=Mock(return_value=True)
        self.source=Mock(return_value=True)

    def loop(self,r,model,tools,**kw):
        return ResearchLoop(journal_root=self.root,mock_transport=model,gateway=tools,
            **{"authorize":lambda *a:True,"project_context":lambda _:{"context":"synthetic"},
              "isolated_test_enabled":True,"budget_policy":policy(r),
              "business_admit":self.admit,"source_reserve":self.source,**kw})

    def test_complete_child_model_receipt_reused_after_interruption(self):
        r=self.r
        tools,_,_=build_tools(r)
        model=Mock(return_value=emit_final(FUNCTION,{"summary":"done"}))
        def crash(phase):
            if phase=="model_received":raise Crash
        with self.assertRaises(Crash):
            self.loop(r,model,tools,checkpoint_hook=crash).run(r)
        replay=Mock()
        result=self.loop(r,replay,tools).run(r)
        self.assertEqual(result.status,Status.COMPLETED,result.error_code)
        self.assertEqual(result.usage["model_receipts_received"],1)
        self.assertEqual(result.usage["model_rounds"],1)
        self.assertEqual(result.usage["provider_tokens_reported"],18)
        model.assert_called_once()
        replay.assert_not_called()
        self.assertEqual([c.args[2] for c in self.admit.call_args_list],[True,False])
        again=self.loop(r,replay,tools).run(r)
        self.assertEqual(again.business_result,result.business_result)
        replay.assert_not_called()

    def test_complete_tool_receipt_recovers_without_repeating_model_or_fetch(self):
        r=self.r
        tools,_,fetch=build_tools(r)
        model=Mock(return_value=response(FUNCTION,"a","open_webpage",url="https://synthetic.example/"))
        def crash(phase):
            if phase=="tool_completed":raise Crash
        with self.assertRaises(Crash):
            self.loop(r,model,tools,checkpoint_hook=crash).run(r)
        fresh,_,fresh_fetch=build_tools(r)
        replay=Mock(return_value=emit_final(FUNCTION,{"summary":"done"}))
        result=self.loop(r,replay,fresh).run(r)
        self.assertEqual(result.status,Status.COMPLETED,result.error_code)
        self.assertEqual(result.usage["model_receipts_received"],2)
        self.assertEqual(result.usage["tool_receipts_received"],1)
        model.assert_called_once()
        fetch.fetch.assert_called_once()
        replay.assert_called_once()
        fresh_fetch.fetch.assert_not_called()

    def test_pending_without_receipt_not_replayed(self):
        for phase in ("model_pending","tool_pending"):
            r=req(task_id="TASK-"+phase)
            tools,_,fetch=build_tools(r)
            model=Mock(return_value=response(FUNCTION,"a","open_webpage",url="https://synthetic.example/"))
            def crash(p):
                if p==phase:raise Crash
            with self.assertRaises(Crash):
                self.loop(r,model,tools,checkpoint_hook=crash).run(r)
            replay=Mock()
            result=self.loop(r,replay,tools).run(r)
            self.assertEqual(result.status,Status.RESULT_UNCERTAIN,result.error_code)
            replay.assert_not_called()
            fetch.fetch.assert_not_called()

    def test_receipt_commit_failure_never_replays(self):
        tools,_,_=build_tools(self.r)
        model=Mock(return_value=emit_final(FUNCTION,{"summary":"done"}))
        with patch.object(R,"commit",side_effect=OSError("synthetic disk failure")):
            result=self.loop(self.r,model,tools).run(self.r)
        self.assertEqual(result.status,Status.RESULT_UNCERTAIN)
        self.assertEqual(result.usage["model_receipts_uncertain"],1)
        self.loop(self.r,model,tools).run(self.r)
        model.assert_called_once()

    def test_definitive_no_call_and_ambiguous_failure(self):
        for kind,expected in (("preflight",Status.DEFERRED),("quota_refused",Status.QUOTA_REFUSED),("timeout",Status.RESULT_UNCERTAIN)):
            r=req(task_id="TASK-"+kind)
            tools,_,_=build_tools(r)
            model=Mock(side_effect=TransportFailure(kind))
            result=self.loop(r,model,tools).run(r)
            self.assertEqual(result.status,expected,result.error_code)
            self.assertEqual(result.usage["model_receipts_no_call"],int(kind!="timeout"))
            self.assertEqual(result.usage["model_receipts_uncertain"],int(kind=="timeout"))
            self.loop(r,model,tools).run(r)
            model.assert_called_once()
        self.assertTrue(fallback_safe("definitive_quota_no_call"))
        self.assertFalse(fallback_safe("definitive_quota_no_call",any_progress=True))
        self.assertFalse(fallback_safe("uncertain"))

    def test_receipt_rejects_changed_payload_and_reuses_legacy_storage(self):
        with SessionJournal(self.root,self.r) as j:
            manager=SessionReceipts(j.folder,self.r,authorize=lambda *a:True)
            op=Mock(return_value={"raw":"synthetic"})
            first,reused=manager.execute("model",1,0,{"payload":"a"},op)
            self.assertFalse(reused)
            self.assertEqual(manager.execute("model",1,0,{"payload":"a"},op),(first,True))
            with self.assertRaisesRegex(ReceiptError,"child_binding_changed"):
                manager.execute("model",1,0,{"payload":"b"},op)
            _,cached,label=R.reserve(manager.folder,first["receipt_id"],schema={"type":"object"},max_bytes=2000000)
            self.assertEqual(cached,first)
            self.assertEqual(label,"cached")
            op.assert_called_once()

    def test_single_flight_and_separate_application_marker(self):
        tools,_,_=build_tools(self.r)
        model=Mock(return_value=emit_final(FUNCTION,{"summary":"done"}))
        with SessionJournal(self.root,self.r):
            self.assertEqual(self.loop(self.r,model,tools).run(self.r).error_code,"session_busy")
        model.assert_not_called()
        result=self.loop(self.r,model,tools).run(self.r)
        self.assertEqual(result.status,Status.COMPLETED)
        with SessionJournal(self.root,self.r) as j:
            marker=ApplicationReceipt(j.folder,self.r)
            self.assertEqual(marker.received(result.business_result)["status"],"received_not_applied")
            self.assertTrue(marker.begin(result.business_result))
            with self.assertRaisesRegex(ReceiptError,"application_outcome_uncertain"):
                marker.begin(result.business_result)
            marker.applied(result.business_result,"synthetic-transaction")
            self.assertFalse(marker.begin(result.business_result))
            with self.assertRaisesRegex(ReceiptError,"application_result_mismatch"):
                marker.begin({"summary":"other"})
        self.loop(self.r,model,tools).run(self.r)
        model.assert_called_once()

    def test_reauthorize_parent_before_reuse(self):
        tools,_,_=build_tools(self.r)
        model=Mock(return_value=emit_final(FUNCTION,{"summary":"done"}))
        self.assertEqual(self.loop(self.r,model,tools).run(self.r).status,Status.COMPLETED)
        self.admit.return_value=False
        again=self.loop(self.r,model,tools).run(self.r)
        self.assertEqual(again.error_code,"business_admission_denied")
        model.assert_called_once()

    def test_existing_circuit_pause_refuses_before_transport(self):
        import provider_efficiency_guard as E
        path=self.root/"synthetic-settings.json"
        E.trip(path,"quota exhausted")
        self.assertTrue(E.circuit_state(path)["paused"])
        tools,_,_=build_tools(self.r)
        model=Mock()
        route_scope=Mock(return_value=path)
        result=self.loop(self.r,model,tools,
                         provider_admission=legacy_circuit_admission(route_scope)).run(self.r)
        self.assertEqual(result.status,Status.DEFERRED,result.error_code)
        self.assertEqual(result.usage["model_receipts_no_call"],1)
        model.assert_not_called()
        route_scope.assert_called_once_with(self.r.provider_route)
