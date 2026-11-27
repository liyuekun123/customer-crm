"""One-account durable SQLite mail queue, version 2.

Independent storage and atomic one-use SMTP claims. No SMTP/Keychain or network
imports and no production schema migration. Existing m673 disabled queues are
intentionally incompatible and cannot be "enabled" in place.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sqlite_connection_policy as SQLITE
import stat
from contextlib import closing
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import multi_sales_employee_transport_protocol as CONTROL
import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as RUNTIME

VERSION=2
STATES=frozenset(("scheduled","sending","sent","cancelled","delivery_unknown"))
NO_RETRY_STATES=frozenset(("sending","sent","cancelled","delivery_unknown"))
SCHEMA="""CREATE TABLE m673_queue_identity(
  slot TEXT PRIMARY KEY,
  account_id TEXT NOT NULL,
  owner_user_id TEXT NOT NULL,
  sender TEXT NOT NULL,
  dispatch_enabled INTEGER NOT NULL CHECK(dispatch_enabled=1),
  schema_version INTEGER NOT NULL CHECK(schema_version=2));
CREATE TABLE outbox (
  external_id TEXT PRIMARY KEY,
  account_slot TEXT NOT NULL,
  mailbox_account_id TEXT NOT NULL,
  owner_user_id TEXT NOT NULL,
  sender TEXT NOT NULL,
  request_hash TEXT NOT NULL,
  mode TEXT NOT NULL CHECK(mode IN ('scheduled','immediate')),
  send_at_cst TEXT NOT NULL,
  status TEXT NOT NULL CHECK(status IN
    ('scheduled','sending','sent','cancelled','delivery_unknown')),
  msgid TEXT NOT NULL UNIQUE,
  smtp_message_id TEXT,
  to_addr TEXT NOT NULL,
  cc TEXT NOT NULL,
  subject TEXT NOT NULL,
  body TEXT NOT NULL,
  html TEXT NOT NULL,
  attachments TEXT NOT NULL,
  in_reply_to TEXT NOT NULL,
  references_json TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  sent_at TEXT,
  smtp_status TEXT,
  last_attempt_at TEXT,
  attempt_count INTEGER NOT NULL DEFAULT 0 CHECK(attempt_count IN (0,1)),
  error TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL);
CREATE INDEX outbox_due ON outbox(status,send_at_cst,external_id);
"""
class QueueRefused(ValueError):
    pass


def _stamp():
    return datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S")


def _date(raw:str):
    if not isinstance(raw,str) or not raw:
        raise QueueRefused("Missing approved send clock")
    try:
        value=datetime.fromisoformat(raw.replace("T"," "))
    except ValueError as exc:
        raise QueueRefused("Invalid Beijing send clock") from exc
    if value.tzinfo is not None:
        raise QueueRefused("Send clock must be Beijing-local")
    return value.strftime("%Y-%m-%d %H:%M:%S")


def validate_path(identity:CONTROL.Identity,path:Path,*,must_exist=True):
    identity.validate()
    path=Path(path).absolute()
    slot=HUB._slot(identity.mailbox_account_id,identity.sender)
    if (path.name!=RUNTIME.QUEUE_FILE or path.parent.name!=slot
            or path.parent.parent.name!=RUNTIME.ROOT_NAME
            or RUNTIME._unsafe_path(path)):
        raise QueueRefused("Queue path is not employee account-bound")
    for folder in (path.parent.parent,path.parent):
        if (not folder.is_dir() or folder.is_symlink()
                or stat.S_IMODE(folder.stat().st_mode)&0o077):
            raise QueueRefused("Queue directory not private")
    if must_exist:
        if (not path.is_file() or path.is_symlink()
                or stat.S_IMODE(path.stat().st_mode)&0o077):
            raise QueueRefused("Queue file not private")
    elif path.exists() or path.is_symlink():
        raise QueueRefused("Existing account queue requires audited migration")
    return path,slot


def initialize_empty_v2(identity:CONTROL.Identity,path:Path,*,synthetic=False):
    """Create a new v2 queue ONLY in isolated synthetic test mode.

    Live migration/activation is a separate explicit operational change. No
    caller can silently mutate existing permanently held m673 storage.
    """
    if not synthetic or os.environ.get("CRM_TEST_MODE")!="1":
        raise QueueRefused("Live v2 queue commissioning not enabled")
    from tempfile import gettempdir
    path,slot=validate_path(identity,path,must_exist=False)
    if Path(gettempdir()).resolve() not in path.resolve().parents:
        raise QueueRefused("Synthetic v2 queue must reside in temporary storage")
    flags=os.O_CREAT|os.O_EXCL|os.O_WRONLY
    if hasattr(os,"O_NOFOLLOW"):
        flags|=os.O_NOFOLLOW
    fd=os.open(str(path),flags,0o600)
    os.close(fd)
    try:
        with closing(SQLITE.open_connection(path,mode="rw",timeout=SQLITE.MAIL_QUEUE_TIMEOUT)) as conn:
            with conn:
                conn.executescript(SCHEMA)
                conn.execute("INSERT INTO m673_queue_identity VALUES(?,?,?,?,1,2)",
                             (slot,identity.mailbox_account_id,
                              identity.owner_user_id,identity.sender))
        os.chmod(path,0o600)
        return inspect(identity,path)
    except BaseException:
        if path.exists() and not path.is_symlink():
            path.unlink()
        raise


def _open(identity,path):
    path,slot=validate_path(identity,path)
    try:
        c=SQLITE.open_connection(path, mode="rw", timeout=SQLITE.MAIL_QUEUE_TIMEOUT,
                                 rows=True, isolation_level=None)
        rows=c.execute("""SELECT slot,account_id,owner_user_id,sender,
            dispatch_enabled,schema_version FROM m673_queue_identity LIMIT 2""").fetchall()
        if (len(rows)!=1 or tuple(rows[0])!=(
            slot,identity.mailbox_account_id,identity.owner_user_id,
            identity.sender,1,VERSION)):
            raise QueueRefused("Private queue v2 is not account-commissioned")
        return c
    except (OSError,sqlite3.Error,QueueRefused) as exc:
        if "c" in locals():c.close()
        raise QueueRefused("Private queue unavailable or not commissioned") from exc


def inspect(identity,path):
    with closing(_open(identity,path)) as c:
        if c.execute("PRAGMA quick_check").fetchone()[0]!="ok":
            raise QueueRefused("Private durable queue integrity failed")
        counts={r[0]:r[1] for r in c.execute(
            "SELECT status,COUNT(*) FROM outbox GROUP BY 1")}
    return {"ok":True,"account_id":identity.mailbox_account_id,
            "owner_user_id":identity.owner_user_id,"mailbox_id":identity.sender,
            "queue_schema_version":VERSION,"queue_isolated":True,
            "queue_counts":counts}


def _message_id(identity,email_id):
    digest=hashlib.sha256(
        ("LANJING|v2|"+identity.mailbox_account_id+"|"+
         identity.sender+"|"+email_id).encode()).hexdigest()[:40]
    return "<"+digest+"@lanjingchemical.com>"


def _public(row):
    if not row:
        return {"ok":False,"status":"not_found","safe_to_auto_retry":False}
    a=dict(row)
    archived=('failed' if a['status']=='sent' and a['error']=='sent_archive_failed'
              else 'unverified' if a['status']=='sent' and
                   a['error']=='sent_archive_unverified'
              else 'archived' if a['status']=='sent' else None)
    return {
        "ok":True,"external_id":a["external_id"],
        "request_hash":a["request_hash"],"mode":a["mode"],
        "send_at_beijing":a["send_at_cst"],
        "status":a["status"],"msgid":a["msgid"],
        "smtp_message_id":a["smtp_message_id"],
        "sent_at":a["sent_at"],"smtp_status":a["smtp_status"],
        "archive_status":archived,"retry_count":0,
        "last_attempt_at":a["last_attempt_at"],
        "error":a["error"],"safe_to_auto_retry":False}


def receipt(identity,path,email_id):
    CONTROL.target(identity,"receipt",email_id)
    with closing(_open(identity,path)) as c:
        row=c.execute(
            "SELECT * FROM outbox WHERE external_id=? AND account_slot=?",
            (email_id,HUB._slot(identity.mailbox_account_id,identity.sender))).fetchone()
    return _public(row)


def _immutable_data(verified):
    payload=verified["payload"]
    identity=verified["identity"]
    op=verified["operation"]
    if op not in ("enqueue","immediate"):
        raise QueueRefused("Only signed send intents may create durable jobs")
    normalized=CONTROL.canonical(
        CONTROL.envelope(identity,op,verified["email_id"],payload),identity)
    at=_date(payload.get("send_at_beijing")) if op=="enqueue" else _stamp()
    return payload,normalized.decode("ascii"),at


def enqueue(identity,path,verified):
    """Exactly one durable record per external ID. No network or SMTP."""
    if verified.get("identity")!=identity or verified.get("actor")!=identity.owner_user_id:
        raise QueueRefused("Wrong owner signed job")
    payload,encoded,when=_immutable_data(verified)
    mode="scheduled" if verified["operation"]=="enqueue" else "immediate"
    slot=HUB._slot(identity.mailbox_account_id,identity.sender)
    mid=_message_id(identity,verified["email_id"])
    now=_stamp()
    with closing(_open(identity,path)) as c:
        SQLITE.begin_write(c)
        try:
            previous=c.execute("SELECT * FROM outbox WHERE external_id=?",
                               (verified["email_id"],)).fetchone()
            if previous:
                if (previous["payload_json"]!=encoded
                        or previous["owner_user_id"]!=identity.owner_user_id
                        or previous["account_slot"]!=slot
                        or previous["request_hash"]!=payload["request_hash"]
                        or previous["mode"]!=mode):
                    raise QueueRefused("Immutable external_id already used differently")
                result=_public(previous)
                result["durable_replay"]=True
                c.commit()
                return result
            c.execute("""INSERT INTO outbox (
                external_id,account_slot,mailbox_account_id,owner_user_id,
                sender,request_hash,mode,send_at_cst,status,msgid,
                to_addr,cc,subject,body,html,attachments,in_reply_to,
                references_json,payload_json,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?, 'scheduled', ?,?,?,?,?,?,?,?,?,?,?,?)""",
                (verified["email_id"],slot,identity.mailbox_account_id,
                 identity.owner_user_id,identity.sender,payload["request_hash"],
                 mode,when,mid,payload["to"],payload["cc"],payload["subject"],
                 payload["body"],payload["html"],
                 json.dumps(payload["attachments"],ensure_ascii=True),
                 payload["in_reply_to"],
                 json.dumps(payload["references"],ensure_ascii=True),
                 encoded,now,now))
            saved=c.execute("SELECT * FROM outbox WHERE external_id=?",
                            (verified["email_id"],)).fetchone()
            c.commit()
            return {**_public(saved),"durable_replay":False}
        except BaseException:
            c.rollback()
            raise


def cancel(identity,path,verified):
    if verified.get("identity")!=identity or verified.get("actor")!=identity.owner_user_id:
        raise QueueRefused("Wrong owner cancel request")
    data=verified["payload"]
    with closing(_open(identity,path)) as c:
        SQLITE.begin_write(c)
        try:
            row=c.execute("SELECT * FROM outbox WHERE external_id=?",
                          (verified["email_id"],)).fetchone()
            if (not row or row["request_hash"]!=data["request_hash"]
                    or row["msgid"]!=data["remote_msgid"]):
                raise QueueRefused("Cancel remote job identity mismatch")
            if row["status"]=="cancelled":
                result={**_public(row),"idempotent_cancel":True}
            elif row["status"]=="scheduled":
                count=c.execute("""UPDATE outbox SET status='cancelled',updated_at=?
                    WHERE external_id=? AND status='scheduled'""",
                    (_stamp(),verified["email_id"])).rowcount
                if count!=1:raise QueueRefused("Concurrent due claim prevents cancellation")
                result={**_public(c.execute("SELECT * FROM outbox WHERE external_id=?",
                                            (verified["email_id"],)).fetchone()),
                        "idempotent_cancel":False}
            else:
                raise QueueRefused("Cannot cancel sending, sent or uncertain delivery")
            c.commit()
            return result
        except BaseException:
            c.rollback()
            raise


def claim_due(identity,path,*,now=None,email_id=None,mode="scheduled"):
    """One durable SMTP claim, committed BEFORE an external SMTP connection.

    Caller must recheck current live CRM approval and release at SMTP boundary.
    Sending state is never automatically reclaimed after a crash. A periodic
    scheduler must claim *scheduled* jobs only; an immediate job is claimed
    exclusively by its explicitly addressed, signed HTTP request. Without
    this division a concurrent scheduler can race the immediate request's
    receipt, leaving a 'sending' reply despite the caller's in-flight await.
    """
    if mode not in ("scheduled","immediate"):
        raise QueueRefused("Unsupported due claim mode")
    if mode=="immediate" and not email_id:
        raise QueueRefused("Immediate claim requires a specific external ID")
    at=_date(now) if now is not None else _stamp()
    if email_id is not None:
        CONTROL.target(identity,"receipt",email_id)
    with closing(_open(identity,path)) as c:
        SQLITE.begin_write(c)
        try:
            row=c.execute("""SELECT * FROM outbox
                WHERE status='scheduled' AND send_at_cst<=? AND mode=?
                  AND (? IS NULL OR external_id=?)
                ORDER BY send_at_cst,external_id LIMIT 1""",
                (at,mode,email_id,email_id)).fetchone()
            if not row:
                c.commit()
                return None
            changed=c.execute("""UPDATE outbox SET
                status='sending',attempt_count=1,
                smtp_message_id=msgid,last_attempt_at=?,updated_at=?
                WHERE external_id=? AND status='scheduled'
                  AND mode=? AND attempt_count=0""",
                (_stamp(),_stamp(),row["external_id"],mode)).rowcount
            if changed!=1:raise QueueRefused("Concurrent or previously attempted job")
            current=dict(c.execute("SELECT * FROM outbox WHERE external_id=?",
                                   (row["external_id"],)).fetchone())
            c.commit()
            return current
        except BaseException:
            c.rollback()
            raise


PRESEND_REASONS=frozenset((
    'owner_revoked','mime_invalid','approval_changed','recipient_hours',
    'release_revoked','preflight_unknown','smtp_connect',
))

def finalize(identity,path,email_id,*,accepted:bool,
             archive_status:str='unverified',presend_reason:str|None=None):
    """Conclude a one-use claim without guessing delivery.

    If explicitly proven SMTP was NEVER invoked, preserve a terminal
    preflight_refused receipt in the existing v2 schema (no migration).
    All uncertain post-transport outcomes remain delivery_unknown. No retry.
    """
    if archive_status not in ('archived','failed','unverified'):
        raise QueueRefused('Invalid independent Sent archive receipt')
    if presend_reason is not None and (accepted or presend_reason not in PRESEND_REASONS):
        raise QueueRefused('Invalid before-SMTP evidence label')
    CONTROL.target(identity,"receipt",email_id)
    new_state="sent" if accepted else "delivery_unknown"
    with closing(_open(identity,path)) as c:
        SQLITE.begin_write(c)
        try:
            row=c.execute("SELECT * FROM outbox WHERE external_id=?",
                          (email_id,)).fetchone()
            if not row or row["status"]!="sending" or row["attempt_count"]!=1:
                raise QueueRefused("No one-use SMTP claim to finalize")
            now=_stamp()
            c.execute("""UPDATE outbox SET status=?,sent_at=?,
                smtp_status=?,updated_at=?,error=?
                WHERE external_id=? AND status='sending' AND attempt_count=1""",
                (new_state,now if accepted else None,
                 "accepted" if accepted else
                    "preflight_refused" if presend_reason else "delivery_unknown",
                 now,(None if accepted and archive_status=='archived'
                      else 'sent_archive_failed' if accepted and archive_status=='failed'
                      else 'sent_archive_unverified' if accepted
                      else 'presend:'+presend_reason if presend_reason
                      else 'smtp_result_ambiguous'),email_id))
            result=_public(c.execute("SELECT * FROM outbox WHERE external_id=?",
                                     (email_id,)).fetchone())
            c.commit()
            return result
        except BaseException:
            c.rollback()
            raise


def quarantine_interrupted(identity,path):
    """On worker restart, never requeue a job claimed before process loss."""
    with closing(_open(identity,path)) as c:
        SQLITE.begin_write(c)
        try:
            n=c.execute("""UPDATE outbox SET status='delivery_unknown',
                smtp_status='unknown_after_worker_restart',
                error='smtp_outcome_not_proven',updated_at=?
                WHERE status='sending'""",(_stamp(),)).rowcount
            c.commit()
            return {"quarantined":n,"safe_to_auto_retry":False}
        except BaseException:
            c.rollback()
            raise
