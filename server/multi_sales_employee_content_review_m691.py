"""M6-91 employee-reviewed content is NEVER a mail-approval or send authorization.

A separate, revision-bound decision avoids legacy workers interpreting an
'approved' email_outbox as ready for automatic scheduling. Approval and SMTP
remain governed by their original fail-closed gates.
"""
from __future__ import annotations

import json
import re
import sqlite3
from email.utils import getaddresses
from fastapi import HTTPException
from pydantic import BaseModel, Field

import multi_sales_original_draft_m632 as DRAFT
import multi_sales_formal_business as TX
import multi_sales_mailbox as MAIL
import multi_sales_attachment_receipt_m643 as RECEIPT
import email_outbox_service as EOS
import email_reply_builder as THREAD
import lanjing_initial_outreach_service as INITIAL
import ai_reply_clarification_service as CLARIFY
import commercial_request_coverage_service as COVERAGE
import email_attachment_service as ATTACH
import luoke_business_context as BRAND
import services as AUDIT
from db import now_str


SCHEMA="""CREATE TABLE IF NOT EXISTS personal_email_content_reviews(
    email_id TEXT PRIMARY KEY,
    reviewed_by_user_id TEXT NOT NULL,
    mailbox_account_id TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    sender_identity_hash TEXT NOT NULL,
    signature_snapshot_hash TEXT NOT NULL,
    reviewed_at TEXT NOT NULL,
    FOREIGN KEY(email_id) REFERENCES email_outbox(id)
)"""


class ContentReviewIn(BaseModel):
    expected_content_hash:str=Field(min_length=64,max_length=64)
    action:str=Field(pattern=r"^(confirm|revoke)$")


def _stored(conn,email_id):
    from database_access import table_exists
    if not table_exists(conn,"personal_email_content_reviews"):
        return None
    row=conn.execute(
        "SELECT * FROM personal_email_content_reviews WHERE email_id=?",
        (email_id,)).fetchone()
    return dict(row) if row else None


def _valid(conn,stored,row,uid):
    if not stored:
        return False
    digest=EOS.compute_content_hash(row)
    try:
        active=MAIL.bound_mailbox(conn,uid,row["mailbox_account_id"],for_send=False)
        signature=MAIL.signature_snapshot(conn,row["mailbox_account_id"])
    except MAIL.MailboxIdentityError:
        return False
    customer=conn.execute("SELECT owner_user_id,excluded,merged_into FROM customers WHERE id=?",
                          (row["customer_id"],)).fetchone()
    if not customer or customer["owner_user_id"]!=uid or customer["excluded"] or customer["merged_into"]:
        return False
    # Some historical drafts have no contact_id.  An address-level DNC is
    # still binding and must invalidate the saved review immediately.
    import email_reply_all_recipients as REPLY_ALL
    to_addrs = REPLY_ALL.parse_address_list(row.get("to_addr") or "")
    for addr in to_addrs:
        if conn.execute("""SELECT 1 FROM contacts
             WHERE customer_id=? AND lower(trim(email))=?
               AND is_do_not_send=1 LIMIT 1""",
            (row["customer_id"], addr)).fetchone():
            return False
    if row.get("contact_id"):
        contact=conn.execute("SELECT email,is_do_not_send FROM contacts WHERE id=? AND customer_id=?",
                             (row["contact_id"],row["customer_id"])).fetchone()
        if not contact or contact["is_do_not_send"] or not REPLY_ALL.contact_matches_to_addr(
                contact["email"], row.get("to_addr"), is_reply=bool(row.get("reply_to_inbound_id"))):
            return False
    if row.get("task_id"):
        task=conn.execute("SELECT assigned_user_id,customer_id FROM tasks WHERE id=?",
                          (row["task_id"],)).fetchone()
        if not task or task["customer_id"]!=row["customer_id"] or task["assigned_user_id"] not in (None,uid):
            return False
    return bool(
        row.get("status") in ("draft","awaiting_approval")
        and row.get("approval_status")!="approved"
        and not row.get("approved_content_hash")
        and stored["reviewed_by_user_id"]==uid
        and stored["mailbox_account_id"]==row["mailbox_account_id"]
        and stored["content_hash"]==row["content_hash"]==digest
        and stored["sender_identity_hash"]==row["sender_identity_hash"]
        and stored["sender_identity_hash"]==MAIL.sender_snapshot_hash(active)
        and stored["signature_snapshot_hash"]==row["signature_snapshot_hash"]
        and stored["signature_snapshot_hash"]==signature["snapshot_hash"]
    )


def _check(conn,uid,email_id,expected_hash):
    row,mailbox=DRAFT._mine(conn,uid,email_id)
    reasons=[]
    def add(value):
        if value and str(value) not in reasons:reasons.append(str(value))
    digest=EOS.compute_content_hash(row)
    if not re.fullmatch("[a-f0-9]{64}",expected_hash or "") or digest!=expected_hash:
        add("草稿内容已变化，请重新预览当前版本")
    if row.get("content_hash")!=digest:
        add("数据库中的邮件内容哈希已失效")
    if (row.get("status") not in ("draft","awaiting_approval")
            or row.get("approval_status")=="approved"
            or row.get("approved_content_hash") or row.get("approved_at")):
        add("此邮件不是等待本人审核的草稿")
    if (row.get("review_held_at") or row.get("sent_at")
            or row.get("smtp_message_id") or row.get("email_mcp_msgid")
            or row.get("crm_event_id") or row.get("transport_job_account_id")):
        add("邮件已挂起或已有实际发送记录，禁止重复审核")
    if mailbox["verification_status"]!="verified":
        add("本人邮箱身份未核验")
    if row.get("sender_identity_hash")!=MAIL.sender_snapshot_hash(mailbox):
        add("发件账号身份锁定已失效")
    try:
        sig=MAIL.signature_snapshot(conn,mailbox["id"])
        if row.get("signature_snapshot_hash")!=sig["snapshot_hash"]:
            add("签名已更新，请重新生成或编辑草稿")
        if (not sig["signature_text"].strip()
                or sig["signature_text"].strip() not in (row.get("body_text") or "")
                or not sig["signature_html"].strip()
                or sig["signature_html"].strip() not in (row.get("body_html") or "")):
            add("正文未包含当前账号的完整个人签名")
    except MAIL.MailboxIdentityError:
        add("尚未设置本人独立邮件签名")
    if BRAND.PUBLIC_BRAND!="lanjing":
        add("当前非澜晶业务身份，禁止员工邮件审核")
    if not row.get("to_addr") or not row.get("subject") or not row.get("body_text"):
        add("收件人、标题及正文不能为空")
    cust=conn.execute("SELECT excluded,merged_into,owner_user_id FROM customers WHERE id=?",
                      (row["customer_id"],)).fetchone()
    if not cust or cust["owner_user_id"]!=uid or cust["excluded"] or cust["merged_into"]:
        add("客户负责人已变化、客户被排除或已合并")
    if row.get("contact_id"):
        import email_reply_all_recipients as REPLY_ALL
        contact=conn.execute(
            "SELECT email,is_do_not_send FROM contacts WHERE id=? AND customer_id=?",
            (row["contact_id"],row["customer_id"])).fetchone()
        if (not contact or contact["is_do_not_send"]
                or not REPLY_ALL.contact_matches_to_addr(
                    contact["email"], row.get("to_addr"), is_reply=bool(row.get("reply_to_inbound_id")))):
            add("原联系人缺失、被禁联或不匹配收件邮箱")
    if conn.execute("""SELECT 1 FROM contacts WHERE customer_id=?
        AND lower(trim(email))=lower(trim(?)) AND is_do_not_send=1
        LIMIT 1""",(row["customer_id"],row.get("to_addr") or "")).fetchone():
        add("收件邮箱已被登记为禁止联系")
    if row.get("reply_to_inbound_id") or row.get("in_reply_to"):
        parent=conn.execute("SELECT * FROM email_inbound WHERE id=?",
                            (row.get("reply_to_inbound_id"),)).fetchone()
        if not parent:
            add("回复原邮件不存在，拒绝破坏引用线程")
        else:
            parent=dict(parent)
            msg,refs=THREAD.reply_thread_fields(parent)
            try:recorded=json.loads(row.get("references_json") or "[]")
            except (TypeError,ValueError):recorded=[]
            if (parent["customer_id"]!=row["customer_id"]
                    or parent["mailbox_account_id"]!=mailbox["id"]
                    or not msg or row.get("in_reply_to")!=msg
                    or recorded!=refs or not THREAD.has_matching_parent_quote(
                        row.get("body_text"),row.get("body_html"),parent)):
                add("原始来信与本人邮箱/引用链不匹配")
            try:
                to=json.loads(parent.get("to_json") or "[]")
                cc=json.loads(parent.get("cc_json") or "[]")
                addressed={addr.casefold() for _,addr in getaddresses(
                    [str(v) for v in to+cc]) if addr}
                if mailbox["address_normalized"].casefold() not in addressed:
                    add("原始邮件未明确发送到当前员工的个人邮箱")
            except (ValueError,TypeError):
                add("原始邮件收件人证明不可解析")
    if row.get("task_id"):
        task=conn.execute(
            "SELECT customer_id,assigned_user_id FROM tasks WHERE id=?",
            (row["task_id"],)).fetchone()
        if not task or task["customer_id"]!=row["customer_id"] or task["assigned_user_id"] not in (None,uid):
            add("任务已不再分配给当前员工")
    for check in (
        lambda:INITIAL.approval_errors(conn,row,confirmed_country_exception=False),
        lambda:EOS.mandatory_ai_source_errors(row,conn),
        lambda:EOS.task_purpose_errors(conn,row),
        lambda:EOS.outbound_closing_errors(row,conn=conn),
        lambda:CLARIFY.approval_errors(conn,row),
        lambda:COVERAGE.approval_errors(conn,row),
        lambda:ATTACH.validation_errors(row,conn=conn),
    ):
        try:
            for item in check() or []:add(item)
        except Exception:
            add("业务完整性检查暂不可用，不能确认此草稿")
    if not reasons and _stored(conn,email_id) and _valid(
            conn,_stored(conn,email_id),row,uid):
        reviewed=True
    else:reviewed=False
    return {"ok":True,"email_id":email_id,"content_hash":digest,
            "review_ready":not bool(reasons),"blocking_reasons":reasons,
            "content_review_valid":reviewed,
            "reviewed_at":_stored(conn,email_id)["reviewed_at"] if reviewed else None,
            "approval_status":row.get("approval_status"),
            "mailbox_address":mailbox["address_normalized"],
            "send_enabled":False,"schedule_enabled":False,
            "official_approval_granted":False,"email_sent":False}


def inspect(conn,uid,email_id,expected_hash):
    return _check(conn,uid,email_id,expected_hash)


def decide(database,uid,email_id,payload:ContentReviewIn):
    def work(conn):
        outcome=_check(conn,uid,email_id,payload.expected_content_hash)
        if payload.action=="confirm" and not outcome["review_ready"]:
            import lanjing_mail_gate_audit as MAIL_AUDIT
            row=dict(conn.execute('SELECT * FROM email_outbox WHERE id=?',
                                  (email_id,)).fetchone())
            raise HTTPException(409,MAIL_AUDIT.explain_refusal(
                outcome["blocking_reasons"][:8],row=row,
                stage='personal_content_confirmation',persist=True,conn=conn))
        if payload.action=="revoke" and outcome["content_hash"]!=payload.expected_content_hash:
            raise HTTPException(409,"已不是原审核版本，请重新打开")
        if not _stored(conn,email_id):
            if payload.action=="revoke":
                return {**outcome,"content_review_valid":False,"changed":False}
            from database_access import table_exists
            if not table_exists(conn,"personal_email_content_reviews"):
                conn.execute(SCHEMA)
        if payload.action=="revoke":
            changed=conn.execute("DELETE FROM personal_email_content_reviews WHERE email_id=? AND reviewed_by_user_id=?",
                                 (email_id,uid)).rowcount
            if changed:
                AUDIT.log_change(conn,"personal_email_content_reviews",email_id,
                    "content_review",outcome["content_hash"],None,
                    reason="本人撤销当前草稿内容确认，不影响发送状态",actor=uid)
            return {**outcome,"content_review_valid":False,"changed":bool(changed),
                    "email_sent":False,"official_approval_granted":False}
        if outcome["content_review_valid"]:
            return {**outcome,"changed":False}
        before,account=DRAFT._mine(conn,uid,email_id)
        conn.execute("""INSERT INTO personal_email_content_reviews(
          email_id,reviewed_by_user_id,mailbox_account_id,content_hash,
          sender_identity_hash,signature_snapshot_hash,reviewed_at)
          VALUES(?,?,?,?,?,?,?) ON CONFLICT(email_id) DO UPDATE SET
          reviewed_by_user_id=excluded.reviewed_by_user_id,
          mailbox_account_id=excluded.mailbox_account_id,
          content_hash=excluded.content_hash,
          sender_identity_hash=excluded.sender_identity_hash,
          signature_snapshot_hash=excluded.signature_snapshot_hash,
          reviewed_at=excluded.reviewed_at""",
          (email_id,uid,account["id"],outcome["content_hash"],
           before["sender_identity_hash"],before["signature_snapshot_hash"],now_str()))
        AUDIT.log_change(conn,"personal_email_content_reviews",email_id,
            "content_review",None,outcome["content_hash"],
            reason="本人已确认邮件内容，不代表批准发送或交接 SMTP",actor=uid)
        # Deliberately DOES NOT write email_outbox.approval_status=approved.
        # The Alex scheduler and approval watchdog therefore see no new job.
        return {**outcome,"content_review_valid":True,"changed":True,
                "official_approval_granted":False,"email_sent":False}
    return TX._tx(database,work)
