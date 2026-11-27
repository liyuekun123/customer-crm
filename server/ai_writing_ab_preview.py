"""Private, budgeted A/B writer preview; no email/approval/queue mutations.

A is an already-existing CRM draft supplied by the caller, never regenerated.
B uses one authenticated CommercialContext and one actual Provider call.
This utility stores only bounded audit metadata plus a private preview result;
it has no outbox/sqlite/SMTP API or any implicit background execution.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo

import ai_writing_rollout as FLAGS
import ai_sales_draft_service as WRITER
import ai_draft_integrity_service as REVIEW
import ai_writing_input_projection as INPUT


class PreviewDenied(ValueError):
    pass


def _sha(value):
    return hashlib.sha256(str(value or "").encode("utf-8")).hexdigest()


def _private_dir(root):
    path=Path(root).resolve()
    path.mkdir(parents=True,exist_ok=True,mode=0o700)
    os.chmod(path,0o700)
    return path


def _append(path,record):
    fd=os.open(path,os.O_WRONLY|os.O_APPEND|os.O_CREAT,0o600)
    with os.fdopen(fd,"a",encoding="utf-8") as f:
        f.write(json.dumps(record,ensure_ascii=False,sort_keys=True,default=str)+"\n")
        f.flush()
        os.fsync(f.fileno())


def _records(path):
    if not path.exists():return []
    with path.open("r",encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def _receipt_token_usage(receipt_id):
    """Read only terminal CLI usage metadata, never prompt/tool content."""
    if not re.fullmatch(r"[0-9a-f]{20}",str(receipt_id or "")):
        return {}
    try:
        import email_ai_provider as AIP
        base=AIP.RUNTIME_SETTINGS_PATH.parent/"provider_receipts"
        matches=[x for x in base.glob(receipt_id+"*")
                 if x.is_dir() and re.fullmatch(r"[0-9a-f]{64}",x.name)]
        if len(matches)!=1:return {}
        p=matches[0]/"tool_events.jsonl"
        if not p.is_file():return {}
        terminal={}
        with p.open("r",encoding="utf-8") as f:
            for line in f:
                entry=json.loads(line)
                if entry.get("type")=="turn.completed":
                    raw=entry.get("usage") or {}
                    terminal={k:int(raw[k]) for k in (
                        "input_tokens","cached_input_tokens","output_tokens",
                        "reasoning_output_tokens") if isinstance(raw.get(k),int)}
        return terminal
    except (OSError,ValueError,TypeError,KeyError):
        return {}


def run(context,*,owner_user_id,baseline_subject,baseline_body,
        provider,storage_dir,source_email_id,now=None):
    """One B Provider invocation at most; reservation survives every failure.

    Consumers must supply server-authorized CRM context and a read-only source
    email from the same exact customer. The callback is the existing Provider
    bridge; it must not create an outbox message. A client-supplied context is
    never a permissible authorization source.
    """
    c=WRITER.require_contract(context)
    if os.environ.get("AI_WRITING_AB_PREVIEW_ENABLED")!="1":
        raise PreviewDenied("A/B paid preview disabled")
    if c.owner_user_id!=owner_user_id or c.stage!="first_touch" or c.channel!="email":
        raise PreviewDenied("owner/stage/channel mismatch")
    if FLAGS.mode("first_touch",owner_user_id=owner_user_id,
                  customer_id=c.customer_id)!="canary":
        raise PreviewDenied("explicit owner/customer canary required")
    if not baseline_subject or not baseline_body or not source_email_id:
        raise PreviewDenied("read-only A baseline must be supplied")
    stamp=now or datetime.now(ZoneInfo("Asia/Shanghai"))
    day=stamp.strftime("%Y-%m-%d")
    folder=_private_dir(storage_dir)
    audit=folder/"preview-audit.jsonl"
    lock_path=folder/"preview-audit.lock"
    # Both limits are bounded, even if deployment mistakenly sets huge values.
    cap=max(1,min(int(os.environ.get("AI_WRITING_AB_DAILY_CAP","1")),2))
    global_cap=max(1,min(int(os.environ.get("AI_WRITING_AB_GLOBAL_DAILY_CAP","1")),10))
    key=f"{day}:{owner_user_id}:{c.customer_id}:first_touch"
    lock_fd=os.open(lock_path,os.O_CREAT|os.O_RDWR,0o600)
    try:
        fcntl.flock(lock_fd,fcntl.LOCK_EX)
        prior=_records(audit)
        reserved=sum(1 for x in prior if x.get("phase")=="reserved"
                     and x.get("budget_key")==key)
        if reserved>=cap:
            raise PreviewDenied("A/B preview daily Provider budget exhausted")
        if sum(1 for x in prior if x.get("phase")=="reserved" and
               str(x.get("budget_key") or "").startswith(day+":"))>=global_cap:
            raise PreviewDenied("global A/B Provider budget exhausted")
        digest=_sha(key+":"+c.context_hash+":"+str(reserved+1))
        _append(audit,{"phase":"reserved","preview_id":digest[:20],
            "budget_key":key,"at":stamp.isoformat(),
            "context_hash":c.context_hash,"policy_version":c.policy_version,
            "baseline_source_email_id":source_email_id,
            "baseline_subject_sha256":_sha(baseline_subject),
            "baseline_body_sha256":_sha(baseline_body),
            "model_context_bytes":INPUT.json_bytes(WRITER.provider_payload(c)),
            "supplier_grade_count":len(c.seller_catalogue),
            "buyer_evidence_refs":[x.source_ref for x in c.evidence
                                   if x.statement_kind in ("buyer_fact","buyer_interest")][:20]})
    finally:
        fcntl.flock(lock_fd,fcntl.LOCK_UN)
        os.close(lock_fd)
    try:
        observed={}
        def audited_provider(request):
            result=provider(request)
            if isinstance(result,dict):
                meta=result.get("_provider_audit") or {}
                if isinstance(meta,dict):
                    observed.update({k:meta.get(k) for k in (
                        "audit_id","result_receipt_id",
                        "result_delivery_source","audit_persisted")})
            return result
        draft=WRITER.write(c,provider=audited_provider,guidance="")
        verdict=REVIEW.review(c,draft)
        # Keep readable A/B results in a chmod 0600 separate file; an audit
        # event carries only hashes, evidence refs and business quality status.
        payload={"preview_id":digest[:20],"customer_id":c.customer_id,
                 "source_email_id":source_email_id,
                 "provider_audit_id":observed.get("audit_id"),
                 "baseline":{"subject":baseline_subject,"body":baseline_body},
                 "candidate":draft.to_dict(),"review":verdict.to_dict(),
                 "persisted_to_outbox":False,"approved":False,
                 "scheduled":False,"sent":False}
        result_path=folder/(digest[:20]+".json")
        fd=os.open(result_path,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
        with os.fdopen(fd,"w",encoding="utf-8") as f:
            json.dump(payload,f,ensure_ascii=False,indent=2)
        usage=_receipt_token_usage(draft.provider_receipt)
        _append(audit,{"phase":"completed","preview_id":digest[:20],
            "budget_key":key,"at":datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(),
            "candidate_subject_sha256":_sha(draft.subject),
            "candidate_body_sha256":_sha(draft.body),
            "selected_products":draft.selected_products,
            "hard_errors":verdict.hard_errors,"soft_advisories":verdict.soft_advisories,
            "provider_receipt":draft.provider_receipt,
            "provider_call_audit_id":observed.get("audit_id"),
            "provider_result_delivery_source":observed.get("result_delivery_source"),
            "provider_audit_persisted":observed.get("audit_persisted"),
            "ready_for_human_review":verdict.ready_for_human_review,
            "provider_token_usage":usage,
            "high_usage_anomaly":bool(usage.get("input_tokens",0)>100000),
            "provider_cost_usd":None,
            "actual_cost_requires_provider_usage_receipt":True,
            "outbox_writes":0,"smtp_calls":0})
        return payload
    except Exception as exc:
        _append(audit,{"phase":"failed","preview_id":digest[:20],
            "budget_key":key,"at":datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(),
            "failure_class":type(exc).__name__,"outbox_writes":0,"smtp_calls":0,
            "no_blind_retry":True})
        raise
