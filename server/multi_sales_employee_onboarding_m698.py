"""M6-98 unified, read-only new-employee workflow readiness.

Keeps draft eligibility separate from live inbound connectivity, separate from
WhatsApp session identity, and separate from send permissions. No worker runs
or mailbox mutations. All status belongs to the signed sales account.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo
from fastapi import HTTPException

import multi_sales_employee_ai_readiness_m690 as DRAFT
import multi_sales_formal_channels as CHANNELS


def inspect(conn:sqlite3.Connection, uid:str, *, database,
            email_connection:dict|None=None,
            whatsapp_connection:dict|None=None)->dict:
    base=DRAFT.inspect(conn,uid)
    # These probes are read-only, account-bound checks. They never attempt a
    # mail send, create business records or promote an incoming lead.
    if email_connection is None:
        try:email_connection=CHANNELS.mailbox_connection(database,uid)
        except HTTPException as exc:
            if exc.status_code not in (409,503):raise
            email_connection={"bridge_reachable":False,"identity_verified":False,
                              "outbound_approved":False}
    if whatsapp_connection is None:
        try:whatsapp_connection=CHANNELS.whatsapp_connection(database,uid)
        except HTTPException as exc:
            if exc.status_code not in (409,503):raise
            whatsapp_connection={"registered":False,"bridge_reachable":False,
                                 "identity_verified":False,"outbound_approved":False}

    inbox=bool(email_connection.get("bridge_reachable")
        and email_connection.get("identity_verified")
        and email_connection.get("outbound_approved") is False)
    wa_registered=whatsapp_connection.get("registered") is True
    wa_connected=bool(wa_registered
        and whatsapp_connection.get("bridge_reachable")
        and whatsapp_connection.get("identity_verified")
        and whatsapp_connection.get("outbound_approved") is False)

    # Count only one's own unrevoked direct tokens; never return hashes,
    # raw token text or anyone else's integration-token records.
    now=datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S")
    direct=conn.execute("""SELECT COUNT(*) FROM crm_integration_tokens
        WHERE owner_user_id=? AND permission='direct' AND revoked_at IS NULL
          AND expires_at>?""",(uid,now)).fetchone()[0]
    owner_summary=conn.execute("""SELECT COUNT(*) AS total,
       SUM(CASE WHEN COALESCE(excluded,0)=0 AND COALESCE(merged_into,'')=''
           THEN 1 ELSE 0 END) AS active,
       SUM(CASE WHEN COALESCE(excluded,0)<>0 AND status='待背调'
           THEN 1 ELSE 0 END) AS held_research
       FROM customers WHERE owner_user_id=?""",(uid,)).fetchone()
    owned_total=int(owner_summary[0] or 0)
    active_total=int(owner_summary[1] or 0)
    held_total=max(0,owned_total-active_total)
    pending_research=int(owner_summary[2] or 0)
    customers=int(base["customers_assigned"])
    tasks=int(base["potential_due_ai_tasks"])
    drafts=int(base["my_outbox"].get("awaiting_approval",0))
    signature=bool(base["mailbox"]["signature_configured"])
    owned_mail=bool(base["mailbox"]["verified"])
    tech_draft=bool(base["ai_draft_prerequisites_ready"])
    steps=[
        {"code":"crm","label":"个人 CRM 业务登录","ready":True,
         "detail":"当前在职员工可操作本人客户"},
        {"code":"email_identity","label":"本人邮箱归属与身份",
         "ready":owned_mail,"detail":("已核验" if owned_mail else "需先绑定并核验自己的企业邮箱")},
        {"code":"signature","label":"本人邮件签名",
         "ready":signature,"detail":("已配置" if signature else "在个人邮箱工具保存签名")},
        {"code":"customers","label":"本人负责的客户",
         "ready":customers>0,
         "detail":f"已归属 {owned_total} 家；可进入开发池 {customers} 家，未进入 {held_total} 家（待背调 {pending_research} 家）"},
        {"code":"draft_work","label":"AI 草稿候选任务",
         "ready":(tasks>0 or drafts>0),
         "detail":f"候选到期任务 {tasks} 项、本人待审 {drafts} 封；仍须通过业务核验"},
        {"code":"inbound","label":"本人独立收件服务",
         "ready":inbox,"detail":("邮箱服务身份已匹配" if inbox
           else "未连接或身份未匹配；不能据此判断 AI 草稿不可写")},
        {"code":"direct_api","label":"个人 Agent API 直接建档 Token",
         "ready":direct>0,"optional":True,
         "detail":f"本人有效未撤销直接 Token {direct} 个；不影响 CRM 网页手动录入"},
        {"code":"whatsapp","label":"本人 WhatsApp 独立会话",
         "ready":wa_connected,"optional":True,
         "detail":("会话身份已匹配，仍未授权外发" if wa_connected
             else "号码已登记、等待独立连接" if wa_registered else "尚未登记号码")},
    ]
    # This is a capability checklist, NOT a promise of automatic AI draft
    # generation. Recipient verification, evidence, role and timing gates
    # remain under the existing autonomous worker.
    base["onboarding"]={
        "scope":"authenticated_employee_only",
        "crm_customer_management":True,
        "ai_draft_technical_ready":tech_draft,
        "has_owned_customers":customers>0,
        "ownership":{"total":owned_total,"development_eligible":customers,
            "held_outside_development":held_total,
            "pending_background_check":pending_research},
        "has_potential_draft_work":tasks>0 or drafts>0,
        "inbound_readonly_connected":inbox,
        "whatsapp_registered":wa_registered,
        "whatsapp_identity_connected":wa_connected,
        "direct_api_token_configured":direct>0,
        "email_send_enabled":False,
        "whatsapp_send_enabled":False,
        "automatic_worker_triggered":False,
        "steps":steps,
        "missing_required":[step["code"] for step in steps
            if not step["ready"] and not step.get("optional")],
    }
    return base
