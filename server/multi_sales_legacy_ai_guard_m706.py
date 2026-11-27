"""Original CRM AI tools: tenant-safe legacy IMAP and live mailbox provenance.

Shared old web routes must not treat an inbound row ID as authorization.
Historical unbound 4192 receipts remain visible to the original operator,
but writes require the genuine original IMAP-sync event and recipient proof.
No provider, SMTP, mailbox sync or external side effects in this module.
"""
from __future__ import annotations

import json
import sqlite3
from email.utils import getaddresses

from fastapi import HTTPException

import multi_sales_identity as IDENT
import multi_sales_private_channels as PRIVATE
import email_outbox_service as OUTBOX
import email_reply_builder as THREAD
import multi_sales_imap_integrity_m708 as IMAP_INTEGRITY
import multi_sales_legacy_transport_provenance_m714 as LEGACY_PROVENANCE

LEGACY_SYNC_SOURCE = "Email MCP IMAP回复同步"
# These are archived 4192 recipient identities, not login-name permissions.
LEGACY_4192_INBOUND_ADDRESSES = frozenset({
    "alex@lanjingchemical.com", "info@lanjingchemical.com",
})
ACTIVE_OUTBOX = ("draft", "awaiting_approval", "approved", "scheduled",
                 "sending", "sent", "delivery_unconfirmed",
                 "awaiting_confirmation")


def authorized_inbound(conn:sqlite3.Connection,actor:str,inbound_id:str,
                       *,allow_ignored:bool=False):
    person=conn.execute("SELECT role,status FROM crm_users WHERE id=?",
                        (actor,)).fetchone()
    if not person or person["status"]!="active" or person["role"] not in (
            "admin","sales"):
        raise HTTPException(403,"需要当前有效的业务角色")
    row=conn.execute("""SELECT i.*, c.owner_user_id,c.excluded,c.merged_into,
        e.id AS proof_event,e.channel AS proof_channel,
        e.direction AS proof_direction,e.event_type AS proof_type,
        e.source AS proof_source,e.source_hash AS proof_source_hash,
        e.message_id AS proof_message_id,e.subject AS proof_subject,
        e.body AS proof_body
        FROM email_inbound i
        JOIN customers c ON c.id=i.customer_id
        LEFT JOIN events e ON e.id=i.event_id AND e.customer_id=i.customer_id
        WHERE i.id=? AND c.owner_user_id=?""",
        (inbound_id,actor)).fetchone()
    # ID enumeration and non-owned inbox access yield the same generic code.
    if not row:
        raise HTTPException(404,"未找到本人客户的已核验来信")
    i=dict(row)
    if (i["kind"]!="reply" or i["match_status"]!="applied" or
        i["excluded"] or i["merged_into"] or i["body_truncated"] or
        not i["proof_event"] or i["proof_channel"]!="email" or
        i["proof_direction"]!="in" or i["proof_type"]!="客户回复" or
        not all(str(i.get(x) or "").strip() for x in (
            "imap_folder","imap_uidvalidity","imap_uid","message_id",
            "from_addr"))):
        raise HTTPException(409,"邮件缺少真实回复事件或原始收件证明")
    if i["ai_ignored_at"] and not allow_ignored:
        raise HTTPException(409,"该来信已从 AI 分析队列移除")
    try:
        IMAP_INTEGRITY.check_linked_event(i,{
            "message_id":i["proof_message_id"],
            "subject":i["proof_subject"],
            "body":i["proof_body"],
            "source_hash":i["proof_source_hash"],
        },require_legacy_hash=i["proof_source"]==LEGACY_SYNC_SOURCE)
    except IMAP_INTEGRITY.ReceiptIntegrityError as exc:
        raise HTTPException(409,str(exc)) from exc
    try:
        parsed=[*json.loads(i["to_json"] or "[]"),
                *json.loads(i["cc_json"] or "[]")]
        recipients={addr.casefold() for _,addr in getaddresses(
            [str(v) for v in parsed]) if addr}
    except (ValueError,TypeError):
        raise HTTPException(409,"原邮件的物理收件人信息无法核实")
    account_id=i.get("mailbox_account_id")
    if account_id:
        owner=conn.execute("""SELECT a.address_normalized
            FROM channel_accounts a JOIN user_channel_bindings b
              ON b.account_id=a.id JOIN crm_users u ON u.id=b.user_id
            WHERE a.id=? AND a.company_id='LANJING'
              AND a.channel='email' AND a.enabled=1
              AND a.verification_status='verified'
              AND b.user_id=? AND b.active=1 AND b.permission='owner'
              AND u.status='active'""",(account_id,actor)).fetchone()
        if not owner or owner[0].casefold() not in recipients:
            raise HTTPException(403,"没有该物理收件邮箱的实际归属")
    else:
        # Pre-multiuser inbox receipts were imported by a single 4192 bridge.
        # NULL alone is NEVER proof of personal mailbox ownership. Require
        # original sync provenance plus one of its archived To/CC recipients.
        if (actor!=IDENT.ALEX_ID or
            i["proof_source"]!=LEGACY_SYNC_SOURCE or
            not (recipients & LEGACY_4192_INBOUND_ADDRESSES)):
            raise HTTPException(403,"无独立邮箱归属的历史邮件不能自动操作")
    if i.get("outbox_id"):
        old=conn.execute("""SELECT * FROM email_outbox WHERE id=?""",
            (i["outbox_id"],)).fetchone()
        if (not old or old["customer_id"]!=i["customer_id"] or
            (old["sales_owner_user_id"] or IDENT.ALEX_ID)!=actor):
            raise HTTPException(409,"父邮件线程不属于当前负责人及邮箱")
        if old["mailbox_account_id"]!=account_id:
            # A verified current IMAP receipt may reply to a pre-cutover
            # physical 4192 send without a CRM account tag. Reuse the exact
            # sender/queue/hash/owner proof from the inbound gate; accepting
            # NULL without that proof would allow cross-mailbox AI access.
            if (not account_id or old["mailbox_account_id"] is not None
                    or not LEGACY_PROVENANCE.proves_original(
                        conn,account_id=account_id,owner_user_id=actor,
                        outbox=dict(old))):
                raise HTTPException(409,"父邮件线程不属于当前负责人及邮箱")
    return i


def authorized_ignore_inbound(conn:sqlite3.Connection,actor:str,inbound_id:str):
    """Authorize queue hiding for a proven website form or an original IMAP reply.

    Website enquiries are imported into email_inbound for review, but have no
    physical IMAP Message-ID. This exception is ONLY for hiding the AI queue
    item; all AI analysis/draft/reply operations keep authorized_inbound strict.
    """
    form=conn.execute("""SELECT 1 FROM email_inbound
        WHERE id=? AND imap_folder='website-form'""",(inbound_id,)).fetchone()
    if not form:
        return authorized_inbound(conn,actor,inbound_id,allow_ignored=True)
    person=conn.execute("SELECT role,status FROM crm_users WHERE id=?",
                        (actor,)).fetchone()
    if not person or person["status"]!="active" or person["role"] not in (
            "admin","sales"):
        raise HTTPException(403,"需要当前有效的业务角色")
    row=conn.execute("""SELECT i.*,c.owner_user_id,c.excluded,c.merged_into,
        w.status AS website_status,w.email AS website_email,
        e.channel AS proof_channel,e.direction AS proof_direction,
        e.event_type AS proof_type,e.source AS proof_source
        FROM email_inbound i
        JOIN customers c ON c.id=i.customer_id AND c.owner_user_id=?
        JOIN website_inbound w ON w.customer_id=i.customer_id
            AND w.event_id=i.event_id
            AND CAST(w.remote_message_id AS TEXT)=i.imap_uid
        JOIN events e ON e.id=w.event_id AND e.customer_id=i.customer_id
        WHERE i.id=? AND i.imap_folder='website-form'""",
        (actor,inbound_id)).fetchone()
    if not row:
        raise HTTPException(404,"未找到本人客户的已核验来信")
    i=dict(row)
    if (i["kind"]!="reply" or i["match_status"]!="applied" or
        i["excluded"] or i["merged_into"] or i["body_truncated"] or
        i["mailbox_account_id"] is not None or i["message_id"] or
        i["imap_uidvalidity"]!="lanjingchemical-v1" or
        i["website_status"]!="applied" or
        not i["from_addr"] or not i["website_email"] or
        i["from_addr"].casefold()!=i["website_email"].casefold() or
        i["proof_channel"]!="web_form" or
        i["proof_direction"]!="in" or i["proof_type"]!="询价" or
        i["proof_source"]!="lanjingchemical.com website form"):
        raise HTTPException(409,"官网表单来源与客户归属无法核实")
    return i


def require_no_active_reply(conn,inbound,actor,*,action:str):
    """Never revise, ignore or silently reuse a scheduled/approved send."""
    rows=conn.execute("""SELECT id,customer_id,sales_owner_user_id,
            mailbox_account_id,status,approval_status,approved_at,sent_at,
            email_mcp_msgid FROM email_outbox
        WHERE reply_to_inbound_id=? ORDER BY created_at DESC,id DESC""",
        (inbound["id"],)).fetchall()
    for r in rows:
        if (r["customer_id"]!=inbound["customer_id"] or
            (r["sales_owner_user_id"] or IDENT.ALEX_ID)!=actor or
            r["mailbox_account_id"]!=inbound["mailbox_account_id"]):
            raise HTTPException(409,"该回复线程存在不同负责人或邮箱的草稿")
        if (r["status"] in ACTIVE_OUTBOX or r["approved_at"] or
            r["sent_at"] or r["email_mcp_msgid"]):
            if (action in ("ignore","reanalyze") or
                r["status"] not in ("draft","awaiting_approval") or
                r["approval_status"] not in ("awaiting_approval","draft")):
                raise HTTPException(409,"该回复已关联待审、已批准或已排程邮件，须先在邮件审核中处理")
    return {r["id"] for r in rows}


def verify_new_drafts(conn,inbound,actor,before_ids:set[str],
                      *,claimed_id:str|None=None):
    """Enforce original draft ownership and thread, even if AI claims success."""
    rows=conn.execute("""SELECT * FROM email_outbox
        WHERE reply_to_inbound_id=? ORDER BY created_at DESC,id DESC""",
        (inbound["id"],)).fetchall()
    if claimed_id and claimed_id not in {r["id"] for r in rows}:
        raise HTTPException(409,"AI 返回的草稿不属于当前原始来信")
    for raw in rows:
        o=dict(raw)
        if o["id"] in before_ids and o["id"]!=claimed_id:
            continue
        mid,refs=THREAD.reply_thread_fields(inbound)
        to_addr={m.casefold() for _,m in getaddresses([
            o.get("to_addr") or ""]) if m}
        if (o["customer_id"]!=inbound["customer_id"] or
            (o.get("sales_owner_user_id") or IDENT.ALEX_ID)!=actor or
            o.get("mailbox_account_id")!=inbound["mailbox_account_id"] or
            str(inbound["from_addr"]).casefold() not in to_addr or
            o.get("in_reply_to")!=mid or
            json.loads(o.get("references_json") or "[]")!=refs or
            not THREAD.has_matching_parent_quote(o.get("body_text"),
                    o.get("body_html"),inbound) or
            o.get("content_hash")!=OUTBOX.compute_content_hash(o) or
            o.get("status") not in ("draft","awaiting_approval") or
            o.get("approval_status") not in ("draft","awaiting_approval") or
            o.get("approved_at") or o.get("sent_at") or
            o.get("email_mcp_msgid") or o.get("smtp_message_id") or
            o.get("scheduled_at")):
            raise HTTPException(409,"AI 新草稿没有通过原始邮箱/客户/线程/未审批校验")
    return len(rows)-len(before_ids)
