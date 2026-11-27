"""Generic staff-mail approval evidence preflight; never dispatches mail.

Read CURRENT synthetic/production-shaped CRM row in query-only mode, compare
the frozen human-approved content and authenticated mailbox identity. It is
not a send authorization: handoff receipt, contact policy, attachment proof,
recipient timezone and physical MIME verification remain separate gates.
"""
from __future__ import annotations

import hmac
import re
import sqlite3
from pathlib import Path

import email_outbox_service as EOS
import multi_sales_mailbox as MAIL
import multi_sales_mail_hub_runtime_m659 as RUNTIME

FICT_ID=re.compile(r"EML-FICT-[A-Za-z0-9_-]{1,70}\Z")


class PreflightError(ValueError):
    pass


def inspect(conn:sqlite3.Connection,spec:RUNTIME.RuntimeSpec,email_id:str,
            expected_hash:str)->dict:
    if (not isinstance(email_id,str) or not FICT_ID.fullmatch(email_id)
        or not isinstance(expected_hash,str)
        or not re.fullmatch(r"[a-f0-9]{64}",expected_hash)):
        raise PreflightError("Only fictional immutable approval reference allowed")
    rows=conn.execute("SELECT * FROM email_outbox WHERE id=?",
                      (email_id,)).fetchall()
    if len(rows)!=1:
        raise PreflightError("No unique human-approved CRM email")
    row=dict(rows[0])
    if (row.get("sales_owner_user_id")!=spec.owner_user_id
        or row.get("mailbox_account_id")!=spec.account_id
        or row.get("approval_status")!="approved"
        or row.get("status") not in ("approved","scheduled")
        or not row.get("approved_at")
        or row.get("approved_by_user_id")!=spec.owner_user_id
        or row.get("review_held_at")
        or row.get("sent_at") or row.get("smtp_message_id")
        or row.get("email_mcp_msgid")):
        raise PreflightError("Approval revoked, owner mismatched or already dispatched")
    digest=EOS.compute_content_hash(row)
    for value in (row.get("content_hash"),
                  row.get("approved_content_hash"),expected_hash):
        if not isinstance(value,str) or not hmac.compare_digest(value,digest):
            raise PreflightError("Frozen content no longer matches approval")
    try:
        account=MAIL.validate_outbox_account(conn,row)
    except (MAIL.MailboxIdentityError,sqlite3.Error) as exc:
        raise PreflightError("Sender, signature or owned customer proof invalid") from exc
    if (account["id"]!=spec.account_id
        or account["address_normalized"]!=spec.sender
        or account.get("endpoint")!="http://127.0.0.1:4193"):
        raise PreflightError("Approved sender cannot route to 4193")
    return {"ok":True,"email_id":email_id,"account_id":spec.account_id,
            "approval_hash_verified":True,"sender_identity_verified":True,
            "signature_snapshot_verified":True,
            "approval_only":True,"can_send":False,
            "real_network_used":False}


def inspect_readonly(database:Path,spec:RUNTIME.RuntimeSpec,
                     email_id:str,expected_hash:str)->dict:
    try:
        with sqlite3.connect(Path(database).resolve().as_uri()+"?mode=ro",
                             uri=True,timeout=5) as conn:
            conn.row_factory=sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            return inspect(conn,spec,email_id,expected_hash)
    except (OSError,sqlite3.Error) as exc:
        raise PreflightError("Approval ledger unavailable") from exc
