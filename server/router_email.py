"""CRM Email Outbox + 收发同步 + AI 回复分析 + 半自动跟进（步骤 1-9）。

AI/跟进只生成独立建议数据和 awaiting_approval 草稿；绝不自动批准、排程或发送。
"""
from __future__ import annotations

import datetime
import json
import os
import time
from typing import List, Optional, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel

import services as SV
import email_outbox_service as EOS
import email_delivery_uncertainty_service as EDUS
import email_cancelled_job_replacement as ECJR
import email_attachment_service as EAS
import email_legacy_attachment_snapshot as LEGACY_FILES
import email_mcp_client as EMC
import whatsapp_scheduler_client as WSC
import whatsapp_result_sync as WRS
import whatsapp_history_sync as WHS
import email_result_service as ERS
import email_result_sync as ERSYNC
import multi_sales_email_dispatch as SALES_EMAIL_DISPATCH
import multi_sales_email_policy as MULTI_EMAIL
import multi_sales_4193_legacy_draft_rebind as RETIRED_REBIND
import company_runtime_scope as COMPANY_SCOPE
import email_bounce_sync as EBSYNC
import email_reply_sync as ERPSYNC
import email_ai_service as EAIS
import multi_sales_legacy_ai_guard_m706 as OLD_AI_SCOPE
import multi_sales_provider_attribution_m709 as EXECUTION_SOURCE
import multi_sales_original_tools_m636 as OWNER_AI_TOOLS
import email_ai_provider as AIP
import email_reply_builder as ERB
import email_ai_sync as EAISYNC
import email_followup_service as EFU
import email_followup_sync as EFUSYNC
import email_signature_service as ESIG
import multi_sales_signature_settings as PERSONAL_SIGNATURES
import multi_sales_inbound_review as PERSONAL_REVIEWS
import multi_sales_onboarding as PERSONAL_ONBOARD
import multi_sales_suspended_jobs as PERSONAL_SUSPENDED
import multi_sales_notifications as SALES_NOTIFICATIONS
import sqlite3
import inbound_reply_task_service as IRT
import notification_service as NS
import notification_recovery_service as NRS
import p1_verification_service as P1VS
import p1_retry_lifecycle as P1RL
import luoke_business_context as LBC
import aq04g_send_time_refresh as AQ04G
import email_local_hours_policy as LOCAL_HOURS
import email_engagement_history_projection as ENG_HISTORY
import email_engagement_service as ENG
import email_upload_service as EUPLOAD
from db import IdGen, get_conn, now_str

router = APIRouter(prefix="/api", tags=["email-outbox"])
ACTOR = "web"


class AccountSignatureIn(BaseModel):
    signature_text: str
    show_logo: bool = True


def _authenticated_signature_actor(request: Request) -> str:
    import multi_sales_email_policy as MULTI_EMAIL
    if not MULTI_EMAIL.multi_mode_enabled():
        raise HTTPException(423, "多人邮箱配置尚未启用")
    actor = getattr(request.state, "crm_user_id", None)
    if not actor:
        raise HTTPException(401, "需要可信员工登录会话")
    return str(actor)


class EmployeeStageIn(BaseModel):
    username: str
    display_name: str
    email: str


class EmployeeShadowCheckIn(BaseModel):
    account_id: str
    local_port: int


def _verified_sales_admin(request: Request):
    from multi_sales_email_policy import multi_mode_enabled
    if not multi_mode_enabled():
        raise HTTPException(423,"多人身份验证尚未启用；员工预配置只能在安全维护流程中操作")
    actor=getattr(request.state,"crm_user_id",None)
    role=getattr(request.state,"crm_user_role",None)
    if not actor or role!="admin":
        raise HTTPException(403,"需要 CRM 管理员的可信登录会话")
    return actor


def _email_review_actor(request: Request | None) -> str:
    """Resolve the trusted owner of private outbox review data.

    The original single-user CRM is Alex's legacy entry point. Rows created
    before multi-employee attribution have a NULL sales_owner_user_id and
    remain Alex-owned. In signed multi-user mode, never fall back to Alex
    when the gateway identity is absent.
    """
    import multi_sales_identity as MULTI_SALES
    import sales_auth_context as SALES_AUTH
    actor = getattr(getattr(request, "state", None), "crm_user_id", None)
    if actor:
        return str(actor)
    if SALES_AUTH.enabled():
        raise HTTPException(401, "需要可信员工登录会话")
    return MULTI_SALES.ALEX_ID


def _email_review_scope_sql(request: Request | None, alias: str = "e"):
    """SQL scope for private drafts; sent conversation events stay shared."""
    import multi_sales_identity as MULTI_SALES
    actor = _email_review_actor(request)
    if actor == MULTI_SALES.ALEX_ID:
        # NULL/empty owner is the pre-multi-employee Alex legacy cohort.
        return f"COALESCE(NULLIF({alias}.sales_owner_user_id,''),?)=?", (
            MULTI_SALES.ALEX_ID, MULTI_SALES.ALEX_ID,
        )
    return f"{alias}.sales_owner_user_id=?", (actor,)


def _require_email_review_owner(row, request: Request | None) -> None:
    import multi_sales_identity as MULTI_SALES
    if not row:
        raise HTTPException(404, "email_outbox not found")
    actor = _email_review_actor(request)
    owner = str(dict(row).get("sales_owner_user_id") or MULTI_SALES.ALEX_ID)
    if owner != actor:
        # Use 404, not 403, so another employee cannot enumerate draft IDs.
        raise HTTPException(404, "email_outbox not found")


@router.get("/sales-onboarding/readiness")
def sales_onboarding_readiness(request:Request):
    actor=_verified_sales_admin(request)
    conn=get_conn()
    try:
        try:return PERSONAL_ONBOARD.preflight(conn,actor_user_id=actor,
                    credential_checker=PERSONAL_ONBOARD.keychain_password_present)
        except PERSONAL_ONBOARD.OnboardingError as exc:raise HTTPException(403,str(exc)) from exc
    finally:conn.close()


@router.post("/sales-onboarding/stage")
def sales_onboarding_stage(payload:EmployeeStageIn,request:Request):
    actor=_verified_sales_admin(request)
    conn=get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            result=PERSONAL_ONBOARD.stage(
                conn,actor_user_id=actor,username=payload.username,
                display_name=payload.display_name,email=payload.email,
            )
            conn.commit()
            return {"ok":True,**result}
        except (PERSONAL_ONBOARD.OnboardingError,sqlite3.IntegrityError) as exc:
            conn.rollback()
            raise HTTPException(409,str(exc)) from exc
        except Exception:
            conn.rollback()
            raise
    finally:conn.close()


@router.post("/sales-onboarding/shadow-email-health")
def sales_onboarding_shadow_email_health(payload:EmployeeShadowCheckIn,request:Request):
    actor=_verified_sales_admin(request)
    conn=get_conn()
    try:
        try:
            return PERSONAL_ONBOARD.shadow_health(
                conn,actor_user_id=actor,
                account_id=payload.account_id,port=payload.local_port,
            )
        except (PERSONAL_ONBOARD.OnboardingError,PERSONAL_ONBOARD.MAIL.MailboxIdentityError) as exc:
            raise HTTPException(403,str(exc)) from exc
    finally:conn.close()


class EmployeeActivateIn(BaseModel):
    user_id: str
    account_id: str
    local_port: int
    confirmation: str


class EmployeeCRMOnlyActivateIn(BaseModel):
    user_id: str
    account_id: str
    confirmation: str


@router.post("/sales-onboarding/activate-crm-only")
def sales_onboarding_activate_crm_only(payload:EmployeeCRMOnlyActivateIn,request:Request):
    actor=_verified_sales_admin(request)
    conn=get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            result=PERSONAL_ONBOARD.activate_crm_only(
                conn,actor_user_id=actor,user_id=payload.user_id,
                account_id=payload.account_id,confirmation=payload.confirmation,
                credential_checker=lambda username:PERSONAL_ONBOARD.keychain_password_present(
                    username,service="com.lanjing.crm.pilot.login"),
            )
            conn.commit()
            return result
        except (PERSONAL_ONBOARD.OnboardingError,sqlite3.IntegrityError) as exc:
            conn.rollback()
            raise HTTPException(409,str(exc)) from exc
        except Exception:
            conn.rollback()
            raise
    finally:conn.close()


class EmployeeSuspendIn(BaseModel):
    user_id: str
    confirmation: str


class EmployeeOutboundApproveIn(BaseModel):
    user_id: str
    account_id: str
    confirmation: str


@router.post("/sales-onboarding/activate-login")
def sales_onboarding_activate_login(payload:EmployeeActivateIn,request:Request):
    actor=_verified_sales_admin(request)
    conn=get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            result=PERSONAL_ONBOARD.activate_login(
                conn,actor_user_id=actor,user_id=payload.user_id,
                account_id=payload.account_id,local_port=payload.local_port,
                confirmation=payload.confirmation,
                credential_checker=PERSONAL_ONBOARD.keychain_password_present,
            )
            conn.commit()
            return result
        except (PERSONAL_ONBOARD.OnboardingError,PERSONAL_ONBOARD.MAIL.MailboxIdentityError) as exc:
            conn.rollback()
            raise HTTPException(409,str(exc)) from exc
        except Exception:
            conn.rollback()
            raise
    finally:conn.close()


@router.post("/sales-onboarding/suspend")
def sales_onboarding_suspend(payload:EmployeeSuspendIn,request:Request):
    actor=_verified_sales_admin(request)
    conn=get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            result=PERSONAL_ONBOARD.suspend_employee(
                conn,actor_user_id=actor,user_id=payload.user_id,
                confirmation=payload.confirmation,
            )
            conn.commit()
            return result
        except PERSONAL_ONBOARD.OnboardingError as exc:
            conn.rollback()
            raise HTTPException(409,str(exc)) from exc
        except Exception:
            conn.rollback()
            raise
    finally:conn.close()


@router.post("/sales-onboarding/enable-outbound")
def sales_onboarding_enable_outbound(payload:EmployeeOutboundApproveIn,request:Request):
    actor=_verified_sales_admin(request)
    conn=get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            result=PERSONAL_ONBOARD.enable_outbound(
                conn,actor_user_id=actor,user_id=payload.user_id,
                account_id=payload.account_id,confirmation=payload.confirmation,
                credential_checker=PERSONAL_ONBOARD.keychain_password_present,
            )
            conn.commit()
            return result
        except (PERSONAL_ONBOARD.OnboardingError,PERSONAL_ONBOARD.MAIL.MailboxIdentityError) as exc:
            conn.rollback()
            raise HTTPException(409,str(exc)) from exc
        except Exception:
            conn.rollback()
            raise
    finally:conn.close()


class SuspendedEmailReviewIn(BaseModel):
    confirmation: str


@router.get("/sales-onboarding/suspended-email-jobs")
def sales_suspended_email_jobs(request: Request, owner_user_id: str | None=None):
    actor=_verified_sales_admin(request)
    conn=get_conn()
    try:
        try:
            return {"ok":True,"items":PERSONAL_SUSPENDED.listing(
                conn,actor_user_id=actor,owner_user_id=owner_user_id)}
        except PERSONAL_SUSPENDED.SuspendedJobError as exc:
            raise HTTPException(403,str(exc)) from exc
    finally:
        conn.close()


@router.post("/sales-onboarding/suspended-email-jobs/{email_id}/inspect")
def sales_suspended_email_inspect(email_id: str,request: Request):
    actor=_verified_sales_admin(request)
    conn=get_conn()
    try:
        try:
            result=PERSONAL_SUSPENDED.inspect(conn,actor_user_id=actor,email_id=email_id)
            conn.commit()
            return {"ok":True,**result}
        except PERSONAL_SUSPENDED.SuspendedJobError as exc:
            conn.rollback()
            raise HTTPException(409,str(exc)) from exc
    finally:
        conn.close()


@router.post("/sales-onboarding/suspended-email-jobs/{email_id}/cancel")
def sales_suspended_email_cancel(email_id: str,payload: SuspendedEmailReviewIn,
                                 request: Request):
    actor=_verified_sales_admin(request)
    conn=get_conn()
    try:
        # Do not hold a CRM write lock while original MCP verifies/cancels;
        # final guarded UPDATE is the only business-state mutation.
        try:
            result=PERSONAL_SUSPENDED.cancel_scheduled(
                conn,actor_user_id=actor,email_id=email_id,
                confirmation=payload.confirmation)
            conn.commit()
            return result
        except PERSONAL_SUSPENDED.SuspendedJobError as exc:
            conn.rollback()
            raise HTTPException(409,str(exc)) from exc
        except Exception:
            conn.rollback()
            raise
    finally:
        conn.close()


@router.get("/email-accounts/mine")
def my_email_accounts(request: Request):
    """Only public connection status; no secrets/transport URLs in API."""
    actor = _authenticated_signature_actor(request)
    conn = get_conn()
    try:
        items = [dict(r) for r in conn.execute(
            """SELECT c.id,c.address_normalized,c.verification_status,
                      c.health_status,c.enabled,b.is_default,
                      COALESCE(p.status,'unconfigured') transport_status,
                      COALESCE(p.provider_type,'') provider_type,
                      COALESCE(s.version,0) signature_version,
                      0 pending_inbound_review
               FROM channel_accounts c
               JOIN user_channel_bindings b ON b.account_id=c.id
               JOIN crm_users u ON u.id=b.user_id
               LEFT JOIN mailbox_transport_profiles p ON p.mailbox_account_id=c.id
               LEFT JOIN email_account_signatures s ON s.account_id=c.id
               WHERE c.company_id='LANJING' AND c.channel='email'
                 AND b.user_id=? AND b.active=1 AND b.permission='owner'
                 AND u.status='active'
               ORDER BY b.is_default DESC,c.id""",(actor,)
        )]
        for item in items:
            item["pending_inbound_review"]=PERSONAL_REVIEWS.actionable_pending_count(
                conn,item["id"])
        return {"ok":True,"accounts":items}
    finally:
        conn.close()


class InboundReviewDecisionIn(BaseModel):
    stream: Literal["replies","bounces"]
    folder: str
    uidvalidity: str
    uid: int
    action: Literal["ignore","transfer","link_existing"]
    reason: str
    target_user_id: Optional[str] = None
    customer_id: Optional[str] = None


def _my_review_action(request: Request) -> str:
    return _authenticated_signature_actor(request)


@router.get("/email-inbound/assigned")
def my_delegated_inbound_reviews(request: Request, limit: int = 30):
    actor = _my_review_action(request)
    conn = get_conn()
    try:
        return {"ok":True,"items":PERSONAL_REVIEWS.list_assigned(conn,actor,limit=limit)}
    finally:
        conn.close()


@router.get("/email-inbound/transfer-users")
def inbound_review_transfer_users(request: Request):
    actor = _my_review_action(request)
    conn=get_conn()
    try:
        return {"ok":True,"items":[dict(r) for r in conn.execute(
            """SELECT id,display_name FROM crm_users
               WHERE status='active' AND id<>?
               ORDER BY display_name,id LIMIT 100""",(actor,),
        )]}
    finally:
        conn.close()


@router.get("/email-accounts/{account_id}/inbound-review/candidates")
def inbound_review_candidates(account_id: str,request: Request,stream: str,
                              folder: str,uidvalidity: str,uid: int):
    actor=_my_review_action(request)
    conn=get_conn()
    try:
        try:
            return {"ok":True,"items":PERSONAL_REVIEWS.candidates(
                conn,actor_user_id=actor,account_id=account_id,
                stream=stream,folder=folder,uidvalidity=uidvalidity,uid=uid)}
        except PERSONAL_REVIEWS.ReviewDecisionError as exc:
            raise HTTPException(403,str(exc)) from exc
    finally:
        conn.close()


@router.post("/email-accounts/{account_id}/inbound-review/decide")
def decide_personal_inbound_review(account_id: str,payload: InboundReviewDecisionIn,
                                  request: Request):
    actor=_my_review_action(request)
    conn=get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            result=PERSONAL_REVIEWS.decide(
                conn,actor_user_id=actor,account_id=account_id,
                stream=payload.stream,folder=payload.folder,uidvalidity=payload.uidvalidity,
                uid=payload.uid,action=payload.action,reason=payload.reason,
                target_user_id=payload.target_user_id,customer_id=payload.customer_id,
            )
            conn.commit()
            return result
        except PERSONAL_REVIEWS.ReviewDecisionError as exc:
            conn.rollback()
            raise HTTPException(403,str(exc)) from exc
        except Exception:
            conn.rollback()
            raise
    finally:
        conn.close()


@router.get("/email-accounts/{account_id}/inbound-review")
def my_mailbox_inbound_review(account_id: str, request: Request, limit: int=30):
    """Only account owner's held inbound metadata; no automatic matching."""
    actor = _authenticated_signature_actor(request)
    conn=get_conn()
    try:
        try:
            PERSONAL_SIGNATURES._owned(conn,actor,account_id)
        except PERSONAL_SIGNATURES.PersonalSignatureError as exc:
            raise HTTPException(403,str(exc)) from exc
        entries=[]
        requested=max(1,min(int(limit),50))
        for r in conn.execute(
            """SELECT account_id,stream,folder,uidvalidity,uid,reason,
                      evidence_json,created_at
               FROM email_account_inbound_review
               WHERE account_id=? AND status='needs_review'
               ORDER BY created_at DESC,stream,uid DESC""",
            (account_id,),
        ):
            row=dict(r)
            try: item=json.loads(row.pop("evidence_json"))
            except (ValueError,TypeError):item={}
            row["subject"]=str(item.get("subject") or "")[:180]
            row["from_addr"]=str(item.get("from_addr") or "")[:180]
            row["kind"]=str(item.get("kind") or "")[:30]
            if PERSONAL_REVIEWS.is_non_target_evidence(
                    conn,account_id,row["stream"],item):
                continue
            entries.append(row)
            if len(entries)>=requested:
                break
        return {"ok":True,"items":entries}
    finally:
        conn.close()


@router.get("/email-accounts/{account_id}/signature")
def get_personal_email_signature(account_id: str, request: Request):
    actor = _authenticated_signature_actor(request)
    conn = get_conn()
    try:
        try:
            return {"ok":True,"signature":PERSONAL_SIGNATURES.get(conn,actor,account_id)}
        except PERSONAL_SIGNATURES.PersonalSignatureError as exc:
            raise HTTPException(403,str(exc)) from exc
    finally:
        conn.close()


@router.put("/email-accounts/{account_id}/signature")
def update_personal_email_signature(account_id: str, payload: AccountSignatureIn,
                                    request: Request):
    actor = _authenticated_signature_actor(request)
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            result = PERSONAL_SIGNATURES.save(
                conn,actor,account_id,signature_text=payload.signature_text,
                show_logo=payload.show_logo,
            )
            conn.commit()
            return {"ok":True,**result}
        except PERSONAL_SIGNATURES.PersonalSignatureError as exc:
            conn.rollback()
            raise HTTPException(403,str(exc)) from exc
    finally:
        conn.close()


@router.post("/email-attachments/upload")
async def upload_email_attachment(request: Request):
    """Stage selected browser files; saving a draft is still a separate action."""
    return await EUPLOAD.receive_attachment(request, request.headers.get("X-Filename", ""))


def _beijing_now_minute() -> str:
    return datetime.datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M")


def _planned_time_expired(row: dict) -> bool:
    send_at = str(row.get("send_at_beijing") or "").strip().replace("T", " ")
    return bool(send_at and send_at[:16] <= _beijing_now_minute())


class EmailDraftIn(BaseModel):
    contact_id: Optional[str] = None
    task_id: Optional[str] = None
    to_addr: Optional[str] = None
    cc: Optional[str] = None
    subject: Optional[str] = None
    body_text: Optional[str] = None
    body_html: Optional[str] = None
    attachments: Optional[List[str]] = None
    send_at_beijing: Optional[str] = None
    send_at_utc: Optional[str] = None
    reason: Optional[str] = None


class DeliveryReplacementIn(BaseModel):
    send_at_beijing: str
    acknowledge_duplicate_risk: bool = False
    reason: str


@router.post('/email-outbox/{email_id}/create-replacement-draft')
def create_delivery_replacement_draft(email_id: str, payload: DeliveryReplacementIn, request: Request):
    """Clone an uncertain email exactly, preserving the original RFC thread.

    Only the send slot, identity-bound approval hash and audit identity change.
    The original quarantined SMTP job is never retried or marked undelivered.
    """
    actor=_email_review_actor(request)
    conn=get_conn()
    try:
        conn.execute('BEGIN IMMEDIATE')
        old=_need(conn,'email_outbox',email_id)
        _require_email_review_owner(old,request)
        if old.get('status') not in ('delivery_unconfirmed','failed'):
            raise HTTPException(409,'只有终态失败或待核实邮件可申请重新联系')
        if (old.get('sent_at') or old.get('crm_event_id') or
                old.get('delivery_status')=='smtp_accepted_archive_unverified' or
                old.get('smtp_status') in ('accepted','sent')):
            raise HTTPException(409,'存在 SMTP 接受或发送成功证据，禁止重发')
        if not payload.acknowledge_duplicate_risk:
            raise HTTPException(409,'请确认原邮件可能已投递及重复发送风险')
        if len(payload.reason.strip())<8:
            raise HTTPException(400,'请填写至少8字的重新联系理由')
        try:
            planned=datetime.datetime.fromisoformat(payload.send_at_beijing.replace('T',' '))
            now=datetime.datetime.now(ZoneInfo('Asia/Shanghai')).replace(tzinfo=None)
            if planned.tzinfo or planned<=now+datetime.timedelta(minutes=5):raise ValueError()
        except (ValueError,TypeError,OverflowError):
            raise HTTPException(400,'请设置至少5分钟后的北京时间')
        existing=conn.execute("SELECT id FROM email_outbox WHERE ai_metadata_json LIKE ? AND status NOT IN ('cancelled','rejected') LIMIT 1",('%"replacement_of": "'+email_id+'"%',)).fetchone()
        if existing:raise HTTPException(409,'已有替代草稿：'+existing[0])
        import multi_sales_identity as IDENTITY
        if str(old.get('sales_owner_user_id') or IDENTITY.ALEX_ID)!=actor:
            raise HTTPException(403,'仅原发件负责人可重新联系')
        _validate_links(conn,old['customer_id'],old.get('contact_id'),None)
        EOS.resolve_attachments(old)
        new_id=IdGen(conn,'email_outbox','EML').next()
        created_at=now_str()
        metadata={'manual_recipient_authorization':{
                      'source':'crm_user_editor',
                      'addresses':EOS.recipient_addresses(old),'at':created_at},
                  'replacement_of':email_id,
                  'replacement_risk_acknowledged':True,
                  'replacement_reason':payload.reason.strip(),
                  'replacement_requested_by':actor}
        # The visible content and reply thread are identical, but an old
        # engagement pixel/link belongs to its own mail identity and must
        # never be copied into the replacement draft.
        clean_html=ENG.clean_verified_replacement_html(
            conn,email_id,str(old.get('body_html') or ''))
        unhashed={**old,'body_html':clean_html,'send_at_beijing':payload.send_at_beijing,
                  'mailbox_account_id':None,'sales_owner_user_id':None,
                  'sender_identity_hash':None,'signature_snapshot_hash':None}
        conn.execute('''INSERT INTO email_outbox(
            id,customer_id,contact_id,to_addr,cc,subject,body_text,body_html,
            attachments_json,send_at_beijing,reply_to_inbound_id,in_reply_to,
            references_json,status,approval_status,content_hash,created_at,
            updated_at,ai_metadata_json
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',(
            new_id,old['customer_id'],old.get('contact_id'),old.get('to_addr'),
            old.get('cc'),old.get('subject'),old.get('body_text'),
            clean_html,old.get('attachments_json'),
            payload.send_at_beijing,old.get('reply_to_inbound_id'),
            old.get('in_reply_to'),old.get('references_json') or '[]',
            'awaiting_approval','awaiting_approval',
            EOS.compute_content_hash(unhashed),created_at,created_at,
            json.dumps(metadata,ensure_ascii=False)))
        MULTI_EMAIL.freeze_new_draft(conn,new_id)
        copied=dict(_need(conn,'email_outbox',new_id))
        identical=('customer_id','contact_id','to_addr','cc','subject',
                   'body_text','attachments_json',
                   'reply_to_inbound_id','in_reply_to','references_json')
        if (any(copied.get(field)!=old.get(field) for field in identical)
            or str(copied.get('body_html') or '')!=clean_html
            or copied.get('sales_owner_user_id')!=old.get('sales_owner_user_id')
            or copied.get('mailbox_account_id')!=old.get('mailbox_account_id')
            or copied['content_hash']!=EOS.compute_content_hash(copied)):
            raise HTTPException(409,'新草稿未能完整保留原邮件内容、附件、线程及发件身份；已撤销创建')
        SV.log_change(conn,'email_outbox',new_id,'replacement_draft_created',None,'awaiting_approval',
                      reason='源邮件 '+email_id+'；原 To/CC/主题/正文/附件/RFC 线程保持一致；原追踪标记重置；须重新审批',actor=actor)
        conn.commit()
        return {'ok':True,'id':new_id,'replacement_of':email_id,'status':'awaiting_approval'}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


class EmailDraftPatch(BaseModel):
    contact_id: Optional[str] = None
    task_id: Optional[str] = None
    to_addr: Optional[str] = None
    cc: Optional[str] = None
    subject: Optional[str] = None
    body_text: Optional[str] = None
    body_html: Optional[str] = None
    attachments: Optional[List[str]] = None
    send_at_beijing: Optional[str] = None
    manual_send_time_override: Optional[bool] = None
    send_at_utc: Optional[str] = None
    expected_content_hash: Optional[str] = None
    reason: Optional[str] = None


class EmailApprovalIn(BaseModel):
    expected_content_hash: str
    approved_by: Optional[str] = "user"
    reason: Optional[str] = None
    confirm_country_policy_exception: bool = False


class EmailAIIgnoreIn(BaseModel):
    reason: Optional[str] = None


class EmailApprovalRevokeIn(BaseModel):
    reason: Optional[str] = None


class EmailDispatchIn(BaseModel):
    expected_content_hash: str
    reason: Optional[str] = None
    p1_task_id: Optional[str] = None
    p1_verification_id: Optional[str] = None


class EmailRescheduleIn(BaseModel):
    expected_content_hash: str
    send_at_beijing: str
    reason: Optional[str] = None


class EmailCancelScheduleIn(BaseModel):
    reason: Optional[str] = None


class EmailCollisionResolveIn(BaseModel):
    reason: Optional[str] = None


class EmailAIAnalyzeIn(BaseModel):
    create_draft: bool = True
    feedback: Optional[str] = None


class EmailAIReanalyzeIn(BaseModel):
    feedback: str


class EmailAIProviderSettingsIn(BaseModel):
    model: Optional[str] = None
    enabled: Optional[bool] = None
    default_reasoning_effort: Optional[str] = None
    initial_outreach_reasoning_effort: Optional[str] = None


class EmailAIProviderTestIn(BaseModel):
    model: str
    # Kept for old clients only. Provider probes no longer use a hard timeout.
    timeout_seconds: Optional[int] = None


class EmailSignatureSettingsIn(BaseModel):
    signature_text: str
    show_logo: bool = True


class EmailAIManualDraftIn(BaseModel):
    reason: Optional[str] = None
    subject: Optional[str] = None
    body_text: Optional[str] = None


class EmailFollowupGenerateIn(BaseModel):
    create_draft: bool = True


_EDITABLE = {
    "contact_id", "task_id", "to_addr", "cc", "subject", "body_text", "body_html",
    "attachments_json", "send_at_beijing", "send_at_utc",
    # These fields are generated SERVER-SIDE from the verified actual parent
    # when editing a follow-up. EmailDraftPatch never accepts client overrides.
    "in_reply_to", "references_json",
}

_PRE_SEND_STATUSES = {"draft", "awaiting_approval", "approved"}
_REVIEW_HOLD_STATUSES = {"draft", "awaiting_approval"}


def _need(conn, table: str, rid: str) -> dict:
    row = conn.execute(f"SELECT * FROM {table} WHERE id=?", (rid,)).fetchone()
    if not row:
        raise HTTPException(404, f"{table} {rid} not found")
    return dict(row)


def _ensure_reply_context_current(conn, email_id: str) -> None:
    stale = conn.execute(
        "SELECT id,event_id FROM email_reply_analysis WHERE reply_outbox_id=? AND status='stale' LIMIT 1",
        (email_id,),
    ).fetchone()
    if stale:
        raise HTTPException(409, f"该邮件草稿基于旧客户回复 {stale['event_id']}，客户已有更新消息；请重新处理最新回复")


def _reply_inbound(conn, row: dict) -> Optional[dict]:
    inbound_id = _clean_text(row.get("reply_to_inbound_id"))
    if not inbound_id:
        return None
    inbound = conn.execute("SELECT * FROM email_inbound WHERE id=?", (inbound_id,)).fetchone()
    if not inbound:
        raise HTTPException(409, f"回复邮件关联的原始来信 {inbound_id} 不存在，禁止发送")
    return dict(inbound)


def _ensure_visible_reply_quote(conn, row: dict) -> None:
    """Keep CRM approval/preflight aligned with Email MCP RFC-thread safety.

    Any message carrying In-Reply-To is an RFC-threaded reply, including a
    follow-up to our own previous outbound message.  The transport layer
    requires a human-visible quoted parent for all such messages, so CRM must
    fail early at approval instead of allowing a scheduled job to fail later.
    """
    inbound = _reply_inbound(conn, row)
    threaded = bool(_clean_text(row.get("in_reply_to")))
    if not inbound and not threaded:
        return
    if not ERB.has_visible_reply_quote(row.get("body_text"), row.get("body_html")):
        if inbound:
            detail = "该邮件是客户回复邮件，但正文缺少可见的原邮件引用。请重新编辑/保存草稿，系统会自动补回引用后再审批。"
        else:
            detail = "该邮件已绑定原邮件线程（In-Reply-To / References），但正文缺少可见的原邮件引用；禁止批准/发送。请先补入直接父邮件引用。"
        raise HTTPException(409, detail)


def _ensure_followup_thread_integrity(conn, row: dict) -> None:
    """Repair legacy same-recipient no-reply drafts that lost their parent thread.

    Old drafts may have been generated before outbound-thread quoting was enforced.
    If a no-reply follow-up has a real same-recipient sent parent, approval/dispatch
    must not proceed unless RFC threading and the human-visible quote are both
    present.  Repair is local-only and invalidates any prior approval.
    """
    task_id = _clean_text(row.get("task_id"))
    if not task_id:
        return
    task_row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not task_row:
        return
    task = dict(task_row)
    if not EFU._is_no_reply_followup_task(task):
        return
    if "退信恢复" in str(task.get("action") or ""):
        return

    contact = None
    contact_id = _clean_text(row.get("contact_id"))
    if contact_id:
        contact_row = conn.execute(
            "SELECT * FROM contacts WHERE id=? AND customer_id=?",
            (contact_id, row.get("customer_id")),
        ).fetchone()
        if contact_row:
            contact = dict(contact_row)
    if not contact:
        to_addr = _clean_text(row.get("to_addr"))
        if to_addr:
            contact_row = conn.execute(
                """SELECT * FROM contacts
                   WHERE customer_id=? AND LOWER(TRIM(COALESCE(email,'')))=LOWER(TRIM(?))
                   ORDER BY is_primary DESC,id LIMIT 1""",
                (row.get("customer_id"), to_addr),
            ).fetchone()
            if contact_row:
                contact = dict(contact_row)
    if not contact:
        raise HTTPException(409, "该二次跟进无法确认原收件联系人，禁止以回复线程发送；请先核对联系人")

    parent = EFU._linked_outbound_thread_parent(conn, task, contact)
    if not parent:
        raise HTTPException(
            409,
            "该二次跟进找不到同一收件人的真实已发送父邮件/Message-ID，禁止伪造 Re: 线程；请先核对原邮件",
        )

    expected_parent, expected_refs = ERB.reply_thread_fields(parent)
    current_parent = _clean_text(row.get("in_reply_to"))
    try:
        current_refs = json.loads(row.get("references_json") or "[]")
    except Exception:
        current_refs = []
    if not isinstance(current_refs, list):
        current_refs = []
    current_refs = [str(x).strip() for x in current_refs if str(x).strip()]
    quote_ok = ERB.has_matching_parent_quote(
        row.get("body_text"),row.get("body_html"),parent)
    if (
        current_parent == expected_parent
        and expected_parent in current_refs
        and quote_ok
    ):
        return

    if row.get("status") not in _PRE_SEND_STATUSES:
        raise HTTPException(
            409,
            "该二次跟进缺少完整原线程引用，且已进入发送流程，不能自动修改；请先停止发送任务",
        )

    editable = ERB.editable_reply_text(row.get("body_text"))
    repaired_text,repaired_html = ERB.append_parent_quote_preserving_existing(
        row.get("body_text"),row.get("body_html"),parent)
    repaired = dict(row)
    repaired.update({
        "body_text": repaired_text,
        "body_html": repaired_html,
        "in_reply_to": expected_parent or None,
        "references_json": json.dumps(expected_refs, ensure_ascii=False),
    })
    repaired_hash = EOS.compute_content_hash(repaired)
    now = now_str()
    repaired_status = "draft" if row.get("status") == "draft" else "awaiting_approval"
    conn.execute(
        """UPDATE email_outbox SET
             body_text=?,body_html=?,in_reply_to=?,references_json=?,
             content_hash=?,status=?,approval_status='awaiting_approval',
             approved_content_hash=NULL,approved_at=NULL,approved_by=NULL,
             error=NULL,updated_at=?
           WHERE id=?""",
        (
            repaired_text,
            repaired_html,
            expected_parent or None,
            json.dumps(expected_refs, ensure_ascii=False),
            repaired_hash,
            repaired_status,
            now,
            row["id"],
        ),
    )
    SV.log_change(
        conn,
        "email_outbox",
        row["id"],
        "thread_integrity",
        current_parent or "missing",
        expected_parent or "missing",
        reason="二次开发缺少原邮件引用；自动补齐直接父邮件、可见引用并撤销旧批准",
        actor="system",
    )
    if row.get("approval_status") == "approved":
        SV.log_change(
            conn,
            "email_outbox",
            row["id"],
            "approval_status",
            "approved",
            "awaiting_approval",
            reason="补齐原线程引用后 content_hash 变化，旧批准自动失效",
            actor="system",
        )
    conn.commit()
    raise HTTPException(
        409,
        "检测到旧二次开发草稿缺少原邮件引用，系统已自动补回上一封真实邮件并撤销旧批准。请刷新后重新审核。",
    )


def _followup_parent_for_editor(conn, row: dict, changes: dict) -> Optional[dict]:
    """Lock an edited same-recipient follow-up to the actual sent parent.

    A user may edit the current text but cannot silently replace the old
    recipient while retaining that recipient's RFC thread. Do not invent a
    parent from a matching 'Re:' subject.
    """
    task_id = _clean_text(changes.get("task_id", row.get("task_id")))
    if not task_id:
        return None
    task_row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not task_row:
        return None
    task = dict(task_row)
    if not EFU._is_no_reply_followup_task(task):
        return None
    if "退信恢复" in str(task.get("action") or "") or task.get("task_type")=="referral_followup":
        return None
    # Explicit contact switch to a different buyer cannot reuse an old quote
    # thread. The user should create a fresh draft instead.
    original_recipient = _clean_text(row.get("to_addr")) or ""
    recipient = _clean_text(changes.get("to_addr", row.get("to_addr"))) or ""
    if recipient.casefold()!=original_recipient.casefold():
        raise HTTPException(
            409,"原报价跟进不能在编辑时更换收件人并沿用旧线程；请为新联系人创建独立邮件草稿")
    cid = _clean_text(row.get("contact_id"))
    if changes.get("contact_id") != row.get("contact_id") and "contact_id" in changes:
        raise HTTPException(
            409,"原报价跟进不能直接更换关联联系人；请新建独立草稿，避免混淆客户线程")
    contact = conn.execute(
        "SELECT * FROM contacts WHERE id=? AND customer_id=?",
        (cid,row.get("customer_id")),
    ).fetchone() if cid else None
    if not contact:
        raise HTTPException(409,"跟进草稿的原联系人不存在，不能自动重建原报价线程")
    if recipient.casefold()!=str(contact["email"] or "").strip().casefold():
        raise HTTPException(409,"跟进收件人与原联系人邮箱不一致，禁止沿用旧邮件线程")
    parent = EFU._linked_outbound_thread_parent(conn,task,dict(contact))
    if not parent or not str(parent.get("message_id") or "").strip():
        raise HTTPException(409,"无法找到已发送原报价的真实 Message-ID，禁止保存伪造线程")
    return parent


def _clean_text(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    value = str(value).strip()
    return value or None


def _attachments_json(items: Optional[List[str]]) -> str:
    clean = []
    seen = set()
    for raw in items or []:
        value = str(raw).strip()
        if not value or value in seen:
            continue
        seen.add(value)
        clean.append(value)
    return json.dumps(clean, ensure_ascii=False)


def _validate_links(conn, customer_id: str,
                    contact_id: Optional[str], task_id: Optional[str]) -> Optional[dict]:
    contact = None
    if contact_id:
        contact = _need(conn, "contacts", contact_id)
        if contact["customer_id"] != customer_id:
            raise HTTPException(400, "contact_id 不属于当前客户")
    if task_id:
        task = _need(conn, "tasks", task_id)
        if task["customer_id"] != customer_id:
            raise HTTPException(400, "task_id 不属于当前客户")
    return contact


def _decode(row, conn=None) -> dict:
    d = dict(row)
    d["manual_send_time_override"] = LOCAL_HOURS.owner_manual_time(d)
    raw = d.pop("attachments_json", None)
    try:
        d["attachments"] = json.loads(raw or "[]")
    except (TypeError, json.JSONDecodeError):
        d["attachments"] = []
    raw_bounces = d.get("bounced_recipients_json")
    try:
        d["bounced_recipients"] = json.loads(raw_bounces or "[]")
    except (TypeError, json.JSONDecodeError):
        d["bounced_recipients"] = []
    raw_results = d.get("recipient_results_json")
    try:
        d["recipient_results"] = json.loads(raw_results or "[]")
    except (TypeError, json.JSONDecodeError):
        d["recipient_results"] = []
    raw_initial_ai = d.get("ai_metadata_json")
    try:
        d["ai_metadata"] = json.loads(raw_initial_ai or "{}")
    except (TypeError, json.JSONDecodeError):
        d["ai_metadata"] = {}
    d["approval_valid"] = EOS.approval_valid(d)
    d["country_policy_warning"] = False
    d["country_policy_confirmed"] = False
    if conn is not None and d.get("customer_id"):
        import email_country_policy_exception as COUNTRY_EXCEPTION
        country_row = conn.execute(
            "SELECT * FROM customers WHERE id=?",(d["customer_id"],)
        ).fetchone()
        if country_row:
            country = dict(country_row)
            d["country_policy_warning"] = COUNTRY_EXCEPTION.eligibility(country)
            d["country_policy_confirmed"] = COUNTRY_EXCEPTION.valid(conn,d,country)
            import manual_owner_intake_exclusion as OWNER_INTAKE
            d["owner_manual_intake_release"] = OWNER_INTAKE.permitted(
                conn,d,country)
    import lanjing_web_form_reply_evidence as WEB_FORM_REPLY
    d["verified_web_form_reply"] = bool(
        conn is not None and LBC.PUBLIC_BRAND == "lanjing"
        and WEB_FORM_REPLY.verified_manual_form_response(conn,d))
    d["development_local_hours_required"] = bool(
        LBC.PUBLIC_BRAND == "lanjing" and LOCAL_HOURS.is_development(d)
        and not d["verified_web_form_reply"]
        and not d["manual_send_time_override"])

    d["attachment_audit"] = EAS.audit(d)
    d["external_id"] = d.get("id")
    d["planned_time_expired"] = _planned_time_expired(d)
    # Draft provenance is an audit label, never a prerequisite for approval.
    # Keep legacy flags as harmless compatibility fields for older clients.
    d["ai_origin_blocked"] = False
    if conn is not None and LBC.PUBLIC_BRAND == "lanjing":
        import manual_email_recipient_preflight as MANUAL_RECIP
        d["manual_recipient_draft"] = MANUAL_RECIP.is_manual(conn,d)
        d["recipient_verification"] = (
            MANUAL_RECIP.cached(d) if d["manual_recipient_draft"] else None)
    d["legacy_ai_durable_schedule"] = False
    if d.get("status") == "failed":
        if d.get("crm_event_id") or d.get("sent_at") or d.get("smtp_status") == "sent":
            d["retry_state"], d["retry_reason"] = "blocked_sent", "已有发送成功证据，禁止重试"
        elif not d.get("approval_valid"):
            d["retry_state"], d["retry_reason"] = "reapprove", "当前批准版本已失效，需要重新审批"
        elif d.get("smtp_message_id") or d.get("email_mcp_msgid"):
            d["retry_state"], d["retry_reason"] = "sync_required", "已有发送/排程标识，必须先同步 Email MCP 结果"
        else:
            if d.get("planned_time_expired"):
                d["retry_state"], d["retry_reason"] = "verify_then_retry", "原计划时间已过；可安全核验后立即发送，或重新设定时间"
            else:
                d["retry_state"], d["retry_reason"] = "verify_then_retry", "可尝试重新定时；系统会先确认 Email MCP 不存在旧 durable job"
    return d


def _select_one(conn, email_id: str):
    return conn.execute(
        """SELECT e.*,
                  ct.name contact_name, ct.email contact_email,
                  t.action task_action, t.status task_status
           FROM email_outbox e
           LEFT JOIN contacts ct ON ct.id=e.contact_id
           LEFT JOIN tasks t ON t.id=e.task_id
           WHERE e.id=?""",
        (email_id,),
    ).fetchone()


def _decode_approval_row(row, conn=None) -> dict:
    d = _decode(row, conn)
    d['legacy_unbound_cutover_blocked']=bool(
        MULTI_EMAIL.legacy_alex_retired()
        and not d.get('mailbox_account_id')
        and d.get('status') in ('draft','awaiting_approval','approved'))
    for key in ("ai_risk_flags_json", "followup_risk_flags_json"):
        raw = d.get(key)
        try:
            d[key[:-5]] = json.loads(raw or "[]")
        except (TypeError, json.JSONDecodeError):
            d[key[:-5]] = []
    if d.get("ai_origin_blocked"):
        d["source_kind"] = "legacy_template"
    elif (str(d.get("ai_provider") or "").strip().lower() in {"codex","http","antigravity"}
          and str(d.get("ai_prompt_version") or "").startswith("initial-outreach")):
        d["source_kind"] = "ai_initial_outreach"
    elif d.get("followup_generation_id"):
        d["source_kind"] = "semi_auto_followup"
    elif d.get("ai_analysis_id"):
        d["source_kind"] = "ai_reply"
    elif d.get("task_id"):
        d["source_kind"] = "task"
    else:
        d["source_kind"] = "manual"
    return d


@router.get("/email-approvals")
def list_email_approvals(sent_history_limit: int = 100,
                         request: Request = None):
    """Central human-review queue for this employee's own pre-send drafts.

    Customer conversation events remain company-shared. Drafts, approval state,
    sender identity and mailbox history are strictly employee-owned.
    """
    import email_terminal_review_policy as TERMINAL_REVIEW
    conn = get_conn()
    try:
        owner_where, owner_args = _email_review_scope_sql(request, "e")
        items = [
            _decode_approval_row(r, conn)
            for r in conn.execute(
                f"""SELECT e.*,
                          c.name customer_name,c.country customer_country,
                          c.status customer_status,c.priority customer_priority,
                          c.excluded customer_excluded,c.merged_into customer_merged_into,
                          ct.name contact_name,ct.email contact_email,
                          ct.verify_result contact_verify_result,
                          ct.is_do_not_send contact_do_not_send,
                          t.action task_action,t.status task_status,
                          t.due_date task_due_date,t.note task_note,t.kind task_kind,t.is_send task_is_send,
                          a.id ai_analysis_id,a.inbound_id ai_inbound_id,a.event_id reply_context_event_id,
                          a.status ai_analysis_status,a.summary ai_summary,
                          a.risk_flags_json ai_risk_flags_json,
                          re.channel reply_context_channel,re.occurred_at_bj reply_context_occurred_at_bj,
                          re.subject reply_context_subject,re.body reply_context_body,re.summary reply_context_summary,
                          f.id followup_generation_id,f.task_id followup_task_id,f.status followup_status,
                          f.anchor_at followup_anchor_at,f.summary followup_summary,
                          f.risk_flags_json followup_risk_flags_json,
                          f.block_reason followup_block_reason,
                          (SELECT l.reason FROM change_log l
                           WHERE l.entity='email_outbox'
                             AND l.entity_id=e.id
                             AND l.field='review_held_at'
                             AND l.new_value IS NOT NULL
                             AND trim(l.new_value)<>''
                           ORDER BY l.id DESC LIMIT 1) hold_audit_reason
                   FROM email_outbox e
                   JOIN customers c ON c.id=e.customer_id
                   LEFT JOIN contacts ct ON ct.id=e.contact_id
                   LEFT JOIN tasks t ON t.id=e.task_id
                   LEFT JOIN email_reply_analysis a ON a.reply_outbox_id=e.id
                   LEFT JOIN events re ON re.id=a.event_id
                   LEFT JOIN email_followup_generation f ON f.outbox_id=e.id
                   WHERE {owner_where}
                     AND e.status IN ('draft','awaiting_approval','approved','scheduled','sending','failed','delivery_unconfirmed')
                     AND NOT ({TERMINAL_REVIEW.TERMINAL_TEST_SQL})
                   ORDER BY
                     CASE e.status
                       WHEN 'awaiting_approval' THEN 0
                       WHEN 'draft' THEN 1
                       WHEN 'approved' THEN 2
                       WHEN 'scheduled' THEN 3
                       WHEN 'sending' THEN 4
                       WHEN 'failed' THEN 5
                       WHEN 'delivery_unconfirmed' THEN 6
                       ELSE 7
                     END,
                     e.needs_attention DESC,
                     e.updated_at DESC,e.id DESC""",
                owner_args,
            )
        ]
        # Attach finite generic-review status to the already employee-scoped
        # approval rows. Never run a second unscoped approval query.
        import database_access as DB_ACCESS
        if items and DB_ACCESS.table_exists(conn, "lanjing_generic_draft_reviews"):
            ids=[row["id"] for row in items]
            reviews={}
            for offset in range(0,len(ids),200):
                chunk=ids[offset:offset+200]
                marks=",".join("?" for _ in chunk)
                for review in conn.execute(
                    f"""SELECT email_id,state,deadline_date,research_attempts,
                               generation_attempts,reason,replacement_email_id
                        FROM lanjing_generic_draft_reviews
                        WHERE email_id IN ({marks})""",chunk):
                    reviews[review["email_id"]]=dict(review)
            for item in items:
                if item["id"] in reviews:
                    item["generic_mailbox_review"]=reviews[item["id"]]
        # Pre-SMTP refused engineering tests are immutable audit history,
        # never actionable customer mail. Keep them out of the unbounded
        # human-work queue and return only a bounded owner-scoped sample.
        terminal_history=TERMINAL_REVIEW.history(conn,owner_where,owner_args)
        # The visible Alex page uses THIS legacy /api/email-approvals route,
        # not the personal adapter's endpoint. A previous change exposed the
        # new parallel-research read model ONLY through that adapter, making
        # the real Alex page show '采购联系人并行开发 · 0 项' after a successful
        # durable POST. Carry the same verified, owner-scoped projection
        # through BOTH live routes; the request remains read-only.
        personal_overlay=bool(any(x.get("mailbox_account_id") for x in items)
            and os.environ.get(
                "LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED")=="1"
            and os.environ.get(
                "LANJING_4193_STEP4_UNIFIED_CLIENT_ENABLED")=="1")
        has_manual_research=DB_ACCESS.table_exists(conn,"lanjing_manual_info_followup_requests")
        parallel_research=[]
        if personal_overlay or has_manual_research:
            import multi_sales_original_views_m631 as PERSONAL_VIEWS
            signed_actor=_email_review_actor(request)
            projection=PERSONAL_VIEWS.approvals(
                conn,signed_actor,sent_history_limit=0)
            parallel_research=projection.get("parallel_research",[])
            scoped={x["id"]:x for x in projection.get("items",[])}
            # The source draft remains in the normal approval queue and its
            # distinct parallel-research status must survive every refresh.
            for item in items:
                projected=scoped.get(item["id"])
                if projected and "manual_info_handoff" in projected:
                    item["manual_info_handoff"]=projected["manual_info_handoff"]
        if personal_overlay:
            fields=("personal_release","approval_available",
                    "schedule_available","send_available","cancel_available",
                    "reconcile_available","approval_block_reason",
                    "schedule_block_reason","legacy_approval_restorable",
                    "personal_handoff_state","personal_immediate_state",
                    "outbound_parent_verified",
                    "legacy_parent_attention_resolved",
                    "legacy_scheduled_attention_resolved",
                    "needs_attention_display")
            for item in items:
                projected=scoped.get(item["id"])
                if not projected or not item.get("mailbox_account_id"):
                    continue
                for field in fields:
                    if field in projected:item[field]=projected[field]
            # Signed read-only 4193 status; the CRM row is not modified.
            import multi_sales_4193_result_overlay as REMOTE_RESULT
            REMOTE_RESULT.annotate(conn,items,signed_actor)
        sent_total = conn.execute(
            f"""SELECT COUNT(*) FROM email_outbox e
                WHERE {owner_where}
                  AND e.status IN ('sent','sent_archive_failed')""",
            owner_args,
        ).fetchone()[0]
        today_bj = datetime.datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
        sent_today = conn.execute(
            f"""SELECT COUNT(*) FROM email_outbox e
                WHERE {owner_where}
                  AND e.status IN ('sent','sent_archive_failed')
                  AND substr(COALESCE(NULLIF(e.sent_at,''),e.updated_at),1,10)=?""",
            (*owner_args,today_bj),
        ).fetchone()[0]
        history_limit = max(0, min(int(sent_history_limit or 0), 100))
        tracking_fields,tracking_joins=ENG_HISTORY.sql_parts(conn)
        sent_history = [] if history_limit == 0 else [
            dict(r)
            for r in conn.execute(
                f"""SELECT e.id,e.customer_id,e.to_addr,e.cc,e.subject,
                          e.status,e.smtp_status,e.archive_status,e.delivery_status,
                          e.bounced_recipients_json,e.last_bounce_reason,
                           e.sent_at,e.updated_at,e.smtp_message_id,
                           c.name customer_name,c.country customer_country,
                           ct.name contact_name,ct.email contact_email,
                           {tracking_fields}
                   FROM email_outbox e
                   JOIN customers c ON c.id=e.customer_id
                   LEFT JOIN contacts ct ON ct.id=e.contact_id
                   {tracking_joins}
                   WHERE {owner_where}
                     AND e.status IN ('sent','sent_archive_failed')
                   ORDER BY COALESCE(e.sent_at,e.updated_at) DESC,e.id DESC
                   LIMIT ?""",
                (*owner_args,history_limit),
            )
        ]
        counts = {
            "total": len(items),
            "legacy_ai_scheduled": 0,
            "legacy_ai_review": 0,
            "awaiting_approval": sum(1 for x in items
                if x.get("status") == "awaiting_approval"
                and not x.get('legacy_unbound_cutover_blocked')
                and not x.get("review_held_at")),
            "legacy_unbound":sum(1 for x in items
                if x.get('legacy_unbound_cutover_blocked') and not x.get('review_held_at')),
            "draft": sum(1 for x in items if x.get("status") == "draft" and not x.get("review_held_at")),
            "held": sum(1 for x in items if x.get("status") in _REVIEW_HOLD_STATUSES and x.get("review_held_at")),
            "approved": sum(
                1 for x in items
                if x.get("status") == "approved"
                and x.get("approval_valid") is True
                and not x.get('legacy_unbound_cutover_blocked')
            ),
            "scheduled": sum(1 for x in items if x.get("status") == "scheduled" and not x.get("remote_delivery_unconfirmed")),
            "sending": sum(1 for x in items if x.get("status") == "sending"),
            "failed": sum(1 for x in items if x.get("status") == "failed"),
            "delivery_unconfirmed": sum(1 for x in items if x.get("status") == "delivery_unconfirmed" or x.get("remote_delivery_unconfirmed")),
            "attention": sum(
                1 for x in items
                if not x.get("review_held_at") and (
                    x.get("status") == "failed"
                    or x.get("remote_delivery_unconfirmed")
                    or x.get("ai_origin_blocked")
                    or x.get("needs_attention_display",x.get("needs_attention"))
                    or x.get('legacy_unbound_cutover_blocked')
                    or x.get("contact_do_not_send")
                    or (x.get("customer_excluded")
                        and not x.get("owner_manual_intake_release"))
                    or x.get("customer_merged_into")
                    or x.get("ai_risk_flags")
                    or x.get("followup_risk_flags")
                )
            ),
            "sent": sent_total,
            "sent_today": sent_today,
        }
        return {
            "items": items,
            "parallel_research": parallel_research,
            # Status-only: no secret key or personal email address in JSON.
            # Exactly the same settings as the pre-AI provider hard gate.
            "email_verification":__import__(
                "quickemailverification_service").status_snapshot(conn),
            "counts": counts,
            "sent_history": sent_history,
            "sent_history_limit": history_limit,
            "terminal_failure_history": terminal_history,
            "scope": "current_employee_owned_email_only",
        }
    finally:
        conn.close()


@router.post("/email-outbox/{email_id}/rebind-retired-mailbox")
def rebind_retired_unbound_approved_draft(
        email_id:str,payload:RETIRED_REBIND.RebindIn,request:Request):
    """Owner-confirmed restoration from retired 4192 to real 4193 mailbox.

    The original 4180 Alex CRM uses this router. The signed employee ASGI
    adapter has its own equivalent route. Neither performs queue POST/SMTP.
    """
    actor=_email_review_actor(request)
    return RETIRED_REBIND.rebind(
        COMPANY_SCOPE.selected_db(),actor,email_id,payload)


@router.get("/customers/{cid}/email-outbox")
def list_customer_email_outbox(cid: str, active_only: int = 0,
                               request: Request = None):
    conn = get_conn()
    try:
        _need(conn, "customers", cid)
        owner_where, owner_args = _email_review_scope_sql(request, "e")
        status_filter = " AND e.status IN ('draft','awaiting_approval','approved','scheduled','sending','failed')" if active_only else ""
        items = [
            _decode(r)
            for r in conn.execute(
                f"""SELECT e.*,
                           ct.name contact_name, ct.email contact_email,
                           t.action task_action, t.status task_status
                    FROM email_outbox e
                    LEFT JOIN contacts ct ON ct.id=e.contact_id
                    LEFT JOIN tasks t ON t.id=e.task_id
                    WHERE e.customer_id=? AND {owner_where}{status_filter}
                    ORDER BY e.updated_at DESC, e.id DESC""",
                (cid,*owner_args),
            )
        ]
        return {"items": items, "total": len(items)}
    finally:
        conn.close()


@router.get("/email-signature-settings")
def get_email_signature_settings():
    """Legacy Alex-wide signature. Multiuser employees use personal account settings."""
    import multi_sales_email_policy as MULTI_EMAIL
    if MULTI_EMAIL.multi_mode_enabled():
        raise HTTPException(423,"多人模式请使用已核验邮箱的个人签名，禁止访问全局 Alex 签名")
    conn = get_conn()
    try:
        settings = ESIG.get_settings(conn)
        conn.commit()
        return {"ok": True, **settings}
    finally:
        conn.close()


@router.post("/email-signature-settings/preview")
def preview_email_signature_settings(payload: EmailSignatureSettingsIn):
    import multi_sales_email_policy as MULTI_EMAIL
    if MULTI_EMAIL.multi_mode_enabled():
        raise HTTPException(423,"多人模式只能编辑本人邮箱 Logo 右侧的签名文字")
    text = str(payload.signature_text or "").strip()
    if not text:
        raise HTTPException(400, "邮件签名不能为空")
    if len(text) > 5000:
        raise HTTPException(400, "邮件签名最多 5000 个字符")
    return {
        "ok": True,
        "signature_text": text,
        "preview_html": ESIG.render_signature_html(text, payload.show_logo),
    }


@router.put("/email-signature-settings")
def put_email_signature_settings(payload: EmailSignatureSettingsIn):
    """Save the default for new drafts; never mutate existing mail payloads."""
    import multi_sales_email_policy as MULTI_EMAIL
    if MULTI_EMAIL.multi_mode_enabled():
        raise HTTPException(423,"多人模式只能编辑本人邮箱 Logo 右侧的签名文字")
    conn = get_conn()
    try:
        try:
            settings = ESIG.save_settings(
                conn,
                payload.signature_text,
                payload.show_logo,
                actor=ACTOR,
            )
        except ValueError as exc:
            conn.rollback()
            raise HTTPException(400, str(exc)) from exc
        return {"ok": True, **settings}
    finally:
        conn.close()


@router.get("/email-outbox/{email_id}")
def get_email_draft(email_id: str, request: Request = None):
    conn = get_conn()
    try:
        row = _select_one(conn, email_id)
        _require_email_review_owner(row, request)
        return _decode(row, conn)
    finally:
        conn.close()


@router.get("/email-outbox/{email_id}/approval-preflight")
def get_email_draft_approval_preflight(
    email_id: str,
    request: Request,
    expected_content_hash: str = "",
):
    """Read-only approval preflight fallback when native personal cutover is in hold mode."""
    import multi_sales_original_approval_m634 as APPROVAL_CHECK
    conn = get_conn()
    try:
        row = _select_one(conn, email_id)
        _require_email_review_owner(row, request)
        uid = _email_review_actor(request)
        report = APPROVAL_CHECK.inspect(
            conn,
            uid,
            email_id,
            expected_content_hash=expected_content_hash,
        )
        cutover_ready = (
            os.environ.get("LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED") == "1"
            and os.environ.get("LANJING_4193_STEP4_UNIFIED_CLIENT_ENABLED") == "1"
        )
        if not cutover_ready:
            reasons = list(report.get("blocking_reasons") or [])
            hold_msg = "4193 统一发信服务在 CRM 启动时未就绪，当前处于只读保护模式；请确认 4193 服务正常后重启 CRM"
            if hold_msg not in reasons:
                reasons.insert(0, hold_msg)
            report["blocking_reasons"] = reasons
            report["approval_enabled"] = False
            report["schedule_enabled"] = False
        return report
    finally:
        conn.close()


@router.get("/email-outbox/{email_id}/quality-preview")
def get_email_draft_quality_preview(email_id: str, request: Request):
    """Owner-only, non-mutating V2 shadow assessment of a saved draft.

    Evaluation does not approve, schedule, edit, regenerate, log a business
    event, or call an AI Provider. It uses a read-only SQLite connection.
    """
    import communication_v2_quality_preview as V2_QUALITY
    import database_access as DB_ACCESS
    path=COMPANY_SCOPE.selected_db()
    conn=DB_ACCESS.open_readonly(path,timeout=8,rows=True)
    try:
        DB_ACCESS.sql_for(conn,sqlite="PRAGMA query_only=ON",pg="SELECT 1")
        row=_select_one(conn,email_id)
        _require_email_review_owner(row,request)
        saved=dict(row)
        if saved.get("status") not in ("draft","awaiting_approval"):
            raise HTTPException(409,"质量影子预览仅适用于尚未批准的草稿")
        try:
            result=V2_QUALITY.review(conn,saved,as_of=(
                datetime.datetime.now(ZoneInfo("Asia/Shanghai"))
                .isoformat(timespec="seconds")))
        except (sqlite3.Error,ValueError,KeyError) as exc:
            # Hide private SQL structures and evidence from API error output.
            raise HTTPException(503,"质量预览暂不可用；邮件状态未改变") from exc
        return result
    finally:
        conn.close()


class AIRewriteIn(BaseModel):
    expected_content_hash: str
    request_id: str
    guidance: str = ""


@router.post("/email-outbox/{email_id}/ai-rewrite")
def rewrite_email_review_with_ai(email_id: str, payload: AIRewriteIn, request: Request):
    """Owner-only, unsent review rewrite; new unapproved EML, old audit retained."""
    import email_review_rewrite_service as REWRITE
    actor=_email_review_actor(request)
    conn=get_conn()
    try:
        original=_need(conn,"email_outbox",email_id)
        _require_email_review_owner(original,request)
        try:
            result=REWRITE.rewrite(
                conn,email_id,actor=actor,
                expected_hash=payload.expected_content_hash,
                request_id=payload.request_id,
                guidance=payload.guidance)
        except AIP.ProviderQuotaError as exc:
            raise HTTPException(423,{"code":"provider_quota_wait","message":str(exc),"old_draft_preserved":True}) from exc
        except REWRITE.RewriteError as exc:
            raise HTTPException(409,str(exc)) from exc
        result["item"]=_decode(_select_one(conn,result["new_id"]),conn)
        return result
    finally:
        conn.close()


@router.post("/email-outbox/{email_id}/verify-recipients")
def verify_manual_email_recipients(email_id: str, request: Request):
    """User-invoked DNS/syntax preflight. Never sends SMTP probe/test mail."""
    import manual_email_recipient_preflight as MANUAL_RECIP
    import multi_sales_email_policy as MULTI_EMAIL
    conn=get_conn()
    try:
        row=_need(conn,"email_outbox",email_id)
        if row.get("status") not in ("draft","awaiting_approval","approved"):
            raise HTTPException(409,"只有尚未进入发送队列的草稿可以核验收件人")
        actor=getattr(getattr(request,"state",None),"crm_user_id",None)
        # Alex's legacy entrypoint remains supported; a known Iris session
        # must never use it to inspect or alter an Alex-owned draft.
        if actor and row.get("sales_owner_user_id") and str(actor)!=str(row["sales_owner_user_id"]):
            raise HTTPException(403,"只有草稿归属员工可执行邮箱核验")
        if actor and not row.get("sales_owner_user_id") and str(actor)!="usr_alex":
            raise HTTPException(403,"旧 Alex 邮件只能由 Alex 账号操作")
        if (row.get("mailbox_account_id") or
                row.get("sales_owner_user_id") not in (None,"usr_alex")):
            if not MULTI_EMAIL.multi_mode_enabled() or not actor:
                raise HTTPException(403,"仅邮件负责人本人可核验其草稿")
            try:
                MULTI_EMAIL.authorized_approver(conn,str(actor),row)
            except MULTI_EMAIL.MAIL.MailboxIdentityError as exc:
                raise HTTPException(403,str(exc)) from exc
        if not MANUAL_RECIP.is_manual(conn,row):
            raise HTTPException(409,"本入口仅用于从 CRM 手动创建的邮件草稿")
        report=MANUAL_RECIP.evaluate(conn,row)
        MANUAL_RECIP.save(conn,row,report)
        SV.log_change(conn,"email_outbox",email_id,"manual_address_verification",
                      None,report["status"],
                      reason="员工主动核验收件邮箱格式与DNS/MX（无SMTP探活）",
                      actor=ACTOR)
        conn.commit()
        return {"ok":True,"report":report,"blocking_errors":MANUAL_RECIP.blocking_errors(report)}
    finally:
        conn.close()


@router.get("/email-outbox/{email_id}/attachments/{attachment_index}")
def preview_email_attachment(email_id: str, attachment_index: int,
                             request: Request = None):
    conn = get_conn()
    try:
        row = _need(conn, "email_outbox", email_id)
        _require_email_review_owner(row, request)
        files = EOS.resolve_attachments(row)
        if attachment_index < 0 or attachment_index >= len(files):
            raise HTTPException(404, "attachment not found")
        return FileResponse(files[attachment_index], filename=None)
    finally:
        conn.close()


@router.post("/customers/{cid}/email-outbox")
def create_email_draft(cid: str, payload: EmailDraftIn):
    conn = get_conn()
    try:
        customer = _need(conn, "customers", cid)
        if customer.get("owner") == "Iris Sun":
            raise HTTPException(409, "该客户负责人为 Iris Sun，Alex 邮件流程禁止创建待发草稿")
        contact = _validate_links(conn, cid, payload.contact_id, payload.task_id)

        to_addr = _clean_text(payload.to_addr)
        if not to_addr and contact:
            to_addr = _clean_text(contact.get("email"))

        attachment_auto = None
        attachment_items = list(payload.attachments or [])
        if not attachment_items:
            attachment_auto = EAS.auto_select(payload.subject, payload.body_text, conn=conn)
            if attachment_auto.get("requested"):
                attachment_items = list(attachment_auto.get("attachments") or [])
        attachments_json = _attachments_json(attachment_items)
        send_at_beijing = _clean_text(payload.send_at_beijing)
        manual_time_provided = bool(send_at_beijing)
        draft_meta = {"manual_recipient_authorization": {
            "source": "crm_user_editor",
            "addresses": [],
            "at": None,
        }}
        if not manual_time_provided and LBC.PUBLIC_BRAND == "lanjing":
            # Task-less new outbound drafts are still development messages:
            # acquire per-mailbox lock and confirm conflict-free slot atomically.
            slot = SV.finalize_outbox_schedule_slot(
                conn,
                country=customer.get("country"),
                tz=customer.get("tz"),
                send_at_beijing=None,
                owner_user_id=customer.get("owner_user_id"),
                is_reply=False,
                is_manual=False,
            )
            if slot.get("collision_retry_needed"):
                send_at_beijing = None
                draft_meta["schedule_collision_retry_needed"] = True
                draft_meta["schedule_collision_error"] = slot.get("collision_error")
                draft_meta["local_send_reason"] = "collision_check_retry_needed"
            else:
                send_at_beijing = slot.get("send_at_beijing")
                if not send_at_beijing:
                    plan = LOCAL_HOURS.next_plan(
                        customer, conn=conn, owner_user_id=customer.get("owner_user_id"),
                        defer_on_collision_error=True,
                    )
                    if plan.get("collision_retry_needed"):
                        draft_meta["schedule_collision_retry_needed"] = True
                        draft_meta["schedule_collision_error"] = plan.get("collision_error")
                        draft_meta["local_send_reason"] = "collision_check_retry_needed"
                    else:
                        send_at_beijing = plan["send_at_beijing"]

        body_text = payload.body_text
        body_html = payload.body_html
        if str(body_text or "").strip():
            body_text = LBC.ensure_email_signature(body_text)
            body_html = LBC.ensure_email_html_signature(body_text)
        draft = {
            "to_addr": to_addr,
            "cc": _clean_text(payload.cc),
            "subject": _clean_text(payload.subject),
            "body_text": body_text,
            "body_html": body_html,
            "attachments_json": attachments_json,
            "send_at_beijing": send_at_beijing,
        }
        draft["cc"] = EOS.with_default_quote_cc(
            draft["cc"], draft["subject"], draft["body_text"], draft["body_html"]
        )
        content_hash = EOS.compute_content_hash(draft)
        initial_status = "draft" if attachment_auto and attachment_auto.get("unresolved") else "awaiting_approval"
        eid = IdGen(conn, "email_outbox", "EML").next()
        now = now_str()
        conn.execute(
            """INSERT INTO email_outbox(
                   id, customer_id, contact_id, task_id,
                   to_addr, cc, subject, body_text, body_html, attachments_json,
                   send_at_beijing, send_at_utc,
                   status, approval_status, content_hash,
                   created_at, updated_at, ai_metadata_json
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                eid, cid, payload.contact_id, payload.task_id,
                draft["to_addr"], draft["cc"], draft["subject"],
                draft["body_text"], draft["body_html"], attachments_json,
                draft["send_at_beijing"], _clean_text(payload.send_at_utc),
                initial_status, "awaiting_approval", content_hash,
                now, now,
                json.dumps({**draft_meta, "manual_recipient_authorization": {
                    "source": "crm_user_editor",
                    "addresses": EOS.recipient_addresses(draft),
                    "at": now}}, ensure_ascii=False),
            ),
        )
        import multi_sales_email_policy as MULTI_EMAIL
        MULTI_EMAIL.freeze_new_draft(conn, eid)
        SV.log_change(
            conn, "email_outbox", eid, "created", None, initial_status,
            reason=(payload.reason or "创建待批准邮件") + (
                f"；附件自动匹配：{', '.join(attachment_items)}" if attachment_auto and attachment_items else ""
            ), actor=ACTOR,
        )
        conn.commit()
        return {
            "ok": True, "id": eid, "item": _decode(_select_one(conn, eid)),
            "attachment_auto": attachment_auto,
        }
    finally:
        conn.close()


@router.patch("/email-outbox/{email_id}")
def update_email_draft(email_id: str, payload: EmailDraftPatch):
    conn = get_conn()
    try:
        before = _need(conn, "email_outbox", email_id)
        if before.get("status") not in _PRE_SEND_STATUSES:
            raise HTTPException(409, "邮件已进入发送流程，不能再直接编辑")
        if (before.get("scheduled_at") or before.get("review_held_at")
                or before.get("sent_at") or before.get("smtp_message_id")
                or before.get("email_mcp_msgid") or before.get("crm_event_id")):
            raise HTTPException(409,"邮件已挂起、排程或开始发送，不允许旧编辑窗口修改")
        # Edit windows now supply the hash they actually previewed. Preserve
        # compatibility with legacy API callers that do not send the field,
        # but reject stale modern browser edits before any changes are made.
        actual_hash=EOS.compute_content_hash(before)
        if before.get("content_hash") and before["content_hash"]!=actual_hash:
            raise HTTPException(409,"已保存邮件正文与内容哈希不一致，请重新核查")
        if payload.expected_content_hash is not None and (
                not before.get("content_hash")
                or payload.expected_content_hash!=actual_hash):
            raise HTTPException(409,"邮件已被其他操作更新，请关闭旧编辑窗口并重新加载预览")

        data = payload.dict(exclude_unset=True)
        reason = data.pop("reason", None)
        data.pop("expected_content_hash",None)
        manual_time_choice=data.pop("manual_send_time_override",None)
        if manual_time_choice is not None and "send_at_beijing" not in data:
            raise HTTPException(422,"人工时间确认必须与北京时间一起提交")
        if "attachments" in data:
            data["attachments_json"] = _attachments_json(data.pop("attachments"))

        for key in ("to_addr", "cc", "subject", "send_at_beijing", "send_at_utc"):
            if key in data:
                data[key] = _clean_text(data[key])

        contact_id = data.get("contact_id", before.get("contact_id"))
        task_id = data.get("task_id", before.get("task_id"))
        contact = _validate_links(conn, before["customer_id"], contact_id, task_id)

        if _clean_text(before.get("in_reply_to")) or before.get("reply_to_inbound_id"):
            # The RFC parent belongs to the SAME customer, task and recipient.
            # Changing any of those from the editor requires a new independent
            # draft, never silently retaining the previous buyer's ancestry.
            for key in ("contact_id","task_id","to_addr"):
                if key in data:
                    old = _clean_text(before.get(key))
                    new = _clean_text(data[key])
                    if key=="to_addr":
                        old = (old or "").casefold()
                        new = (new or "").casefold()
                    if new!=old:
                        raise HTTPException(
                            409,"已绑定原邮件线程，不能在编辑正文时更换收件人或关联任务；"
                                "请为新的收件人或任务新建邮件草稿")
            if "body_html" in data and "body_text" not in data:
                raise HTTPException(
                    400,"回复邮件请编辑本次文本正文；历史引用 HTML 由系统自动维护")

        # 切换联系人且调用方没有显式给 To 时，只在原 To 为空的情况下补联系人邮箱。
        if "contact_id" in data and "to_addr" not in data and not before.get("to_addr") and contact:
            data["to_addr"] = _clean_text(contact.get("email"))

        if before.get("reply_to_inbound_id") and ("body_text" in data or "body_html" in data):
            inbound = _reply_inbound(conn, before)
            if inbound.get("customer_id")!=before.get("customer_id"):
                raise HTTPException(409,"原来信的客户归属与当前草稿不一致，拒绝修改线程")
            expected_mid, expected_refs = ERB.reply_thread_fields(inbound)
            if not expected_mid:
                raise HTTPException(409,"原客户来信缺少真实 Message-ID，不能重建引用")
            submitted = data.get("body_text") if "body_text" in data else before.get("body_text")
            editable = ERB.editable_reply_text(submitted)
            data["body_text"],data["body_html"] = ERB.rewrite_reply_preserving_parent_quote(
                editable,before,inbound)
            data["in_reply_to"] = expected_mid
            data["references_json"] = json.dumps(expected_refs,ensure_ascii=False)
        elif "body_text" in data or "body_html" in data:
            submitted = data.get("body_text") if "body_text" in data else before.get("body_text")
            parent = _followup_parent_for_editor(conn,before,data)
            if parent:
                editable = ERB.editable_reply_text(submitted)
                data["body_text"],data["body_html"] = ERB.rewrite_reply_preserving_parent_quote(
                    editable,before,parent)
                expected_mid, expected_refs = ERB.reply_thread_fields(parent)
                # A follow-up already bound to a parent must never silently
                # jump to a different sent message when task history changes.
                # Editing the body is not consent to create a new RFC thread.
                frozen_mid = _clean_text(before.get("in_reply_to"))
                if frozen_mid and frozen_mid != expected_mid:
                    raise HTTPException(
                        409,"原跟进邮件的父 Message-ID 已变化；拒绝自动改换线程，"
                            "请核验原邮件后重新生成草稿")
                # Always regenerate the paired headers from the exact parent,
                # not from a possibly stale or tampered draft.
                data["in_reply_to"] = expected_mid
                data["references_json"] = json.dumps(expected_refs,ensure_ascii=False)
            else:
                if _clean_text(before.get("in_reply_to")):
                    raise HTTPException(
                        409,"邮件存在原线程标识，但无法核验真正的父邮件；"
                            "已阻止正文保存以避免丢失历史引用，请先修复线程关联")
                data["body_text"] = LBC.ensure_email_signature(submitted)
                data["body_html"] = LBC.ensure_email_html_signature(submitted)

        unknown = set(data) - _EDITABLE
        if unknown:
            raise HTTPException(400, f"不允许修改字段: {', '.join(sorted(unknown))}")

        after = dict(before)
        after.update(data)
        manual_policy_changed=False
        if manual_time_choice is not None:
            try:
                meta=json.loads(before.get("ai_metadata_json") or "{}")
                if not isinstance(meta,dict):raise ValueError("invalid metadata")
            except (TypeError,ValueError) as exc:
                raise HTTPException(409,"草稿元数据无法可靠读取") from exc
            previous=meta.get("owner_manual_send_time")
            marker_changed=False
            if manual_time_choice:
                if not after.get("send_at_beijing"):
                    raise HTTPException(422,"请先填写人工指定的北京时间")
                marker={"source":"crm_authenticated_editor","owner":"crm_admin",
                        "beijing_time":after["send_at_beijing"]}
                if not (isinstance(previous,dict) and all(
                        previous.get(k)==v for k,v in marker.items())
                        and previous.get("confirmed_at")):
                    meta["owner_manual_send_time"]={**marker,"confirmed_at":now_str()}
                    marker_changed=True
            else:
                if "owner_manual_send_time" in meta:
                    meta.pop("owner_manual_send_time")
                    marker_changed=True
            manual_policy_changed=marker_changed
            if manual_policy_changed:
                data["ai_metadata_json"]=json.dumps(meta,ensure_ascii=False)
                after["ai_metadata_json"]=data["ai_metadata_json"]
        quote_cc = EOS.with_default_quote_cc(
            after.get("cc"), after.get("subject"), after.get("body_text"), after.get("body_html")
        )
        if quote_cc != after.get("cc"):
            data["cc"] = quote_cc
            after["cc"] = quote_cc

        if not data:
            return {"ok": True, "changed": 0, "item": _decode(_select_one(conn, email_id))}

        new_hash = EOS.compute_content_hash(after)
        changed_fields = {k: v for k, v in data.items() if before.get(k) != v}
        if "to_addr" in data or "cc" in data:
            # This PATCH is the CRM user's explicit To/CC edit, unlike AI
            # generation. Audit the exact chosen envelope without altering
            # quote/compliance metadata or preemptively approving the draft.
            try:
                meta=json.loads(before.get("ai_metadata_json") or "{}")
                if not isinstance(meta,dict):meta={}
            except (TypeError,ValueError):
                meta={}
            meta["manual_recipient_authorization"]={
                "source":"crm_user_editor",
                "addresses":EOS.recipient_addresses(after),
                "at":now_str(),
            }
            changed_fields["ai_metadata_json"]=json.dumps(meta,ensure_ascii=False)
        if before.get("content_hash") != new_hash:
            changed_fields["content_hash"] = new_hash

        approved_hash = before.get("approved_content_hash")
        approval_invalidated = False
        if approved_hash:
            if new_hash == approved_hash and not manual_policy_changed:
                # 精确恢复到之前批准过的字节版本时，批准仍然有效。
                if before.get("approval_status") != "approved":
                    changed_fields["approval_status"] = "approved"
                if before.get("status") in _PRE_SEND_STATUSES and before.get("status") != "approved":
                    changed_fields["status"] = "approved"
            else:
                if before.get("approval_status") == "approved":
                    approval_invalidated = True
                if before.get("approval_status") != "awaiting_approval":
                    changed_fields["approval_status"] = "awaiting_approval"
                if before.get("status") in _PRE_SEND_STATUSES and before.get("status") != "awaiting_approval":
                    changed_fields["status"] = "awaiting_approval"
                if manual_policy_changed:
                    changed_fields["approved_content_hash"]=None
                    changed_fields["approved_at"]=None
                    changed_fields["approved_by"]=None

        if not changed_fields:
            return {"ok": True, "changed": 0, "item": _decode(_select_one(conn, email_id))}

        changed_fields["updated_at"] = now_str()
        sets = ", ".join(f"{k}=?" for k in changed_fields)
        conn.execute(
            f"UPDATE email_outbox SET {sets} WHERE id=?",
            list(changed_fields.values()) + [email_id],
        )
        for key, value in data.items():
            if before.get(key) != value:
                SV.log_change(
                    conn, "email_outbox", email_id, key,
                    before.get(key), value,
                    reason=reason or "编辑邮件草稿", actor=ACTOR,
                )
        if approval_invalidated:
            SV.log_change(
                conn, "email_outbox", email_id, "approval_status",
                "approved", "awaiting_approval",
                reason="发送关键内容变化，原批准 hash 已失效", actor="system",
            )
        conn.commit()
        item = _decode(_select_one(conn, email_id), conn)
        return {
            "ok": True,
            "changed": len(changed_fields) - 1,
            "approval_invalidated": approval_invalidated,
            "item": item,
        }
    finally:
        conn.close()


@router.post("/email-outbox/{email_id}/hold-review")
def hold_email_review(email_id: str):
    """Move an unapproved draft out of active review, without altering its content."""
    conn = get_conn()
    try:
        row = _need(conn, "email_outbox", email_id)
        if row["status"] not in _REVIEW_HOLD_STATUSES or row.get("approval_status") == "approved":
            raise HTTPException(409, "只有未批准的待审核邮件可以挂起")
        if row.get("review_held_at"):
            return {"ok": True, "changed": 0, "item": _decode(row)}
        now = now_str()
        changed = conn.execute(
            """UPDATE email_outbox SET review_held_at=?,updated_at=?
               WHERE id=? AND review_held_at IS NULL
                 AND status IN ('draft','awaiting_approval')
                 AND approval_status!='approved'""",
            (now, now, email_id),
        ).rowcount
        if changed != 1:
            raise HTTPException(409, "邮件状态已发生变化，请刷新后重试")
        SV.log_change(
            conn, "email_outbox", email_id, "review_held_at", None, now,
            reason="人工挂起待审核；不批准、不排程、不发送", actor=ACTOR,
        )
        conn.commit()
        return {"ok": True, "changed": 1, "item": _decode(_select_one(conn, email_id))}
    finally:
        conn.close()


@router.post("/email-outbox/{email_id}/pause-info-and-research")
def pause_info_and_research(email_id: str, request: Request):
    """Original route bridges to the same audited owner-scoped transaction."""
    import lanjing_manual_info_followup as MANUAL_RESEARCH
    uid=_email_review_actor(request)
    conn=get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        result=MANUAL_RESEARCH.request(conn,uid,email_id)
        conn.commit()
        return result
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@router.post("/email-outbox/{email_id}/parallel-info-research")
def parallel_info_research(email_id: str, request: Request,
                           max_contacts: int = 3):
    """No pause or sender change: original RFC thread and its cadence live."""
    import lanjing_manual_info_followup as MANUAL_RESEARCH
    uid=_email_review_actor(request)
    conn=get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        result=MANUAL_RESEARCH.request_parallel(
            conn,uid,email_id,max_contacts=max_contacts)
        conn.commit()
        return result
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@router.post("/email-outbox/{email_id}/resume-review")
def resume_email_review(email_id: str):
    """Restore the original draft to active review; approval remains mandatory."""
    conn = get_conn()
    try:
        row = _need(conn, "email_outbox", email_id)
        if row["status"] not in _REVIEW_HOLD_STATUSES or row.get("approval_status") == "approved":
            raise HTTPException(409, "邮件状态已变化，不能直接恢复待审核")
        if not row.get("review_held_at"):
            return {"ok": True, "changed": 0, "item": _decode(row)}
        import lanjing_held_review_policy as HELD_POLICY
        if not HELD_POLICY.manual_resume_allowed(conn,email_id):
            raise HTTPException(409,
                "该邮件属于业务安全/联系人核验挂起，不能恢复旧收件人待审；"
                "请完成独立核验并生成新邮件供人工审批")
        now = now_str()
        changed = conn.execute(
            """UPDATE email_outbox SET review_held_at=NULL,updated_at=?
               WHERE id=? AND review_held_at IS NOT NULL
                 AND status IN ('draft','awaiting_approval')
                 AND approval_status!='approved'""",
            (now, email_id),
        ).rowcount
        if changed != 1:
            raise HTTPException(409, "邮件状态已发生变化，请刷新后重试")
        # Reuse the same exact matching ledger transition as the signed
        # employee route; legacy databases may not have the optional table.
        HELD_POLICY.record_manual_resume(conn,email_id,row["review_held_at"],now)
        SV.log_change(
            conn, "email_outbox", email_id, "review_held_at", row["review_held_at"], None,
            reason="负责人明确恢复待审核；需重新核对并批准，不自动发送", actor=ACTOR,
        )
        conn.commit()
        return {"ok": True, "changed": 1, "item": _decode(_select_one(conn, email_id))}
    finally:
        conn.close()


@router.post("/email-outbox/{email_id}/approve")
def approve_email_draft(email_id: str, payload: EmailApprovalIn, request: Request = None):
    """批准用户当前看到的精确版本；expected_content_hash 防止陈旧页面误批新版。"""
    conn = get_conn()
    try:
        row = _need(conn, "email_outbox", email_id)
        # M6-43: old browser tabs can still submit pre-4193 global approval
        # endpoint. Never turn this into an unbound approval or silently
        # approve under another sender; explain the normal UI recovery path.
        from multi_sales_email_policy import legacy_alex_retired
        if (legacy_alex_retired() and not row.get('mailbox_account_id')
                and row.get('status') in ('draft','awaiting_approval','approved')):
            raise HTTPException(409,
                '此邮件使用了旧版审批入口；请刷新 CRM 页面后点击「批准此版本」。'
                '系统会先核验并绑定本人发件邮箱，再批准新版；不会直接发送。')
        # approver. Single-4180 mode retains this old route for Alex while
        # Iris uses the separately signed employee API. Never approve an
        # Iris-owned or otherwise account-frozen row on the global route,
        # even when CRM_MULTI_USER_AUTH is off for Alex compatibility.
        if (row.get("mailbox_account_id") or
                row.get("sales_owner_user_id") not in (None,"usr_alex")):
            raise HTTPException(403,"员工个人邮箱邮件只能由本人登录并通过独立审核流程批准")
        _ensure_reply_context_current(conn, email_id)
        _ensure_followup_thread_integrity(conn, row)
        _ensure_visible_reply_quote(conn, row)
        if row.get("status") not in _PRE_SEND_STATUSES:
            raise HTTPException(409, "邮件已进入发送流程，不能重新批准")
        if row.get("review_held_at"):
            raise HTTPException(409, "该邮件已挂起，请先恢复待审核后再批准")

        current_hash = EOS.compute_content_hash(row)
        if payload.expected_content_hash != current_hash:
            raise HTTPException(409, "邮件内容已变化，请刷新后重新确认")
        if not _clean_text(row.get("to_addr")):
            raise HTTPException(400, "批准前必须填写收件邮箱")
        if not _clean_text(row.get("subject")):
            raise HTTPException(400, "批准前必须填写邮件主题")
        if not ((row.get("body_text") or "").strip() or (row.get("body_html") or "").strip()):
            raise HTTPException(400, "批准前必须填写邮件正文")

        import lanjing_initial_outreach_service as LJ_INITIAL
        scope_errors = LJ_INITIAL.approval_errors(conn,row)
        scope_errors.extend(EOS.mandatory_ai_source_errors(row, conn))
        if LBC.PUBLIC_BRAND=="lanjing":
            import manual_email_recipient_preflight as MANUAL_RECIP
            report,mx_errors=MANUAL_RECIP.before_approve(conn,row)
            scope_errors.extend(mx_errors)
            if mx_errors:
                # Keep the result visible even when approval is rejected.
                conn.commit()
        scope_errors.extend(EOS.task_purpose_errors(conn,row))
        scope_errors.extend(EOS.outbound_closing_errors(row,conn=conn))
        # A price placeholder used to be checked only at actual dispatch.
        # Never let a user APPROVE a quotation with missing FOB amounts.
        # The finalized quote must be edited/saved and approved as a new hash.
        if EOS.has_unresolved_quote_price(row.get("body_text"),
                                          row.get("body_html")):
            scope_errors.append(
                "报价仍有未填写的单价（USD ____/kg）。请确认澜晶最新价格、"
                "补齐全部报价行并重新预览后再批准")
        import ai_reply_clarification_service as AIQ
        scope_errors.extend(AIQ.approval_errors(conn,row))
        import commercial_request_coverage_service as COMMERCIAL_COVERAGE
        scope_errors.extend(COMMERCIAL_COVERAGE.approval_errors(conn,row))
        import multi_sales_email_policy as MULTI_EMAIL
        scope_errors.extend(MULTI_EMAIL.approval_identity_errors(conn, row))
        if (LBC.PUBLIC_BRAND == "lanjing"
                and not (MULTI_EMAIL.multi_mode_enabled() and row.get("mailbox_account_id"))
                and not EOS.signature_payload_consistent(row, conn)):
            scope_errors.append(
                "草稿签名与当前默认签名不一致；请先编辑保存并预览更新后的版本，再批准"
            )
        if scope_errors:
            import lanjing_mail_gate_audit as MAIL_AUDIT
            raise HTTPException(409,MAIL_AUDIT.explain_refusal(
                scope_errors,row=row,stage='approve_email',persist=True,conn=conn))

        if LBC.PUBLIC_BRAND == "lanjing":
            scope_errors = LOCAL_HOURS.plan_errors(conn,row,"approve")
            if scope_errors:
                import lanjing_mail_gate_audit as MAIL_AUDIT
                raise HTTPException(409,MAIL_AUDIT.explain_refusal(
                    scope_errors,row=row,stage='approve_local_hours',persist=True,conn=conn))

        attachment_errors = EAS.validation_errors(row, conn=conn)
        if attachment_errors:
            import lanjing_mail_gate_audit as MAIL_AUDIT
            raise HTTPException(409,MAIL_AUDIT.explain_refusal(
                attachment_errors,row=row,stage='approve_attachment',persist=True,conn=conn))

        if row.get("contact_id"):
            contact = _need(conn, "contacts", row["contact_id"])
            if contact.get("is_do_not_send"):
                raise HTTPException(409, "关联联系人已标记禁止发送，不能批准")

        approved_by = _clean_text(payload.approved_by) or "user"
        approved_by_user_id = row.get("approved_by_user_id")
        if MULTI_EMAIL.multi_mode_enabled():
            actor_user_id = getattr(getattr(request, "state", None), "crm_user_id", None)
            if not actor_user_id:
                raise HTTPException(401, "批准邮件需要真实员工登录会话")
            try:
                approver = MULTI_EMAIL.authorized_approver(conn, actor_user_id, row)
            except MULTI_EMAIL.MAIL.MailboxIdentityError as exc:
                raise HTTPException(403, str(exc)) from exc
            approved_by = approver["display_name"]
            approved_by_user_id = approver["user_id"]
        if (row.get("approval_status") == "approved"
                and row.get("content_hash") == current_hash
                and row.get("approved_content_hash") == current_hash):
            if row.get("attachments_json") not in (None,"","[]"):
                try:LEGACY_FILES.verify(row)
                except LEGACY_FILES.FrozenAttachmentError as exc:
                    raise HTTPException(409,str(exc)) from exc
            return {"ok": True, "changed": 0, "item": _decode(_select_one(conn, email_id))}

        approved_at = now_str()
        # For Alex's legacy Email MCP, freeze a private, write-once copy of
        # every attachment before the durable queue can ever read it. This is
        # the exact file path and byte version the user authorizes. Personal
        # employee mail uses a different physical SMTP SHA-256 proof.
        try:approved_candidate=LEGACY_FILES.freeze(row)
        except (LEGACY_FILES.FrozenAttachmentError,FileNotFoundError) as exc:
            raise HTTPException(409,"附件无法冻结为审批版本："+str(exc)) from exc
        approved_hash=EOS.compute_content_hash(approved_candidate)
        approved_update = conn.execute(
            """UPDATE email_outbox SET
                   status='approved', approval_status='approved',
                   content_hash=?, approved_content_hash=?,
                   attachments_json=?,ai_metadata_json=?,
                   approved_at=?, approved_by=?, approved_by_user_id=?, updated_at=?
               WHERE id=? AND review_held_at IS NULL
                 AND status IN ('draft','awaiting_approval','approved')
                 AND (content_hash=? OR content_hash IS NULL)""",
            (approved_hash, approved_hash,
             approved_candidate.get("attachments_json"),
             approved_candidate.get("ai_metadata_json"),
             approved_at, approved_by, approved_by_user_id, approved_at,
             email_id,current_hash),
        )
        if approved_update.rowcount != 1:
            raise HTTPException(409, "邮件挂起或状态已变更，请刷新后重新审核")
        SV.log_change(
            conn, "email_outbox", email_id, "approval_status",
            row.get("approval_status"), "approved",
            reason=payload.reason or f"批准邮件版本 {current_hash[:12]}", actor=approved_by,
        )
        conn.commit()
        return {"ok": True, "changed": 1, "item": _decode(_select_one(conn, email_id))}
    finally:
        conn.close()


class LanjingInitialContactIn(BaseModel):
    legacy_contact_id: str
    email: str


class LanjingInitialDraftIn(BaseModel):
    contact_id: str


@router.get("/customers/{cid}/initial-outreach-readiness")
def lanjing_initial_readiness(cid: str):
    import lanjing_initial_outreach_service as INITIAL
    from lanjing_workspace_service import WorkspaceError
    conn = get_conn()
    try:
        return INITIAL.readiness(conn, cid)
    except WorkspaceError as exc:
        raise HTTPException(409, str(exc)) from exc
    finally:
        conn.close()


@router.post("/customers/{cid}/initial-outreach-contacts")
def lanjing_stage_initial_contact(cid: str, payload: LanjingInitialContactIn):
    import lanjing_initial_outreach_service as INITIAL
    from lanjing_workspace_service import WorkspaceError
    conn = get_conn()
    try:
        result = INITIAL.stage_contact(conn, cid, payload.legacy_contact_id, payload.email)
        conn.commit()
        return result
    except WorkspaceError as exc:
        raise HTTPException(409, str(exc)) from exc
    finally:
        conn.close()


@router.post("/customers/{cid}/generate-initial-outreach")
def lanjing_generate_initial_outreach(cid: str, payload: LanjingInitialDraftIn):
    import lanjing_initial_outreach_service as INITIAL
    from lanjing_workspace_service import WorkspaceError
    conn = get_conn()
    try:
        result = INITIAL.generate(conn, cid, payload.contact_id)
        conn.commit()
        return result
    except WorkspaceError as exc:
        raise HTTPException(409, str(exc)) from exc
    finally:
        conn.close()


@router.get("/email-mcp/health")
def email_mcp_health():
    try:
        return EMC.health()
    except EMC.EmailMCPError as e:
        raise HTTPException(503, str(e)) from e


def _dispatch_preflight(conn, email_id: str, expected_hash: str, action: str) -> dict:
    row = _need(conn, "email_outbox", email_id)
    if MULTI_EMAIL.legacy_alex_retired() and not row.get('mailbox_account_id'):
        raise HTTPException(409,
            '该邮件没有绑定已核验的发件邮箱；旧 4192 通道已退役。'
            '请先转换为本人邮箱待审核稿，再重新批准和定时发送')
    if (row.get("mailbox_account_id") or
            row.get("sales_owner_user_id") not in (None,"usr_alex")):
        raise HTTPException(403,"个人邮箱邮件禁止由 Alex 的全局调度接口领取或发送")
    _ensure_reply_context_current(conn, email_id)
    _ensure_followup_thread_integrity(conn, row)
    _ensure_visible_reply_quote(conn, row)
    current_hash = EOS.compute_content_hash(row)
    if expected_hash != current_hash or row.get("content_hash") != current_hash:
        raise HTTPException(409, "邮件内容已变化，请刷新并重新批准后再发送")
    if row.get("attachments_json") not in (None,"","[]"):
        try:LEGACY_FILES.verify(row)
        except LEGACY_FILES.FrozenAttachmentError as exc:
            raise HTTPException(409,"审批附件已变化："+str(exc)) from exc
    errors = EOS.pre_send_errors(conn, row, action)
    if errors:
        # The canonical safety services still OWN the decision. Only add a
        # conservative, human-readable Rule ID at the actual preflight edge;
        # never convert an ambiguous legacy message into fabricated evidence.
        import lanjing_mail_gate_audit as MAIL_AUDIT
        raise HTTPException(409,MAIL_AUDIT.explain_refusal(
            errors,row=row,stage="send_preflight:"+str(action),persist=True,conn=conn))
    try:
        SALES_EMAIL_DISPATCH.health(conn, row)
        durable = SALES_EMAIL_DISPATCH.job(conn, row, email_id)
    except EMC.EmailMCPError as e:
        raise HTTPException(503, str(e)) from e
    if durable.get("status") != "not_found":
        if durable.get("status") == "cancelled":
            raise HTTPException(
                409,
                f"Email MCP 编号 {email_id} 的旧排程已取消且永久保留。"
                "请改用新邮件编号重新人工审批；不得复用旧编号发送。",
            )
        expected_mode = "scheduled" if action == "schedule" else "immediate"
        if (
            durable.get("request_hash") != current_hash
            or durable.get("mode") not in (None, expected_mode)
        ):
            raise HTTPException(
                409,
                f"Email MCP 编号 {email_id} 已被另一封邮件占用；本版本没有发送。"
                "请先核对旧任务状态，禁止覆盖可能已发送的请求。",
            )
    return row


def _mark_dispatch_started(conn, row: dict, reason: Optional[str], action: str) -> None:
    """Durably claim one precise approved revision BEFORE calling Email MCP.

    SQLite DELETE-journal readers can cause SQLITE_BUSY *at COMMIT*, not just
    at UPDATE. A busy COMMIT leaves the transaction active and may safely be
    retried without executing a second UPDATE or audit entry. No transport
    call is permitted until the commit succeeds.
    """
    expected_hash = str(row.get("content_hash") or "")
    try:
        now = now_str()
        cur = conn.execute(
            """UPDATE email_outbox SET status='sending',error=NULL,
                      transport_job_account_id=COALESCE(transport_job_account_id,mailbox_account_id),
                      updated_at=? WHERE id=? AND status='approved'
                      AND content_hash=? AND approved_content_hash=?""",
            (now, row["id"], expected_hash, expected_hash),
        )
        if cur.rowcount != 1:
            conn.rollback()
            raise HTTPException(
                409,"邮件已由其他流程领取或批准版本发生变化，请刷新并重新核对")
        SV.log_change(
            conn, "email_outbox", row["id"], "status",
            row.get("status"), "sending",
            reason=reason or f"CRM → Email MCP {action}", actor=ACTOR,
        )
        for attempt in range(3):
            try:
                conn.commit()
                return
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                    raise
                if attempt==2:
                    raise
                time.sleep(0.2 * (attempt+1))
    except sqlite3.OperationalError as exc:
        conn.rollback()
        if "locked" in str(exc).lower() or "busy" in str(exc).lower():
            raise HTTPException(
                503,
                "CRM 数据库正忙，定时任务尚未交给 Email MCP，邮件仍可稍后重试。"
                "请刷新审批列表再点击一次；系统不会在后台自动重试本次请求。"
            ) from exc
        raise


def _mark_dispatch_unknown(conn, email_id: str, error: Exception) -> None:
    """The transport failed and external_id lookup could not yet confirm the durable result."""
    msg = f"Email MCP 调用结果未确认；将按 external_id={email_id} 持续核对，暂不重发：{error}"
    conn.execute(
        "UPDATE email_outbox SET error=?, needs_attention=1, updated_at=? WHERE id=?",
        (msg, now_str(), email_id),
    )
    SV.log_change(
        conn, "email_outbox", email_id, "email_mcp_dispatch",
        "started", "unknown",
        reason=msg, actor="system",
    )
    conn.commit()


def _reject_idempotency_conflict(conn, email_id: str, result: dict) -> None:
    msg = result.get("error") or f"external_id={email_id} 已绑定到不同 Email MCP 请求"
    conn.execute(
        "UPDATE email_outbox SET error=?, needs_attention=1, updated_at=? WHERE id=?",
        (msg, now_str(), email_id),
    )
    SV.log_change(
        conn, "email_outbox", email_id, "email_mcp_dispatch",
        "started", "idempotency_conflict", reason=msg, actor="system",
    )
    conn.commit()
    raise HTTPException(409, f"发送幂等冲突：{msg}")


def _apply_result_or_conflict(conn, email_id: str, result: dict):
    try:
        return ERS.apply_email_result(conn, email_id, result)
    except ValueError as e:
        _reject_idempotency_conflict(conn, email_id, {"error": str(e)})


def _reconcile_after_transport_error(conn, row: dict, error: Exception):
    """Immediately query the durable record by external_id after an ambiguous HTTP failure."""
    _mark_dispatch_unknown(conn, row["id"], error)
    try:
        result = SALES_EMAIL_DISPATCH.job(conn, row, row["id"])
    except EMC.EmailMCPError:
        return None
    if result.get("status") == "not_found":
        return None
    applied = _apply_result_or_conflict(conn, row["id"], result)
    conn.commit()
    return result, applied


def _bound_dispatch_actor(row, request: Request | None) -> str | None:
    """Never infer an employee principal from an outbox row or worker."""
    if not row.get("mailbox_account_id"):
        return None
    actor = getattr(getattr(request, "state", None), "crm_user_id", None)
    if not actor or str(actor) != str(row.get("sales_owner_user_id")):
        raise HTTPException(403, "个人邮箱发送必须由所属员工的已验证会话操作")
    return str(actor)


@router.post("/email-outbox/{email_id}/send-now")
def send_email_now(email_id: str, payload: EmailDispatchIn, request: Request):
    """Immediately send an approved version and atomically apply the definitive MCP result."""
    conn = get_conn()
    try:
        row = _dispatch_preflight(conn, email_id, payload.expected_content_hash, "send_now")
        employee_actor = _bound_dispatch_actor(row, request)
        mcp_payload = EOS.mcp_payload(row)
        _mark_dispatch_started(conn, row, payload.reason, "立即发送")
        try:
            result = SALES_EMAIL_DISPATCH.dispatch(conn, row, mcp_payload, mode="send", employee_actor=employee_actor)
        except EMC.EmailMCPError as e:
            recovered = _reconcile_after_transport_error(conn, row, e)
            if not recovered:
                raise HTTPException(
                    502,
                    f"Email MCP 调用结果暂未确认；已锁定 sending，并按 external_id={email_id} 自动核对，未确认前不会重发",
                ) from e
            result, applied = recovered
        else:
            if result.get("status") == "idempotency_conflict":
                _reject_idempotency_conflict(conn, email_id, result)
            applied = _apply_result_or_conflict(conn, email_id, result)
        SV.log_change(
            conn, "email_outbox", email_id, "email_mcp_dispatch",
            "started", result.get("status") or "unknown",
            reason="Email MCP 立即发送结果已回写 CRM", actor="system",
        )
        conn.commit()
        item = _decode(_select_one(conn, email_id))
        if result.get("status") == "failed":
            raise HTTPException(502, f"SMTP 发送失败：{result.get('error') or 'unknown error'}")
        return {
            "ok": True,
            "mcp_result": result,
            "result_sync": applied,
            "phase": 5,
            "external_id": email_id,
            "item": item,
        }
    finally:
        conn.close()


@router.post("/email-outbox/{email_id}/send-now-expired")
def send_expired_email_now(email_id: str, payload: EmailDispatchIn, request: Request):
    """Explicitly send an approved version now when its Beijing schedule time has already passed.

    For a prior failed schedule, first prove Email MCP has no durable job.  The approved
    content_hash remains unchanged; the user's explicit click is the new dispatch decision.
    """
    conn = get_conn()
    try:
        initial = _need(conn, "email_outbox", email_id)
        if not _planned_time_expired(initial):
            raise HTTPException(409, "原计划发送时间尚未过期，请使用正常定时发送")
        if initial.get("status") == "failed":
            _recover_failed_schedule_for_retry(conn, email_id, payload.expected_content_hash)
        elif initial.get("status") != "approved":
            raise HTTPException(409, f"只有已批准或安全可重试的超时邮件可以立即发送（当前 {initial.get('status') or 'unknown'}）")
        row = _dispatch_preflight(conn, email_id, payload.expected_content_hash, "send_now_expired")
        employee_actor = _bound_dispatch_actor(row, request)
        mcp_payload = EOS.mcp_payload(row)
        _mark_dispatch_started(conn, row, payload.reason, "超时后立即发送")
        try:
            result = SALES_EMAIL_DISPATCH.dispatch(conn, row, mcp_payload, mode="send", employee_actor=employee_actor)
        except EMC.EmailMCPError as e:
            recovered = _reconcile_after_transport_error(conn, row, e)
            if not recovered:
                raise HTTPException(
                    502,
                    f"Email MCP 调用结果暂未确认；已锁定 sending，并按 external_id={email_id} 自动核对，未确认前不会重发",
                ) from e
            result, applied = recovered
        else:
            if result.get("status") == "idempotency_conflict":
                _reject_idempotency_conflict(conn, email_id, result)
            applied = _apply_result_or_conflict(conn, email_id, result)
        SV.log_change(
            conn, "email_outbox", email_id, "email_mcp_dispatch",
            "started", result.get("status") or "unknown",
            reason="原定时已过期，用户明确选择立即发送；Email MCP 结果已回写 CRM", actor="system",
        )
        conn.commit()
        item = _decode(_select_one(conn, email_id))
        if result.get("status") == "failed":
            raise HTTPException(502, f"SMTP 发送失败：{result.get('error') or 'unknown error'}")
        return {"ok": True, "mcp_result": result, "result_sync": applied, "phase": 5, "external_id": email_id, "item": item}
    finally:
        conn.close()


def _recover_failed_schedule_for_retry(conn, email_id: str, expected_hash: str) -> dict:
    """Recover only a failed schedule that Email MCP proves was never durably created."""
    row = _need(conn, "email_outbox", email_id)
    if row.get("status") != "failed":
        return row
    if row.get("crm_event_id") or row.get("sent_at") or row.get("smtp_status") == "sent":
        raise HTTPException(409, "该邮件已有发送成功证据/CRM 发送事件，禁止重新排程以避免重复发送")
    sibling = EOS.successful_sibling_dispatch(conn, row)
    if sibling:
        raise HTTPException(
            409,
            f"关联待办 {row.get('task_id')} 已由另一邮件 {sibling['id']} 成功发送；"
            "旧失败记录不得恢复或重排，避免重复触达",
        )
    current_hash = EOS.compute_content_hash(row)
    if expected_hash != current_hash or not EOS.approval_valid(row):
        raise HTTPException(409, "失败邮件内容或批准版本已变化，请刷新并重新批准后再试")
    if row.get("smtp_message_id") or row.get("email_mcp_msgid"):
        raise HTTPException(409, "失败邮件已有发送/排程标识，必须先核对 Email MCP 结果，禁止直接重试")
    try:
        durable = SALES_EMAIL_DISPATCH.job(conn, row, email_id)
    except EMC.EmailMCPError as e:
        raise HTTPException(503, f"无法确认旧排程是否存在，禁止重试：{e}") from e
    if durable.get("status") != "not_found":
        raise HTTPException(409, "Email MCP 中已存在该 external_id 的记录，请先同步结果，禁止重复排程")
    now = now_str()
    conn.execute(
        """UPDATE email_outbox SET status='approved', smtp_status=NULL,
               error=NULL, needs_attention=0, updated_at=? WHERE id=?""",
        (now, email_id),
    )
    SV.log_change(
        conn, "email_outbox", email_id, "status", "failed", "approved",
        reason="人工重新定时前确认 Email MCP 无 durable job；恢复已批准版本等待再次排程", actor=ACTOR,
    )
    conn.commit()
    return _need(conn, "email_outbox", email_id)


@router.post("/email-outbox/{email_id}/reschedule")
def reschedule_failed_email(email_id: str, payload: EmailRescheduleIn):
    """Change only the time of a safely retryable failed schedule.

    The time is part of the approval hash, so this deliberately invalidates the
    previous approval and returns the same draft to awaiting_approval.  It never
    calls Email MCP and never schedules/sends by itself.
    """
    conn = get_conn()
    try:
        row = _need(conn, "email_outbox", email_id)
        old_status = row.get("status")
        if old_status not in {"failed", "approved"}:
            raise HTTPException(409, "仅发送失败或已批准但计划时间已过期的邮件可以重新设定时间")
        if old_status == "approved" and not _planned_time_expired(row):
            raise HTTPException(409, "当前计划发送时间尚未过期；请直接使用正常定时发送")
        if row.get("crm_event_id") or row.get("sent_at") or row.get("smtp_status") == "sent":
            raise HTTPException(409, "该邮件已有发送成功证据，禁止重新设定时间以避免重复发送")
        current_hash = EOS.compute_content_hash(row)
        if payload.expected_content_hash != current_hash:
            raise HTTPException(409, "邮件内容已变化，请刷新后重新处理")
        if row.get("smtp_message_id") or row.get("email_mcp_msgid"):
            raise HTTPException(409, "该邮件已有发送/排程标识，必须先同步 Email MCP 结果")
        try:
            durable = SALES_EMAIL_DISPATCH.job(conn, row, email_id)
        except EMC.EmailMCPError as e:
            raise HTTPException(503, f"无法确认旧排程是否存在，禁止重新设定时间：{e}") from e
        if durable.get("status") != "not_found":
            raise HTTPException(409, "Email MCP 中已存在该 external_id 的记录，请先同步结果")

        send_at = _clean_text(payload.send_at_beijing)
        if not send_at:
            raise HTTPException(400, "必须填写新的发送时间")
        after = dict(row)
        after["send_at_beijing"] = send_at
        new_hash = EOS.compute_content_hash(after)
        try:
            meta=json.loads(row.get("ai_metadata_json") or "{}")
            if not isinstance(meta,dict):raise ValueError("invalid metadata")
        except (TypeError,ValueError) as exc:
            raise HTTPException(409,"旧草稿元数据无法可靠读取") from exc
        meta["owner_manual_send_time"]={
            "source":"crm_authenticated_editor","owner":"crm_admin",
            "beijing_time":send_at,"confirmed_at":now_str()}
        now = now_str()
        conn.execute(
            """UPDATE email_outbox SET send_at_beijing=?, content_hash=?,ai_metadata_json=?,
                      status='awaiting_approval', approval_status='awaiting_approval',
                      approved_content_hash=NULL, approved_at=NULL, approved_by=NULL,
                      smtp_status=NULL, error=NULL, needs_attention=0, updated_at=?
               WHERE id=?""",
            (send_at, new_hash, json.dumps(meta,ensure_ascii=False),now, email_id),
        )
        SV.log_change(conn, "email_outbox", email_id, "send_at_beijing",
                      row.get("send_at_beijing"), send_at,
                      reason=payload.reason or "发送时间已过期，人工重新设定时间；不自动排程", actor=ACTOR)
        SV.log_change(conn, "email_outbox", email_id, "status", old_status, "awaiting_approval",
                      reason="重新设定时间会改变审批绑定版本；撤销旧批准并要求重新人工审批", actor=ACTOR)
        conn.commit()
        return {"ok": True, "item": _decode(_select_one(conn, email_id))}
    finally:
        conn.close()


@router.post("/email-outbox/{email_id}/refresh-local-send-time")
def refresh_local_first_touch_time(email_id: str, payload: EmailDispatchIn):
    """One click to move an expired first-touch draft to earliest work-hours.

    Never approves, schedules, or sends. Existing Email MCP durable records
    must be confirmed absent before changing its content hash.
    """
    try:
        durable = SALES_EMAIL_DISPATCH.job_by_email_id(email_id)
    except EMC.EmailMCPError as err:
        raise HTTPException(503,"邮件服务任务状态尚未确认，禁止改变发送计划") from err
    conn=get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            result=AQ04G.refresh(
                conn,email_id,payload.expected_content_hash,
                durable.get("status")
            )
            conn.commit()
            return result
        except ValueError as exc:
            conn.rollback()
            raise HTTPException(409,str(exc))
    finally:
        conn.close()


@router.post("/email-outbox/{email_id}/schedule")
def schedule_email(email_id: str, payload: EmailDispatchIn, request: Request):
    """Create a durable Email MCP scheduled job and persist its msgid in CRM."""
    conn = get_conn()
    try:
        p1_provenance = None
        if bool(payload.p1_task_id) != bool(payload.p1_verification_id):
            raise HTTPException(409, "P1 来源必须同时提供 task_id 和 verification_id")
        if payload.p1_task_id and payload.p1_verification_id:
            try:
                p1_provenance = P1VS.validate_retry_provenance(
                    conn, task_id=payload.p1_task_id, verification_id=payload.p1_verification_id,
                    source_kind="email", source_ref_id=email_id,
                )
            except P1VS.VerificationError as e:
                raise HTTPException(409, str(e)) from e
        _recover_failed_schedule_for_retry(conn, email_id, payload.expected_content_hash)
        row = _dispatch_preflight(conn, email_id, payload.expected_content_hash, "schedule")
        employee_actor = _bound_dispatch_actor(row, request)
        mcp_payload = EOS.mcp_payload(row, include_schedule_time=True)
        _mark_dispatch_started(conn, row, payload.reason, "定时发送")
        applied = None
        try:
            result = SALES_EMAIL_DISPATCH.dispatch(conn, row, mcp_payload, mode="schedule", employee_actor=employee_actor)
        except EMC.EmailMCPError as e:
            recovered = _reconcile_after_transport_error(conn, row, e)
            if not recovered:
                raise HTTPException(
                    502,
                    f"Email MCP 排程结果暂未确认；已按 external_id={email_id} 自动核对，未确认前不会重复排程",
                ) from e
            result, applied = recovered
        if result.get("status") == "idempotency_conflict":
            _reject_idempotency_conflict(conn, email_id, result)
        if result.get("status") == "failed":
            if applied is None:
                applied = _apply_result_or_conflict(conn, email_id, result)
            conn.commit()
            raise HTTPException(502, f"Email MCP 创建定时任务失败：{result.get('error') or 'unknown error'}")
        returned_external_id = _clean_text(result.get("external_id"))
        if returned_external_id and returned_external_id != email_id:
            _mark_dispatch_unknown(
                conn, email_id,
                EMC.EmailMCPError(f"Email MCP external_id mismatch: {returned_external_id}"),
            )
            raise HTTPException(502, "Email MCP 返回了不匹配的 external_id；已锁定并停止后续派发")
        if result.get("status") in {"sending", "sent", "sent_archive_failed", "cancelled"}:
            if applied is None:
                applied = _apply_result_or_conflict(conn, email_id, result)
            if p1_provenance:
                SV.log_change(
                    conn, "email_outbox", email_id, "p1_retry_provenance", None,
                    f"{p1_provenance['task_id']}|{p1_provenance['verification_id']}",
                    reason=(f"P1 安全重排来源：{p1_provenance['issue_key']}；核验结论 confirmed_not_sent；"
                            f"checked_at={p1_provenance['checked_at']}；checked_by={p1_provenance['checked_by']}"),
                    actor=ACTOR,
                )
            conn.commit()
            return {
                "ok": result.get("status") != "cancelled",
                "mcp_result": result,
                "result_sync": applied,
                "phase": 5,
                "external_id": email_id,
                "item": _decode(_select_one(conn, email_id)),
            }
        msgid = _clean_text(result.get("msgid"))
        if not msgid:
            e = EMC.EmailMCPError("Email MCP schedule response missing msgid")
            _mark_dispatch_unknown(conn, email_id, e)
            raise HTTPException(502, "Email MCP 未返回 msgid；禁止自动重试")
        now = now_str()
        conn.execute(
            """UPDATE email_outbox SET
                   status='scheduled', email_mcp_msgid=?, scheduled_at=?, error=NULL, updated_at=?
               WHERE id=?""",
            (msgid, now, now, email_id),
        )
        SV.log_change(
            conn, "email_outbox", email_id, "email_mcp_msgid",
            row.get("email_mcp_msgid"), msgid,
            reason=payload.reason or "Email MCP 定时任务已创建", actor="system",
        )
        SV.log_change(
            conn, "email_outbox", email_id, "status",
            "sending", "scheduled",
            reason="Email MCP 返回 scheduled + msgid", actor="system",
        )
        if p1_provenance:
            SV.log_change(
                conn, "email_outbox", email_id, "p1_retry_provenance", None,
                f"{p1_provenance['task_id']}|{p1_provenance['verification_id']}",
                reason=(f"P1 安全重排来源：{p1_provenance['issue_key']}；核验结论 confirmed_not_sent；"
                        f"checked_at={p1_provenance['checked_at']}；checked_by={p1_provenance['checked_by']}"),
                actor=ACTOR,
            )
        conn.commit()
        return {"ok": True, "mcp_result": result, "item": _decode(_select_one(conn, email_id))}
    finally:
        conn.close()


@router.post("/email-outbox/{email_id}/sync-result")
def sync_email_result(email_id: str):
    """Query Email MCP by external_id (legacy fallback: msgid) and apply the result to CRM."""
    try:
        result = ERSYNC.sync_one(email_id)
    except KeyError as e:
        raise HTTPException(404, f"email_outbox {email_id} not found") from e
    if not result.get("ok"):
        raise HTTPException(503, result.get("error") or "Email MCP result sync failed")
    conn = get_conn()
    try:
        result["item"] = _decode(_select_one(conn, email_id))
    finally:
        conn.close()
    return result


@router.post("/email-outbox/{email_id}/park-delivery-unconfirmed")
def park_email_delivery_uncertain(email_id: str):
    """Recheck Email MCP and Sent folder; park ambiguous SMTP attempt, no resend."""
    conn=get_conn()
    try:
        row=_need(conn,"email_outbox",email_id)
        if row.get("status")==EDUS.STATUS:
            return {"ok":True,"changed":False,"status":EDUS.STATUS,
                    "id":email_id,"sent":False,"retry":False,
                    "item":_decode(_select_one(conn,email_id))}
        if row.get("status")!="failed":
            raise HTTPException(409,"当前邮件不是需要核查的 SMTP 失败记录")
        try:
            broker = SALES_EMAIL_DISPATCH.job(conn, row, email_id)
            smtp_mid=str(row.get("smtp_message_id") or "")
            if not smtp_mid or any(x in smtp_mid for x in ('"','\n','\r')):
                raise HTTPException(409,"原 SMTP Message-ID 缺失或格式异常")
            sent_id=SALES_EMAIL_DISPATCH.history_search(conn, row,
                folder="Sent",criterion=f'HEADER Message-ID "{smtp_mid}"',limit=30
            )
            addr=str(row.get("to_addr") or "").strip()
            if not addr or any(x in addr for x in ('"','\n','\r')):
                raise HTTPException(409,"原收件人信息不满足只读核查要求")
            sent_recipient=SALES_EMAIL_DISPATCH.history_search(conn, row,
                folder="Sent",criterion=f'TO "{addr}"',limit=30
            )
        except EMC.EmailMCPError as exc:
            raise HTTPException(503,f"邮件服务或只读 IMAP 核验不可用；状态未改变：{exc}") from exc
        try:
            result=EDUS.park(conn,row,broker,sent_id,sent_recipient)
        except ValueError as exc:
            raise HTTPException(409,str(exc)) from exc
        conn.commit()
        result["item"]=_decode(_select_one(conn,email_id))
        return result
    finally:
        conn.close()


@router.post("/email-outbox/{email_id}/rebuild-cancelled")
def rebuild_cancelled_email(email_id: str, payload: EmailCollisionResolveIn):
    """New approval draft for a proven-unattempted cancelled broker job.

    Must never send, schedule or silently transfer an old approval.
    """
    conn=get_conn()
    try:
        old=_need(conn,"email_outbox",email_id)
        if old.get("status") not in {"approved","awaiting_approval","cancelled"}:
            raise HTTPException(409,"仅可重建尚未发送且原定时已取消的邮件")
        try:
            durable=SALES_EMAIL_DISPATCH.job(conn, old, email_id)
        except EMC.EmailMCPError as e:
            raise HTTPException(503,f"邮件服务状态无法核验，禁止重建：{e}") from e
        if not ECJR.broker_proves_never_attempted(old,durable):
            raise HTTPException(409,"邮件服务没有提供未尝试 SMTP 的取消证明，禁止重建")
        try:
            # Provider generation in ECJR.rebuild may be slow. Let the
            # service take the write lock only for final revalidation and
            # atomic old/new outbox changes, not during AI inference.
            result=ECJR.rebuild(
                conn,old,durable,
                reason=payload.reason or "取消定时后以新编号重新人工审批",
            )
            if not result.get("already_exists"):
                SV.log_change(
                    conn,"email_outbox",email_id,"status",
                    old["status"],"cancelled",
                    reason=f"旧邮件编号永久封存，已创建新待审批草稿 {result['new_id']}；未发送",
                    actor=ACTOR,
                )
                SV.log_change(
                    conn,"email_outbox",result["new_id"],"created",
                    None,"awaiting_approval",
                    reason=f"替换已取消任务 {email_id}；必须人工重新审批",
                    actor=ACTOR,
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        result["item"]=_decode(_select_one(conn,result["new_id"]))
        return result
    except ValueError as exc:
        raise HTTPException(409,str(exc)) from exc
    finally:
        conn.close()


@router.post("/email-outbox/{email_id}/restore-cancelled-review")
def restore_cancelled_email_for_review(email_id: str, payload: EmailCollisionResolveIn):
    """Return cancelled scheduled content to review without AI regeneration."""
    conn=get_conn()
    try:
        old=_need(conn,"email_outbox",email_id)
        if old.get("status")!="cancelled" or not old.get("email_mcp_msgid"):
            raise HTTPException(409,"只有已确认取消的 Email MCP 排程可保留原稿回待审")
        try:
            durable=SALES_EMAIL_DISPATCH.job(conn, old, email_id)
        except EMC.EmailMCPError as e:
            raise HTTPException(503,f"邮件服务状态无法核验，未生成新稿：{e}") from e
        try:
            result=ECJR.restore_cancelled_schedule_for_review(
                conn,old,durable,reason=payload.reason or "取消排程后保留原稿待审",
            )
            if not result.get("already_exists"):
                SV.log_change(
                    conn,"email_outbox",result["new_id"],"created",
                    None,"awaiting_approval",
                    reason=f"旧定时任务 {email_id} 已确认取消；保留原 To/CC/主题/正文/附件；审批不继承",
                    actor=ACTOR,
                )
            conn.commit()
            result["item"]=_decode(_select_one(conn,result["new_id"]))
            return result
        except Exception:
            conn.rollback()
            raise
    except ValueError as e:
        raise HTTPException(409,str(e)) from e
    finally:
        conn.close()


@router.post("/email-outbox/{email_id}/recover-presend-failure")
def recover_presend_failure_email(email_id: str, payload: EmailCollisionResolveIn):
    """Recover proven connection/login failure without touching SMTP or old ID.

    Query the broker and Sent mailbox READ ONLY before creating a fresh draft.
    Only the new draft can be separately approved and scheduled by the user.
    """
    conn=get_conn()
    try:
        original=_need(conn,"email_outbox",email_id)
        if original.get("status")=="cancelled":
            for r in conn.execute(
                "SELECT * FROM email_outbox WHERE customer_id=? ORDER BY id DESC",
                (original["customer_id"],),
            ):
                try:
                    metadata=json.loads(r["ai_metadata_json"] or "{}")
                except (ValueError,TypeError):
                    continue
                if (metadata.get("supersedes_email_id")==email_id
                        and metadata.get("prior_failed_presend") is True):
                    return {"ok":True,"already_exists":True,"old_id":email_id,
                            "new_id":r["id"],"status":r["status"],
                            "sent":r["status"] in {"sent","sent_archive_failed"},
                            "item":_decode(_select_one(conn,r["id"]))}
        if original.get("status")!="failed":
            raise HTTPException(409,"只有发送前连接/登录失败的邮件可以安全恢复")
        try:
            broker=SALES_EMAIL_DISPATCH.job(conn, original, email_id)
            if not ECJR.broker_proves_presend_failure(original,broker):
                raise HTTPException(409,"邮件服务不能证明失败发生在真正 SMTP 发送前；禁止重建")
            mid=str(original.get("smtp_message_id") or "")
            addr=str(original.get("to_addr") or "")
            if (not mid or not addr
                    or any(x in mid+addr for x in ('"','\n','\r'))):
                raise HTTPException(409,"缺少安全可核对的 SMTP Message-ID 或收件人")
            sent_id=SALES_EMAIL_DISPATCH.history_search(conn, original,
                folder="Sent",criterion=f'HEADER Message-ID "{mid}"',limit=20
            )
            sent_to=SALES_EMAIL_DISPATCH.history_search(conn, original,
                folder="Sent",criterion=f'TO "{addr}"',limit=20
            )
        except EMC.EmailMCPError as exc:
            raise HTTPException(503,f"邮箱连接暂不可核查，保持原状态：{exc}") from exc
        if not ECJR.presend_absence_corroborated(original,broker,sent_id,sent_to):
            raise HTTPException(409,"已发送文件夹存在匹配记录，或核查不完整；禁止重建以免重复发送")
        try:
            # Never hold SQLite's write lock while the AI Provider composes
            # the replacement; ECJR takes the lock at its commit boundary.
            result=ECJR.rebuild(
                conn,original,broker,
                reason=payload.reason or "SMTP 连接或登录失败，原任务未进入发送阶段；新编号重新人工审批",
            )
            if not result.get("already_exists"):
                SV.log_change(
                    conn,"email_outbox",email_id,"status","failed","cancelled",
                    reason=(f"SMTP connect/login 前置失败；Email MCP last_attempt_at 空；"
                            f"Sent 匹配数 0；旧编号永久封存，新草稿 {result['new_id']} 未发送"),
                    actor=ACTOR,
                )
                SV.log_change(
                    conn,"email_outbox",result["new_id"],"created",None,"awaiting_approval",
                    reason=f"仅生成 {email_id} 的新审核稿，不继承审批，不自动发送",
                    actor=ACTOR,
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        result["item"]=_decode(_select_one(conn,result["new_id"]))
        return result
    except ValueError as exc:
        raise HTTPException(409,str(exc)) from exc
    finally:
        conn.close()


@router.post("/email-outbox/{email_id}/resolve-external-id-collision")
def resolve_external_id_collision(email_id: str, payload: EmailCollisionResolveIn):
    """Retire a stuck CRM draft only when its Email MCP ID belongs to another recipient.

    This never changes the durable Email MCP job or grants approval to a replacement.
    """
    conn = get_conn()
    try:
        row = _need(conn, "email_outbox", email_id)
        if (row.get("status") != "sending" or not row.get("needs_attention")
                or row.get("email_mcp_msgid") or row.get("smtp_message_id")
                or row.get("crm_event_id")
                or "request_hash" not in (row.get("error") or "")):
            raise HTTPException(409, "仅能处理无本邮件发送凭据的 external_id 校验冲突")
        try:
            durable = SALES_EMAIL_DISPATCH.job(conn, row, email_id)
        except EMC.EmailMCPError as e:
            raise HTTPException(503, f"无法核验 Email MCP 记录，保持锁定：{e}") from e
        if (durable.get("status") == "not_found"
                or durable.get("external_id") != email_id
                or durable.get("request_hash") in (None, row.get("content_hash"))
                or (durable.get("to_addr") or "").strip().lower()
                == (row.get("to_addr") or "").strip().lower()):
            raise HTTPException(409, "Email MCP 记录不是可确认的异收件人编号冲突，保持锁定")
        latest = _need(conn, "email_outbox", email_id)
        if latest.get("status") != "sending" or latest.get("crm_event_id"):
            raise HTTPException(409, "邮件状态已变化，请重新核验")
        reason = payload.reason or (
            f"Email MCP external_id={email_id} 已属于另一收件人的请求；"
            "本草稿未进入邮件服务排程，需以新草稿重新人工审批"
        )
        now = now_str()
        conn.execute(
            "UPDATE email_outbox SET status='cancelled', needs_attention=0, "
            "error=?, updated_at=? WHERE id=? AND status='sending'",
            (reason, now, email_id),
        )
        SV.log_change(conn, "email_outbox", email_id, "status", "sending", "cancelled",
                      reason=reason, actor="system")
        conn.commit()
        return {"ok": True, "item": _decode(_select_one(conn, email_id))}
    finally:
        conn.close()


@router.get("/email-outbox/mailbox-schedule-preview/{account_id}")
def personal_mailbox_schedule_preview(account_id: str, request: Request):
    """Owner-only, read-only CRM scheduling snapshot. No SMTP or queue mutation."""
    actor = getattr(getattr(request, "state", None), "crm_user_id", None)
    if not actor:
        raise HTTPException(401, "需要可信员工登录会话")
    import multi_sales_crm_mail_schedule_preview as MAIL_PREVIEW
    conn = get_conn()
    try:
        try:
            return {"ok": True, **MAIL_PREVIEW.preview(
                conn, actor=str(actor), account_id=account_id)}
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
    finally:
        conn.close()


@router.post("/email-outbox/sync-results")
def sync_email_results():
    """Reconcile all scheduled/sending rows by external_id without resending SMTP."""
    return ERSYNC.sync_all()


@router.get("/notifications")
def notifications(unread_only: bool = False, limit: int = 100, request: Request = None):
    # Keep the list endpoint side-effect free. Recovery is handled by the
    # dedicated reconciler/background loop; this endpoint only returns records.
    """Persistent CRM in-app messages for bounce/reconciliation issues."""
    conn = get_conn()
    try:
        import multi_sales_email_policy as MULTI_EMAIL
        if MULTI_EMAIL.multi_mode_enabled():
            actor = getattr(getattr(request,"state",None),"crm_user_id",None)
            role = getattr(getattr(request,"state",None),"crm_user_role",None)
            if not actor or not role:
                raise HTTPException(401,"必须使用经过验证的个人员工会话")
            try:
                return SALES_NOTIFICATIONS.list_mine(conn,user_id=actor,role=role,
                    unread_only=unread_only,limit=limit)
            except SALES_NOTIFICATIONS.PersonalNotificationError as e:
                raise HTTPException(403,str(e)) from e
        where = "WHERE n.is_read=0" if unread_only else ""
        rows = [
            dict(r) for r in conn.execute(
                f"""SELECT n.*, c.name customer_name
                    FROM crm_notifications n
                    LEFT JOIN customers c ON c.id=n.customer_id
                    {where}
                    ORDER BY n.is_read ASC, n.is_resolved ASC,
                             COALESCE(n.last_occurred_at,n.updated_at,n.created_at) DESC
                    LIMIT ?""",
                (max(1, min(int(limit), 300)),),
            )
        ]
        counts = dict(conn.execute(
            """SELECT
                 COUNT(*) total,
                 SUM(CASE WHEN is_read=0 THEN 1 ELSE 0 END) unread,
                 SUM(CASE WHEN is_resolved=0 THEN 1 ELSE 0 END) open
               FROM crm_notifications"""
        ).fetchone())
        return {"ok": True, "items": rows, "counts": counts}
    finally:
        conn.close()


@router.get("/notifications/recovery-plan")
def notification_recovery_plan(limit: int = 500):
    """Read-only explanation of which open notifications are safe to resolve and why."""
    conn = get_conn()
    try:
        return {"ok": True, **NRS.plan(conn, limit=limit)}
    finally:
        conn.close()


def _wa_probe_transport(d: dict) -> dict:
    remote = None; transport_error = None
    try:
        remote = WSC.task_by_external(d["id"])
    except WSC.WhatsAppSchedulerError as exc:
        transport_error = str(exc)
    bridge_state = str((remote or {}).get("state") or "").lower() or None
    extension_status = str((remote or {}).get("extension_status") or d.get("extension_status") or "").lower() or None
    sent_evidence = []
    if d.get("sent_event_id"): sent_evidence.append(f"crm_event:{d['sent_event_id']}")
    if d.get("status") == "sent": sent_evidence.append("crm_status:sent")
    if d.get("extension_status") == "sent": sent_evidence.append("crm_extension_status:sent")
    if bridge_state == "sent": sent_evidence.append("bridge_state:sent")
    if extension_status == "sent": sent_evidence.append("extension_status:sent")
    uncertain = bridge_state in {"sending","awaiting_confirmation","cancel_requested"} or extension_status in {"sending","pending"}
    return {
        "crm_status": d.get("status"), "bridge_task_id": d.get("bridge_task_id"),
        "extension_task_id": d.get("extension_task_id"), "bridge_state": bridge_state,
        "extension_status": extension_status, "sent_event_id": d.get("sent_event_id"),
        "executed_at": d.get("executed_at"), "transport_error": transport_error,
        "sent_evidence": sent_evidence, "has_sent_evidence": bool(sent_evidence),
        "uncertain": bool(uncertain), "error": d.get("error"), "remote": remote,
    }


def _wa_norm_text(value: str | None) -> str:
    return " ".join(str(value or "").replace("\u00a0", " ").split()).strip()


def _wa_complete_probe(conn, outbox_id: str, history_job_id: str) -> dict:
    row = conn.execute("SELECT * FROM whatsapp_outbox WHERE id=?", (outbox_id,)).fetchone()
    if not row:
        raise HTTPException(404, "whatsapp_outbox not found")
    d = dict(row); transport = _wa_probe_transport(d)
    try:
        job = WSC.history_job(history_job_id)
    except WSC.WhatsAppSchedulerError as exc:
        return {"outbox_id":outbox_id,"read_only":True,"job_id":history_job_id,"job_state":"unavailable",
                "transport":transport,"conclusion":"uncertain","conclusion_label":"仍不确定",
                "reasons":[f"WhatsApp Web 读取任务不可用：{exc}"],"web":None}
    phone = "".join(ch for ch in str(d.get("phone_e164") or "") if ch.isdigit())
    job_phone = "".join(ch for ch in str(job.get("phone_e164") or job.get("phoneE164") or "") if ch.isdigit())
    if phone and job_phone and phone != job_phone:
        raise HTTPException(409, "history job 与当前 WhatsApp 收件号码不匹配")
    state = str(job.get("state") or "pending").lower()
    if state == "pending":
        return {"outbox_id":outbox_id,"read_only":True,"job_id":history_job_id,"job_state":"pending",
                "transport":transport,"conclusion":"uncertain","conclusion_label":"仍不确定",
                "reasons":["WhatsApp Web 正在读取目标会话历史"],"web":None}
    clean = state == "completed" and not bool(job.get("parser_error")) and not bool(job.get("partial"))
    history = None; fresh = []; matches = []
    if clean:
        try:
            history = WSC.history_messages(phone, limit=120)
        except WSC.WhatsAppSchedulerError as exc:
            clean = False
            history = {"messages":[],"error":str(exc)}
        created_at = int(job.get("created_at") or 0)
        if clean:
            for m in history.get("messages") or []:
                if int(m.get("synced_at") or 0) < created_at:
                    continue
                fresh.append(m)
                direction = str(m.get("direction") or "").lower()
                if direction in {"out","outbound"} and _wa_norm_text(m.get("text")) == _wa_norm_text(d.get("message")):
                    matches.append(m)
    web = {
        "job_state": state, "parser_error": bool(job.get("parser_error")), "partial": bool(job.get("partial")),
        "error": job.get("error"), "fresh_message_count": len(fresh),
        "exact_outbound_matches": [{k:m.get(k) for k in ("message_key","timestamp_text","text","synced_at")} for m in matches],
        "clean_complete_read": bool(clean),
    }
    reasons = []
    if transport["has_sent_evidence"]:
        conclusion = "confirmed_sent"; label = "确认已发送"
        reasons.append("CRM / Bridge / Extension 存在明确 sent 证据")
    elif clean and matches:
        conclusion = "confirmed_sent"; label = "确认已发送"
        reasons.append("最新 WhatsApp Web 完整读取中发现与本次 outbox 文本完全一致的 outbound 消息")
    elif clean and not matches and str(transport.get("extension_status") or "") in {"failed","missed","cancelled"} and str(transport.get("crm_status") or "") in {"failed","missed","cancelled"}:
        conclusion = "confirmed_not_sent"; label = "确认未发送"
        reasons.append("Extension/CRM 均为未发送终态，且最新 WhatsApp Web 完整读取未发现该 outbound 文本")
    else:
        conclusion = "uncertain"; label = "仍不确定"
        if not clean:
            reasons.append("WhatsApp Web 读取未完整完成或 parser/partial 状态不干净")
        elif not matches:
            reasons.append("WhatsApp Web 当前未发现精确 outbound 文本，但单凭缺失不足以证明未发送")
        if transport.get("uncertain"):
            reasons.append("Bridge/Extension 仍处于非终态")
        if transport.get("transport_error"):
            reasons.append("Bridge 实时状态读取失败")
    return {"outbox_id":outbox_id,"read_only":True,"job_id":history_job_id,"job_state":state,
            "transport":transport,"web":web,"conclusion":conclusion,"conclusion_label":label,"reasons":reasons}


@router.post("/attention-center/whatsapp/{outbox_id}/web-probe")
def start_attention_whatsapp_web_probe(outbox_id: str):
    """Start a read-only WhatsApp Web history verification job. Never sends or retries."""
    conn = get_conn()
    try:
        row = conn.execute("SELECT * FROM whatsapp_outbox WHERE id=?", (outbox_id,)).fetchone()
        if not row:
            raise HTTPException(404, "whatsapp_outbox not found")
        d = dict(row)
        try:
            job = WSC.create_history_job(phone_e164=d.get("phone_e164") or "", chat_title=d.get("recipient_name"), limit=80, max_scrolls=6)
        except WSC.WhatsAppSchedulerError as exc:
            raise HTTPException(409, f"无法启动 WhatsApp Web 只读核验：{exc}") from exc
        return {"ok":True,"outbox_id":outbox_id,"job_id":job.get("id"),"existing":bool(job.get("existing")),
                "note":"只读读取 WhatsApp Web；不会发送、重试或改排程。读取成功后可能按现有规则同步真实 inbound 历史到 CRM。"}
    finally:
        conn.close()


@router.get("/attention-center/whatsapp/{outbox_id}/web-probe/{history_job_id}")
def get_attention_whatsapp_web_probe(outbox_id: str, history_job_id: str):
    conn = get_conn()
    try:
        probe = _wa_complete_probe(conn,outbox_id,history_job_id)
    finally:
        conn.close()
    auto_resolution = None
    web = probe.get("web") or {}
    if probe.get("conclusion") == "confirmed_sent" and web.get("clean_complete_read") and web.get("exact_outbound_matches"):
        try:
            auto_resolution = WRS.resolve_from_cached_history(outbox_id, actor="system")
        except (KeyError, ValueError, WSC.WhatsAppSchedulerError) as exc:
            auto_resolution = {"ok": False, "resolved": False, "error": str(exc)}
    if auto_resolution:
        probe["auto_resolution"] = auto_resolution
        if auto_resolution.get("resolved"):
            probe["auto_applied"] = True
            probe["conclusion_label"] = "确认已发送 · CRM 已自动收口"
    return {"ok":True,"probe":probe}


@router.get("/attention-center/whatsapp/{outbox_id}/probe")
def probe_attention_whatsapp(outbox_id: str):
    """Read-only live transport probe for a WhatsApp attention item."""
    conn = get_conn()
    try:
        row = conn.execute("SELECT * FROM whatsapp_outbox WHERE id=?", (outbox_id,)).fetchone()
        if not row:
            raise HTTPException(404, "whatsapp_outbox not found")
        d = dict(row)
        return {"ok":True,"probe":dict(_wa_probe_transport(d),outbox_id=outbox_id,read_only=True)}
    finally:
        conn.close()


@router.get("/attention-center")
def attention_center(limit: int = 200):
    """Unified read-only operational queue; never retries, cancels or sends."""
    conn = get_conn()
    try:
        cap = max(1, min(int(limit), 500)); items = []
        # Do not flag old-template provenance as an exception. Actual
        # scheduled broker status and delivery/bounce errors are preserved
        # and monitored by the ordinary independent queue below.
        for r in conn.execute("""SELECT e.id,c.name customer_name,e.customer_id,e.status,e.error,e.delivery_status,e.last_bounce_reason,e.updated_at FROM email_outbox e LEFT JOIN customers c ON c.id=e.customer_id WHERE e.needs_attention=1 OR e.status='failed' ORDER BY e.updated_at DESC LIMIT ?""", (cap,)):
            d=dict(r); items.append({"key":"email:"+d["id"],"kind":"email","severity":"error" if d["status"]=='failed' else "warning","customer_id":d["customer_id"],"customer_name":d["customer_name"],"ref_id":d["id"],"status":d["status"],"title":"Email 发送/投递异常","detail":d.get("error") or d.get("last_bounce_reason") or d.get("delivery_status") or "需要人工核对","delivery_status":d.get("delivery_status"),"can_acknowledge":bool(d.get("delivery_status") in {"partial_bounce","bounced"} and d.get("status") != "failed"),"updated_at":d.get("updated_at")})
        for r in conn.execute("""SELECT w.id,c.name customer_name,w.customer_id,w.status,w.extension_status,w.error,w.updated_at FROM whatsapp_outbox w LEFT JOIN customers c ON c.id=w.customer_id WHERE w.needs_attention=1 OR w.status IN ('failed','missed','awaiting_confirmation') ORDER BY w.updated_at DESC LIMIT ?""", (cap,)):
            d=dict(r); items.append({"key":"wa:"+d["id"],"kind":"whatsapp","severity":"error" if d["status"]=='failed' else "warning","customer_id":d["customer_id"],"customer_name":d["customer_name"],"ref_id":d["id"],"status":d["status"],"title":"WhatsApp 发送/取消异常","detail":d.get("error") or d.get("extension_status") or "需要人工核对","updated_at":d.get("updated_at")})
        for d in WHS.unmatched_identity_groups(conn, limit=cap):
            if d.get("hide_from_attention"):
                continue
            count = int(d.get("message_count") or 0)
            detail = (
                (d.get("phone_e164") or "未知号码")
                + f" · {count} 条消息 · "
                + str(d.get("latest_message") or "")[:160]
            )
            items.append({
                "key": d["group_key"],
                "kind": "identity",
                "severity": "warning",
                "customer_id": None,
                "customer_name": None,
                "ref_id": d["latest_inbound_id"],
                "status": d["status"],
                "title": "WhatsApp 身份待确认",
                "detail": detail,
                "updated_at": d.get("updated_at"),
                "group_key": d["group_key"],
                "phone_e164": d.get("phone_e164"),
                "message_count": count,
                "first_timestamp": d.get("first_timestamp"),
                "latest_timestamp": d.get("latest_timestamp"),
                "time_range": d.get("time_range"),
                "latest_message": d.get("latest_message"),
                "recent_messages": d.get("recent_messages") or [],
                "unmatched_count": d.get("unmatched_count"),
                "ambiguous_count": d.get("ambiguous_count"),
                "classification": d.get("classification"),
                "classification_reason": d.get("reason"),
                "classification_rule_version": d.get("rule_version"),
                "classification_evidence": d.get("evidence") or {},
                "attention_reason": d.get("attention_reason"),
            })
        for r in conn.execute("""SELECT n.id,n.kind,n.severity,n.title,n.body,n.customer_id,c.name customer_name,n.updated_at FROM crm_notifications n LEFT JOIN customers c ON c.id=n.customer_id WHERE n.is_resolved=0 AND n.kind IN ('stale_reply_draft','whatsapp_cancel_failed','agent_ai_failure','agent_ai_safety_block','agent_worker_heartbeat','agent_worker_stalled','agent_worker_coverage_gap') ORDER BY n.updated_at DESC LIMIT ?""", (cap,)):
            d=dict(r); items.append({"key":"notice:"+d["id"],"kind":d["kind"],"severity":d["severity"],"customer_id":d["customer_id"],"customer_name":d["customer_name"],"ref_id":d["id"],"status":"open","title":d["title"],"detail":d.get("body") or "需要人工核对","updated_at":d.get("updated_at")})
        # Keep provenance-linked P1 retries visible while the new transport attempt is still in flight,
        # even though the original needs_attention flag has been cleared by a successful reschedule.
        represented = {x.get("key") for x in items}
        for tr in conn.execute("""SELECT t.id,t.customer_id,t.note,t.updated_at,c.name customer_name
                                  FROM tasks t LEFT JOIN customers c ON c.id=t.customer_id
                                  WHERE t.status='open' AND t.note LIKE '【系统高风险异常待处理】%'"""):
            td = dict(tr); issue_key = None
            for line in str(td.get("note") or "").splitlines():
                if line.startswith("异常键："):
                    issue_key = line.split("：",1)[1].strip(); break
            if not issue_key or issue_key in represented or ":" not in issue_key:
                continue
            sk, ref = issue_key.split(":",1)
            if sk not in {"email","whatsapp"}:
                continue
            prov = P1RL.linked_retry_state(conn, sk, ref)
            if not prov or prov.get("task_id") != td["id"]:
                continue
            table = "email_outbox" if sk == "email" else "whatsapp_outbox"
            rr = conn.execute(f"SELECT status,updated_at FROM {table} WHERE id=?", (ref,)).fetchone()
            if not rr or rr["status"] not in {"scheduled","sending","awaiting_confirmation","failed","missed"}:
                continue
            items.append({"key":issue_key,"kind":sk,"severity":"warning","customer_id":td["customer_id"],
                          "customer_name":td["customer_name"],"ref_id":ref,"status":rr["status"],
                          "title":"P1 安全重排等待最终结果","detail":f"已从 P1 核验进入安全重排，当前状态 {rr['status']}；在真实终态返回前保持待处理。",
                          "updated_at":rr["updated_at"] or td["updated_at"],"p1_task_id":td["id"],"p1_waiting_final":True})
        for x in items:
            detail = str(x.get("detail") or "").lower()
            if x.get("legacy_ai_origin") and x.get("status") == "scheduled":
                x["priority"],x["priority_group"]=1,"高风险：旧模板外部排程需要人工核对"
            elif x.get("legacy_ai_origin"):
                x["priority"],x["priority_group"]=4,"旧模板待重新生成 AI 审核稿"
            elif x.get("p1_waiting_final") or x.get("kind") == "whatsapp_cancel_failed" or x.get("status") == "awaiting_confirmation" or any(k in detail for k in ("取消失败", "未确认", "cannot safely", "idempotency", "external_id")):
                x["priority"], x["priority_group"] = 1, "高风险：可能重复发送/取消未确认"
            elif x.get("kind") in {"email", "whatsapp", "stale_reply_draft"} and (x.get("status") in {"failed", "missed", "open"} or x.get("kind") == "stale_reply_draft"):
                x["priority"], x["priority_group"] = 2, "发送失败 / 回复上下文异常"
            elif x.get("kind") == "email" and x.get("delivery_status") in {"partial_bounce", "bounced"}:
                x["priority"], x["priority_group"] = 3, "退信 / 投递异常"
            elif (
                x.get("kind") == "identity"
                and x.get("classification") == "suspected_customer_reply"
            ):
                x["priority"], x["priority_group"] = 3, "疑似客户回复：身份待确认"
            elif x.get("kind") == "identity":
                x["priority"], x["priority_group"] = 4, "身份冲突待确认"
            else:
                x["priority"], x["priority_group"] = 5, "其他异常"
        # Explain why each row is still open, where it should be handled, and the exact
        # condition that removes it from the operational queue. These are descriptive only.
        for x in items:
            kind = x.get("kind")
            status = str(x.get("status") or "")
            if x.get("legacy_ai_origin"):
                x["why_open"]=("邮件已经提交独立的 Email MCP 持久排程。"
                    "新 AI 来源门禁不影响旧持久任务。" if status=="scheduled" else
                    "该邮件没有可信的 AI、客户回复或 CRM 用户创建审计证据。")
                x["next_step"]=("立即在待审批/定时队列核查发送状态；如尚未执行且"
                    "不希望发旧稿，由你人工点击“取消定时”，确认 Email MCP 已取消后"
                    "再选择新编号 AI 草稿并重新批准。" if status=="scheduled" else
                    "在待审批列表挂起或删除来源不明的旧模板；如果需要手工编写，"
                    "请从 CRM 客户页新建邮件草稿并逐版人工审批，不能伪造创建记录。")
                x["resolves_when"]=("Email MCP 真实终态经同步后不再是 scheduled，"
                    "例如 sent 或确认 cancelled。" if status=="scheduled" else
                    "旧模板不再处于待审批/已批准状态。")
                x["handle_view"]="approvals"
            elif kind == "identity":
                if x.get("classification") == "suspected_customer_reply":
                    x["title"] = "疑似客户 WhatsApp 回复待确认身份"
                    x["why_open"] = "消息包含洛可产品/业务上下文以及采购或技术动作，但号码无法唯一关联 CRM 联系人。"
                else:
                    x["title"] = "WhatsApp 身份冲突待确认"
                    x["why_open"] = "该号码同时命中多个 CRM 联系人，系统不能安全决定应写入哪条客户时间线。"
                x["next_step"] = "到 WA消息页按号码核对联系人；确认唯一身份后导入，该号码的剩余消息会随后重新匹配。"
                x["resolves_when"] = "该号码下所有 staged 消息的 match_status 都变为 matched/imported 后，号码级异常组自动消失。"
                x["handle_view"] = "wa-inbox"
            elif kind == "email" and x.get("delivery_status") in {"partial_bounce", "bounced"} and status != "failed":
                x["why_open"] = "邮件已经由 SMTP 成功发出，但收件地址产生永久/部分退信；发送成功与投递失败是两件事。"
                x["next_step"] = "核对退信地址与原因；确认该退信已人工处理后可收口异常，退信证据和禁发信息仍保留。"
                x["resolves_when"] = "人工执行“退信已核对，收口此异常”，将 needs_attention 清零；delivery_status/bounce 审计不会删除。"
                x["handle_view"] = "attention"
            elif kind == "whatsapp" and status in {"failed", "missed"}:
                x["why_open"] = "WhatsApp Scheduler/Extension 已返回失败或错过执行，CRM 没有 sent_event_id，不能视为已发送。"
                x["next_step"] = "先核对 Bridge、Extension 与 WhatsApp Web 的真实结果；只有确认未发送且批准版本仍有效时才进入安全重排。"
                x["resolves_when"] = "若安全重排后取得真实 sent/cancelled 终态则自动收口；若保持 failed/missed 则继续留在异常中心。"
                x["handle_view"] = "approvals"
            elif kind == "whatsapp" and status == "awaiting_confirmation":
                x["why_open"] = "发送结果尚未确认，存在重复发送风险，因此必须保持 fail-closed。"
                x["next_step"] = "核对 Bridge/Extension/WhatsApp Web 的实际状态，不要创建替代发送。"
                x["resolves_when"] = "权威传输结果同步为 sent/cancelled，或确认未发送后进入受控安全重排并取得最终结果。"
                x["handle_view"] = "approvals"
            elif kind in {"stale_reply_draft", "whatsapp_cancel_failed"}:
                x["why_open"] = "回复上下文或取消状态仍不确定，继续使用旧发送上下文可能造成误发。"
                x["next_step"] = "核对最新客户回复及真实取消/发送状态；不要复用失效草稿。"
                x["resolves_when"] = "对应通知被生命周期同步器确认恢复并标记 resolved。"
                x["handle_view"] = "approvals"
            elif x.get("p1_waiting_final"):
                x["why_open"] = "P1 已进入安全重排，但真实最终发送结果尚未返回。"
                x["next_step"] = "等待/核对传输端最终 sent、failed 或 cancelled 结果，不要重复排程。"
                x["resolves_when"] = "真实 sent/cancelled 终态回写并关闭原 P1；failed 则继续保持开放。"
                x["handle_view"] = "attention"
            else:
                x["why_open"] = "该记录仍满足异常中心的开放条件，需要人工或同步器确认状态。"
                x["next_step"] = "按当前渠道核对真实传输证据后再处理。"
                x["resolves_when"] = "对应异常条件不再成立后自动从队列移除。"
                x["handle_view"] = "attention"

        # Link active P1 task and latest structured verification into each attention item.
        for x in items:
            issue_key = (f"whatsapp:{x.get('ref_id')}" if x.get("kind") == "whatsapp" else x.get("key"))
            task = conn.execute("""SELECT id,note FROM tasks
                                  WHERE status='open' AND note LIKE '【系统高风险异常待处理】%'
                                    AND note LIKE ? ORDER BY created_at DESC,id DESC LIMIT 1""",
                                (f"%异常键：{issue_key}%",)).fetchone()
            if not task and x.get("p1_task_id"):
                task = conn.execute("SELECT id,note FROM tasks WHERE id=?", (x["p1_task_id"],)).fetchone()
            if not task:
                continue
            x["p1_task_id"] = task["id"]
            try:
                p1chain = P1RL.chain(conn, task["id"])
                x["p1_risk_code"] = p1chain.get("risk_code")
                x["p1_risk_reason"] = p1chain.get("risk_reason")
            except KeyError:
                pass
            vr = conn.execute("""SELECT conclusion,checked_by,checked_at,email_mcp_state,smtp_status,
                                      message_id,bridge_state,extension_status,crm_event_id,note
                               FROM p1_verifications WHERE task_id=?
                               ORDER BY checked_at DESC,id DESC LIMIT 1""", (task["id"],)).fetchone()
            if vr:
                x["latest_verification"] = dict(vr)
                if vr["conclusion"] in {"pending", "conflict"}:
                    x["requires_user_confirmation"] = True
                    x["user_confirmation_options"] = ["sent", "not_sent"]
                    x["priority"] = 1
                    x["priority_group"] = "高风险：需要用户确认发送结果"
                    x["title"] = "P1 发送状态需要用户确认"
                    x["why_open"] = (
                        "自动核验仍无法从 CRM 与权威传输证据唯一确认本次是否真实发送；"
                        "系统保持 fail-closed，禁止自行重发。"
                    )
                    x["next_step"] = (
                        "请根据 Email Sent/收件结果或 WhatsApp Web 等独立事实，"
                        "明确确认“已发送”或“未发送”。"
                    )
                    x["resolves_when"] = (
                        "确认已发送后补齐真实 outbound event 并自动收口；"
                        "确认未发送后只开放现有安全重排审查资格，不会自动重排或发送。"
                    )
                    x["handle_view"] = "attention"

        items.sort(key=lambda x: (x.get("priority", 9), "" if not x.get("updated_at") else "".join(chr(255-ord(c)) if ord(c)<256 else c for c in str(x.get("updated_at")))))
        items=items[:cap]; counts={}; priority_counts={}
        for x in items:
            counts[x["kind"]]=counts.get(x["kind"],0)+1
            g=x.get("priority_group") or "其他异常"; priority_counts[g]=priority_counts.get(g,0)+1
        return {"ok":True,"items":items,"counts":{"total":len(items),**counts},"priority_counts":priority_counts}
    finally:
        conn.close()


@router.post("/attention-center/email/{email_id}/acknowledge-bounce")
def acknowledge_email_bounce_attention(email_id: str):
    """Acknowledge a permanent bounce after human review; preserve all bounce evidence/audit."""
    conn = get_conn()
    try:
        row = conn.execute("SELECT * FROM email_outbox WHERE id=?", (email_id,)).fetchone()
        if not row:
            raise HTTPException(404, "email_outbox not found")
        d = dict(row)
        if d.get("delivery_status") not in {"partial_bounce", "bounced"}:
            raise HTTPException(409, "该邮件没有可确认处理的永久退信记录")
        if d.get("status") == "failed":
            raise HTTPException(409, "该邮件同时存在发送失败，必须先核对发送结果，不能仅确认退信后移除异常")
        now = now_str()
        conn.execute("UPDATE email_outbox SET needs_attention=0,updated_at=? WHERE id=?", (now, email_id))
        conn.execute("""UPDATE crm_notifications SET is_resolved=1,resolved_at=?,updated_at=?
                        WHERE outbox_id=? AND kind IN ('email_bounce','email_bounce_unmatched') AND is_resolved=0""",
                     (now, now, email_id))
        SV.log_change(conn, "email_outbox", email_id, "needs_attention", d.get("needs_attention"), 0,
                      reason="人工已核对永久退信；保留 delivery_status/退信证据，仅从异常待处理队列收口", actor=ACTOR)
        conn.commit()
        return {"ok": True, "id": email_id, "delivery_status": d.get("delivery_status"), "audit_preserved": True}
    finally:
        conn.close()


@router.post("/notifications/{notification_id}/read")
def read_notification(notification_id: str, request: Request = None):
    conn = get_conn()
    try:
        import multi_sales_email_policy as MULTI_EMAIL
        if MULTI_EMAIL.multi_mode_enabled():
            actor = getattr(getattr(request,"state",None),"crm_user_id",None)
            role = getattr(getattr(request,"state",None),"crm_user_role",None)
            if not actor or not role:
                raise HTTPException(401,"必须使用经过验证的员工会话")
            try:
                SALES_NOTIFICATIONS.mark_read(conn,user_id=actor,role=role,
                                              notification_id=notification_id)
            except SALES_NOTIFICATIONS.PersonalNotificationError as e:
                raise HTTPException(403,str(e)) from e
            conn.commit()
            return {"ok":True,"id":notification_id,"employee_scope":"mine"}
        if not NS.mark_read(conn, notification_id):
            raise HTTPException(404, f"notification {notification_id} not found")
        conn.commit()
        return {"ok": True, "id": notification_id}
    finally:
        conn.close()


@router.post("/notifications/read-all")
def read_all_notifications(request: Request = None):
    conn = get_conn()
    try:
        import multi_sales_email_policy as MULTI_EMAIL
        if MULTI_EMAIL.multi_mode_enabled():
            actor = getattr(getattr(request,"state",None),"crm_user_id",None)
            role = getattr(getattr(request,"state",None),"crm_user_role",None)
            if not actor or not role:
                raise HTTPException(401,"必须使用经过验证的员工会话")
            try:
                changed=SALES_NOTIFICATIONS.mark_all_read(conn,user_id=actor,role=role)
            except SALES_NOTIFICATIONS.PersonalNotificationError as e:
                raise HTTPException(403,str(e)) from e
            conn.commit()
            return {"ok":True,"changed":changed,"employee_scope":"mine"}
        changed = NS.mark_all_read(conn)
        conn.commit()
        return {"ok": True, "changed": changed}
    finally:
        conn.close()


@router.get("/email-bounces/status")
def email_bounce_status():
    """Operational status/cursor/recent permanent DSNs. Does not touch IMAP."""
    return EBSYNC.status()


class EmailIngestPreviewIn(BaseModel):
    kind: Literal["replies", "bounces"] = "replies"
    limit: int = 20


@router.post("/email-ingestion/preview")
def email_ingestion_preview(payload: EmailIngestPreviewIn):
    import email_ingest_preview as PREVIEW
    from lanjing_workspace_service import WorkspaceError
    try:
        return PREVIEW.preview(payload.kind, payload.limit)
    except (EMC.EmailMCPError, WorkspaceError) as exc:
        raise HTTPException(503, str(exc)) from exc


@router.post("/email-bounces/sync")
def sync_email_bounces():
    """Explicitly scan IMAP for new permanent DSNs and apply safe CRM updates."""
    result = EBSYNC.sync_once()
    if not result.get("ok"):
        raise HTTPException(503, result.get("error") or "Email bounce sync failed")
    return result


@router.get("/email-replies/status")
def email_reply_status():
    """Reply-sync cursor, match counts and recent inbound records. Does not touch IMAP."""
    return ERPSYNC.status()


@router.post("/email-replies/sync")
def sync_email_replies():
    """Scan new ordinary inbound mail and write matched messages into CRM."""
    result = ERPSYNC.sync_once()
    if not result.get("ok"):
        raise HTTPException(503, result.get("error") or "Email reply sync failed")
    return result


@router.get("/email-ai/status")
def email_ai_status(request:Request,compact: int = 0):
    """AI provider state, pending matched replies and recent analyses. No model call."""
    if LBC.PUBLIC_BRAND=="lanjing":
        actor=_email_review_actor(request)
        conn=get_conn()
        try:
            out=OWNER_AI_TOOLS.ai_reply_status(conn,actor)
        finally:conn.close()
    else:
        out=EAISYNC.status()
        out["provider_call_audits"]=AIP.recent_provider_call_audits(30)
    if compact:
        for row in out.get("recent") or []:
            for key in (
                "provider_payload_json", "input_hash", "requested_products_json",
                "unsupported_products_json", "requested_actions_json", "questions_json",
                "risk_flags_json",
            ):
                row.pop(key, None)
        out.pop("provider_call_audits", None)
        out["compact"] = True
    return out


@router.get("/email-ai/provider-settings")
def email_ai_provider_settings():
    """CRM-local Provider model setting. Does not call the model."""
    return {
        "provider": AIP.provider_status(),
        "settings": AIP.provider_settings_status(),
        "provider_call_audits": AIP.recent_provider_call_audits(30),
    }


def _provider_profile_admin(request: Request):
    # Native M640 verified gateway flag is separate from retired CRM_MULTI_USER_AUTH.
    if getattr(request.state,"crm_native_signed_admin",False) is True:
        return "usr_alex"
    return _verified_sales_admin(request)


def _account_limit_status(conn):
    import approval_budget_service as BUDGET
    import account_limit_config as LIMIT
    config=LIMIT.read(conn)
    approval=BUDGET.snapshot(conn)
    # Report only aggregate usage, no employee roster or individual controls.
    return {"mode":config["mode"],"modes":config["modes"],"limits":config["defaults"],
            "approval":{k:approval[k] for k in ("counts","caps","remaining","at_cap","scope","company_cap_enabled")},
            "active_account_count":len(LIMIT.accounts(conn))}


@router.get("/email-ai/account-limits")
def get_account_limits(request: Request, usage: bool=False):
    _provider_profile_admin(request)
    conn=get_conn()
    try:
        if usage:
            import account_limit_config as LIMIT
            return LIMIT.usage_snapshot(conn)
        return _account_limit_status(conn)
    finally:conn.close()


@router.post("/email-ai/account-limits")
def save_account_limits(request: Request,payload: dict):
    actor=_provider_profile_admin(request)
    import account_limit_config as LIMIT
    conn=get_conn()
    try:
        if set(payload)!={"modes","limits"}:raise ValueError("请刷新页面后为每个功能分别设置限额类型")
        # Serialize mode change against final draft count+insert transaction.
        conn.execute("BEGIN IMMEDIATE")
        LIMIT.update(conn,actor,payload["modes"],payload["limits"])
        conn.commit()
        return {"ok":True,**_account_limit_status(conn)}
    except ValueError as exc:raise HTTPException(400,str(exc)) from None
    finally:conn.close()


@router.get("/email-ai/provider-profiles")
def get_email_ai_profiles(request: Request):
    _provider_profile_admin(request)
    return AIP.profile_status()


@router.post("/email-ai/provider-profiles")
def update_email_ai_profiles(request: Request, payload: dict):
    actor=_provider_profile_admin(request)
    action=payload.get("action")
    try:
        previous=AIP.profile_status()
        before=previous.get("manual_id") or previous["active_id"]
        if action=="save":
            pid=AIP.PROFILES.save(AIP.RUNTIME_SETTINGS_PATH,payload)
        elif action in ("activate","set_manual"):
            if AIP.MODE!="codex":raise ValueError("手动切换需要 Codex / 兼容 API 混合模式")
            pid=AIP.PROFILES.set_manual(AIP.RUNTIME_SETTINGS_PATH,payload.get("id"),
                payload.get("confirm_external") is True)
        elif action in ("restore_auto","set_priority","set_task_routes"):
            raise ValueError("仅支持手动启用单个 Provider，请刷新管理页面")
        elif action=="delete":
            pid=payload.get("id")
            AIP.PROFILES.delete(AIP.RUNTIME_SETTINGS_PATH,pid)
        elif action=="test":
            return {"ok":True,"result":AIP.test_profile_connectivity(payload)}
        elif action=="test_saved":
            result=AIP.test_saved_profile_connectivity(payload.get("id"))
            return {"ok":bool(result.get("ok")),"result":result}
        else:raise ValueError("未知配置操作")
        # Only profile IDs and operation, never any input or key.
        conn=get_conn()
        try:
            SV.log_change(conn,"provider_settings","email-ai","profile_"+action,
                          before,str(pid),reason="CRM 管理员手动 Provider 配置",actor=actor)
            conn.commit()
        finally:conn.close()
        return {"ok":True,"profile_id":pid,**AIP.profile_status()}
    except (ValueError,AIP.EmailAIError) as exc:
        raise HTTPException(400,str(exc)) from None
    except (OSError,TypeError,KeyError):
        raise HTTPException(503,"Provider 配置操作未能完成，请重新读取状态") from None


@router.get("/email-ai/provider-efficiency")
def email_ai_provider_efficiency(days: int=7, limit: int=25):
    """Read-only per-customer Provider outcome and usage efficiency audit."""
    import datetime as dt
    import provider_efficiency_guard as EFFICIENCY
    import provider_context_monitor as CONTEXT_MONITOR
    import provider_result_receipt as RECEIPTS
    from zoneinfo import ZoneInfo
    since=(dt.datetime.now(ZoneInfo("Asia/Shanghai"))-
           dt.timedelta(days=max(1,min(int(days),90)))).strftime("%Y-%m-%d %H:%M:%S")
    conn=get_conn()
    try:
        return {"ok":True,"provider":AIP.provider_status(),
                "yield":EFFICIENCY.summary(conn,since=since,limit=limit),
                "context_monitor":CONTEXT_MONITOR.aggregate(
                    conn,since=since,limit=limit),
                "provider_receipts":RECEIPTS.summary(
                    AIP.RUNTIME_SETTINGS_PATH.parent/"provider_receipts"),
                "priority_receipts":RECEIPTS.summary(
                    AIP.RUNTIME_SETTINGS_PATH.parent/"provider_priority_receipts")}
    finally:
        conn.close()


@router.post("/email-ai/provider-settings")
def save_email_ai_provider_settings(payload: EmailAIProviderSettingsIn):
    """Persist CRM-only model, per-task reasoning effort, and invocation gate."""
    if all(value is None for value in (
        payload.model, payload.enabled, payload.default_reasoning_effort,
        payload.initial_outreach_reasoning_effort
    )):
        raise HTTPException(400, "至少需要提交一项 Provider 设置")
    old_model = AIP.current_model()
    old_enabled = AIP.provider_enabled()
    old_normal = AIP.current_reasoning_effort()
    old_outreach = AIP.current_reasoning_effort("generate_initial_outreach_v1")
    try:
        settings = AIP.save_provider_settings(
            model=payload.model, enabled=payload.enabled,
            default_reasoning_effort=payload.default_reasoning_effort,
            initial_outreach_reasoning_effort=payload.initial_outreach_reasoning_effort,
        )
    except AIP.EmailAIError as exc:
        raise HTTPException(400, str(exc)) from exc
    conn = get_conn()
    try:
        if payload.model is not None and settings.get("model") != old_model:
            SV.log_change(
                conn, "provider_settings", "email-ai", "model",
                old_model, settings.get("model"),
                reason="CRM AI Provider 模型设置", actor=ACTOR,
            )
        if (payload.default_reasoning_effort is not None
                and settings["default_reasoning_effort"] != old_normal):
            SV.log_change(
                conn, "provider_settings", "email-ai", "default_reasoning_effort",
                old_normal, settings["default_reasoning_effort"],
                reason="CRM 普通任务推理强度（不修改全局 Codex）", actor=ACTOR,
            )
        if (payload.initial_outreach_reasoning_effort is not None
                and settings["initial_outreach_reasoning_effort"] != old_outreach):
            SV.log_change(
                conn, "provider_settings", "email-ai", "initial_outreach_reasoning_effort",
                old_outreach, settings["initial_outreach_reasoning_effort"],
                reason="CRM 首次开发与 LinkedIn 推理强度", actor=ACTOR,
            )
        if payload.enabled is not None and bool(payload.enabled) != old_enabled:
            SV.log_change(
                conn, "provider_settings", "email-ai", "enabled",
                str(old_enabled).lower(), str(bool(payload.enabled)).lower(),
                reason=("CRM Provider 调用恢复" if payload.enabled else "CRM Provider 调用暂停"),
                actor=ACTOR,
            )
            if payload.enabled:
                conn.execute(
                    """UPDATE tasks SET processing_state='idle',updated_at=?
                       WHERE status='open' AND processing_state='provider_paused'""",
                    (now_str(),),
                )
        conn.commit()
    finally:
        conn.close()
    return {
        "ok": True,
        "provider": AIP.provider_status(),
        "settings": settings,
    }


@router.post("/email-ai/provider-test")
def test_email_ai_provider(payload: EmailAIProviderTestIn, request: Request):
    """Run one isolated no-customer-data Codex request against the selected model."""
    _provider_profile_admin(request)
    if not AIP.provider_enabled():
        raise HTTPException(423, "Provider 已暂停，请先恢复 Provider 调用")
    try:
        result = AIP.test_connectivity(payload.model)
    except AIP.EmailAIError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {
        "ok": bool(result.get("ok")),
        "result": result,
        "saved_model": AIP.provider_settings_status().get("saved_model"),
    }


class AIClarificationAnswerIn(BaseModel):
    answers: List[dict]


@router.get("/ai-reply/clarifications")
def ai_reply_clarifications():
    """Read-only actionable human answers; no provider calls or send authority."""
    import ai_reply_clarification_service as CLARIFY
    conn=get_conn()
    try:
        pending=CLARIFY.list_pending(conn,limit=50)
        counts={r["state"]:r["n"] for r in conn.execute(
            "SELECT state,COUNT(*) n FROM ai_reply_clarifications GROUP BY state")}
        return {"ok":True,"items":pending,"counts":counts}
    finally:
        conn.close()


@router.post("/ai-reply/clarifications/{question_id}/answer")
def answer_ai_reply_clarification(question_id: str, payload: AIClarificationAnswerIn):
    import ai_reply_clarification_service as CLARIFY
    conn=get_conn()
    try:
        try:
            result=CLARIFY.answer(conn,question_id,payload.answers,actor=ACTOR)
            conn.commit()
            return {"ok":True,"status":result["state"],"id":result["id"],
                    "next_step":"AI 后台自动续写；仍需人工审批才能发信"}
        except ValueError as error:
            if "已标记过期" in str(error):
                conn.commit()
            else:
                conn.rollback()
            raise HTTPException(409,str(error)) from error
    finally:
        conn.close()


@router.post("/email-inbound/{inbound_id}/analyze")
def analyze_email_reply(inbound_id: str, payload: EmailAIAnalyzeIn, request:Request):
    """Analyze one uniquely matched real reply and optionally create an unapproved draft."""
    if not AIP.provider_enabled():
        raise HTTPException(423, "Provider 已暂停，请先恢复 Provider 调用")
    feedback = " ".join(str(payload.feedback or "").split()).strip()
    if feedback and len(feedback) < 3:
        raise HTTPException(400, "个人观点如填写，请至少输入 3 个字符")
    if len(feedback) > 4000:
        raise HTTPException(400, "个人观点过长，请控制在 4000 字符以内")
    conn=get_conn()
    try:
        actor=_email_review_actor(request)
        inbound=OLD_AI_SCOPE.authorized_inbound(conn,actor,inbound_id)
        prior=OLD_AI_SCOPE.require_no_active_reply(
            conn,inbound,actor,action="reanalyze" if feedback else "analyze")
        try:
            with EXECUTION_SOURCE.source(
                actor_user_id=actor,trigger="authenticated_manual_reply",
                inbound_id=inbound_id,
                mailbox_account_id=inbound["mailbox_account_id"]):
                result=EAIS.analyze_inbound(
                    conn,inbound_id,create_draft=bool(payload.create_draft),
                    feedback=feedback or None,actor=actor)
            OLD_AI_SCOPE.verify_new_drafts(conn,inbound,actor,prior,
                claimed_id=result.get("reply_outbox_id") or result.get("revised_draft_id"))
            conn.commit()
            return {"ok":True,"analysis":result}
        except AIP.ProviderQuotaError as exc:
            conn.rollback()
            raise HTTPException(423,"provider_quota_wait") from exc
        except EAIS.EmailAIServiceError as exc:
            # Provider retry accounting is intentionally preserved, but no
            # partial outbox write may survive a failed model/draft pipeline.
            # Preserve retry audit only when no new reply email was staged.
            after={r[0] for r in conn.execute(
                "SELECT id FROM email_outbox WHERE reply_to_inbound_id=?",
                (inbound_id,))}
            if after!=prior:
                conn.rollback()
            else:
                conn.commit()
            msg=str(exc)
            raise HTTPException(404 if "not found" in msg else
                                409 if msg.startswith("only ") else 503,msg) from exc
    except Exception:
        conn.rollback()
        raise
    finally:conn.close()


@router.post("/email-inbound/{inbound_id}/reanalyze")
def reanalyze_email_reply(inbound_id: str, payload: EmailAIReanalyzeIn,
                          request:Request):
    """Re-analyze with human feedback; revise an existing pre-dispatch approval draft when present."""
    if not AIP.provider_enabled():
        raise HTTPException(423, "Provider 已暂停，请先恢复 Provider 调用")
    feedback = " ".join(str(payload.feedback or "").split()).strip()
    if len(feedback) < 3:
        raise HTTPException(400, "请至少填写 3 个字符的个人观点/补充判断")
    if len(feedback) > 4000:
        raise HTTPException(400, "个人观点过长，请控制在 4000 字符以内")
    conn = get_conn()
    try:
        actor=_email_review_actor(request)
        inbound=OLD_AI_SCOPE.authorized_inbound(conn,actor,inbound_id)
        prior=OLD_AI_SCOPE.require_no_active_reply(
            conn,inbound,actor,action="reanalyze")
        try:
            with EXECUTION_SOURCE.source(
                actor_user_id=actor,trigger="authenticated_manual_reply",
                inbound_id=inbound_id,
                mailbox_account_id=inbound["mailbox_account_id"]):
                result=EAIS.reanalyze_inbound(
                    conn,inbound_id,feedback=feedback,actor=actor)
            OLD_AI_SCOPE.verify_new_drafts(conn,inbound,actor,prior,
                claimed_id=result.get("reply_outbox_id") or result.get("revised_draft_id"))
            conn.commit()
            return {"ok":True,"analysis":result}
        except AIP.ProviderQuotaError as exc:
            conn.rollback()
            raise HTTPException(423,"provider_quota_wait") from exc
        except EAIS.EmailAIServiceError as e:
            conn.rollback()
            msg = str(e)
            if "not found" in msg:
                raise HTTPException(404, msg) from e
            if "cannot reanalyze" in msg or "existing AI reply draft" in msg:
                raise HTTPException(409, msg) from e
            raise HTTPException(503, msg) from e
    finally:
        conn.close()


@router.post("/email-inbound/{inbound_id}/analysis-draft")
def create_email_draft_from_current_analysis(inbound_id: str,request:Request):
    """Create approval draft from the saved current analysis; never calls AI again."""
    conn = get_conn()
    try:
        actor=_email_review_actor(request)
        inbound=OLD_AI_SCOPE.authorized_inbound(conn,actor,inbound_id)
        prior=OLD_AI_SCOPE.require_no_active_reply(
            conn,inbound,actor,action="analysis-draft")
        try:
            result=EAIS.create_draft_from_current_analysis(
                conn,inbound_id,actor=actor)
            OLD_AI_SCOPE.verify_new_drafts(conn,inbound,actor,prior,
                claimed_id=result.get("reply_outbox_id"))
            conn.commit()
            return {"ok":True,"analysis":result}
        except EAIS.EmailAIServiceError as e:
            conn.rollback()
            msg = str(e)
            if "not found" in msg:
                raise HTTPException(404, msg) from e
            raise HTTPException(409, msg) from e
    finally:
        conn.close()


@router.post("/email-inbound/{inbound_id}/ignore-ai")
def ignore_email_reply_for_ai(inbound_id: str, payload: EmailAIIgnoreIn,
                              request:Request):
    """Hide a reply from the AI queue without deleting the message or timeline."""
    conn = get_conn()
    try:
        actor=_email_review_actor(request)
        inbound=OLD_AI_SCOPE.authorized_ignore_inbound(conn,actor,inbound_id)
        if inbound["ai_ignored_at"]:
            return {"ok":True,"changed":0,"inbound_id":inbound_id}
        OLD_AI_SCOPE.require_no_active_reply(conn,inbound,actor,action="ignore")
        row = conn.execute("SELECT * FROM email_inbound WHERE id=?", (inbound_id,)).fetchone()
        if not row:
            raise HTTPException(404, f"email_inbound {inbound_id} not found")
        before = dict(row)
        if before.get("ai_ignored_at"):
            return {"ok": True, "changed": 0, "inbound_id": inbound_id}
        now = now_str()
        reason = _clean_text(payload.reason) or "用户在 AI 回复分析页忽略"
        conn.execute(
            """UPDATE email_inbound
               SET ai_ignored_at=?,ai_ignored_reason=?,ai_ignored_by=?,updated_at=?
               WHERE id=?""",
            (now, reason, actor, now, inbound_id),
        )
        SV.log_change(
            conn, "email_inbound", inbound_id, "ai_ignored_at", None, now,
            reason=reason, actor=actor,
        )
        conn.commit()
        return {"ok": True, "changed": 1, "inbound_id": inbound_id, "ignored_at": now}
    finally:
        conn.close()


@router.post("/email-inbound/{inbound_id}/manual-review-draft")
def create_manual_ai_review_draft(inbound_id: str, payload: EmailAIManualDraftIn,
                                  request:Request):
    """Human-only override for soft-risk AI suggestions; creates approval draft only."""
    conn = get_conn()
    try:
        actor=_email_review_actor(request)
        inbound=OLD_AI_SCOPE.authorized_inbound(conn,actor,inbound_id)
        prior=OLD_AI_SCOPE.require_no_active_reply(
            conn,inbound,actor,action="manual-review-draft")
        try:
            result=EAIS.create_manual_review_draft(
                conn,inbound_id,actor=actor,reason=_clean_text(payload.reason),
                subject=_clean_text(payload.subject),body_text=payload.body_text)
            OLD_AI_SCOPE.verify_new_drafts(conn,inbound,actor,prior,
                claimed_id=result.get("reply_outbox_id"))
            conn.commit()
            return {"ok":True,"analysis":result}
        except EAIS.EmailAIServiceError as e:
            conn.rollback()
            msg = str(e)
            if "not found" in msg:
                raise HTTPException(404, msg) from e
            raise HTTPException(409, msg) from e
    finally:
        conn.close()


@router.post("/email-ai/analyze-pending")
def analyze_pending_email_replies(request:Request):
    """Manual batch: up to 5 evidenced replies for the current operator.

    Do not reuse the global sync_once worker here: that also runs unattended
    intake/IMAP research and is not a per-user authorization boundary.
    """
    actor=_email_review_actor(request)
    conn=get_conn()
    try:
        person=conn.execute("SELECT role,status FROM crm_users WHERE id=?",
                            (actor,)).fetchone()
        if not person or person["status"]!="active" or person["role"] not in (
                "admin","sales"):
            raise HTTPException(403,"登录角色不允许分析客户邮件")
        ids=[r[0] for r in conn.execute("""SELECT i.id FROM email_inbound i
            JOIN customers c ON c.id=i.customer_id
            LEFT JOIN email_reply_analysis a ON a.inbound_id=i.id
            WHERE c.owner_user_id=? AND i.kind='reply'
              AND i.match_status='applied' AND i.ai_ignored_at IS NULL
              AND i.body_truncated=0 AND c.excluded=0
              AND c.merged_into IS NULL
              AND (a.id IS NULL OR a.status='failed')
            ORDER BY COALESCE(i.received_at_bj,i.created_at) DESC,i.id DESC
            LIMIT 100""",(actor,))]
        verified=[]
        skipped=0
        for iid in ids:
            try:
                inbound=OLD_AI_SCOPE.authorized_inbound(conn,actor,iid)
                OLD_AI_SCOPE.require_no_active_reply(
                    conn,inbound,actor,action="analyze")
                verified.append(iid)
            except HTTPException:
                skipped+=1
            if len(verified)>=5:
                break
    finally:conn.close()
    checked=0;analyzed=0;review=0;drafts=0;failed=0;errors=[]
    # The existing background AI worker uses the same non-reentrant lock.
    # Prevent a manual batch from racing with a scheduled Provider cycle.
    with EAISYNC._lock:
        for iid in verified:
            checked+=1
            try:
                result=analyze_email_reply(
                    iid,EmailAIAnalyzeIn(create_draft=True),request)
                value=result.get("analysis") or {}
                analyzed+=1
                if value.get("status") in ("needs_review","needs_human"):
                    review+=1
                if value.get("created_draft") or value.get("reply_outbox_id"):
                    drafts+=1
            except HTTPException as exc:
                failed+=1
                errors.append({"inbound_id":iid,"status":exc.status_code})
    return {"ok":True,"checked":checked,"analyzed":analyzed,
            "needs_review":review,"drafts_created":drafts,
            "failed":failed,"skipped":skipped,"errors":errors,
            "scope":"current_owner_verified_inbound_only",
            "email_sent":False}


@router.get("/email-followups/status")
def email_followup_status():
    """Due follow-up tasks, generation history and provider state. No model call."""
    return EFUSYNC.status()


@router.post("/tasks/{task_id}/generate-followup")
def generate_task_followup(task_id: str, payload: EmailFollowupGenerateIn):
    """Generate one safe follow-up suggestion/draft for a due open email task."""
    conn = get_conn()
    try:
        try:
            result = EFU.generate_for_task(
                conn, task_id, create_draft=bool(payload.create_draft),
            )
            conn.commit()
            return {"ok": True, "generation": result}
        except EFU.EmailFollowupError as e:
            conn.commit()
            msg = str(e)
            if "not found" in msg:
                raise HTTPException(404, msg) from e
            raise HTTPException(503, msg) from e
    finally:
        conn.close()


@router.post("/email-followups/generate-due")
def generate_due_followups():
    """Generate suggestions for due tasks only; all drafts remain awaiting_approval."""
    result = EFUSYNC.generate_due()
    if not result.get("ok"):
        raise HTTPException(503, result.get("error") or "Follow-up generation failed")
    return result


@router.post("/email-outbox/{email_id}/cancel-schedule")
def cancel_scheduled_email(email_id: str, payload: EmailCancelScheduleIn):
    """Seal the cancelled broker ID; restore the exact content under a NEW ID.

    A cancelled Email MCP external_id is immutable. Clearing the original
    email_mcp_msgid and recycling the same CRM ID as awaiting_approval used to
    leave an unsendable draft and defeat the existing verified restore route.
    A confirmed remote cancellation is re-readable after a local crash.
    """
    conn = get_conn()
    try:
        row = _need(conn, "email_outbox", email_id)
        if (row.get("status") not in ("scheduled","cancelled")
                or not row.get("email_mcp_msgid")):
            raise HTTPException(409, "只有已创建 Email MCP 定时任务的 scheduled 邮件可以取消")
        try:
            durable=SALES_EMAIL_DISPATCH.job(conn,row,email_id)
            if durable.get("status")!="cancelled":
                if row["status"]!="scheduled" or durable.get("status") not in ("scheduled","pending"):
                    raise HTTPException(409,"邮件服务尚未证明排程可安全取消；保持原状态，禁止恢复")
                SALES_EMAIL_DISPATCH.health(conn,row)
                cancelled=SALES_EMAIL_DISPATCH.cancel(conn,row,row["email_mcp_msgid"])
                if str(cancelled.get("status") or "")!="cancelled":
                    raise HTTPException(502,"Email MCP 尚未确认取消；保留原排程，勿重复发送")
                # Cancellation acknowledgement alone is not proof that DATA
                # was never attempted. Re-read the durable job, fail closed.
                durable=SALES_EMAIL_DISPATCH.job(conn,row,email_id)
        except EMC.EmailMCPError as e:
            raise HTTPException(502,f"取消结果无法确认；CRM 保留原状态，禁止重复发送：{e}") from e
        staged={**row,"status":"cancelled"}
        if not ECJR.broker_proves_never_attempted(staged,durable) or durable.get("mode")!="scheduled":
            raise HTTPException(409,"Email MCP 未证明排程已取消且从未尝试 SMTP；禁止恢复草稿")
        try:
            conn.execute("BEGIN IMMEDIATE")
            current=_need(conn,"email_outbox",email_id)
            if (current["status"] not in ("scheduled","cancelled")
                    or current.get("email_mcp_msgid")!=row["email_mcp_msgid"]
                    or current.get("content_hash")!=row.get("content_hash")
                    or current.get("to_addr")!=row.get("to_addr")
                    or any(current.get(k) for k in ("sent_at","smtp_message_id","crm_event_id"))):
                raise HTTPException(409,"取消期间 CRM 邮件状态已变化，请刷新核对")
            now=now_str()
            if current["status"]=="scheduled":
                altered=conn.execute("""UPDATE email_outbox
                    SET status='cancelled',approval_status='revoked',
                        approved_content_hash=NULL,approved_at=NULL,
                        approved_by=NULL,approved_by_user_id=NULL,
                        needs_attention=0,updated_at=?
                    WHERE id=? AND status='scheduled'
                      AND email_mcp_msgid=? AND content_hash=?""",
                    (now,email_id,current["email_mcp_msgid"],current["content_hash"])).rowcount
                if altered!=1:raise HTTPException(409,"取消写入发生并发冲突")
                SV.log_change(conn,"email_outbox",email_id,"status",
                    "scheduled","cancelled",
                    reason="Email MCP 已证明取消且从未尝试 SMTP；旧 external_id 永久封存",
                    actor=ACTOR)
            old=_need(conn,"email_outbox",email_id)
            invalidated_followup={"closed":False}
            if row.get("task_id"):
                invalidated_followup=IRT.reconcile_conditional_no_reply_task_after_dispatch_cancelled(
                    conn,row["task_id"],actor=ACTOR)
            if invalidated_followup.get("closed"):
                result={"ok":True,"old_id":email_id,"new_id":None,
                        "status":"cancelled","sent":False,
                        "invalidated_followup":invalidated_followup}
            else:
                result=ECJR.restore_cancelled_schedule_for_review(
                    conn,old,durable,
                    reason=payload.reason or "取消排程并保留原稿重新人工审批")
                if row.get("task_id"):
                    conn.execute("""UPDATE tasks SET status='open',
                        processing_state='awaiting_email_approval',requires_approval=1,
                        kind='waiting',is_send=0,updated_at=?
                        WHERE id=? AND status='open'""",(now,row["task_id"]))
                result["invalidated_followup"]=invalidated_followup
                if not result.get("already_exists"):
                    SV.log_change(conn,"email_outbox",result["new_id"],"created",
                        None,"awaiting_approval",
                        reason="旧定时任务取消已核实，创建新编号的原文案待审稿，旧批准不继承",
                        actor=ACTOR)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        result["mcp_result"]={"status":"cancelled","external_id":email_id}
        result["item"]=_decode(_select_one(conn,result["new_id"] if result.get("new_id") else email_id))
        return result
    finally:
        conn.close()


@router.post("/email-outbox/{email_id}/revoke-approval")
def revoke_email_approval(email_id: str, payload: EmailApprovalRevokeIn):
    """人工撤销批准。清掉批准 hash，防止后续因内容碰巧相同而自动恢复批准。"""
    conn = get_conn()
    try:
        row = _need(conn, "email_outbox", email_id)
        if row.get("status") not in _PRE_SEND_STATUSES:
            raise HTTPException(409, "邮件已进入发送流程，不能在此撤销批准")
        if row.get("approval_status") != "approved":
            raise HTTPException(409, "当前邮件并未处于已批准状态")
        now = now_str()
        conn.execute(
            """UPDATE email_outbox SET
                   status='awaiting_approval', approval_status='awaiting_approval',
                   approved_content_hash=NULL, approved_at=NULL, approved_by=NULL,
                   updated_at=? WHERE id=?""",
            (now, email_id),
        )
        SV.log_change(
            conn, "email_outbox", email_id, "approval_status",
            "approved", "awaiting_approval",
            reason=payload.reason or "人工撤销邮件批准", actor=ACTOR,
        )
        conn.commit()
        return {"ok": True, "changed": 1, "item": _decode(_select_one(conn, email_id))}
    finally:
        conn.close()


@router.get("/email-outbox/deleted-review-archives")
def list_deleted_review_archives(
    email_id: Optional[str] = None,
    customer_id: Optional[str] = None,
    limit: int = 100,
):
    import email_draft_review_archive as REVIEW_ARCHIVE
    conn = get_conn()
    try:
        items = REVIEW_ARCHIVE.list_archives(
            conn, email_id=email_id, customer_id=customer_id, limit=limit
        )
        return {"ok": True, "count": len(items), "items": items}
    finally:
        conn.close()


@router.delete("/email-outbox/{email_id}")
def delete_email_draft(email_id: str):
    conn = get_conn()
    try:
        import database_access as DB_ACCESS
        import email_draft_review_archive as REVIEW_ARCHIVE
        import lanjing_deleted_first_touch_recovery as RECOVERY
        conn.execute("BEGIN IMMEDIATE")
        is_pg = DB_ACCESS.db_dialect(conn) == "postgresql"
        lock_sql = (
            "SELECT * FROM email_outbox WHERE id=? FOR UPDATE"
            if is_pg else "SELECT * FROM email_outbox WHERE id=?"
        )
        locked = conn.execute(lock_sql, (email_id,)).fetchone()
        if not locked:
            conn.rollback()
            raise HTTPException(404, f"email_outbox {email_id} 不存在")
        row = dict(locked)
        if (
            row.get("status") not in _PRE_SEND_STATUSES
            or row.get("approved_at") is not None
            or row.get("sent_at") is not None
            or row.get("crm_event_id") is not None
            or row.get("email_mcp_msgid") is not None
        ):
            conn.rollback()
            raise HTTPException(409, "邮件已进入审批或发送流程，不能直接删除")
        archive_summary = REVIEW_ARCHIVE.archive_and_detach_before_delete(
            conn,
            email_id=email_id,
            customer_id=row.get("customer_id"),
            actor=ACTOR,
            reason="删除邮件草稿",
        )
        del_cur = conn.execute(
            """DELETE FROM email_outbox
               WHERE id=?
                 AND status IN ('draft','awaiting_approval')
                 AND approved_at IS NULL
                 AND sent_at IS NULL
                 AND crm_event_id IS NULL
                 AND email_mcp_msgid IS NULL""",
            (email_id,),
        )
        if int(getattr(del_cur, "rowcount", 0) or 0) != 1:
            conn.rollback()
            raise HTTPException(409, "邮件状态已并发变更，删除已中止")
        recovery = RECOVERY.on_deleted(conn, row)
        SV.log_change(
            conn, "email_outbox", email_id, "deleted",
            row.get("subject") or row.get("to_addr") or "draft",
            json.dumps(archive_summary, ensure_ascii=False) if archive_summary.get("archived_rows") else None,
            reason="删除邮件草稿（关联审核记录已不可变归档）" if archive_summary.get("archived_rows") else "删除邮件草稿",
            actor=ACTOR,
        )
        conn.commit()
        return {
            "ok": True,
            "deleted": email_id,
            "review_archive": archive_summary,
            "first_touch_recovery": recovery,
        }
    except HTTPException:
        raise
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()
