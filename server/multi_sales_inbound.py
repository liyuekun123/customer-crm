"""M6-03 per-mailbox IMAP reading and durable inbox cursor foundation.

Read-only fetch and transaction-bound cursor receipts.  This module does NOT
ingest real customer messages or trigger CRM followups.  It deliberately keeps
legacy Alex global cursors separate, and requires the caller to verify/apply
each inbound item before calling mark_processed in that same transaction.
"""
from __future__ import annotations

import sqlite3
import os
from pathlib import Path

import multi_sales_mailbox as MAIL
import multi_sales_imap_attestation_m710 as IMAP_ATTEST


class InboundIdentityError(RuntimeError):
    pass


def scope(account_id: str, stream: str, folder: str) -> tuple[str, str, str]:
    if stream not in {"replies", "bounces"}:
        raise InboundIdentityError("Unknown account IMAP stream")
    if not account_id or not folder or len(folder) > 255 or any(c in folder for c in "\r\n\x00"):
        raise InboundIdentityError("Invalid mailbox cursor identity")
    return (account_id, stream, folder)


def current_cursor(conn: sqlite3.Connection, account_id: str,
                   stream: str, folder: str) -> dict:
    key = scope(account_id, stream, folder)
    row = conn.execute(
        """SELECT * FROM email_account_sync_cursors
           WHERE account_id=? AND stream=? AND folder=?""",
        key,
    ).fetchone()
    return dict(row) if row else {"account_id":account_id, "stream":stream,
                                  "folder":folder,"uidvalidity":None,"last_uid":0}


def read_batch(conn: sqlite3.Connection, *, owner_user_id: str,
               account_id: str, stream: str, folder: str = "INBOX",
               limit: int = 25, transport=None) -> dict:
    """Read one account only, never advance any mailbox's durable cursor."""
    scope(account_id, stream, folder)
    account = MAIL.bound_mailbox(conn, owner_user_id, account_id)
    if account["verification_status"] != "verified" or account["transport_status"] != "ready":
        raise InboundIdentityError("Email account identity or IMAP bridge is not ready")
    t = transport or MAIL.EmailAccountTransport()
    cursor = current_cursor(conn, account_id, stream, folder)
    previous = str(cursor.get("uidvalidity") or "")
    last_uid = int(cursor.get("last_uid") or 0)
    if not previous:
        bootstrap = t.request(conn,owner_user_id,account_id,"POST",
                              "/imap/bootstrap",{"folder":folder,"lookback":20})
        generation = str(bootstrap.get("uidvalidity") or "")
        last_uid = int(bootstrap.get("after_uid") or 0)
        if not generation:
            raise InboundIdentityError("IMAP bootstrap has no UIDVALIDITY")
    else:
        generation = previous
        bootstrap = None
    path = "/imap/replies" if stream == "replies" else "/imap/bounces"
    request_nonce=IMAP_ATTEST.nonce()
    response = t.request(conn,owner_user_id,account_id,"POST",path,{
        "folder":folder,"after_uid":last_uid,"limit":max(1,min(int(limit),100)),
        "receipt_nonce":request_nonce,
    })
    # Never trust an attestation just because it is present in JSON. The
    # signature must verify against a *locally pinned* account-specific key,
    # the current request's fresh nonce and the exact scan bytes. No provider
    # or database write occurs during verification.
    pin_file=os.environ.get("LANJING_IMAP_TRUSTED_KEYS_FILE") or str(
        Path(__file__).resolve().parents[1]/
        "runtime/imap_attestation_public_keys.json")
    try:
        pinned=IMAP_ATTEST.load_pin(pin_file,account_id)
        if response.get("attestation") is not None:
            if not pinned:
                raise IMAP_ATTEST.AttestationError(
                    "IMAP 服务提供了未在 CRM 固定信任的签名")
            attested=IMAP_ATTEST.verify_scan(
                response,public_b64=pinned,
                expected_account_id=account_id,
                expected_mailbox_id=account["address_normalized"],
                endpoint=path,request_nonce=request_nonce,folder=folder,
                after_uid=last_uid)
        else:
            attested={"verified":False,"version":"legacy_unsigned"}
            if pinned and (
                os.environ.get("LANJING_IMAP_ATTESTATION_REQUIRE_SIGNED")=="1"
                or IMAP_ATTEST.signing_required(pin_file,account_id)):
                raise IMAP_ATTEST.AttestationError(
                    "已配置验签强制模式，但 IMAP 服务没有签发证明")
    except (IMAP_ATTEST.AttestationError,ValueError,TypeError) as exc:
        raise InboundIdentityError(
            "原始邮件服务签名或请求防重放核验失败") from exc
    actual_generation = str(response.get("uidvalidity") or "")
    if not actual_generation or actual_generation != generation:
        # Do not silently rebase; two mailbox generations must never share a cursor.
        raise InboundIdentityError("IMAP UIDVALIDITY mismatch: explicit rebase required")
    records = response.get("records") or []
    if not isinstance(records,list):
        raise InboundIdentityError("IMAP records payload not a list")
    prior = last_uid
    for record in records:
        try:
            uid = int(record["uid"])
        except (KeyError,TypeError,ValueError) as exc:
            raise InboundIdentityError("IMAP item lacks valid UID") from exc
        if uid <= prior or str(record["uid"]).strip() != str(uid):
            raise InboundIdentityError("IMAP UIDs not strictly ordered beyond cursor")
        prior = uid
    return {
        "account_id":account_id,"stream":stream,"folder":folder,
        "uidvalidity":generation,"after_uid":last_uid,
        "bootstrap":bool(bootstrap),"records":records,
        "attestation_verified":bool(attested["verified"]),
        "attestation_version":attested["version"],
        "attestation_key_id":attested.get("key_id") if attested["verified"] else None,
        "attestation_issued_at":attested.get("issued_at") if attested["verified"] else None,
        "attestation_scan_sha256":(
            response["attestation"]["scan_sha256"] if attested["verified"]
            else None),
        "processed":False,"cursor_unchanged":True,
    }


def mark_processed(conn: sqlite3.Connection, *, account_id: str,
                   stream: str, folder: str, uidvalidity: str,
                   uid: int, event_id: str | None = None) -> bool:
    """Called AFTER an item is verified/applied, in SAME caller transaction.

    Business ingestion isn't performed here. This cannot be used as a
    replacement for existing reply/bounce handlers or as a mere scan receipt.
    """
    key = scope(account_id,stream,folder)
    generation = str(uidvalidity or "").strip()
    if not generation or len(generation) > 128:
        raise InboundIdentityError("UIDVALIDITY required")
    if int(uid) <= 0:
        raise InboundIdentityError("UID must be positive")
    existing = conn.execute(
        """SELECT uidvalidity,last_uid FROM email_account_sync_cursors
           WHERE account_id=? AND stream=? AND folder=?""",
        key,
    ).fetchone()
    if existing and existing[0] and existing[0] != generation:
        raise InboundIdentityError("Cannot mix UIDVALIDITY generations")
    previous = int(existing[1]) if existing else 0
    if int(uid) < previous:
        raise InboundIdentityError("Cannot rewind mailbox cursor")
    cur = conn.execute(
        """INSERT INTO email_account_message_receipts(
           account_id,stream,folder,uidvalidity,uid,event_id)
           VALUES(?,?,?,?,?,?)
           ON CONFLICT(account_id,stream,folder,uidvalidity,uid) DO NOTHING""",
        (*key,generation,int(uid),event_id),
    )
    from db import now_str
    import database_access as DB_ACCESS
    conn.execute(
        DB_ACCESS.sql_for(
            conn,
            sqlite="""INSERT INTO email_account_sync_cursors(
           account_id,stream,folder,uidvalidity,last_uid,last_sync_at,updated_at)
           VALUES(?,?,?,?,?,?,?)
           ON CONFLICT(account_id,stream,folder) DO UPDATE SET
             uidvalidity=excluded.uidvalidity,
             last_uid=MAX(email_account_sync_cursors.last_uid,excluded.last_uid),
             last_sync_at=excluded.last_sync_at,updated_at=excluded.updated_at""",
            pg="""INSERT INTO email_account_sync_cursors(
           account_id,stream,folder,uidvalidity,last_uid,last_sync_at,updated_at)
           VALUES(?,?,?,?,?,?,?)
           ON CONFLICT(account_id,stream,folder) DO UPDATE SET
             uidvalidity=excluded.uidvalidity,
             last_uid=GREATEST(email_account_sync_cursors.last_uid,excluded.last_uid),
             last_sync_at=excluded.last_sync_at,updated_at=excluded.updated_at""",
        ),
        (*key,generation,int(uid),now_str(),now_str()),
    )
    return bool(cur.rowcount)
