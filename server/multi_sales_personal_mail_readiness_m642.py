"""Read-only, owner-scoped Iris mail release readiness in the ONE 4180 CRM.

Never interpret readiness as a dispatch grant. Human approval and SMTP still
need separate commissioning. No POSTs, no queue mutations, no mail delivery.
"""
from __future__ import annotations

import sqlite3
from typing import Any

import httpx

import multi_sales_mailbox as MAIL
import multi_sales_signature_settings as SIGNATURE
import multi_sales_personal_release_m672 as RELEASE


def status(conn:sqlite3.Connection, actor:str, account_id:str,
           *, health:dict[str,Any]|None=None) -> dict:
    # Enforce *owner* and company scope before the endpoint or transport is
    # disclosed/probed. A mere viewer of another account cannot inspect it.
    info=SIGNATURE.get(conn,actor,account_id)
    account=MAIL.bound_mailbox(conn,actor,account_id,for_send=False)
    address=account["address_normalized"]
    issues=[]

    def require(condition:bool,code:str,detail:str):
        if not condition:issues.append({"code":code,"message":detail})

    require(account["verification_status"]=="verified","identity_not_verified",
            "邮箱发件人身份尚未核验")
    require(bool(account["enabled"]),"outbound_account_disabled",
            "当前账号的邮箱发送开关未开启")
    require(account["transport_status"]=="ready","transport_not_ready",
            "该账号的独立 Email MCP 传输尚未准备就绪")
    # An operator must not trick Iris into dispatching through Alex's 4192
    # even if the mailbox profile is marked ready.
    # After the signed Step5/6 cutover, the 4193 hub is multi-tenant and
    # both Alex and Iris have independent verified owner-bound SMTP contexts.
    # Legacy pre-cutover deployments still allow Iris only.
    import os
    unified=(os.environ.get('LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED')=='1'
        and os.environ.get('LANJING_4193_STEP4_UNIFIED_CLIENT_ENABLED')=='1')
    expected_port=("http://127.0.0.1:4193"
        if unified or address=="iris@lanjingchemical.com" else None)
    require(bool(expected_port) and account.get("endpoint")==expected_port,
            "mailbox_route_unverified","独立邮箱与实际发送服务的对应关系尚未验收")
    require(bool(info["configured"] and info["signature_text"].strip()),
            "signature_unconfigured","请在下方先设置此邮箱独立邮件签名")

    if health is None and expected_port and account.get("endpoint")==expected_port:
        # Fixed loopback path only, with trust_env=False. No user-supplied URL,
        # headers, credentials, customer content, or SMTP call reaches 4193.
        try:
            with httpx.Client(trust_env=False,timeout=3.0) as http:
                result=http.get(expected_port+"/health")
                health=result.json() if result.status_code==200 else {}
        except (httpx.HTTPError,ValueError,TypeError):
            health={}
    health=health or {}
    if unified:
        bridge_identity=(health.get("ok") is True and
            health.get('company_id')=='LANJING'
            and health.get('service')=='lanjing-unified-email-hub'
            and health.get('hub_port')==4193
            and health.get('account_isolated') is True)
    else:
        bridge_identity=(health.get("ok") is True and
            health.get("company_id")=="LANJING" and
            str(health.get("mailbox_id") or "").lower()==address and
            health.get("account_isolated") is True)
    require(bridge_identity,"bridge_identity_unconfirmed",
            "独立邮箱服务没有返回可验证的本人账号身份")
    bridge_outbound=(bool(health.get('smtp_release_switch_enabled') is True
                    and health.get('unified_scheduler_running') is True)
                    if unified else
                    (health.get("outbound_enabled") is True and
                     health.get("read_only") is False))
    require(bridge_outbound,"bridge_outbound_disabled",
            "个人 Email MCP 仍处于只读/禁止外发状态")

    own=conn.execute("""SELECT status,count(*) AS n FROM email_outbox
        WHERE sales_owner_user_id=? AND mailbox_account_id=?
        GROUP BY status""",(actor,account_id)).fetchall()
    counts={row["status"]:row["n"] for row in own}
    release=RELEASE.inspect(conn,actor,account_id,health_reader=lambda:health)
    require(release["schedule_available"],"crm_personal_dispatch_not_commissioned",
            release["schedule_block_reason"] or
            "本人邮箱的人工批准、定时调度和发送回执闭环尚未开放")
    ready=not bool(issues)
    return {"ok":True,"account_id":account_id,"mailbox_address":address,
       "identity_verified":account["verification_status"]=="verified",
       "signature_configured":bool(info["configured"]),
       "signature_version":info["version"],
       "mailbox_transport_ready":account["transport_status"]=="ready",
       "bridge_identity_confirmed":bool(bridge_identity),
       "bridge_outbound_enabled":bool(bridge_outbound),
       "outbox_by_status":counts,"blockers":issues,
       "ready_for_external_delivery":ready,
       "can_approve":bool(release["approval_available"]),
       "can_schedule":bool(release["schedule_available"]),
       "can_send":False,
       "scope":"verified_personal_mailbox_only","read_only":not ready}
