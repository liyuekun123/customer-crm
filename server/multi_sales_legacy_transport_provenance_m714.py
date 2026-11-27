"""M714: prove a historical untagged CRM send using its physical SMTP queue.

This is an intentionally narrow, read-only compatibility bridge. A signed
IMAP receipt proves the *receiving* physical service, not who originally
sent a years-old CRM email. We only recover a legacy outbound account when
the durable local SMTP queue independently agrees on the immutable job ID,
SMTP Message-ID, queue ID, request hash and exact original recipients.

Never backfill the original CRM record, infer an unknown sales owner, or
convert SMTP transport proof into proof of a customer/company relationship.
Only routes explicitly registered below can supply this legacy proof.
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from pathlib import Path
import multi_sales_imap_attestation_m710 as ATTEST

_CRM_ROOT=Path(__file__).resolve().parents[1]
_PHYSICAL_QUEUE=(_CRM_ROOT.parent/"luoke-email-mcp"/"lanjing_outbox.db")
_ROUTES={
    "http://127.0.0.1:4192":("alex@lanjingchemical.com",_PHYSICAL_QUEUE),
}
_RETIRED_LEGACY_TRANSPORT="http://127.0.0.1:4192"
_CURRENT_TRANSPORT="http://127.0.0.1:4193"


def _mid(value):
    return str(value or "").strip().strip("<>").lower()


def _text(value):
    return str(value or "").strip()


def enabled():
    # An explicit staged compatibility policy. Ordinary legacy and Iris
    # flows never consult the physical SMTP queue in their own account.
    return os.environ.get("CRM_LEGACY_OUTBOUND_QUEUE_PROVENANCE_ENABLED")=="1"


def proves_original(conn:sqlite3.Connection,*,account_id:str,
                    owner_user_id:str,outbox:dict)->bool:
    if not enabled():
        return False
    if (outbox.get("mailbox_account_id") is not None
        or outbox.get("sales_owner_user_id") != owner_user_id
        or outbox.get("status") != "sent"
        or not _text(outbox.get("id"))
        or not _text(outbox.get("email_mcp_msgid"))
        or not _mid(outbox.get("smtp_message_id"))
        or not _text(outbox.get("content_hash"))
        or not _text(outbox.get("to_addr"))):
        return False
    identity=conn.execute(
        """SELECT c.address_normalized,p.transport_key,c.verification_status,
                  p.status FROM channel_accounts c
           JOIN mailbox_transport_profiles p ON p.mailbox_account_id=c.id
           JOIN user_channel_bindings b ON b.account_id=c.id
           JOIN crm_users u ON u.id=b.user_id
           WHERE c.id=? AND c.company_id='LANJING' AND c.channel='email'
             AND b.user_id=? AND b.active=1 AND b.permission='owner'
             AND u.status='active' AND u.role IN ('admin','sales')""",
        (account_id,owner_user_id),
    ).fetchall()
    if len(identity)!=1:
        return False
    address,route,verified,ready=identity[0]
    current_route=_text(route)
    # A transport profile describes where NEW mail is sent, not where an
    # immutable historical SMTP job was sent. After the verified 4192->4193
    # retirement, the old read-only physical queue still proves Alex's
    # pre-cutover jobs. Never treat the new transport's queue as legacy proof
    # and never allow this exception before explicit retirement.
    if (current_route==_CURRENT_TRANSPORT
            and os.environ.get("CRM_4192_RETIRED")=="1"):
        physical=_ROUTES.get(_RETIRED_LEGACY_TRANSPORT)
    else:
        physical=_ROUTES.get(current_route)
    if (not physical or _text(address).lower()!=physical[0]
            or verified!="verified" or ready!="ready"):
        return False
    # Another active account owner or another CRM job claiming this SMTP ID
    # is not safely attributable, even if the queue row is legitimate.
    owners=conn.execute(
        """SELECT count(*) FROM user_channel_bindings b
           JOIN crm_users u ON u.id=b.user_id
           WHERE b.account_id=? AND b.permission='owner' AND b.active=1
             AND u.status='active'""",(account_id,),
    ).fetchone()[0]
    if owners!=1:
        return False
    # A physical SMTP queue record is only eligible inside a mandatory
    # signed-IMAP receiving lane. The new inbox processor verifies each
    # actual signed scan before invoking this resolver.
    trusted=os.environ.get("LANJING_IMAP_TRUSTED_KEYS_FILE") or str(
        _CRM_ROOT/"runtime/imap_attestation_public_keys.json")
    try:
        if (not ATTEST.load_pin(trusted,account_id)
                or not ATTEST.signing_required(trusted,account_id)):
            return False
    except (OSError,ValueError,TypeError):
        return False
    # Uniqueness is ultimately checked on the entire CRM sent-message set
    # by the calling _original matcher; check the physical queue as well.
    file=physical[1]
    try:
        if not file.is_file() or file.is_symlink():
            return False
        uri=file.resolve().as_uri()+"?mode=ro"
        with closing(sqlite3.connect(uri,uri=True,timeout=4)) as queue:
            queue.execute("PRAGMA query_only=ON")
            jobs=[dict(zip(("external_id","msgid","status",
                            "smtp_message_id","request_hash","to_addr","cc"),r))
                  for r in queue.execute(
                    """SELECT external_id,msgid,status,smtp_message_id,
                              request_hash,to_addr,cc FROM outbox
                       WHERE external_id=?""",(outbox["id"],))]
            if len(jobs)!=1:
                return False
            job=jobs[0]
            if (job["status"]!="sent"
                or _mid(job["smtp_message_id"])!=_mid(outbox["smtp_message_id"])
                or _text(job["msgid"])!=_text(outbox["email_mcp_msgid"])
                or _text(job["request_hash"])!=_text(outbox["content_hash"])
                or _text(job["to_addr"])!=_text(outbox["to_addr"])
                or _text(job["cc"])!=_text(outbox.get("cc"))):
                return False
            # SMTP Message-ID must identify exactly this one queue job.
            queue_mids=queue.execute(
                """SELECT external_id,smtp_message_id FROM outbox
                   WHERE smtp_message_id IS NOT NULL""").fetchall()
            if sum(_mid(mid)==_mid(job["smtp_message_id"])
                   for _,mid in queue_mids)!=1:
                return False
    except (OSError,sqlite3.Error,ValueError,TypeError):
        return False
    return True
