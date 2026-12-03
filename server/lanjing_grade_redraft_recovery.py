"""Owner-requested repair of two UNSENT first-touch drafts with wrong grades.

This does not generate, approve, schedule, or send an email. It only moves a
proven-invalid intake trial into the ordinary CRM-owned AI first-touch worker.
The old draft remains intact until the new AI draft passes all checks and the
replacement can commit atomically. One use per source email, audited.
"""
from __future__ import annotations

import json

import first_touch_evidence_brief as FIT
import lanjing_initial_outreach_service as FIRST
import multi_sales_email_policy as IDENTITY
import services as SV
from db import now_str

STAGE = "grade_redraft"
FIELD = "owner_requested_business_quality_redraft_v2"
ACTOR = "lanjing_business_quality_redraft_worker"
# Second-round owner-requested business-scope quality review; the 0411/0413
# recovery has completed, so never requeue those superseded records.
REQUESTED_SOURCES = {
    "EML-0418": "CUS-0394",
    "EML-0419": "CUS-0319",
}


def source_for_job(conn, customer_id):
    found=conn.execute("""SELECT old_value FROM change_log
        WHERE entity='crm_intake_trial_jobs' AND entity_id=? AND field=?
          AND actor=? AND new_value=? ORDER BY id DESC LIMIT 1""",
        (customer_id,FIELD,ACTOR,STAGE)).fetchone()
    if not found or REQUESTED_SOURCES.get(found["old_value"])!=customer_id:
        return None
    return found["old_value"]


def eligible(conn, source_id, *, requeued=False):
    """Read-only, fail-closed proof; no customer discovery or permission bypass."""
    customer_id=REQUESTED_SOURCES.get(source_id)
    if not customer_id:
        return False
    old=conn.execute("SELECT * FROM email_outbox WHERE id=? AND customer_id=?",
                     (source_id,customer_id)).fetchone()
    if old is None:
        return False
    m=dict(old)
    if not (m.get("status")=="awaiting_approval"
            and m.get("approval_status")=="awaiting_approval"
            and m.get("ai_provider") in ("codex","http","antigravity")
            and m.get("ai_prompt_version")=="lanjing-intake-timeboxed-first-touch-v1"
            and not any(m.get(k) for k in (
                "approved_at","approved_content_hash","sent_at",
                "smtp_message_id","email_mcp_msgid","crm_event_id"))):
        return False
    try:
        metadata=json.loads(m.get("ai_metadata_json") or "{}")
    except (TypeError,ValueError):
        return False
    if not isinstance(metadata,dict) or not metadata.get("trial_inquiry_only"):
        return False
    import first_touch_business_quality as BIZ
    business_scope=BIZ.brief(conn,dict(conn.execute(
        "SELECT * FROM customers WHERE id=?",(customer_id,)).fetchone()))
    if not (FIT.approval_grade_errors(conn,m) or
            BIZ.quality_errors(m.get("subject"),m.get("body_text"),business_scope)):
        return False
    c=conn.execute("""SELECT id,status,excluded,exclude_reason,owner_user_id,
                       source_primary,merged_into FROM customers WHERE id=?""",
                   (customer_id,)).fetchone()
    if not c or (c["status"]!="待开发" or c["excluded"]!=0
                 or c["exclude_reason"] or c["merged_into"]
                 or c["source_primary"]!="Customer Intake"
                 or c["owner_user_id"]!=m.get("sales_owner_user_id")):
        return False
    trial=conn.execute("SELECT stage,outbox_id,contact_id FROM crm_intake_trial_jobs WHERE customer_id=?",
                       (customer_id,)).fetchone()
    expected_stage=STAGE if requeued else "awaiting_approval"
    if not trial or trial["stage"]!=expected_stage or trial["contact_id"]!=m.get("contact_id"):
        return False
    if requeued:
        if trial["outbox_id"] is not None:return False
    elif trial["outbox_id"]!=source_id:
        # Signed 4193 cancellation can copy to a review-only replacement,
        # leaving the intake pointer on a cancelled old message.
        # Require exact provenance, same customer, contact and task.
        prior=conn.execute("""SELECT id,customer_id,contact_id,task_id,status
            FROM email_outbox WHERE id=?""",(trial["outbox_id"],)).fetchone()
        if (not prior or prior["status"]!="cancelled" or
            any(prior[k]!=m.get(k) for k in
                ("customer_id","contact_id","task_id")) or
            metadata.get("supersedes_email_id")!=prior["id"] or
            not metadata.get("restored_personal_cancelled_schedule")):
            return False
    task=conn.execute("""SELECT id FROM tasks WHERE id=? AND customer_id=?
                      AND task_type='first_touch' AND status='open'""",
                      (m.get("task_id"),customer_id)).fetchone()
    if not task:
        return False
    contact=conn.execute("""SELECT id,email FROM contacts WHERE id=? AND customer_id=?""",
                         (m.get("contact_id"),customer_id)).fetchone()
    if (not contact or (contact["email"] or "").casefold()!=
            (m.get("to_addr") or "").casefold()):
        return False
    if (FIRST._has_touch(conn,customer_id)
            or FIRST._has_customer_inbound(conn,customer_id)
            or FIRST._pending_whatsapp(conn,customer_id)):
        return False
    # This exact unapproved source must be the sole active outbox record.
    other=conn.execute("""SELECT id FROM email_outbox WHERE customer_id=?
        AND id<>? AND status NOT IN ('failed','cancelled','sent','sent_archive_failed')
        LIMIT 1""",(customer_id,source_id)).fetchone()
    if other:
        return False
    active=FIRST._active_draft(conn,customer_id)
    if not active or active["id"]!=source_id:
        return False
    try:
        sender=IDENTITY.ai_sender_context(conn,customer_id)
    except Exception:
        return False
    if (not sender or sender.get("user_id")!=m.get("sales_owner_user_id")
            or sender.get("mailbox_account_id")!=m.get("mailbox_account_id")):
        return False
    if requeued:
        return source_for_job(conn,customer_id)==source_id
    already=conn.execute("""SELECT 1 FROM change_log WHERE entity='crm_intake_trial_jobs'
        AND entity_id=? AND field=? AND old_value=? AND actor=? LIMIT 1""",
        (customer_id,FIELD,source_id,ACTOR)).fetchone()
    return already is None


def reconcile(conn, *, dry_run=False):
    """Only CRM's periodic worker runs the actual state transition."""
    result={"eligible":[],"requeued":[],"sent":False,"approved":False}
    for source_id,cid in REQUESTED_SOURCES.items():
        if not eligible(conn,source_id):
            continue
        result["eligible"].append(source_id)
        if dry_run:
            continue
        now=now_str()
        from database_access import sql_for
        sql = sql_for(
            conn,
            sqlite="""UPDATE crm_intake_trial_jobs SET stage=?,
                outbox_id=NULL,next_attempt_at=?,last_error=?,
                updated_at=? WHERE customer_id=? AND stage='awaiting_approval'
                AND (outbox_id=? OR outbox_id=(
                    SELECT json_extract(ai_metadata_json,'$.supersedes_email_id')
                    FROM email_outbox WHERE id=?))""",
            pg="""UPDATE crm_intake_trial_jobs SET stage=%s,
                outbox_id=NULL,next_attempt_at=%s,last_error=%s,
                updated_at=%s WHERE customer_id=%s AND stage='awaiting_approval'
                AND (outbox_id=%s OR outbox_id=(
                    SELECT CASE WHEN ai_metadata_json ~ '^\\s*\\{'
                                THEN CAST(ai_metadata_json AS jsonb)->>'supersedes_email_id'
                           END
                    FROM email_outbox WHERE id=%s))""",
        )
        n=conn.execute(sql,
            (STAGE,now,"business_scope_requires_new_provider_review",
             now,cid,source_id,source_id)).rowcount
        if n!=1:
            raise RuntimeError("grade_redraft_trial_claim_race")
        SV.log_change(conn,"crm_intake_trial_jobs",cid,FIELD,
                      source_id,STAGE,actor=ACTOR,
                      reason=("旧AI首封未充分区分集团与目标业务单位，或缺少具体应用和价值；"
                              "仅交给CRM正常AI Provider重写待审稿，成功后封存旧稿；"
                              "不继承任何批准或排程，不发送"))
        result["requeued"].append(source_id)
    return result


# A materially changed prompt (v3) may safely retry one completed
# Provider copy-quality refusal. Preserve the failure receipt and attempt
# counter; never reset the central rejection cache or bypass other blockers.
QUALITY_RETRY_FIELD = "business_scope_copy_v3_retry_once"


def reconcile_rejected_quality(conn):
    """CRM-background-only one-time retry of genuinely different copy inputs."""
    recovered=[]
    for source_id,cid in REQUESTED_SOURCES.items():
        trial=conn.execute("""SELECT stage,last_error,outbox_id,contact_id
            FROM crm_intake_trial_jobs WHERE customer_id=?""",(cid,)).fetchone()
        if (not trial or trial["stage"]!="needs_human"
                or trial["outbox_id"] is not None
                or not str(trial["last_error"] or "").startswith(
                    "copy_generation:provider_copy_rejected:business_scope:")):
            continue
        if source_for_job(conn,cid)!=source_id:
            continue
        if conn.execute("""SELECT 1 FROM change_log
             WHERE entity='crm_intake_trial_jobs' AND entity_id=?
               AND field=? LIMIT 1""",(cid,QUALITY_RETRY_FIELD)).fetchone():
            continue
        old=conn.execute("SELECT * FROM email_outbox WHERE id=? AND customer_id=?",
                         (source_id,cid)).fetchone()
        if not old:continue
        m=dict(old)
        if (m["status"]!="awaiting_approval" or
                m["approval_status"]!="awaiting_approval"
                or m["contact_id"]!=trial["contact_id"]
                or any(m.get(k) for k in
                       ("approved_at","approved_content_hash","sent_at",
                        "smtp_message_id","email_mcp_msgid","crm_event_id"))):
            continue
        if (FIRST._has_touch(conn,cid) or FIRST._has_customer_inbound(conn,cid)
                or FIRST._pending_whatsapp(conn,cid)):
            continue
        if FIRST._active_draft(conn,cid) is None or (
                FIRST._active_draft(conn,cid)["id"]!=source_id):
            continue
        try:
            sender=IDENTITY.ai_sender_context(conn,cid)
        except Exception:
            continue
        if not sender or sender["user_id"]!=m["sales_owner_user_id"]:
            continue
        now=now_str()
        changed=conn.execute("""UPDATE crm_intake_trial_jobs
            SET stage=?,next_attempt_at=?,
                last_error='changed_business_scope_prompt_v3_retry',
                updated_at=? WHERE customer_id=? AND stage='needs_human'
                AND outbox_id IS NULL
                AND last_error LIKE 'copy_generation:provider_copy_rejected:business_scope:%'
                """,(STAGE,now,now,cid)).rowcount
        if changed:
            SV.log_change(conn,"crm_intake_trial_jobs",cid,QUALITY_RETRY_FIELD,
                source_id,"independent_v3_prompt_new_provider_attempt",
                actor=ACTOR,reason=("已移除集团其他业务的旧官网摘要；"
                     "一次性使用实质不同提示重新生成，仅待本人审批；"
                     "保留原 Provider 拒绝历史，不减计数，不发送"))
            recovered.append(source_id)
    return recovered


def cancel_source_in_transaction(conn, customer_id, source_id):
    """Call only after new Provider result, in SAME transaction as new draft."""
    if not eligible(conn,source_id,requeued=True):
        raise RuntimeError("grade_redraft_source_changed")
    now=now_str()
    old=conn.execute("SELECT task_id FROM email_outbox WHERE id=?",
                     (source_id,)).fetchone()
    n=conn.execute("""UPDATE email_outbox SET status='cancelled',
        approval_status='revoked',updated_at=?
        WHERE id=? AND customer_id=? AND status='awaiting_approval'
          AND approval_status='awaiting_approval' AND approved_at IS NULL
          AND sent_at IS NULL AND smtp_message_id IS NULL
          AND email_mcp_msgid IS NULL""",
          (now,source_id,customer_id)).rowcount
    if n!=1:
        raise RuntimeError("grade_redraft_old_mail_changed")
    SV.log_change(conn,"email_outbox",source_id,"status",
                  "awaiting_approval","cancelled",actor=ACTOR,
                  reason=("原AI首封存在具体型号证据不匹配；已由CRM接管重写，"
                          "仅在新待审核邮件提交时才封存旧稿；禁止再次审批"))
    return old["task_id"]


def close_previous_task(conn, customer_id, task_id, source_id, new_id):
    n=conn.execute("""UPDATE tasks SET status='done',
        processing_state='grade_fit_replaced_by_new_review',
        note=COALESCE(note,'')||?,updated_at=?
        WHERE id=? AND customer_id=? AND status='open'
        AND task_type='first_touch'""",
        ("\n原不合格首封 "+source_id+" 已封存；修复后AI待审稿 "+
         new_id+" 已生成，须重新人工审核。",now_str(),task_id,customer_id)).rowcount
    if n!=1:
        raise RuntimeError("grade_redraft_old_task_changed")
    SV.log_change(conn,"tasks",task_id,"processing_state",
                  "awaiting_email_approval","grade_fit_replaced_by_new_review",
                  actor=ACTOR,
                  reason="新AI Provider 草稿 "+new_id+" 已通过核验；原稿仅存审计，不发送")
