"""Dedicated signed, one-time immediate-send request for Iris 4193.

Separate domain/path from the existing scheduled enqueue contract. A signed
request never authorizes sending without an extant, human-approved CRM row
and a durable, unconsumed immediate intent. Stdlib only for the mail worker.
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

DOMAIN=b"lanjing.iris.4193.immediate.m700.v1"
PREFIX="/_internal/iris/send-immediate/"
HEADERS=("x-lanjing-now-actor","x-lanjing-now-time","x-lanjing-now-mac")
MAX_BYTES=196608
IRIS=RECEIPT.IRIS
FIELDS={"email_id","request_hash","mailbox","payload"}
PAYLOAD_FIELDS={"external_id","request_hash","expected_sender","approved",
                "to","cc","subject","body","html","attachments",
                "in_reply_to","references"}


class ImmediateAuthError(ValueError):
    pass


def target(email_id):
    try: RECEIPT.target(email_id)
    except RECEIPT.ReceiptAuthError as exc:
        raise ImmediateAuthError("Invalid immutable email ID") from exc
    return PREFIX+email_id


def keychain_key():
    try: base=RECEIPT.keychain_key()
    except RECEIPT.ReceiptAuthError as exc:
        raise ImmediateAuthError("No private signing credential") from exc
    return hmac.new(base,DOMAIN,hashlib.sha256).digest()


def envelope(email_id,request_hash,payload):
    target(email_id)
    if (not isinstance(request_hash,str)
        or not re.fullmatch(r"[a-f0-9]{64}",request_hash)
        or not isinstance(payload,dict)
        or set(payload)!=PAYLOAD_FIELDS
        or payload.get("external_id")!=email_id
        or payload.get("request_hash")!=request_hash
        or payload.get("expected_sender")!=IRIS
        or payload.get("approved") is not True
        or not isinstance(payload.get("references"),list)
        or not isinstance(payload.get("attachments"),list)):
        raise ImmediateAuthError("Unapproved or malformed immediate payload")
    return {"email_id":email_id,"request_hash":request_hash,
            "mailbox":IRIS,"payload":payload}


def canonical(data):
    if not isinstance(data,dict) or set(data)!=FIELDS or data["mailbox"]!=IRIS:
        raise ImmediateAuthError("Wrong signed immediate envelope")
    envelope(data["email_id"],data["request_hash"],data["payload"])
    try: body=json.dumps(data,sort_keys=True,ensure_ascii=True,
                        separators=(",",":"),allow_nan=False).encode("ascii")
    except (ValueError,TypeError) as exc:
        raise ImmediateAuthError("Invalid canonical request") from exc
    if len(body)>MAX_BYTES:
        raise ImmediateAuthError("Oversized immediate request")
    return body


def _mac(path,actor,stamp,body,key):
    if (not path.startswith(PREFIX) or path!=target(path[len(PREFIX):])
        or not re.fullmatch(r"usr_[A-Za-z0-9_-]{1,100}",actor or "")
        or not isinstance(key,bytes) or len(key)!=32):
        raise ImmediateAuthError("Wrong signer identity")
    material="\n".join(("POST",path,actor,str(stamp),IRIS,
                        hashlib.sha256(body).hexdigest())).encode("ascii")
    return hmac.new(key,material,hashlib.sha256).hexdigest()


def signed_headers(email_id,actor,body,*,key=None,timestamp=None):
    if not isinstance(body,bytes):
        raise ImmediateAuthError("Canonical bytes required")
    try: parsed=json.loads(body)
    except (ValueError,TypeError) as exc:
        raise ImmediateAuthError("Invalid JSON") from exc
    if canonical(parsed)!=body or parsed["email_id"]!=email_id:
        raise ImmediateAuthError("Signed content changed")
    stamp=int(time.time()) if timestamp is None else int(timestamp)
    secret=key if key is not None else keychain_key()
    return {HEADERS[0]:actor,HEADERS[1]:str(stamp),
            HEADERS[2]:_mac(target(email_id),actor,stamp,body,secret)}


def verify(method,path,headers,body,*,key=None,now=None):
    if method!="POST" or not isinstance(body,bytes) or len(body)>MAX_BYTES:
        raise ImmediateAuthError("Signed request invalid")
    try:data=json.loads(body)
    except (ValueError,TypeError) as exc:
        raise ImmediateAuthError("Signed request invalid") from exc
    if path!=target(data["email_id"]) or canonical(data)!=body:
        raise ImmediateAuthError("Signed request changed")
    stamp_raw=str(headers.get(HEADERS[1],""))
    if not re.fullmatch(r"[0-9]{10,12}",stamp_raw):
        raise ImmediateAuthError("Signed timestamp invalid")
    stamp=int(stamp_raw)
    if abs((int(time.time()) if now is None else int(now))-stamp)>30:
        raise ImmediateAuthError("Signed timestamp expired")
    actor=str(headers.get(HEADERS[0],""))
    expected=_mac(path,actor,stamp,body,key if key is not None else keychain_key())
    if not hmac.compare_digest(str(headers.get(HEADERS[2],"")),expected):
        raise ImmediateAuthError("Invalid signature")
    return actor,data


def authorized_intent(db:Path,actor:str,data:dict)->bool:
    """Read-only current source proof; signed request alone grants nothing."""
    try:
        with closing(SQLITE.read_only(Path(db).resolve(),timeout=5)) as conn:
            conn.execute("PRAGMA query_only=ON")
            row=conn.execute("""SELECT 1 FROM email_outbox e
                JOIN personal_email_immediate_intents h ON h.email_id=e.id
                JOIN customers customer ON customer.id=e.customer_id
                JOIN crm_users u ON u.id=e.sales_owner_user_id
                JOIN channel_accounts a ON a.id=e.mailbox_account_id
                JOIN user_channel_bindings b ON b.user_id=u.id AND b.account_id=a.id
                JOIN mailbox_transport_profiles p ON p.mailbox_account_id=a.id
                WHERE e.id=? AND e.sales_owner_user_id=? AND u.username=?
                AND u.role='sales' AND u.status='active'
                AND customer.owner_user_id=u.id AND customer.excluded=0
                AND customer.merged_into IS NULL
                AND a.company_id='LANJING' AND a.channel='email'
                AND a.address_normalized=? AND a.enabled=1
                AND a.verification_status='verified'
                AND b.permission='owner' AND b.active=1
                AND p.status='ready' AND p.transport_key='http://127.0.0.1:4193'
                AND h.state='in_flight' AND h.remote_msgid IS NULL
                AND h.sales_owner_user_id=u.id
                AND h.mailbox_account_id=e.mailbox_account_id
                AND h.approved_content_hash=e.approved_content_hash
                AND e.approved_content_hash=? AND e.content_hash=e.approved_content_hash
                AND e.status='approved' AND e.approval_status='approved'
                AND e.approved_by_user_id=u.id AND e.approved_at IS NOT NULL
                AND e.review_held_at IS NULL AND e.sent_at IS NULL
                AND e.smtp_message_id IS NULL AND e.email_mcp_msgid IS NULL
                AND (e.send_at_beijing IS NULL OR e.send_at_beijing='')
                AND e.reply_to_inbound_id IS NOT NULL
                AND NOT EXISTS(SELECT 1 FROM personal_email_handoff_intents t
                               WHERE t.email_id=e.id)
                LIMIT 1""",(data["email_id"],actor,IRIS,IRIS,
                            data["request_hash"])).fetchone()
            return bool(row)
    except (sqlite3.Error,OSError):
        return False
