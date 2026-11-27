"""Verify a REAL dedicated Iris MCP and bind it for inbound only.

No customer/mail contents are retrieved. No outbound or automated inbound
processing is enabled. Must run in a verified, backed-up maintenance context.
"""
from __future__ import annotations

import json
import sqlite3
import uuid

import httpx


EMAIL="iris@lanjingchemical.com"
ENDPOINT="http://127.0.0.1:4193"


class InboundActivationError(RuntimeError):
    pass


def check_bridge(*,transport=None):
    try:
        with httpx.Client(trust_env=False,timeout=7,transport=transport) as client:
            response=client.get(ENDPOINT+"/health")
            response.raise_for_status()
            health=response.json()
    except (httpx.HTTPError,ValueError) as exc:
        raise InboundActivationError("独立 4193 邮箱服务不可用") from exc
    if not (health.get("ok") is True
            and health.get("company_id")=="LANJING"
            and health.get("mailbox_id")==EMAIL
            and health.get("service")=="lanjing-iris-email-mcp"
            and health.get("account_isolated") is True
            and health.get("port")==4193
            and health.get("scheduler_running") is True
            and health.get("outbound_enabled") is False
            and health.get("read_only") is True):
        raise InboundActivationError("4193 邮箱身份错误或已经开放外发；拒绝绑定")
    return {"identity_verified":True,"mailbox":EMAIL,"port":4193,
            "outbound_enabled":False}


def activate(conn:sqlite3.Connection,*,credential_present:bool,bridge_evidence:dict):
    if not credential_present or bridge_evidence.get("identity_verified") is not True:
        raise InboundActivationError("独立邮箱授权凭据或真实桥接身份未核验")
    rows=conn.execute("""SELECT u.id,u.role,u.status,u.username,
         c.id,c.enabled,c.verification_status,b.active,b.permission,
         p.status,p.transport_key
         FROM crm_users u JOIN user_channel_bindings b ON b.user_id=u.id
         JOIN channel_accounts c ON c.id=b.account_id
         JOIN mailbox_transport_profiles p ON p.mailbox_account_id=c.id
         WHERE u.username=? AND c.company_id='LANJING' AND c.channel='email'
           AND c.address_normalized=?""",(EMAIL,EMAIL)).fetchall()
    if len(rows)!=1:raise InboundActivationError("正式员工邮箱记录不唯一或不存在")
    uid,role,status,username,aid,enabled,verified,bactive,permission,pstatus,pkey=rows[0]
    if role!='sales' or status!='active' or username!=EMAIL or permission!='owner':
        raise InboundActivationError("正式员工身份不符合绑定条件")
    if enabled:
        raise InboundActivationError("邮箱已经开放外发；不可使用收件绑定流程")
    if conn.execute("""SELECT 1 FROM mailbox_transport_profiles WHERE
             transport_key=? AND mailbox_account_id<>? LIMIT 1""",(ENDPOINT,aid)).fetchone():
        raise InboundActivationError("4193 已分配其他邮箱")
    if conn.execute("""SELECT 1 FROM user_channel_bindings WHERE
               account_id=? AND user_id<>? AND active=1 LIMIT 1""",(aid,uid)).fetchone():
        raise InboundActivationError("邮箱同时绑定其他员工")
    if verified=='verified' and bactive and pstatus=='ready' and pkey==ENDPOINT:
        return {"ok":True,"already_bound":True,"account_id":aid,
                "outbound_enabled":False,"inbound_ready":True}
    if verified!='unverified' or pstatus!='unconfigured' or pkey:
        raise InboundActivationError("检测到不一致的旧邮箱绑定状态；拒绝覆盖")
    from db import now_str
    now=now_str()
    conn.execute("""UPDATE channel_accounts
        SET verification_status='verified',health_status='healthy',verified_at=?,enabled=0
        WHERE id=? AND enabled=0 AND verification_status='unverified'""",(now,aid))
    conn.execute("""UPDATE mailbox_transport_profiles
        SET status='ready',transport_key=?,imap_host='imap.hostinger.com',
            imap_port=993,smtp_host='smtp.hostinger.com',smtp_port=465,
            version=version+1
        WHERE mailbox_account_id=? AND status='unconfigured'""",(ENDPOINT,aid))
    conn.execute("UPDATE user_channel_bindings SET active=1 WHERE user_id=? AND account_id=?",(uid,aid))
    conn.execute("""INSERT INTO crm_sales_onboarding_audit(
       id,actor_user_id,subject_user_id,mailbox_account_id,event_type,details_json)
       VALUES(?,?,?,?,?,?)""",(uuid.uuid4().hex,'usr_alex',uid,aid,
       'inbound_mailbox_verified_outbound_disabled',json.dumps({
        'endpoint':ENDPOINT,'mailbox':EMAIL,'smtp_authorized':False,
        'inbound_business_sync_started':False},sort_keys=True)))
    return {"ok":True,"account_id":aid,"inbound_ready":True,
            "outbound_enabled":False,"already_bound":False}
