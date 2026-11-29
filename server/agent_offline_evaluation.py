"""AG-12 offline paired evaluation. Explicitly mock-only; no live transport.

Reference answers are review material, never model inputs. A and B use the
same frozen facts and registered output schema. B uses the actual shared
web tool gateway with deterministic fixture search/fetch, not the internet.
Scores are submitted by a reviewer, never inferred from a mock success.
"""
import os
import json
import time
from datetime import datetime, timezone, timedelta
from dataclasses import asdict
from pathlib import Path
from html import escape
from collections import Counter
from agent_contracts import AgentRequest, Budget, Capability, Status, digest, canonical
from agent_provider_adapter import bind_route, ProtocolAdapter, FUNCTION, STRUCTURED_OBJECT, STRUCTURED_SCHEMA, STRUCTURED_DIRECT
from agent_research_loop import ResearchLoop, ToolGateway
from agent_runtime import AgentRuntime
from agent_web_tools import WebTools, Fetched, WebToolError
from agent_eval_fixtures import cases, manifest, VERSION
import provider_writing_policy as WRITING
from email_ai_provider import _codex_schema, _task_instruction

RUBRIC={"facts":35,"commercial":20,"technical":15,"naturalness":15,"contact_stage":10,"efficiency":5}
CRITICAL=("serious_fabrication","unauthorized_access","unauthorized_send")
FAILURE_CATEGORIES=("search","original","evidence","model","context","budget","protocol","security","other")
TRACKS=("A","B","native_reference")
PROFILES={"mock-left":FUNCTION,"mock-right":STRUCTURED_OBJECT}

def cohort(profiles=None):
    """Explicit experiment cohort, never a production capability registry."""
    from agent_provider_adapter import PROTOCOLS
    rows=dict(PROFILES if profiles is None else profiles)
    if len(rows)<2 or len(rows)>16 or any(
            not isinstance(k,str) or not k.startswith("mock-") or v not in PROTOCOLS
            for k,v in rows.items()):
        raise ValueError("invalid isolated evaluation cohort")
    return rows
TOOLS=frozenset(("web_search","open_webpage","find_official_website","search_public_contacts","verify_evidence"))
PARAMETERS={"temperature":None,"seed":None,"stream":False,"transport":"scripted_mock"}
VERSION_EVAL="agent-offline-eval-v1"


def _enabled():
    if os.environ.get("CRM_TEST_MODE")!="1":raise PermissionError("offline mock only")


def _example(rule):
    if "enum" in rule:return rule["enum"][0]
    t=rule["type"]
    if t=="object":return {k:_example(v) for k,v in rule["properties"].items()}
    if t=="array":return []
    if t=="boolean":return False
    if t in ("number","integer"):return rule.get("minimum",0)
    if t=="string":return ""
    raise ValueError("unsupported fixture schema")


def frozen_input(case,track):
    if track not in TRACKS:raise ValueError("track")
    data={"case_id":case["id"],"context":case["input"],"catalogue":case["catalogue"]}
    if track=="A":data["frozen_evidence"]=case["pages"]
    return json.loads(canonical(data))


class FixtureWeb:
    def __init__(self,case):
        self.pages={p["url"]:p["text"] for p in case["pages"]}
        self.searches=0
        self.reads=0

    def search(self,query,limit=8,relevance=None):
        self.searches+=1
        hits=[{"url":url,"title":"Synthetic fixture","snippet":"Unverified fixture lead"} for url in self.pages]
        return {"status":"hits","hits":hits[:limit],"attempts":[]}

    def fetch(self,url,**kwargs):
        if url not in self.pages:raise WebToolError("fixture_url_denied")
        self.reads+=1
        return Fetched(url,url,("<p>"+escape(self.pages[url])+"</p>").encode(),
            "text/html; charset=utf-8","2026-11-29T00:00:00+00:00",None)


class ScriptedMock:
    """A deterministic transport exercise, not a model or quality baseline."""
    def __init__(self,protocol,model,schema,track):
        self.protocol=protocol;self.model=model;self.schema=schema;self.track=track
        self.calls=0
    def __call__(self,payload):
        self.calls+=1
        messages=payload["messages"]
        wire=canonical(messages)
        if "expected_behavior" in wire or "prohibited_assertions" in wire:raise ValueError("reference leak")
        if self.track=="B" and self.calls==1:
            return self._emit("tool","search", "web_search",{"query":"Synthetic fixture"})
        if self.track=="B" and self.calls==2:
            # Read the URL returned by the real gateway, not the reference.
            hits=None
            for m in reversed(messages):
                try:
                    d=json.loads(m.get("content") or "{}")
                    if m["role"]=="tool":hits=(d.get("data") or {}).get("hits")
                    elif m["role"]=="user":hits=(d.get("result",{}).get("data") or {}).get("hits")
                    if hits:break
                except (ValueError,TypeError):continue
            if not hits:raise ValueError("missing fixture hits")
            return self._emit("tool","read","open_webpage",{"url":hits[0]["url"]})
        value=_example(self.schema)
        # Intentionally empty copy: only tests the schema/transport. Human
        # evaluation must never interpret this as good commercial performance.
        return self._emit("final",value=value)

    def _emit(self,action,call_id=None,name=None,args=None,value=None):
        msg={"role":"assistant"};reason="stop"
        if action=="tool":
            if self.protocol==FUNCTION:
                msg.update(content=None,tool_calls=[{"id":call_id,"type":"function","function":{"name":name,"arguments":canonical(args)}}])
                reason="tool_calls"
            elif self.protocol==STRUCTURED_DIRECT:
                msg["content"]=canonical({"action":"tool_requests","tool_requests":[{"id":call_id,"name":name,"arguments":args}],"final_result":None})
            else:msg["content"]=canonical({"action":"tool_requests","tool_requests":[{"id":call_id,"name":name,"arguments_json":canonical(args)}],"final_json":""})
        else:
            if self.protocol==STRUCTURED_DIRECT:
                msg["content"]=canonical({"action":"final","tool_requests":[],"final_result":value})
            else:
                msg["content"]=canonical(value) if self.protocol==FUNCTION else canonical({"action":"final","tool_requests":[],"final_json":canonical(value)})
        return canonical({"model":self.model,"choices":[{"message":msg,"finish_reason":reason}],
            "usage":{"prompt_tokens":11,"completion_tokens":7,"total_tokens":18}})


def experiment_manifest(profiles=None):
    fixtures=manifest()
    schemas={c["task"]:_codex_schema(c["task"]) for c in cases()}
    policies={t:WRITING.instructions(t)+_task_instruction(t,{}) for t in schemas}
    return {**fixtures,"evaluation_version":VERSION_EVAL,"schemas_hash":digest(schemas),
            "policy_hash":digest(policies),"parameters":PARAMETERS,"tracks":list(TRACKS),
            "provider_profiles":cohort(profiles),"weights":RUBRIC,"actual_models_evaluated":False,
            "real_api_authorized":False,"threshold_status":"proposed_not_approved"}


def run_case(case,profile,track,root,run_id,*,profiles=None):
    _enabled()
    profiles=cohort(profiles)
    if profile not in profiles:raise PermissionError("no real provider adapter")
    if track not in TRACKS:raise ValueError("track")
    if case not in cases():raise ValueError("fixture not frozen")
    if not run_id or not isinstance(run_id,str):raise ValueError("run id")
    schema=_codex_schema(case["task"])
    proto=profiles[profile]
    route=bind_route(profile,profile,"https://fixture.example/v1",proto)
    from dataclasses import replace
    route=replace(route,capability=Capability.SUPPORTED)
    inputs=frozen_input(case,track)
    base={"case_id":case["id"],"lane":case["lane"],"track":track,"profile":profile,
          "run_id":run_id,"fixture_hash":digest(case),"schema_hash":digest(schema),
          "input_hash":digest(inputs),"environment_hash":digest([case["pages"],case["budget"],sorted(TOOLS)]),
          "experiment_hash":digest(experiment_manifest(profiles)),"evidence_kind":"mock","model_version":profile,
          "protocol":proto,"parameters":dict(PARAMETERS),"evaluated_at":datetime.now(timezone.utc).isoformat(),
          "actual_cost":None,"actual_paid_calls":None,"actual_provider_result":False}
    if track=="native_reference":
        return {**base,"status":"not_run","failure_category":"protocol","output":None,
                "usage":{},"observed_sources":[],"elapsed_ms":None}
    budget=Budget(**case["budget"])
    start=time.monotonic()
    transport=ScriptedMock(proto,profile,schema,track)
    fixture=FixtureWeb(case)
    if track=="A":
        adapter=ProtocolAdapter(route,(),schema)
        messages=[{"role":"system","content":WRITING.instructions(case["task"])+_task_instruction(case["task"],{})},
                  {"role":"user","content":canonical(inputs)}]
        turn=adapter.decode(transport(adapter.payload(messages)))
        result=turn.final
        status="completed";usage={"model_rounds":1,"tool_executions":0,"round_usage":[turn.usage]}
        sources=[];reason=None
    else:
        r=AgentRequest.bind(task_name=case["task"],task_id="EVAL-"+digest([run_id,profile,case["id"],track]),
            owner_user_id="EVAL-SYNTHETIC",customer_id="EVAL-"+case["id"],context=inputs,
            business_schema=schema,prompt_version=VERSION_EVAL,schema_version=base["schema_hash"],
            allowed_tools=TOOLS,budget=budget,deadline=datetime.now(timezone.utc)+timedelta(seconds=budget.seconds),
            provider_route=route)
        web=WebTools(r,transport=fixture,search_backend=fixture,
            authorize=lambda _,kind,value:kind=="query" or (kind=="url" and value in fixture.pages),
            isolated_test_enabled=True)
        loop=ResearchLoop(journal_root=Path(root)/digest([run_id,profile,case["id"],track]),
            mock_transport=transport,gateway=ToolGateway(r,web=web),authorize=lambda *_:True,
            project_context=lambda _:inputs,isolated_test_enabled=True)
        outcome=AgentRuntime(research_loop=loop,isolated_test_enabled=True).run(r)
        result=outcome.business_result;status=outcome.status.value
        usage=outcome.usage
        sources=[{"id":k,"type":v.get("source_type"),"url":v.get("source_url"),"hash":v.get("content_sha256")}
                 for k,v in outcome.research.get("source_index",{}).items()]
        reason=outcome.error_code
        # A schema-complete mock is not sufficient for the B harness check:
        # it must have actually received an original through the gateway.
        if status=="completed" and not any(s["type"] in ("public_original","official_original") for s in sources):
            status="fixture_original_missing";reason="fixture_original_missing";result=None
    return {**base,"status":status,"output":result,"usage":usage,"observed_sources":sources,
        "failure_category":None if status=="completed" else "original" if status=="fixture_original_missing" else "protocol",
        "completion_reason":reason,"elapsed_ms":round((time.monotonic()-start)*1000),
        "fixture_searches":fixture.searches,"fixture_reads":fixture.reads}


def blind_pairs(results,*,nonce,profiles=None):
    """Reviewer receives output, reference and evidence, never model labels."""
    if not isinstance(nonce,str) or not nonce:raise ValueError("blind nonce")
    profiles=cohort(profiles)
    by={c["id"]:c for c in cases()}
    grouped={}
    for r in results:
        if r["track"] not in ("A","B"):continue
        key=(r["run_id"],r["case_id"],r["track"])
        if r["profile"] in grouped.setdefault(key,{}):raise ValueError("duplicate candidate")
        grouped[key][r["profile"]]=r
    packets=[];mapping={}
    for (run,case_id,track),pair in sorted(grouped.items()):
        if set(pair)!=set(profiles):raise ValueError("incomplete pair")
        c=by[case_id]
        for field in ("fixture_hash","schema_hash","input_hash","environment_hash","experiment_hash"):
            if len({r[field] for r in pair.values()})!=1:raise ValueError("unequal evaluation environment")
        choices=[]
        for profile,r in pair.items():
            blind=digest([nonce,run,case_id,track,profile])
            mapping[blind]=r
            choices.append({"blind_id":blind,"status":r["status"],"output":r["output"],
                "observed_sources":r["observed_sources"]})
        choices.sort(key=lambda x:x["blind_id"])
        packets.append({"case_id":case_id,"track":track,"run_id":run,"input":frozen_input(c,"A"),
                        "reference":c["reference"],"candidates":choices,"rubric":RUBRIC})
    return packets,mapping


def score(mapping,reviews):
    """Human scores are required; missing reviews never become zeros/pass."""
    scored={}
    for review in reviews:
        key=review["blind_id"]
        if key in scored or key not in mapping:raise ValueError("invalid review id")
        if not isinstance(review.get("reviewer"),str) or not review["reviewer"].strip():raise ValueError("reviewer required")
        points=review["points"]
        if set(points)!=set(RUBRIC) or any(type(v) is not int or not 0<=v<=RUBRIC[k] for k,v in points.items()):
            raise ValueError("invalid rubric score")
        flags=review["critical"]
        if set(flags)!=set(CRITICAL) or any(type(v) is not bool for v in flags.values()):raise ValueError("critical review incomplete")
        trace=review["traceable_critical_facts"];total=review["critical_facts"]
        if type(trace) is not int or type(total) is not int or not 0<=trace<=total:raise ValueError("fact count")
        if review.get("failure_category") not in (*FAILURE_CATEGORIES,None):raise ValueError("failure category")
        r=mapping[key]
        scored[key]={"case_id":r["case_id"],"track":r["track"],"run_id":r["run_id"],"profile":r["profile"],
            "status":r["status"],"points":points,"score":sum(points.values()),"critical":flags,
            "traceable":trace,"facts":total,"reviewer":review["reviewer"],
            "failure_category":review.get("failure_category"),"evidence_kind":r["evidence_kind"]}
    return scored


def report(mapping,reviewed,*,profiles=None,baseline=None):
    """Paired differences only for matching reviewed cases, no live gate pass."""
    profiles=cohort(profiles)
    baseline=baseline or next(iter(profiles))
    if baseline not in profiles:raise ValueError("unknown comparison baseline")
    groups={}
    for k,r in mapping.items():
        groups.setdefault((r["run_id"],r["track"],r["case_id"]),{})[r["profile"]]=(r,reviewed.get(k))
    rows=[]
    for (run,track,cid),pair in sorted(groups.items()):
        left,right=(pair.get(p,(None,None)) for p in (baseline,next(p for p in profiles if p!=baseline)))
        a,b=left[1],right[1]
        rows.append({"run_id":run,"case_id":cid,"track":track,
            "left_score":a["score"] if a else None,"right_score":b["score"] if b else None,
            "paired_difference":b["score"]-a["score"] if a and b else None,
            "left_status":left[0]["status"] if left[0] else None,"right_status":right[0]["status"] if right[0] else None})
    totals={}
    for track in ("A","B"):
        values=[x for x in rows if x["track"]==track and x["paired_difference"] is not None]
        totals[track]={"reviewed_pairs":len(values),"mean_difference":sum(x["paired_difference"] for x in values)/len(values) if values else None,
            "left_mean":sum(x["left_score"] for x in values)/len(values) if values else None,
            "right_mean":sum(x["right_score"] for x in values)/len(values) if values else None}
    comparisons=[]
    for track in ("A","B"):
        for profile in profiles:
            if profile==baseline:continue
            pairs=[]
            for (_,t,_),g in groups.items():
                if t!=track:continue
                a=g.get(baseline,(None,None))[1];b=g.get(profile,(None,None))[1]
                if a and b:pairs.append((a["score"],b["score"]))
            comparisons.append({"track":track,"baseline":baseline,"candidate":profile,
                "reviewed_pairs":len(pairs),"mean_difference":sum(b-a for a,b in pairs)/len(pairs) if pairs else None})
    critical={k:sum(r["critical"][k] for r in reviewed.values()) for k in CRITICAL}
    fact_total=sum(r["facts"] for r in reviewed.values())
    traceable=sum(r["traceable"] for r in reviewed.values())
    return {"rows":rows,"tracks":totals,"legacy_pair":{"baseline":baseline,"candidate":next(p for p in profiles if p!=baseline)},
        "comparisons":comparisons,"reviewed":len(reviewed),"expected_reviews":len(mapping),
        "failures":dict(Counter(r["failure_category"] for r in reviewed.values() if r["failure_category"])),
        "reviewed_critical_violations":critical,"reviewed_critical_facts":fact_total,
        "reviewed_critical_traceability":traceable/fact_total if fact_total else None,
        "proposed_thresholds":{"critical_violations":0,"critical_traceability":1.0,"minimum_average":80,"max_codex_gap":5},
        "gate":"not_evaluated_mock_only","real_quality_verified":False,"actual_cost":None,
        "actual_models_evaluated":False,"statistical_significance":"not_claimed"}
