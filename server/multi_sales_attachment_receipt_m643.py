"""Binary-exact personal email approval receipts (synthetic-only commissioning).

A filename/path is NOT sufficient to prove which COA/TDS bytes the operator
reviewed. This opt-in schema is only initialized in isolated fixture DBs;
never create or write it silently on a live customer database.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
from pathlib import Path

import email_outbox_service as EOS


class AttachmentReceiptError(ValueError):
    pass


# 4193 runs in the dedicated Email MCP Python environment, which intentionally
# does NOT install FastAPI. Do not import the CRM's upload-router module here.
# Mirror its narrow, employee-owned upload location and file-type checks.
ROOT=Path(__file__).resolve().parent/"data/lanjing_email_uploads/employees"
MAX_FILE_BYTES=20*1024*1024
ALLOWED_SUFFIXES=frozenset({".pdf",".doc",".docx",".xls",".xlsx",
    ".ppt",".pptx",".jpg",".jpeg",".png",".txt",".csv",".zip"})


SCHEMA="""CREATE TABLE IF NOT EXISTS personal_email_attachment_receipts(
 email_id TEXT PRIMARY KEY,
 mailbox_account_id TEXT NOT NULL,
 sales_owner_user_id TEXT NOT NULL,
 approved_by_user_id TEXT NOT NULL,
 approved_content_hash TEXT NOT NULL,
 approval_timestamp TEXT NOT NULL,
 manifest_json TEXT NOT NULL,
 manifest_hash TEXT NOT NULL
)"""

# Keep the original binary-exact approval evidence when an unsent draft is
# edited and explicitly approved again. Only the latest approval belongs in
# the dispatch-facing table; earlier proofs remain append-only here.
HISTORY_SCHEMA="""CREATE TABLE IF NOT EXISTS personal_email_attachment_receipt_history(
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 email_id TEXT NOT NULL,
 mailbox_account_id TEXT NOT NULL,
 sales_owner_user_id TEXT NOT NULL,
 approved_by_user_id TEXT NOT NULL,
 approved_content_hash TEXT NOT NULL,
 approval_timestamp TEXT NOT NULL,
 manifest_json TEXT NOT NULL,
 manifest_hash TEXT NOT NULL,
 archived_at TEXT NOT NULL,
 UNIQUE(email_id,approved_content_hash,approval_timestamp)
)"""


def archive_superseded_receipt(conn:sqlite3.Connection,row:dict,actor:str,*,repository=None):
    """Rotate an *unsent* older proof within the new approval transaction.

    The original row is copied exactly to an append-only audit table before
    removal. If the new approval or its file snapshot fails, SQLite rolls
    both operations back; the former receipt remains untouched.
    """
    old=(repository.receipt(row["id"]) if repository else conn.execute("""SELECT * FROM personal_email_attachment_receipts
        WHERE email_id=?""",(row["id"],)).fetchone())
    if old is None:return False
    previous=dict(old)
    if (row.get("status")!="approved" or row.get("approval_status")!="approved"
        or row.get("approved_by_user_id")!=actor
        or row.get("sales_owner_user_id")!=actor
        or not row.get("approved_at") or row.get("review_held_at")
        or row.get("scheduled_at") or row.get("sent_at")
        or row.get("email_mcp_msgid") or row.get("smtp_message_id")
        or row.get("crm_event_id")
        or previous["mailbox_account_id"]!=row.get("mailbox_account_id")
        or previous["sales_owner_user_id"]!=actor
        or previous["approved_by_user_id"]!=actor):
        raise AttachmentReceiptError("Cannot supersede dispatched or foreign approval evidence")
    from datetime import datetime,timezone
    if repository is None:conn.execute(HISTORY_SCHEMA)
    values=tuple(previous[k] for k in (
        "email_id","mailbox_account_id","sales_owner_user_id",
        "approved_by_user_id","approved_content_hash","approval_timestamp",
        "manifest_json","manifest_hash"))
    if repository:
        repository.archive_receipt(values,datetime.now(timezone.utc).isoformat())
        frozen=repository.archived_receipt(previous["email_id"],previous["approved_content_hash"],previous["approval_timestamp"])
    else:
        conn.execute("""INSERT INTO personal_email_attachment_receipt_history(
          email_id,mailbox_account_id,sales_owner_user_id,approved_by_user_id,
          approved_content_hash,approval_timestamp,manifest_json,manifest_hash,
          archived_at) VALUES(?,?,?,?,?,?,?,?,?)
          ON CONFLICT(email_id,approved_content_hash,approval_timestamp) DO NOTHING""",
          (*values,datetime.now(timezone.utc).isoformat()))
        frozen=conn.execute("""SELECT mailbox_account_id,sales_owner_user_id,
           approved_by_user_id,manifest_json,manifest_hash
           FROM personal_email_attachment_receipt_history
           WHERE email_id=? AND approved_content_hash=? AND approval_timestamp=?""",
           (previous["email_id"],previous["approved_content_hash"],
            previous["approval_timestamp"])).fetchone()
    if (frozen is None or tuple(frozen)!=(
        previous["mailbox_account_id"],previous["sales_owner_user_id"],
        previous["approved_by_user_id"],previous["manifest_json"],
        previous["manifest_hash"])):
        raise AttachmentReceiptError("Historical attachment proof conflicts with frozen audit")
    removed=(repository.remove_receipt(row["id"]) if repository else conn.execute(
        "DELETE FROM personal_email_attachment_receipts WHERE email_id=?",(row["id"],)).rowcount)
    if removed!=1:
        raise AttachmentReceiptError("Previous approval proof changed concurrently")
    return True


def install_for_synthetic_test(conn:sqlite3.Connection):
    """Explicit fixture setup, NOT a production database migration."""
    conn.execute(SCHEMA)


def _attachments(row):
    try:items=json.loads(row.get("attachments_json") or "[]")
    except (ValueError,TypeError) as exc:
        raise AttachmentReceiptError("Invalid attachment JSON") from exc
    if not isinstance(items,list) or any(not isinstance(s,str) for s in items):
        raise AttachmentReceiptError("Attachment list is invalid")
    if len(items)>10 or len(set(items))!=len(items):
        raise AttachmentReceiptError("Invalid or duplicate attachment paths")
    return items


def _file_details(owner:str,raw:str):
    try:
        if (not re.fullmatch(r"[A-Za-z0-9_-]{1,90}",str(owner or "")) or
            not isinstance(raw,str) or not raw or len(raw)>1024):
            raise AttachmentReceiptError("Invalid employee or upload path")
        original=Path(raw)
        if not original.is_absolute() or original.is_symlink():
            raise AttachmentReceiptError("Only direct private uploads are approved")
        root=(ROOT/owner).resolve()
        path=original.resolve()
        if (not path.is_relative_to(root) or
                len(path.relative_to(root).parts)!=2 or
                len(path.name)>140 or
                path.name in (".","..") or
                re.search(r"[\x00-\x1f\x7f]",path.name) or
                path.suffix.lower() not in ALLOWED_SUFFIXES):
            raise AttachmentReceiptError("Attachment is outside the personal file area")
        # No-follow prevents a symlink swap between validating and opening.
        fd=os.open(path,os.O_RDONLY | getattr(os,"O_NOFOLLOW",0))
        try:
            info=os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or not 0<info.st_size<=MAX_FILE_BYTES:
                raise AttachmentReceiptError("Attachment is not a regular file")
            digest=hashlib.sha256()
            total=0
            with os.fdopen(fd,"rb",closefd=False) as stream:
                for part in iter(lambda:stream.read(65536),b""):
                    total+=len(part)
                    if total>MAX_FILE_BYTES:
                        raise AttachmentReceiptError("Attachment oversized")
                    if total==len(part):
                        head=part[:16]
                    digest.update(part)
            if total!=info.st_size or total<=0:
                raise AttachmentReceiptError("Attachment changed while reading")
            suffix=path.suffix.lower()
            magic={".pdf":(b"%PDF-",),".png":(b"\x89PNG\r\n\x1a\n",),
                   ".jpg":(b"\xff\xd8\xff",),".jpeg":(b"\xff\xd8\xff",),
                   ".doc":(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",),
                   ".xls":(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",),
                   ".ppt":(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",),
                   ".docx":(b"PK\x03\x04",b"PK\x05\x06"),
                   ".xlsx":(b"PK\x03\x04",b"PK\x05\x06"),
                   ".pptx":(b"PK\x03\x04",b"PK\x05\x06"),
                   ".zip":(b"PK\x03\x04",b"PK\x05\x06")}
            if suffix in magic and not head.startswith(magic[suffix]):
                raise AttachmentReceiptError("Attachment extension/magic mismatch")
        finally:os.close(fd)
    except (OSError,ValueError) as exc:
        raise AttachmentReceiptError("Attachment is unavailable or not privately authorized") from exc
    return {"path":str(path),"name":path.name,"size":total,
            "sha256":digest.hexdigest()}


def _manifest(row):
    owner=row.get("sales_owner_user_id")
    if not owner:raise AttachmentReceiptError("Missing immutable sales owner")
    return [_file_details(owner,item) for item in _attachments(row)]


def _canonical(items):
    raw=json.dumps(items,sort_keys=True,ensure_ascii=False,separators=(",",":"))
    return raw,hashlib.sha256(raw.encode("utf-8")).hexdigest()


def freeze_after_human_approval(conn:sqlite3.Connection,row:dict,actor:str,*,repository=None):
    """Must be called INSIDE the same future transactional approval write.

    Not currently exposed as a production route: no personal mail approvals
    are authorized until outbox/queue workers are commissioned together.
    """
    if (actor!=row.get("sales_owner_user_id") or
            actor!=row.get("approved_by_user_id") or
            row.get("approval_status")!="approved" or
            row.get("status")!="approved" or
            not row.get("approved_at") or row.get("review_held_at") or
            row.get("sent_at") or row.get("smtp_message_id")):
        raise AttachmentReceiptError("Current personal approval is not immutable")
    digest=EOS.compute_content_hash(row)
    if row.get("content_hash")!=digest or row.get("approved_content_hash")!=digest:
        raise AttachmentReceiptError("Reviewed email version is stale")
    items=_manifest(row)
    if not items:raise AttachmentReceiptError("Attachment receipt requires files")
    data,version=_canonical(items)
    try:
        if repository:
            inserted=repository.insert_receipt((row["id"],row["mailbox_account_id"],actor,actor,digest,row["approved_at"],data,version))
        else:
            inserted=conn.execute("""INSERT INTO personal_email_attachment_receipts
           (email_id,mailbox_account_id,sales_owner_user_id,approved_by_user_id,
             approved_content_hash,approval_timestamp,manifest_json,manifest_hash)
             VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(email_id) DO NOTHING""",
            (row["id"],row["mailbox_account_id"],actor,actor,digest,
             row["approved_at"],data,version))
        # Retain immutable evidence of the first binary the operator approved.
        # A later approval of the same mail ID must never rewrite that proof.
        # Re-approval of edited content needs a NEW outbox ID and fresh human
        # review, not a transparent overwrite of the original approved bytes.
        if inserted.rowcount!=1:
            existing=(repository.receipt(row["id"]) if repository else conn.execute("""SELECT * FROM personal_email_attachment_receipts
                          WHERE email_id=?""",(row["id"],)).fetchone())
            if (not existing or existing["mailbox_account_id"]!=row["mailbox_account_id"]
                    or existing["sales_owner_user_id"]!=actor
                    or existing["approved_by_user_id"]!=actor
                    or existing["approved_content_hash"]!=digest
                    or existing["approval_timestamp"]!=row["approved_at"]
                    or existing["manifest_json"]!=data
                    or existing["manifest_hash"]!=version):
                raise AttachmentReceiptError("Immutable approval receipt cannot be overwritten")
    except sqlite3.Error as exc:
        raise AttachmentReceiptError("Personal attachment receipt schema unavailable") from exc
    return {"email_id":row["id"],"manifest_sha256":version,
            "attachment_count":len(items),"content_hash":digest}


def verify_at_dispatch(conn:sqlite3.Connection,row:dict,*,repository=None):
    """Re-read the *actual file bytes* on every queue/SMTP attempt."""
    items=_attachments(row)
    if not items:return True
    try:
        result=(repository.receipt(row["id"]) if repository else conn.execute("""SELECT * FROM personal_email_attachment_receipts
                       WHERE email_id=?""",(row["id"],)).fetchone())
    except sqlite3.Error as exc:
        raise AttachmentReceiptError("Attachment approval receipt schema is unavailable") from exc
    if not result:raise AttachmentReceiptError("No personally approved attachment snapshot")
    receipt=dict(result)
    if (receipt["sales_owner_user_id"]!=row.get("sales_owner_user_id") or
            receipt["approved_by_user_id"]!=row.get("approved_by_user_id") or
            receipt["mailbox_account_id"]!=row.get("mailbox_account_id") or
            receipt["approval_timestamp"]!=row.get("approved_at") or
            receipt["approved_content_hash"]!=row.get("approved_content_hash") or
            receipt["approved_content_hash"]!=EOS.compute_content_hash(row)):
        raise AttachmentReceiptError("Attachment approval identity/version revoked")
    actual=_manifest(row)
    canonical,version=_canonical(actual)
    if receipt["manifest_hash"]!=version or receipt["manifest_json"]!=canonical:
        raise AttachmentReceiptError("Approved attachment binary was replaced or altered")
    return True
