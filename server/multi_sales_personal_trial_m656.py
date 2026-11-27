"""Owner-scoped per-message approval preflight, READ ONLY, never a grant.

This is for human-facing preflight; it does not approve, stage a job, call SMTP,
open an exception to country/DNC rules, or switch on personal dispatch.
"""
from __future__ import annotations

import sqlite3

import email_outbox_service as EOS
import multi_sales_original_approval_m634 as REVIEW
import multi_sales_original_draft_m632 as DRAFT
import multi_sales_personal_release_m672 as PERSONAL_RELEASE
import multi_sales_attachment_receipt_m643 as ATTACHMENTS


def inspect(conn:sqlite3.Connection, actor:str, email_id:str,
            *,expected_content_hash:str="") -> dict:
    row,mail=DRAFT._mine(conn,actor,email_id)
    digest=EOS.compute_content_hash(row)
    problems=[]

    def block(code,message):
        if code not in {b["code"] for b in problems}:
            problems.append({"code":code,"message":message})

    if PERSONAL_RELEASE._private_endpoint(mail.get("endpoint"))!=mail.get("endpoint"):
        block("wrong_personal_mailbox","当前员工没有受信任的独立邮箱通道")
    if not expected_content_hash or expected_content_hash!=digest:
        block("stale_or_missing_preview","当前人工预览版本已变化，请重新打开邮件")
    if row.get("content_hash")!=digest:
        block("content_not_frozen","正文和系统保存的 SHA-256 不匹配")
    already_approved=(row.get("status")=="approved"
        and row.get("approval_status")=="approved"
        and row.get("approved_content_hash")==digest
        and bool(row.get("approved_at"))
        and row.get("approved_by_user_id")==actor)
    if row.get("status") not in ("draft","awaiting_approval","approved"):
        block("already_dispatched","邮件已进入排程或终态，不能重复审批")
    if (row.get("status")=="approved" and not already_approved):
        block("approval_version_invalid","邮件已有批准字段，但批准人与当前版本不匹配")
    if row.get("status") in ("draft","awaiting_approval") and (
        row.get("approved_at") or row.get("approved_content_hash")
        or row.get("approval_status")=="approved"):
        block("already_approved_or_dispatched","待审核邮件包含历史批准字段，必须先核对")
    if row.get("review_held_at"):
        block("held_review","邮件已挂起，必须先恢复审核")
    if any(row.get(k) for k in
           ("email_mcp_msgid","smtp_message_id","sent_at","crm_event_id")):
        block("prior_transport_evidence","已有运输回执，禁止重复审批或发信")
    try:
        has_attachments=bool(ATTACHMENTS._attachments(row))
    except ATTACHMENTS.AttachmentReceiptError:
        has_attachments=True
        block("invalid_attachment_list","邮件附件清单无法可靠验证")
    for table,code,message in (
        ("personal_email_handoff_intents","durable_handoff_exists",
         "已有持久交接任务，同一编号不得重复审批"),
        ("personal_email_attachment_receipts","existing_attachment_freeze",
         "已有历史附件冻结凭证，需使用新邮件编号"),
    ):
        # Optional receipt schema is not needed for a message without files.
        if table=="personal_email_attachment_receipts" and not has_attachments:
            continue
        try:
            exists=conn.execute("SELECT 1 FROM "+table+" WHERE email_id=?",
                                (email_id,)).fetchone()
            if exists:block(code,message)
        except sqlite3.OperationalError:
            block("missing_required_schema:"+table,
                  "独立邮件审批数据结构尚不完整，禁止启用发信")
    # Same approval policy as the actual M6-51 writer, including personal
    # signature, immutable account, message threading, contact DNC,
    # locality, AI source and attachment evidence.
    try:
        checked=REVIEW.inspect(conn,actor,email_id,expected_content_hash=digest)
        if not checked.get("business_checks_passed"):
            for index,reason in enumerate(checked.get("blocking_reasons") or []):
                block("policy_%02d"%index,str(reason))
    except Exception:
        block("approval_policy_unavailable","审批政策检查失败，必须维持禁发")
    release=PERSONAL_RELEASE.inspect(conn,actor,mail["id"])
    if not release["approval_available"] and row.get("status") in ("draft","awaiting_approval"):
        block("approval_not_released",release["approval_block_reason"] or "当前员工邮箱真实审批未开放")
    if already_approved and not release["schedule_available"]:
        block("schedule_not_released",release["schedule_block_reason"] or "当前员工邮箱定时发送未开放")
    # This GET endpoint only reports what the current signed user may do.
    # Approval and scheduling remain separate explicit POST actions.
    return {"ok":True,"email_id":email_id,
        "mailbox_address":mail["address_normalized"],
        "scope":"signed_employee_own_mailbox_only",
        "current_content_hash":digest,
        "preview_hash_matches":bool(expected_content_hash==digest),
        "business_checks_passed":not any(
            x["code"].startswith("policy_") for x in problems),
        "blockers":problems,"release":release,
        "ready_for_human_review":not any(
            x["code"] not in {"approval_not_released","schedule_not_released"}
            for x in problems),
        "approval_commissioned":release["approval_available"],
        "can_approve":bool(not problems and row.get("status") in ("draft","awaiting_approval")
            and release["approval_available"]),
        "can_schedule":bool(not problems and already_approved and release["schedule_available"]),
        "can_send":False,
        "read_only":True,"crm_write_count":0,"smtp_called":False}
