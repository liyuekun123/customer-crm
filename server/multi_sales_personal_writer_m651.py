"""M6-51 single CRM writer; gated approval + immutable local intent. No SMTP."""
from __future__ import annotations
import os
import re
from datetime import datetime,timedelta
from zoneinfo import ZoneInfo
from fastapi import HTTPException
import email_outbox_service as EOS
import email_engagement_service as ENG
import email_local_hours_policy as HOURS
import multi_sales_attachment_receipt_m643 as FILES
import multi_sales_formal_business as DB
import multi_sales_original_draft_m632 as DRAFT
import multi_sales_original_approval_m634 as REVIEW
import multi_sales_iris_dispatch_proof as PROOF
import multi_sales_legacy_approval_restore as LEGACY_RESTORE
import lanjing_retained_lifecycle_reconcile as LIFECYCLE
from db import now_str

def _gate(*,handoff=False):
    if (os.environ.get("CRM_PERSONAL_APPROVAL_RELEASE_ENABLED")!="1"
        or os.environ.get("CRM_EMPLOYEE_SCOPED_WRITES_ENABLED")!="1"
        or os.environ.get("CRM_ACTIVE_COMPANY")!="LANJING"):
        raise HTTPException(409,"本人邮件事务尚未正式开放")
    if handoff and os.environ.get("CRM_PERSONAL_HANDOFF_PREPARE_ENABLED")!="1":
        raise HTTPException(409,"跨服务交接意图仍未开放")

def _hash(value):
    if not isinstance(value,str) or not re.fullmatch(r"[a-f0-9]{64}",value):
        raise HTTPException(409,"审核版本 SHA-256 无效")

def _intent(conn,email_id):
    return conn.execute("SELECT * FROM personal_email_handoff_intents WHERE email_id=?",
                        (email_id,)).fetchone()


def _immediate_intent(conn,email_id):
    from database_access import table_exists
    return bool(table_exists(conn,"personal_email_immediate_intents") and conn.execute(
        "SELECT 1 FROM personal_email_immediate_intents WHERE email_id=?",
        (email_id,)).fetchone())

def approve(database,uid,email_id,payload:DRAFT.ApprovalIn):
    """Single SQL transaction includes approval and bytes-exact file manifest."""
    _gate()
    _hash(payload.expected_content_hash)
    # Obsolete country-confirm flag is a compatibility no-op; identity and
    # all independent approval checks remain mandatory.
    if payload.approved_by not in (None,uid):
        raise HTTPException(409,"不能代其他员工审批")
    # Synchronously verify any unverified To-recipient via MX + QEV OUTSIDE the
    # approval write transaction so ad-hoc/manual drafts do not fail with
    # qev_verification_pending on the human's approve click.
    from contextlib import closing
    import sqlite_connection_policy as SQLITE
    import quickemailverification_service as QEV
    pre_row=None
    with closing(SQLITE.read_only(database,timeout=12,rows=True)) as ro_conn:
        cand,_=DRAFT._mine(ro_conn,uid,email_id)
        if (not _intent(ro_conn,email_id) and not _immediate_intent(ro_conn,email_id)
            and cand["status"] in ("draft","awaiting_approval")
            and not cand.get("approved_at") and not cand.get("approved_content_hash")
            and cand.get("approval_status")!="approved" and not cand.get("review_held_at")
            and not cand.get("sent_at") and not cand.get("email_mcp_msgid")
            and not cand.get("smtp_message_id") and not cand.get("crm_event_id")):
            pre_digest=EOS.compute_content_hash(cand)
            if cand.get("content_hash")==pre_digest and payload.expected_content_hash==pre_digest:
                pre_row=dict(cand)
    if pre_row is not None:
        QEV.verify_outbox_recipients_for_approval(database,pre_row)
    def work(conn):
        row,_=DRAFT._mine(conn,uid,email_id)
        if _intent(conn,email_id) or _immediate_intent(conn,email_id):
            raise HTTPException(409,"已存在持久交接意图，不可重复审批")
        if (row["status"] not in ("draft","awaiting_approval")
            or row.get("approved_at") or row.get("approved_content_hash")
            or row.get("approval_status")=="approved" or row.get("review_held_at")
            or row.get("sent_at") or row.get("email_mcp_msgid")
            or row.get("smtp_message_id") or row.get("crm_event_id")):
            raise HTTPException(409,"邮件不在首次本人审批状态")
        digest=EOS.compute_content_hash(row)
        if row.get("content_hash")!=digest or payload.expected_content_hash!=digest:
            raise HTTPException(409,"邮件已变化，请刷新预览")
        # An explicit click on the original '批准此版本' also rebinds the
        # byte-identical legacy Alex footer, if fully proven.  This changes
        # ONLY owner/snapshot hashes, not the authored visible email bytes.
        # Review and final approval remain in this same rollback-on-error
        # transaction; there is NO queue POST or SMTP send.
        try:
            rebound=LEGACY_RESTORE.bind_in_approval(
                conn,uid,row,payload.expected_content_hash)
        except ValueError as exc:
            raise HTTPException(409,str(exc)) from exc
        if rebound:
            row=rebound
            digest=EOS.compute_content_hash(row)
        # Older editor versions saved time-only edits before the manifest
        # followed schedule hashes. Repair only if audit history reconstructs
        # the exact previously frozen bytes. Human approval still follows.
        ENG.repair_verified_schedule_edit(conn,row,uid)
        checks=REVIEW.inspect(conn,uid,email_id,digest)
        if not checks.get("business_checks_passed") or checks.get("blocking_reasons"):
            raise HTTPException(409,"；".join(checks.get("blocking_reasons",[])[:8])
                                or "原版业务门禁未通过")
        # An attachment-free draft must not require the optional receipt schema.
        # Attached drafts still fail closed when the manifest cannot be frozen.
        stamp=now_str()
        from approval_draft_persistence import APPROVE
        changed=APPROVE.execute(conn,stamp=stamp,uid=uid,digest=digest,eid=email_id,account=row["mailbox_account_id"]).rowcount
        if changed!=1:raise HTTPException(409,"邮件审批状态已被并发修改")
        current=dict(conn.execute("SELECT * FROM email_outbox WHERE id=?",(email_id,)).fetchone())
        # Editing an approved but never queued draft revokes its approval,
        # not its prior evidence. Archive the old receipt and freeze the new
        # human-approved attachment bytes atomically in this transaction.
        previous_receipt_archived=FILES.archive_superseded_receipt(conn,current,uid)
        receipt=None
        if FILES._attachments(current):
            receipt=FILES.freeze_after_human_approval(conn,current,uid)
            FILES.verify_at_dispatch(conn,current)
        return {"ok":True,"email_id":email_id,"approved_content_hash":digest,
                "attachment_receipt":receipt,
                "previous_attachment_receipt_archived":previous_receipt_archived,
                "remote_queued":False,"email_sent":False}
    return DB._tx(database,work)

def prepare_handoff(database,uid,email_id,approved_hash):
    """Only commits a prepared local intent. No 4193 POST or status=scheduled."""
    _gate(handoff=True)
    _hash(approved_hash)
    def work(conn):
        row,mail=DRAFT._mine(conn,uid,email_id)
        if (row["status"]!="approved" or row.get("approval_status")!="approved"
            or _immediate_intent(conn,email_id)
            or row.get("approved_by_user_id")!=uid or not row.get("approved_at")
            or row.get("review_held_at") or row.get("sent_at")
            or row.get("smtp_message_id") or row.get("email_mcp_msgid")
            or row.get("crm_event_id") or row.get("content_hash")!=approved_hash
            or row.get("approved_content_hash")!=approved_hash
            or EOS.compute_content_hash(row)!=approved_hash
            or not EOS.approval_valid(row)):
            raise HTTPException(409,"本人批准版本无效")
        when=str(row.get("send_at_beijing") or "")
        try:planned=datetime.fromisoformat(when.replace("T"," "))
        except ValueError as exc:raise HTTPException(409,"发送时间无效") from exc
        # This column is an explicitly Beijing-local, timezone-naive clock.
        # Do not interpret it using the Mac's mutable system timezone.
        beijing_now=datetime.now(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
        if planned.tzinfo is not None or planned<=beijing_now+timedelta(minutes=1):
            raise HTTPException(409,"发送时间必须是未来的北京时间")
        errors=HOURS.plan_errors(conn,row,"schedule")
        if errors:raise HTTPException(409,"；".join(errors[:8]))
        if FILES._attachments(row):FILES.verify_at_dispatch(conn,row)
        try:
            payload=EOS.mcp_payload(row,include_schedule_time=True,conn=conn)
        except ValueError as exc:
            # A missing or changed personal signature is a business gate,
            # NOT an internal error.  No handoff intent is written here.
            raise HTTPException(409,str(exc)) from exc
        payload["expected_sender"]=mail["address_normalized"]
        # Older lifecycle reconciliation forgot that an already approved
        # task-bound EML is still active, then cancelled its source task.
        # Restore ONLY this self-labelled automatic false cancellation on
        # the owner's explicit schedule-confirm transaction. All original
        # approval/transport checks below remain required and rollback the
        # task repair if they fail. No remote 4193 call occurs here.
        LIFECYCLE.restore_auto_cancelled_approved_task(conn,row)
        try:
            PROOF.verify(conn,payload,mode="schedule",
                         worker_sender=mail["address_normalized"],
                         worker_endpoint=mail.get("endpoint"))
        except PROOF.ApprovalProofError as exc:
            raise HTTPException(409,str(exc)) from exc
        old=_intent(conn,email_id)
        if old:
            if (old["state"]!="prepared" or old["remote_msgid"]
                or old["sales_owner_user_id"]!=uid
                or old["mailbox_account_id"]!=row["mailbox_account_id"]
                or old["approved_content_hash"]!=approved_hash
                or old["send_at_beijing"]!=when):
                raise HTTPException(409,"交接意图不一致，禁止重复排程")
            return {"ok":True,"created":False,"state":"prepared",
                    "remote_queued":False,"email_sent":False}
        stamp=now_str()
        conn.execute("""INSERT INTO personal_email_handoff_intents
          (email_id,sales_owner_user_id,mailbox_account_id,approved_content_hash,
           send_at_beijing,state,created_at,changed_at)
          VALUES(?,?,?,?,?,'prepared',?,?)""",
          (email_id,uid,row["mailbox_account_id"],approved_hash,when,stamp,stamp))
        return {"ok":True,"created":True,"state":"prepared",
                "remote_queued":False,"email_sent":False}
    return DB._tx(database,work)
