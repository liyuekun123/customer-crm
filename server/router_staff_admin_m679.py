"""Staff management only uses the one canonical 4181 signed login session.
No second password prompt or local-only admin session.
"""
from __future__ import annotations

import os
import sqlite3
import sqlite_connection_policy as SQLITE
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

import auth_gateway as GATEWAY
import company_runtime_scope as SCOPE
import multi_sales_mail_admin_m677 as TOKEN
import multi_sales_onboarding as ONBOARD
import multi_sales_mail_hub_m658 as MAIL_HUB
import sales_auth_context as AUTH

router=APIRouter(prefix="/api/admin/staff", tags=["staff-admin"])
def _json(data,status=200):
    return JSONResponse(data,status_code=status,headers={
        "Cache-Control":"no-store","Pragma":"no-cache",
        "X-Content-Type-Options":"nosniff"})

def _database():
    if SCOPE.active_company()!="LANJING":
        raise HTTPException(403,"Wrong company workspace")
    from database_engine_config import selected_engine
    if selected_engine()=="postgresql":
        return Path("postgresql")
    p=Path(SCOPE.selected_db()).resolve()
    expected=(Path(__file__).resolve().parent/"data/lanjing_crm.db").resolve()
    if p!=expected and os.environ.get("CRM_TEST_MODE")!="1":
        raise HTTPException(503,"Formal CRM database mismatch")
    return p


def _open_ro(database, *, timeout=8):
    import database_access as DB_ACCESS
    return DB_ACCESS.open_readonly(database, timeout=timeout)


def _open_rw(database, *, timeout=20):
    from database_engine_config import selected_engine
    if selected_engine()=="postgresql":
        import db as CRM_DB
        return CRM_DB.get_conn()
    return SQLITE.open_connection(database,mode="rw",timeout=timeout,foreign_keys=True)

def _session(request):
    try:
        parsed=GATEWAY._read_multi_session(
            request.cookies.get(GATEWAY.DEFAULT_SESSION_COOKIE),
            secret=AUTH.shared_secret())
    except (AUTH.IdentityAssertionError,RuntimeError,OSError):
        return None
    if not parsed:return None
    uid,version,_expiry=parsed
    row=AUTH.lookup_user(str(_database()),user_id=uid)
    if (not row or row["status"]!="active" or row["role"]!="admin"
        or row["id"]!="usr_alex" or row["session_version"]!=version):
        return None
    return row

def _admin(request):
    person=_session(request)
    if person is None:raise HTTPException(401,"Administrator login required")
    return person

def _origin(request):
    actual=request.headers.get("host","")
    origin=request.headers.get("origin","")
    try:
        url=urlsplit(origin)
        if (url.scheme not in ("http","https") or not url.netloc
            or url.username or url.password or url.path or url.query or url.fragment
            or (url.scheme=="http" and url.hostname not in ("localhost","127.0.0.1"))):
            raise ValueError()
        browser_host=request.headers.get("x-forwarded-host") or actual
        if url.netloc.lower()!=browser_host.lower():raise ValueError()
    except ValueError:
        raise HTTPException(403,"Same-origin admin operation required") from None
    if request.headers.get("sec-fetch-site") not in (None,"same-origin"):
        raise HTTPException(403,"Cross-origin administration refused")
    if request.headers.get("content-type","").split(";")[0].strip().lower()!="application/json":
        raise HTTPException(415,"JSON required")

async def _payload(request,allowed):
    raw=await request.body()
    if len(raw)>3500:raise HTTPException(413,"Request too large")
    import json
    try:
        body=json.loads(raw)
        if not isinstance(body,dict) or set(body)!=set(allowed):
            raise ValueError()
        if any(not isinstance(x,str) or len(x)>320 for x in body.values()):
            raise ValueError()
        return body
    except (ValueError,TypeError):
        raise HTTPException(400,"Invalid employee request") from None

def _consume(request,actor):
    try: TOKEN.consume_token(actor,request.headers.get("x-crm-staff-csrf",""))
    except TOKEN.MailboxAdminRefused:
        raise HTTPException(403,"Action token expired") from None

def _list(db):
    with closing(_open_ro(db, timeout=8)) as conn:
        rows=conn.execute("""
            WITH ranked_email AS (
                SELECT b.user_id, a.id AS account_id, a.address_normalized,
                       a.enabled, COALESCE(p.status,'unconfigured') AS transport,
                       COALESCE(b.active,0) AS binding_active,
                       ROW_NUMBER() OVER (
                           PARTITION BY b.user_id
                           ORDER BY b.active DESC, b.is_default DESC, a.id
                       ) AS rank_for_user
                FROM user_channel_bindings b
                JOIN channel_accounts a ON a.id=b.account_id
                    AND a.company_id='LANJING' AND a.channel='email'
                LEFT JOIN mailbox_transport_profiles p
                    ON p.mailbox_account_id=a.id
                WHERE b.permission='owner'
            )
            SELECT u.id,u.username,u.display_name,u.role,u.status,
                   e.account_id,e.address_normalized,e.enabled,
                   COALESCE(e.transport,'unconfigured'),
                   COALESCE(e.binding_active,0)
            FROM crm_users u
            LEFT JOIN ranked_email e
                ON e.user_id=u.id AND e.rank_for_user=1
            WHERE u.role IN ('admin','sales')
            ORDER BY CASE WHEN u.role='admin' THEN 0 ELSE 1 END,u.username
        """).fetchall()
    return [{"user_id":r[0],"username":r[1],"name":r[2],"role":r[3],
             "status":r[4],"account_id":r[5],"email":r[6],
             "mail_enabled":bool(r[7]),"transport":r[8],
             "binding_active":bool(r[9]),
             # The original Alex 4192 sender is a separate live service.
             # Its 4193 shadow channel is deliberately disabled and its
             # missing transport profile must NOT be shown as disconnected.
             "mail_route":("legacy_4192" if r[0]=="usr_alex" and
                           r[6]==MAIL_HUB.LEGACY_ALEX and
                           r[5]=="mail_alex_lanjing" else
                           "independent_mailbox" if r[5] else "none"),
             "can_initialize":r[3]=="sales" and r[4]=="suspended" and
                 r[5] is not None and r[6]==r[1] and
                 r[8]=="unconfigured" and not r[7] and not r[9],
             "can_suspend":r[3]=="sales" and r[4]=="active",
             "can_resume":r[3]=="sales" and r[4]=="suspended" and r[8]!="unconfigured"}
            for r in rows]

@router.get("")
def list_staff(request:Request):
    admin=_admin(request)
    return _json({"ok":True,"items":_list(_database()),
        "csrf":TOKEN.issue_token(admin["id"])})


@router.get("/ownership-search")
def ownership_search(request:Request,q:str=""):
    _admin(request)
    term=q.strip()
    if len(term)<2 or len(term)>100:
        raise HTTPException(422,"请输入至少两个字符的客户名称或编号")
    import multi_sales_identity as ID
    with closing(_open_ro(_database(), timeout=10)) as conn:
        escaped=term.replace("%","\\%").replace("_","\\_")
        rows=conn.execute("""SELECT c.id,c.name,c.owner_user_id,u.display_name
            FROM customers c LEFT JOIN crm_users u ON u.id=c.owner_user_id
            WHERE c.name LIKE ? ESCAPE '\\' OR c.id LIKE ? ESCAPE '\\'
            ORDER BY c.name,c.id LIMIT 20""",
            ("%"+escaped+"%","%"+escaped+"%")).fetchall()
        items=[]
        for cid,name,owner,owner_name in rows:
            blockers=ID.handoff_blockers(conn,cid)
            items.append({"customer_id":cid,"name":name,
                "owner_user_id":owner,"owner_name":owner_name,
                "blocked":not blockers["safe"],"blocking_email":blockers["email"],
                "blocking_whatsapp":blockers["whatsapp"],
                "blocking_worker_tasks":blockers["worker_tasks"]})
    return _json({"ok":True,"items":items,"read_only":True})


@router.post("/transfer-customer")
async def transfer_customer_owner(request:Request):
    admin=_admin(request)
    _origin(request)
    data=await _payload(request,(
        "customer_id","to_user_id","expected_owner_user_id","reason"))
    _consume(request,admin["id"])
    import multi_sales_identity as ID
    with closing(_open_rw(_database(), timeout=20)) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            SQLITE.begin_write(conn)
            row=conn.execute("SELECT owner_user_id FROM customers WHERE id=?",
                             (data["customer_id"],)).fetchone()
            if not row:raise HTTPException(404,"客户不存在")
            if row[0]!=data["expected_owner_user_id"]:
                raise HTTPException(409,"客户归属已变化，请重新查询")
            target=conn.execute("SELECT role,status FROM crm_users WHERE id=?",
                                (data["to_user_id"],)).fetchone()
            if not target or tuple(target)!=("sales","active"):
                raise HTTPException(409,"只能转交给正常工作的员工账号")
            if len(data["reason"].strip())<4:
                raise HTTPException(422,"请填写至少4个字的转交原因")
            outcome=ID.transfer_customer(conn,data["customer_id"],
                to_user_id=data["to_user_id"],performed_by_user_id=admin["id"],
                reason=data["reason"].strip())
            conn.commit()
        except (ID.AssignmentError,sqlite3.IntegrityError) as exc:
            conn.rollback()
            raise HTTPException(409,str(exc)) from None
        except Exception:
            conn.rollback()
            raise
    return _json({"ok":True,**outcome,
        "customer_id":data["customer_id"],"sending_changed":False,
        "historical_email_unchanged":True})


@router.post("/add")
async def create_employee(request:Request):
    person=_admin(request);_origin(request)
    data=await _payload(request,("name","email"))
    _consume(request,person["id"])
    email=data["email"].strip().lower()
    if not email.endswith("@lanjingchemical.com") or email.count("@")!=1:
        raise HTTPException(422,"员工登录邮箱必须使用 @lanjingchemical.com")
    # Email is the sole login ID. Never share the administrator's identity.
    conn=_open_rw(_database(), timeout=15)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        SQLITE.begin_write(conn)
        result=ONBOARD.stage(conn,actor_user_id=person["id"],
                              username=email,display_name=data["name"],email=email)
        conn.commit()
    except (ONBOARD.OnboardingError,sqlite3.IntegrityError) as exc:
        conn.rollback()
        raise HTTPException(409,str(exc)) from None
    except Exception:
        conn.rollback();raise
    finally:conn.close()
    return _json({"ok":True,"user_id":result["user_id"],
                  "status":"suspended","email_enabled":False})

@router.post("/suspend")
async def suspend_employee(request:Request):
    person=_admin(request);_origin(request)
    data=await _payload(request,("user_id","confirmation"))
    _consume(request,person["id"])
    conn=_open_rw(_database(), timeout=15)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        SQLITE.begin_write(conn)
        result=ONBOARD.suspend_employee(conn,actor_user_id=person["id"],
                           user_id=data["user_id"],confirmation=data["confirmation"])
        conn.commit()
    except (ONBOARD.OnboardingError,sqlite3.IntegrityError) as exc:
        conn.rollback()
        raise HTTPException(409,str(exc)) from None
    except Exception:
        conn.rollback();raise
    finally:conn.close()
    return _json(result)

@router.post("/resume")
async def resume_employee(request:Request):
    person=_admin(request);_origin(request)
    data=await _payload(request,("user_id","confirmation"))
    _consume(request,person["id"])
    database=_database()
    def snapshot(conn):
        rows=conn.execute("""SELECT u.username,a.id,p.status,a.verification_status,
                   COALESCE(p.transport_key,''),COALESCE(b.active,0),u.session_version
                   FROM crm_users u JOIN user_channel_bindings b ON b.user_id=u.id
                   JOIN channel_accounts a ON a.id=b.account_id
                   LEFT JOIN mailbox_transport_profiles p ON p.mailbox_account_id=a.id
                   WHERE u.id=? AND u.status='suspended' AND u.role='sales'
                     AND a.company_id='LANJING' AND a.channel='email'
                   """,(data["user_id"],)).fetchall()
        if len(rows)!=1:
            raise ONBOARD.OnboardingError("Suspended employee mailbox not unique")
        return rows[0]
    try:
        with closing(_open_ro(database,timeout=15)) as preflight:
            before=snapshot(preflight)
        if not before:raise ONBOARD.OnboardingError("Suspended employee not found")
        username=before[0]
        if (data["confirmation"]!="RESUME "+username or username=="alexli"):
            raise ONBOARD.OnboardingError("Explicit employee approval required")
        # Keychain probe may block for 8 seconds. No SQLite connection or
        # writer reservation is held across this external operation.
        if not ONBOARD.keychain_password_present(username,service="com.lanjing.crm.pilot.login"):
            raise ONBOARD.OnboardingError("Employee CRM login credential not configured")
    except ONBOARD.OnboardingError as exc:
        raise HTTPException(409,str(exc)) from None
    conn=_open_rw(database, timeout=15)
    try:
        SQLITE.begin_write(conn)
        # Recheck both actor and exact target state after the external probe.
        ONBOARD._admin(conn,person["id"])
        actor=conn.execute("SELECT session_version FROM crm_users WHERE id=?",(person["id"],)).fetchone()
        if actor is None or actor[0]!=person["session_version"]:
            raise ONBOARD.OnboardingError("Administrator session changed during credential check")
        row=snapshot(conn)
        if row != before:
            raise ONBOARD.OnboardingError("Employee state changed during credential check")
        username,account,transport,verified,endpoint,binding_active,_version=row
        if (transport=="unconfigured" and verified=="unverified" and not endpoint
            and not binding_active):
            result=ONBOARD.activate_crm_only(
                conn,actor_user_id=person["id"],user_id=data["user_id"],
                account_id=account,confirmation="ACTIVATE CRM ONLY "+username,
                credential_checker=lambda name:True)
        else:
            # Previously activated identity. Reopen login only. The mailbox
            # remains disabled, and the binding stays inactive until independently
            # rechecked; do not re-activate old queued messages or sender jobs.
            current=conn.execute("SELECT enabled FROM channel_accounts WHERE id=?",(account,)).fetchone()
            if current is None or current[0]!=0 or binding_active:
                raise ONBOARD.OnboardingError("Employee mailbox must remain paused")
            updated=conn.execute("""UPDATE crm_users
                SET status='active',session_version=session_version+1
                WHERE id=? AND status='suspended' AND role='sales'""",
                (data["user_id"],)).rowcount
            if updated!=1:raise ONBOARD.OnboardingError("Employee state changed")
            ONBOARD._audit(conn,person["id"],data["user_id"],account,
                "crm_login_resumed_email_disabled",{"email_enabled":False})
            result={"ok":True,"user_id":data["user_id"],
                    "login_enabled":True,"email_enabled":False}
        conn.commit()
    except (ONBOARD.OnboardingError,sqlite3.IntegrityError) as exc:
        conn.rollback();raise HTTPException(409,str(exc)) from None
    except Exception:conn.rollback();raise
    finally:conn.close()
    return _json(result)
