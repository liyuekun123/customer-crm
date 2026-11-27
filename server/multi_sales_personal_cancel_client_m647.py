"""4180-side private cancellation client (not mounted as production action).

This adapter can ONLY act after a durable CRM cancel_requested intent exists.
It never writes the CRM database and cannot override the dedicated 4193's
final queue status. In current production the intent table is absent, so it
fails before any network access or email-service state change.
"""
from __future__ import annotations

import sqlite3

import httpx

import multi_sales_mailbox as MAIL
import multi_sales_personal_cancel_m647 as CANCEL


class PrivateCancelError(ValueError):
    pass


def request(conn:sqlite3.Connection,actor:str,email_id:str,*,transport=None,
            key:bytes|None=None):
    try:CANCEL.target(email_id)
    except CANCEL.CancelAuthError as exc:
        raise PrivateCancelError("Invalid immutable employee email ID") from exc
    try:
        row=conn.execute("""SELECT e.sales_owner_user_id,e.mailbox_account_id,
             e.status,e.approval_status,e.approved_content_hash,
             e.send_at_beijing,h.state,h.remote_msgid,
             h.approved_content_hash AS intent_hash,
             h.sales_owner_user_id AS intent_owner,
             h.mailbox_account_id AS intent_mailbox,
             h.send_at_beijing AS intent_time
             FROM email_outbox e
             JOIN personal_email_handoff_intents h ON h.email_id=e.id
             WHERE e.id=? AND e.sales_owner_user_id=?""",
             (email_id,actor)).fetchone()
    except sqlite3.Error as exc:
        raise PrivateCancelError("CRM cancellation intent not yet commissioned") from exc
    if not row:
        raise PrivateCancelError("No current personal cancellation intent")
    r=dict(row)
    if (r["state"]!="cancel_requested" or r["status"]!="scheduled"
        or r["approval_status"]!="approved" or
        r["intent_owner"]!=actor or r["intent_mailbox"]!=r["mailbox_account_id"]
        or r["intent_hash"]!=r["approved_content_hash"]
        or r["intent_time"]!=r["send_at_beijing"]):
        raise PrivateCancelError("Cancellation intent is stale or foreign")
    try:
        mailbox=MAIL.bound_mailbox(conn,actor,r["mailbox_account_id"],
                                   for_reconcile=True)
    except MAIL.MailboxIdentityError as exc:
        raise PrivateCancelError("Personal mailbox binding not authorized") from exc
    if (mailbox["address_normalized"]!=CANCEL.IRIS
        or mailbox.get("endpoint")!="http://127.0.0.1:4193"):
        raise PrivateCancelError("Cancellation cannot fall back to Alex mailbox")
    try:
        body=CANCEL.canonical(CANCEL.payload(email_id,r["approved_content_hash"],
                                             r["remote_msgid"]))
        headers=CANCEL.signed_headers(email_id,actor,body,key=key)
    except CANCEL.CancelAuthError as exc:
        raise PrivateCancelError("Cannot sign exact personal cancellation") from exc
    try:
        with httpx.Client(transport=transport,timeout=9,trust_env=False) as http:
            health=http.get("http://127.0.0.1:4193/health")
            info=health.json()
            if (health.status_code!=200 or info.get("ok") is not True
                or info.get("company_id")!="LANJING"
                or str(info.get("mailbox_id") or "").lower()!=CANCEL.IRIS
                or info.get("account_isolated") is not True):
                raise PrivateCancelError("4193 identity not independently confirmed")
            # Byte-for-byte body is MAC-bound. Content type does not affect
            # the MAC but prevents accidental JSON reserialization.
            response=http.post("http://127.0.0.1:4193"+CANCEL.target(email_id),
                               content=body,headers={**headers,
                                "Content-Type":"application/json"})
            result=response.json()
    except (httpx.HTTPError,ValueError) as exc:
        if isinstance(exc,PrivateCancelError):raise
        return {"ok":False,"status":"needs_reconcile",
                "safe_to_auto_retry":False,"requires_receipt_check":True}
    if (response.status_code!=200 or result.get("status")!="cancelled"
        or result.get("external_id")!=email_id or result.get("ok") is not True):
        return {"ok":False,"status":"needs_reconcile",
                "safe_to_auto_retry":False,"requires_receipt_check":True}
    # This is an acknowledgement, NOT authority to overwrite the CRM's
    # approval state. A separate read-only signed receipt + reconcile pass
    # must confirm remote cancelled and then revoke the CRM approval.
    return {"ok":True,"status":"cancel_acknowledged",
            "safe_to_auto_retry":False,"requires_receipt_check":True}
