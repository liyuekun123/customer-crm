"""Authenticated 4181 employee self-service mailbox credentials; never sends mail."""
from __future__ import annotations
import json
import os
import sqlite3
from pathlib import Path
from urllib.parse import urlsplit
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
import company_runtime_scope as SCOPE
import multi_sales_mail_admin_m677 as CORE
import multi_sales_smtp_settings_m736 as SMTP_SETTINGS
import multi_sales_smtp_auth_only_m738 as SMTP_AUTH
import multi_sales_smtp_auth_receipt_m740 as SMTP_RECEIPT
import multi_sales_mailbox_auth_supervisor as IMAP_AUTH_SUPERVISOR

router=APIRouter(prefix="/api/my/employee-mailbox",tags=["my-mailbox"])
WRITE_FLAG="CRM_EMPLOYEE_MAIL_ADMIN_ENABLED"
AUTH_FLAG="CRM_EMPLOYEE_MAIL_AUTH_PROBE_ENABLED"

def _response(data):
    return JSONResponse(data,headers={"Cache-Control":"no-store",
        "Pragma":"no-cache","Referrer-Policy":"no-referrer",
        "X-Content-Type-Options":"nosniff"})

def _identity(req):
    if getattr(req.state,"crm_gateway_user_verified",False) is not True:
        raise HTTPException(401,"Signed employee login required")
    actor=getattr(req.state,"crm_user_id",None)
    role=getattr(req.state,"crm_user_role",None)
    if SCOPE.active_company()!="LANJING" or role not in ("admin","sales") or not actor:
        raise HTTPException(403,"Employee identity unavailable")
    try:
        with sqlite3.connect(SCOPE.selected_db().resolve().as_uri()+"?mode=ro",
                             uri=True,timeout=5) as db:
            db.execute("PRAGMA query_only=ON")
            row=db.execute("SELECT role,status FROM crm_users WHERE id=?",(actor,)).fetchone()
    except sqlite3.Error:
        raise HTTPException(503,"Employee identity check unavailable") from None
    if row!=(role,"active"):
        raise HTTPException(403,"Employee session inactive")
    return actor

def _origin(req):
    try:
        p=urlsplit(req.headers.get("origin",""))
        host=req.headers.get("host","")
        if (p.scheme not in ("http","https") or not p.netloc
            or p.netloc.lower()!=host.lower() or p.username or p.password
            or p.path or p.query or p.fragment
            or (p.scheme=="http" and p.hostname not in ("127.0.0.1","localhost"))):
            raise ValueError()
    except ValueError:
        raise HTTPException(403,"Same-origin secure browser required") from None
    if req.headers.get("sec-fetch-site") not in (None,"same-origin"):
        raise HTTPException(403,"Cross-origin refused")
    if req.headers.get("content-type","").split(";")[0].strip().lower()!="application/json":
        raise HTTPException(415,"JSON required")

def _own_account(actor):
    db=SCOPE.selected_db()
    root=Path(__file__).resolve().parents[1]/"runtime"
    try:
        rows=[r for r in CORE.list_accounts(db,root) if r["owner_user_id"]==actor]
    except (sqlite3.Error,OSError):
        raise HTTPException(503,"Mailbox registry unavailable") from None
    if len(rows)!=1:
        return None
    row=dict(rows[0])
    if row["can_manage"]:
        try:
            spec=CORE.require_spec(db,root,row["account_id"])
            if spec.owner_user_id!=actor or spec.sender!=row["email"]:
                raise CORE.MailboxAdminRefused("Owner mismatch")
            row["credential"]=CORE.metadata_status(spec)
        except CORE.MailboxAdminRefused:
            row["can_manage"]=False
            row["credential"]="unavailable"
    return row

def _own_spec(actor):
    row=_own_account(actor)
    if not row or not row["can_manage"]:
        raise HTTPException(403,"Independent employee mailbox not ready")
    try:
        spec=CORE.require_spec(SCOPE.selected_db(),
            Path(__file__).resolve().parents[1]/"runtime",row["account_id"])
    except CORE.MailboxAdminRefused:
        raise HTTPException(403,"Mailbox identity unavailable") from None
    if spec.owner_user_id!=actor or spec.sender!=row["email"]:
        raise HTTPException(403,"Cross-account operation refused")
    return spec

def _token(actor,req):
    try: CORE.consume_token(actor,req.headers.get("x-mailbox-admin-csrf",""))
    except CORE.MailboxAdminRefused:
        raise HTTPException(403,"Action authorization expired") from None

def _smtp_owner_spec(actor):
    """Resolve only the unique current owner; never accept browser account ID."""
    db=SCOPE.selected_db()
    root=Path(__file__).resolve().parents[1]/"runtime"
    try:
        with sqlite3.connect(db.resolve().as_uri()+"?mode=ro",
                             uri=True,timeout=5) as con:
            con.execute("PRAGMA query_only=ON")
            rows=con.execute(
                """SELECT a.id FROM channel_accounts a
                   JOIN user_channel_bindings b ON b.account_id=a.id
                   JOIN crm_users u ON u.id=b.user_id
                   WHERE b.user_id=? AND b.permission='owner' AND b.active=1
                     AND u.status='active' AND a.company_id='LANJING'
                     AND a.channel='email'""",(actor,)).fetchall()
        if len(rows)!=1:
            raise SMTP_SETTINGS.SMTPSettingsRefused("Exactly one owner mailbox required")
        account=rows[0][0]
        spec=SMTP_SETTINGS.resolve_owner_spec(db,root,actor,account)
    except (SMTP_SETTINGS.SMTPSettingsRefused,sqlite3.Error,OSError):
        raise HTTPException(403,"Employee mailbox is not available") from None
    return db,root,account,spec


@router.get("/smtp-settings")
def smtp_settings(req:Request):
    actor=_identity(req)
    _db,root,_account,spec=_smtp_owner_spec(actor)
    try:state=SMTP_SETTINGS.view(root,spec)
    except SMTP_SETTINGS.SMTPSettingsRefused:
        raise HTTPException(503,"Private SMTP settings unavailable") from None
    proof=SMTP_RECEIPT.status(_db,root,actor,_account)
    return _response({**state,**proof,"csrf":CORE.issue_token(actor),
        "can_configure":True,
        "outbound_enabled_by_settings":False,
        "security_policy":"tls_required","supported_ports":[465,587]})


@router.post("/smtp-settings/save")
async def save_smtp_settings(req:Request):
    actor=_identity(req);_origin(req)
    raw=await req.body()
    if len(raw)>6800:
        raise HTTPException(413,"SMTP settings request too large")
    try:
        data=json.loads(raw)
        if not isinstance(data,dict):raise ValueError()
    except (ValueError,TypeError):
        raise HTTPException(400,"Invalid SMTP settings request") from None
    _token(actor,req)
    db,root,account,_=_smtp_owner_spec(actor)
    try:
        result=await run_in_threadpool(
            SMTP_SETTINGS.save,db,root,actor,account,data)
    except SMTP_SETTINGS.SMTPSettingsRefused as exc:
        # Never echo a submitted password, SMTP secret, or Keychain path.
        # These exact, authored error strings contain no user input. Distinct
        # failures let Alex/Iris understand whether an item was really saved.
        reasons={
            "Invalid SMTP settings fields":"SMTP 设置字段缺失或格式不符，请刷新后重试",
            "Invalid SMTP field type":"SMTP 端口或字段类型无效",
            "SMTP server must be a public DNS hostname":"SMTP 服务器地址无效，请填写域名（不要带 https://）",
            "Port, TLS mode or sender login not authorized":"SMTP 端口与加密方式不匹配，或登录邮箱不是本人邮箱",
            "SMTP settings changed; refresh first":"配置状态已改变，请刷新后再保存",
            "Invalid profile version":"配置版本无效，请刷新后再保存",
            "CRM encrypted credential vault unavailable":"CRM 加密凭证保险库不可用，未保存密码，请检查服务器私有存储权限",
            "Encrypted credential state changed; refresh first":"邮箱加密凭证状态已变化，请刷新后重新操作",
            "Existing credential required":"请先填写新的 SMTP 授权密码",
            "Credential mode invalid":"SMTP 凭证操作类型无效",
            "Invalid SMTP authorization password":"SMTP 授权密码无效，请检查是否为空或含换行",
            "External credential provider not authorized":"仅允许使用 CRM 独立加密凭证存储",
            "Private SMTP settings storage failed":"SMTP 本地配置文件写入失败，保存未完成",
            "Settings folder unavailable":"SMTP 配置目录不可写",
            "SMTP settings integrity unavailable":"SMTP 配置文件校验未通过，请联系管理员",
            "Mailbox owner changed":"账号归属已变化，请重新登录",
            "Mailbox owner changed during save":"保存过程中账号归属发生变化，请重新登录",
        }
        raise HTTPException(
            409,reasons.get(str(exc),"SMTP 配置未完成；未开启新邮箱发送，请检查设置后重试")) from None
    return _response(result)


@router.post("/smtp-settings/check")
async def check_smtp_settings(req:Request):
    actor=_identity(req);_origin(req)
    if await req.body()!=b'{"confirm":"metadata_only"}':
        raise HTTPException(400,"Explicit metadata-only check required")
    _token(actor,req)
    _db,root,_account,spec=_smtp_owner_spec(actor)
    try:state=await run_in_threadpool(SMTP_SETTINGS.view,root,spec)
    except SMTP_SETTINGS.SMTPSettingsRefused:
        raise HTTPException(503,"Private SMTP settings unavailable") from None
    proof=SMTP_RECEIPT.status(_db,root,actor,_account)
    return _response({**state,**proof})


@router.post("/imap-settings/verify-auth")
async def verify_imap_auth(req:Request):
    """Owner-only explicit IMAP AUTH request; production uncommissioned."""
    actor=_identity(req)
    _origin(req)
    if await req.body()!=b'{"confirm":"imap_auth_only"}':
        raise HTTPException(400,"Explicit IMAP AUTH-only confirmation required")
    _token(actor,req)
    db,root,account,spec=_smtp_owner_spec(actor)
    if os.environ.get("CRM_EMPLOYEE_IMAP_AUTH_PROBE_ENABLED")!="1":
        raise HTTPException(423,"IMAP AUTH worker not commissioned")
    # No synthetic-mode fallback: this is a production owner-only endpoint.
    # A separate reviewed production commissioning implementation is required.
    try:
        result=await run_in_threadpool(
            IMAP_AUTH_SUPERVISOR.auth_once,db,root,actor,account,production=True)
    except IMAP_AUTH_SUPERVISOR.AuthSupervisorDenied:
        raise HTTPException(423,"IMAP AUTH worker not commissioned") from None
    return _response(result)


@router.post("/smtp-settings/verify-auth")
async def verify_smtp_auth(req:Request):
    """Owner-click only: TLS-verified SMTP AUTH; never send or enable mail."""
    actor=_identity(req)
    _origin(req)
    raw=await req.body()
    if raw!=b'{"confirm":"smtp_auth_only"}':
        raise HTTPException(400,"Explicit AUTH-only confirmation required")
    _token(actor,req)
    db,root,account,_spec=_smtp_owner_spec(actor)
    try:
        result=await run_in_threadpool(
            SMTP_AUTH.verify_for_owner,db,root,actor,account)
    except SMTP_AUTH.SMTPAuthRefused as exc:
        # Only fixed internal result codes; never return smtplib exception
        # text which could contain SMTP server responses or secrets.
        messages={
            "already_running":"该邮箱正在验证，请等待本次结果",
            "rate_limited":"验证次数过多，请至少十分钟后重试",
            "smtp_not_configured":"请先保存本人 SMTP 设置和授权密码",
            "encrypted_password_unavailable":"CRM 加密凭证无法读取，请检查保险库状态",
            "account_changed":"邮箱归属发生变化，请重新登录",
            "settings_changed":"验证期间 SMTP 设置已变化，请重新检查配置",
            "dns_unavailable":"SMTP 域名解析失败，请核对服务器地址",
            "host_not_public":"SMTP 服务器解析到非公网地址，已拒绝连接",
            "secure_dns_unavailable":"检测到代理虚拟 DNS，但无法通过安全加密 DNS 获取真实公网地址；未连接 SMTP",
            "tls_certificate_invalid":"SMTP TLS 证书验证失败，未提交密码",
            "tls_or_auth_unavailable":"SMTP 服务器未提供安全的 TLS 或 AUTH",
            "tls_not_supported":"SMTP 服务器不支持 STARTTLS，未提交密码",
            "smtp_auth_not_supported":"服务器未提供 SMTP AUTH 登录功能",
            "authentication_rejected":"SMTP 服务器拒绝登录，请核对授权密码和账号",
            "connection_timed_out":"SMTP 连接超时，请检查网络或服务器端口",
            "smtp_connection_failed":"SMTP 连接或认证协商失败，请检查服务器设置",
            "smtp_protocol_error":"SMTP 服务器协议响应异常",
            "invalid_tls_configuration":"SMTP 加密方式和端口配置不匹配",
            "receipt_storage_unavailable":"SMTP 登录已执行，但认证记录无法安全保存；未发送邮件，请稍后重新验证",
        }
        raise HTTPException(
            429 if str(exc) in ("already_running","rate_limited") else 409,
            messages.get(str(exc),"SMTP AUTH 验证未通过，未发送邮件")) from None
    except SMTP_SETTINGS.SMTPSettingsRefused:
        raise HTTPException(
            409,"SMTP 配置未通过校验；请刷新后重试，未发送邮件") from None
    return _response(result)

@router.get('/workspace-inbox')
def workspace_inbox(req:Request,limit:int=20):
    """Unified owner inbox triage from CRM's existing durable inbound queue.

    This does not claim live IMAP synchronization. All records are scoped
    through the authenticated owner's unique account, never a client ID.
    """
    actor=_identity(req)
    _,_,account,spec=_smtp_owner_spec(actor)
    requested=max(1,min(int(limit),50))
    try:
        import multi_sales_inbound_review as REVIEWS
        with sqlite3.connect(SCOPE.selected_db().resolve().as_uri()+'?mode=ro',uri=True,timeout=5) as con:
            con.row_factory=sqlite3.Row
            con.execute('PRAGMA query_only=ON')
            items=[]
            for row in con.execute('''SELECT stream,folder,uidvalidity,uid,reason,
                              evidence_json,created_at FROM email_account_inbound_review
                              WHERE account_id=? AND status='needs_review'
                              ORDER BY created_at DESC,uid DESC LIMIT ?''',(account,requested)):
                record=dict(row)
                try:evidence=json.loads(record.pop('evidence_json') or '{}')
                except (TypeError,ValueError):evidence={}
                if REVIEWS.is_non_target_evidence(con,account,record['stream'],evidence):
                    continue
                record['subject']=str(evidence.get('subject') or '')[:180]
                record['from_addr']=str(evidence.get('from_addr') or '')[:180]
                record['account_id']=account
                items.append(record)
    except (sqlite3.Error,OSError):
        raise HTTPException(503,'Owner inbox review unavailable') from None
    return _response({'ok':True,'owner_user_id':actor,'account_id':account,
        'mailbox':spec.sender,'items':items,'source':'crm_inbound_review',
        'live_imap_sync':False,'read_only':True})

@router.get('/workspace-capabilities')
def workspace_capabilities(req:Request):
    """Owner-scoped truth for the unified 4193 employee mailbox UI.

    A capability is never advertised merely because its module exists.
    This endpoint performs no SMTP/IMAP access or database mutation.
    """
    actor=_identity(req)
    db,root,account,spec=_smtp_owner_spec(actor)
    try:
        settings=SMTP_SETTINGS.view(root,spec)
    except SMTP_SETTINGS.SMTPSettingsRefused:
        raise HTTPException(503,'Private mailbox configuration unavailable') from None
    return _response({
        'ok':True,'account_id':account,'mailbox':spec.sender,
        'owner_user_id':actor,'transport_port':4193,
        'smtp_credential_state':settings['credential'],
        'smtp_auth_test_available':os.environ.get(AUTH_FLAG)=='1',
        'imap_auth_test_available':os.environ.get('CRM_EMPLOYEE_IMAP_AUTH_PROBE_ENABLED')=='1',
        'inbox_sync_live':False,'unified_outbound_live':False,
        'threaded_reply_live':False,'draft_approval_live_on_4193':False,
        'scheduled_dispatch_live_on_4193':False,
        'cutover_4192_complete':False,
        'next_action':'complete_owner_scoped_inbound_and_outbound_cutover',
    })

@router.get("")
def status(req:Request):
    actor=_identity(req)
    return _response({"ok":True,"account":_own_account(actor),
        "can_configure":os.environ.get(WRITE_FLAG)=="1",
        "can_verify_connection":os.environ.get(AUTH_FLAG)=="1",
        "csrf":CORE.issue_token(actor),"outbound_enabled":False})

@router.post("/credential")
async def credential(req:Request):
    actor=_identity(req);_origin(req)
    if os.environ.get(WRITE_FLAG)!="1":
        raise HTTPException(423,"Personal mailbox configuration disabled")
    raw=await req.body()
    if len(raw)>7000:raise HTTPException(413,"Request too large")
    try:
        data=json.loads(raw)
        if (not isinstance(data,dict) or set(data)!={"password","mode"}
            or data.get("mode") not in ("create","replace")
            or not isinstance(data.get("password"),str)
            or len(data["password"].encode("utf-8"))>4096):
            raise ValueError()
    except (ValueError,TypeError):
        raise HTTPException(400,"Invalid credential request") from None
    _token(actor,req)
    spec=_own_spec(actor)
    old=CORE.metadata_status(spec)
    if old=="unavailable" or (old=="present")!=(data["mode"]=="replace"):
        raise HTTPException(409,"Credential state changed; refresh")
    try: CORE.store_keychain_password(spec,data["password"],rotate=data["mode"]=="replace")
    except CORE.MailboxAdminRefused:
        raise HTTPException(503,"Secure storage failed") from None
    if CORE.metadata_status(spec)!="present":
        raise HTTPException(503,"Stored credential cannot be verified")
    if _own_spec(actor)!=spec:
        raise HTTPException(409,"Mailbox binding changed")
    return _response({"ok":True,"credential":"present","authenticated":False,"outbound_enabled":False})

@router.post("/check")
async def check(req:Request):
    actor=_identity(req);_origin(req);_token(actor,req)
    spec=_own_spec(actor)
    return _response({"ok":True,"credential":CORE.metadata_status(spec),
        "imap_authentication":"not_tested","smtp_authentication":"not_tested",
        "outbound_enabled":False})

@router.post("/authenticate")
async def authenticate(req:Request):
    actor=_identity(req);_origin(req)
    if os.environ.get(AUTH_FLAG)!="1":
        raise HTTPException(423,"AUTH-only diagnostics disabled")
    if await req.body()!=b'{"confirm":"auth_only"}':
        raise HTTPException(400,"Explicit confirmation required")
    _token(actor,req)
    spec=_own_spec(actor)
    if CORE.metadata_status(spec)!="present":
        raise HTTPException(409,"Personal credential missing")
    result=CORE.auth_only_check(spec)
    return _response({**result,"outbound_enabled":False,"can_send":False})

@router.post("/disconnect")
async def disconnect(req:Request):
    actor=_identity(req);_origin(req)
    if os.environ.get(WRITE_FLAG)!="1":
        raise HTTPException(423,"Personal configuration disabled")
    if await req.body()!=b'{"confirm":"disconnect"}':
        raise HTTPException(400,"Explicit confirmation required")
    _token(actor,req)
    spec=_own_spec(actor)
    if CORE.metadata_status(spec)!="present":
        raise HTTPException(409,"Credential missing")
    try: CORE.disable_keychain_credential(spec)
    except CORE.MailboxAdminRefused:
        raise HTTPException(503,"Secure disconnect failed") from None
    if CORE.metadata_status(spec)!="missing":
        raise HTTPException(503,"Disconnect could not be verified")
    return _response({"ok":True,"credential":"missing","outbound_enabled":False})
