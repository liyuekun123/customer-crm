"""M6-78: verified administrator may read employee mailbox STATUS only.

All former cross-employee credential mutation routes are denied. Employees
manage their own Keychain items via the separate signed 4181 self-service API.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sqlite_connection_policy as SQLITE
from contextlib import closing
import subprocess
import sys
import threading
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter,HTTPException,Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

import company_runtime_scope as SCOPE
import multi_sales_mail_admin_m677 as CORE
import multi_sales_mail_hub_commission_m670 as COMMISSION
import multi_sales_admin_mailbox_m701 as ADMIN_SETUP
import multi_sales_admin_employee_runtime_m703 as EMPLOYEE_RUNTIME

router=APIRouter(prefix="/api/admin/employee-mailboxes",
                 tags=["admin-employee-email"])
WRITE_FLAG="CRM_EMPLOYEE_MAIL_ADMIN_ENABLED"
_read_only_connect_lock=threading.Lock()

def _admin(request):
    # Never trust a user-created role header. Only the authenticated gateway
    # middleware may set this server-side attribute after cookie validation.
    if (getattr(request.state,"crm_gateway_admin_verified",False) is not True
        or SCOPE.active_company()!="LANJING"
        or getattr(request.state,"crm_user_role",None)!="admin"):
        raise HTTPException(403,"Verified administrator required")
    actor=getattr(request.state,"crm_user_id",None)
    if not actor:
        raise HTTPException(401,"Verified administrator required")
    db=SCOPE.selected_db()
    try:
        with closing(SQLITE.read_only(db.resolve(), timeout=5)) as conn:
            conn.execute("PRAGMA query_only=ON")
            row=conn.execute("SELECT role,status FROM crm_users WHERE id=?",
                             (actor,)).fetchone()
    except sqlite3.Error:
        raise HTTPException(503,"Administrator verification unavailable") from None
    if row!=("admin","active"):
        raise HTTPException(403,"Administrator session is inactive")
    return actor

def _same_origin(request):
    origin=request.headers.get("origin","")
    forwarded=request.headers.get("x-forwarded-host","")
    host=(request.headers.get("host","") if
          getattr(request.state,"crm_gateway_admin_verified",False)
          else (forwarded or request.headers.get("host","")))
    try:
        parsed=urlsplit(origin)
        if (parsed.scheme not in ("https","http") or
            not parsed.netloc or parsed.path or parsed.query or
            parsed.fragment or parsed.username or parsed.password or
            parsed.netloc.lower()!=host.lower() or
            (parsed.scheme!="https" and
             parsed.hostname not in ("localhost","127.0.0.1"))):
            raise ValueError()
    except ValueError:
        raise HTTPException(403,"Same-origin browser required") from None
    if request.headers.get("sec-fetch-site") not in (None,"same-origin"):
        raise HTTPException(403,"Cross-origin requests prohibited")
    if request.headers.get("content-type","").split(";")[0].strip().lower()!="application/json":
        raise HTTPException(415,"JSON content required")

def _json_no_store(value,status=200):
    return JSONResponse(value,status_code=status,
                        headers={"Cache-Control":"no-store",
                                 "Pragma":"no-cache",
                                 "Referrer-Policy":"no-referrer"})

@router.get("")
def list_employee_mailboxes(request:Request):
    actor=_admin(request)
    db=SCOPE.selected_db()
    root=Path(__file__).resolve().parents[1]/"runtime"
    rows=CORE.list_accounts(db,root)
    # No secret or internal Keychain service name leaves backend.
    for row in rows:
        if row["can_manage"]:
            try:
                spec=CORE.require_spec(db,root,row["account_id"])
                row["credential"]=CORE.metadata_status(spec)
            except CORE.MailboxAdminRefused:
                row["can_manage"]=False
                row["credential"]="unavailable"
    # Administrator can inspect only metadata, not employee credentials.
    return _json_no_store({"ok":True,"accounts":rows,
        "can_configure":False,"can_verify_connection":False,
        "real_send_enabled_by_this_feature":False,
        "connection_verification":"employee_self_service"})

def _setup_spec(account_id):
    try:
        return ADMIN_SETUP.staged_spec(
            SCOPE.selected_db(),Path(__file__).resolve().parents[1]/"runtime",
            account_id,allow_enrolled=True)
    except ADMIN_SETUP.AdminMailboxError:
        raise HTTPException(403,"Not an unconfigured employee mailbox") from None


def _setup_token(request,actor):
    try:CORE.consume_token(actor,request.headers.get("x-mailbox-admin-csrf",""))
    except CORE.MailboxAdminRefused:
        raise HTTPException(403,"Action token expired") from None


def _auth_probe(spec):
    worker=Path(__file__).resolve().parents[1]/"scripts/m701_admin_mailbox_auth_probe.py"
    env={k:v for k,v in os.environ.items() if k not in (
        "MAIL_PASS","MAIL_USER","QUEUE_DB","SMTP_PASSWORD",
        "IMAP_PASSWORD","CRM_GATEWAY_PASSWORD","CRM_GATEWAY_SESSION_SECRET")}
    try:
        result=subprocess.run([sys.executable,str(worker),spec.account_id],
            cwd=str(worker.parent.parent),env=env,check=False,
            stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=55)
        if len(result.stdout)>1400:raise ValueError()
        data=json.loads(result.stdout)
        return (result.returncode==0 and isinstance(data,dict)
            and data.get("ok") is True
            and data.get("imap_authenticated") is True
            and data.get("smtp_authenticated") is True
            and data.get("outbound_enabled") is False)
    except (ValueError,TypeError,subprocess.SubprocessError,OSError):
        return False


async def _setup_data(request,fields):
    raw=await request.body()
    if len(raw)>5400:raise HTTPException(413,"Request too large")
    try:
        data=json.loads(raw)
        if not isinstance(data,dict) or set(data)!=set(fields):
            raise ValueError()
        if any(not isinstance(x,str) for x in data.values()):
            raise ValueError()
    except (ValueError,TypeError):
        raise HTTPException(400,"Invalid setup request") from None
    return data


@router.get("/staged")
def staged_mailboxes(request:Request):
    actor=_admin(request)
    return _json_no_store({"ok":True,
        "items":ADMIN_SETUP.list_staged(SCOPE.selected_db(),
                                       Path(__file__).resolve().parents[1]/"runtime"),
        "csrf":CORE.issue_token(actor),
        "can_configure":os.environ.get(WRITE_FLAG)=="1",
        "outbound_enabled":False})


@router.post("/{account_id}/credential")
async def configure_staged_mailbox(request:Request,account_id:str):
    actor=_admin(request)
    _same_origin(request)
    spec=_setup_spec(account_id)
    if os.environ.get(WRITE_FLAG)!="1":
        raise HTTPException(423,"Mailbox configuration unavailable")
    data=await _setup_data(request,("password","mode"))
    _setup_token(request,actor)
    if (data["mode"] not in ("create","replace")
        or not 1<=len(data["password"])<=1024):
        raise HTTPException(400,"Mailbox configuration invalid")
    previous=CORE.metadata_status(spec)
    if previous=="unavailable" or (previous=="present")!=(data["mode"]=="replace"):
        raise HTTPException(409,"Mailbox credential state changed")
    try:
        CORE.store_keychain_password(spec,data["password"],
                                     rotate=data["mode"]=="replace")
    except CORE.MailboxAdminRefused:
        raise HTTPException(503,"Secure mailbox storage failed") from None
    if CORE.metadata_status(spec)!="present" or _setup_spec(account_id)!=spec:
        raise HTTPException(409,"Mailbox binding changed during configuration")
    return _json_no_store({"ok":True,"mailbox":spec.sender,
        "credential":"present","authenticated":False,
        "outbound_enabled":False,"can_send":False})


@router.post("/{account_id}/authenticate")
async def authenticate_staged_mailbox(request:Request,account_id:str):
    actor=_admin(request)
    _same_origin(request)
    if os.environ.get("CRM_EMPLOYEE_MAIL_AUTH_PROBE_ENABLED")!="1":
        raise HTTPException(423,"Authentication diagnostics disabled")
    data=await _setup_data(request,("confirm",))
    _setup_token(request,actor)
    if data["confirm"]!="auth_only":
        raise HTTPException(400,"Explicit AUTH-only confirmation required")
    spec=_setup_spec(account_id)
    if CORE.metadata_status(spec)!="present":
        raise HTTPException(409,"Employee mailbox credential missing")
    valid=await run_in_threadpool(_auth_probe,spec)
    if _setup_spec(account_id)!=spec:
        raise HTTPException(409,"Mailbox binding changed during authentication")
    return _json_no_store({"ok":valid,"imap_authenticated":valid,
        "smtp_authenticated":valid,"outbound_enabled":False,
        "can_send":False,"messages_sent":0})


@router.post("/{account_id}/connect-readonly")
async def connect_employee_inbound(request:Request,account_id:str):
    actor=_admin(request)
    _same_origin(request)
    if os.environ.get("CRM_EMPLOYEE_GENERIC_IMAP_CONNECT_ENABLED")!="1":
        raise HTTPException(423,"Employee read-only worker setup disabled")
    data=await _setup_data(request,("confirm",))
    _setup_token(request,actor)
    if data["confirm"]!="connect_readonly":
        raise HTTPException(400,"Explicit read-only commissioning required")
    if not _read_only_connect_lock.acquire(blocking=False):
        raise HTTPException(409,"Another mailbox setup is already running")
    try:
        spec=_setup_spec(account_id)
        if CORE.metadata_status(spec)!="present":
            raise HTTPException(409,"Employee mailbox credential missing")
        if not await run_in_threadpool(_auth_probe,spec):
            raise HTTPException(409,"Employee IMAP / SMTP identity check failed")
        if _setup_spec(account_id)!=spec:
            raise HTTPException(409,"Employee mailbox changed during verification")
        root=Path(__file__).resolve().parents[1]
        outcome=await run_in_threadpool(EMPLOYEE_RUNTIME.connect_readonly,
            SCOPE.selected_db(),root/"runtime",
            Path.home()/"Library/LaunchAgents",
            account_id,admin_actor=actor,auth_verified=True)
        return _json_no_store(outcome)
    except (EMPLOYEE_RUNTIME.WorkerSetupError,ADMIN_SETUP.AdminMailboxError) as exc:
        raise HTTPException(409,str(exc)) from None
    finally:
        _read_only_connect_lock.release()


@router.post("/{account_id}/{action}")
async def administrator_mailbox_write_forbidden(request:Request,account_id:str,action:str):
    _admin(request)
    raise HTTPException(403,"Employee credentials are self-managed")
