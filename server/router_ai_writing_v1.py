"""Signed, owner-scoped, versioned cross-system AI Writing API.

GET context/status is read-only. POST review is an integrity PREVIEW only.
POST compose invokes one AI Provider without CRM outbox/save/approval/send
and remains disabled by default. No client-supplied verified evidence:
all business claims come from server-side scoped CRM facts.
"""
from __future__ import annotations
import os
import sqlite3
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
from fastapi import APIRouter, Request, HTTPException
from pydantic import BaseModel, Field

import company_runtime_scope as COMPANY_SCOPE
import ai_writing_rollout as FLAGS
import ai_commercial_contracts as CONTRACT
import ai_commercial_context_service as CONTEXT
import ai_sales_draft_service as WRITER
import ai_draft_integrity_service as REVIEW
import ai_writing_ab_preview as AB

router=APIRouter(prefix="/api/employee-workspace/ai-writing/v1",
                 tags=["ai-writing-v1"])

def _actor(request):
    owner=getattr(request.state,"crm_user_id",None)
    if not owner:
        raise HTTPException(401,"signed CRM employee assertion required")
    return str(owner)

def _connection():
    if COMPANY_SCOPE.active_company()!="LANJING":
        raise HTTPException(423,"only LANJING customer workspace is supported")
    import database_access as DB_ACCESS
    path=COMPANY_SCOPE.selected_db().resolve()
    return DB_ACCESS.open_readonly(path,timeout=8,rows=True)

def _context(request,customer_id,*,stage="first_touch",
             contact_id=None,channel="email",as_of=None):
    owner=_actor(request)
    if stage not in CONTRACT.VALID_STAGES or channel!="email":
        raise HTTPException(422,"unsupported stage/channel")
    if not customer_id or len(customer_id)>90:
        raise HTTPException(422,"invalid customer ID")
    try:
        conn=_connection()
        try:
            return CONTEXT.build(conn,customer_id,owner_user_id=owner,
                contact_id=contact_id,stage=stage,channel=channel,
                as_of=as_of or datetime.now(
                    ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds"))
        finally:conn.close()
    except PermissionError:
        raise HTTPException(403,"customer owned by another employee")
    except ValueError as e:
        raise HTTPException(404,"customer/contact not available") from e

def _enabled(feature):
    name=("AI_WRITING_EXTERNAL_AUTHORING_ENABLED" if feature=="compose"
          else "AI_WRITING_EXTERNAL_REVIEW_ENABLED")
    if os.environ.get(name)!="1":
        raise HTTPException(423,"this separate cross-system feature is disabled")

class ComposeIn(BaseModel):
    contact_id:str|None=Field(default=None,max_length=90)
    stage:str=Field(default="first_touch",max_length=30)
    guidance:str=Field(default="",max_length=2000)

class ReviewIn(BaseModel):
    contact_id:str|None=Field(default=None,max_length=90)
    stage:str=Field(default="first_touch",max_length=30)
    as_of:str=Field(min_length=10,max_length=45)
    draft:dict

class ABPreviewIn(BaseModel):
    source_email_id:str=Field(min_length=3,max_length=90)
    contact_id:str|None=Field(default=None,max_length=90)

@router.get("/status")
def ai_writing_status(request:Request):
    _actor(request)
    return {"ok":True,"api_version":"v1",
      "context_schema":CONTRACT.CONTEXT_VERSION,
      "draft_schema":CONTRACT.DRAFT_VERSION,
      "review_schema":CONTRACT.REVIEW_VERSION,
      "rollout":FLAGS.public_status(),
      "external_compose_enabled":os.environ.get(
          "AI_WRITING_EXTERNAL_AUTHORING_ENABLED")=="1",
      "ab_preview_enabled":os.environ.get("AI_WRITING_AB_PREVIEW_ENABLED")=="1",
      "ab_preview_requires_owner_customer_canary":True,
      "external_review_enabled":os.environ.get(
          "AI_WRITING_EXTERNAL_REVIEW_ENABLED")=="1",
      "external_compose_stages":["first_touch"],
      "send_authority":False,"approval_authority":False}

@router.get("/customers/{customer_id}/context")
def ai_writing_context(customer_id:str,request:Request,
                       contact_id:str|None=None,stage:str="first_touch"):
    c=_context(request,customer_id,contact_id=contact_id,stage=stage)
    return {"ok":True,"context":c.to_dict(),
            "send_authority":False}

@router.post("/customers/{customer_id}/review")
def ai_writing_review(customer_id:str,payload:ReviewIn,request:Request):
    _enabled("review")
    c=_context(request,customer_id,contact_id=payload.contact_id,
               stage=payload.stage,as_of=payload.as_of)
    try:
        result=REVIEW.review(c,payload.draft)
    except (REVIEW.ReviewError,ValueError,TypeError,KeyError) as e:
        raise HTTPException(409,"stale/invalid draft or evidence contract") from e
    return {"ok":True,"review":result.to_dict(),
            "approved":False,"sent":False}

@router.post("/customers/{customer_id}/compose")
def ai_writing_compose(customer_id:str,payload:ComposeIn,request:Request):
    _enabled("compose")
    # Do not expose raw RFQ/reply generation through a generic external
    # API: those routes need the original mailbox, quote, thread and
    # attachment authority handled by their existing CRM workflows.
    if payload.stage!="first_touch":
        raise HTTPException(422,"external composition supports first_touch only; "
                           "use the authenticated CRM reply/followup workflow")
    c=_context(request,customer_id,contact_id=payload.contact_id,
               stage=payload.stage)
    # A global external API enable flag is not permission to author for
    # every customer. V3 preview also needs an owner-scoped canary (or an
    # explicitly deployed V3 lane); the legacy route remains default closed.
    if FLAGS.mode("first_touch",owner_user_id=c.owner_user_id,
                  customer_id=c.customer_id) not in ("canary","v3"):
        raise HTTPException(423,"customer is not enabled for V3 AI writing")
    # Provider must be enabled and callable. Never switch to fake output or
    # secretly create an approved/scheduled email as a fallback.
    import email_ai_provider as AIP
    status=AIP.provider_status()
    if not status.get("callable") or status.get("mode") in (
            "fake","disabled","off","none"):
        raise HTTPException(423,"AI provider is not ready")
    try:
        draft=WRITER.write(c,provider=_authorized_first_touch_provider(c),
                           guidance=payload.guidance)
        review=REVIEW.review(c,draft)
    except AIP.ProviderQuotaError as e:
        raise HTTPException(423,"provider_quota_wait") from e
    except (WRITER.WriterError,REVIEW.ReviewError,ValueError) as e:
        raise HTTPException(422,"AI draft could not pass content validation") from e
    return {"ok":True,"draft":draft.to_dict(),
            "review":review.to_dict(),
            "approved":False,"scheduled":False,"sent":False}


def _authorized_first_touch_provider(c):
    """One trusted Provider adapter shared by compose and budgeted A/B."""
    import luoke_business_context as LBC
    import ai_writing_input_projection as MODEL_INPUT
    import email_ai_provider as AIP
    conn=_connection()
    try:
        import sales_recipient_policy as SALES_ROUTE
        if SALES_ROUTE.sales_address(conn,c.customer_id,c.recipient.get("email"),c.recipient):
            SALES_ROUTE.log_pre_provider(conn,lane="first_touch_api",customer_id=c.customer_id,contact_id=c.contact_id)
            raise HTTPException(409,SALES_ROUTE.MESSAGE+"；未调用 AI")
        business=LBC.provider_context(conn,technical=False)
    finally:conn.close()
    def provider(request_body):
        legacy={
            "luoke_business_context":business,
            "prospect":{"company_name":c.company.get("name"),
                        "country":c.company.get("country"),
                        "domain":c.company.get("domain")},
            "strategy":{"gateway_mode":not bool(
                            (c.recipient.get("identity_and_greeting") or {}).get("direct_to_person")
                            or c.recipient.get("name")),
                        "first_contact_mode":"fresh_supplier_first_touch"},
            "company_id":"LANJING"}
        full=MODEL_INPUT.merge_legacy(request_body,legacy,lane="first_touch")
        full["human_approval_required"]=True
        return AIP.generate_initial_outreach(full)
    return provider


@router.post("/customers/{customer_id}/ab-preview")
def ai_writing_ab_preview(customer_id:str,payload:ABPreviewIn,request:Request):
    """V3 paid preview against existing unsent A; no outbox mutation."""
    if os.environ.get("AI_WRITING_AB_PREVIEW_ENABLED")!="1":
        raise HTTPException(423,"A/B preview disabled")
    c=_context(request,customer_id,contact_id=payload.contact_id,
               stage="first_touch")
    if FLAGS.mode("first_touch",owner_user_id=c.owner_user_id,
                  customer_id=c.customer_id)!="canary":
        raise HTTPException(423,"exact owner/customer canary required")
    conn=_connection()
    try:
        row=conn.execute("SELECT * FROM email_outbox WHERE id=? AND customer_id=?",
                         (payload.source_email_id,c.customer_id)).fetchone()
        original=dict(row) if row else None
    finally:conn.close()
    if not original or original.get("status")!="awaiting_approval" or (
            original.get("approval_status")!="awaiting_approval") or (
            original.get("sent_at") is not None) or (
            original.get("scheduled_at") is not None) or (
            original.get("contact_id")!=c.contact_id) or (
            str(original.get("to_addr") or "").strip().lower() !=
            str(c.recipient.get("email") or "").strip().lower()):
        raise HTTPException(409,"source draft is no longer a safe A baseline")
    import email_ai_provider as AIP
    status=AIP.provider_status()
    if not status.get("callable") or status.get("mode") in (
            "disabled","off","none","fake"):
        raise HTTPException(423,"real AI Provider unavailable")
    try:
        return AB.run(c,owner_user_id=c.owner_user_id,
            baseline_subject=original.get("subject"),
            baseline_body=original.get("body_text"),
            source_email_id=original["id"],
            provider=_authorized_first_touch_provider(c),
            storage_dir=Path(os.environ.get("AI_WRITING_AB_AUDIT_DIR")
               or (Path(__file__).resolve().parent/"data/ai_writing_ab_previews")))
    except AB.PreviewDenied as e:
        raise HTTPException(429,str(e)) from e
