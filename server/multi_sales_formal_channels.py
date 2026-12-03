"""M6-26 independent channel configuration, without granting send authority.

Email profile can be linked for personal signature editing before the private
MCP is installed. WhatsApp phone is registered as DISABLED and unverified;
neither operation creates a transport token or sends business communications.
"""
from __future__ import annotations
import sqlite3
import sqlite_connection_policy as SQLITE
from contextlib import closing
import uuid
import os
from pathlib import Path
import httpx
from fastapi import HTTPException
from pydantic import BaseModel,Field

import multi_sales_formal_business as TX
import multi_sales_signature_settings as SIGN
import multi_sales_whatsapp as WA
import multi_sales_mailbox as MAIL


class SignatureIn(BaseModel):
    signature_text:str=Field(min_length=1,max_length=5000)
    show_logo:bool=True


class WAStageIn(BaseModel):
    phone:str=Field(min_length=8,max_length=32)


class EmailBridgeConnectIn(BaseModel):
    port:int=Field(ge=4200,le=4215)


def _user(conn,uid):
    row=conn.execute("SELECT role,status FROM crm_users WHERE id=?",(uid,)).fetchone()
    if not row or tuple(row)!=("sales","active"):
        raise HTTPException(403,"员工账号尚未正式启用")


def _email(conn,uid):
    rows=conn.execute("""SELECT c.id,c.address_normalized,c.enabled,
             c.verification_status,b.active,p.status transport_status,
             p.transport_key FROM channel_accounts c
             JOIN user_channel_bindings b ON b.account_id=c.id
             LEFT JOIN mailbox_transport_profiles p ON p.mailbox_account_id=c.id
             WHERE b.user_id=? AND b.permission='owner' AND c.company_id='LANJING'
               AND c.channel='email'""",(uid,)).fetchall()
    if len(rows)!=1:raise HTTPException(409,"员工独立邮箱记录不唯一或不存在")
    return rows[0]


def _employee_bridge_ports() -> set[int]:
    """Explicit read-only bridge port allowlist, separate from SMTP routing.

    An additional staff bridge is added by configuration, not by adding a
    username or hard-coded port to application code. Alex 4192 is forbidden.
    """
    # Dedicated employee-only pool. Installing another bridge in this
    # reserved pool does not require editing CRM code or restart flags.
    raw=os.environ.get("CRM_EMPLOYEE_MAIL_BRIDGE_PORTS",
                       "4193,"+",".join(str(p) for p in range(4200,4216)))
    ports=set()
    for value in raw.split(","):
        try:
            port=int(value.strip())
        except ValueError as exc:
            raise MAIL.MailboxIdentityError("员工邮件连接器端口白名单无效") from exc
        if port<4193 or port>65535:
            raise MAIL.MailboxIdentityError("员工邮件连接器禁止使用旧 Alex 或 Luoke 端口")
        ports.add(port)
    return ports


def _employee_mailbox_route(conn,uid):
    """Validate the caller's own active email account and provisioned route."""
    _user(conn,uid)
    e=_email(conn,uid)
    mailbox=MAIL.bound_employee_identity_mailbox(conn,uid,e[0])
    if e[3]!="verified" or e[5]!="ready":
        raise MAIL.MailboxIdentityError("本人邮箱尚未完成独立收件服务核验")
    allowed_ports=_employee_bridge_ports()
    endpoint=MAIL._endpoint(e[6],allowed_ports)
    # Different employees may not silently share a bridge endpoint. A single
    # mailbox identity per local bridge is a non-negotiable isolation boundary.
    other_routes=conn.execute("""SELECT p.transport_key FROM mailbox_transport_profiles p
         JOIN channel_accounts c ON c.id=p.mailbox_account_id
         JOIN user_channel_bindings b ON b.account_id=c.id
         JOIN crm_users u ON u.id=b.user_id
         WHERE p.transport_key IS NOT NULL AND c.id<>? AND c.channel='email'
           AND c.company_id='LANJING' AND b.active=1
           AND b.permission='owner' AND u.status='active'
         """,(e[0],)).fetchall()
    for other in other_routes:
        try:
            other_endpoint=MAIL._endpoint(other[0],allowed_ports)
        except MAIL.MailboxIdentityError:
            continue
        if other_endpoint==endpoint:
            raise MAIL.MailboxIdentityError("邮件连接器端口已由其他员工独占")
    return e,mailbox,endpoint


def readiness(database,uid):
    with closing(SQLITE.read_only(Path(database).resolve(), timeout=7)) as conn:
        conn.row_factory=sqlite3.Row
        _user(conn,uid)
        e=_email(conn,uid)
        wa=conn.execute("""SELECT c.address_normalized,c.enabled,c.verification_status,
                b.active,coalesce(p.status,'unconfigured') FROM channel_accounts c
                JOIN user_channel_bindings b ON b.account_id=c.id
                LEFT JOIN whatsapp_transport_profiles p ON p.wa_account_id=c.id
                WHERE b.user_id=? AND c.channel='whatsapp' AND c.company_id='LANJING'""",
                (uid,)).fetchall()
        sig=conn.execute("SELECT signature_text,show_logo,version FROM email_account_signatures WHERE account_id=?",
                         (e[0],)).fetchone()
        return {"ok":True,"email":{"address":e[1],"profile_active":bool(e[4]),
                "verified":e[3]=="verified","transport_ready":e[5]=="ready",
                "can_send":bool(e[2] and e[3]=="verified" and e[5]=="ready"),
                "signature_text":sig[0] if sig else "","show_logo":bool(sig[1]) if sig else True,
                "signature_version":sig[2] if sig else 0},
                "whatsapp":{"registered":bool(wa),"phone":wa[0][0] if wa else None,
                "verified":bool(wa and wa[0][2]=="verified"),
                "can_send":bool(wa and wa[0][1] and wa[0][2]=="verified" and wa[0][4]=="ready")},
                "next_step":"Independent Email MCP and WA bridge verification required before outbound"}


def mailbox_connection(database,uid,*,client=None):
    """Probe this employee's configured dedicated bridge; never send mail."""
    with closing(SQLITE.read_only(Path(database).resolve(), timeout=7)) as conn:
        conn.row_factory=sqlite3.Row
        _user(conn,uid)
        e=_email(conn,uid)
        result={"ok":True,"mailbox":e[1],
            "bridge_port":None,"bridge_reachable":False,
            "identity_verified":False,"outbound_approved":False,
            "state":"needs_independent_mail_credentials"}
        try:
            e,account,endpoint=_employee_mailbox_route(conn,uid)
        except MAIL.MailboxIdentityError:
            return result
    port=int(endpoint.rsplit(":",1)[1])
    result["bridge_port"]=port
    try:
        if client is None:
            with httpx.Client(timeout=2,trust_env=False) as http:
                resp=http.get(endpoint+"/health")
        else:
            resp=client.get(endpoint+"/health")
        data=resp.json()
    except (httpx.HTTPError,ValueError):
        return result
    result["bridge_reachable"]=resp.status_code==200
    if (resp.status_code!=200 or data.get("ok") is not True
        or data.get("company_id")!="LANJING"
        or data.get("mailbox_id")!=result["mailbox"]
        or data.get("account_isolated") is not True
        or data.get("port")!=port
        or data.get("read_only") is not True
        or data.get("outbound_enabled") is not False):
        result["state"]="independent_sender_identity_mismatch"
        return result
    result["identity_verified"]=True
    # Connection observation never grants a send permission. Even a lying or
    # misconfigured bridge advertising outbound must not authorize sending.
    result["outbound_approved"]=False
    result["state"]="connected_awaiting_outbound_authorization"
    return result


def inbox_headers(database,uid,limit:int=10,*,transport=None):
    """Authenticated employee's own IMAP header preview; no durable cursor write."""
    if not 1<=limit<=20:
        raise HTTPException(422,"邮件预览数量必须在 1 到 20 之间")
    with closing(SQLITE.read_only(Path(database).resolve(), timeout=7)) as conn:
        conn.row_factory=sqlite3.Row
        try:e,account,endpoint=_employee_mailbox_route(conn,uid)
        except MAIL.MailboxIdentityError:
            raise HTTPException(409,"本人邮箱身份尚未绑定独立收件服务")
        reader=transport or MAIL.EmailAccountTransport(allowed_ports=_employee_bridge_ports())
        try:
            data=reader.request(conn,uid,e[0],"POST","/imap/history-search",
                                {"folder":"INBOX","criterion":"ALL","limit":limit})
        except MAIL.MailboxIdentityError as exc:
            raise HTTPException(503,"独立邮箱暂时无法读取；请检查连接") from exc
    # Keep a bounded list of headers. Do not return bodies or attachments in
    # this lightweight dashboard, nor ingest new customer records from them.
    source=data.get("items",[])
    if not isinstance(source,list):
        raise HTTPException(502,"邮件服务返回格式不正确")
    headers=[]
    for item in source[:limit]:
        if not isinstance(item,dict):continue
        sender=item.get("from") or item.get("from_addr") or ""
        if isinstance(sender,list):sender=", ".join(str(s) for s in sender)
        headers.append({"uid":str(item.get("uid") or "")[:80],
            "date":str(item.get("date") or "")[:80],
            "from":str(sender)[:400],
            "subject":str(item.get("subject") or "")[:400],
            "message_id":str(item.get("message_id") or "")[:400]})
    return {"ok":True,"account":e[1],"items":headers,
            "read_only":True,"cursor_advanced":False,"business_actions_started":False}


def connect_email_bridge(database,uid,payload:EmailBridgeConnectIn,*,transport=None):
    """Self-service connect to an already installed read-only local bridge.

    Two independent network proofs occur before any state change: exact
    bridge identity and bounded IMAP read capability. CRM never receives the
    mailbox password. The write only marks inbound readiness, never send.
    """
    allowed=_employee_bridge_ports()
    endpoint=MAIL._endpoint(f"http://127.0.0.1:{payload.port}",allowed)
    if payload.port==4193:
        raise HTTPException(409,"4193 是既有员工独占的端口，不可通过自助方式重新分配")
    with closing(SQLITE.read_only(Path(database).resolve(), timeout=7)) as conn:
        conn.row_factory=sqlite3.Row
        _user(conn,uid)
        e=_email(conn,uid)
        if e[2]!=0 or (e[6] and e[5]=="ready"):
            raise HTTPException(409,"邮箱连接已存在或处于发送状态，不支持自助覆盖")
        user=conn.execute("SELECT username FROM crm_users WHERE id=?",(uid,)).fetchone()
        if not user or user[0].strip().lower()!=e[1].strip().lower():
            raise HTTPException(403,"员工登录邮箱与登记邮箱不一致")
        target_id=e[0]
        mailbox=e[1]
    try:
        with httpx.Client(timeout=4,transport=transport,trust_env=False) as http:
            health_response=http.get(endpoint+"/health")
            health=health_response.json()
            if (health_response.status_code!=200 or health.get("ok") is not True
                    or health.get("company_id")!="LANJING"
                    or str(health.get("mailbox_id") or "").lower()!=mailbox.lower()
                    or health.get("account_isolated") is not True
                    or health.get("port")!=payload.port
                    or health.get("read_only") is not True
                    or health.get("outbound_enabled") is not False):
                raise HTTPException(409,"连接器身份、隔离或只读保护没有通过核验")
            check=http.post(endpoint+"/imap/history-search",
                json={"folder":"INBOX","criterion":"ALL","limit":1})
            info=check.json()
            if check.status_code!=200 or info.get("ok") is not True or not isinstance(info.get("items"),list):
                raise HTTPException(409,"连接器未通过只读 IMAP 检查")
    except (httpx.HTTPError,ValueError) as exc:
        raise HTTPException(503,"独立邮箱服务暂时不可访问或未正确配置") from exc

    def save(conn):
        _user(conn,uid)
        e=_email(conn,uid)
        if e[0]!=target_id or e[1]!=mailbox or e[2]!=0 or (e[6] and e[5]=="ready"):
            raise HTTPException(409,"连接核验期间邮箱绑定发生变化")
        if conn.execute("""SELECT 1 FROM user_channel_bindings
            WHERE account_id=? AND user_id<>? AND active=1 LIMIT 1""",
            (target_id,uid)).fetchone():
            raise HTTPException(409,"此邮箱已有其他活动负责人")
        for row in conn.execute("""SELECT p.transport_key FROM mailbox_transport_profiles p
            JOIN channel_accounts c ON c.id=p.mailbox_account_id
            WHERE c.company_id='LANJING' AND c.channel='email'
              AND c.id<>? AND p.transport_key IS NOT NULL""",(target_id,)):
            try:
                if MAIL._endpoint(row[0],allowed)==endpoint:
                    raise HTTPException(409,"此本地服务端口已绑定其他邮箱")
            except MAIL.MailboxIdentityError:
                continue
        from db import now_str
        stamp=now_str()
        conn.execute("""UPDATE user_channel_bindings SET active=1
             WHERE user_id=? AND account_id=? AND permission='owner'""",(uid,target_id))
        conn.execute("""UPDATE channel_accounts SET verification_status='verified',
              health_status='healthy',verified_at=?,enabled=0 WHERE id=?""",
              (stamp,target_id))
        conn.execute("""INSERT INTO mailbox_transport_profiles(
              mailbox_account_id,transport_key,status,version) VALUES(?,?,'ready',1)
              ON CONFLICT(mailbox_account_id) DO UPDATE SET
              transport_key=excluded.transport_key,status='ready',version=version+1""",
              (target_id,endpoint))
        conn.execute("""INSERT INTO crm_sales_onboarding_audit(
              id,actor_user_id,subject_user_id,mailbox_account_id,event_type,details_json)
              VALUES(?,?,?,?,?,?)""",(uuid.uuid4().hex,uid,uid,target_id,
              "self_service_inbound_bridge_verified",
              '{"imap_checked":true,"read_only":true,"outbound":false}'))
        return {"ok":True,"mailbox":mailbox,"bridge_port":payload.port,
            "identity_verified":True,"inbound_ready":True,"outbound_approved":False,
            "email_sent":False,"credentials_stored":False}
    return TX._tx(database,save)


def disconnect_email_bridge(database,uid):
    """Disable only this employee's read-only route, preserving all history."""
    def save(conn):
        _user(conn,uid)
        e=_email(conn,uid)
        if e[2]:
            raise HTTPException(409,"发信已启用的账号必须走管理员停用流程")
        jobs=conn.execute("""SELECT 1 FROM email_outbox
          WHERE mailbox_account_id=? AND (status IN ('approved','scheduled','sending')
             OR approval_status='approved') LIMIT 1""",(e[0],)).fetchone()
        if jobs:
            raise HTTPException(409,"存在已批准或排程邮件，请先完成发送队列核查")
        import database_access as DB_ACCESS
        audit_order=DB_ACCESS.sql_for(conn,sqlite="ORDER BY created_at DESC,rowid DESC LIMIT 1",pg="ORDER BY created_at DESC NULLS LAST,id DESC LIMIT 1")
        if e[5]=="unconfigured" and not e[6]:
            last=conn.execute(f"""SELECT event_type FROM crm_sales_onboarding_audit
                WHERE subject_user_id=? AND mailbox_account_id=?
                  AND event_type IN ('self_service_inbound_bridge_reconnect_requested',
                    'self_service_inbound_bridge_disconnected')
                {audit_order}""",(uid,e[0])).fetchone()
            if not last or last[0]!="self_service_inbound_bridge_reconnect_requested":
                return {"ok":True,"changed":False,"inbound_ready":False,
                        "outbound_approved":False}
        conn.execute("""UPDATE mailbox_transport_profiles SET
            transport_key=NULL,status='unconfigured',version=version+1
            WHERE mailbox_account_id=?""",(e[0],))
        conn.execute("""UPDATE channel_accounts SET verification_status='unverified',
            health_status='unknown',enabled=0 WHERE id=?""",(e[0],))
        conn.execute("""INSERT INTO crm_sales_onboarding_audit(
            id,actor_user_id,subject_user_id,mailbox_account_id,event_type,details_json)
            VALUES(?,?,?,?,?,?)""",(uuid.uuid4().hex,uid,uid,e[0],
            "self_service_inbound_bridge_disconnected",
            '{"outbound":false,"mail_credentials_untouched":true}'))
        return {"ok":True,"changed":True,"inbound_ready":False,
                "outbound_approved":False}
    return TX._tx(database,save)


def request_email_reconnect(database,uid):
    """Record explicit, current-user consent to re-probe a disconnected bridge.

    Does not read an email, load Keychain, or grant SMTP permission. A
    subsequent real read-only health + IMAP check is still required.
    """
    def save(conn):
        _user(conn,uid)
        e=_email(conn,uid)
        if e[2] or e[5]=="ready" or e[6]:
            raise HTTPException(409,"邮箱仍在使用中，请先安全断开本人连接")
        pending=conn.execute("""SELECT 1 FROM email_outbox WHERE mailbox_account_id=?
            AND (status IN ('approved','scheduled','sending') OR
                 approval_status='approved') LIMIT 1""",(e[0],)).fetchone()
        if pending:
            raise HTTPException(409,"存在已批准或排程邮件，禁止重新配置")
        import database_access as DB_ACCESS
        audit_order=DB_ACCESS.sql_for(conn,sqlite="ORDER BY created_at DESC,rowid DESC LIMIT 1",pg="ORDER BY created_at DESC NULLS LAST,id DESC LIMIT 1")
        last=conn.execute(f"""SELECT event_type FROM crm_sales_onboarding_audit
            WHERE subject_user_id=? AND mailbox_account_id=?
              AND event_type IN ('self_service_inbound_bridge_disconnected',
                 'self_service_inbound_bridge_reconnect_requested',
                 'self_service_inbound_bridge_verified')
            {audit_order}""",(uid,e[0])).fetchone()
        if not last or last[0]=="self_service_inbound_bridge_verified":
            raise HTTPException(409,"当前邮箱没有可恢复的断开记录")
        if last[0]=="self_service_inbound_bridge_reconnect_requested":
            return {"ok":True,"already_requested":True,
                    "inbound_ready":False,"outbound_approved":False}
        conn.execute("""INSERT INTO crm_sales_onboarding_audit(
            id,actor_user_id,subject_user_id,mailbox_account_id,event_type,details_json)
            VALUES(?,?,?,?,?,?)""",(uuid.uuid4().hex,uid,uid,e[0],
            "self_service_inbound_bridge_reconnect_requested",
            '{"read_only":true,"outbound":false,"requires_fresh_imap_check":true}'))
        return {"ok":True,"already_requested":False,
            "inbound_ready":False,"outbound_approved":False}
    return TX._tx(database,save)


def whatsapp_connection(database,uid,*,client=None):
    """Read-only inspection of the employee's own staged WhatsApp bridge.

    A registered phone is not a logged-in WhatsApp session. No credential
    write, task enqueue, message send, or status activation occurs here.
    """
    result={"ok":True,"registered":False,"bridge_reachable":False,
            "identity_verified":False,"outbound_approved":False,
            "state":"number_not_registered"}
    with closing(SQLITE.read_only(Path(database).resolve(), timeout=7)) as conn:
        conn.row_factory=sqlite3.Row
        _user(conn,uid)
        record=conn.execute("""SELECT c.id,c.address_normalized,c.enabled,
                 c.verification_status,b.active,p.status,p.bridge_id,
                 p.queue_namespace FROM channel_accounts c
            JOIN user_channel_bindings b ON b.account_id=c.id
            LEFT JOIN whatsapp_transport_profiles p ON p.wa_account_id=c.id
            WHERE b.user_id=? AND b.permission='owner'
              AND c.company_id='LANJING' AND c.channel='whatsapp'""",
            (uid,)).fetchall()
        if not record:return result
        if len(record)!=1:
            raise HTTPException(409,"本人 WhatsApp 号码绑定记录不唯一")
        item=record[0]
        result["registered"]=True
        result["phone"]=item[1]
        result["state"]="waiting_for_independent_whatsapp_bridge"
        if not item[4] or item[5]!="ready" or not item[6] or not item[7]:
            return result
        try:endpoint=WA._endpoint(item[6],WA.allowed_ports_from_env())
        except WA.WhatsAppIdentityError:return result
        duplicate=conn.execute("""SELECT 1 FROM whatsapp_transport_profiles p
               JOIN channel_accounts c ON c.id=p.wa_account_id
               WHERE c.id<>? AND p.queue_namespace=? LIMIT 1""",
               (item[0],item[7])).fetchone()
        if duplicate:
            result["state"]="whatsapp_queue_conflict"
            return result
    try:
        if client is None:
            with httpx.Client(timeout=2,trust_env=False) as http:
                response=http.get(endpoint+"/health")
        else:response=client.get(endpoint+"/health")
        health=response.json()
    except (httpx.HTTPError,ValueError):
        return result
    result["bridge_reachable"]=response.status_code==200
    try:
        matching=(
            response.status_code==200 and health.get("ok") is True
            and health.get("company_id")=="LANJING"
            and health.get("queue_id")==item[7]
            and WA._phone(health.get("account_phone"))==WA._phone(item[1]))
    except WA.WhatsAppIdentityError:matching=False
    result["identity_verified"]=matching
    result["state"]="bridge_identity_matched_no_send" if matching else "bridge_identity_mismatch"
    return result


def _ensure_signature_profile(conn,uid):
    """Open this signed-in user's signature preferences without enabling mail IO."""
    _user(conn,uid)
    e=_email(conn,uid)
    if e[4]:
        return e,False
    if e[2]!=0 or e[3]!="unverified" or e[5]!="unconfigured" or e[6]:
        raise HTTPException(409,"邮箱配置状态异常，请先检查账户绑定")
    if conn.execute("""SELECT 1 FROM user_channel_bindings b
         WHERE b.account_id=? AND b.user_id<>? AND b.active=1 LIMIT 1""",
         (e[0],uid)).fetchone():
        raise HTTPException(409,"邮箱已绑定其他活动账号")
    conn.execute("UPDATE user_channel_bindings SET active=1 WHERE user_id=? AND account_id=?",
                 (uid,e[0]))
    conn.execute("""INSERT INTO crm_sales_onboarding_audit(
        id,actor_user_id,subject_user_id,mailbox_account_id,event_type,details_json)
        VALUES(?,?,?,?,?,?)""",
        (uuid.uuid4().hex,uid,uid,e[0],"email_profile_activated_no_transport",
         '{"smtp":false,"imap":false,"outbound":false}'))
    return _email(conn,uid),True


def prepare_email(database,uid):
    def work(conn):
        _,changed=_ensure_signature_profile(conn,uid)
        return {"ok":True,"profile_active":True,"email_send":False,"changed":changed}
    return TX._tx(database,work)


def signature(database,uid,payload:SignatureIn):
    def work(conn):
        e,_=_ensure_signature_profile(conn,uid)
        try:
            result=SIGN.save(conn,uid,e[0],signature_text=payload.signature_text,
                             show_logo=payload.show_logo)
        except SIGN.PersonalSignatureError as exc:
            raise HTTPException(409,str(exc)) from exc
        return {"ok":True,**result,"email_send":False}
    return TX._tx(database,work)


def stage_whatsapp(database,uid,payload:WAStageIn):
    def work(conn):
        _user(conn,uid)
        try:phone=WA._phone(payload.phone)
        except WA.WhatsAppIdentityError as exc:
            raise HTTPException(422,str(exc)) from exc
        existing=conn.execute("""SELECT c.id,c.address_normalized FROM channel_accounts c
            JOIN user_channel_bindings b ON b.account_id=c.id
            WHERE b.user_id=? AND c.channel='whatsapp' AND c.company_id='LANJING'""",
            (uid,)).fetchall()
        if existing:
            if len(existing)==1 and existing[0][1]==phone:
                return {"ok":True,"registered":True,"phone":phone,
                        "can_send":False,"changed":False}
            raise HTTPException(409,"WhatsApp 员工账号已登记，变更号码需独立审核")
        if conn.execute("""SELECT 1 FROM channel_accounts
                  WHERE company_id='LANJING' AND channel='whatsapp'
                    AND address_normalized=? LIMIT 1""",(phone,)).fetchone():
            raise HTTPException(409,"号码已绑定其他员工")
        aid="wa_"+uuid.uuid4().hex[:20]
        conn.execute("""INSERT INTO channel_accounts(
            id,company_id,channel,address_normalized,verification_status,enabled)
            VALUES(?,'LANJING','whatsapp',?,'unverified',0)""",(aid,phone))
        conn.execute("""INSERT INTO user_channel_bindings(
            user_id,account_id,permission,is_default,active)
            VALUES(?,?,'owner',1,1)""",(uid,aid))
        conn.execute("""INSERT INTO whatsapp_transport_profiles(
            wa_account_id,status,version) VALUES(?,'unconfigured',1)""",(aid,))
        conn.execute("UPDATE crm_user_preferences SET default_wa_account_id=? WHERE user_id=?",
                     (aid,uid))
        conn.execute("""INSERT INTO crm_sales_onboarding_audit(
            id,actor_user_id,subject_user_id,mailbox_account_id,event_type,details_json)
            VALUES(?,?,?,?,?,?)""",
            (uuid.uuid4().hex,uid,uid,aid,"whatsapp_staged_disabled",
             '{"verification":"unverified","outbound":false}'))
        return {"ok":True,"registered":True,"phone":phone,"can_send":False,"changed":True}
    return TX._tx(database,work)
