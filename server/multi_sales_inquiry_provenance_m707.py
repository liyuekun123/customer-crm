"""Evidence gate for the inbound *unmatched* inquiry and background lanes.

Legacy 4192 mail has no personal mailbox ID. Its actual To/CC plus original
IMAP receipt are required; NULL mailbox does not grant new employees access.
New mailbox identities use the active verified owner binding instead of
assuming the customer owner or a login name proves physical receipt.
No network, Provider, or write calls.
"""
from __future__ import annotations

import json
from email.utils import getaddresses

import multi_sales_identity as ID
import multi_sales_legacy_ai_guard_m706 as LEGACY
import multi_sales_imap_integrity_m708 as IMAP_INTEGRITY


class InquiryProvenanceError(ValueError):
    pass


def _receivers(row):
    try:
        to=json.loads(row.get("to_json") or "[]")
        cc=json.loads(row.get("cc_json") or "[]")
        if not isinstance(to,list) or not isinstance(cc,list):
            raise ValueError("recipient lists invalid")
        addresses={email.strip().casefold() for _,email in getaddresses(
            [str(part) for part in (*to,*cc)]) if email}
        if not addresses:
            raise ValueError("no physical recipient")
        return addresses
    except (TypeError,ValueError,AttributeError) as exc:
        raise InquiryProvenanceError("原始邮箱 To/CC 缺少可信收件证明") from exc


def verify(conn,inbound_id,*,allow_applied=False,expected_customer_id=None):
    """Return the unique owner and inbound, or reject before classification/search.

    For unmatched mail there is no customer event yet; its receipt must have
    a nonempty IMAP tuple, RFC Message-ID and original physical recipient.
    For rematched mail also require a genuine Email/in reply event.
    """
    raw=conn.execute("SELECT * FROM email_inbound WHERE id=?",
                     (inbound_id,)).fetchone()
    if raw is None:
        raise InquiryProvenanceError("找不到原始邮箱收件记录")
    item=dict(raw)
    if (item.get("kind")!="reply" or
        item.get("match_status") not in
          (("unmatched","applied") if allow_applied else ("unmatched",)) or
        item.get("ai_ignored_at") or
        not all(str(item.get(k) or "").strip() for k in (
            "imap_folder","imap_uidvalidity","imap_uid","message_id",
            "from_addr"))):
        raise InquiryProvenanceError("邮件不是已接收、完整、可处理的原始回复")
    recipients=_receivers(item)
    account_id=item.get("mailbox_account_id")
    if account_id:
        bindings=conn.execute("""SELECT b.user_id,a.address_normalized
            FROM channel_accounts a
            JOIN user_channel_bindings b ON b.account_id=a.id
            JOIN crm_users u ON u.id=b.user_id
            WHERE a.id=? AND a.company_id='LANJING'
              AND a.channel='email' AND a.enabled=1
              AND a.verification_status='verified'
              AND b.active=1 AND b.permission='owner'
              AND u.status='active' AND u.role IN ('admin','sales')""",
            (account_id,)).fetchall()
        owners={b["user_id"] for b in bindings
                if str(b["address_normalized"] or "").casefold() in recipients}
        if len(owners)!=1:
            raise InquiryProvenanceError("邮箱归属或原始收件人身份不可唯一核验")
        owner=next(iter(owners))
    else:
        # The archived 4192 original inbound is not attached to a new
        # employee. This exception is evidence of the old physical bridge,
        # NOT a general policy that any NULL account is Alex-owned.
        if not recipients.intersection(LEGACY.LEGACY_4192_INBOUND_ADDRESSES):
            raise InquiryProvenanceError("旧收件通道与原始邮件 To/CC 不匹配")
        owner=ID.ALEX_ID
    user=conn.execute("SELECT status,role FROM crm_users WHERE id=?",
                      (owner,)).fetchone()
    if not user or user["status"]!="active" or user["role"] not in (
            "admin","sales"):
        raise InquiryProvenanceError("归属人不可用")
    customer_id=item.get("customer_id")
    if expected_customer_id is not None and customer_id!=expected_customer_id:
        raise InquiryProvenanceError("原始邮件没有绑定当前询盘客户")
    if customer_id:
        customer=conn.execute("""SELECT owner_user_id,excluded,merged_into
            FROM customers WHERE id=?""",(customer_id,)).fetchone()
        if (not customer or customer["owner_user_id"]!=owner or
            customer["excluded"] or customer["merged_into"]):
            raise InquiryProvenanceError("已匹配客户与物理邮箱负责人不一致或已停止开发")
    if item["match_status"]=="applied":
        event=conn.execute("""SELECT channel,direction,event_type,source,customer_id,
            source_hash,message_id,subject,body
            FROM events WHERE id=?""",(item.get("event_id"),)).fetchone()
        if (not event or event["channel"]!="email" or
            event["direction"]!="in" or event["event_type"]!="客户回复" or
            event["customer_id"]!=customer_id or
            (not account_id and event["source"]!=LEGACY.LEGACY_SYNC_SOURCE)):
            raise InquiryProvenanceError("已匹配邮件缺少可信原始入站事件")
        try:
            IMAP_INTEGRITY.check_linked_event(
                item,dict(event),
                require_legacy_hash=event["source"]==LEGACY.LEGACY_SYNC_SOURCE)
        except IMAP_INTEGRITY.ReceiptIntegrityError as exc:
            raise InquiryProvenanceError(str(exc)) from exc
        if item.get("outbox_id"):
            outbound=conn.execute("""SELECT customer_id,sales_owner_user_id,
                mailbox_account_id FROM email_outbox WHERE id=?""",
                (item["outbox_id"],)).fetchone()
            if (not outbound or outbound["customer_id"]!=customer_id or
                (outbound["sales_owner_user_id"] or ID.ALEX_ID)!=owner or
                outbound["mailbox_account_id"]!=account_id):
                raise InquiryProvenanceError("原始邮件线程来自不同负责人或邮箱")
    else:
        if item.get("event_id") or customer_id or item.get("outbox_id"):
            raise InquiryProvenanceError("未匹配邮件已有不一致的客户或事件记录")
    return {"inbound":item,"owner_user_id":owner,
            "mailbox_account_id":account_id,"source":"verified_imap_to_cc"}


def require_customer_owner(conn,customer_id,owner):
    customer=conn.execute("""SELECT owner_user_id,excluded,merged_into
        FROM customers WHERE id=?""",(customer_id,)).fetchone()
    if not customer or customer["owner_user_id"]!=owner or (
            customer["excluded"] or customer["merged_into"]):
        raise InquiryProvenanceError("询盘客户与收件邮箱负责人不一致")


_RECEIPT_FIELDS=("imap_folder","imap_uidvalidity","imap_uid","message_id",
                 "from_addr","to_json","cc_json","subject","body_text",
                 "body_truncated","match_status","customer_id","event_id",
                 "mailbox_account_id")


def recheck(conn,original,*,allow_applied=False,expected_customer_id=None):
    current=verify(conn,original["inbound"]["id"],
                   allow_applied=allow_applied,
                   expected_customer_id=expected_customer_id)
    if (current["owner_user_id"]!=original["owner_user_id"] or
        any(original["inbound"].get(f)!=current["inbound"].get(f)
            for f in _RECEIPT_FIELDS)):
        raise InquiryProvenanceError(
            "原始来信或客户归属在处理期间已变更，需重新核验")
    return current
