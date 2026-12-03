"""CRM-background-only, owner-authorized in-place quality refresh for ONE old review.

Never run from an engineering live-run. Autonomous worker is the only mutator.
Requires unapproved, never delivered content, same owner/contact/task, hard
identity and DNC checks, original content-hash proof, and one immutable audit
copy of the entire old draft payload before atomic overwrite. No sending.
"""
from __future__ import annotations
import json
import first_touch_evidence_brief as EVIDENCE
import first_touch_grade_confidence as CONF
import lanjing_initial_outreach_service as FIRST
import multi_sales_email_policy as IDENTITY
import services as AUDIT
from db import now_str

SOURCE_ID="EML-0412"
CUSTOMER_ID="CUS-0392"
STAGE="inplace_grade_redraft"
FIELD="owner_requested_inplace_grade_confidence_v1"
ACTOR="lanjing_inplace_grade_quality_worker"
# A distinct, one-shot SECOND owner request, 2026-11-11: revise the
# disclaimer-heavy first replacement under natural human sales-language V6.
# Exact old content hash prevents editing a review the human already changed.
NATURAL_STAGE="inplace_natural_redraft"
NATURAL_FIELD="owner_requested_inplace_natural_copy_v1"
NATURAL_ACTOR="lanjing_inplace_natural_quality_worker"
NATURAL_SOURCE_HASH="daf56c1b46d05c729e7a33076cb6df1a3e36ee087b55b7e524d22cbc7b106373"


def eligible(conn, *, claimed=False, revision="grade", resume_stage=None):
    old=conn.execute("SELECT * FROM email_outbox WHERE id=? AND customer_id=?",
                     (SOURCE_ID,CUSTOMER_ID)).fetchone()
    if old is None:return False
    mail=dict(old)
    if not (
        mail["status"]=="awaiting_approval" and
        mail["approval_status"]=="awaiting_approval" and
        mail["ai_provider"] in ("codex","http","antigravity") and
        mail["ai_prompt_version"]=="lanjing-intake-timeboxed-first-touch-v1" and
        not any(mail.get(k) for k in (
          "approved_at","approved_by","approved_by_user_id",
          "approved_content_hash","scheduled_at","sent_at","send_at_utc",
          "smtp_message_id","email_mcp_msgid","crm_event_id","transport_job_account_id"))
    ):return False
    try:metadata=json.loads(mail.get("ai_metadata_json") or "{}")
    except (TypeError,ValueError):return False
    if not isinstance(metadata,dict) or not metadata.get("trial_inquiry_only"):
        return False
    if revision=="natural":
        if (mail["content_hash"]!=NATURAL_SOURCE_HASH or
                metadata.get("inplace_quality_source")!=SOURCE_ID or
                metadata.get("inplace_natural_quality_revision") or
                not conn.execute("""SELECT 1 FROM change_log
                    WHERE entity='email_outbox' AND entity_id=?
                      AND field='owner_requested_ai_inplace_review_rewrite'
                    LIMIT 1""",(SOURCE_ID,)).fetchone()):
            return False
    elif revision=="grade":
        if (metadata.get("inplace_quality_source") or
                not EVIDENCE.approval_grade_errors(conn,mail)):
            return False
    else:
        return False
    import email_outbox_service as EOS
    if EOS.compute_content_hash(mail)!=mail.get("content_hash"):
        return False
    customer=conn.execute("""SELECT id,status,excluded,exclude_reason,
        merged_into,owner_user_id,source_primary FROM customers WHERE id=?""",
        (CUSTOMER_ID,)).fetchone()
    if (not customer or customer["status"]!="待开发" or customer["excluded"]!=0
        or customer["exclude_reason"] or customer["merged_into"]
        or customer["source_primary"]!="Customer Intake"
        or customer["owner_user_id"]!=mail["sales_owner_user_id"]):
        return False
    job=conn.execute("""SELECT stage,outbox_id,contact_id FROM crm_intake_trial_jobs
        WHERE customer_id=?""",(CUSTOMER_ID,)).fetchone()
    stage=NATURAL_STAGE if revision=="natural" else STAGE
    field=NATURAL_FIELD if revision=="natural" else FIELD
    actor=NATURAL_ACTOR if revision=="natural" else ACTOR
    expected_stage=stage if claimed else "awaiting_approval"
    if (revision=="natural" and claimed and
            resume_stage in ("needs_human","quota_cooldown")):
        expected_stage=resume_stage
    if (not job or job["stage"]!=expected_stage or
            job["outbox_id"]!=SOURCE_ID or job["contact_id"]!=mail["contact_id"]):
        return False
    task=conn.execute("""SELECT id FROM tasks WHERE id=? AND customer_id=?
        AND status='open' AND task_type='first_touch'""",
        (mail["task_id"],CUSTOMER_ID)).fetchone()
    contact=conn.execute("""SELECT id,email,is_do_not_send,verify_result
        FROM contacts WHERE id=? AND customer_id=?""",
        (mail["contact_id"],CUSTOMER_ID)).fetchone()
    if (not task or not contact or
        (contact["email"] or "").casefold()!=(mail.get("to_addr") or "").casefold()
        or contact["is_do_not_send"] or contact["verify_result"]!="通过"):
        return False
    active=FIRST._active_draft(conn,CUSTOMER_ID)
    if not active or active["id"]!=SOURCE_ID:return False
    if conn.execute("""SELECT 1 FROM email_outbox WHERE customer_id=? AND id<>?
        AND status NOT IN ('cancelled','failed','sent','sent_archive_failed')
        LIMIT 1""",(CUSTOMER_ID,SOURCE_ID)).fetchone():
        return False
    if (FIRST._has_touch(conn,CUSTOMER_ID) or
        FIRST._has_customer_inbound(conn,CUSTOMER_ID) or
        FIRST._pending_whatsapp(conn,CUSTOMER_ID)):
        return False
    try:sender=IDENTITY.ai_sender_context(conn,CUSTOMER_ID)
    except Exception:return False
    if (not sender or sender["user_id"]!=mail["sales_owner_user_id"] or
        sender["mailbox_account_id"]!=mail["mailbox_account_id"]):
        return False
    audit=conn.execute("""SELECT old_value,new_value FROM change_log
        WHERE entity='crm_intake_trial_jobs' AND entity_id=?
          AND field=? AND actor=? ORDER BY id DESC LIMIT 1""",
        (CUSTOMER_ID,field,actor)).fetchone()
    if claimed:
        return bool(audit and audit["old_value"]==mail["content_hash"]
                    and audit["new_value"]==stage)
    return audit is None

def reconcile(conn,dry_run=False,*,revision="grade"):
    """Only the normal CRM scheduler may claim the exact owner-approved case."""
    if not eligible(conn,revision=revision):
        return {"eligible":False,"claimed":False}
    if dry_run:return {"eligible":True,"claimed":False}
    stage=NATURAL_STAGE if revision=="natural" else STAGE
    field=NATURAL_FIELD if revision=="natural" else FIELD
    actor=NATURAL_ACTOR if revision=="natural" else ACTOR
    old=conn.execute("SELECT content_hash FROM email_outbox WHERE id=?",
                     (SOURCE_ID,)).fetchone()
    now=now_str()
    n=conn.execute("""UPDATE crm_intake_trial_jobs SET stage=?,
        next_attempt_at=?,last_error=?,updated_at=?
        WHERE customer_id=? AND stage='awaiting_approval' AND outbox_id=?""",
        (stage,now,"owner_requested_natural_language_inplace_rewrite" if
         revision=="natural" else "owner_requested_inplace_quality_rewrite",now,
         CUSTOMER_ID,SOURCE_ID)).rowcount
    if n!=1:raise RuntimeError("inplace_claim_race")
    AUDIT.log_change(conn,"crm_intake_trial_jobs",CUSTOMER_ID,field,
                     old["content_hash"],stage,actor=actor,
                     reason=("用户明确授权用自然商务语言新规则第二次原位覆盖 EML-0412；"
                             "正常CRM AI Provider可自主查阅官网；保存旧全文审计；"
                             "必须重新审批，不排程，不发送"))
    return {"eligible":True,"claimed":True}


def recover_verified_quota_refusal(conn, *, now=None, dry_run=False):
    """One scoped autonomous retry of an upstream DEFINITIVE usage-limit denial.

    Normal workflow only; never bypass the original draft status, customer
    restrictions, approved content, purchase proof or one-paid-call receipt.
    The actual failed CLI event must explicitly say quota exhausted and
    turn.failed, with NO completed response and no running owner process.
    """
    import datetime as dt
    import email_ai_provider as PROVIDER
    import provider_efficiency_guard as BUDGET
    import provider_research_policy as RESEARCH
    import provider_result_receipt as RECEIPTS
    job=conn.execute("""SELECT stage,last_error,outbox_id FROM
        crm_intake_trial_jobs WHERE customer_id=?""",(CUSTOMER_ID,)).fetchone()
    if not job or job["stage"] not in ("needs_human","quota_cooldown"):
        return {"status":"not_applicable"}
    if (job["stage"]=="needs_human" and
            job["last_error"]!="copy_generation:provider_error"):
        return {"status":"not_applicable"}
    if (job["stage"]=="quota_cooldown" and
            not str(job["last_error"] or "").startswith(
                "verified_quota_pause_until:")):
        return {"status":"not_applicable"}
    if not eligible(conn,claimed=True,revision="natural",
                    resume_stage=job["stage"]):
        return {"status":"source_changed"}
    source=conn.execute("SELECT updated_at FROM email_outbox WHERE id=?",
                        (SOURCE_ID,)).fetchone()
    call=conn.execute("""SELECT status,task_name,prompt_version,
        receipt_source,receipt_id,started_at,finished_at FROM provider_call_audit
        WHERE customer_id=? AND task_name='generate_initial_outreach_v1'
        ORDER BY started_at DESC,id DESC LIMIT 1""",(CUSTOMER_ID,)).fetchone()
    if (not call or call["status"] not in ("failed","quota_exhausted") or
        call["prompt_version"]!=PROVIDER.INITIAL_OUTREACH_PROMPT_VERSION or
        call["receipt_source"]!="new_codex_execution" or
        not call["receipt_id"] or
        (source["updated_at"] and call["started_at"]<=source["updated_at"])):
        return {"status":"not_verified_quota_failure"}
    root=PROVIDER.RUNTIME_SETTINGS_PATH.parent/"provider_receipts"
    try:
        matching=[x for x in root.glob(call["receipt_id"]+"*")
                  if x.is_dir() and len(x.name)==64]
        if len(matching)!=1:
            return {"status":"receipt_ambiguous"}
        failure=RESEARCH.terminal_failure(matching[0]/"tool_events.jsonl")
    except OSError:
        return {"status":"receipt_unavailable"}
    if not failure or failure["kind"]!="usage_limit":
        return {"status":"not_verified_quota_failure"}
    at=dt.datetime.fromisoformat(str(call["finished_at"])).replace(
        tzinfo=BUDGET.SHANGHAI)
    open_at=BUDGET.reset_time(failure["message"],now=at)+dt.timedelta(
        minutes=3)
    instant=now or dt.datetime.now(BUDGET.SHANGHAI)
    if instant.tzinfo is None:
        instant=instant.replace(tzinfo=BUDGET.SHANGHAI)
    stamp=open_at.strftime("%Y-%m-%d %H:%M:%S")
    if instant<open_at:
        if not dry_run and job["stage"]=="needs_human":
            # Resume only after the provider's advertised reset time.
            n=conn.execute("""UPDATE crm_intake_trial_jobs SET
                stage='quota_cooldown',next_attempt_at=?,last_error=?,
                updated_at=? WHERE customer_id=? AND
                stage='needs_human' AND outbox_id=? AND
                last_error='copy_generation:provider_error'""",
                (stamp,"verified_quota_pause_until:"+stamp,
                 now_str(),CUSTOMER_ID,SOURCE_ID)).rowcount
            if n!=1:
                return {"status":"job_changed"}
            BUDGET.trip(PROVIDER.RUNTIME_SETTINGS_PATH,failure["message"],
                        now=at)
            AUDIT.log_change(conn,"crm_intake_trial_jobs",CUSTOMER_ID,
                "verified_0412_quota_pause","failed_before_model_output",
                stamp,actor=NATURAL_ACTOR,
                reason=("已核验Codex真实turn.failed额度拒绝，0次网页调用；"
                        "只允许额度恢复后单次自动重试，不修改待审稿或发送状态"))
            conn.commit()
        return {"status":"verified_quota_cooldown","next_attempt_at":stamp}
    info=RECEIPTS.inspect(root,call["receipt_id"],
                          min_age=RECEIPTS.ORPHAN_REVIEW_SECONDS)
    if not info.get("can_confirm") or info.get("candidate_output"):
        return {"status":"receipt_not_safe_to_retry"}
    if dry_run:
        return {"status":"verified_quota_retry_ready"}
    try:
        RECEIPTS.archive_for_confirmed_retry(
            root,call["receipt_id"],
            min_age=RECEIPTS.ORPHAN_REVIEW_SECONDS,
            recovery_actor="lanjing_intake_orphan_receipt_worker")
    except RECEIPTS.OutcomeUncertain:
        return {"status":"receipt_not_safe_to_retry"}
    n=conn.execute("""UPDATE crm_intake_trial_jobs
        SET stage=?,next_attempt_at=?,last_error=?,updated_at=?
        WHERE customer_id=? AND stage IN ('needs_human','quota_cooldown')
          AND outbox_id=?""",
        (NATURAL_STAGE,now_str(),"verified_quota_refusal_recovered_once",
         now_str(),CUSTOMER_ID,SOURCE_ID)).rowcount
    if n!=1:
        raise RuntimeError("quota_retry_job_changed_after_safe_receipt_archive")
    AUDIT.log_change(conn,"crm_intake_trial_jobs",CUSTOMER_ID,
        "verified_0412_quota_retry_once",call["receipt_id"],
        NATURAL_STAGE,actor=NATURAL_ACTOR,
        reason=("到达Codex明确额度恢复时段；原CLI回执已超30分钟、"
                "无输出、进程已停止且只有一次归档重试；仅新建待审正文，绝不发信"))
    conn.commit()
    return {"status":"queued_once"}


FOCUS_REPLAY_FIELD="verified_family_focus_receipt_replay_once"
FOCUS_REPLAY_REASON="copy_generation:provider_copy_rejected:unapproved_focus_grade"
FOCUS_REPLAY_PREFIX="verified_focus_category_receipt_replay:"

def _verified_family_receipt(conn, receipt_id, *, claimed):
    """Only existing Codex output with the exact false-positive family label."""
    import email_ai_provider as PROVIDER
    import first_touch_focus_policy as FOCUS
    import first_touch_grade_confidence as GRADE
    if not eligible(conn,claimed=claimed,revision="natural",
                    resume_stage="needs_human" if claimed else None):
        return False
    audit=conn.execute("""SELECT status,prompt_version,receipt_source,receipt_id,
        started_at FROM provider_call_audit WHERE customer_id=?
        AND task_name='generate_initial_outreach_v1'
        ORDER BY started_at DESC,id DESC LIMIT 1""",(CUSTOMER_ID,)).fetchone()
    if (not audit or audit["status"]!="completed" or
        audit["prompt_version"]!=PROVIDER.INITIAL_OUTREACH_PROMPT_VERSION or
        audit["receipt_source"]!="new_codex_execution" or
        audit["receipt_id"]!=receipt_id):
        return False
    current=conn.execute("SELECT updated_at FROM email_outbox WHERE id=?",
                         (SOURCE_ID,)).fetchone()
    if not current or audit["started_at"]<=current["updated_at"]:
        return False
    denied=conn.execute("""SELECT last_outcome,reason FROM provider_copy_yield
        WHERE customer_id=? AND task_name=
        'generate_initial_outreach_v1:central_copy_gate'""",
        (CUSTOMER_ID,)).fetchone()
    if (not denied or denied["last_outcome"]!="provider_copy_rejected" or
            denied["reason"]!="unapproved_focus_grade"):
        return False
    try:
        data=PROVIDER.load_completed_initial_outreach_receipt(receipt_id)
    except Exception:
        return False
    focus=data.get("focus_products") or []
    if (focus!=["紫外线吸收剂"] or data.get("risk_flags") or
            not str(data.get("suggested_body") or "").strip()):
        return False
    # A family is only eligible if already supported by persisted first-party
    # resin/product fit. Do NOT trust the Provider's own focus label for that.
    buyer=conn.execute("""SELECT c.domain,k.role_class,k.role FROM customers c
        JOIN email_outbox e ON e.customer_id=c.id
        JOIN contacts k ON k.id=e.contact_id WHERE e.id=?""",
        (SOURCE_ID,)).fetchone()
    if not buyer:
        return False
    prior=conn.execute("SELECT ai_metadata_json FROM email_outbox WHERE id=?",
                       (SOURCE_ID,)).fetchone()
    try:
        md=json.loads(prior["ai_metadata_json"] or "{}")
        grounded=md.get("grounded_copy_evidence") or {}
        offers=[{"code":x.get("code"),
                 "source_url":x.get("source_url"),
                 "application_terms":["PVC"]}
                for x in (grounded.get("grade_decisions") or [])
                if x.get("code") in ("UV-P","UV-531")]
    except (TypeError,ValueError,AttributeError):
        return False
    decisions=GRADE.evaluate(conn,CUSTOMER_ID,buyer["domain"],offers)
    if not any(x.get("family")=="uv_absorber" for x in decisions):
        return False
    if data.get("_provider_audit",{}).get("research_activity",{}).get("web_calls",0)<1:
        return False
    # Actual SKU names are revalidated on the ORIGINAL Provider output
    # inside _ai_first_touch_copy, then again by canonical approval gates.
    return not FOCUS.rejected_focus_entries(
        focus,authorized_codes=(),
        authorized_families={"uv_absorber"})

def validated_replay_receipt(conn,receipt_id):
    """Used by the normal worker immediately before receipt replay."""
    job=conn.execute("""SELECT stage,last_error FROM crm_intake_trial_jobs
        WHERE customer_id=?""",(CUSTOMER_ID,)).fetchone()
    if (not job or job["stage"]!=NATURAL_STAGE or
            job["last_error"]!=FOCUS_REPLAY_PREFIX+str(receipt_id)):
        return False
    record=conn.execute("""SELECT old_value,new_value FROM change_log WHERE
        entity='crm_intake_trial_jobs' AND entity_id=? AND field=?
        AND actor=? ORDER BY id DESC LIMIT 1""",
        (CUSTOMER_ID,FOCUS_REPLAY_FIELD,NATURAL_ACTOR)).fetchone()
    if not record or record["old_value"]!=receipt_id or record["new_value"]!=NATURAL_STAGE:
        return False
    # After the state transition, original needs_human precondition no longer
    # holds. Validate immutable receipt and its trace instead.
    import email_ai_provider as PROVIDER
    try:data=PROVIDER.load_completed_initial_outreach_receipt(receipt_id)
    except Exception:return False
    return (data.get("focus_products")==["紫外线吸收剂"] and
            data.get("_provider_audit",{}).get("research_activity",{}).get(
                "web_calls",0)>=1 and
            eligible(conn,claimed=True,revision="natural"))

def replay_receipt_for_claimed_job(conn,cid):
    if cid!=CUSTOMER_ID:return None
    job=conn.execute("""SELECT stage,last_error FROM crm_intake_trial_jobs
        WHERE customer_id=?""",(CUSTOMER_ID,)).fetchone()
    if not job or job["stage"]!=NATURAL_STAGE:
        return None
    reason=str(job["last_error"] or "")
    if not reason.startswith(FOCUS_REPLAY_PREFIX):
        return None
    token=reason[len(FOCUS_REPLAY_PREFIX):]
    return token if validated_replay_receipt(conn,token) else None

def recover_rejected_focus_family(conn, *, dry_run=False):
    """Recover one legitimate completed V6 copy from a category-vs-SKU bug.

    Background CRM intake worker ONLY. No live model call, no new mail, no
    approval. All fact, grade, suppression, sender and canonical gates rerun.
    """
    job=conn.execute("""SELECT stage,last_error,outbox_id FROM
        crm_intake_trial_jobs WHERE customer_id=?""",(CUSTOMER_ID,)).fetchone()
    if (not job or job["stage"]!="needs_human" or
            job["last_error"]!=FOCUS_REPLAY_REASON or
            job["outbox_id"]!=SOURCE_ID):
        return {"status":"not_applicable"}
    if not eligible(conn,claimed=True,revision="natural",
                    resume_stage="needs_human"):
        return {"status":"source_changed"}
    if conn.execute("""SELECT 1 FROM change_log WHERE
        entity='crm_intake_trial_jobs' AND entity_id=? AND field=?
        LIMIT 1""",(CUSTOMER_ID,FOCUS_REPLAY_FIELD)).fetchone():
        return {"status":"already_recovered"}
    audit=conn.execute("""SELECT receipt_id FROM provider_call_audit
        WHERE customer_id=? AND task_name='generate_initial_outreach_v1'
        ORDER BY started_at DESC,id DESC LIMIT 1""",(CUSTOMER_ID,)).fetchone()
    prefix=str(audit["receipt_id"] or "") if audit else ""
    if not _verified_family_receipt(conn,prefix,claimed=True):
        return {"status":"receipt_or_evidence_not_safe"}
    if dry_run:return {"status":"verified_family_replay_ready","receipt":prefix}
    stamp=now_str()
    n=conn.execute("""UPDATE crm_intake_trial_jobs SET stage=?,
        last_error=?,next_attempt_at=?,updated_at=?
        WHERE customer_id=? AND stage='needs_human' AND outbox_id=?
          AND last_error=?""",(
        NATURAL_STAGE,FOCUS_REPLAY_PREFIX+prefix,stamp,stamp,
        CUSTOMER_ID,SOURCE_ID,FOCUS_REPLAY_REASON)).rowcount
    if n!=1:return {"status":"job_changed"}
    AUDIT.log_change(conn,"crm_intake_trial_jobs",CUSTOMER_ID,
        FOCUS_REPLAY_FIELD,prefix,NATURAL_STAGE,actor=NATURAL_ACTOR,
        reason=("已验真实Codex生成稿与网页检索；focus_products仅为'"
                "紫外线吸收剂'品类误判非SKU；复用完整回执交正常Worker重新经过"
                "独立产品、身份、禁联、哈希与待审门禁，无额外AI付费，不批准不发送"))
    conn.commit()
    return {"status":"queued_verified_prior_receipt","receipt":prefix}

def audit_and_replace(conn,old_row,new_values,*,validation,revision="grade"):
    """Single-transaction compare-and-swap, caller owns the BEGIN IMMEDIATE."""
    if not eligible(conn,claimed=True,revision=revision):
        raise RuntimeError("inplace_source_changed")
    old=dict(old_row)
    if old["id"]!=SOURCE_ID or old["customer_id"]!=CUSTOMER_ID:
        raise RuntimeError("inplace_wrong_target")
    if old["content_hash"]!=conn.execute(
            "SELECT content_hash FROM email_outbox WHERE id=?",
            (SOURCE_ID,)).fetchone()["content_hash"]:
        raise RuntimeError("inplace_hash_changed")
    if validation:
        raise RuntimeError("inplace_review_gate:"+",".join(validation))
    import email_outbox_service as EOS
    new_hash=EOS.compute_content_hash({**old,**new_values})
    if new_hash==old["content_hash"]:
        raise RuntimeError("inplace_copy_unchanged")
    # All previous text, HTML, metadata, signature/binding and hash retained
    # in this immutable audit event before the old row is updated.
    original={k:old.get(k) for k in (
        "id","customer_id","contact_id","task_id","to_addr","cc",
        "subject","body_text","body_html","attachments_json",
        "send_at_beijing","content_hash","ai_provider","ai_model",
        "ai_prompt_version","ai_context_hash","ai_metadata_json",
        "created_at","updated_at")}
    values={**new_values,"content_hash":new_hash}
    now=now_str()
    n=conn.execute("""UPDATE email_outbox SET subject=?,body_text=?,
        body_html=?,attachments_json=?,send_at_beijing=?,content_hash=?,
        ai_provider=?,ai_model=?,ai_prompt_version=?,ai_context_hash=?,
        ai_metadata_json=?,updated_at=?,
        approved_content_hash=NULL,approved_at=NULL,approved_by=NULL,
        approved_by_user_id=NULL,scheduled_at=NULL,send_at_utc=NULL,
        status='awaiting_approval',approval_status='awaiting_approval'
        WHERE id=? AND customer_id=? AND content_hash=?
        AND status='awaiting_approval' AND approval_status='awaiting_approval'
        AND approved_at IS NULL AND approved_content_hash IS NULL
        AND sent_at IS NULL AND smtp_message_id IS NULL
        AND email_mcp_msgid IS NULL""",(
        values["subject"],values["body_text"],values["body_html"],
        values["attachments_json"],values["send_at_beijing"],
        new_hash,values["ai_provider"],values["ai_model"],
        values["ai_prompt_version"],values["ai_context_hash"],
        values["ai_metadata_json"],now,SOURCE_ID,CUSTOMER_ID,
        old["content_hash"])).rowcount
    if n!=1:raise RuntimeError("inplace_race_or_approval_changed")
    AUDIT.log_change(conn,"email_outbox",SOURCE_ID,
        "owner_requested_ai_inplace_review_rewrite",
        json.dumps(original,ensure_ascii=False),
        json.dumps({"new_hash":new_hash,"policy":CONF.VERSION,
                    "approved":False,"sent":False},ensure_ascii=False),
        actor=NATURAL_ACTOR if revision=="natural" else ACTOR,
        reason=("用户指定以同一 EML-0412 编号替换未审批的旧质量草稿；"
                "旧全文及旧哈希完整保存在本审计记录；"
                "新正文通过实际AI Provider和业务门禁，须重新人工审批"))
    return new_hash
