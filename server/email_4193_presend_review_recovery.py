"""Operator-authorized recovery: signed 4193 proven presend failure only.

Never call SMTP, never reuse the physical job ID, never transfer approval.
The original content, frozen sender, task, and RFC thread are preserved.
"""
from __future__ import annotations
import json
import email_outbox_service as EOS
import email_engagement_service as ENG
import email_cancelled_job_replacement as COPY
import multi_sales_personal_result_gate as GATE
import multi_sales_personal_4193_terminal_reconciler as TERMINAL
import multi_sales_step4_transport as TRANSPORT
import multi_sales_mailbox as MAIL
import approval_budget_service as BUDGET
import qev_delivery_policy as QEV
import services as AUDIT
from db import IdGen,now_str

ACTOR="operator_4193_presend_review_recovery"
class RecoveryRefused(ValueError):pass

def _existing(conn,old):
    for r in conn.execute("SELECT id,status,ai_metadata_json FROM email_outbox WHERE customer_id=?",(old["customer_id"],)):
        try:meta=json.loads(r["ai_metadata_json"] or "{}")
        except (ValueError,TypeError):continue
        if isinstance(meta,dict) and meta.get("supersedes_email_id")==old["id"] and meta.get("restored_4193_presend_for_review") is True:
            return {"old_id":old["id"],"new_id":r["id"],"status":r["status"],"already_exists":True}
    return None

def validate(conn,old,receipt):
    """Read-only evidence check; receipt must originate from signed transport."""
    if old["status"] not in ("scheduled","sending","failed") or not EOS.approval_valid(old):
        raise RecoveryRefused("not_current_approved_original")
    if any(old.get(k) for k in ("sent_at","smtp_message_id","crm_event_id")):
        raise RecoveryRefused("delivery_evidence_exists")
    job=GATE.verified_personal_result(old,receipt)
    if (job.get("status")!="delivery_unconfirmed" or job.get("smtp_status")!="preflight_refused"
        or job.get("error")!="presend:smtp_connect" or job.get("sent_at")
        or not job.get("last_attempt_at") or job.get("archive_status")
        or not job.get("msgid") or job["msgid"]!=old.get("email_mcp_msgid")
        or not TRANSPORT.same_beijing_instant(job.get("send_at_beijing"),old.get("send_at_beijing"))
        or old.get("transport_job_account_id")!=old.get("mailbox_account_id")):
        raise RecoveryRefused("not_signed_presend_connection_failure")
    intent=conn.execute("""SELECT * FROM personal_email_handoff_intents
      WHERE email_id=? AND sales_owner_user_id=? AND mailbox_account_id=?""",
      (old["id"],old["sales_owner_user_id"],old["mailbox_account_id"])).fetchone()
    if not intent or (intent["state"] not in TERMINAL.INTENT_STATES
        or intent["remote_msgid"]!=job["msgid"]
        or intent["approved_content_hash"]!=old["approved_content_hash"]
        or intent["send_at_beijing"]!=old["send_at_beijing"]):
        raise RecoveryRefused("handoff_mismatch")
    if old["status"]=="failed" and (old.get("smtp_status")!="preflight_refused"
        or old.get("delivery_status")!="blocked_before_smtp"):
        raise RecoveryRefused("local_terminal_evidence_mismatch")
    if EOS.successful_sibling_dispatch(conn,old):
        raise RecoveryRefused("sibling_already_sent")
    task=conn.execute("SELECT * FROM tasks WHERE id=? AND customer_id=?",
                      (old.get("task_id"),old["customer_id"])).fetchone()
    if not task or task["status"]!="open" or task["sent_event_id"] or task["done_at"]:
        raise RecoveryRefused("task_not_open_unsent")
    if conn.execute("""SELECT 1 FROM email_outbox WHERE task_id=? AND id<>?
         AND status NOT IN ('cancelled','failed') LIMIT 1""",(old["task_id"],old["id"])).fetchone():
        raise RecoveryRefused("another_active_or_unknown_task_draft")
    if QEV.available(conn) and QEV.invalid_addresses(conn,old):
        raise RecoveryRefused("qev_invalid")
    MAIL.validate_outbox_account(conn,old)
    return job

def clean_inherited_tracking(conn,draft,markup):
    """Prove immutable source and strip only its exact ledger-owned tokens."""
    import re
    if not re.search(r"https://(?:track\.lanjingchemical\.com|tracking\.example\.test)/[oc]/",markup):
        return markup
    meta=json.loads(draft.get("ai_metadata_json") or "{}")
    if not isinstance(meta,dict) or meta.get("restored_4193_presend_for_review") is not True:
        raise RecoveryRefused("not_presend_recovery")
    src=conn.execute("SELECT * FROM email_outbox WHERE id=?",(meta.get("supersedes_email_id"),)).fetchone()
    if (not src or src["id"]==draft["id"] or
        any(src[k]!=draft.get(k) for k in ("customer_id","contact_id","sales_owner_user_id","mailbox_account_id","task_id","to_addr")) or
        src["content_hash"]!=meta.get("prior_approved_content_hash")):
        raise RecoveryRefused("tracking_source_binding_mismatch")
    return ENG.clean_verified_replacement_html(conn,src["id"],markup,proven_presend=True)

def repair_inherited_tracking(conn,email_id):
    """Local draft-only repair; no edge publication, approval, or SMTP."""
    if not conn.in_transaction:conn.execute("BEGIN IMMEDIATE")
    row=conn.execute("SELECT * FROM email_outbox WHERE id=?",(email_id,)).fetchone()
    if not row:raise RecoveryRefused("missing_draft")
    item=dict(row)
    if item["status"]!="awaiting_approval" or item["approval_status"]!="awaiting_approval" or any(
        item.get(k) for k in ("approved_at","approved_content_hash","scheduled_at","sent_at","email_mcp_msgid","smtp_message_id","crm_event_id")):
        raise RecoveryRefused("not_unapproved_unsent")
    if item["content_hash"]!=EOS.compute_content_hash(item):raise RecoveryRefused("draft_hash_mismatch")
    if ENG.schema_ready(conn) and conn.execute("SELECT 1 FROM email_engagement_manifests WHERE email_id=?",(email_id,)).fetchone():
        if ENG.tracking_artifacts_valid(conn,item):return {"id":email_id,"state":"own_tracking_valid"}
        raise RecoveryRefused("existing_tracking_requires_review")
    if conn.execute("SELECT 1 FROM personal_email_handoff_intents WHERE email_id=?",(email_id,)).fetchone():
        raise RecoveryRefused("handoff_exists")
    markup=clean_inherited_tracking(conn,item,str(item.get("body_html") or ""))
    if markup==str(item.get("body_html") or ""):return {"id":email_id,"state":"already_clean"}
    meta=json.loads(item["ai_metadata_json"])
    meta["presend_inherited_tracking_cleaned"]=True
    changed={**item,"body_html":markup}
    digest=EOS.compute_content_hash(changed)
    if conn.execute("""UPDATE email_outbox SET body_html=?,content_hash=?,ai_metadata_json=?,updated_at=?
        WHERE id=? AND status='awaiting_approval' AND approval_status='awaiting_approval'
          AND content_hash=? AND approved_content_hash IS NULL AND sent_at IS NULL""",
        (markup,digest,json.dumps(meta,ensure_ascii=False),now_str(),email_id,item["content_hash"])).rowcount!=1:
        raise RecoveryRefused("draft_changed")
    AUDIT.log_change(conn,"email_outbox",email_id,"content_hash",item["content_hash"],digest,
        actor=ACTOR,reason="移除已核实的旧邮件追踪装饰；原正文、线程、发送时间及挂起状态不变",
        evidence={"source_email_id":meta["supersedes_email_id"],"smtp_called":False})
    return {"id":email_id,"state":"cleaned","held":bool(item.get("review_held_at"))}

def restore(conn,email_id,receipt):
    if not conn.in_transaction:conn.execute("BEGIN IMMEDIATE")
    oldrow=conn.execute("SELECT * FROM email_outbox WHERE id=?",(email_id,)).fetchone()
    if not oldrow:raise RecoveryRefused("missing_original")
    old=dict(oldrow)
    existing=_existing(conn,old)
    if existing:return existing
    job=validate(conn,old,receipt)
    BUDGET.require_slot(conn,"email",owner_user_id=old["sales_owner_user_id"],customer_id=old["customer_id"])
    if old["status"] in ("scheduled","sending"):
        TERMINAL.apply_unknown(conn,email_id,receipt,owner_user_id=old["sales_owner_user_id"],
                              mailbox_account_id=old["mailbox_account_id"])
    stamp=now_str()
    meta=json.loads(old.get("ai_metadata_json") or "{}")
    if not isinstance(meta,dict):raise RecoveryRefused("invalid_original_metadata")
    new_id=IdGen(conn,"email_outbox","EML").next()
    meta.update({"supersedes_email_id":email_id,"restored_4193_presend_for_review":True,
                 "new_manual_approval_required":True,
                 "prior_approved_content_hash":old["approved_content_hash"],
                 "original_send_at_beijing":old["send_at_beijing"],
                 "prior_failed_presend":True})
    # The old appointment has expired. Do not advertise its local-time
    # projection or retain manual scheduling authority on the replacement.
    for key in ("planned_client_local","local_send_reason","owner_manual_send_time"):
        meta.pop(key,None)
    meta["dispatch_authorized"]=False
    fields=COPY.FIELDS+("sales_owner_user_id","mailbox_account_id",
        "sender_identity_hash","signature_snapshot_hash","created_by_user_id")
    candidate={k:old.get(k) for k in fields}
    candidate.update(id=new_id,status="awaiting_approval",approval_status="awaiting_approval",
                     send_at_beijing=None,send_at_utc=None,created_at=stamp,updated_at=stamp,
                     ai_metadata_json=json.dumps(meta,ensure_ascii=False))
    # Signed receipt has already been verified and the original terminal
    # status reconciled. Strip only proven predecessor-owned tracking.
    candidate["body_html"]=clean_inherited_tracking(conn,candidate,str(candidate.get("body_html") or "")) if candidate.get("body_html") else candidate.get("body_html")
    candidate["content_hash"]=EOS.compute_content_hash(candidate)
    changed=conn.execute("""UPDATE email_outbox SET status='cancelled',approval_status='revoked',
      needs_attention=0,error=?,updated_at=? WHERE id=? AND status='failed'
      AND smtp_status='preflight_refused' AND approved_content_hash=?
      AND sent_at IS NULL AND smtp_message_id IS NULL AND crm_event_id IS NULL""",
      (f"4193 签名证实连接阶段失败；旧编号封存，新待审稿 {new_id}，未发送",stamp,email_id,
       old["approved_content_hash"])).rowcount
    if changed!=1:raise RecoveryRefused("original_changed")
    conn.execute(f"INSERT INTO email_outbox({','.join(fields)}) VALUES({','.join('?' for _ in fields)})",
                 tuple(candidate[k] for k in fields))
    if conn.execute("""UPDATE tasks SET processing_state='awaiting_approval',updated_at=?
         WHERE id=? AND status='open' AND sent_event_id IS NULL""",(stamp,old["task_id"])).rowcount!=1:
        raise RecoveryRefused("task_changed")
    evidence={"signed_4193_receipt":True,"remote_msgid":job["msgid"],
              "remote_status":job["status"],"remote_smtp_status":job["smtp_status"],
              "remote_error":job["error"],"old_approved_hash":old["approved_content_hash"],
              "new_content_hash":candidate["content_hash"],"smtp_called":False,
              "new_email_id":new_id}
    AUDIT.log_change(conn,"email_outbox",email_id,"status","failed","cancelled",
        actor=ACTOR,reason="operator requested exact original restored to review",evidence=evidence)
    AUDIT.log_change(conn,"email_outbox",new_id,"created",None,"awaiting_approval",
        actor=ACTOR,reason=f"原稿 {email_id} 已证明未提交 SMTP；保留原正文和线程，重新人工审批",evidence=evidence)
    return {"old_id":email_id,"new_id":new_id,"status":"awaiting_approval",
            "approved":False,"scheduled":False,"sent":False}
