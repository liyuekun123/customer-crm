"""M6-46: HMAC-bound read-only Iris 4193 job receipt contract.

Shared key is DOMAIN-SEPARATED from an existing macOS Keychain employee
session secret. This module depends ONLY on stdlib and is safe in the
dedicated, deliberately minimal Iris Email MCP Python environment.

The caller's CRM employee identity is re-checked in the current formal CRM
SQLite in query-only mode by the 4193 service before any queue data is read.
No sender, content or personal mailbox password appears in these headers.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import sqlite3
import sqlite_connection_policy as SQLITE
from contextlib import closing
import subprocess
import time
from pathlib import Path

SERVICE="com.lanjing.crm.pilot.session"
ACCOUNT="session"
DOMAIN=b"lanjing.iris.4193.receipt-read.m646.v1"
HEADERS=("x-lanjing-job-actor","x-lanjing-job-time","x-lanjing-job-mac")
PATH_PREFIX="/_internal/iris/jobs/"
IRIS="iris@lanjingchemical.com"
MAX_SKEW=30


class ReceiptAuthError(ValueError):
    pass


def keychain_key():
    try:
        r=subprocess.run(["/usr/bin/security","find-generic-password",
            "-s",SERVICE,"-a",ACCOUNT,"-w"],capture_output=True,text=True,
            timeout=6,check=False)
    except (OSError,subprocess.SubprocessError) as exc:
        raise ReceiptAuthError("Private mail receipt Keychain not available") from exc
    base=r.stdout.rstrip("\r\n") if r.returncode==0 else ""
    if len(base)<32:raise ReceiptAuthError("Private mail receipt key not provisioned")
    return hmac.new(base.encode(),DOMAIN,hashlib.sha256).digest()


def target(email_id:str):
    if not isinstance(email_id,str) or not re.fullmatch(r"EML-[A-Za-z0-9_-]{1,90}",email_id):
        raise ReceiptAuthError("Only exact CRM email external IDs are readable")
    return PATH_PREFIX+email_id


def _signature(*,method,path,actor,timestamp,key):
    if (method!="GET" or not path.startswith(PATH_PREFIX)
        or path!=target(path[len(PATH_PREFIX):])
        or not re.fullmatch(r"usr_[A-Za-z0-9_-]{1,100}",actor or "")):
        raise ReceiptAuthError("Private receipt is a GET-only exact staff-scoped operation")
    raw="\n".join(("GET",path,actor,str(timestamp),IRIS)).encode("utf-8")
    return hmac.new(key,raw,hashlib.sha256).hexdigest()


def signed_headers(email_id:str,actor:str,*,timestamp:int|None=None,key:bytes|None=None):
    path=target(email_id)
    ts=int(time.time()) if timestamp is None else int(timestamp)
    actual_key=key if key is not None else keychain_key()
    return {HEADERS[0]:actor,HEADERS[1]:str(ts),
            HEADERS[2]:_signature(method="GET",path=path,actor=actor,
                                   timestamp=ts,key=actual_key)}


def verify_headers(method:str,path:str,headers,*,now:int|None=None,key:bytes|None=None):
    email_id=path[len(PATH_PREFIX):] if path.startswith(PATH_PREFIX) else ""
    if path!=target(email_id) or method!="GET":
        raise ReceiptAuthError("Receipt route is not authorized")
    ts_raw=str(headers.get(HEADERS[1],""))
    if not re.fullmatch(r"[0-9]{10,12}",ts_raw):
        raise ReceiptAuthError("Receipt timestamp invalid")
    ts=int(ts_raw)
    if abs((int(time.time()) if now is None else int(now))-ts)>MAX_SKEW:
        raise ReceiptAuthError("Receipt assertion expired")
    actor=str(headers.get(HEADERS[0],""))
    expected=_signature(method=method,path=path,actor=actor,timestamp=ts,
                        key=key if key is not None else keychain_key())
    actual=str(headers.get(HEADERS[2],""))
    if not hmac.compare_digest(actual,expected):
        raise ReceiptAuthError("Receipt assertion not authorized")
    return actor,email_id


def approved_owner(db:Path,actor:str,email_id:str):
    """Private employee mail only, not global Alex/other-company records.

    Reconciliation remains possible if the personal outbound toggle has been
    disabled, or employee is suspended. This grants NO outbound capability.
    """
    try:
        with closing(SQLITE.read_only(Path(db).resolve(),timeout=5)) as conn:
            conn.execute("PRAGMA query_only=ON")
            row=conn.execute("""SELECT e.id FROM email_outbox e
                 JOIN crm_users u ON u.id=e.sales_owner_user_id
                 JOIN channel_accounts c ON c.id=e.mailbox_account_id
                 JOIN user_channel_bindings b ON b.user_id=u.id AND b.account_id=c.id
                 WHERE e.id=? AND e.sales_owner_user_id=?
                   AND u.username=? AND u.role='sales'
                   AND c.company_id='LANJING' AND c.channel='email'
                   AND c.address_normalized=? AND b.permission='owner'
                 LIMIT 1""",(email_id,actor,IRIS,IRIS)).fetchone()
            return bool(row)
    except (OSError,sqlite3.Error) as exc:
        raise ReceiptAuthError("Formal CRM owner registry unavailable") from exc


ALLOWED_RESPONSE=("external_id","request_hash","mode","send_at_beijing",
                  "status","msgid","smtp_message_id","sent_at","smtp_status",
                  "archive_status","retry_count","last_attempt_at","next_attempt_at",
                  "error","recipient_results")


def clean_receipt(job:dict):
    if not job.get("ok"):
        return {"ok":False,"status":"not_found"}
    return {"ok":True,**{k:job.get(k) for k in ALLOWED_RESPONSE}}
