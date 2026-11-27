"""M6-52 private, signed Iris enqueue protocol (stdlib only for 4193).

A signed POST is not a sender grant. 4193 must independently read the live
CRM approval and in-flight intent, verify exact content/attachments, then
prove the durable job by GET. No 4192 fallback or unsigned legacy endpoint.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import sqlite3
import sqlite_connection_policy as SQLITE
from contextlib import closing
import time
from pathlib import Path

import multi_sales_personal_job_receipt_m646 as RECEIPT

IRIS=RECEIPT.IRIS
DOMAIN=b"lanjing.iris.4193.enqueue.m652.v1"
PREFIX="/_internal/iris/enqueue/"
HEADERS=("x-lanjing-enqueue-actor","x-lanjing-enqueue-time",
         "x-lanjing-enqueue-mac")
MAX_BYTES=196608
MAX_SKEW=30

class EnqueueAuthError(ValueError):
    pass

def target(email_id:str)->str:
    try: RECEIPT.target(email_id)
    except RECEIPT.ReceiptAuthError as exc:
        raise EnqueueAuthError("Invalid immutable email ID") from exc
    return PREFIX+email_id

def keychain_key()->bytes:
    try: base=RECEIPT.keychain_key()
    except RECEIPT.ReceiptAuthError as exc:
        raise EnqueueAuthError("Private enqueue key unavailable") from exc
    # Domain-separated even from the read-only receipt credential.
    return hmac.new(base,DOMAIN,hashlib.sha256).digest()

def envelope(email_id:str,request_hash:str,send_at_beijing:str,payload:dict)->dict:
    target(email_id)
    if not re.fullmatch(r"[a-f0-9]{64}",request_hash or ""):
        raise EnqueueAuthError("Exact lowercase approved SHA-256 required")
    if not isinstance(payload,dict) or not send_at_beijing or len(send_at_beijing)>40:
        raise EnqueueAuthError("Missing original approved envelope")
    required={"external_id","request_hash","send_at_beijing","expected_sender",
              "approved","to","cc","subject","body","html","attachments",
              "in_reply_to","references"}
    if (set(payload)!=required or payload["external_id"]!=email_id
        or payload["request_hash"]!=request_hash
        or payload["send_at_beijing"]!=send_at_beijing
        or payload["expected_sender"]!=IRIS or payload["approved"] is not True
        or not isinstance(payload["attachments"],list)
        or not isinstance(payload["references"],list)):
        raise EnqueueAuthError("Signed payload is not exact frozen Iris mail")
    return {"email_id":email_id,"request_hash":request_hash,
            "send_at_beijing":send_at_beijing,"mailbox":IRIS,"payload":payload}

def canonical(data:dict)->bytes:
    if not isinstance(data,dict) or set(data)!={
            "email_id","request_hash","send_at_beijing","mailbox","payload"}:
        raise EnqueueAuthError("Malformed signed envelope")
    if data["mailbox"]!=IRIS:
        raise EnqueueAuthError("Only Iris independent mailbox is allowed")
    envelope(data["email_id"],data["request_hash"],data["send_at_beijing"],
             data["payload"])
    try: raw=json.dumps(data,sort_keys=True,ensure_ascii=True,
                       separators=(",",":"),allow_nan=False).encode("ascii")
    except (TypeError,ValueError) as exc:
        raise EnqueueAuthError("Envelope cannot be canonicalized") from exc
    if len(raw)>MAX_BYTES:raise EnqueueAuthError("Signed envelope is too large")
    return raw

def _mac(path,actor,stamp,body,key):
    if (path!=target(path[len(PREFIX):] if path.startswith(PREFIX) else "")
        or not re.fullmatch(r"usr_[A-Za-z0-9_-]{1,100}",actor or "")
        or not isinstance(key,bytes) or len(key)!=32):
        raise EnqueueAuthError("Private enqueue staff assertion invalid")
    material="\n".join(("POST",path,actor,str(stamp),IRIS,
                        hashlib.sha256(body).hexdigest())).encode()
    return hmac.new(key,material,hashlib.sha256).hexdigest()

def signed_headers(email_id,actor,body:bytes,*,timestamp=None,key=None):
    if not isinstance(body,bytes):raise EnqueueAuthError("Body must be bytes")
    try:data=json.loads(body)
    except (ValueError,TypeError) as exc:raise EnqueueAuthError("Invalid JSON") from exc
    if body!=canonical(data) or data["email_id"]!=email_id:
        raise EnqueueAuthError("Noncanonical envelope or wrong email ID")
    stamp=int(time.time()) if timestamp is None else int(timestamp)
    secret=key if key is not None else keychain_key()
    return {HEADERS[0]:actor,HEADERS[1]:str(stamp),
            HEADERS[2]:_mac(target(email_id),actor,stamp,body,secret)}

def verify(method,path,headers,body:bytes,*,now=None,key=None):
    if method!="POST" or not isinstance(body,bytes) or len(body)>MAX_BYTES:
        raise EnqueueAuthError("Invalid signed request")
    try:data=json.loads(body)
    except (ValueError,TypeError) as exc:raise EnqueueAuthError("Invalid JSON") from exc
    if path!=target(data["email_id"]) or body!=canonical(data):
        raise EnqueueAuthError("Signed body/path mismatch")
    raw=str(headers.get(HEADERS[1],""))
    if not re.fullmatch(r"[0-9]{10,12}",raw):
        raise EnqueueAuthError("Invalid signed timestamp")
    stamp=int(raw)
    if abs((int(time.time()) if now is None else int(now))-stamp)>MAX_SKEW:
        raise EnqueueAuthError("Signed enqueue expired")
    actor=str(headers.get(HEADERS[0],""))
    expected=_mac(path,actor,stamp,body,key if key is not None else keychain_key())
    if not hmac.compare_digest(str(headers.get(HEADERS[2],"")),expected):
        raise EnqueueAuthError("Enqueue signature mismatch")
    return actor,data

def authorized_intent(db:Path,actor:str,data:dict)->bool:
    """A real, CURRENT owner+approval+in_flight intent, read-only."""
    try:
        with closing(SQLITE.read_only(Path(db).resolve(),timeout=5)) as conn:
            conn.execute("PRAGMA query_only=ON")
            row=conn.execute("""SELECT e.id FROM email_outbox e
                 JOIN personal_email_handoff_intents h ON h.email_id=e.id
                 JOIN customers customer ON customer.id=e.customer_id
                 JOIN crm_users u ON u.id=e.sales_owner_user_id
                 JOIN channel_accounts c ON c.id=e.mailbox_account_id
                 JOIN user_channel_bindings b ON b.user_id=u.id AND b.account_id=c.id
                 JOIN mailbox_transport_profiles p ON p.mailbox_account_id=c.id
                 WHERE e.id=? AND e.sales_owner_user_id=?
                   AND u.username=? AND u.role='sales' AND u.status='active'
                   AND customer.owner_user_id=u.id
                   AND c.company_id='LANJING' AND c.channel='email'
                   AND c.address_normalized=? AND c.enabled=1
                   AND c.verification_status='verified' AND b.permission='owner'
                   AND b.active=1 AND p.status='ready'
                   AND p.transport_key='http://127.0.0.1:4193'
                   AND h.state='in_flight' AND h.remote_msgid IS NULL
                   AND h.sales_owner_user_id=u.id
                   AND h.mailbox_account_id=e.mailbox_account_id
                   AND h.approved_content_hash=e.approved_content_hash
                   AND e.approved_content_hash=?
                   AND e.content_hash=e.approved_content_hash
                   AND e.send_at_beijing=h.send_at_beijing
                   AND h.send_at_beijing=?
                   AND e.status='approved' AND e.approval_status='approved'
                   AND e.approved_by_user_id=u.id AND e.approved_at IS NOT NULL
                   AND e.review_held_at IS NULL AND e.sent_at IS NULL
                   AND e.smtp_message_id IS NULL
                 LIMIT 1""",(data["email_id"],actor,IRIS,IRIS,
                             data["request_hash"],data["send_at_beijing"])).fetchone()
            return bool(row)
    except (sqlite3.Error,OSError):
        return False

def exact_pending(job,request:dict)->bool:
    return (job.get("ok") is True
        and job.get("external_id")==request["email_id"]
        and job.get("request_hash")==request["request_hash"]
        and job.get("send_at_beijing")==request["send_at_beijing"]
        and job.get("mode")=="scheduled"
        and job.get("status") in ("scheduled","pending")
        and isinstance(job.get("msgid"),str) and bool(job["msgid"])
        and not job.get("sent_at") and not job.get("smtp_message_id"))
