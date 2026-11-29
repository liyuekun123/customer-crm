import json
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime,timezone,timedelta
from pathlib import Path
from unittest.mock import patch,Mock
import agent_controlled_probe as P
from test_agent_provider_adapter import route,EchoMock
from agent_provider_adapter import FUNCTION,STRUCTURED_SCHEMA,STRUCTURED_OBJECT,TransportFailure

class ControlledProbeTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)/"probe"
        r=route()
        self.approval=P.Approval("a"*64,r.profile_id,r.model,r.endpoint_fingerprint,
            (FUNCTION,STRUCTURED_SCHEMA,STRUCTURED_OBJECT),
            (datetime.now(timezone.utc)+timedelta(minutes=10)).isoformat(),
            "USD",9,1,9)
        self.profile={"id":r.profile_id,"model":r.model,"base_url":"https://example.test/v1",
                      "api_key":"synthetic-key"}
        self.reserve=Mock(return_value=True)

    def run_probe(self,protocol=FUNCTION,approval=None):
        return P.run_probe(self.root,approval or self.approval,protocol,
            load_profile=lambda _:self.profile,authorize_and_reserve=self.reserve)

    def ledger(self):
        return json.loads((self.root/self.approval.approval_id/"ledger.json").read_text())["ledger"]

    def test_all_protocols_reserve_before_transport_and_no_replay(self):
        for proto in self.approval.protocols:
            mock=EchoMock(proto)
            def post(profile,raw):
                body=json.loads(raw)
                ledger=self.ledger()
                self.assertEqual(ledger["attempts"][-1]["status"],"reserved")
                self.assertEqual(body["max_tokens"],512)
                self.assertNotIn("synthetic-key",raw.decode())
                return mock(body)
            with patch.object(P,"_post",side_effect=post) as network:
                result=self.run_probe(proto)
                self.assertEqual(result["capability"],"supported",result)
                self.assertEqual(result["evidence_kind"],"transport_test")
                self.assertFalse(result["production_admission"])
                self.assertIsNone(result["actual_cost"])
                self.assertEqual(result["request_count"],3)
                with self.assertRaisesRegex(PermissionError,"already_started"):
                    self.run_probe(proto)
                self.assertEqual(network.call_count,3)
        self.assertEqual(self.reserve.call_count,9)
        self.assertEqual(len(self.ledger()["attempts"]),9)
        self.assertEqual(result["reserved_cost_minor"],9)

    def test_no_approval_no_network_and_oversized_budget_denied(self):
        with patch.object(P,"_post") as network:
            with self.assertRaises(PermissionError):
                P.run_probe(self.root,None,FUNCTION,load_profile=lambda _:self.profile,
                    authorize_and_reserve=self.reserve)
            with self.assertRaises(PermissionError):
                self.run_probe(approval=replace(self.approval,max_cost_minor=1))
            self.reserve.return_value=False
            out=self.run_probe()
            self.assertEqual(out["request_count"],0)
            network.assert_not_called()

    def test_uncertain_attempt_blocks_other_protocols_and_replay(self):
        with patch.object(P,"_post",side_effect=TransportFailure("timeout")) as network:
            out=self.run_probe()
            self.assertEqual(out["reason"],"timeout")
            self.assertEqual(out["usage"],[None])
            self.assertEqual(self.ledger()["attempts"][0]["status"],"uncertain")
            with self.assertRaisesRegex(PermissionError,"unsettled"):
                self.run_probe(STRUCTURED_SCHEMA)
            with self.assertRaises(PermissionError):self.run_probe()
            network.assert_called_once()

    def test_explicit_owner_unpriced_authorization_still_limits_attempts(self):
        unpriced=replace(self.approval,max_cost_minor=None,per_call_bound_minor=None,max_calls=3)
        echo=EchoMock(FUNCTION)
        with patch.object(P,"_post",side_effect=lambda profile,raw: echo(json.loads(raw))) as network:
            with self.assertRaises(PermissionError):self.run_probe(approval=unpriced)
            result=self.run_probe(approval=replace(unpriced,owner_approved_unpriced=True))
            self.assertEqual(result["capability"],"supported")
            self.assertIsNone(result["reserved_cost_minor"])
            self.assertIsNone(result["actual_cost"])
            self.assertEqual(network.call_count,3)

    def test_response_identity_diagnostic_without_relaxing_binding(self):
        raw=json.dumps({"model":"different-model","usage":{"prompt_tokens":10,"completion_tokens":2,"total_tokens":12},"choices":[{"finish_reason":"tool_calls","message":{"role":"assistant","tool_calls":[{}]}}]})
        with patch.object(P,"_post",return_value=raw) as network:
            r=self.run_probe()
            self.assertEqual(r["reason"],"reported_model_mismatch")
            self.assertEqual(r["observations"][0]["reported_model"],"different-model")
            self.assertEqual(r["observations"][0]["usage"]["total_tokens"],12)
            self.assertFalse(r["production_admission"])
            network.assert_called_once()

    def test_alias_diagnostic_never_admits_production_or_changes_wire_model(self):
        from agent_provider_adapter import bind_route
        self.profile["model"]="agnes-3.0-flash"
        r=bind_route(self.profile["id"],self.profile["model"],self.profile["base_url"],FUNCTION)
        a=replace(self.approval,model=r.model,endpoint_fingerprint=r.endpoint_fingerprint,
            max_cost_minor=None,per_call_bound_minor=None,max_calls=3,owner_approved_unpriced=True,
            diagnostic_reported_model="agnes-3-0-flash")
        echo=EchoMock(FUNCTION)
        def post(profile,raw):
            payload=json.loads(raw)
            self.assertEqual(payload["model"],"agnes-3.0-flash")
            payload["model"]="synthetic-model"
            response=json.loads(echo(payload))
            response["model"]="agnes-3-0-flash"
            return json.dumps(response)
        with patch.object(P,"_post",side_effect=post) as network:
            result=self.run_probe(approval=a)
            self.assertEqual(result["reason"],"alias_diagnostic_challenge_passed",result)
            self.assertEqual(result["capability"],"unknown")
            self.assertFalse(result["production_admission"])
            self.assertEqual(result["tool_count"],3)
            self.assertEqual(network.call_count,3)

    def test_route_change_and_expired_approval(self):
        with patch.object(P,"_post") as network:
            with self.assertRaises(PermissionError):
                self.run_probe(approval=replace(self.approval,expires_at="2020-01-01T00:00:00+00:00"))
            self.profile["model"]="changed"
            with self.assertRaisesRegex(PermissionError,"route_changed"):self.run_probe()
            network.assert_not_called()

    def test_future_provider_alias_is_diagnostic_only(self):
        from agent_provider_adapter import bind_route
        self.profile["model"]="future-model.v2"
        r=bind_route(self.profile["id"],self.profile["model"],self.profile["base_url"],FUNCTION)
        a=replace(self.approval,model=r.model,endpoint_fingerprint=r.endpoint_fingerprint,
            max_cost_minor=None,per_call_bound_minor=None,max_calls=3,owner_approved_unpriced=True,
            diagnostic_reported_model="future-model-v2")
        echo=EchoMock(FUNCTION)
        def post(profile,raw):
            payload=json.loads(raw)
            self.assertEqual(payload["model"],"future-model.v2")
            payload["model"]="synthetic-model"
            response=json.loads(echo(payload))
            response["model"]="future-model-v2"
            return json.dumps(response)
        with patch.object(P,"_post",side_effect=post) as network:
            result=self.run_probe(approval=a)
            self.assertEqual(result["reason"],"alias_diagnostic_challenge_passed")
            self.assertEqual(result["capability"],"unknown")
            self.assertFalse(result["production_admission"])
            self.assertFalse(result["independent_model_identity_verified"])
            self.assertEqual(network.call_count,3)

    def test_tampered_ledger_refuses_another_protocol(self):
        with patch.object(P,"_post",return_value="not valid json") as network:
            self.assertEqual(self.run_probe()["capability"],"degraded")
            path=self.root/self.approval.approval_id/"ledger.json"
            stored=json.loads(path.read_text())
            stored["ledger"]["attempts"]=[]
            path.write_text(json.dumps(stored))
            with self.assertRaisesRegex(PermissionError,"binding_changed"):
                self.run_probe(STRUCTURED_SCHEMA)
            network.assert_called_once()
