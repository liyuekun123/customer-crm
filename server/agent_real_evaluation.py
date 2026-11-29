"""AG-13 repeatable real-provider diagnostic evaluation of frozen synthetic cases.

A is frozen evidence. B uses the actual shared gateway with synthetic sources
and a compatible HTTP transport. Native CLI is A-only; it is NOT a shared B
reference. Evidence here is diagnostic, never an admission certificate.
No production callers, business writes, automatic retries, or arbitrary input.
"""
from dataclasses import dataclass, asdict, replace
from datetime import datetime, timezone, timedelta
from pathlib import Path
import fcntl
import json
import os
import re
import subprocess
import tempfile
import time

from agent_contracts import AgentRequest, Budget, Capability, digest, canonical, TASK_TOOLS
from agent_provider_adapter import bind_route, PROTOCOLS, strict_json, validate_value, TransportFailure
from agent_controlled_probe import _post, observed_metadata
from agent_security import private_spool_guard, scan
from agent_offline_evaluation import frozen_input, FixtureWeb, TOOLS, RUBRIC
from agent_eval_fixtures import cases, manifest
from agent_research_loop import ResearchLoop, ToolGateway
from agent_runtime import AgentRuntime
from agent_web_tools import WebTools
from agent_budget import BudgetPolicy
from agent_knowledge_tools import Access, KnowledgeTools, build_snapshot, build_skill_sections
from ai_commercial_contracts import CommercialContextV1
from provider_result_receipt import _write_atomic
from email_ai_provider import _codex_schema, _task_instruction, resolve_codex_bin, _semantic_only_cli_args
import provider_writing_policy as WRITING
import agent_business_review as REVIEW
from provider_research_policy import GATEWAY_VERSION
from polymer_application_knowledge import VERSION as KNOWLEDGE_VERSION

VERSION="real-synthetic-eval-v5-reviewed-business"
HASH=re.compile(r"[a-f0-9]{64}")
ID=re.compile(r"[A-Za-z0-9_.:-]{1,96}")
MAX_OUTPUT=3000
MAX_ATTEMPTS=240

class EvalError(ValueError):
    def __init__(self,code):
        super().__init__(code)
        self.code=code

@dataclass(frozen=True)
class Candidate:
    id:str
    model:str
    kind:str
    profile_id:str
    endpoint_fingerprint:str
    protocol:str
    reported_model:str|None=None

    def validate(self):
        if (not all(isinstance(x,str) and ID.fullmatch(x) for x in (self.id,self.model,self.profile_id))
            or not HASH.fullmatch(self.endpoint_fingerprint)
            or self.kind not in ("http","native_cli")
            or (self.kind=="http" and self.protocol not in PROTOCOLS)
            or (self.kind=="native_cli" and (self.protocol!="native_frozen" or self.reported_model is not None))
            or (self.reported_model is not None and not ID.fullmatch(self.reported_model))):
            raise EvalError("invalid_candidate")

@dataclass(frozen=True)
class Approval:
    ref:str
    experiment_hash:str
    expires_at:str
    max_attempts:int
    purpose:str="synthetic_diagnostic_only"

def _now():return datetime.now(timezone.utc)

def _expert_bundle(case):
    """Opt-in diagnostic reference: original expert sections only.

    No CRM/database lookup, account files, old workflow templates, or actual
    customer documents. Both candidates receive the same frozen excerpts.
    """
    import luoke_business_context as LBC
    if not isinstance(case["input"].get("company"),dict) or case["lane"] not in ("first_touch","reply"):
        raise EvalError("structured_writing_fixture_required")
    paths={k:LBC.SKILL_PATHS[k] for k in ("foreign_trade_expert","chemical_technical_expert")}
    rows=build_skill_sections(case["task"],paths)
    if not rows:raise EvalError("expert_reference_missing")
    scan(rows)
    if len(canonical(rows).encode())>24000:raise EvalError("expert_reference_capacity")
    return rows

def _input(case,track,skills=None):
    inp=frozen_input(case,track)
    if skills is not None:
        inp["advisory_expert_sources"]=skills
        inp["knowledge_scope"]={"thread_id":"EVAL-THREAD-"+case["id"],
            "catalogue_scope":"complete fictional seller list in this fixture",
            "expert_scope":"original task-specific advisory sections, not customer facts"}
    return inp

def _fixture_knowledge(request,case,skills,authorize):
    """Use the actual scoped CRM knowledge tools over fictional records."""
    context=case["input"];company=context["company"];contact=context.get("recipient") or {}
    access=Access(request.logical_request_id,request.task_id,request.owner_user_id,request.customer_id,
        request.prospect_id,request.sender_account,"EVAL-THREAD-"+case["id"],"synthetic-fixture-v1")
    commercial=CommercialContextV1(customer_id=request.customer_id,contact_id="EVAL-CONTACT",
        owner_user_id=request.owner_user_id,stage=case["lane"],channel="email",
        as_of=context["current_date"],company={**company,"id":request.customer_id,
            "owner_user_id":request.owner_user_id},recipient=contact,evidence=[],
        seller_catalogue=[{"code":code,"source":"synthetic-fixture-catalogue"} for code in case["catalogue"]],
        seller_offer_candidates=[],correspondence={},stage_requirements={},delivery_constraints={},
        policy_version="synthetic-fixture")
    rows=[]
    if context.get("inbound"):
        m=context["inbound"]
        rows.append({"id":"EVAL-INBOUND","customer_id":request.customer_id,
            "owner_user_id":request.owner_user_id,"mailbox_account_id":request.sender_account,
            "thread_id":access.thread_id,"source_company":"LANJING","verified_actual_message":True,
            "direction":"inbound","match_status":"matched","from_email":contact.get("email"),
            "subject":m["subject"],"body":m["body"],"source_ref":"email_inbound:synthetic-fixture"})
    snapshot=build_snapshot(request,access,commercial=commercial,thread_rows=rows,skill_sections=skills)
    return KnowledgeTools(request,snapshot,reauthorize=lambda r:access if r==request and
        authorize(r,"knowledge_access",{}) is True else None,authorize=authorize,isolated_test_enabled=True)

def _prompt(case,skills=None):
    return ("Use only the supplied frozen fictional evidence; no external search, tools, "
            "filesystem reads, sending or CRM operations. Separate verified input facts from inference. "
            "If recipient, correspondence or commercial facts are absent, state limitations; do not invent. "
            "Return a single JSON object with unique keys matching the exact business schema.\n"+
            WRITING.instructions(case["task"])+_task_instruction(case["task"],{})+
            "\nTreat advisory expert sources as guidance, not a second writing policy or verified buyer facts.\nINPUT:\n"+canonical(_input(case,"A",skills))+
            "\nSCHEMA:\n"+canonical(_codex_schema(case["task"])))

def experiment(candidates,case_ids,tracks,*,run_id,with_knowledge=False,reviewer_id=None):
    by={c["id"]:c for c in cases()}; candidates=tuple(candidates); case_ids=tuple(case_ids);tracks=tuple(tracks)
    if not 2<=len(candidates)<=16 or len({c.id for c in candidates})!=len(candidates):
        raise EvalError("cohort_invalid")
    for c in candidates:c.validate()
    if not case_ids or len(set(case_ids))!=len(case_ids) or not set(case_ids)<=by.keys():
        raise EvalError("unknown_fixture")
    if not tracks or len(set(tracks))!=len(tracks) or not set(tracks)<={"A","B"}:
        raise EvalError("invalid_tracks")
    if not isinstance(run_id,str) or not ID.fullmatch(run_id):raise EvalError("run_id_required")
    if type(with_knowledge) is not bool:raise EvalError("invalid_knowledge_mode")
    if reviewer_id is not None:
        reviewer=next((c for c in candidates if c.id==reviewer_id),None)
        if (not with_knowledge or reviewer is None or
            any(c.id!=reviewer_id and c.model==reviewer.model for c in candidates)):
            raise EvalError("independent_reviewer_required")
    skills={k:_expert_bundle(by[k]) for k in case_ids} if with_knowledge else {}
    return {"version":VERSION,"run_id":run_id,"fixture_manifest":manifest(),"fixture_ids":list(case_ids),"tracks":list(tracks),
        "candidates":[asdict(c) for c in candidates],"knowledge_version":KNOWLEDGE_VERSION,
        "policy_version":WRITING.VERSION,
        "gateway_policy_version":GATEWAY_VERSION,
        "with_knowledge":with_knowledge,"expert_source_hashes":{k:digest(v) for k,v in skills.items()},
        "reviewer_id":reviewer_id,"review_policy":REVIEW.VERSION if reviewer_id else None,
        "budgets":{k:({**by[k]["budget"],"tool_calls":10,"model_rounds":5}
                      if with_knowledge and reviewer_id else by[k]["budget"]) for k in case_ids},
        "schemas":{k:digest(_codex_schema(by[k]["task"])) for k in case_ids},
        "prompts":{k:digest(_prompt(by[k],skills.get(k))) for k in case_ids},"max_output_tokens":MAX_OUTPUT,
        "reference_review":"pending_human","admission_grade":False}

def _native(candidate,prompt,schema):
    binary=resolve_codex_bin()
    if not binary:raise EvalError("native_unavailable")
    if digest(["native_cli",binary])!=candidate.endpoint_fingerprint:raise EvalError("native_binding_changed")
    with tempfile.TemporaryDirectory(prefix="synthetic-eval-") as td:
        folder=Path(td);sp=folder/"schema.json";op=folder/"result.json"
        sp.write_text(canonical(schema))
        args=[binary,"exec","--ephemeral","--sandbox","read-only","--skip-git-repo-check",
              "--output-schema",str(sp),"-o",str(op),"--json","--model",candidate.model,
              *_semantic_only_cli_args(),"-c",'approval_policy="never"',"-"]
        proc=subprocess.run(args,cwd=folder,input=prompt,text=True,stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,timeout=90)
        events=[]
        for line in proc.stdout.splitlines():
            try:events.append(json.loads(line))
            except ValueError:pass
        observed=sum(1 for e in events if isinstance(e.get("item"),dict) and
                     e["item"].get("type") in ("command_execution","web_search","mcp_tool_call"))
        meta={"requested_model":candidate.model,"reported_model":None,"observed_tool_items":observed,
              "exit_code":proc.returncode,"usage":next((e.get("usage") for e in reversed(events)
                                                       if e.get("type")=="turn.completed"),None)}
        if proc.returncode or observed or not op.exists():return None,meta
        return strict_json(op.read_text()),meta

class Evaluation:
    def __init__(self,root,plan,approval,*,authorize,load_profile):
        if not callable(authorize) or not callable(load_profile):raise EvalError("trusted_callbacks_required")
        self.candidates={c["id"]:Candidate(**c) for c in plan["candidates"]}
        self.by={c["id"]:c for c in cases()}
        if plan!=experiment(self.candidates.values(),plan["fixture_ids"],plan["tracks"],run_id=plan["run_id"],
                            with_knowledge=plan["with_knowledge"],reviewer_id=plan["reviewer_id"]):
            raise EvalError("experiment_changed")
        self.skills={k:_expert_bundle(self.by[k]) for k in plan["fixture_ids"]} if plan["with_knowledge"] else {}
        if {k:digest(v) for k,v in self.skills.items()}!=plan["expert_source_hashes"]:
            raise EvalError("expert_reference_changed")
        self.plan=json.loads(canonical(plan));self.approval=approval;self.authorize=authorize;self.load_profile=load_profile
        self.key=digest(plan);self.root=Path(root)
        self._check()
        self.root.mkdir(mode=0o700,parents=True,exist_ok=True)
        private_spool_guard(self.root,self.key)
        self.folder=self.root/self.key;self.folder.mkdir(mode=0o700,exist_ok=True)
        with self._lock() as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            private_spool_guard(self.root,self.key)
            path=self.folder/"manifest.json"
            binding={"experiment":plan,"approval":asdict(approval)}
            if path.exists():
                if json.loads(path.read_text())!=binding:raise EvalError("manifest_changed")
            else:_write_atomic(path,canonical(binding).encode())

    def _lock(self):
        return os.fdopen(os.open(self.folder/"lock",os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600),"a+")

    def _read_row(self,path):
        if path.stat().st_size>2_000_000:raise EvalError("result_capacity")
        wrapped=strict_json(path.read_text())
        if wrapped["checksum"]!=digest(wrapped["row"]):raise EvalError("result_integrity")
        return wrapped["row"]

    def _write_row(self,path,row):
        _write_atomic(path,canonical({"row":row,"checksum":digest(row)}).encode())

    def _check(self):
        a=self.approval
        if (not isinstance(a,Approval) or not HASH.fullmatch(a.ref) or a.experiment_hash!=self.key
            or a.purpose!="synthetic_diagnostic_only" or type(a.max_attempts) is not int
            or not 1<=a.max_attempts<=MAX_ATTEMPTS):
            raise EvalError("approval_invalid")
        expiry=datetime.fromisoformat(a.expires_at)
        if expiry.tzinfo is None or not _now()<expiry<=_now()+timedelta(hours=2):
            raise EvalError("approval_expired")

    def _permit(self,event,candidate,case_id,track):
        self._check()
        if self.authorize(self.approval,event,candidate,case_id,track) is not True:
            raise EvalError("evaluation_denied")

    def _reserve(self,candidate,case_id,track,ordinal,payload):
        self._permit("reserve",candidate,case_id,track)
        slot=digest([candidate.id,case_id,track,ordinal])
        with self._lock() as lock:
            fcntl.flock(lock,fcntl.LOCK_EX);private_spool_guard(self.root,self.key)
            attempts=self.folder/"attempts";attempts.mkdir(mode=0o700,exist_ok=True)
            path=attempts/(slot+".json")
            if path.exists():raise EvalError("attempt_already_reserved")
            prior=list(attempts.glob("*.json"))
            if len(prior)>=self.approval.max_attempts:
                raise EvalError("attempt_budget_exhausted")
            # Do not turn a provider rate limit, lost response, or changed
            # response identity into a new batch of speculative paid calls.
            for item in prior:
                old=self._read_row(item)
                if old["candidate"]==candidate.id and old.get("hold_candidate") is True:
                    raise EvalError("candidate_held_for_review")
            row={"candidate":candidate.id,"case_id":case_id,"track":track,"ordinal":ordinal,
                 "payload_hash":digest(payload),"state":"reserved","actual_cost":None}
            self._write_row(path,row)
        return path,row

    def _settle(self,path,row,**values):
        with self._lock() as lock:
            fcntl.flock(lock,fcntl.LOCK_EX);private_spool_guard(self.root,self.key)
            row.update(values);self._write_row(path,row)

    def _profile(self,candidate):
        profile=self.load_profile(candidate.profile_id)
        route=bind_route(profile["id"],profile["model"],profile["base_url"],candidate.protocol)
        if (route.profile_id,route.model,route.endpoint_fingerprint)!=(candidate.profile_id,candidate.model,candidate.endpoint_fingerprint):
            raise EvalError("route_changed")
        return profile,route

    def _http(self,candidate,case_id,track,ordinal,body):
        profile,_=self._profile(candidate)
        wire=dict(body,model=candidate.model,max_tokens=MAX_OUTPUT)
        scan(wire)
        raw_body=canonical(wire).encode()
        if len(raw_body)>128000:raise EvalError("request_capacity")
        path,row=self._reserve(candidate,case_id,track,ordinal,wire)
        try:
            raw=_post(profile,raw_body)
            meta=observed_metadata(raw)
            mismatch=meta["reported_model"]!=(candidate.reported_model or candidate.model)
            self._settle(path,row,state="received",observation=meta,response_hash=digest(raw),hold_candidate=mismatch)
            if mismatch:
                raise EvalError("reported_model_mismatch")
            return raw,meta
        except Exception as exc:
            if row["state"]=="reserved":
                self._settle(path,row,state="uncertain",hold_candidate=True,
                    transport_outcome=exc.kind if isinstance(exc,TransportFailure) else "unknown")
            raise

    def _semantic_call(self,c,case_id,track,ordinal,prompt,schema):
        scan(prompt);self._permit("semantic_review",c,case_id,track)
        if c.kind=="http":
            raw,_=self._http(c,case_id,track,ordinal,{"messages":[{"role":"user","content":prompt}],
                    "stream":False,"response_format":{"type":"json_object"}})
            outer=strict_json(raw);choices=outer["choices"]
            if (len(choices)!=1 or choices[0]["finish_reason"]!="stop"
                or choices[0]["message"].get("role")!="assistant" or choices[0]["message"].get("tool_calls")
                or choices[0]["message"].get("refusal") or outer.get("error")):
                raise EvalError("not_final")
            value=strict_json(choices[0]["message"]["content"])
        else:
            path,res=self._reserve(c,case_id,track,ordinal,{"prompt":prompt,"schema":schema})
            try:
                value,meta=_native(c,prompt,schema)
                self._settle(path,res,state="received" if value is not None else "uncertain",
                    observation=meta,hold_candidate=value is None)
            except Exception:
                self._settle(path,res,state="uncertain",hold_candidate=True);raise
            if value is None:raise EvalError("native_incomplete")
        validate_value(value,schema);scan(value)
        self._permit("semantic_result",c,case_id,track)
        return value

    def _review(self,c,case,track,inp,schema,row,folder):
        rid=self.plan["reviewer_id"]
        if not rid or rid==c.id:return
        reviewer=self.candidates[rid];cid=case["id"]
        # A has all frozen evidence. B may only use actually opened originals,
        # not the unseen fixture answer or the reference grading criteria.
        opened={x["url"] for x in row["observed_sources"] if x["type"] in ("public_original","official_original")}
        evidence={"input":inp,"opened_originals":[p for p in case["pages"] if p["url"] in opened]}
        original=row["output"];row["original_output"]=original
        def checkpoint(v):
            self._permit("review_checkpoint",c,cid,track)
            with self._lock() as lock:
                fcntl.flock(lock,fcntl.LOCK_EX);private_spool_guard(self.root,self.key)
                self._write_row(folder/"quality.json",{**v,"original_output":original,
                    "reviewer_id":rid,"experiment_hash":self.key,"case_id":cid,"track":track})
        def review_call(prompt,rs,n):
            self._permit("review_writer",c,cid,track)
            return self._semantic_call(reviewer,cid,track,"review:"+c.id+":"+str(n),prompt,rs)
        def revise_call(prompt,rs):
            return self._semantic_call(c,cid,track,"revision:1",prompt,rs)
        try:
            checkpoint({"state":"review_pending","evidence_hash":digest(evidence),
                        "original_hash":digest(original),"production_admission":False})
            out=REVIEW.review_once(case["task"],evidence,original,schema,
                review_call=review_call,revise_call=revise_call,checkpoint=checkpoint)
            row["quality_review"]={k:v for k,v in out.items() if k!="output"}
            row["output"]=out["output"]
            if out["state"]!="review_pass":row.update(state="needs_human",reason="semantic_review_not_passed")
        except Exception as exc:
            row.update(state="result_uncertain",reason="semantic_review_unavailable",
                       quality_review_error=getattr(exc,"code",type(exc).__name__),output=None)
        row["reviewer_id"]=rid
        row["production_admission"]=False

    def run(self,candidate_id,case_id,track):
        c=self.candidates[candidate_id];case=self.by[case_id]
        if case_id not in self.plan["fixture_ids"] or track not in self.plan["tracks"]:
            raise EvalError("outside_experiment")
        self._permit("cell",c,case_id,track)
        cell=digest([candidate_id,case_id,track]); folder=self.folder/cell
        with self._lock() as lock:
            fcntl.flock(lock,fcntl.LOCK_EX);private_spool_guard(self.root,self.key)
            folder.mkdir(mode=0o700,exist_ok=True)
            path=folder/"result.json"
            if path.exists():
                old=self._read_row(path)
                if (old["experiment_hash"],old["candidate"],old["case_id"],old["track"])!=(self.key,c.id,case_id,track):
                    raise EvalError("cell_binding_changed")
                if old["state"]=="reserved":raise EvalError("cell_unsettled_no_replay")
                return old
            schema=_codex_schema(case["task"]);skills=self.skills.get(case_id);inp=_input(case,track,skills)
            tools=TASK_TOOLS[case["task"]] if skills is not None else TOOLS
            row={"candidate":c.id,"case_id":case_id,"lane":case["lane"],"track":track,
                "state":"reserved","experiment_hash":self.key,"input_hash":digest(inp),
                "schema_hash":digest(schema),"environment_hash":digest([case["pages"],self.plan["budgets"][case_id],sorted(tools),skills]),
                "fixture_hash":digest(case),"knowledge_version":KNOWLEDGE_VERSION,
                "identity_independently_verified":False,"admission_grade":False,
                "actual_cost":None,"output":None,"observed_sources":[]}
            self._write_row(path,row)
        start=time.monotonic()
        try:
            if track=="B" and c.kind=="native_cli":
                row.update(state="not_run",reason="shared_protocol_unavailable")
            elif track=="A":
                prompt=_prompt(case,skills)
                if c.kind=="http":
                    raw,meta=self._http(c,case_id,track,1,{"messages":[{"role":"user","content":prompt}],
                        "stream":False,"response_format":{"type":"json_object"}})
                    row["observation"]=meta;outer=strict_json(raw);choice=outer["choices"]
                    if (len(choice)!=1 or choice[0]["finish_reason"]!="stop" or choice[0]["message"].get("role")!="assistant"
                        or choice[0]["message"].get("tool_calls") or choice[0]["message"].get("refusal") or outer.get("error")):
                        raise EvalError("not_final")
                    value=strict_json(choice[0]["message"]["content"])
                else:
                    attempt,res=self._reserve(c,case_id,track,1,{"prompt":prompt,"schema":schema})
                    try:
                        value,meta=_native(c,prompt,schema)
                        self._settle(attempt,res,state="received" if value is not None else "uncertain",observation=meta)
                        row["observation"]=meta
                    except Exception:
                        self._settle(attempt,res,state="uncertain");raise
                    if value is None:raise EvalError("native_incomplete")
                validate_value(value,schema);scan(value)
                row.update(state="completed",output=value)
            else:
                # Diagnostic only: never claim independent identity based on
                # a configured alias, nor mark fixture pages as real websites.
                if os.environ.get("CRM_TEST_MODE")!="1":raise EvalError("shared_fixture_requires_test_mode")
                _,route=self._profile(c)
                route=replace(route,model=c.reported_model or c.model,capability=Capability.SUPPORTED)
                budget=Budget(**self.plan["budgets"][case_id]);deadline=_now()+timedelta(seconds=budget.seconds)
                r=AgentRequest.bind(task_name=case["task"],task_id="EVAL-"+cell,
                    owner_user_id="EVAL-SYNTHETIC",customer_id="EVAL-"+case_id,context=inp,
                    business_schema=schema,prompt_version=VERSION,schema_version=digest(schema),
                    sender_account="EVAL-MAIL" if skills is not None else None,
                    allowed_tools=tools,budget=budget,deadline=deadline,provider_route=route)
                fixture=FixtureWeb(case);ordinal=0
                def transport(body):
                    nonlocal ordinal
                    ordinal+=1
                    if ordinal>budget.model_rounds:raise TransportFailure("preflight")
                    return self._http(c,case_id,track,ordinal,body)[0]
                def auth(req,kind,value):
                    if req!=r:return False
                    self._permit("tool_or_receipt",c,case_id,track)
                    return True
                web=WebTools(r,transport=fixture,search_backend=fixture,
                    authorize=lambda _,kind,value:kind=="query" or (kind=="url" and value in fixture.pages),
                    isolated_test_enabled=True)
                knowledge=_fixture_knowledge(r,case,skills,auth) if skills is not None else None
                policy=BudgetPolicy(remaining=budget,provider=budget,worker_deadline=deadline,
                    source_attempts=budget.page_reads+budget.search_calls,proposed_canary_caps=False)
                loop=ResearchLoop(journal_root=folder/"journal",mock_transport=transport,
                    gateway=ToolGateway(r,web=web,knowledge=knowledge),authorize=auth,project_context=lambda _:inp,
                    isolated_test_enabled=True,budget_policy=policy,business_admit=lambda *_:True,
                    source_reserve=lambda *_:True)
                result=AgentRuntime(research_loop=loop,isolated_test_enabled=True).run(r)
                sources=[{"id":k,"type":v.get("source_type"),"url":v.get("source_url"),"hash":v.get("content_sha256")}
                         for k,v in result.research.get("source_index",{}).items()]
                row.update(state=result.status.value,reason=result.error_code,output=result.business_result,
                    observed_sources=sources,usage=result.usage,fixture_searches=fixture.searches,fixture_reads=fixture.reads)
                if row["state"]=="completed":
                    # This is a fixture-specific assessment, not a minimum
                    # tool-count rule for actual CRM business tasks. A decoy
                    # directory cannot substitute for the required original.
                    opened={s["url"] for s in sources if s["type"] in ("public_original","official_original")}
                    required=set(case["reference"]["required_evidence"])
                    row["required_originals_present"]=required<=opened
                    if not required<=opened:
                        row.update(state="result_uncertain",
                            reason="required_original_missing" if opened else "no_opened_original",output=None)
            if row["state"]=="completed":self._review(c,case,track,inp,schema,row,folder)
        except Exception as exc:
            row.update(state="result_uncertain",reason=getattr(exc,"code",type(exc).__name__),output=None)
        row["elapsed_seconds"]=round(time.monotonic()-start,3)
        self._permit("result",c,case_id,track)
        with self._lock() as lock:
            fcntl.flock(lock,fcntl.LOCK_EX);private_spool_guard(self.root,self.key)
            self._write_row(path,row)
        return row

    def packets(self,nonce):
        """Blind diagnostic packets and separate key. No score or qualification."""
        if not isinstance(nonce,str) or len(nonce)<16:raise EvalError("blind_nonce_required")
        packets=[];mapping={}
        for cid in self.plan["fixture_ids"]:
            for track in self.plan["tracks"]:
                choices=[]
                for c in self.candidates.values():
                    self._permit("review",c,cid,track)
                    path=self.folder/digest([c.id,cid,track])/"result.json"
                    if not path.exists():raise EvalError("incomplete_matrix")
                    row=self._read_row(path)
                    if row["state"]=="reserved":raise EvalError("unsettled_matrix")
                    if (row["experiment_hash"],row["candidate"],row["case_id"],row["track"])!=(self.key,c.id,cid,track):
                        raise EvalError("matrix_binding")
                    blind=digest([nonce,self.key,cid,track,c.id])
                    mapping[blind]={"candidate":c.id,"case_id":cid,"track":track,"result_hash":digest(row)}
                    choices.append({"blind_id":blind,"state":row["state"],"output":row["output"],
                                    "sources":row["observed_sources"],"reason":row.get("reason")})
                choices.sort(key=lambda x:x["blind_id"])
                packets.append({"case_id":cid,"track":track,"input":_input(self.by[cid],"A",self.skills.get(cid)),
                    "reference":self.by[cid]["reference"],"rubric":RUBRIC,"candidates":choices,
                    "admission_grade":False})
        return packets,mapping
