"""M6-85 one-time employee first-login invitations; no email / WhatsApp send.

Secret is revealed once to the signed administrator, delivered by the
administrator through an independently trusted channel, and submitted by the
employee over HTTPS as a POST body (never a token-bearing URL). Only the
sha256 digest is stored; expiry/revocation/consumption are transactional.
"""
from __future__ import annotations

import hashlib
import html
import hmac
import os
import secrets
import sqlite3
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, parse_qs

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

import multi_sales_onboarding as ONBOARD
import router_login_password_m683 as PASSWORD
import sales_auth_context as AUTH

router=APIRouter(tags=["employee-invitations"])
TOKEN_LIFETIME=24*3600
_attempts=defaultdict(list)

_SCHEMA="""CREATE TABLE IF NOT EXISTS crm_employee_invitation (
    id TEXT PRIMARY KEY,
    subject_user_id TEXT NOT NULL REFERENCES crm_users(id),
    created_by_user_id TEXT NOT NULL REFERENCES crm_users(id),
    token_sha256 TEXT NOT NULL UNIQUE,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    used_at INTEGER,
    revoked_at INTEGER
)"""

def _connect():
    from database_engine_config import selected_engine
    if selected_engine()=="postgresql":
        import db as CRM_DB
        return CRM_DB.get_conn()
    db=sqlite3.connect(PASSWORD._db(),timeout=20)
    db.execute("PRAGMA foreign_keys=ON")
    return db

def _ready(db, uid):
    rows=db.execute("""SELECT u.id,u.username,u.role,u.status,u.session_version,
                         a.id,a.address_normalized,a.enabled,a.verification_status,
                         b.active,COALESCE(p.status,'unconfigured'),COALESCE(p.transport_key,'')
                       FROM crm_users u
                       JOIN user_channel_bindings b ON b.user_id=u.id
                           AND b.permission='owner'
                       JOIN channel_accounts a ON a.id=b.account_id
                           AND a.channel='email' AND a.company_id='LANJING'
                       LEFT JOIN mailbox_transport_profiles p ON p.mailbox_account_id=a.id
                       WHERE u.id=?""",(uid,)).fetchall()
    if len(rows)!=1:raise HTTPException(409,"独立员工邮箱归属不完整")
    r=rows[0]
    if (r[2]!="sales" or r[3]!="suspended" or r[1]!=r[6]
            or r[7]!=0 or r[8]!="unverified" or r[9]!=0
            or r[10]!="unconfigured" or r[11]):
        raise HTTPException(409,"员工账号不处于首次激活状态")
    if db.execute("""SELECT 1 FROM user_channel_bindings b
            JOIN channel_accounts a ON a.id=b.account_id
            WHERE b.user_id=? AND (b.active=1 OR a.enabled=1) LIMIT 1""",
                  (uid,)).fetchone():
        raise HTTPException(409,"账号存在已启用通信通道")
    return {"id":r[0],"username":r[1],"role":r[2],"status":r[3],
            "session_version":r[4],"mailbox_account_id":r[5]}

def _public_headers():
    return {"Cache-Control":"no-store", "Pragma":"no-cache",
            "Referrer-Policy":"no-referrer","X-Content-Type-Options":"nosniff",
            "X-Frame-Options":"DENY",
            "Content-Security-Policy":"default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"}

def _html(error="",success=False):
    title="首次登录已激活" if success else "激活员工 CRM 登录"
    field=("" if success else """<form method="post" action="/_auth/activate">
    <label for="code">一次性激活码</label>
    <input id="code" name="code" autocomplete="one-time-code" required maxlength="256">
    <label for="password">设置 CRM 登录密码</label>
    <input id="password" type="password" name="password" autocomplete="new-password" required minlength="8" maxlength="128">
    <label for="confirm">再次确认密码</label>
    <input id="confirm" type="password" name="confirm" autocomplete="new-password" required minlength="8" maxlength="128">
    <button type="submit">激活并设置密码</button></form>""")
    status=('账号已激活。请返回登录页使用企业邮箱前缀和刚设置的密码登录。'
            if success else '向管理员取得一次性激活码；激活仅开通 CRM 登录，不会开启邮箱或 WhatsApp 发信。')
    err=f'<p class="error" role="alert">{html.escape(error)}</p>' if error else ""
    back='<p><a href="/_auth/login">返回登录</a></p>' if success else ""
    markup=f"""<!doctype html><html lang="zh-CN"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title} · 澜晶 CRM</title>
<style>
*{{box-sizing:border-box}}
body{{font:15px/1.5 -apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif;background:#0f1115;color:#e6e9ee;display:grid;place-items:center;min-height:100vh;margin:0;padding:24px}}
main{{width:min(430px,100%);background:#161a21;border:1px solid #2a313c;padding:28px;border-radius:18px}}
label{{display:block;margin:12px 0 5px;font-size:13px;color:#aeb7c5}}
input{{width:100%;border-radius:9px;padding:12px;background:#10141a;border:1px solid #364152;color:white;font:inherit}}
button{{width:100%;margin-top:20px;border:0;background:#4a90e2;border-radius:9px;padding:12px;color:white;font-weight:650;font-size:15px}}
p{{color:#a5afbd}}a{{color:#8eb9fd}}.error{{color:#ffb5ae}}
</style></head><body><main><h1>{title}</h1><p>{status}</p>{err}{field}{back}</main></body></html>"""
    return HTMLResponse(markup,headers=_public_headers())

@router.post("/api/login-password/invite")
async def issue_invite(req:Request):
    actor=PASSWORD._actor(req)
    PASSWORD._origin(req)
    if actor["id"]!="usr_alex" or actor["role"]!="admin":
        raise HTTPException(403,"管理员权限不足")
    data=await PASSWORD._data(req,("user_id",))
    PASSWORD._csrf(actor,req)
    db=_connect()
    try:
        db.execute("BEGIN IMMEDIATE")
        ONBOARD._admin(db,actor["id"])
        person=_ready(db,data["user_id"])
        if ONBOARD.keychain_password_present(person["username"],
                                             service=PASSWORD.EMPLOYEE_SERVICE):
            raise HTTPException(409,"该员工已经存在登录凭据，不能重新首次激活")
        import database_access as DB_ACCESS
        if not DB_ACCESS.table_exists(db,"crm_employee_invitation"):
            db.execute(_SCHEMA)
        now=int(time.time())
        db.execute("""UPDATE crm_employee_invitation SET revoked_at=?
                      WHERE subject_user_id=? AND used_at IS NULL
                        AND revoked_at IS NULL""",(now,person["id"]))
        secret=secrets.token_urlsafe(32)
        hashvalue=hashlib.sha256(secret.encode("ascii")).hexdigest()
        db.execute("""INSERT INTO crm_employee_invitation
                      (id,subject_user_id,created_by_user_id,token_sha256,created_at,expires_at)
                      VALUES(?,?,?,?,?,?)""",
                   (secrets.token_hex(16),person["id"],actor["id"],hashvalue,now,now+TOKEN_LIFETIME))
        ONBOARD._audit(db,actor["id"],person["id"],person["mailbox_account_id"],
                       "crm_login_invitation_issued",{"expires_in_hours":24})
        db.commit()
    except HTTPException:
        db.rollback();raise
    except (sqlite3.Error,ONBOARD.OnboardingError):
        db.rollback()
        raise HTTPException(503,"激活码创建失败") from None
    finally:db.close()
    # The client must never include secret in a query string; relay via a trusted
    # separate channel. We intentionally do not send email from engineering UI.
    return PASSWORD._reply({"ok":True,"user_id":person["id"],"activation_code":secret,
        "expires_at":now+TOKEN_LIFETIME,"activation_path":"/_auth/activate",
        "one_time_only":True,"email_enabled":False,"whatsapp_enabled":False})

@router.get("/_auth/activate")
async def activation_form(request:Request):
    return _html()

@router.post("/_auth/activate")
async def activate(request:Request):
    origin=request.headers.get("origin","")
    try:
        u=urlsplit(origin)
        if (u.scheme not in ("http","https") or u.netloc.lower()!=request.headers.get("host","").lower()
                or u.username or u.password or u.path or u.query or u.fragment
                or (u.scheme=="http" and u.hostname not in ("127.0.0.1","localhost"))):
            raise ValueError()
    except ValueError:return _html("请从安全的 CRM 激活页面提交")
    remote=request.client.host if request.client else "unknown"
    now=time.monotonic()
    record=[x for x in _attempts[remote] if now-x<600]
    if len(record)>=15:return _html("尝试次数过多，请稍后重试")
    record.append(now);_attempts[remote]=record
    raw=await request.body()
    if (len(raw)>2100 or request.headers.get("content-type","").split(";")[0].lower()
             != "application/x-www-form-urlencoded"):
        return _html("提交内容无效")
    try:
        data=parse_qs(raw.decode("utf-8"),strict_parsing=True)
        if set(data)!={"code","password","confirm"}:
            raise ValueError()
        secret,password,confirm=(data[x][0] for x in ("code","password","confirm"))
        if len(secret)>256 or len(password)>128 or len(confirm)>128 or password!=confirm:
            raise ValueError()
    except (ValueError,UnicodeError,KeyError,IndexError):
        return _html("激活码或密码确认无效")
    if not (len(secret)>=32 and len(secret)<=256):
        return _html("激活码错误或已经失效")
    hashed=hashlib.sha256(secret.encode("utf-8")).hexdigest()
    db=_connect()
    subject=None
    secret_written=False
    try:
        db.execute("BEGIN IMMEDIATE")
        # The table is created by an authenticated admin invitation request,
        # not by anonymous users.
        import database_access as DB_ACCESS
        table_exists=DB_ACCESS.table_exists(db,"crm_employee_invitation")
        if not table_exists:raise ValueError("no invitation")
        invitation=db.execute("""SELECT id,subject_user_id,created_by_user_id,expires_at
              FROM crm_employee_invitation
              WHERE token_sha256=? AND used_at IS NULL AND revoked_at IS NULL""",
              (hashed,)).fetchone()
        if not invitation or invitation[3]<=int(time.time()):raise ValueError("expired invitation")
        invitation_id,uid,admin_id,_=invitation
        ONBOARD._admin(db,admin_id)
        subject=_ready(db,uid)
        PASSWORD._valid_new(password,subject["username"])
        if ONBOARD.keychain_password_present(subject["username"],service=PASSWORD.EMPLOYEE_SERVICE):
            raise ValueError("already configured")
        secret_written=True
        PASSWORD._write(subject,password,rotate=False)
        if not hmac.compare_digest(PASSWORD._read(subject),password):
            raise RuntimeError("Keychain verification failed")
        outcome=ONBOARD.activate_crm_only(db,actor_user_id=admin_id,
                    user_id=subject["id"],account_id=subject["mailbox_account_id"],
                    confirmation="ACTIVATE CRM ONLY "+subject["username"],
                    credential_checker=lambda username:username==subject["username"])
        if not outcome.get("login_enabled") or outcome.get("email_enabled"):
            raise RuntimeError("activation safety invariant")
        db.execute("""UPDATE crm_employee_invitation SET used_at=?
                      WHERE id=? AND used_at IS NULL""",
                   (int(time.time()),invitation_id))
        ONBOARD._audit(db,admin_id,uid,subject["mailbox_account_id"],
                       "crm_login_invitation_redeemed",{"channels_remain_disabled":True})
        db.commit()
        secret_written=False
    except Exception:
        db.rollback()
        return _html("激活码无效、过期或账号尚未准备好")
    finally:
        if secret_written and subject:
            try:PASSWORD._remove_new(subject)
            except Exception:pass
        db.close()
    return _html(success=True)
