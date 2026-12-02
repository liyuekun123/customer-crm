"""Native Neon task admission and durable result receipts.

A08 implementation, initially for the three existing tool-free semantic tasks.
Research-enabled tasks MUST NOT be silently downgraded to this lane.
Production activation remains closed until the research lane and worker
integration pass acceptance.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path

import antigravity_crm_task as TASK
import antigravity_agent_transport as TRANSPORT
import email_ai_provider as A
import provider_profiles as P
import provider_efficiency_guard as G
import provider_result_receipt as R
import provider_research_policy as RESEARCH
from agent_provider_adapter import validate_value


@contextmanager
def singleflight(quota_path):
    """Serialize actual native CLI launches, including manual connectivity."""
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


def _receipt_schema(schema,model):
    usage={"type":"object","additionalProperties":False,
        "properties":{key:{"type":"integer","minimum":0} for key in TRANSPORT.USAGE},
        "required":list(TRANSPORT.USAGE)}
    props={"result":schema,"model":{"type":"string","enum":[model]},
           "conversation_id":{"type":"string"},"usage":usage,
           "duration_seconds":{"type":"number","minimum":0}}
    return {"type":"object","additionalProperties":False,
            "properties":props,"required":list(props)}


def _check_receipt(data,schema):
    validate_value(data,schema)
    if not data["conversation_id"] or len(data["conversation_id"])>128:
        raise ValueError("native_invalid_conversation_id")


def execute_admitted(prepared,*,settings,executable,timeout_seconds=120):
    """Return schema-validated business output only after durable commit.

    Isolated acceptance caller for now. All original task-specific checks
    run during TASK.prepare; global pause/task policy are checked again
    before launching. The outer CRM logical receipt remains responsible
    for cross-provider deduplication when the full route is integrated.
    """
    if not isinstance(prepared,TASK.PreparedAssignment):
        raise A.EmailAIError("Neon 未准备任务")
    if RESEARCH.enabled(prepared.task):
        raise A.EmailAIError("Neon 自主研究任务尚未完成生产接入；不得降级为无工具模式")
    if prepared.research_mode!="crm_supplied_evidence" or prepared.model not in TRANSPORT.MODELS:
        raise A.EmailAIError("Neon 任务契约无效")
    A.require_provider_enabled()
    A.PUP.require_task(prepared.task)
    quota=P.quota_settings(settings,P.NEON_PROFILE)
    schema=_receipt_schema(prepared.schema,prepared.model)
    key=R.digest_request(prompt=prepared.prompt,task=prepared.task,
        prompt_version=prepared.prompt_version,model=P.NEON_ID+"|"+prepared.model,
        effort="native-sealed-v1",schema=schema)
    root=quota.parent/"receipts"
    limit=min(2_000_000,A.CODEX_MAX_OUTPUT+8192)
    try:
        with G.admission(quota) as probe:
            # A completed exact receipt is safe to reuse even while quota is
            # waiting; it must never count as a fresh recovery probe.
            state=G.circuit_state(quota)
            allowed=G.recovery_allows(state,prepared.task) and (state.get("phase")!="half_open" or bool(probe))
            try:
                path,cached,source=R.reserve(root,key,schema=schema,max_bytes=limit,allow_new=allowed)
            except R.CircuitPausedNoCall as exc:
                raise A.ProviderQuotaError("Neon 额度等待；未调用") from exc
            except (R.DuplicatePending,R.OutcomeUncertain) as exc:
                raise A.ProviderResultUncertain("Neon 请求结果未确认；禁止自动重复调用") from exc
            if cached is not None:
                try:
                    _check_receipt(cached,schema)
                except (ValueError,TypeError,KeyError) as exc:
                    raise A.ProviderResultUncertain("Neon 已保存回执校验失败") from exc
                return _deliver(prepared,cached,key,source,False)
            attempted=False
            success=False
            try:
                with singleflight(quota):
                    A.require_provider_enabled()
                    state=G.circuit_state(quota)
                    if not G.recovery_allows(state,prepared.task) or (state.get("phase")=="half_open" and not probe):
                        raise A.ProviderQuotaError("Neon 额度等待；未调用")
                    attempted=True
                    reply=TRANSPORT.run_assignment(prepared.task,prepared.prompt,prepared.schema,
                        executable=executable,model=prepared.model,timeout_seconds=timeout_seconds)
                    data={"result":reply.result,"model":reply.model,
                          "conversation_id":reply.conversation_id,"usage":reply.usage,
                          "duration_seconds":reply.duration_seconds}
                    _check_receipt(data,schema)
                    if len(json.dumps(data,ensure_ascii=False,allow_nan=False).encode())>limit:
                        raise ValueError("native_receipt_oversize")
                    R.commit(path,data)
                    success=True
                    return _deliver(prepared,data,key,"new_antigravity_execution",True)
            except TRANSPORT.AgentError as exc:
                if not exc.started:
                    attempted=False
                    R.quota_refused(path,"native_preflight_no_call")
                    raise A.ProviderQuotaError("Neon 启动前检查未通过："+exc.code) from exc
                R.uncertain(path,"native_result_unverified")
                raise A.ProviderResultUncertain("Neon 已启动但结果未确认："+exc.code) from exc
            except (G.QuotaAdmissionPaused,A.ProviderPausedError) as exc:
                if attempted:
                    R.uncertain(path,"native_interrupted")
                    raise A.ProviderResultUncertain("Neon 执行后状态未确认") from exc
                R.quota_refused(path,"native_local_no_call")
                if isinstance(exc,G.QuotaAdmissionPaused):
                    raise A.ProviderQuotaError(str(exc)) from exc
                raise
            except Exception as exc:
                R.uncertain(path,"native_receipt_or_result_unverified")
                raise A.ProviderResultUncertain("Neon 回执或结果未确认；禁止自动重试") from exc
            finally:
                if attempted:
                    G.finish_probe(quota,probe,success=success,
                                   failure_reason="antigravity_recovery_probe_failed")
    except G.QuotaAdmissionPaused as exc:
        raise A.ProviderQuotaError(str(exc)) from exc


def _deliver(prepared,data,key,source,new_call):
    return dict(data["result"]),{
        "provider_mode":"antigravity","provider_profile_id":P.NEON_ID,
        "model":data["model"],"task_name":prepared.task,
        "prompt_version":prepared.prompt_version,"receipt_id":key[:20],
        "receipt_source":source,"new_provider_call":new_call,
        "conversation_id":data["conversation_id"],"usage":dict(data["usage"]),
        "duration_seconds":data["duration_seconds"],
        "research_mode":prepared.research_mode,"context_metrics":prepared.context_metrics,
        "knowledge_input_version":prepared.knowledge_input_version,
    }
