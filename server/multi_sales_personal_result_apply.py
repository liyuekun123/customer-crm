"""Personal-mail CRM result application; disabled by default.

Only authenticated account-bound receipts may reach the existing CRM business
result projector. Never reinterpret an unknown delivery as a failed send.
"""
from __future__ import annotations
import os,sqlite3
from typing import Callable
import email_result_service as RESULTS
import multi_sales_personal_result_gate as GATE

class PersonalApplyError(ValueError):pass

def enabled():
    return os.environ.get("CRM_PERSONAL_RESULT_WRITE_ENABLED","0")=="1"

def apply(conn:sqlite3.Connection,email_id:str,receipt:dict,*,owner_user_id:str,
          mailbox_account_id:str,require_enabled:bool=True,
          sent_verifier:Callable|None=None):
    if require_enabled and not enabled():
        raise PersonalApplyError("Personal result write-back is disabled")
    if not owner_user_id or not mailbox_account_id:
        raise PersonalApplyError("Missing personal mailbox principal")
    raw=conn.execute("""SELECT * FROM email_outbox WHERE id=?
       AND sales_owner_user_id=? AND mailbox_account_id=?""",
       (email_id,owner_user_id,mailbox_account_id)).fetchone()
    if not raw:raise PersonalApplyError("Mailbox ownership mismatch")
    row=dict(raw)
    try:job=GATE.verified_personal_result(row,receipt)
    except GATE.PersonalResultError as exc:
        raise PersonalApplyError(str(exc)) from exc
    status=job["status"]
    if status in ("failed","cancelled","delivery_unconfirmed"):
        # A remote failed/cancelled state without independently proving that
        # SMTP never accepted the message must never cause a retry.
        return {"changed":False,"status":row["status"],
                "requires_manual_reconciliation":True,"safe_to_auto_retry":False}
    if status not in ("sent","sent_archive_failed"):
        return {"changed":False,"status":row["status"],
                "pending":True,"safe_to_auto_retry":False}
    if row["status"] in ("cancelled","failed","delivery_unconfirmed"):
        return {"changed":False,"status":row["status"],
                "conflict":status,"requires_manual_reconciliation":True,
                "safe_to_auto_retry":False}
    # Remote archive_status is a claim, NOT independent Sent evidence.
    # A verified SMTP acceptance without a Sent match must never become
    # a CRM "sent + archived" record. Preserve uncertainty and prevent resend.
    if status=="sent":
        if sent_verifier is None:
            return {"changed":False,"status":row["status"],
                    "sent_verification":"unavailable",
                    "requires_manual_reconciliation":True,
                    "safe_to_auto_retry":False}
        try:
            proof=sent_verifier(conn,row,job)
        except Exception:
            proof=None
        if (not isinstance(proof,dict) or proof.get("matches")!=1
            or proof.get("folder")!="Sent"
            or proof.get("message_id")!=job.get("smtp_message_id")
            or not str(proof.get("uid") or "").isdigit()
            or proof.get("mailbox_account_id")!=mailbox_account_id):
            return {"changed":False,"status":row["status"],
                    "sent_verification":"rejected",
                    "requires_manual_reconciliation":True,
                    "safe_to_auto_retry":False}
    # Explicit savepoint means caller can use its own outer transaction.
    conn.execute("SAVEPOINT personal_result_apply")
    try:
        applied=RESULTS.apply_email_result(conn,email_id,job)
        conn.execute("RELEASE SAVEPOINT personal_result_apply")
    except Exception:
        conn.execute("ROLLBACK TO SAVEPOINT personal_result_apply")
        conn.execute("RELEASE SAVEPOINT personal_result_apply")
        raise
    return {**applied,"safe_to_auto_retry":False,
            "personal_mailbox_account_id":mailbox_account_id}
