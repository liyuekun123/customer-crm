"""Generic 4193 personal-mail handoff and receipt preflight (NO SMTP).

The old Iris transport has hard-coded Iris sender and queue paths. This
module checks the current owner-specific *CRM evidence* for any immutable
mailbox on 4193, without invoking the Iris network transport or altering
Alex's separate 4192 sender. All executable calls are fictional-only.
"""
from __future__ import annotations

import hmac
import json
import re
import sqlite3
import sqlite_connection_policy as SQLITE
from contextlib import closing
from email.utils import getaddresses
from pathlib import Path

import email_local_hours_policy as HOURS
import multi_sales_attachment_receipt_m643 as ATTACH
import multi_sales_mail_hub_preflight_m661 as PREFLIGHT
import multi_sales_mail_hub_runtime_m659 as RUNTIME


class HandoffProofError(ValueError):
    pass


def _json_list(value):
    try:items=json.loads(value or "[]") if isinstance(value,str) else value
    except (TypeError,ValueError) as exc:
        raise HandoffProofError("Invalid frozen list") from exc
    if not isinstance(items,list) or not all(isinstance(x,str) for x in items):
        raise HandoffProofError("Invalid frozen list")
    return items


def _approved(conn,spec,email_id,content_hash):
    # Includes exact SHA-256, owner/customer, signer, signature snapshot,
    # verified sender and authorized loopback 4193 profile checks.
    try:
        PREFLIGHT.inspect(conn,spec,email_id,content_hash)
    except PREFLIGHT.PreflightError as exc:
        raise HandoffProofError("Approval and sender verification failed") from exc
    record=conn.execute("SELECT * FROM email_outbox WHERE id=?",
                        (email_id,)).fetchone()
    if not record:
        raise HandoffProofError("Approved source missing")
    return dict(record)


def _content_safety(conn,spec,row,*,action="schedule",ref=None):
    customer=conn.execute("SELECT * FROM customers WHERE id=?",
                          (row["customer_id"],)).fetchone()
    if (not customer or customer["owner_user_id"]!=spec.owner_user_id
        or customer["excluded"] or customer["merged_into"]
        or customer["status"] in ("暂停","无效联系人","不再开发")):
        raise HandoffProofError("Customer no longer eligible")
    if row.get("contact_id"):
        contact=conn.execute("SELECT * FROM contacts WHERE id=? AND customer_id=?",
                (row["contact_id"],row["customer_id"])).fetchone()
        if (not contact or contact["is_do_not_send"]
            or contact["verify_result"] in ("退信","无MX","语法非法","封禁")):
            raise HandoffProofError("Recipient contact no longer eligible")
    if row.get("task_id"):
        task=conn.execute("SELECT * FROM tasks WHERE id=? AND customer_id=?",
              (row["task_id"],row["customer_id"])).fetchone()
        if not task or task["status"]!="open":
            raise HandoffProofError("Assigned task no longer open")
    if row.get("reply_to_inbound_id"):
        import email_reply_all_recipients as REPLY_ALL
        parent=conn.execute("SELECT * FROM email_inbound WHERE id=?",
                            (row["reply_to_inbound_id"],)).fetchone()
        if not parent:
            raise HandoffProofError("Reply parent absent")
        original=dict(parent)
        if (original.get("mailbox_account_id")!=spec.account_id
            or original.get("customer_id")!=row["customer_id"]
            or original.get("message_id")!=row.get("in_reply_to")
            or not REPLY_ALL.reply_to_addresses_match_parent(
                original, row.get("to_addr"), self_email=spec.sender)):
            raise HandoffProofError("Reply parent cross mailbox or thread")
        targets=_json_list(original.get("to_json"))+_json_list(original.get("cc_json"))
        addressed={s.casefold() for _,s in getaddresses(targets)}
        if spec.sender not in addressed:
            raise HandoffProofError("Reply parent not addressed to sender")
        if (not row.get("in_reply_to") or
            row["in_reply_to"] not in _json_list(row.get("references_json"))):
            raise HandoffProofError("Reply threading headers lost")
    else:
        if row.get("in_reply_to") and not _json_list(row.get("references_json")):
            raise HandoffProofError("Follow-up lacks references")
    try:
        if HOURS.plan_errors(conn,row,action,ref=ref):
            raise HandoffProofError("Customer local sending policy blocked schedule")
    except (ValueError,TypeError,KeyError) as exc:
        raise HandoffProofError("Sending local time unavailable") from exc
    try:
        if _json_list(row.get("attachments_json")):
            ATTACH.verify_at_dispatch(conn,row)
    except ATTACH.AttachmentReceiptError as exc:
        raise HandoffProofError("Binary-exact human attachment receipt missing") from exc


def verify_handoff(conn:sqlite3.Connection,spec:RUNTIME.RuntimeSpec,
                   email_id:str,content_hash:str,scheduled_time:str,
                   *,dispatch_ref=None)->dict:
    """Verify unchanged human approval AND prepared in-flight handoff.

    An approved flag, content hash, or queue row ALONE grants nothing.
    The caller cannot alter sender, destination, thread, attachment or time.
    """
    if not isinstance(scheduled_time,str) or len(scheduled_time)>50:
        raise HandoffProofError("Invalid handoff schedule")
    row=_approved(conn,spec,email_id,content_hash)
    if row.get("status")!="approved":
        raise HandoffProofError("Approval no longer pending formal handoff")
    _content_safety(conn,spec,row,
                    action="dispatch" if dispatch_ref is not None else "schedule",
                    ref=dispatch_ref)
    try:
        intents=conn.execute("""SELECT * FROM personal_email_handoff_intents
             WHERE email_id=? LIMIT 2""",(email_id,)).fetchall()
    except sqlite3.Error as exc:
        raise HandoffProofError("Durable handoff evidence missing") from exc
    if len(intents)!=1:
        raise HandoffProofError("Exactly one handoff intent required")
    intent=dict(intents[0])
    if (intent["state"]!="in_flight" or intent["remote_msgid"]
        or intent["sales_owner_user_id"]!=spec.owner_user_id
        or intent["mailbox_account_id"]!=spec.account_id
        or not hmac.compare_digest(intent["approved_content_hash"],content_hash)
        or scheduled_time!=row.get("send_at_beijing")
        or intent["send_at_beijing"]!=scheduled_time):
        raise HandoffProofError("Durable handoff not bound to approved source")
    return {"ok":True,"email_id":email_id,"account_id":spec.account_id,
            "owner_user_id":spec.owner_user_id,"runtime_slot":spec.slot,
            "approved_hash":content_hash,"send_at_beijing":scheduled_time,
            "state":"validated_offline","network_actions":0,
            "queue_written":False,"can_send":False}


def reconcile_receipt(conn:sqlite3.Connection,spec:RUNTIME.RuntimeSpec,
                      email_id:str,content_hash:str,receipt:dict)->dict:
    """Read-only evidence comparison; uncertainty is NEVER called delivered.

    A production receipt must later be signed by the specific worker. Here
    the only accepted evidence is a synthetic queued/uncertain receipt.
    """
    if not isinstance(receipt,dict) or set(receipt)!={
            "external_id","account_id","slot","request_hash",
            "send_at_beijing","state","smtp_message_id","sent_at"}:
        raise HandoffProofError("Unexpected receipt schema")
    row=_approved(conn,spec,email_id,content_hash)
    if (receipt["external_id"]!=email_id or
        receipt["account_id"]!=spec.account_id or
        receipt["slot"]!=spec.slot or
        receipt["request_hash"]!=content_hash or
        receipt["send_at_beijing"]!=row.get("send_at_beijing")):
        raise HandoffProofError("Receipt identity and version conflict")
    try:
        intent=conn.execute("""SELECT * FROM personal_email_handoff_intents
                WHERE email_id=?""",(email_id,)).fetchone()
    except sqlite3.Error as exc:
        raise HandoffProofError("Handoff ledger unavailable") from exc
    if not intent:
        raise HandoffProofError("Receipt has no original CRM handoff")
    h=dict(intent)
    if (h["mailbox_account_id"]!=spec.account_id
        or h["sales_owner_user_id"]!=spec.owner_user_id
        or h["approved_content_hash"]!=content_hash
        or h["send_at_beijing"]!=receipt["send_at_beijing"]):
        raise HandoffProofError("Receipt not linked to current CRM intent")
    # A successful SMTP result alone is not evidence of formal CRM delivery,
    # nor should an unknown result be retried automatically.
    state=receipt["state"]
    if state not in ("queued","cancelled","delivery_unknown"):
        raise HandoffProofError("Unrecognized offline receipt state")
    if receipt["smtp_message_id"] or receipt["sent_at"]:
        raise HandoffProofError("Offline receipt cannot assert actual delivery")
    matching={
        "queued":("accepted","in_flight","needs_reconcile"),
        "cancelled":("cancel_requested","cancelled"),
        "delivery_unknown":("delivery_unknown","needs_reconcile"),
    }
    if h["state"] not in matching[state]:
        raise HandoffProofError("Receipt and CRM handoff states diverged")
    action="manual_reconcile_no_retry" if state=="delivery_unknown" else (
        "cancelled_no_send" if state=="cancelled" else "pending_no_send")
    return {"ok":True,"email_id":email_id,"account_id":spec.account_id,
            "receipt_state":state,"next_action":action,
            "delivery_confirmed":False,"retry_allowed":False,
            "smtp_messages_sent":0,"can_send":False}


def verify_readonly(database:Path,spec:RUNTIME.RuntimeSpec,email_id:str,
                    content_hash:str,scheduled_time:str,*,dispatch_ref=None)->dict:
    try:
        with closing(SQLITE.read_only(Path(database).resolve(),timeout=5)) as conn:
            conn.row_factory=sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            return verify_handoff(conn,spec,email_id,content_hash,
                                  scheduled_time,dispatch_ref=dispatch_ref)
    except (sqlite3.Error,OSError) as exc:
        raise HandoffProofError("CRM evidence not readable") from exc
