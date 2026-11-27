"""M722: disabled-by-default account-scoped *read-only* signed IMAP gateway.

Port 4193 is the future single HTTP entry. In this first stage it may, only
when explicitly commissioned, relay verified Alex/4192 or Iris/4193 signed
IMAP scans without creating cursors, altering CRM records, changing keys,
switching process-global credentials, or exposing any SMTP/queue operation.

The production 4180 Worker is deliberately NOT rerouted in M722.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import httpx
from starlette.responses import JSONResponse

import multi_sales_mail_hub_m658 as HUB
import multi_sales_imap_attestation_m710 as ATTEST


DOMAIN=b"lanjing.mailhub.4193.imap-shadow.m722.v1"
PREFIX="/_internal/mailboxes/"
ROUTES={"replies":"/imap/replies","bounces":"/imap/bounces"}
EXPECTED={
    "alex@lanjingchemical.com":"http://127.0.0.1:4192",
    "iris@lanjingchemical.com":"http://127.0.0.1:4193",
}
MAX_BODY=4096
MAX_RESULT=4*1024*1024
MAX_SKEW=30
ENABLED_ENV="LANJING_M722_SHADOW_IMAP_ENABLED"
NO_STORE=HUB.NO_STORE


class ShadowAuthError(ValueError):
    pass


class ShadowNotCommissioned(ValueError):
    pass


def target(account_id:str,stream:str)->str:
    HUB.target(account_id)
    if stream not in ROUTES:
        raise ShadowAuthError("Unsupported signed IMAP stream")
    return PREFIX+account_id+"/imap/"+stream


def _hmac_key(key:bytes|None=None)->bytes:
    return hmac.new(HUB._key(key),DOMAIN,hashlib.sha256).digest()


def _mac(path:str,actor:str,timestamp:int,body:bytes,key:bytes)->str:
    if not HUB.USERS.fullmatch(actor or "") or not isinstance(body,bytes):
        raise ShadowAuthError("Invalid signed actor/body")
    material="\n".join((
        "POST",path,actor,str(timestamp),hashlib.sha256(body).hexdigest()
    )).encode("ascii")
    return hmac.new(key,material,hashlib.sha256).hexdigest()


def signed_headers(account_id:str,actor:str,stream:str,body:bytes,
                   *,timestamp:int|None=None,key:bytes|None=None)->dict:
    path=target(account_id,stream)
    stamp=int(time.time() if timestamp is None else timestamp)
    return {"x-lanjing-hub-actor":actor,
            "x-lanjing-hub-time":str(stamp),
            "x-lanjing-hub-mac":_mac(
                path,actor,stamp,body,_hmac_key(key))}


def verify_headers(method:str,path:str,headers,body:bytes,
                   *,now:int|None=None,key:bytes|None=None)->tuple[str,str,str]:
    match=re.fullmatch(
        r"/_internal/mailboxes/([A-Za-z0-9_-]{1,100})/imap/(replies|bounces)",
        path)
    if method!="POST" or match is None or len(body)>MAX_BODY:
        raise ShadowAuthError("Malformed authenticated IMAP request")
    account,stream=match.groups()
    if target(account,stream)!=path:
        raise ShadowAuthError("Unexpected account route")
    stamp_raw=str(headers.get("x-lanjing-hub-time") or "")
    if not re.fullmatch(r"[0-9]{10,12}",stamp_raw):
        raise ShadowAuthError("Invalid signed timestamp")
    stamp=int(stamp_raw)
    if abs((int(time.time()) if now is None else now)-stamp)>MAX_SKEW:
        raise ShadowAuthError("Expired signed request")
    actor=str(headers.get("x-lanjing-hub-actor") or "")
    expected=_mac(path,actor,stamp,body,_hmac_key(key))
    if not hmac.compare_digest(
            str(headers.get("x-lanjing-hub-mac") or ""),expected):
        raise ShadowAuthError("Signed request authentication failed")
    return actor,account,stream


def _payload(raw:bytes)->dict:
    if not raw or len(raw)>MAX_BODY:
        raise ShadowAuthError("Invalid IMAP request size")
    try:data=json.loads(raw)
    except (ValueError,TypeError) as exc:
        raise ShadowAuthError("Invalid IMAP JSON") from exc
    if not isinstance(data,dict) or not set(data).issubset(
            {"folder","after_uid","limit","receipt_nonce"}):
        raise ShadowAuthError("Unapproved IMAP operation")
    if data.get("folder")!="INBOX":
        raise ShadowAuthError("Only INBOX is commissioned for shadow proof")
    after=data.get("after_uid")
    limit=data.get("limit")
    if (type(after)!=int or not 0<=after<2**63
            or type(limit)!=int or not 1<=limit<=25):
        raise ShadowAuthError("Invalid bounded UID window")
    nonce=data.get("receipt_nonce")
    if not isinstance(nonce,str) or not ATTEST.NONCE_PATTERN.fullmatch(nonce):
        raise ShadowAuthError("Signed IMAP challenge is required")
    return data


def account_source(database:Path,actor:str,account:str)->tuple[str,str]:
    """Read-only fixed route; no caller-supplied URL or env credential swap."""
    with closing(sqlite3.connect(
        Path(database).resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as c:
        c.row_factory=sqlite3.Row
        c.execute("PRAGMA query_only=ON")
        row=HUB._mailbox(c,actor,account)
        email=row["email"]
        upstream=EXPECTED.get(email)
        if (upstream is None or row["transport_key"]!=upstream
                or row["transport_status"]!="ready"
                or row["verification_status"]!="verified"):
            raise ShadowNotCommissioned("Mailbox physical worker not commissioned")
        # A verified account does not need new SMTP entitlement to read IMAP:
        # Alex can be outbound-disabled in the new CRM while its old send
        # queue is reconciled; this cannot authorize outbound.
        return email,upstream


async def fetch_signed(request,*,database:Path,key_file:Path,
                       transport:httpx.AsyncBaseTransport|None=None,
                       enabled:bool|None=None):
    """One fail-closed relay; never writes a cursor or sends an email."""
    if request.headers.get("content-length"):
        try:
            if int(request.headers["content-length"])>MAX_BODY:
                return JSONResponse(
                    {"ok":False,"status":"invalid_request"},status_code=413,
                    headers=NO_STORE)
        except ValueError:
            return JSONResponse({"ok":False,"status":"invalid_request"},
                                status_code=400,headers=NO_STORE)
    body=await request.body()
    try:
        actor,account,stream=verify_headers(
            request.method,request.url.path,
            {k.lower():v for k,v in request.headers.items()},body)
        data=_payload(body)
        mailbox,upstream=account_source(database,actor,account)
    except (ShadowAuthError,HUB.MailHubAuthError,HUB.MailHubRegistryError,
            ShadowNotCommissioned,sqlite3.Error,OSError):
        # No account-existence or endpoint disclosure.
        return JSONResponse({"ok":False,"status":"not_authorized"},
                            status_code=401,headers=NO_STORE)
    if enabled is None:
        enabled=os.environ.get(ENABLED_ENV)=="1"
    if not enabled:
        return JSONResponse({"ok":False,"status":"shadow_not_commissioned"},
                            status_code=423,headers=NO_STORE)
    try:
        pin=ATTEST.load_pin(str(key_file),account)
        if pin is None or not ATTEST.signing_required(str(key_file),account):
            raise ATTEST.AttestationError("Missing mandatory account pin")
        async with httpx.AsyncClient(
                transport=transport,trust_env=False,
                timeout=httpx.Timeout(30.0),follow_redirects=False) as client:
            health=await client.get(upstream+"/health")
            if (health.status_code!=200 or
                    health.json().get("ok") is not True or
                    health.json().get("company_id")!="LANJING" or
                    health.json().get("mailbox_id")!=mailbox or
                    health.json().get("imap_attestation",{}).get("signing_ready") is not True or
                    health.json().get("imap_attestation",{}).get(
                        "challenge_required_for_signature") is not True):
                raise ATTEST.AttestationError("Physical mailbox identity invalid")
            source=await client.post(upstream+ROUTES[stream],json=data)
            if source.status_code!=200 or len(source.content)>MAX_RESULT:
                raise ATTEST.AttestationError("Physical signed IMAP unavailable")
            result=source.json()
        ATTEST.verify_scan(
            result,public_b64=pin,expected_account_id=account,
            expected_mailbox_id=mailbox,endpoint=ROUTES[stream],
            request_nonce=data["receipt_nonce"],folder="INBOX",
            after_uid=data["after_uid"])
    except (httpx.HTTPError,ValueError,TypeError,
            ATTEST.AttestationError,OSError,sqlite3.Error):
        return JSONResponse({"ok":False,"status":"signed_scan_unavailable"},
                            status_code=503,headers=NO_STORE)
    return JSONResponse(result,headers={
        **NO_STORE,"X-Lanjing-M722-Verified":"1"})
