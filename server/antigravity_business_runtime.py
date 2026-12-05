"""Native Neon task admission and durable result receipts.

A08 isolated implementation for both existing semantic and research tasks.
Research-enabled tasks MUST use their native research assignment.
Production activation remains closed until the research lane and worker
integration pass acceptance.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import re
import fcntl
import json
import os
from pathlib import Path
import time

import antigravity_crm_task as TASK
import antigravity_agent_transport as TRANSPORT
import email_ai_provider as A
import provider_profiles as P
import provider_efficiency_guard as G
import provider_result_receipt as R
import provider_research_policy as RESEARCH
import antigravity_research_transport as RESEARCH_TRANSPORT
from antigravity_public_tool import validate_scope,valid_url
from agent_web_tools import safe_url
from agent_provider_adapter import validate_value

# Trusted in-process Worker accounting; never supplied by Agent/context JSON.
SOURCE_ACCOUNTING=ContextVar("native_source_accounting",default=None)

@contextmanager
def source_accounting(account):
    token=SOURCE_ACCOUNTING.set(account)
    try:yield
    finally:SOURCE_ACCOUNTING.reset(token)


BACKGROUND_RESEARCH_TASKS=frozenset({
    "classify_prospect_relevance_v1",
    "research_prospect_business_v2",
    "discover_procurement_contacts_v1",
    "verify_official_domain_v1",
})
LANE_CAPACITIES={
    "interactive":2,
    "research":1,
}
RETRYABLE_PREFLIGHT_CODES=frozenset({
    "agent_init_unavailable",
    "agent_exit_before_assignment",
    "agent_init_invalid",
    "agent_inventory_unavailable",
})
PREFLIGHT_RETRY_DELAY_SECONDS=2.0


def execution_lane(task_name:str|None)->str:
    """Separate interactive/writing work from background research."""
    return "research" if task_name in BACKGROUND_RESEARCH_TASKS else "interactive"


def _try_acquire_lane_slot(root:Path,lane:str,capacity:int):
    for idx in range(max(1,int(capacity))):
        slot_path=root/f"native-agent-{lane}-{idx}.lock"
        fd=os.open(slot_path,os.O_CREAT|os.O_RDWR,0o600)
        lock_file=os.fdopen(fd,"a")
        try:
            fcntl.flock(lock_file,fcntl.LOCK_EX|fcntl.LOCK_NB)
            return lock_file
        except BlockingIOError:
            lock_file.close()
        except Exception:
            lock_file.close()
            raise
    return None


@contextmanager
def singleflight(quota_path):
    """Exclusive global native CLI fence (used by manual connectivity checks & tests)."""
    lockpath=Path(quota_path).parent/"native-agent.lock"
    lockpath.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    fd=os.open(lockpath,os.O_CREAT|os.O_RDWR,0o600)
    with os.fdopen(fd,"a") as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            raise G.QuotaAdmissionPaused("Neon 已有任务执行中；本次未调用") from None
        try:
            yield
        finally:
            fcntl.flock(lock,fcntl.LOCK_UN)


@contextmanager
def lane_slot(quota_path,*,task_name=None,wait_seconds=None):
    """Controlled 3-slot concurrency: 2 interactive slots + 1 background research slot."""
    lane=execution_lane(task_name)
    capacity=LANE_CAPACITIES.get(lane,1)
    root=Path(quota_path).parent
    root.mkdir(mode=0o700,parents=True,exist_ok=True)
    global_path=root/"native-agent.lock"
    if wait_seconds is None:
        wait_seconds=3.0 if lane=="interactive" else 0.0
    gfd=os.open(global_path,os.O_CREAT|os.O_RDWR,0o600)
    with os.fdopen(gfd,"a") as global_lock:
        try:
            fcntl.flock(global_lock,fcntl.LOCK_SH|fcntl.LOCK_NB)
        except BlockingIOError:
            raise G.QuotaAdmissionPaused("Neon 已有任务执行中；本次未调用") from None
        try:
            deadline=time.monotonic()+max(0.0,float(wait_seconds))
            slot_lock=None
            while True:
                slot_lock=_try_acquire_lane_slot(root,lane,capacity)
                if slot_lock is not None:
                    break
                if time.monotonic()>=deadline:
                    raise G.QuotaAdmissionPaused(
                        f"Neon {lane} 通道忙；本次未调用"
                    ) from None
                time.sleep(0.1)
            try:
                yield lane
            finally:
                try:
                    fcntl.flock(slot_lock,fcntl.LOCK_UN)
                finally:
                    slot_lock.close()
        finally:
            fcntl.flock(global_lock,fcntl.LOCK_UN)


def _receipt_schema(schema,model,*,research=False):
    usage={"type":"object","additionalProperties":False,
        "properties":{key:{"type":"integer","minimum":0} for key in TRANSPORT.USAGE},
        "required":list(TRANSPORT.USAGE)}
    props={"result":schema,"model":{"type":"string","enum":[model]},
           "conversation_id":{"type":"string"},"usage":usage,
           "duration_seconds":{"type":"number","minimum":0}}
    if research:
        counts={k:{"type":"integer","minimum":0} for k in
                ("searches","reads","search_attempts","read_attempts")}
        fields={k:{"type":"string"} for k in
                ("status","url","final_url","fetched_at","body_sha256","excerpt")}
        fields["truncated"]={"type":"boolean"}
        counts["originals"]={"type":"array","maxItems":12,"items":{
            "type":"object","properties":fields,"required":list(fields),
            "additionalProperties":False}}
        props["research_receipt"]={"type":"object","properties":counts,
            "required":list(counts),"additionalProperties":False}
    return {"type":"object","additionalProperties":False,
            "properties":props,"required":list(props)}


def _canonical_url(url:str)->str:
    try:
        return safe_url(str(url or ""))
    except ValueError:
        return str(url or "")


def _excerpt_matches_original(claim_url:str,quote:str,row:dict)->bool:
    target=_canonical_url(claim_url)
    row_urls={_canonical_url(row.get("url","")),_canonical_url(row.get("final_url",""))}
    if target not in row_urls:
        return False
    haystack=" ".join(str(row.get("excerpt") or "").split())
    if quote in haystack:
        return True
    parts=[p.strip() for p in re.split(r"\s*(?:\.{3,}|…|\n+|;)\s*",quote) if p.strip()]
    return (len(parts)>=2 and all(len(p)>=4 for p in parts)
            and any(len(p)>=10 for p in parts)
            and all(p in haystack for p in parts))


def _check_receipt(data,schema,scope=None):
    if isinstance(data,dict) and isinstance(data.get("result"),dict) and isinstance(schema,dict):
        res_schema=(schema.get("properties") or {}).get("result")
        if isinstance(res_schema,dict):
            data["result"]=TRANSPORT._strip_extra_properties(data["result"],res_schema)
    validate_value(data,schema)
    if not data["conversation_id"] or len(data["conversation_id"])>128:
        raise ValueError("native_invalid_conversation_id")
    if scope is not None:
        receipt=data["research_receipt"]
        rows=receipt["originals"]
        if not (0<=receipt["searches"]<=scope["max_searches"]
                and 0<=receipt["search_attempts"]<=scope["max_searches"]
                and 0<=receipt["reads"]<=scope["max_reads"]
                and 0<=len(rows)<=scope["max_reads"]
                and 0<=receipt["read_attempts"]<=scope["max_reads"]):
            raise ValueError("native_research_budget_mismatch")
        for row in rows:
            if (row["status"]!="opened_original" or not valid_url({"url":row["url"]},scope)
                or not valid_url({"url":row["final_url"]},scope)
                or not row["excerpt"].strip() or not re.fullmatch(r"[0-9a-f]{64}",row["body_sha256"])):
                raise ValueError("native_research_original_mismatch")
        research=data["result"].get("research")
        if isinstance(research,dict):
            if not scope["max_reads"] and not scope["max_searches"] and research.get("status") not in ("not_needed","unavailable"):
                research["status"]="not_needed"
            # Keep only verified original citations in research.sources instead of
            # destroying the entire completed AI result and poisoning the receipt.
            sources=research.get("sources")
            if isinstance(sources,list):
                bound=[]
                for claim in sources:
                    if not isinstance(claim,dict):
                        continue
                    quote=" ".join(str(claim.get("excerpt") or "").split())
                    if quote and any(_excerpt_matches_original(str(claim.get("url") or ""),quote,row) for row in rows):
                        bound.append(claim)
                research["sources"]=bound
        # Prospect and procurement candidate claims remain advisory. Their
        # existing worker evidence/QEV verification is a separate authority.


def execute_admitted(prepared,*,settings,executable,timeout_seconds=120,before_launch=None,stage_timings=None):
    """Return schema-validated business output only after durable commit.

    Isolated acceptance caller for now. All original task-specific checks
    run during TASK.prepare; global pause/task policy are checked again
    before launching. The outer CRM logical receipt remains responsible
    for cross-provider deduplication when the full route is integrated.
    """
    t_admit=time.monotonic()
    timings=stage_timings if stage_timings is not None else {}
    if not isinstance(prepared,TASK.PreparedAssignment):
        raise A.EmailAIError("Neon 未准备任务")
    research=RESEARCH.enabled(prepared.task)
    scope=None
    if research:
        if prepared.research_mode!="native_public_research" or prepared.research_scope is None:
            raise A.EmailAIError("Neon 自主研究任务必须使用原生研究契约；不得降级为无工具模式")
        scope=validate_scope(prepared.research_scope)
    if (not research and prepared.research_mode!="crm_supplied_evidence") or prepared.model not in TRANSPORT.MODELS:
        raise A.EmailAIError("Neon 任务契约无效")
    A.require_provider_enabled()
    A.PUP.require_task(prepared.task)
    quota=P.quota_settings(settings,P.NEON_PROFILE)
    schema=_receipt_schema(prepared.schema,prepared.model,research=research)
    digest_prompt=prepared.prompt if not research else prepared.prompt+"\nScope: "+json.dumps(scope,sort_keys=True,ensure_ascii=False)
    key=R.digest_request(prompt=digest_prompt,task=prepared.task,
        prompt_version=prepared.prompt_version,model=P.NEON_ID+"|"+prepared.model,
        effort="native-research-v1" if research else "native-sealed-v1",schema=schema)
    root=quota.parent/"receipts"
    limit=min(2_000_000,A.CODEX_MAX_OUTPUT+(500000 if research else 8192))
    try:
        with G.admission(quota) as probe:
            # A completed exact receipt is safe to reuse even while quota is
            # waiting; it must never count as a fresh recovery probe.
            state=G.circuit_state(quota)
            allowed=G.recovery_allows(state,prepared.task) and (state.get("phase")!="half_open" or bool(probe))
            t_res=time.monotonic()
            try:
                path,cached,source=R.reserve(root,key,schema=schema,max_bytes=limit,allow_new=allowed)
            except R.CircuitPausedNoCall as exc:
                timings["receipt_reserve_ms"]=round((time.monotonic()-t_res)*1000,2)
                raise A.ProviderQuotaError("Neon 额度等待；未调用") from exc
            except (R.DuplicatePending,R.OutcomeUncertain) as exc:
                timings["receipt_reserve_ms"]=round((time.monotonic()-t_res)*1000,2)
                raise A.ProviderResultUncertain("Neon 请求结果未确认；禁止自动重复调用") from exc
            timings["receipt_reserve_ms"]=round((time.monotonic()-t_res)*1000,2)
            if cached is not None:
                try:
                    _check_receipt(cached,schema,scope)
                except (ValueError,TypeError,KeyError) as exc:
                    raise A.ProviderResultUncertain("Neon 已保存回执校验失败") from exc
                timings["execute_admitted_ms"]=round((time.monotonic()-t_admit)*1000,2)
                return _deliver(prepared,cached,key,source,False,stage_timings=dict(timings))
            attempted=False
            success=False
            account=SOURCE_ACCOUNTING.get() if research else None
            reserved=False
            try:
                t_lock=time.monotonic()
                with lane_slot(quota,task_name=prepared.task) as lane:
                    wait_ms=round((time.monotonic()-t_lock)*1000,2)
                    timings["execution_lane"]=lane
                    timings["lane_wait_ms"]=wait_ms
                    timings["singleflight_wait_ms"]=wait_ms
                    A.require_provider_enabled()
                    state=G.circuit_state(quota)
                    if not G.recovery_allows(state,prepared.task) or (state.get("phase")=="half_open" and not probe):
                        raise A.ProviderQuotaError("Neon 额度等待；未调用")
                    if account is not None:
                        account.reserve(key,scope["max_reads"])
                        reserved=True
                    if before_launch is not None:
                        before_launch(key)
                    attempted=True
                    t_exec=time.monotonic()
                    preflight_retries=0
                    first_preflight_error=None
                    first_preflight_detail=None
                    while True:
                        try:
                            if research:
                                outcome=RESEARCH_TRANSPORT.run_isolated(prepared.prompt,prepared.schema,scope,
                                    executable=executable,model=prepared.model,timeout_seconds=timeout_seconds)
                                reply=outcome.agent
                                if getattr(outcome,"stage_timings_ms",None):
                                    timings["transport"]=dict(outcome.stage_timings_ms)
                            else:
                                reply=TRANSPORT.run_assignment(prepared.task,prepared.prompt,prepared.schema,
                                    executable=executable,model=prepared.model,timeout_seconds=timeout_seconds)
                                if getattr(reply,"stage_timings_ms",None):
                                    timings["transport"]=dict(reply.stage_timings_ms)
                            break
                        except TRANSPORT.AgentError as pre_exc:
                            if (not pre_exc.started
                                    and pre_exc.code in RETRYABLE_PREFLIGHT_CODES
                                    and preflight_retries < 1):
                                preflight_retries += 1
                                first_preflight_error = pre_exc.code
                                first_preflight_detail = getattr(pre_exc, "detail", None)
                                if PREFLIGHT_RETRY_DELAY_SECONDS > 0:
                                    time.sleep(PREFLIGHT_RETRY_DELAY_SECONDS)
                                continue
                            if preflight_retries:
                                extra = dict(getattr(pre_exc, "stage_timings_ms", None) or {})
                                extra["preflight_retries"] = preflight_retries
                                extra["first_preflight_error"] = first_preflight_error
                                if first_preflight_detail:
                                    extra["first_preflight_detail"] = first_preflight_detail
                                pre_exc.stage_timings_ms = extra
                            raise
                    if preflight_retries:
                        tr = dict(timings.get("transport") or {})
                        tr["preflight_retries"] = preflight_retries
                        tr["first_preflight_error"] = first_preflight_error
                        if first_preflight_detail:
                            tr["first_preflight_detail"] = first_preflight_detail
                        timings["transport"] = tr
                    timings["transport_wall_ms"]=round((time.monotonic()-t_exec)*1000,2)
                    data={"result":reply.result,"model":reply.model,
                          "conversation_id":reply.conversation_id,"usage":reply.usage,
                          "duration_seconds":reply.duration_seconds}
                    if research:
                        data["research_receipt"]={"searches":outcome.searches,"reads":outcome.reads,
                            "search_attempts":outcome.search_attempts,"read_attempts":outcome.read_attempts,
                            "originals":list(outcome.originals)}
                    t_commit=time.monotonic()
                    _check_receipt(data,schema,scope)
                    if len(json.dumps(data,ensure_ascii=False,allow_nan=False).encode())>limit:
                        raise ValueError("native_receipt_oversize")
                    if reserved:
                        account.settle(key,data["research_receipt"]["read_attempts"])
                    R.commit(path,data)
                    timings["receipt_commit_ms"]=round((time.monotonic()-t_commit)*1000,2)
                    timings["execute_admitted_ms"]=round((time.monotonic()-t_admit)*1000,2)
                    success=True
                    return _deliver(prepared,data,key,"new_antigravity_execution",True,stage_timings=dict(timings))
            except TRANSPORT.AgentError as exc:
                if getattr(exc,"stage_timings_ms",None):
                    timings["transport"]=dict(exc.stage_timings_ms)
                timings["execute_admitted_ms"]=round((time.monotonic()-t_admit)*1000,2)
                if not exc.started:
                    attempted=False
                    if reserved:
                        account.settle(key,0)
                    R.quota_refused(path,"native_preflight_no_call")
                    raise A.ProviderQuotaError("Neon 启动前检查未通过："+exc.code) from exc
                R.uncertain(path,exc.code)
                if exc.code=="agent_upstream_resource_exhausted":
                    G.trip(quota,"quota exhausted: upstream resource refusal",
                           reason="antigravity_upstream_resource_exhausted")
                raise A.ProviderResultUncertain("Neon 已启动但结果未确认："+exc.code) from exc
            except (G.QuotaAdmissionPaused,A.ProviderPausedError,A.ProviderQuotaError) as exc:
                timings["execute_admitted_ms"]=round((time.monotonic()-t_admit)*1000,2)
                if attempted:
                    R.uncertain(path,"native_interrupted")
                    raise A.ProviderResultUncertain("Neon 执行后状态未确认") from exc
                R.quota_refused(path,"native_local_no_call")
                if reserved:
                    account.settle(key,0)
                if isinstance(exc,G.QuotaAdmissionPaused):
                    raise A.ProviderQuotaError(str(exc)) from exc
                raise
            except Exception as exc:
                timings["execute_admitted_ms"]=round((time.monotonic()-t_admit)*1000,2)
                R.uncertain(path,"native_receipt_or_result_unverified")
                raise A.ProviderResultUncertain("Neon 回执或结果未确认；禁止自动重试") from exc
            finally:
                if attempted:
                    G.finish_probe(quota,probe,success=success,
                                   failure_reason="antigravity_recovery_probe_failed")
    except G.QuotaAdmissionPaused as exc:
        timings["execute_admitted_ms"]=round((time.monotonic()-t_admit)*1000,2)
        raise A.ProviderQuotaError(str(exc)) from exc


def _deliver(prepared,data,key,source,new_call,*,stage_timings=None):
    meta={
        "provider_mode":"antigravity","provider_profile_id":P.NEON_ID,
        "model":data["model"],"task_name":prepared.task,
        "prompt_version":prepared.prompt_version,"receipt_id":key[:20],
        "receipt_source":source,"new_provider_call":new_call,
        "conversation_id":data["conversation_id"],"usage":dict(data["usage"]),
        "duration_seconds":data["duration_seconds"],
        "research_mode":prepared.research_mode,"context_metrics":prepared.context_metrics,
        "knowledge_input_version":prepared.knowledge_input_version,
    }
    if stage_timings is not None:
        meta["stage_timings_ms"]=stage_timings
    if "research_receipt" in data:
        receipt=data["research_receipt"]
        meta["research_activity"]={k:receipt[k] for k in
            ("searches","reads","search_attempts","read_attempts")}
        meta["research_activity"]["originals"]=[
            {k:row[k] for k in ("url","final_url","body_sha256","fetched_at","truncated")}
            for row in receipt["originals"]]
    return dict(data["result"]),meta


def load_completed_native_receipt(settings,receipt_id):
    """Read only a unique, completed private native result receipt."""
    if not isinstance(receipt_id,str) or not re.fullmatch(r"[0-9a-f]{20}",receipt_id):
        raise A.ProviderResultUncertain("Neon 原文回执编号无效")
    root=P.quota_settings(settings,P.NEON_PROFILE).parent/"receipts"
    matches=[x for x in root.glob(receipt_id+"*") if x.is_dir() and re.fullmatch(r"[0-9a-f]{64}",x.name)]
    if len(matches)!=1:
        raise A.ProviderResultUncertain("Neon 原文回执不存在或不唯一")
    try:
        path=matches[0]
        state=json.loads((path/"state.json").read_text())
        raw=(path/"receipt.json").read_bytes()
        if (state.get("status")!="completed" or state.get("key")!=path.name
            or len(raw)>2_000_000 or hashlib.sha256(raw).hexdigest()!=state.get("receipt_sha256")):
            raise ValueError("receipt_integrity")
        data=json.loads(raw)
        if not isinstance(data,dict) or data.get("model") not in TRANSPORT.MODELS:
            raise ValueError("receipt_model")
        return data
    except (OSError,ValueError,TypeError,KeyError) as exc:
        raise A.ProviderResultUncertain("Neon 原文回执校验失败") from exc


def load_research_originals(settings,receipt_id,scope,*,task,field,claims):
    """Read the exact verified private receipt; never fetch another page."""
    try:
        data=load_completed_native_receipt(settings,receipt_id)
        if (task,field) not in (("research_prospect_business_v2","evidence"),("discover_procurement_contacts_v1","contacts")):
            raise ValueError("receipt_task_binding")
        _check_receipt(data,_receipt_schema(A._codex_schema(task),
            P.NEON_MODEL,research=True),validate_scope(scope))
        if data["result"].get(field)!=claims:
            raise ValueError("receipt_evidence_binding")
        return data["research_receipt"]
    except (OSError,ValueError,TypeError,KeyError) as exc:
        raise A.ProviderResultUncertain("Neon 原文回执校验失败") from exc


def load_prospect_originals(settings,receipt_id,scope,evidence):
    return load_research_originals(settings,receipt_id,scope,
        task="research_prospect_business_v2",field="evidence",claims=evidence)
