"""M6-83: CRM *login* password changes, never personal IMAP/SMTP secrets.

4181 signed session only. Keychain stores passwords; SQLite contains only
session version increments and a redacted audit. No SMTP or customer writes.
"""
from __future__ import annotations
import hmac,json,os,pty,re,sqlite3,subprocess,sys,termios
import sqlite_connection_policy as SQLITE
from pathlib import Path
from urllib.parse import urlsplit
from fastapi import APIRouter,HTTPException,Request
from fastapi.responses import JSONResponse
import sales_auth_context as AUTH
import multi_sales_mail_admin_m677 as TOKENS

router=APIRouter(prefix="/api/login-password",tags=["crm-login-password"])
DB=(Path(__file__).resolve().parent/"data/lanjing_crm.db").resolve()
EMPLOYEE_SERVICE="com.lanjing.crm.pilot.login"
ADMIN_SERVICE="com.luoke.crm.gateway"

def _reply(data):
    return JSONResponse(data,headers={"Cache-Control":"no-store",
        "Pragma":"no-cache","Referrer-Policy":"no-referrer"})

def _db():
    path=Path(os.environ.get("CRM_DB",str(DB))).resolve()
    if path!=DB and os.environ.get("CRM_TEST_MODE")!="1":
        raise HTTPException(503,"CRM registry location mismatch")
    return path

def _actor(request):
    if getattr(request.state,"crm_gateway_user_verified",False) is not True:
        raise HTTPException(401,"CRM login required")
    uid=getattr(request.state,"crm_user_id",None)
    role=getattr(request.state,"crm_user_role",None)
    person=AUTH.lookup_user(str(_db()),user_id=uid) if uid else None
    if (not person or person["status"]!="active" or person["role"]!=role
            or role not in ("admin","sales")):
        raise HTTPException(403,"Inactive or invalid CRM session")
    return person

def _origin(request):
    try:
        origin=urlsplit(request.headers.get("origin",""))
        if (origin.scheme not in ("http","https")
                or origin.netloc.lower()!=request.headers.get("host","").lower()
                or origin.username or origin.password or origin.path
                or origin.query or origin.fragment
                or (origin.scheme=="http" and origin.hostname not in ("127.0.0.1","localhost"))):
            raise ValueError()
    except ValueError:raise HTTPException(403,"Same-origin browser required") from None
    if request.headers.get("sec-fetch-site") not in (None,"same-origin"):
        raise HTTPException(403,"Cross-site request denied")
    if request.headers.get("content-type","").split(";")[0].strip().lower()!="application/json":
        raise HTTPException(415,"JSON required")

async def _data(req,fields):
    raw=await req.body()
    if len(raw)>2400:raise HTTPException(413,"Request too large")
    try:
        d=json.loads(raw)
        if not isinstance(d,dict) or set(d)!=set(fields):raise ValueError()
        if any(not isinstance(v,str) or len(v)>200 for v in d.values()):raise ValueError()
    except (TypeError,ValueError):raise HTTPException(400,"Invalid password action") from None
    return d

def _csrf(actor,req):
    try:TOKENS.consume_token(actor["id"],req.headers.get("x-crm-login-csrf",""))
    except TOKENS.MailboxAdminRefused:
        raise HTTPException(403,"Action token expired") from None

def _valid_new(s,username,old=None):
    if (not 8<=len(s)<=128 or not 8<=len(s.encode("utf-8"))<=512
        or "\x00" in s or any(c in s for c in "\r\n")
        or s!=s.strip() or s.lower() in
         ("password","password123","12345678","123456789","1234567890","11111111","abcdefgh","qwerty123")
        or (old is not None and hmac.compare_digest(s,old))
        or username.lower()==s.lower()):
        raise HTTPException(400,"密码至少8位，不得使用简单密码或与旧密码相同")

def _service(person):
    if person["id"]=="usr_alex" and person["username"]=="alexli" and person["role"]=="admin":
        return ADMIN_SERVICE
    if person["role"]=="sales" and person["username"].endswith("@lanjingchemical.com"):
        return EMPLOYEE_SERVICE
    raise HTTPException(409,"Independent CRM login is not configured for this account")

def _read(person):
    from auth_gateway import _keychain_password
    try:return _keychain_password(person["username"],_service(person),allow_explicit=False)
    except (RuntimeError,OSError):raise HTTPException(503,"CRM login Keychain unavailable") from None

def _write(person,value,*,rotate):
    """security -w has no plaintext CLI argument; PTY has ECHO disabled."""
    if sys.platform!="darwin":raise RuntimeError("macOS Keychain required")
    cmd=["/usr/bin/security","add-generic-password",
         "-s",_service(person),"-a",person["username"],
         "-l","Lanjing CRM login - "+person["username"]]
    if rotate:cmd.append("-U")
    cmd.append("-w")
    master,slave=pty.openpty()
    proc=None
    try:
        cfg=termios.tcgetattr(slave)
        cfg[3] &= ~(termios.ECHO|termios.ECHONL)
        termios.tcsetattr(slave,termios.TCSANOW,cfg)
        proc=subprocess.Popen(cmd,stdin=slave,stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL,close_fds=True)
        os.write(master,value.encode("utf-8")+b"\n")
        if proc.wait(timeout=15)!=0:raise RuntimeError("Keychain update declined")
    except (OSError,subprocess.SubprocessError):
        if proc and proc.poll() is None:
            proc.kill();proc.wait(timeout=3)
        raise RuntimeError("Keychain update failed") from None
    finally:
        os.close(master);os.close(slave)

def _open_rw(timeout=20):
    from database_engine_config import selected_engine
    if selected_engine()=="postgresql":
        import db as CRM_DB
        return CRM_DB.get_conn()
    conn=SQLITE.open_connection(_db(),mode="rw",timeout=timeout,foreign_keys=True)
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _apply(subject,actor,new,prior,event):
    # Keychain change and audit must be reconciled. Never log credentials.
    db=_open_rw(timeout=20)
    try:
        SQLITE.begin_write(db)
        row=db.execute("SELECT session_version,status,username,role FROM crm_users WHERE id=?",
                       (subject["id"],)).fetchone()
        if row!=(subject["session_version"],"active",subject["username"],subject["role"]):
            raise HTTPException(409,"Account changed; refresh before retry")
        _write(subject,new,rotate=True)
        try:
            if not hmac.compare_digest(_read(subject),new):
                raise RuntimeError("Keychain write not verified")
            db.execute("UPDATE crm_users SET session_version=session_version+1 WHERE id=?",
                       (subject["id"],))
            db.execute("""INSERT INTO crm_sales_onboarding_audit
                 (id,actor_user_id,subject_user_id,mailbox_account_id,event_type,details_json)
                 VALUES (?,?,?,NULL,?,'{}')""",
                 (secrets.token_hex(16),actor["id"],subject["id"],event))
            db.commit()
        except Exception:
            db.rollback()
            try:_write(subject,prior,rotate=True)
            except Exception:pass
            raise
    except HTTPException: db.rollback();raise
    except Exception:
        db.rollback()
        raise HTTPException(503,"安全密码更新未完成，请重新核验登录状态") from None
    finally:db.close()

@router.get("/token")
def token(req:Request):
    actor=_actor(req)
    return _reply({"ok":True,"csrf":TOKENS.issue_token(actor["id"]),
                   "username":actor["username"],"role":actor["role"]})

@router.post("/change")
async def change(req:Request):
    actor=_actor(req);_origin(req)
    data=await _data(req,("old_password","new_password"))
    _csrf(actor,req)
    old=_read(actor)
    if not old or not hmac.compare_digest(data["old_password"],old):
        raise HTTPException(403,"旧密码不正确")
    _valid_new(data["new_password"],actor["username"],old)
    _apply(actor,actor,data["new_password"],old,"crm_login_password_changed_self")
    result=_reply({"ok":True,"relogin_required":True})
    result.delete_cookie("luoke_crm_session",path="/",secure=True,httponly=True,samesite="lax")
    return result

def _remove_new(person):
    """Rollback a newly created LOGIN Keychain item, never a mailbox password."""
    command=["/usr/bin/security","delete-generic-password",
             "-s",_service(person),"-a",person["username"]]
    result=subprocess.run(command,stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL,timeout=10,check=False)
    if result.returncode:
        raise RuntimeError("New CRM login credential cleanup failed")


@router.post("/admin-create-employee")
async def admin_create_employee(req:Request):
    """One admin action: company email + new CRM password => usable login.

    SQLite registration and Keychain login credential are never conflated with
    IMAP/SMTP credentials. Roll back both if either write/activation fails.
    No invitation, manual SQL, transport slot or automatic outbound grant.
    """
    actor=_actor(req);_origin(req)
    if actor["id"]!="usr_alex" or actor["role"]!="admin":
        raise HTTPException(403,"Administrator access required")
    data=await _data(req,("name","email","new_password"))
    _csrf(actor,req)
    import multi_sales_onboarding as ONBOARD
    email=data["email"].strip().lower()
    if (not email.endswith("@lanjingchemical.com") or
            email.count("@")!=1):
        raise HTTPException(422,"员工登录账号必须是澜晶企业邮箱")
    _valid_new(data["new_password"],email)
    db=_open_rw(timeout=25)
    subject=None
    keychain_created=False
    try:
        SQLITE.begin_write(db)
        # Distinct active identity + suspended mailbox are created in the same
        # transaction; no partially staged staff survives a Keychain failure.
        staged=ONBOARD.stage(db,actor_user_id=actor["id"],username=email,
                            display_name=data["name"],email=email)
        subject={"id":staged["user_id"],"username":email,"role":"sales"}
        _service(subject)
        if ONBOARD.keychain_password_present(email,service=EMPLOYEE_SERVICE):
            raise HTTPException(409,"该员工已有 CRM 登录凭据，不能覆盖或关联另一个身份")
        keychain_created=True
        _write(subject,data["new_password"],rotate=False)
        if not hmac.compare_digest(_read(subject),data["new_password"]):
            raise RuntimeError("Independent employee Keychain verification failed")
        activated=ONBOARD.activate_crm_only(
            db,actor_user_id=actor["id"],user_id=staged["user_id"],
            account_id=staged["mailbox_account_id"],
            confirmation="ACTIVATE CRM ONLY "+email,
            credential_checker=lambda value:value==email)
        if not activated.get("login_enabled") or activated.get("email_enabled"):
            raise RuntimeError("New employee login-only safety invariant failed")
        ONBOARD._audit(db,actor["id"],staged["user_id"],
                       staged["mailbox_account_id"],
                       "crm_admin_single_step_employee_created",
                       {"login_email":email,"email_enabled":False,
                        "whatsapp_enabled":False,"external_send":False})
        db.commit()
        keychain_created=False
    except HTTPException:
        db.rollback()
        raise
    except (ONBOARD.OnboardingError,sqlite3.IntegrityError) as exc:
        db.rollback()
        raise HTTPException(409,str(exc)) from None
    except Exception:
        db.rollback()
        raise HTTPException(503,"员工账号与独立登录凭据未能一起创建") from None
    finally:
        if keychain_created and subject is not None:
            try:_remove_new(subject)
            except Exception:pass
        db.close()
    return _reply({"ok":True,"user_id":staged["user_id"],"username":email,
                   "login_enabled":True,"status":"active",
                   "mailbox_registered":True,"email_enabled":False,
                   "whatsapp_enabled":False,"automatic_send_enabled":False,
                   "login_path":"/_auth/login","password_returned":False})


@router.post("/admin-initialize")
async def admin_initialize(req:Request):
    """First login for a staged employee, with all email/WA channels disabled."""
    actor=_actor(req);_origin(req)
    if actor["id"]!="usr_alex" or actor["role"]!="admin":
        raise HTTPException(403,"Administrator access required")
    data=await _data(req,("user_id","new_password"))
    _csrf(actor,req)
    subject=AUTH.lookup_user(str(_db()),user_id=data["user_id"])
    if (not subject or subject["role"]!="sales" or
            subject["status"]!="suspended" or subject["id"]==actor["id"]):
        raise HTTPException(409,"Only a staged sales employee can be initialized")
    _service(subject)
    _valid_new(data["new_password"],subject["username"])
    import multi_sales_onboarding as ONBOARD
    conn=_open_rw(timeout=20)
    should_cleanup=False
    try:
        SQLITE.begin_write(conn)
        user=conn.execute("SELECT username,status,role,session_version FROM crm_users WHERE id=?",
                          (subject["id"],)).fetchone()
        if user!=(subject["username"],"suspended","sales",subject["session_version"]):
            raise HTTPException(409,"Employee account changed; refresh")
        mailboxes=conn.execute("""
            SELECT c.id FROM channel_accounts c
            JOIN user_channel_bindings b ON b.account_id=c.id
            WHERE b.user_id=? AND b.permission='owner'
              AND c.company_id='LANJING' AND c.channel='email'
              AND lower(c.address_normalized)=?
        """,(subject["id"],subject["username"])).fetchall()
        if len(mailboxes)!=1:
            raise HTTPException(409,"Exclusive employee email binding required")
        # Existing credentials are not overwritten; the existing paused
        # employee must instead follow the explicit resume process.
        if ONBOARD.keychain_password_present(subject["username"],service=EMPLOYEE_SERVICE):
            raise HTTPException(409,"Employee already has a CRM login password")
        should_cleanup=True
        _write(subject,data["new_password"],rotate=False)
        if not hmac.compare_digest(_read(subject),data["new_password"]):
            raise RuntimeError("CRM password could not be verified in Keychain")
        outcome=ONBOARD.activate_crm_only(
            conn,actor_user_id=actor["id"],user_id=subject["id"],
            account_id=mailboxes[0][0],
            confirmation="ACTIVATE CRM ONLY "+subject["username"],
            credential_checker=lambda name:name==subject["username"])
        ONBOARD._audit(conn,actor["id"],subject["id"],mailboxes[0][0],
                       "crm_login_initial_password_created",{"email_enabled":False})
        conn.commit()
        should_cleanup=False
    except HTTPException:
        conn.rollback()
        raise
    except ONBOARD.OnboardingError as exc:
        conn.rollback()
        raise HTTPException(409,str(exc)) from None
    except Exception:
        conn.rollback()
        raise HTTPException(503,"CRM login initialization failed") from None
    finally:
        if should_cleanup:
            try:_remove_new(subject)
            except Exception:
                # No automatic fallback activation or sending if Keychain
                # cleanup fails; administrator must review before retry.
                pass
        conn.close()
    return _reply({"ok":True,"user_id":subject["id"],
                   "login_enabled":True,"email_enabled":False,
                   "whatsapp_enabled":False,"business_write_enabled":False})


@router.post("/admin-reset")
async def admin_reset(req:Request):
    actor=_actor(req);_origin(req)
    if actor["id"]!="usr_alex" or actor["role"]!="admin":
        raise HTTPException(403,"Administrator access required")
    data=await _data(req,("user_id","new_password"))
    _csrf(actor,req)
    subject=AUTH.lookup_user(str(_db()),user_id=data["user_id"])
    if (not subject or subject["role"]!="sales" or subject["status"]!="active"
        or subject["id"]==actor["id"]):
        raise HTTPException(403,"Only an active employee can be reset")
    old=_read(subject)
    _valid_new(data["new_password"],subject["username"],old)
    _apply(subject,actor,data["new_password"],old,"crm_login_password_reset_by_admin")
    return _reply({"ok":True,"subject_user_id":subject["id"],
                   "sessions_revoked":True,"mailbox_credentials_unchanged":True})
