"""AG-09 isolated budget accounting tests."""
import tempfile
import unittest
from pathlib import Path
from datetime import datetime,timezone,timedelta
from unittest.mock import Mock
from dataclasses import replace
from agent_contracts import Budget, Status
from agent_budget import BudgetPolicy,AttemptLedger,BudgetError,token_allowance
from agent_research_loop import ResearchLoop,ToolGateway,SessionJournal
from agent_provider_adapter import FUNCTION
from agent_web_tools import WebTools,ExistingSearchBackend
from test_agent_web_tools import network,Response,URL
from test_agent_research_loop import req,build_tools,response
from test_agent_provider_adapter import emit_final
from test_agent_session_receipt import policy


class AgentBudgetTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.r=req()
        self.admit=Mock(return_value=True)
        self.source=Mock(return_value=True)

    def run_loop(self,r,tools,model,pol,**kw):
        return ResearchLoop(journal_root=self.root,mock_transport=model,gateway=tools,
            **{"authorize":lambda *a:True,"project_context":lambda _:{"context":"synthetic"},
               "isolated_test_enabled":True,"budget_policy":pol,
               "business_admit":self.admit,"source_reserve":self.source,**kw}).run(r)

    def test_minimum_budget_and_proposed_caps(self):
        r=self.r
        p=policy(r,remaining=Budget(7,8,2,5,35),
                 provider=Budget(5,7,4,3,25),proposed_canary_caps=True)
        self.assertEqual(p.limits(r),Budget(4,6,2,3,25))
        self.assertEqual(r.budget,Budget(8,12,5,5,40))
        tools,backend,_=build_tools(r)
        model=Mock(return_value=response(FUNCTION,"a","web_search",query="synthetic"))
        result=self.run_loop(r,tools,model,policy(r,remaining=Budget(4,4,0,4,25)))
        self.assertEqual(result.status,Status.BUDGET_EXHAUSTED)
        backend.search.assert_not_called()
        self.assertEqual(result.usage["model_receipts_received"],1)

    def test_admission_denied_and_expired_worker_no_calls(self):
        r=self.r
        tools,_,_=build_tools(r)
        model=Mock()
        result=self.run_loop(r,tools,model,policy(r,worker_deadline=datetime.now(timezone.utc)-timedelta(seconds=1)))
        self.assertEqual(result.status,Status.BUDGET_EXHAUSTED)
        self.admit.assert_not_called()
        model.assert_not_called()
        r=req(task_id="TASK-denied")
        tools,_,_=build_tools(r)
        self.admit.return_value=False
        result=self.run_loop(r,tools,model,policy(r))
        self.assertEqual(result.error_code,"business_admission_denied")
        model.assert_not_called()

    def test_durable_attempt_reservation_no_duplicate_or_limit_overrun(self):
        r=self.r
        with SessionJournal(self.root,r) as j:
            a=AttemptLedger(j.folder,r,policy(r,source_attempts=2),
                            business_admit=self.admit,source_reserve=self.source)
            a.admit()
            rid="a"*64
            key=a.reserve_source(rid,URL,0,False)
            with self.assertRaisesRegex(BudgetError,"source_attempt_already_reserved"):
                a.reserve_source(rid,URL,0,False)
            a.reserve_source(rid,URL+"products",1,False)
            with self.assertRaisesRegex(BudgetError,"source_attempt_budget"):
                a.reserve_source(rid,URL+"contact",2,False)
            self.assertEqual(a.summary()["source_attempts_reserved"],2)
            self.assertEqual(self.source.call_count,2)
            self.assertEqual(len(key),64)
            b=AttemptLedger(j.folder,r,policy(r,source_attempts=2),
                            business_admit=self.admit,source_reserve=self.source)
            b.admit()
            self.assertEqual(b.summary()["source_attempts_reserved"],2)
            self.assertEqual([c.args[2] for c in self.admit.call_args_list],[True,False])

    def test_actual_get_redirects_and_budget_stop_before_connect(self):
        r=self.r
        net,log=network(Response(302,headers={"location":"/products"}),Response())
        tools,_,_=build_tools(r,web=False)
        web=WebTools(r,transport=net,search_backend=ExistingSearchBackend(net),
                     authorize=lambda *a:True,isolated_test_enabled=True)
        gateway=ToolGateway(r,web=web,knowledge=tools.knowledge)
        model=Mock(side_effect=[response(FUNCTION,"a","open_webpage",url=URL),
                                 emit_final(FUNCTION,{"summary":"No additional allowed page"})])
        result=self.run_loop(r,gateway,model,policy(r,source_attempts=1))
        self.assertEqual(result.status,Status.COMPLETED,result.error_code)
        self.assertEqual(result.usage["source_attempts_reserved"],1)
        self.assertEqual(sum(x[0]=="request" for x in log),1)
        self.assertEqual(self.source.call_count,1)

    def test_each_search_fallback_attempt_counted(self):
        r=self.r
        net,log=network(Response(500),Response(500),Response(500))
        tools,_,_=build_tools(r,web=False)
        web=WebTools(r,transport=net,search_backend=ExistingSearchBackend(net),
                     authorize=lambda *a:True,isolated_test_enabled=True)
        gateway=ToolGateway(r,web=web,knowledge=tools.knowledge)
        model=Mock(side_effect=[response(FUNCTION,"a","web_search",query="synthetic"),
                                 emit_final(FUNCTION,{"summary":"No results"})])
        result=self.run_loop(r,gateway,model,policy(r,source_attempts=2))
        self.assertEqual(result.status,Status.COMPLETED,result.error_code)
        self.assertEqual(result.usage["search_calls"],1)
        self.assertEqual(result.usage["source_attempts_reserved"],2)
        self.assertEqual(sum(x[0]=="request" for x in log),2)

    def test_token_limit_and_missing_usage(self):
        r=self.r
        p=policy(r,max_total_tokens=30,max_completion_tokens=20)
        self.assertEqual(token_allowance(p,[]),20)
        self.assertEqual(token_allowance(p,[{"total_tokens":18}]),12)
        with self.assertRaisesRegex(BudgetError,"token_usage_unknown"):
            token_allowance(p,[None])
        with self.assertRaisesRegex(BudgetError,"token_budget_exhausted"):
            token_allowance(p,[{"total_tokens":30}])
        tools,_,_=build_tools(r)
        model=Mock(side_effect=[response(FUNCTION,"a","web_search",query="one"),
                                emit_final(FUNCTION,{"summary":"done"})])
        result=self.run_loop(r,tools,model,p)
        self.assertEqual(result.status,Status.BUDGET_EXHAUSTED,result.error_code)
        self.assertEqual(result.error_code,"token_budget_exceeded_reported")
        self.assertIsNone(result.business_result)
        self.assertEqual([c.args[0]["max_tokens"] for c in model.call_args_list],[20,12])
        self.assertEqual(result.usage["provider_tokens_reported"],36)
        self.assertEqual(result.usage["actual_cost"],"unknown")

    def test_missing_usage_stops_without_replaying_or_assuming_zero(self):
        r=self.r
        tools,_,_=build_tools(r)
        model=Mock(return_value=emit_final(FUNCTION,{"summary":"unknown usage"},usage=False))
        result=self.run_loop(r,tools,model,policy(r,max_total_tokens=30,max_completion_tokens=20))
        self.assertEqual(result.status,Status.BUDGET_EXHAUSTED)
        self.assertEqual(result.error_code,"token_usage_unknown")
        self.assertFalse(result.usage["provider_token_usage_complete"])
        self.assertIsNone(result.business_result)
        model.assert_called_once()
