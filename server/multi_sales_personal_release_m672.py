"""Owner-scoped employee mail approval/dispatch capability projection.

This module is a read-only capability check. It never approves, creates a queue
job, or sends mail. All employees use the same business checks and release
settings. A read-only IMAP bridge is NOT an SMTP dispatcher.
"""
from __future__ import annotations

import os
import sqlite3
from typing import Callable

import httpx
import multi_sales_mailbox as MAIL
import multi_sales_mail_hub_m658 as HUB

IRIS="iris@lanjingchemical.com"
IRIS_ENDPOINT="http://127.0.0.1:4193"
GATE_VERSION="m671-iris-dual-release-locked-v1"
EMPLOYEE_BRIDGE_PORTS=frozenset((4193,*range(4200,4216)))


def _flag(name:str)->bool:
    return os.environ.get(name)=="1"


def _private_endpoint(value:str|None)->str|None:
    """Only the known private local bridge pool; never probe legacy Alex 4192."""
    try:
        return MAIL._endpoint(value,EMPLOYEE_BRIDGE_PORTS)
    except (MAIL.MailboxIdentityError,ValueError,TypeError):
        return None


def _health(endpoint:str|None=None)->dict:
    if not endpoint or _private_endpoint(endpoint)!=endpoint:
        return {}
    try:
        with httpx.Client(timeout=2.5,trust_env=False) as client:
            response=client.get(endpoint+"/health")
            if response.status_code!=200:
                return {}
            data=response.json()
            return data if isinstance(data,dict) else {}
    except (httpx.HTTPError,ValueError,TypeError):
        return {}


def inspect(conn:sqlite3.Connection,uid:str,account_id:str,*,
            health_reader:Callable[[],dict]|None=None,repository=None)->dict:
    """Resolve exactly one active owner binding; no customer or mail body."""
    if repository is not None:
        if not getattr(repository,"full_registry",False):
            raise RuntimeError("Full registry required for release projection")
        row=[dict(x) for x in repository.hub_owner(uid,account_id)
             if x["permission"]=="owner" and x["binding_active"]==1]
        for item in row:
            item.update(company_id="LANJING",channel="email",address_normalized=item["email"],endpoint=item["transport_key"])
        if health_reader is None:
            raise RuntimeError("Isolated release requires explicit health fixture")
    else:
        row=conn.execute("""SELECT u.username,u.role,u.status user_status,a.company_id,
              a.channel,a.address_normalized,a.enabled,
              a.verification_status,b.permission,b.active binding_active,
              p.status transport_status,p.transport_key endpoint
            FROM crm_users u
            JOIN user_channel_bindings b ON b.user_id=u.id
            JOIN channel_accounts a ON a.id=b.account_id
            LEFT JOIN mailbox_transport_profiles p ON p.mailbox_account_id=a.id
            WHERE u.id=? AND a.id=? AND b.permission='owner' AND b.active=1""",
            (uid,account_id)).fetchall()
    identity_ok=False
    signature_ok=False
    email=None
    endpoint=None
    if len(row)==1:
        a=row[0]
        email=str(a["address_normalized"] or "").strip().lower()
        endpoint=_private_endpoint(a["endpoint"])
        # Old 4193 was Iris-only.  After the signed single-writer cutover,
        # both Alex (admin login alias alexli) and Iris are *formal mailbox
        # owners* of the SAME new 4193 hub. A username=email test must not
        # exclude the admin or grant access based on an email string alone.
        unified=(endpoint==IRIS_ENDPOINT
            and _flag('LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED')
            and _flag('LANJING_4193_STEP4_UNIFIED_CLIENT_ENABLED'))
        owner_proven=False
        if unified:
            try:
                owner=HUB._mailbox(conn,uid,account_id,repository=repository)
                owner_proven=(owner['email']==email
                    and owner['transport_key']==IRIS_ENDPOINT)
            except (HUB.MailHubRegistryError,HUB.MailHubAuthError,
                    KeyError,sqlite3.Error):
                owner_proven=False
        identity_ok=(a["role"] in ("sales","admin") and a["user_status"]=="active"
            and a["company_id"]=="LANJING" and a["channel"]=="email"
            and (owner_proven if unified else
                str(a["username"] or "").strip().lower()==email)
            and email.endswith("@lanjingchemical.com")
            and bool(endpoint) and a["endpoint"]==endpoint and bool(a["enabled"])
            and a["verification_status"]=="verified"
            and a["transport_status"]=="ready")
        if identity_ok:
            try:
                signature=MAIL.signature_snapshot(conn,account_id,repository=repository)
                signature_ok=bool(signature.get("signature_text")
                    and signature.get("signature_html")
                    and signature.get("snapshot_hash"))
            except MAIL.MailboxIdentityError:
                signature_ok=False

    company_ok=(os.environ.get("CRM_ACTIVE_COMPANY")=="LANJING"
        and os.environ.get("CRM_OUTBOUND_BRAND")=="lanjing"
        and _flag("CRM_EMPLOYEE_SCOPED_WRITES_ENABLED"))
    approval_release=_flag("CRM_PERSONAL_APPROVAL_RELEASE_ENABLED")
    handoff_release=_flag("CRM_PERSONAL_HANDOFF_PREPARE_ENABLED")
    enqueue_release=_flag("CRM_PERSONAL_ENQUEUE_RELEASE_ENABLED")
    delivery_release=_flag("CRM_PERSONAL_DELIVERY_WRITER_RELEASE_ENABLED")
    # The existing physical signed handoff/SMTP writer is still 4193-bound.
    # This is a real transport implementation limit, NOT an Iris business
    # permission or a per-employee release flag. Future employee workers must
    # expose an equivalent account-bound protocol before their approval can
    # safely transition to the legacy-worker-visible approved state.
    unified_dispatch=bool(endpoint==IRIS_ENDPOINT
        and _flag('LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED')
        and _flag('LANJING_4193_STEP4_UNIFIED_CLIENT_ENABLED'))
    dispatch_adapter_ready=bool(
        (unified_dispatch and identity_ok) or
        (not unified_dispatch and email==IRIS and endpoint==IRIS_ENDPOINT))
    approval_ready=bool(identity_ok and signature_ok and company_ok
        and approval_release and dispatch_adapter_ready)

    health=(health_reader() if health_reader else _health(endpoint)) if identity_ok else {}
    if unified_dispatch:
        # New 4193 health is intentionally HUB-scoped, not falsely labeled as
        # Iris's individual mailbox.  Per-employee access is proven above by
        # the DB owner binding and at every signed queue/SMTP operation.
        health_ok=bool(isinstance(health,dict)
            and health.get('ok') is True
            and health.get('company_id')=='LANJING'
            and health.get('service')=='lanjing-unified-email-hub'
            and health.get('hub_port')==4193
            and health.get('account_isolated') is True
            and health.get('original_4192_business_engine_reused') is True
            and health.get('legacy_iris_scheduler_running_here') is False
            and health.get('unified_scheduler_running') is True
            and health.get('smtp_release_switch_enabled') is True)
    else:
        health_ok=(isinstance(health,dict)
            and health.get("ok") is True
            and health.get("company_id")=="LANJING"
            and str(health.get("mailbox_id") or "").lower()==email
            and endpoint==f"http://127.0.0.1:{health.get('port')}"
            and health.get("account_isolated") is True
            and health.get("mail_gate_version")==GATE_VERSION
            and health.get("scheduler_running") is True
            and health.get("m671_enqueue_release_enabled") is True
            and health.get("m670_smtp_release_enabled") is True
            and health.get("outbound_enabled") is True
            and health.get("read_only") is False)
    schedule_ready=bool(approval_ready and handoff_release and enqueue_release
        and delivery_release and health_ok)
    # The legacy Iris-only bridge advertises the M700 switch explicitly.
    # After the single-writer cutover, unified 4193 serves immediate replies
    # through the signed Step4 route and has no legacy M700 health key.
    immediate_ready=bool(schedule_ready
        and _flag("CRM_PERSONAL_IMMEDIATE_RELEASE_ENABLED")
        and (unified_dispatch or health.get("m700_immediate_release_enabled") is True))

    if not identity_ok:
        approval_reason="当前员工邮箱归属、账号状态或独立传输身份未通过"
    elif not signature_ok:
        approval_reason="本人企业邮箱签名未配置"
    elif not company_ok:
        approval_reason="澜晶员工写入环境未就绪"
    elif not approval_release:
        approval_reason="员工邮箱统一的真实外发审批尚未开放"
    elif not dispatch_adapter_ready:
        approval_reason="当前邮箱只有独立收件服务，尚无可核验的定时投递执行器"
    else:
        approval_reason=""
    if not approval_ready:
        schedule_reason=approval_reason
    elif not (handoff_release and enqueue_release and delivery_release):
        schedule_reason="员工邮箱统一交接、定时入队或回执写入尚未全部开放"
    elif not health_ok:
        schedule_reason="当前员工独立发件服务尚未通过身份、投递协议和定时器验收"
    else:
        schedule_reason=""

    return {
        "scope":"authenticated_employee_mailbox",
        "mailbox_address":email if len(row)==1 else None,
        "mailbox_identity_ready":identity_ok,
        "signature_configured":signature_ok,
        "dispatch_adapter_ready":dispatch_adapter_ready,
        "approval_available":approval_ready,
        "schedule_available":schedule_ready,
        "cancel_reconcile_available":bool(identity_ok and delivery_release),
        "immediate_send_available":immediate_ready,
        "automatic_approval_enabled":False,
        "automatic_scheduling_enabled":False,
        "approval_block_reason":approval_reason,
        "schedule_block_reason":schedule_reason,
        "release_flags":{
            "approval":approval_release,"handoff_prepare":handoff_release,
            "enqueue":enqueue_release,"delivery_writer":delivery_release,
            "transport_enqueue":(health_ok if unified_dispatch else
                bool(health.get("m671_enqueue_release_enabled"))),
            "smtp":(bool(health.get('smtp_release_switch_enabled'))
                     if unified_dispatch else
                bool(health.get("m670_smtp_release_enabled"))),
        },
        "service_health":{
            "healthy":health.get("ok") is True,
            "scheduler_running":(health.get('unified_scheduler_running') is True
                if unified_dispatch else health.get("scheduler_running") is True),
            "outbound_enabled":(bool(health_ok) if unified_dispatch else
                health.get("outbound_enabled") is True),
            "read_only":(not health_ok if unified_dispatch else
                health.get("read_only") is True),
        },
    }
