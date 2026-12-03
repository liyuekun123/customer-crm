"""Append-only AI mail refusal evidence, independent of business rollbacks.

No prompts, mail bodies, credentials, or customer addresses are stored.
Only explicit failures, not normal decisions to skip sending.
"""
from __future__ import annotations
import contextvars, datetime as dt, functools, inspect, json, os, re, uuid
from pathlib import Path
from collections import Counter
from lanjing_mail_gate_event_log import production_enabled, TZ, EMAIL

ROOT=Path(__file__).resolve().parents[1]/"runtime"/"ai_mail_validation_failures"
RETENTION=90
CALLS=contextvars.ContextVar("ai_mail_validation_calls",default=None)
ATTEMPT=contextvars.ContextVar("ai_mail_validation_attempt",default=None)
RECORDED=contextvars.ContextVar("ai_mail_validation_recorded",default=None)
REAL_SOURCES={"new_http_execution","new_codex_execution","cli_output_recovered","new_antigravity_execution"}
SECRET=re.compile(r"(?i)(api[_ -]?key|authorization|bearer|password|token)\s*[:= ]\s*[^\s,;]+")
def safe(value,limit=350):
    return SECRET.sub(r"\1=[redacted]",EMAIL.sub("[redacted email]",str(value or "")))[:limit]

# Audit classifications only: these never admit/block an email. Unknown
# reasons stay unclassified so administrators can inspect the real source.
RULE_TIMING={
 "pre_provider_customer_missing":("CUSTOMER_IDENTITY","pre_provider"),
 "pre_provider_customer_owner_unready":("CUSTOMER_OWNER","pre_provider"),
 "pre_provider_customer_owner_changed":("CUSTOMER_OWNER","pre_provider"),
 "pre_provider_contact_changed_or_missing":("RECIPIENT_IDENTITY","pre_provider"),
 "pre_provider_contact_not_verified":("RECIPIENT_ELIGIBILITY","pre_provider"),
 "contact_not_verified":("RECIPIENT_ELIGIBILITY","pre_provider"),
 "better_contact_requires_review":("RECIPIENT_PURPOSE","pre_provider"),
 "sales_referral_prohibited":("RECIPIENT_PURPOSE","pre_provider"),
 "pre_provider_existing_active_draft":("DUPLICATE_DRAFT","pre_provider"),
 "approval_cap_reached":("APPROVAL_CAPACITY","pre_provider"),
 "pre_provider_sender_identity_unready":("SENDER_BINDING","pre_provider"),
 "employee_sender_identity_not_ready":("SENDER_BINDING","pre_provider"),
 "pre_provider_signature_payload_mismatch":("SIGNATURE_RENDERER","pre_provider"),
 "unverifiable_parent_thread":("THREAD_PARENT","pre_provider"),
 "signature_payload_mismatch":("RENDERED_SIGNATURE","draft_persist"),
 "draft_content_hash_mismatch":("CONTENT_HASH","draft_persist"),
 "approval_cap_reached_during_ai":("CONCURRENT_CAPACITY_CHANGE","draft_persist"),
 "recipient_changed_during_provider":("CONCURRENT_RECIPIENT_CHANGE","draft_persist"),
 "repeated_product_list_in_followup":("COPY_REVIEW","post_provider"),
 "missing_subject_or_body":("COPY_SHAPE","post_provider"),
 "copy_size_limit":("COPY_SHAPE","post_provider"),
 "unknown_seller_grade":("SELLER_CATALOG","post_provider"),
 "reply_sender_claim_mismatch":("GENERATED_SENDER_CLAIM","post_provider"),
 "reply_parent_mailbox_mismatch":("THREAD_PARENT","pre_provider"),
}
def timing_findings(reasons,stage):
    findings=[]
    for reason in reasons:
        rule,expected=RULE_TIMING.get(reason,("UNMAPPED",None))
        findings.append({"rule":rule,"reason":reason,"expected_stage":expected,
            "timing_review":bool(expected=="pre_provider" and stage!="pre_provider")})
    return findings

def note_provider(meta):
    calls=CALLS.get()
    if calls is None:return
    calls.append({k:meta.get(k) for k in ("audit_id","task_name","model","receipt_id","receipt_source")})

def record(conn=None, *, lane, stage, reasons, customer_id=None, task_id=None,
           contact_id=None, email_id=None, inbound_id=None, owner_user_id=None,
           calls=None, root=None, at=None,repository=None):
    if root is None and not production_enabled():return False
    reasons=[safe(x) for x in (reasons if isinstance(reasons,(list,tuple)) else [reasons]) if x]
    if not reasons:return False
    try:
        if conn is not None:
            for table,ident in (("tasks",task_id),("email_outbox",email_id),("email_inbound",inbound_id)):
                if ident and not customer_id:
                    row=conn.execute("SELECT customer_id FROM "+table+" WHERE id=?",(ident,)).fetchone()
                    if row:customer_id=row[0]
            if customer_id and not owner_user_id:
                row=(repository.owner_for_customer(customer_id) if repository is not None else
                     conn.execute("SELECT owner_user_id FROM customers WHERE id=?",(customer_id,)).fetchone())
                if row:owner_user_id=row[0]
    except Exception:pass
    # None is unknown (e.g. final insertion after an external authoring
    # scope). Never present unknown as proven zero paid calls.
    events=list(calls) if calls is not None else None
    actual=sum(x.get("receipt_source") in REAL_SOURCES for x in events) if events is not None else None
    at=at or dt.datetime.now(TZ)
    entry={"id":"AVF-"+uuid.uuid4().hex[:16],"timestamp":at.isoformat(timespec="seconds"),
        "lane":safe(lane,100),"stage":safe(stage,50),"customer_id":safe(customer_id,80),
        "owner_user_id":safe(owner_user_id,80),"task_id":safe(task_id,80),
        "contact_id":safe(contact_id,80),"email_id":safe(email_id,80),"inbound_id":safe(inbound_id,80),
        "reasons":list(dict.fromkeys(reasons))[:30],
        "checks":timing_findings(list(dict.fromkeys(reasons))[:30],stage),
        "real_calls":actual,"provider_receipts":events[:30] if events is not None else [],
        "attempt_id":ATTEMPT.get() or uuid.uuid4().hex,
        "audit_version":"ai-mail-validation-v1"}
    seen=RECORDED.get()
    # Nested wrapper may see the exact same check; do not hide a distinct
    # post-provider/persistence failure or a richer set of reasons.
    key=(entry["stage"],entry["customer_id"],entry["task_id"],entry["contact_id"],entry["email_id"],entry["inbound_id"],entry["real_calls"],tuple(sorted(entry["reasons"])))
    if seen is not None and key in seen:return False
    path=Path(root) if root is not None else ROOT
    try:
        path.mkdir(mode=0o700,parents=True,exist_ok=True)
        fd=os.open(path/(at.strftime("%Y%m%d")+".jsonl"),os.O_WRONLY|os.O_APPEND|os.O_CREAT|getattr(os,"O_NOFOLLOW",0),0o600)
        try:
            payload=(json.dumps(entry,ensure_ascii=False,separators=(",",":"))+"\n").encode()
            os.write(fd,payload)
        finally:os.close(fd)
        for old in path.glob("????????.jsonl"):
            if not old.is_symlink() and re.fullmatch(r"\d{8}",old.stem):
                if dt.datetime.strptime(old.stem,"%Y%m%d").date()<at.date()-dt.timedelta(days=RETENTION-1):
                    old.unlink(missing_ok=True)
        if seen is not None:seen.add(key)
        return True
    except (OSError,ValueError):
        # Surface log failure to server stderr rather than silently suppress.
        import logging
        logging.getLogger(__name__).exception("AI mail validation audit write failed")
        return False

def _failure(value,args):
    if isinstance(value,dict):
        if value.get("channel")=="whatsapp" or args.get("channel")=="whatsapp":return []
        if value.get("reused") or value.get("already_exists"):return []
        status=value.get("status")
        if value.get("ok") is False or value.get("blocked") or status in ("blocked","failed","needs_review"):
            items=value.get("reasons") or value.get("risk_flags") or (value.get("metadata") or {}).get("risk_flags") or []
            if isinstance(items,str):items=[items]
            return [x for x in [value.get("block_reason"),value.get("blocked"),value.get("failure_kind"),*items,value.get("error")] if x] or [status or "unspecified_validation_failure"]
    elif isinstance(value,tuple) and len(value)==3 and value[2]!="ai_provider":
        return [value[2],*((args.get("rejection_info") or {}).get("reasons") or [])]
    elif value is None and args.get("rejection_info") is not None:
        return (args.get("rejection_info") or {}).get("reasons") or ["no_validated_copy"]
    return []

def audited(lane, *, persist=False, none_failure=None):
    def decorator(fn):
        sig=inspect.signature(fn)
        @functools.wraps(fn)
        def call(*args,**kwargs):
            if not production_enabled():return fn(*args,**kwargs)
            bound=sig.bind_partial(*args,**kwargs).arguments
            if bound.get("channel")=="whatsapp":return fn(*args,**kwargs)
            conn=bound.get("conn")
            def mapping(x):
                try:return dict(x or {})
                except (TypeError,ValueError):return {}
            c=mapping(bound.get("customer"));contact=mapping(bound.get("contact"))
            task=mapping(bound.get("task"));account=mapping(bound.get("account"))
            inbound=mapping(bound.get("inbound"))
            ids={"customer_id":c.get("id") or mapping(account.get("customer")).get("id") or inbound.get("customer_id") or task.get("customer_id"),
                 "task_id":bound.get("task_id") or task.get("id"),"contact_id":contact.get("id"),
                 "email_id":bound.get("old_id"),"inbound_id":bound.get("inbound_id") or inbound.get("id")}
            outer=CALLS.get();calls=outer if outer is not None else []
            start=len(calls);token=CALLS.set(calls)
            attempt=ATTEMPT.set(ATTEMPT.get() or uuid.uuid4().hex)
            recorded=RECORDED.set(RECORDED.get() if RECORDED.get() is not None else set())
            def log(reasons):
                observed=calls[start:]
                stage="draft_persist" if persist else ("post_provider" if observed else "pre_provider")
                record(conn,lane=lane,stage=stage,reasons=reasons,calls=observed if not persist or outer is not None else None,**ids)
            try:
                result=fn(*args,**kwargs)
                reasons=_failure(result,bound)
                if result is None and none_failure:reasons=reasons or [none_failure]
                if reasons:log(reasons)
                return result
            except Exception as exc:
                log([type(exc).__name__+": "+safe(exc)])
                raise
            finally:
                CALLS.reset(token);ATTEMPT.reset(attempt);RECORDED.reset(recorded)
        return call
    return decorator

def snapshot(*,days=7,page=1,page_size=25,search="",root=None,now=None):
    path=Path(root) if root is not None else ROOT
    now=now or dt.datetime.now(TZ);days=max(1,min(int(days),RETENTION))
    page=max(1,int(page));page_size=max(1,min(100,int(page_size)))
    query=str(search or "").strip().casefold()[:150];rows=[]
    for offset in range(days):
        f=path/((now.date()-dt.timedelta(days=offset)).strftime("%Y%m%d")+".jsonl")
        if f.is_symlink():continue
        try:
            with f.open(encoding="utf-8") as stream:
                for line in stream:
                    try:x=json.loads(line)
                    except (ValueError,TypeError):continue
                    if not isinstance(x,dict):continue
                    if query and query not in json.dumps(x,ensure_ascii=False).casefold():continue
                    rows.append(x)
        except (OSError,UnicodeError):continue
    rows.sort(key=lambda x:x.get("timestamp",""),reverse=True)
    return {"ok":True,"days":days,"retention_days":RETENTION,"total":len(rows),
        "page":page,"pages":max(1,(len(rows)+page_size-1)//page_size),"page_size":page_size,
        "stage_counts":dict(Counter(x.get("stage") for x in rows)),
        "rows":rows[(page-1)*page_size:page*page_size]}
