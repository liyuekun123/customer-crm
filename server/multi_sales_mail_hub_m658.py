"""Account-keyed 4193 mail hub registry, owner-only and read-only.

This is a safe migration seam, NOT an outbound transport. It describes Alex,
Iris and future Lanjing mailboxes without importing process-global MAIL_USER,
reading credentials, opening IMAP/SMTP, creating queues or moving Alex's 4192
jobs. Any subsequent dispatcher must separately prove a *per-account* worker,
frozen human approval and sender-bound queue before enabling delivery.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import multi_sales_personal_job_receipt_m646 as RECEIPT

DOMAIN=b"lanjing.mail-hub.4193.account-status.m658.v1"
PREFIX="/_internal/mailboxes/"
SUFFIX="/status"
ALLOWED_SKEW=30
HUB_PORT=4193
IRIS="iris@lanjingchemical.com"
LEGACY_ALEX="alex@lanjingchemical.com"
IDS=re.compile(r"[A-Za-z0-9_-]{1,100}\Z")
USERS=re.compile(r"usr_[A-Za-z0-9_-]{1,100}\Z")
NO_STORE={"Cache-Control":"private, no-store","X-Content-Type-Options":"nosniff"}


class MailHubAuthError(ValueError):
    pass


class MailHubRegistryError(ValueError):
    pass


def target(account_id:str)->str:
    if not isinstance(account_id,str) or not IDS.fullmatch(account_id):
        raise MailHubAuthError("Invalid immutable mailbox account ID")
    return PREFIX+account_id+SUFFIX


def _key(key:bytes|None)->bytes:
    if key is not None:
        if not isinstance(key,bytes) or len(key)<32:
            raise MailHubAuthError("Invalid fixed-length signing key")
        base=key
    else:
        try:base=RECEIPT.keychain_key()
        except RECEIPT.ReceiptAuthError as exc:
            raise MailHubAuthError("Private transport key unavailable") from exc
    return hmac.new(base,DOMAIN,hashlib.sha256).digest()


def _mac(path:str,actor:str,stamp:int,secret:bytes)->str:
    account=path[len(PREFIX):-len(SUFFIX)] if (
        path.startswith(PREFIX) and path.endswith(SUFFIX)) else ""
    if path!=target(account) or not USERS.fullmatch(actor or ""):
        raise MailHubAuthError("Invalid account-scoped request")
    material="\n".join(("GET",path,actor,str(stamp))).encode("ascii")
    return hmac.new(secret,material,hashlib.sha256).hexdigest()


def signed_headers(account_id:str,actor:str,*,timestamp=None,key:bytes|None=None)->dict:
    path=target(account_id)
    stamp=int(time.time()) if timestamp is None else int(timestamp)
    return {"x-lanjing-hub-actor":actor,"x-lanjing-hub-time":str(stamp),
            "x-lanjing-hub-mac":_mac(path,actor,stamp,_key(key))}


def verify_headers(method:str,path:str,headers,*,now=None,key:bytes|None=None)->tuple[str,str]:
    if method!="GET" or not path.startswith(PREFIX) or not path.endswith(SUFFIX):
        raise MailHubAuthError("Only signed account status GET is supported")
    account_id=path[len(PREFIX):-len(SUFFIX)]
    if path!=target(account_id):
        raise MailHubAuthError("Invalid account status path")
    stamp_str=str(headers.get("x-lanjing-hub-time") or "")
    if not re.fullmatch(r"[0-9]{10,12}",stamp_str):
        raise MailHubAuthError("Invalid timestamp")
    stamp=int(stamp_str)
    if abs((int(time.time()) if now is None else int(now))-stamp)>ALLOWED_SKEW:
        raise MailHubAuthError("Expired authentication")
    actor=str(headers.get("x-lanjing-hub-actor") or "")
    expected=_mac(path,actor,stamp,_key(key))
    supplied=str(headers.get("x-lanjing-hub-mac") or "")
    if not hmac.compare_digest(supplied,expected):
        raise MailHubAuthError("Invalid authentication")
    return actor,account_id


def _mailbox(conn:sqlite3.Connection,actor:str,account_id:str)->dict:
    """No account list, cross-user inspection or ambiguous account bindings."""
    if not USERS.fullmatch(actor or "") or not IDS.fullmatch(account_id or ""):
        raise MailHubRegistryError("Unknown account")
    rows=conn.execute("""SELECT u.id owner_user_id,u.username,u.role,u.status user_status,
        c.id account_id,c.address_normalized email,c.enabled,
        c.verification_status,b.active binding_active,b.permission,
        p.status transport_status,p.transport_key
        FROM channel_accounts c
        JOIN user_channel_bindings b ON b.account_id=c.id
        JOIN crm_users u ON u.id=b.user_id
        LEFT JOIN mailbox_transport_profiles p ON p.mailbox_account_id=c.id
        WHERE c.id=? AND b.user_id=? AND c.company_id='LANJING'
        AND c.channel='email'""",(account_id,actor)).fetchall()
    if len(rows)!=1:
        raise MailHubRegistryError("Unknown or ambiguous owner mailbox")
    data=dict(rows[0])
    if (data["role"] not in ("admin","sales")
            or data["user_status"]!="active"
            or data["permission"]!="owner"
            or not data["binding_active"]):
        raise MailHubRegistryError("Account owner not authorized")
    email=str(data["email"] or "").strip().lower()
    if (not email or email!=data["email"]
            or len(email)>254 or email.count("@")!=1):
        raise MailHubRegistryError("Invalid sender identity")
    others=conn.execute("""SELECT count(*) FROM user_channel_bindings b
            JOIN crm_users u ON u.id=b.user_id
            WHERE b.account_id=? AND b.permission='owner'""",
        (account_id,)).fetchone()[0]
    if others!=1:
        raise MailHubRegistryError("Mailbox ownership is not unique")
    return data


def _slot(account_id:str,email:str)->str:
    """Stable nonsecret storage namespace; caller does NOT create that queue."""
    return hashlib.sha256(("LANJING|4193|"+account_id+"|"+email)
                          .encode("utf-8")).hexdigest()


def inspect(conn:sqlite3.Connection,actor:str,account_id:str,
            *,iris_source_running:bool=False)->dict:
    """Read-only shadow registration for EVERY formal employee including Alex.

    Alex is recognized as a future 4193 tenant while its production 4192
    route stays untouched. Iris's current dedicated worker stays compatible.
    Other accounts require their own separately provisioned worker.
    """
    data=_mailbox(conn,actor,account_id)
    email=data["email"]
    endpoint=str(data["transport_key"] or "")
    hub_endpoint="http://127.0.0.1:4193"
    status=("legacy_4192_not_migrated" if email==LEGACY_ALEX and
            endpoint!=hub_endpoint else
            "iris_compatibility_worker" if email==IRIS and
            endpoint==hub_endpoint and iris_source_running else
            "awaiting_isolated_mail_worker")
    return {"ok":True,"company_id":"LANJING","account_id":account_id,
        "mailbox_id":email,"owner_user_id":actor,
        "hub_port":HUB_PORT,"hub_registered":True,
        "queue_slot":_slot(account_id,email),
        "queue_isolated":True,
        "worker_running":bool(status=="iris_compatibility_worker"),
        "compatibility_mode":status,
        "current_transport_is_4193":endpoint==hub_endpoint,
        "migration_required":email==LEGACY_ALEX and endpoint!=hub_endpoint,
        # A shadow/readiness response must NEVER be usable as an SMTP grant.
        "outbound_enabled":False,"read_only":True,
        "can_approve":False,"can_schedule":False,"can_send":False,
        "real_mail_actions":0}


def inspect_readonly(database:Path,actor:str,account_id:str,
                     *,iris_source_running:bool=False)->dict:
    try:
        with closing(sqlite3.connect(Path(database).resolve().as_uri()+"?mode=ro",
                                    uri=True,timeout=5)) as conn:
            conn.row_factory=sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            return inspect(conn,actor,account_id,
                           iris_source_running=iris_source_running)
    except (sqlite3.Error,OSError) as exc:
        raise MailHubRegistryError("Mailbox registry unavailable") from exc
