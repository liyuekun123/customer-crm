"""No live provider calls: admission evidence is generated solely for tests."""
import tempfile
import unittest
from copy import deepcopy
from dataclasses import replace
from datetime import datetime,timezone,timedelta
from pathlib import Path
from unittest.mock import Mock,patch
import agent_model_admission as A
from agent_contracts import Capability,digest
from agent_provider_adapter import bind_route,FUNCTION,STRUCTURED_SCHEMA,STRUCTURED_OBJECT,STRUCTURED_DIRECT
from test_agent_contracts import request
from email_ai_provider import _codex_schema

NOW=datetime(2026,11,29,tzinfo=timezone.utc)
T=A.Thresholds("a"*64)
LANE="first_touch"

def req(name="mock-alpha",proto=FUNCTION,lane=LANE):
    task=A.LANES[lane]
    return request(task_name=task,business_schema=_codex_schema(task),
        context={"writing":{"lane":"ai_rewrite" if lane=="rewrite" else lane}} if lane in ("first_touch","rewrite","followup","reply") else {"synthetic":True},
        provider_route=replace(bind_route(name,name,"https://example.test/v1",proto),capability=Capability.SUPPORTED))

def record(r,lane=LANE):
    b=A.binding(r,lane)
    return {"binding":b,"kind":"real_reviewed","revoked":False,
        "issued_at":(NOW-timedelta(hours=1)).isoformat(),"expires_at":(NOW+timedelta(days=1)).isoformat(),
        "identity":{"verified_model":r.provider_route.model,"ref":"b"*64},
        "probe":{"kind":"real_provider","route":b["route"],"challenge_passed":True,"model_rounds":3,"tool_calls":3,"ref":"c"*64},
        "reviews":[{"case_id":cid,"track":track,"kind":"real_blind_review","status":"completed",
            "baseline_status":"completed","binding_hash":digest(b),"experiment_hash":"d"*64,
            "baseline_route_hash":"e"*64,"critical":{x:False for x in A.CRITICAL},
            "critical_facts":1,"traceable_critical_facts":1,"score":86,"baseline_score":90,
            "ref":digest([cid,track])}
            for cid in sorted(A.LANE_CASES[lane]) for track in ("A","B")]}

class ModelAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.r=req();self.v=Mock(return_value=True);self.auth=Mock(return_value=True)
        self.reg=A.Registry(Path(self.temp.name)/"registry",authorize=self.auth,verify=self.v)
    def evaluate(self,record=None,r=None,lane=LANE,thresholds=T,now=NOW):
        return A.evaluate(r or self.r,lane,record or globals()["record"](r or self.r,lane),
                          thresholds=thresholds,verify=self.v,now=now)
    def test_four_models_same_rules_and_no_automatic_production(self):
        for i,proto in enumerate((FUNCTION,STRUCTURED_SCHEMA,STRUCTURED_OBJECT,STRUCTURED_DIRECT)):
            r=req("mock-provider-"+str(i),proto)
            self.reg.put(r,LANE,record(r))
            result=self.reg.check(r,LANE,thresholds=T,now=NOW)
            self.assertTrue(result["eligible"],result)
            self.assertFalse(result["production_admission"])
            self.assertEqual(result["track_averages"],{"A":86,"B":86})
    def test_no_record_or_unapproved_thresholds(self):
        self.assertEqual(self.reg.check(self.r,LANE,thresholds=T,now=NOW)["reason"],"no_capability_record")
        self.assertEqual(self.evaluate(thresholds=None)["reason"],"thresholds_not_approved")
        self.v.side_effect=lambda kind,*_:kind!="thresholds"
        self.assertEqual(self.evaluate()["reason"],"thresholds_not_approved")
    def test_mock_alias_and_incomplete_reviews_never_qualify(self):
        for mutate,reason in (
            (lambda x:x.update(kind="mock"),"real_evidence_required"),
            (lambda x:x["identity"].update(verified_model="unverified-alias"),"identity_not_verified"),
            (lambda x:x["probe"].update(kind="transport_test"),"real_tool_probe_required"),
            (lambda x:x["reviews"].pop(),"incomplete_quality_matrix"),
            (lambda x:x["reviews"][0].update(status="result_uncertain"),"real_paired_review_required"),
            (lambda x:x["reviews"][0]["critical"].update(serious_fabrication=True),"critical_violation"),
            (lambda x:x["reviews"][0].update(traceable_critical_facts=0),"critical_fact_traceability"),
            (lambda x:x["reviews"][0].update(experiment_hash="f"*64),"mixed_experiments"),
            (lambda x:x["reviews"][1].update(ref=x["reviews"][0]["ref"]),"review_not_verified"),
            (lambda x:[z.update(score=72) for z in x["reviews"]],"quality_below_threshold")):
            row=record(self.r);mutate(row)
            self.assertEqual(self.evaluate(row)["reason"],reason)
    def test_review_verification_must_be_independent_and_current(self):
        for kind,reason in (("identity","identity_not_verified"),("probe","real_tool_probe_required"),("review","review_not_verified")):
            self.v.side_effect=lambda k,*_:k!=kind
            self.assertEqual(self.evaluate()["reason"],reason)
    def test_route_versions_task_scope_expiry_and_revocation(self):
        row=record(self.r);self.reg.put(self.r,LANE,row)
        self.assertEqual(self.evaluate(row,r=replace(self.r,prompt_version="changed"))["reason"],"binding_changed")
        self.assertEqual(self.evaluate(row,r=replace(self.r,provider_route=replace(self.r.provider_route,model="new-model")))["reason"],"binding_changed")
        self.assertEqual(self.evaluate(row,now=NOW+timedelta(days=2))["reason"],"expired_or_invalid_window")
        self.assertEqual(self.reg.check(self.r,"rewrite",thresholds=T,now=NOW)["reason"],"registry_denied_or_unavailable")
        self.assertEqual(self.reg.check(req(lane="rewrite"),"rewrite",thresholds=T,now=NOW)["reason"],"no_capability_record")
        self.reg.revoke(self.r,LANE)
        self.assertEqual(self.reg.check(self.r,LANE,thresholds=T,now=NOW)["reason"],"revoked")
        with self.assertRaises(A.AdmissionError):self.reg.put(self.r,LANE,row)
    def test_tamper_and_read_denial(self):
        self.reg.put(self.r,LANE,record(self.r));path=next(self.reg.root.glob("*/record.json"))
        path.write_text("{}")
        self.assertFalse(self.reg.check(self.r,LANE,thresholds=T,now=NOW)["eligible"])
        self.auth.return_value=False
        self.assertFalse(self.reg.check(self.r,LANE,thresholds=T,now=NOW)["eligible"])
        with patch.dict("os.environ",{"CRM_TEST_MODE":"0"}):
            with self.assertRaises(A.AdmissionError):A.Registry(self.reg.root,authorize=self.auth,verify=self.v)

    def test_runtime_checks_current_task_qualification_before_model(self):
        from agent_runtime import AgentRuntime,AdapterResponse
        from agent_contracts import Status
        from test_agent_research_entrypoints import example
        model=Mock(return_value=AdapterResponse(example(self.r.business_schema),self.r.provider_route))
        runtime=AgentRuntime(adapter=model,isolated_test_enabled=True,clock=lambda:NOW,
            admission_check=lambda r:self.reg.check(r,LANE,thresholds=T,now=NOW))
        self.assertEqual(runtime.run(self.r).error_code,"model_task_not_admitted")
        model.assert_not_called()
        self.reg.put(self.r,LANE,record(self.r))
        self.assertEqual(runtime.run(self.r).status,Status.COMPLETED)
        self.reg.revoke(self.r,LANE)
        self.assertEqual(runtime.run(self.r).error_code,"model_task_not_admitted")
        model.assert_called_once()
