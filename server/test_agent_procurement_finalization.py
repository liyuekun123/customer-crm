import json
import os
import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from agent_contracts import Status, digest
from agent_provider_adapter import FUNCTION, STRUCTURED_SCHEMA, STRUCTURED_DIRECT, TransportFailure
from agent_procurement_finalization import finalize, inspect_candidates, FinalizationError
from agent_research_loop import ResearchLoop, SessionJournal
from test_agent_research_loop import req, build_tools, response
from test_agent_provider_adapter import envelope
from test_agent_session_receipt import policy
from test_agent_research_entrypoints import example
from test_agent_web_tools import page
from email_ai_provider import _codex_schema

TASK="discover_procurement_contacts_v1"
URL="https://synthetic.example/"
COMPANY={"name":"Synthetic Buyer","domain":"synthetic.example","country":"Poland"}
TEXT="Synthetic Buyer. Dana Person Procurement Manager. Pat Buyer Purchasing Engineer pat@synthetic.example. Sales enquiries sales@synthetic.example."
SCHEMA=_codex_schema(TASK)

def row(name,title,mail,quote):
    return {"name":name,"job_title":title,"email":mail,"source_url":URL,
        "evidence_excerpt":quote,"source_year":"2026","source_kind":"public_original",
        "company_relation":"candidate"}

def final():
    value=example(SCHEMA)
    value["contacts"]=[row("Dana Person","Procurement Manager","sales@synthetic.example","Dana Person Procurement Manager."),
        row("Pat Buyer","Purchasing Engineer","pat@synthetic.example","Pat Buyer Purchasing Engineer pat@synthetic.example."),
        row("Synthetic Sales Team","Sales Manager","sales@synthetic.example","Sales enquiries sales@synthetic.example.")]
    return value

class ProcurementFinalizationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)/"journal"
        self.allow=Mock(return_value=True)
        self.admit=Mock(return_value=True)

    def prior(self,proto=FUNCTION,raw=None):
        r=req(proto,task_name=TASK,context={"company":COMPANY},business_schema=SCHEMA)
        tools,search,fetch=build_tools(r,knowledge=False)
        fetch.fetch.return_value=page(body=("<p>"+TEXT+"</p>").encode())
        duplicate='{"summary":"one","summary":"two"}'
        bad=envelope({"content":duplicate if proto==FUNCTION else json.dumps({"action":"final","tool_requests":[],"final_json":duplicate})})
        transport=Mock(side_effect=[response(proto,"a","open_webpage",url=URL),raw if raw is not None else bad])
        loop=ResearchLoop(journal_root=self.root,mock_transport=transport,gateway=tools,
            authorize=self.allow,project_context=lambda _:r.context,isolated_test_enabled=True,
            budget_policy=policy(r),business_admit=lambda *_:True,source_reserve=lambda *_:True)
        result=loop.run(r)
        self.assertEqual(result.status,Status.RESULT_UNCERTAIN,result.error_code)
        return r,transport,fetch,result

    def run_final(self,r,transport):
        return finalize(self.root,r,authorize=self.allow,admit=self.admit,transport=transport,
            deadline=datetime.now(timezone.utc)+timedelta(seconds=40),isolated_test_enabled=True)

    def test_one_direct_schema_child_no_research_or_replay(self):
        for proto in (FUNCTION,STRUCTURED_SCHEMA):
            with self.subTest(proto=proto), tempfile.TemporaryDirectory() as td:
                self.root=Path(td)/"journal";self.admit.reset_mock()
                r,prior,fetch,bad=self.prior(proto)
                before={f.name:f.read_bytes() for f in (self.root/r.logical_request_id).glob("*.json")}
                def model(body):
                    self.assertNotIn("tools",body)
                    self.assertEqual(body["response_format"]["json_schema"]["schema"],SCHEMA)
                    self.assertIn(TEXT,body["messages"][1]["content"])
                    self.assertNotIn('"one"',body["messages"][1]["content"])
                    return envelope({"content":json.dumps(final())})
                transport=Mock(side_effect=model)
                report=self.run_final(r,transport)
                self.assertEqual(report["status"],"needs_review")
                self.assertTrue(report["contract_valid"])
                self.assertFalse(report["business_result_admitted"])
                self.assertFalse(report["outbound_authorized"])
                self.assertEqual([x["name"] for x in report["candidates"]],["Dana Person","Pat Buyer"])
                self.assertTrue(all(x["email"] is None for x in report["candidates"]))
                self.assertIsNone(report["candidates"][0]["literal_mailbox_candidate"])
                self.assertEqual(report["candidates"][1]["literal_mailbox_candidate"],"pat@synthetic.example")
                again=self.run_final(r,transport)
                self.assertTrue(again["reused"])
                transport.assert_called_once();self.admit.assert_called_once();fetch.fetch.assert_called_once()
                self.assertEqual(prior.call_count,2)
                self.assertEqual(before,{f.name:f.read_bytes() for f in (self.root/r.logical_request_id).glob("*.json")})

    def test_unknown_or_invalid_tool_never_admitted(self):
        for raw in (envelope({"content":None,"tool_calls":[{"type":"function","id":"bad","function":{"name":"verify_evidence","arguments":"{\\\"scope\\\":\\\"employment\\\",\\\"claim_kind\\\":\\\"employment\\\"}"}}]},"tool_calls"),
                    envelope({"content":"not json"})):
            with tempfile.TemporaryDirectory() as td:
                self.root=Path(td)/"journal";r,*_=self.prior(raw=raw)
                transport=Mock()
                with self.assertRaises(FinalizationError):self.run_final(r,transport)
                transport.assert_not_called()

    def test_revoked_sources_or_disabled_never_call(self):
        r,*_=self.prior()
        transport=Mock()
        self.allow.side_effect=lambda req,kind,value:kind!="finalization_source"
        with self.assertRaises(Exception):self.run_final(r,transport)
        transport.assert_not_called()
        with patch.dict(os.environ,{"CRM_TEST_MODE":"0"}):
            with self.assertRaises(FinalizationError):self.run_final(r,transport)

    def test_received_final_extra_fields_can_finalize_without_accepting_old_result(self):
        bad=final()
        bad["research"]["strategy_used"]="unexpected extra property"
        raw=envelope({"content":json.dumps({"action":"final","tool_requests":[],
                                           "final_json":json.dumps(bad)})})
        r,prior,fetch,result=self.prior(STRUCTURED_SCHEMA,raw=raw)
        self.assertEqual(result.error_code,"schema_extra_fields")
        transport=Mock(return_value=envelope({"content":json.dumps(final())}))
        report=self.run_final(r,transport)
        self.assertEqual(report["prior_reason"],"schema_extra_fields")
        self.assertEqual(report["status"],"needs_review")
        self.assertFalse(report["business_result_admitted"])
        transport.assert_called_once()
        fetch.fetch.assert_called_once()

    def test_direct_final_extra_fields_eligible_but_ambiguous_envelope_not_eligible(self):
        bad=final()
        bad["research"]["strategy_used"]="unexpected extra property"
        raw=envelope({"content":json.dumps({"action":"final","tool_requests":[],"final_result":bad})})
        r,prior,fetch,result=self.prior(STRUCTURED_DIRECT,raw=raw)
        self.assertEqual(result.error_code,"schema_extra_fields")
        transport=Mock(return_value=envelope({"content":json.dumps(final())}))
        report=self.run_final(r,transport)
        self.assertEqual(report["status"],"needs_review")
        self.assertFalse(report["business_result_admitted"])
        transport.assert_called_once()
        with tempfile.TemporaryDirectory() as td:
            self.root=Path(td)/"journal"
            ambiguous=envelope({"content":'{"action":"final","action":"tool_requests","tool_requests":[],"final_result":{}}'})
            r,*_=self.prior(STRUCTURED_DIRECT,raw=ambiguous)
            transport=Mock()
            with self.assertRaises(Exception):self.run_final(r,transport)
            transport.assert_not_called()

    def test_timeout_child_never_replayed(self):
        r,*_=self.prior()
        transport=Mock(side_effect=TransportFailure("timeout"))
        for i in range(2):
            with self.assertRaises(Exception):self.run_final(r,transport)
        transport.assert_called_once();self.admit.assert_called_once()

    def test_literal_review_preserves_names_without_wrong_mailbox(self):
        value=final()
        value["contacts"].append(row("Dana Person","Procurement Manager","pat@synthetic.example","Dana Person Procurement Manager."))
        result=inspect_candidates(value,COMPANY,{URL:TEXT})
        self.assertEqual(len(result["candidates"]),2)
        self.assertEqual({i["reason"] for i in result["issues"]},
                         {"shared_or_ineligible_mailbox_not_personal","person_role_original_not_bound","mailbox_not_in_person_role_quote"})
        self.assertFalse(result["outbound_authorized"])

    def test_same_paragraph_does_not_prove_another_persons_role_or_email(self):
        value=final()
        value["contacts"]=[
            row("Dana Person","Purchasing Engineer","pat@synthetic.example",TEXT),
            row("Dana Person","Procurement Manager","pat@synthetic.example",TEXT),
            row("Pat Buyer","Purchasing Engineer","pat@synthetic.example",TEXT)]
        result=inspect_candidates(value,COMPANY,{URL:TEXT})
        self.assertEqual([x["name"] for x in result["candidates"]],["Dana Person","Pat Buyer"])
        self.assertIsNone(result["candidates"][0]["literal_mailbox_candidate"])
        self.assertEqual(result["candidates"][1]["literal_mailbox_candidate"],"pat@synthetic.example")
        self.assertEqual({x["reason"] for x in result["issues"]},
                         {"person_role_original_not_bound","mailbox_not_in_person_role_quote"})
