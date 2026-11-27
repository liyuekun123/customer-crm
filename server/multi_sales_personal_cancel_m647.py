"""4193 private cancellation authorization, independent of email-send grant.

This module is stdlib-only for the dedicated Email MCP Python environment.
Cancellation is a destructive queue action and deliberately uses a different
domain-separated Keychain HMAC from the M6-46 READ-ONLY receipt credential.

No future CRM schema, no prior durable cancel intent => NO cancellation.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import sqlite3
import sqlite_connection_policy as SQLITE
from contextlib import closing
import subprocess
import time
from pathlib import Path

import multi_sales_personal_job_receipt_m646 as RECEIPT


IRIS=RECEIPT.IRIS
SERVICE=RECEIPT.SERVICE
ACCOUNT=RECEIPT.ACCOUNT
DOMAIN=b"lanjing.iris.4193.cancel.m647.v1"
PREFIX="/_internal/iris/cancel/"
MAX_SKEW=30
MAX_BODY=2048
HEADERS=("x-lanjing-cancel-actor","x-lanjing-cancel-time","x-lanjing-cancel-mac")


class CancelAuthError(ValueError):
    pass


def keychain_key() -> bytes:
    try:
        proc=subprocess.run(["/usr/bin/security","find-generic-password",
            "-s",SERVICE,"-a",ACCOUNT,"-w"],capture_output=True,text=True,
            check=False,timeout=6)
    except (OSError,subprocess.SubprocessError) as exc:
        raise CancelAuthError("Cancellation Keychain credential unavailable") from exc
    base=proc.stdout.rstrip("\r\n") if proc.returncode==0 else ""
    if len(base)<32:
        raise CancelAuthError("Cancellation Keychain credential not provisioned")
    return hmac.new(base.encode("utf-8"),DOMAIN,hashlib.sha256).digest()


def target(email_id:str)->str:
    try:RECEIPT.target(email_id)
    except RECEIPT.ReceiptAuthError as exc:
        raise CancelAuthError("Invalid immutable email ID") from exc
    return PREFIX+email_id


def payload(email_id:str,request_hash:str,msgid:str)->dict:
    target(email_id)
    if not isinstance(request_hash,str) or not re.fullmatch(
            r"[a-fA-F0-9]{64}",request_hash):
        raise CancelAuthError("Exact approved content digest required")
    if not isinstance(msgid,str) or not 1<=len(msgid)<=200 or any(
            ord(c)<33 or ord(c)>126 for c in msgid):
        raise CancelAuthError("Exact durable message ID required")
    return {"email_id":email_id,"request_hash":request_hash,"msgid":msgid}


def canonical(data:dict)->bytes:
    if not isinstance(data,dict) or set(data)!={"email_id","request_hash","msgid"}:
        raise CancelAuthError("Cancellation request must contain exact immutable fields")
    valid=payload(data["email_id"],data["request_hash"],data["msgid"])
    raw=json.dumps(valid,sort_keys=True,separators=(",",":"),ensure_ascii=True).encode("ascii")
    if len(raw)>MAX_BODY:raise CancelAuthError("Cancellation payload oversized")
    return raw


def _hmac(method,path,actor,stamp,body,key):
    if method!="POST" or not path.startswith(PREFIX) or path!=target(path[len(PREFIX):]):
        raise CancelAuthError("Private cancellation is exact POST only")
    if not re.fullmatch(r"usr_[A-Za-z0-9_-]{1,100}",actor or ""):
        raise CancelAuthError("Invalid signed employee identity")
    if not isinstance(key,bytes) or len(key)!=32:
        raise CancelAuthError("Invalid private service key")
    context="\n".join(("POST",path,actor,str(stamp),IRIS,
                       hashlib.sha256(body).hexdigest())).encode("utf-8")
    return hmac.new(key,context,hashlib.sha256).hexdigest()


def signed_headers(email_id:str,actor:str,body:bytes,*,timestamp:int|None=None,
                   key:bytes|None=None):
    values=json.loads(body)
    if body!=canonical(values) or values["email_id"]!=email_id:
        raise CancelAuthError("Cancellation payload does not match signed URL")
    stamp=int(time.time()) if timestamp is None else int(timestamp)
    signed=key if key is not None else keychain_key()
    return {HEADERS[0]:actor,HEADERS[1]:str(stamp),HEADERS[2]:_hmac(
        "POST",target(email_id),actor,stamp,body,signed)}


def verify(method:str,path:str,headers,body:bytes,*,now:int|None=None,
           key:bytes|None=None):
    if not isinstance(body,bytes) or len(body)>MAX_BODY:
        raise CancelAuthError("Malformed cancellation bytes")
    try:
        data=json.loads(body)
    except (ValueError,TypeError) as exc:
        raise CancelAuthError("Malformed cancellation JSON") from exc
    if body!=canonical(data) or path!=target(data["email_id"]):
        raise CancelAuthError("Noncanonical cancellation or mismatched path")
    stamp_raw=str(headers.get(HEADERS[1],""))
    if not re.fullmatch(r"[0-9]{10,12}",stamp_raw):
        raise CancelAuthError("Malformed timestamp")
    stamp=int(stamp_raw)
    if abs((int(time.time()) if now is None else int(now))-stamp)>MAX_SKEW:
        raise CancelAuthError("Cancellation authorization expired")
    actor=str(headers.get(HEADERS[0],""))
    expected=_hmac(method,path,actor,stamp,body,key if key is not None else keychain_key())
    if not hmac.compare_digest(str(headers.get(HEADERS[2],"")),expected):
        raise CancelAuthError("Cancellation MAC does not match")
    return actor,data


def authorized_intent(db:Path,actor:str,data:dict)->str|bool:
    """Read-only revalidation of CURRENT owner, CRM schedule, and cancel intent.

    The new intent table deliberately does NOT exist on formal production yet.
    Absence or any DB error => fail closed; no schema mutation side effects.
    """
    try:
        with closing(SQLITE.read_only(Path(db).resolve(),timeout=5)) as conn:
            conn.row_factory=sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            row=conn.execute("""SELECT e.send_at_beijing
                 FROM email_outbox e
                 JOIN crm_users u ON u.id=e.sales_owner_user_id
                 JOIN channel_accounts c ON c.id=e.mailbox_account_id
                 JOIN user_channel_bindings b ON b.user_id=u.id AND b.account_id=c.id
                 JOIN personal_email_handoff_intents h ON h.email_id=e.id
                 WHERE e.id=? AND e.sales_owner_user_id=? AND u.username=?
                   AND u.role='sales' AND c.company_id='LANJING'
                   AND c.channel='email' AND c.address_normalized=?
                   AND b.permission='owner'
                   AND h.state='cancel_requested'
                   AND e.status='scheduled' AND e.approval_status='approved'
                   AND e.approved_content_hash=? AND h.approved_content_hash=?
                   AND e.mailbox_account_id=h.mailbox_account_id
                   AND e.sales_owner_user_id=h.sales_owner_user_id
                   AND h.remote_msgid=? AND e.send_at_beijing=h.send_at_beijing
                 LIMIT 1""",
                (data["email_id"],actor,IRIS,IRIS,
                 data["request_hash"],data["request_hash"],data["msgid"])).fetchone()
            # Return the currently frozen send time as independent queue
            # proof; even an otherwise matching job with changed schedule
            # time must not be cancelled through an unverified request.
            return str(row[0]) if row and row[0] else False
    except (sqlite3.Error,OSError) as exc:
        # Expected on current formal CRM (no migration); do NOT leak details.
        return False


def exact_pending_remote(job:dict,data:dict,planned_at:str)->bool:
    return (job.get("ok") is True
        and job.get("external_id")==data["email_id"]
        and job.get("request_hash")==data["request_hash"]
        and job.get("msgid")==data["msgid"]
        and job.get("send_at_beijing")==planned_at
        and job.get("mode")=="scheduled"
        and job.get("status") in ("pending","scheduled"))
