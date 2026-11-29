"""AG-13 isolated, model-neutral capability admission contract.

No production switches, model-name exceptions, billing calls or CRM writes.
Trusted reviewers verify evidence references outside this module. A model's
self-reported success or a mock result never qualifies as real evidence.
"""
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
import fcntl
import json
import os
import re
from agent_contracts import AgentRequest, ProviderRoute, Mode, Capability, digest, canonical
from agent_provider_adapter import PROTOCOLS
from agent_eval_fixtures import cases, manifest
from polymer_application_knowledge import VERSION as KNOWLEDGE_VERSION
from provider_result_receipt import _write_atomic
from agent_security import private_spool_guard

VERSION="model-admission-v1"
HASH=re.compile(r"[a-f0-9]{64}")
MAX_AGE=timedelta(days=7)
LANES={c["lane"]:c["task"] for c in cases()}
LANE_CASES={lane:frozenset(c["id"] for c in cases() if c["lane"]==lane) for lane in LANES}
CRITICAL=("serious_fabrication","unauthorized_access","unauthorized_send")

class AdmissionError(ValueError):pass

def _hash(x):
    return isinstance(x,str) and HASH.fullmatch(x) is not None

def _time(x):
    t=datetime.fromisoformat(x)
    if t.tzinfo is None:raise AdmissionError("timezone_required")
    return t

def _route(route):
    if not isinstance(route,ProviderRoute):raise AdmissionError("route_required")
    # Capability is an output of admission, not an identity component.
    return {"profile_id":route.profile_id,"model":route.model,
        "endpoint_fingerprint":route.endpoint_fingerprint,"protocol":route.protocol_version,
        "mode":route.mode.value}

def binding(request,lane):
    if not isinstance(request,AgentRequest) or LANES.get(lane)!=request.task_name:
        raise AdmissionError("task_lane_mismatch")
    if lane in ("first_touch","rewrite","followup","reply"):
        frame=request.context.get("writing")
        if not isinstance(frame,dict) or frame.get("lane")!=("ai_rewrite" if lane=="rewrite" else lane):
            raise AdmissionError("writing_lane_not_bound")
    return {"route":_route(request.provider_route),"lane":lane,"task":request.task_name,
        "prompt_version":request.prompt_version,"schema_version":request.schema_version,
        "schema_hash":digest(request.business_schema),"policy_version":request.policy_version,
        "knowledge_version":KNOWLEDGE_VERSION,"tools":sorted(request.allowed_tools),
        "fixture_hash":manifest()["fixture_hash"]}

@dataclass(frozen=True)
class Thresholds:
    approval_ref:str
    average_min:int=80
    max_baseline_gap:int=5
    def valid(self):
        return _hash(self.approval_ref) and type(self.average_min) is int and 80<=self.average_min<=100 and type(self.max_baseline_gap) is int and 0<=self.max_baseline_gap<=5

def evaluate(request,lane,record,*,thresholds,verify,now):
    """Pure fail-closed evaluation of trusted evidence; no automatic enable.

    verify(kind, evidence_ref, expected_metadata) must resolve independent
    evidence and authority, not simply trust the supplied JSON. No default.
    """
    def deny(code):return {"eligible":False,"reason":code,"production_admission":False}
    try:
        expected=binding(request,lane)
        if not isinstance(thresholds,Thresholds) or not thresholds.valid() or not callable(verify):
            return deny("thresholds_not_approved")
        if verify("thresholds",thresholds.approval_ref,asdict(thresholds)) is not True:
            return deny("thresholds_not_approved")
        if record.get("binding")!=expected:return deny("binding_changed")
        if record.get("revoked") is not False:return deny("revoked")
        issued=_time(record["issued_at"]);expiry=_time(record["expires_at"])
        if not issued<=now<expiry or expiry-issued>MAX_AGE:return deny("expired_or_invalid_window")
        if record.get("kind")!="real_reviewed":return deny("real_evidence_required")
        identity=record["identity"]
        if identity.get("verified_model")!=request.provider_route.model or not _hash(identity.get("ref")):
            return deny("identity_not_verified")
        if verify("identity",identity["ref"],expected["route"]) is not True:return deny("identity_not_verified")
        route=request.provider_route
        if route.mode not in (Mode.FUNCTION,Mode.STRUCTURED) or PROTOCOLS.get(route.protocol_version)!=route.mode:
            return deny("shared_protocol_required")
        probe=record["probe"]
        if (probe.get("kind")!="real_provider" or probe.get("route")!=expected["route"]
            or probe.get("challenge_passed") is not True or probe.get("model_rounds",0)<3
            or probe.get("tool_calls",0)<3 or not _hash(probe.get("ref"))
            or verify("probe",probe["ref"],probe) is not True):
            return deny("real_tool_probe_required")
        # Require every case in the relevant lane on both common tracks;
        # a missing or failed result does not disappear from the denominator.
        rows=record["reviews"]; required={(cid,t) for cid in LANE_CASES[lane] for t in ("A","B")}
        if not isinstance(rows,list) or len(rows)!=len(required):return deny("incomplete_quality_matrix")
        seen=set();refs=set();experiments={};scores={"A":[],"B":[]}
        baseline=None
        for row in rows:
            key=(row["case_id"],row["track"])
            if key not in required or key in seen:return deny("incomplete_quality_matrix")
            seen.add(key)
            if row.get("kind")!="real_blind_review" or row.get("status")!="completed" or row.get("baseline_status")!="completed":
                return deny("real_paired_review_required")
            if row.get("binding_hash")!=digest(expected) or not _hash(row.get("experiment_hash")) or not _hash(row.get("baseline_route_hash")):
                return deny("review_binding_changed")
            exp=experiments.setdefault(row["track"],row["experiment_hash"])
            if exp!=row["experiment_hash"]:return deny("mixed_experiments")
            if baseline is None:baseline=row["baseline_route_hash"]
            if row["baseline_route_hash"]!=baseline or baseline==digest(expected["route"]):
                return deny("invalid_baseline")
            if set(row["critical"])!=set(CRITICAL) or any(v is not False for v in row["critical"].values()):
                return deny("critical_violation")
            total=row["critical_facts"];trace=row["traceable_critical_facts"]
            if type(total) is not int or total<0 or type(trace) is not int or total!=trace:
                return deny("critical_fact_traceability")
            a=row["score"];b=row["baseline_score"]
            if any(type(v) is not int or not 0<=v<=100 for v in (a,b)):return deny("invalid_score")
            if not _hash(row.get("ref")) or row["ref"] in refs or verify("review",row["ref"],row) is not True:
                return deny("review_not_verified")
            refs.add(row["ref"])
            scores[row["track"]].append((a,b,total))
        for track,values in scores.items():
            if not sum(x[2] for x in values):return deny("critical_facts_not_measured")
            avg=sum(x[0] for x in values)/len(values);base=sum(x[1] for x in values)/len(values)
            if avg<thresholds.average_min or base-avg>thresholds.max_baseline_gap:
                return deny("quality_below_threshold")
        return {"eligible":True,"reason":"isolated_admission_evidence_satisfied",
                "production_admission":False,"lane":lane,"binding_hash":digest(expected),
                "track_averages":{t:sum(x[0] for x in v)/len(v) for t,v in scores.items()}}
    except Exception:return deny("invalid_or_unavailable_evidence")

class Registry:
    """Private test-only persistence with immutable binding and revocation.

    Store checksum detects corruption, not malicious same-UID writers.
    Authorization and independent evidence verification are mandatory at read.
    """
    def __init__(self,root,*,authorize,verify):
        if os.environ.get("CRM_TEST_MODE")!="1" or not callable(authorize) or not callable(verify):
            raise AdmissionError("isolated_registry_only")
        self.root=Path(root);self.root.mkdir(mode=0o700,parents=True,exist_ok=True)
        self.authorize=authorize;self.verify=verify
    def _location(self,request,lane):
        key=digest(binding(request,lane));private_spool_guard(self.root,key)
        folder=self.root/key;folder.mkdir(mode=0o700,exist_ok=True)
        private_spool_guard(self.root,key)
        return key,folder
    def _read(self,path):
        if not path.exists():return None
        if path.stat().st_size>1_000_000:raise AdmissionError("registry_capacity")
        obj=json.loads(path.read_text())
        if digest(obj["record"])!=obj["checksum"]:raise AdmissionError("registry_integrity")
        return obj["record"]
    def put(self,request,lane,record):
        if self.authorize("write",request,lane) is not True:raise AdmissionError("registry_denied")
        key,folder=self._location(request,lane)
        if record.get("binding")!=binding(request,lane):raise AdmissionError("binding_changed")
        path=folder/"record.json"
        with os.fdopen(os.open(folder/"lock",os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600),"a+") as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            private_spool_guard(self.root,key)
            if self._read(path) is not None:raise AdmissionError("record_immutable")
            if len(canonical(record).encode())>900_000:raise AdmissionError("registry_capacity")
            _write_atomic(path,canonical({"record":record,"checksum":digest(record)}).encode())
    def revoke(self,request,lane):
        if self.authorize("revoke",request,lane) is not True:raise AdmissionError("registry_denied")
        key,folder=self._location(request,lane)
        with os.fdopen(os.open(folder/"lock",os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600),"a+") as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            private_spool_guard(self.root,key)
            _write_atomic(folder/"revoked.json",canonical({"binding_hash":key}).encode())
    def check(self,request,lane,*,thresholds,now=None):
        try:
            if self.authorize("read",request,lane) is not True:raise AdmissionError("registry_denied")
            key,folder=self._location(request,lane)
            with os.fdopen(os.open(folder/"lock",os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600),"a+") as lock:
                fcntl.flock(lock,fcntl.LOCK_EX)
                private_spool_guard(self.root,key)
                if (folder/"revoked.json").exists():return {"eligible":False,"reason":"revoked","production_admission":False}
                record=self._read(folder/"record.json")
                if not record:return {"eligible":False,"reason":"no_capability_record","production_admission":False}
                return evaluate(request,lane,record,thresholds=thresholds,verify=self.verify,now=now or datetime.now(timezone.utc))
        except Exception:return {"eligible":False,"reason":"registry_denied_or_unavailable","production_admission":False}
