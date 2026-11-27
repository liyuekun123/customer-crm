"""4180 signed, owner-scoped READ-ONLY Iris 4193 receipt lookup.

The real authenticated employee is provided by the *verified* original 4180
ASGI route, not from a browser query or caller-supplied staff header.
"""
from __future__ import annotations

import sqlite3

import httpx

import multi_sales_mailbox as MAIL
import multi_sales_personal_job_receipt_m646 as RECEIPT


class PrivateJobReadError(ValueError):
    pass


def read(conn:sqlite3.Connection,actor:str,email_id:str,*,transport=None,
         key:bytes|None=None):
    try:RECEIPT.target(email_id)
    except RECEIPT.ReceiptAuthError as exc:
        raise PrivateJobReadError("Invalid personal CRM email ID") from exc
    row=conn.execute("""SELECT sales_owner_user_id,mailbox_account_id
            FROM email_outbox WHERE id=? AND sales_owner_user_id=?""",
            (email_id,actor)).fetchone()
    if not row:raise PrivateJobReadError("Personal outbox record not found")
    try:mailbox=MAIL.bound_mailbox(conn,actor,row["mailbox_account_id"],for_reconcile=True)
    except MAIL.MailboxIdentityError as exc:
        raise PrivateJobReadError("No authorized personal mailbox binding") from exc
    if mailbox["address_normalized"]!=RECEIPT.IRIS or mailbox.get("endpoint")!="http://127.0.0.1:4193":
        raise PrivateJobReadError("This email is not bound to the verified Iris transport")
    path=RECEIPT.target(email_id)
    try:headers=RECEIPT.signed_headers(email_id,actor,key=key)
    except RECEIPT.ReceiptAuthError as exc:
        raise PrivateJobReadError("Private job receipt signing unavailable") from exc
    try:
        with httpx.Client(timeout=6,transport=transport,trust_env=False) as http:
            health=http.get("http://127.0.0.1:4193/health")
            ident=health.json()
            if (health.status_code!=200 or ident.get("ok") is not True
                or ident.get("company_id")!="LANJING"
                or str(ident.get("mailbox_id") or "").lower()!=RECEIPT.IRIS
                or ident.get("account_isolated") is not True):
                raise PrivateJobReadError("Independent mailbox health identity mismatch")
            result=http.get("http://127.0.0.1:4193"+path,headers=headers)
            data=result.json()
    except (httpx.HTTPError,ValueError) as exc:
        if isinstance(exc,PrivateJobReadError):raise
        raise PrivateJobReadError("Independent mailbox receipt is temporarily unavailable") from exc
    if result.status_code==404 and data.get("status")=="not_found":
        return {"ok":True,"found":False,"status":"not_found",
                "email_id":email_id,"safe_to_auto_retry":False}
    if result.status_code!=200 or data.get("ok") is not True:
        raise PrivateJobReadError("Independent mailbox receipt rejected")
    if data.get("external_id")!=email_id:
        raise PrivateJobReadError("Mismatched immutable CRM email ID")
    # A mailbox result is *evidence*, not an authorization to dispatch.
    return {"ok":True,"found":True,"email_id":email_id,
            "safe_to_auto_retry":False,"job":RECEIPT.clean_receipt(data)}
