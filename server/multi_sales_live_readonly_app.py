"""M6-18: independently signed Iris read-only access to LIVE Lanjing data.

The employee's authenticated account belongs to a separate local identity
registry. The business data is read DIRECTLY from the live CRM SQLite in
mode=ro/query_only=ON. This service never imports the main app, worker,
scheduler, SMTP/IMAP or WhatsApp and provides no mutation paths.
"""
from __future__ import annotations
from contextlib import closing
from pathlib import Path
import json
import os
import re
import sqlite3
import sqlite_connection_policy as SQLITE

from fastapi import FastAPI,HTTPException,Request
from pydantic import BaseModel,Field
from typing import Literal,Optional
from fastapi.responses import FileResponse,HTMLResponse,JSONResponse,RedirectResponse

import sales_auth_context as AUTH
import multi_sales_company_shared_read as OWN
import multi_sales_original_customer_page as ORIGINAL_PAGE
import multi_sales_original_tools_read as ORIGINAL_TOOLS
import customer_intake as INTAKE
import multi_sales_formal_business as BUSINESS
import owner_card_application_evidence as OWNER_CARD
import multi_sales_formal_channels as CHANNELS
import multi_sales_employee_operations as OPERATIONS
import multi_sales_employee_ai_readiness_m690 as EMPLOYEE_AI_READINESS
import multi_sales_employee_onboarding_m698 as EMPLOYEE_ONBOARDING
import multi_sales_original_api_compat as ORIGINAL_API
import multi_sales_original_views_m631 as ORIGINAL_VIEWS
import multi_sales_original_edits_m632 as ORIGINAL_EDITS
import multi_sales_original_reply_review_m702 as PERSONAL_REPLY
import multi_sales_original_opportunities_m703 as PERSONAL_OPPORTUNITY
import customer_profile_shared_service as PROFILE_SHARED
import customer_manual_event_m704 as MANUAL_EVENTS
import communication_record_maintenance as COMM_MAINTENANCE
import multi_sales_original_draft_m632 as ORIGINAL_DRAFT
import multi_sales_4193_legacy_draft_rebind as RETIRED_REBIND
import multi_sales_employee_content_review_m691 as EMPLOYEE_CONTENT_REVIEW
import multi_sales_draft_create_m688 as PERSONAL_CREATE
import multi_sales_original_approval_m634 as APPROVAL_CHECK
import multi_sales_original_navigation_m635 as ORIGINAL_NAV
import multi_sales_original_shell_m636 as ORIGINAL_SHELL
import agent_execution_audit as AGENT_AUDIT
import multi_sales_original_tools_m636 as ORIGINAL_TOOL_API
import email_followup_service as FOLLOWUP_SERVICE
import email_followup_sync as FOLLOWUP_SYNC
import multi_sales_original_restricted_m637 as ORIGINAL_RESTRICTED
import multi_sales_original_detail_m638 as ORIGINAL_DETAIL
import multi_sales_signature_settings as PERSONAL_SIGNATURE
import multi_sales_personal_mail_readiness_m642 as PERSONAL_MAIL_READINESS
import multi_sales_personal_dispatch_m643 as PERSONAL_DISPATCH
import multi_sales_mailbox as MAIL
import multi_sales_personal_job_client_m646 as PERSONAL_JOB_CLIENT
import multi_sales_personal_attachments_m633 as PERSONAL_FILES
import multi_sales_inbound_review as PERSONAL_INBOUND_REVIEW
import multi_sales_step4_business as STEP4_BUSINESS
import multi_sales_website_today_m718 as WEBSITE_TODAY
import multi_sales_shared_prospect_pipeline_m720 as SHARED_PIPELINE
import email_address_basic_check as BASIC_EMAIL_CHECK
import router_email_engagement as ENGAGEMENT_API
from router_email_address_tools import EmailAddressBasicCheckIn
from multi_sales_pilot_provision import IRIS_EMAIL,IRIS_USER_ID,DEFAULT_PATH

ROOT=Path(__file__).resolve().parent.parent
LIVE_DB=(ROOT/"server/data/lanjing_crm.db").resolve()
WEB=ROOT/"web"
MODULES=frozenset({"customers","contacts","tasks","quotes","events","outbox"})

# These POST endpoints take an input value but are provably read-only.
# Explicit registration (rather than a '/api/tools/*' wildcard) prevents
# accidentally granting future tool mutations to employee read-only sessions.
SAFE_READONLY_TOOL_POSTS=frozenset({
    "/api/tools/email-address-check",
})


class EmployeeClarificationAnswerIn(BaseModel):
    answers: list[dict]


class ScopedInboundReviewDecision(BaseModel):
    stream:Literal["replies","bounces"]
    folder:str=Field(min_length=1,max_length=255)
    uidvalidity:str=Field(min_length=1,max_length=128)
    uid:int=Field(gt=0)
    action:Literal["ignore","transfer","link_existing"]
    reason:str=Field(min_length=1,max_length=500)
    target_user_id:Optional[str]=None
    customer_id:Optional[str]=None


class EmployeeFollowupGenerateIn(BaseModel):
    create_draft:bool=True


class VerifiedHandoffRearmIn(BaseModel):
    expected_content_hash:str=Field(min_length=64,max_length=64)
    confirmed_by_owner:bool=False


class ScopedCommercialReviewIn(BaseModel):
    decision:str=Field(min_length=1,max_length=64)
    review_hash:str=Field(min_length=8,max_length=128)
    note:str=Field(min_length=12,max_length=800)


def create_app(*,identity_db=None,company_db=None,auth_secret:str,
               test_only:bool=False,native_employee:bool=False,
               website_monitor_runtime=None):
    authorized=test_only and os.environ.get("CRM_TEST_MODE")=="1"
    formal_readonly=(not authorized and
        (os.environ.get("CRM_EMPLOYEE_UNIFIED_READONLY_ENABLED")=="1"
         or native_employee))
    if native_employee and (authorized or
           os.environ.get("CRM_NATIVE_EMPLOYEE_ROUTING")!="1" or
           os.environ.get("CRM_ACTIVE_COMPANY")!="LANJING"):
        raise RuntimeError("Native scoped employee integration is not authorized")
    if not authorized and not formal_readonly and os.environ.get("CRM_IRIS_LIVE_READONLY_ENABLED")!="1":
        raise RuntimeError("Employee read-only mode remains disabled")
    identity=Path(identity_db or DEFAULT_PATH).expanduser().resolve(strict=True)
    business=Path(company_db or LIVE_DB).expanduser().resolve(strict=True)
    if not authorized and formal_readonly:
        if identity!=LIVE_DB or business!=LIVE_DB:
            raise RuntimeError("Unified mode requires one exact formal CRM identity and business registry")
    elif not authorized and (identity!=DEFAULT_PATH.resolve() or business!=LIVE_DB):
        raise RuntimeError("Unrecognized pilot or business SQLite path")
    if not identity.is_file() or not business.is_file():
        raise RuntimeError("Employee account registry or business database unavailable")
    same_registry=os.path.samefile(identity,business)
    formal_writes=((formal_readonly or authorized) and same_registry and
        os.environ.get("CRM_EMPLOYEE_SCOPED_WRITES_ENABLED")=="1")
    if same_registry and not (authorized or formal_readonly):
        raise RuntimeError("Unified registry is not explicitly authorized")
    if len(auth_secret or "")<32:
        raise RuntimeError("Independent signature key missing or too short")
    app=FastAPI(title="Lanjing Employee CRM",docs_url=None,
                redoc_url=None,openapi_url=None)
    # The 4193 signed employee app is the production route for Alex/Iris.
    # These handlers still enforce explicit owner and customer bindings.
    app.include_router(ENGAGEMENT_API.router)

    def open_business():
        return SQLITE.read_only(business,timeout=7,rows=True)

    def current(request):
        return request.state.verified_person

    def scoped_write(method,path):
        if not formal_writes or method not in ("POST","PATCH","PUT","DELETE"):return False
        if method=="POST" and path=="/api/employee-workspace/engagement/v1/switches":
            return True
        if method=="POST" and re.fullmatch(
                r"/api/employee-workspace/engagement/v1/customers/[^/]+/switch",path):
            return True
        if method=="POST" and re.fullmatch(
                r"/api/employee-workspace/engagement/v1/contacts/[^/]+/permission",path):
            return True
        if method=="POST" and re.fullmatch(
                r"/api/employee-workspace/engagement/v1/emails/[^/]+/(prepare|revoke)",path):
            return True
        if method=="POST" and re.fullmatch(
                r"/api/prospects/[^/]+/add-to-customer-pool",path):return True
        if method=="POST" and re.fullmatch(
                r"/api/daily-acquisition/commercial-review/[^/]+",path):return True
        if method=="POST" and path=="/api/email-ai/analyze-pending":return True
        if method=="POST" and re.fullmatch(r"/api/ai-reply/clarifications/[^/]+/answer",path):return True
        if method=="POST" and re.fullmatch(
            r"/api/email-inbound/[^/]+/(ignore-ai|reanalyze|analysis-draft|manual-review-draft)",path):return True
        if method=="POST" and path=="/api/email-followups/generate-due":return True
        if method=="POST" and re.fullmatch(
                r"/api/tasks/[^/]+/generate-followup",path):return True
        if method=="PUT" and re.fullmatch(
            r"/api/email-accounts/[^/]+/signature",path):return True
        if method=="POST" and re.fullmatch(
            r"/api/email-accounts/[^/]+/inbound-review/decide",path):return True
        if method=="POST" and path=="/api/intake/quick":return True
        # Shared employee capability: every active sales/admin employee may
        # issue/revoke their own Agent tokens and submit through the same API.
        # The global formal_writes gate, signed identity, owner binding and
        # token validation remain mandatory; no per-employee feature switches.
        if method=="POST" and path=="/api/intake/tokens":return True
        if method=="POST" and re.fullmatch(
                r"/api/intake/tokens/[^/]+/revoke",path):return True
        if method=="POST" and path=="/api/v1/integrations/customers":return True
        if method=="POST" and re.fullmatch(
                r"/api/v1/integrations/customers/CUS-[0-9]+/(research|contacts)",path):return True
        if method=="POST" and path=="/api/notifications/read-all":return True
        if method=="POST" and re.fullmatch(
            r"/api/notifications/[^/]+/read",path):return True
        if method=="POST" and re.fullmatch(
            r"/api/reply-review/tasks/[^/]+/(no-reply-needed|next-task)",path):
            return True
        if method=="POST" and re.fullmatch(
            r"/api/email-inbound/[^/]+/analyze",path):return True
        if method=="PATCH" and re.fullmatch(
            r"/api/reply-review/tasks/[^/]+/opportunity",path):return True
        if method=="POST" and re.fullmatch(
            r"/api/customers/[^/]+/(contacts|quotes)",path):return True
        if method=="POST" and re.fullmatch(
            r"/api/customers/[^/]+/research-buyers",path):return True
        if method=="POST" and re.fullmatch(
            r"/api/customers/[^/]+/events",path):return True
        if method=="POST" and re.fullmatch(
            r"/api/customers/[^/]+/events/bulk",path):return True
        if method=="PATCH" and re.fullmatch(
            r"/api/events/[^/]+",path):return True
        if method=="PATCH" and re.fullmatch(
            r"/api/events/[^/]+/maintenance",path):return True
        if method=="PATCH" and re.fullmatch(
            r"/api/events/[^/]+/attachments",path):return True
        if method=="DELETE" and re.fullmatch(
            r"/api/events/[^/]+",path):return True
        if method=="POST" and re.fullmatch(
            r"/api/v3/customers/[^/]+/opportunities",path):return True
        if method=="PATCH" and re.fullmatch(
            r"/api/v3/opportunities/[^/]+",path):return True
        if method=="POST" and re.fullmatch(
            r"/api/v3/samples/[^/]+/(shipment|delivery|feedback-complete)",path):
            return True
        if method=="PUT" and re.fullmatch(
            r"/api/customers/[^/]+/profile",path):return True
        if method=="POST" and re.fullmatch(
            r"/api/customers/[^/]+/email-outbox",path):return True
        if method=="PATCH" and re.fullmatch(
            r"/api/customers/[^/]+/fields",path):return True
        if method=="PATCH" and re.fullmatch(
            r"/api/(contacts|quotes|tasks)/[^/]+",path):return True
        if method=="PATCH" and re.fullmatch(
            r"/api/email-outbox/[^/]+",path):return True
        # Only owner-scoped soft deletion of eligible never-dispatched drafts.
        # The handler rechecks mailbox identity and immutable transport state.
        if method=="DELETE" and re.fullmatch(
            r"/api/email-outbox/[^/]+",path):return True
        if method=="POST" and re.fullmatch(
            r"/api/email-outbox/[^/]+/(approve|approve-and-schedule|revoke-approval)",path):return True
        if method=="POST" and re.fullmatch(
            r"/api/email-outbox/[^/]+/(hold-review|resume-review|pause-info-and-research|parallel-info-research)",path):return True
        # Explicit user-initiated creation of a NEW, unapproved replacement
        # draft. The endpoint independently checks owner, terminal status,
        # SMTP evidence and a fresh schedule; no old job is replayed.
        if method=="POST" and re.fullmatch(
            r"/api/email-outbox/[^/]+/create-replacement-draft",path):return True
        if method=="POST" and re.fullmatch(
            r"/api/email-outbox/[^/]+/refresh-local-send-time",path):return True
        if method=="POST" and re.fullmatch(
            r"/api/email-outbox/[^/]+/ai-rewrite",path):return True
        if method=="POST" and re.fullmatch(
            r"/api/email-outbox/[^/]+/content-review",path):return True
        if (method=="POST" and
                os.environ.get("CRM_PERSONAL_HANDOFF_PREPARE_ENABLED")=="1" and
                re.fullmatch(r"/api/email-outbox/[^/]+/prepare-personal-handoff",path)):
            return True
        if (method=="POST" and
                os.environ.get("CRM_PERSONAL_ENQUEUE_RELEASE_ENABLED")=="1" and
                re.fullmatch(r"/api/email-outbox/[^/]+/(dispatch-personal-handoff|reconcile-personal-handoff|rearm-personal-handoff)",path)):
            return True
        if (method=="POST" and
                os.environ.get("CRM_PERSONAL_DELIVERY_WRITER_RELEASE_ENABLED")=="1" and
                re.fullmatch(r"/api/email-outbox/[^/]+/(reconcile-personal-delivery|cancel-personal-delivery)",path)):
            return True
        if (method=="POST" and
                os.environ.get("CRM_PERSONAL_IMMEDIATE_RELEASE_ENABLED")=="1" and
                re.fullmatch(r"/api/email-outbox/[^/]+/send-personal-immediate",path)):
            return True
        if (method=="POST" and
                os.environ.get("CRM_PERSONAL_DELIVERY_WRITER_RELEASE_ENABLED")=="1" and
                re.fullmatch(r"/api/email-outbox/[^/]+/reconcile-personal-immediate",path)):
            return True
        if method=="POST" and path=="/api/email-attachments/upload":return True
        if method=="POST" and path in {
            "/api/employee-workspace/channels/email/prepare",
            "/api/employee-workspace/channels/email/signature",
            "/api/employee-workspace/channels/email/connect",
            "/api/employee-workspace/channels/email/disconnect",
            "/api/employee-workspace/channels/email/reconnect-request",
            "/api/employee-workspace/channels/whatsapp/stage"}:return True
        if method=="PATCH" and re.fullmatch(
            r"/api/employee-workspace/customers/[^/]+",path):return True
        if method=="POST" and re.fullmatch(
            r"/api/employee-workspace/customers/[^/]+/(contacts|quotes|tasks)",path):return True
        if method=="POST" and re.fullmatch(
            r"/api/employee-workspace/tasks/[^/]+/complete",path):return True
        if method=="PATCH" and re.fullmatch(
            r"/api/employee-workspace/tasks/[^/]+/reschedule",path):return True
        return False

    @app.middleware("http")
    async def guard(request:Request,call_next):
        safe_tool=(request.method=="POST" and
                   (request.url.path in SAFE_READONLY_TOOL_POSTS or
                    re.fullmatch(r"/api/email-accounts/[^/]+/signature/preview",
                                 request.url.path)))
        if (request.method not in ("GET","HEAD") and not safe_tool
                and not scoped_write(request.method,request.url.path)):
            return JSONResponse({"detail":"Live employee pilot is strictly read-only"},status_code=405)
        if request.url.path=="/health":
            result=JSONResponse({"ok":True,"read_only":not formal_writes,
                "business_write":formal_writes,"email_send":False,"whatsapp_send":False})
        else:
            try:
                person=AUTH.get_verified_user(
                    request.method,AUTH.target_from_request(request),
                    await request.body(),request.headers,str(identity),secret=auth_secret)
                if not authorized:
                    if formal_readonly:
                        # Outer NativeEmployeeGate verified HMAC and queried
                        # the formal DB owner binding before setting this
                        # private ASGI state. The handler itself rechecks
                        # employee+mailbox ownership for every operation.
                        admin_personal=(getattr(
                            request.state,"crm_native_admin_personal_mail",False)
                            is True and person.get("id")=="usr_alex"
                            and person.get("username")=="alexli"
                            and person.get("role")=="admin"
                            and person.get("status")=="active")
                        if not (AUTH.scoped_sales_login(str(identity),person)
                                or admin_personal):
                            raise AUTH.IdentityAssertionError("Employee company identity not bound")
                    elif person["id"]!=IRIS_USER_ID or person["username"]!=IRIS_EMAIL or person["role"]!="sales":
                        raise AUTH.IdentityAssertionError("This pilot authorizes Iris only")
            except (AUTH.IdentityAssertionError,OSError,ValueError,sqlite3.Error):
                result=JSONResponse({"detail":"Signed employee session required"},status_code=401)
            else:
                # Do not misreport downstream business/SQLite failures as 401.
                # The endpoint applies the same customer/mailbox/approval
                # checks independently of the logged-in employee.
                request.state.verified_person=person
                result=await call_next(request)
        result.headers["Cache-Control"]="no-store,max-age=0"
        result.headers["X-Content-Type-Options"]="nosniff"
        result.headers["X-Frame-Options"]="DENY"
        result.headers["Referrer-Policy"]="no-referrer"
        # One shared CRM UI for all roles. A bespoke employee page CSP
        # previously inherited into sandboxed srcdoc email previews, blocking
        # the same HTML signature CSS and logo that Alex's UI displays. Do
        # NOT vary display/preview policies by user, username, or mailbox.
        # The gateway already enforces DENY framing, and the preview iframe
        # has its own script-disabled sandbox and narrow, independent CSP.
        # Keep stricter resource policies on API and non-UI responses.
        if (request.method in ("GET","HEAD") and
                request.url.path in ("/","/employee-workspace",
                                     "/original-crm-preview")):
            # Match Alex's normal CRM entry-point: no restrictive inherited
            # content policy on the host HTML. This is NOT a user exemption.
            if "Content-Security-Policy" in result.headers:
                del result.headers["Content-Security-Policy"]
        else:
            result.headers["Content-Security-Policy"]=(
                "default-src 'none'; script-src 'self'; style-src 'self'; "
                "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'")
        return result

    @app.get("/health")
    def health():
        return {"ok":True,"read_only":not formal_writes,
                "business_write":formal_writes,"email_send":False,"whatsapp_send":False}

    @app.post('/api/email-outbox/{email_id}/create-replacement-draft')
    def create_scoped_replacement_draft(email_id:str, payload:dict, request:Request):
        """Alex-owned 4193 replacement, still subject to legacy policy gates.

        The native gateway routes personal mailbox requests here rather than
        to the legacy router; explicitly bridge this one narrow draft action.
        No SMTP or queue dispatch is performed.
        """
        person=current(request)
        if not formal_writes or not (person.get('id')=='usr_alex' and
                person.get('username')=='alexli' and person.get('role')=='admin'
                and getattr(request.state,'crm_native_admin_personal_mail',False)):
            raise HTTPException(403,'只有已验证的 Alex 个人邮箱负责人可重建草稿')
        import router_email as EMAIL
        request.state.crm_user_id=person['id']
        try:
            parsed=EMAIL.DeliveryReplacementIn.model_validate(payload)
        except Exception:
            raise HTTPException(422,'重建草稿参数无效')
        return EMAIL.create_delivery_replacement_draft(email_id,parsed,request)

    @app.post("/api/email-outbox/{email_id}/hold-review")
    def scoped_hold_review(email_id:str,request:Request):
        if not formal_writes: raise HTTPException(405,"员工写入能力尚未启用")
        return ORIGINAL_DRAFT.change_review_hold(
            business,current(request)["id"],email_id,held=True)

    @app.post("/api/email-outbox/{email_id}/resume-review")
    def scoped_resume_review(email_id:str,request:Request):
        if not formal_writes: raise HTTPException(405,"员工写入能力尚未启用")
        return ORIGINAL_DRAFT.change_review_hold(
            business,current(request)["id"],email_id,held=False)

    @app.post("/api/email-outbox/{email_id}/pause-info-and-research")
    def scoped_pause_info_and_research(email_id:str,request:Request):
        if not formal_writes: raise HTTPException(405,"员工写入能力尚未启用")
        import lanjing_manual_info_followup as MANUAL_RESEARCH
        return BUSINESS._tx(business,lambda conn: MANUAL_RESEARCH.request(
            conn,current(request)["id"],email_id))

    @app.post("/api/email-outbox/{email_id}/parallel-info-research")
    def scoped_parallel_info_research(email_id:str,request:Request,
                                      max_contacts:int=3):
        if not formal_writes: raise HTTPException(405,"员工写入能力尚未启用")
        import lanjing_manual_info_followup as MANUAL_RESEARCH
        return BUSINESS._tx(business,lambda conn: MANUAL_RESEARCH.request_parallel(
            conn,current(request)["id"],email_id,max_contacts=max_contacts))

    @app.get("/")
    def root(request:Request):
        """M6-37: the original Alex CRM frontend is now Iris's default.

        The existing original /api routes remain independently scoped by the
        authenticated Iris session; legacy employee-workspace is a fallback.
        No broad Alex worker, SMTP or admin APIs are proxied through here.
        """
        current(request)
        return HTMLResponse((WEB/"index.html").read_text("utf-8"),
                            headers={"Cache-Control":"no-store"})

    @app.get("/employee-workspace")
    def index(request:Request):
        return HTMLResponse(ORIGINAL_PAGE.page(current(request),editable=formal_writes))

    @app.get("/original-crm-preview")
    def canonical_original_preview(request:Request):
        """Preserve the previous signed URL as an alias for the same frontend."""
        current(request)
        return HTMLResponse((WEB/"index.html").read_text("utf-8"),
                            headers={"Cache-Control":"no-store"})

    @app.get("/app.js")
    def canonical_original_js(request:Request):
        current(request)
        return FileResponse(WEB/"app.js",media_type="text/javascript",
                            headers={"Cache-Control":"no-store"})

    @app.get("/promotion_ledger.js")
    def canonical_promotion_ledger_js(request:Request):
        current(request)
        return FileResponse(WEB/"promotion_ledger.js",media_type="text/javascript",
                            headers={"Cache-Control":"no-store"})

    @app.get("/signature-logo.png")
    def canonical_signature_preview_logo(request:Request):
        current(request)
        # Exact public company PNG, retained as a local static preview asset.
        # Approval and SMTP HTML deliberately continue to reference the
        # public https://lanjingchemical.com/ URL, not this CRM-only route.
        return FileResponse(WEB/"signature-logo.png",media_type="image/png",
                            headers={"Cache-Control":"private,max-age=86400"})

    @app.get("/admin_mailbox_m677.js")
    def canonical_employee_management_script(request:Request):
        # The shared original index always loads this script. When absent,
        # loadToolEmployeeMailboxes is undefined, so the eager Tools loader
        # map throws before ANY basic tool can render for an employee.
        # Serving this static file does not grant /api/admin/staff access.
        current(request)
        return FileResponse(WEB/"admin_mailbox_m677.js",
                            media_type="text/javascript",
                            headers={"Cache-Control":"no-store"})

    @app.get("/login_password_m683.js")
    def signed_employee_login_password_js(request:Request):
        # Canonical index.html is shared; this narrowly scoped script only
        # changes the caller\'s CRM login password through the 4181 gateway.
        current(request)
        return FileResponse(WEB/"login_password_m683.js",
                            media_type="text/javascript",
                            headers={"Cache-Control":"no-store"})

    @app.get("/knowledge.js")
    def canonical_knowledge_js(request:Request):
        current(request)
        return FileResponse(WEB/"knowledge.js",media_type="text/javascript",
                            headers={"Cache-Control":"no-store"})

    @app.get("/customer_intake_guide.js")
    def canonical_intake_guide_js(request:Request):
        current(request)
        return FileResponse(WEB/"customer_intake_guide.js",
                            media_type="text/javascript",
                            headers={"Cache-Control":"no-store"})

    # Original UI uses the existing /api routes, NOT a new employee-only UI
    # protocol. Each route below preserves original JSON response shapes but
    # derives private communication data from the currently signed employee.
    # Other original routes intentionally stay unavailable until audited.
    @app.get("/api/taxonomy")
    def original_api_taxonomy(request:Request):
        current(request)
        return ORIGINAL_API.tax()

    @app.post("/api/tools/email-address-check")
    def original_employee_email_address_check(request:Request,
                                               payload:EmailAddressBasicCheckIn):
        # Signed identity required for EVERY employee, including Iris.
        # No personal inbox or customer records returned, just aggregate
        # exact-address historical-risk flags and domain MX information.
        current(request)
        with closing(open_business()) as conn:
            return {"ok":True,"report":BASIC_EMAIL_CHECK.inspect(conn,payload.email)}

    @app.get("/api/stats")
    def original_api_stats(request:Request):
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            return ORIGINAL_API.stats(conn,uid)

    @app.get("/api/website-inquiries/status")
    def original_employee_website_inquiry_status(request:Request):
        # Same Today card as Alex. The worker heartbeat belongs to the
        # company; individual inquiry records, AI drafts and attachments do
        # NOT leak across employee-owned customers. Never trigger sync here.
        uid=current(request)["id"]
        health=(website_monitor_runtime()
                if callable(website_monitor_runtime) else {})
        with closing(open_business()) as conn:
            return WEBSITE_TODAY.status(conn,uid,runtime=health)

    @app.get("/api/runtime-control")
    def original_runtime_view(request:Request):
        with closing(open_business()) as conn:
            return ORIGINAL_SHELL.runtime(conn,current(request)["id"])

    @app.get("/api/ui-pulse")
    def original_employee_ui_pulse(request:Request):
        with closing(open_business()) as conn:
            return ORIGINAL_SHELL.pulse(conn,current(request)["id"])

    @app.get("/api/attention-center")
    def original_employee_attention_center(request:Request,limit:int=200):
        with closing(open_business()) as conn:
            return ORIGINAL_SHELL.attention(conn,current(request)["id"],limit)

    @app.get("/api/whatsapp-inbound")
    def original_employee_whatsapp_inbound(request:Request,limit:int=200):
        with closing(open_business()) as conn:
            return ORIGINAL_SHELL.whatsapp_inbound(conn,current(request)["id"])

    @app.get("/api/agent-daily-activity")
    def original_employee_agent_daily_activity(request:Request,limit:int=30):
        with closing(open_business()) as conn:
            return ORIGINAL_SHELL.agent_activity(conn,current(request)["id"])

    @app.get("/api/agent-execution-log")
    def company_agent_execution_log(request:Request,date:Optional[str]=None,
                                    source:str="all",limit:int=25,offset:int=0):
        person=current(request)
        if person.get("id")!="usr_alex" or person.get("role")!="admin":
            raise HTTPException(403,"全公司 Agent 日志仅管理员可查看")
        with closing(open_business()) as conn:
            try:
                return AGENT_AUDIT.list_entries(conn,person["id"],day=date,
                    source=source,limit=limit,offset=offset)
            except ValueError as exc:
                raise HTTPException(422,str(exc)) from exc

    @app.get("/api/agent-execution-log/{source}/{entry_id}")
    def company_agent_execution_detail(request:Request,source:str,entry_id:str):
        person=current(request)
        if person.get("id")!="usr_alex" or person.get("role")!="admin":
            raise HTTPException(403,"全公司 Agent 日志仅管理员可查看")
        with closing(open_business()) as conn:
            try:
                return AGENT_AUDIT.entry_detail(conn,person["id"],source,entry_id)
            except ValueError as exc:
                raise HTTPException(422,str(exc)) from exc
            except LookupError as exc:
                raise HTTPException(404,str(exc)) from exc

    @app.get("/api/access")
    def original_employee_access(request:Request):
        current(request)
        # Do not reveal localhost or claim a public URL not yet unified.
        return {"urls":[],"authentication_required":True,
                "employee_login_required":True,"single_public_entry_ready":False}

    # These are the ORIGINAL /api/... endpoints invoked by the sixteen
    # original Tools renderers, not the separate pilot tools namespace.
    @app.get("/api/dossier")
    def original_dossier(request:Request,product:str="",file_type:str=""):
        with closing(open_business()) as conn:
            return ORIGINAL_TOOL_API.dossier(conn,current(request)["id"],
                                             product=product,file_type=file_type)

    @app.get("/api/gaps")
    def original_gaps(request:Request,field:str=""):
        with closing(open_business()) as conn:
            try:return ORIGINAL_TOOL_API.gaps(conn,current(request)["id"],field)
            except ValueError as exc:raise HTTPException(422,str(exc)) from exc

    @app.get("/api/imports")
    def original_import_audit(request:Request):
        with closing(open_business()) as conn:
            return ORIGINAL_TOOL_API.imports(conn,current(request)["id"])

    @app.get("/api/duplicates")
    def original_duplicate_candidates(request:Request,min_score:float=0.72):
        with closing(open_business()) as conn:
            try:return ORIGINAL_TOOL_API.duplicates(conn,current(request)["id"],
                                                    min_score=min_score)
            except ValueError as exc:raise HTTPException(422,str(exc)) from exc

    @app.get("/api/products/check")
    def original_product_grade_check(request:Request,codes:str=""):
        with closing(open_business()) as conn:
            try:return ORIGINAL_TOOL_API.products_check(conn,current(request)["id"],codes)
            except ValueError as exc:raise HTTPException(422,str(exc)) from exc

    @app.get("/api/email-accounts/mine")
    def original_personal_mailboxes(request:Request):
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            ORIGINAL_VIEWS._verified(conn,uid)
            rows=conn.execute("""SELECT a.id,a.address_normalized,
                 a.verification_status,a.enabled,
                 COALESCE(t.status,'unconfigured') AS transport_status,
                 b.is_default,
                 0 AS pending_inbound_review
              FROM channel_accounts a
              JOIN user_channel_bindings b ON b.account_id=a.id
              LEFT JOIN mailbox_transport_profiles t ON t.mailbox_account_id=a.id
              WHERE b.user_id=? AND b.permission='owner' AND b.active=1
                AND a.company_id='LANJING' AND a.channel='email'
              ORDER BY b.is_default DESC,a.id""",(uid,)).fetchall()
            items=[{**dict(r),"can_send":False} for r in rows]
            for item in items:
                item["pending_inbound_review"]=PERSONAL_INBOUND_REVIEW.actionable_pending_count(
                    conn,item["id"])
            return {"accounts":items,"scope":"own_email_accounts_only"}

    # Same original CRM inbound-review URLs, with employee-scoped data.
    # Do not fall through to Alex's legacy email router, which is unscoped.
    @app.get("/api/email-inbound/assigned")
    def original_employee_inbound_assigned(request:Request,limit:int=30):
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            ORIGINAL_VIEWS._verified(conn,uid)
            return {"ok":True,"items":PERSONAL_INBOUND_REVIEW.list_assigned(
                conn,uid,limit=limit)}

    @app.get("/api/email-inbound/transfer-users")
    def original_employee_inbound_transfer_users(request:Request):
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            ORIGINAL_VIEWS._verified(conn,uid)
            rows=conn.execute("""SELECT id,display_name FROM crm_users
                WHERE status='active' AND id<>? ORDER BY display_name,id
                LIMIT 100""",(uid,)).fetchall()
            return {"ok":True,"items":[dict(x) for x in rows]}

    @app.get("/api/email-accounts/{account_id}/inbound-review")
    def original_employee_inbound_review(request:Request,account_id:str,
                                         limit:int=30):
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            try:PERSONAL_SIGNATURE._owned(conn,uid,account_id)
            except PERSONAL_SIGNATURE.PersonalSignatureError as exc:
                raise HTTPException(403,"Not your mailbox") from exc
            requested=max(1,min(50,int(limit)))
            rows=conn.execute("""SELECT account_id,stream,folder,
                    uidvalidity,uid,reason,evidence_json,created_at
                FROM email_account_inbound_review
                WHERE account_id=? AND status='needs_review'
                ORDER BY created_at DESC,stream,uid DESC""",
                (account_id,))
            items=[]
            for r in rows:
                item=dict(r)
                try:evidence=json.loads(item.pop("evidence_json") or "{}")
                except (TypeError,ValueError):evidence={}
                item["subject"]=str(evidence.get("subject") or "")[:180]
                item["from_addr"]=str(evidence.get("from_addr") or "")[:180]
                item["kind"]=str(evidence.get("kind") or "")[:30]
                if PERSONAL_INBOUND_REVIEW.is_non_target_evidence(
                        conn,account_id,item["stream"],evidence):
                    continue
                items.append(item)
                if len(items)>=requested:
                    break
            return {"ok":True,"items":items}

    @app.get("/api/email-accounts/{account_id}/inbound-review/candidates")
    def original_employee_inbound_candidates(
            request:Request,account_id:str,stream:str,folder:str,
            uidvalidity:str,uid:int):
        actor=current(request)["id"]
        with closing(open_business()) as conn:
            try:matches=PERSONAL_INBOUND_REVIEW.candidates(
                conn,actor_user_id=actor,account_id=account_id,
                stream=stream,folder=folder,uidvalidity=uidvalidity,uid=uid)
            except PERSONAL_INBOUND_REVIEW.ReviewDecisionError as exc:
                raise HTTPException(403,str(exc)) from exc
            return {"ok":True,"items":matches}

    @app.post("/api/email-accounts/{account_id}/inbound-review/decide")
    def original_employee_inbound_decide(
            request:Request,account_id:str,payload:ScopedInboundReviewDecision):
        actor=current(request)["id"]
        def work(conn):
            try:return PERSONAL_INBOUND_REVIEW.decide(
                conn,actor_user_id=actor,account_id=account_id,
                stream=payload.stream,folder=payload.folder,
                uidvalidity=payload.uidvalidity,uid=payload.uid,
                action=payload.action,reason=payload.reason,
                target_user_id=payload.target_user_id,
                customer_id=payload.customer_id)
            except PERSONAL_INBOUND_REVIEW.ReviewDecisionError as exc:
                raise HTTPException(403,str(exc)) from exc
        return BUSINESS._tx(business,work)

    @app.get("/api/email-accounts/{account_id}/signature")
    def original_personal_signature_read(request:Request,account_id:str):
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            try:signature=PERSONAL_SIGNATURE.get(conn,uid,account_id)
            except PERSONAL_SIGNATURE.PersonalSignatureError as exc:
                raise HTTPException(403,str(exc)) from exc
            return {"ok":True,"signature":signature,"can_send":False}

    @app.post("/api/email-accounts/{account_id}/signature/preview")
    def original_personal_signature_preview(request:Request,account_id:str,
                                            payload:CHANNELS.SignatureIn):
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            try:
                draft=PERSONAL_SIGNATURE.preview(
                    conn,uid,account_id,
                    signature_text=payload.signature_text,
                    show_logo=payload.show_logo)
            except PERSONAL_SIGNATURE.PersonalSignatureError as exc:
                raise HTTPException(403,str(exc)) from exc
            return {"ok":True,**draft,"email_sent":False}

    @app.get("/api/email-accounts/{account_id}/release-readiness")
    def original_personal_mail_readiness(request:Request,account_id:str):
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            try:return PERSONAL_MAIL_READINESS.status(conn,uid,account_id)
            except (PERSONAL_SIGNATURE.PersonalSignatureError,
                    MAIL.MailboxIdentityError) as exc:
                raise HTTPException(403,str(exc)) from exc

    @app.get("/api/email-accounts/{account_id}/commissioning-dossier")
    def original_personal_commissioning_dossier(request:Request,account_id:str):
        # M6-54: signed owner only; read-only flags, signature and queue counts.
        # No access to another employee's signature, mailbox or transport.
        import multi_sales_personal_readiness_m654 as READINESS_M654
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            try:return READINESS_M654.inspect(conn,uid,account_id)
            except (PERSONAL_SIGNATURE.PersonalSignatureError,
                    MAIL.MailboxIdentityError,ValueError) as exc:
                raise HTTPException(403,str(exc)) from exc

    @app.put("/api/email-accounts/{account_id}/signature")
    def original_personal_signature_save(request:Request,account_id:str,
                                       payload:CHANNELS.SignatureIn):
        uid=current(request)["id"]
        def work(conn):
            try:return PERSONAL_SIGNATURE.save(conn,uid,account_id,
                signature_text=payload.signature_text,show_logo=payload.show_logo)
            except PERSONAL_SIGNATURE.PersonalSignatureError as exc:
                raise HTTPException(403,str(exc)) from exc
        result=BUSINESS._tx(business,work)
        return {"ok":True,**result,"email_sent":False}

    @app.get("/api/email-bounces/status")
    def original_bounce_status(request:Request):
        with closing(open_business()) as conn:
            return ORIGINAL_TOOL_API.bounce_status(conn,current(request)["id"])

    @app.get("/api/email-replies/status")
    def original_reply_status(request:Request):
        with closing(open_business()) as conn:
            return ORIGINAL_TOOL_API.reply_status(conn,current(request)["id"])

    @app.get("/api/email-followups/status")
    def original_followups_status(request:Request):
        with closing(open_business()) as conn:
            return ORIGINAL_TOOL_API.followup_status(conn,current(request)["id"])

    @app.post("/api/tasks/{task_id}/generate-followup")
    def original_personal_generate_followup(
            request:Request,task_id:str,payload:EmployeeFollowupGenerateIn):
        if not formal_writes or current(request)["role"] not in ("sales","admin"):
            raise HTTPException(403,"跟进生成仅对已授权销售人员开放")
        uid=current(request)["id"]
        # Do not BEGIN IMMEDIATE before an AI provider call. The earlier
        # transaction wrapper held the global SQLite writer lock while
        # waiting for model output, disrupting unrelated CRM/Orchestrator work.
        with closing(sqlite3.connect(str(business),timeout=15)) as conn:
            conn.row_factory=sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=10000")
            # Shared customer information never grants the right to generate
            # a draft or read another employee's linked mail-thread.
            row=conn.execute("""SELECT c.owner_user_id,t.assigned_user_id
                 FROM tasks t JOIN customers c ON c.id=t.customer_id
                 WHERE t.id=?""",(task_id,)).fetchone()
            if not row or row["owner_user_id"]!=uid or row["assigned_user_id"] not in (None,uid):
                raise HTTPException(403,"仅能为本人归属的客户任务生成跟进")
            try:
                result=FOLLOWUP_SERVICE.generate_for_task(
                    conn,task_id,create_draft=payload.create_draft,
                    expected_owner_user_id=uid)
            except FOLLOWUP_SERVICE.EmailFollowupError as exc:
                # Preserve any auditable block/failure state as in the
                # canonical task generation endpoint.
                conn.commit()
                raise HTTPException(409,str(exc)) from exc
            except Exception:
                conn.rollback()
                raise
            conn.commit()
            return {"ok":True,"generation":result}

    @app.post("/api/email-followups/generate-due")
    def original_personal_generate_due_followups(request:Request):
        if not formal_writes or current(request)["role"] not in ("sales","admin"):
            raise HTTPException(403,"跟进生成仅对已授权销售人员开放")
        uid=current(request)["id"]
        def connect_write():
            conn=sqlite3.connect(str(business),timeout=15)
            conn.row_factory=sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=10000")
            return conn
        result=FOLLOWUP_SYNC.generate_due(
            owner_user_id=uid,conn_factory=connect_write)
        if not result.get("ok"):
            raise HTTPException(503,"跟进 AI Provider 暂不可用")
        # The shared backend status includes local provider runtime paths
        # intended for administrators. Ordinary sales employees need only
        # readiness, counts and their own task IDs.
        p=result.get("provider") or {}
        result["provider"]={key:p.get(key) for key in
            ("mode","configured","enabled","paused","callable")}
        result["errors"]=[{"task_id":str(e.get("task_id") or ""),
                           "error":"generation_failed"} for e in
                          result.get("errors") or []]
        return result

    @app.get("/api/email-ai/status")
    def original_personal_reply_analysis(request:Request,compact:int=1):
        person=current(request)
        with closing(open_business()) as conn:
            status=ORIGINAL_TOOL_API.ai_reply_status(conn,person["id"])
        allowed=bool(formal_writes and person["role"] in ("sales","admin"))
        status["action_capabilities"]={
            key:allowed for key in (
                "single_analyze","bulk_analyze","ignore","reanalyze","draft")}
        return status

    @app.get("/api/intake/overview")
    def original_personal_intake_overview(request:Request):
        with closing(open_business()) as conn:
            report=ORIGINAL_TOOL_API.intake_overview(conn,current(request)["id"])
        report["can_issue_token"] = bool(
            formal_writes and current(request)["role"] in ("sales","admin"))
        report["can_issue_direct_token"] = bool(
            report["can_issue_token"])
        report["can_revoke_token"] = bool(
            formal_writes and current(request)["role"] in ("sales","admin"))
        return report

    @app.post("/api/intake/tokens")
    def original_personal_intake_issue_token(request:Request,
                                             payload:INTAKE.TokenInput):
        if not formal_writes:
            raise HTTPException(405,"员工写入能力尚未启用")
        actor=current(request)
        return BUSINESS.issue_agent_token(business,actor["id"],payload)

    @app.post("/api/intake/tokens/{token_id}/revoke")
    def original_personal_intake_revoke_token(request:Request,token_id:str):
        if not formal_writes:
            raise HTTPException(405,"员工写入能力尚未启用")
        actor=current(request)
        return BUSINESS.revoke_agent_token(business,actor["id"],token_id)

    @app.post("/api/v1/integrations/customers")
    async def original_personal_external_customer_intake(
            request:Request,payload:INTAKE.Lead):
        if not formal_writes:
            raise HTTPException(405,"员工写入能力尚未启用")
        actor=current(request)
        if actor["role"] not in ("sales","admin"):
            raise HTTPException(403,"员工身份无效")
        # 4181 verifies the Bearer token, strips it before forwarding, and
        # attaches a signed owner assertion plus the opaque token ID.
        # Reuse the canonical handler for owner, quota and idempotency rules.
        return await INTAKE.external_submit(payload,request)

    @app.post("/api/v1/integrations/customers/{customer_id}/research")
    async def external_incremental_research(
            request:Request,customer_id:str,payload:INTAKE.ExternalResearchAppend):
        if not formal_writes or current(request)["role"] not in ("sales","admin"):
            raise HTTPException(403,"员工外部补充能力未启用")
        return await INTAKE.external_append_research(customer_id,payload,request)

    @app.post("/api/v1/integrations/customers/{customer_id}/contacts")
    async def external_incremental_contact(
            request:Request,customer_id:str,payload:INTAKE.ExternalContactAppend):
        if not formal_writes or current(request)["role"] not in ("sales","admin"):
            raise HTTPException(403,"员工外部补充能力未启用")
        return await INTAKE.external_append_contact(customer_id,payload,request)

    @app.get("/api/lanjing/country-admission/preview")
    def original_country_admission_read(request:Request):
        with closing(open_business()) as conn:
            return ORIGINAL_RESTRICTED.country_preview(conn,current(request)["id"])

    @app.get("/api/email-ai/provider-settings")
    def original_provider_read(request:Request):
        with closing(open_business()) as conn:
            return ORIGINAL_RESTRICTED.provider_readonly(conn,current(request)["id"])

    @app.get("/api/email-ai/provider-efficiency")
    def original_provider_usage_read(request:Request,days:int=1,limit:int=12):
        with closing(open_business()) as conn:
            return ORIGINAL_RESTRICTED.provider_efficiency(
                conn,current(request)["id"],days=days)

    @app.get("/api/p1-history")
    def original_verified_p1_history(request:Request,q:str="",phase:str="",
            source_kind:str="",status:str="",risk_code:str="",limit:int=200):
        with closing(open_business()) as conn:
            try:return ORIGINAL_RESTRICTED.p1_history(conn,current(request)["id"],
                q=q,phase=phase,source_kind=source_kind,status=status,
                risk_code=risk_code,limit=limit)
            except ValueError as exc:raise HTTPException(422,str(exc)) from exc

    @app.get("/api/backups")
    def original_employee_backup_admin_only(request:Request):
        with closing(open_business()) as conn:
            return ORIGINAL_RESTRICTED.backups(conn,current(request)["id"])

    @app.get("/api/workspaces")
    def original_employee_historical_workspace(request:Request):
        with closing(open_business()) as conn:
            return ORIGINAL_RESTRICTED.knowledge_overview(conn,current(request)["id"])

    @app.get("/api/workspaces/knowledge/search")
    def original_employee_historical_search(request:Request,q:str="",limit:int=25):
        with closing(open_business()) as conn:
            try:return ORIGINAL_RESTRICTED.knowledge_search(conn,current(request)["id"],q,limit)
            except ValueError as exc:raise HTTPException(422,str(exc)) from exc

    @app.get("/api/workspaces/knowledge/customers/{legacy_id}")
    def original_employee_historical_detail(request:Request,legacy_id:str,max_evidence:int=25):
        with closing(open_business()) as conn:
            try:return ORIGINAL_RESTRICTED.knowledge_detail(conn,current(request)["id"],
                legacy_id,max_evidence)
            except ValueError as exc:raise HTTPException(422,str(exc)) from exc

    @app.get("/api/customers")
    def original_api_customers(request:Request,q:str="",priority:str="",
            stage:str="",excluded:str="all",order:str="priority",limit:int=500,
            compact:int=0,offset:int=0):
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            try:return ORIGINAL_API.customers(conn,uid,q=q,priority=priority,
                stage=stage,excluded=excluded,order=order,limit=limit,offset=offset)
            except ValueError as exc:raise HTTPException(422,str(exc)) from exc

    @app.get("/api/customers/{cid}/timeline")
    def original_api_timeline(request:Request,cid:str):
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            result=ORIGINAL_API.timeline(conn,uid,cid)
            if result is None:raise HTTPException(404,"Customer not found")
            return result

    @app.post("/api/customers/{cid}/events")
    def original_employee_add_manual_event(request:Request,cid:str,
                                           payload:MANUAL_EVENTS.ManualEventIn):
        uid=current(request)["id"]
        def work(conn):
            BUSINESS._active_owner(conn,uid,cid)
            return MANUAL_EVENTS.create(conn,uid,cid,payload,actor=uid)
        return BUSINESS._tx(business,work)

    @app.post("/api/customers/{cid}/events/bulk")
    def original_employee_bulk_manual_events(request:Request,cid:str,
                                              payload:MANUAL_EVENTS.ManualBulkIn):
        uid=current(request)["id"]
        def work(conn):
            BUSINESS._active_owner(conn,uid,cid)
            return MANUAL_EVENTS.bulk(conn,uid,cid,payload,actor=uid)
        return BUSINESS._tx(business,work)

    @app.patch("/api/events/{eid}/attachments")
    def original_employee_manual_event_attachments(
            request:Request,eid:str,payload:MANUAL_EVENTS.ManualAttachmentsIn):
        uid=current(request)["id"]
        return BUSINESS._tx(business,lambda conn:
            MANUAL_EVENTS.edit_attachments(conn,uid,eid,payload,actor=uid))

    @app.delete("/api/events/{eid}")
    def original_employee_delete_manual_event(request:Request,eid:str):
        uid=current(request)["id"]
        return BUSINESS._tx(business,lambda conn:
            MANUAL_EVENTS.delete(conn,uid,eid,actor=uid))

    @app.patch("/api/events/{eid}")
    def original_employee_patch_manual_event(request:Request,eid:str,
                                             payload:MANUAL_EVENTS.ManualEventPatch):
        uid=current(request)["id"]
        def work(conn):
            row=conn.execute("SELECT customer_id FROM events WHERE id=?",
                             (eid,)).fetchone()
            if not row:raise HTTPException(404,"事件不存在")
            BUSINESS._active_owner(conn,uid,row["customer_id"])
            return MANUAL_EVENTS.edit_note(conn,uid,eid,payload,actor=uid)
        return BUSINESS._tx(business,work)

    @app.patch("/api/events/{eid}/maintenance")
    def original_employee_maintain_communication(
            request:Request,eid:str,payload:COMM_MAINTENANCE.MaintenanceIn):
        uid=current(request)["id"]
        return BUSINESS._tx(business,lambda conn:
            COMM_MAINTENANCE.maintain(conn,uid,eid,payload))

    @app.get("/api/customers/{cid}")
    def original_api_customer(request:Request,cid:str):
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            result=ORIGINAL_API.customer(conn,uid,cid)
            if result is None:raise HTTPException(404,"Customer not found")
            return result

    @app.get("/api/customers/{cid}/email-outbox")
    def original_customer_own_email_list(request:Request,cid:str,active_only:int=1):
        with closing(open_business()) as conn:
            return ORIGINAL_DETAIL.mail_for_customer(conn,current(request)["id"],cid,
                                                     active_only=bool(active_only))

    @app.post("/api/customers/{cid}/email-outbox")
    def original_create_own_email_draft(request:Request,cid:str,
                                       payload:PERSONAL_CREATE.NewDraft):
        return PERSONAL_CREATE.create(business,current(request)["id"],cid,payload)

    @app.get("/api/customers/{cid}/p1-history")
    def original_customer_own_p1_history(request:Request,cid:str):
        with closing(open_business()) as conn:
            return ORIGINAL_DETAIL.customer_p1(conn,current(request)["id"],cid)

    @app.get("/api/customers/{cid}/changes")
    def original_customer_shared_master_changes(request:Request,cid:str):
        with closing(open_business()) as conn:
            return ORIGINAL_DETAIL.changes(conn,current(request)["id"],cid)

    @app.get("/api/v3/customers/{cid}/opportunity-cards")
    def original_customer_company_opportunities(request:Request,cid:str):
        with closing(open_business()) as conn:
            return ORIGINAL_DETAIL.opportunity_cards(conn,current(request)["id"],cid)

    @app.get("/api/v3/opportunity-stages")
    def original_opportunity_stage_options(request:Request):
        with closing(open_business()) as conn:
            return PERSONAL_OPPORTUNITY.stage_options(conn,current(request)["id"])

    @app.get("/api/v3/opportunities/{oid}")
    def original_opportunity_one(request:Request,oid:str,card:bool=False):
        with closing(open_business()) as conn:
            return PERSONAL_OPPORTUNITY.single(conn,current(request)["id"],
                                               oid,card=card)

    @app.get("/api/v3/opportunities/{oid}/samples")
    def original_opportunity_sample_list(request:Request,oid:str):
        with closing(open_business()) as conn:
            return PERSONAL_OPPORTUNITY.samples(conn,current(request)["id"],oid)

    @app.post("/api/v3/customers/{cid}/opportunities")
    def original_opportunity_create(request:Request,cid:str,
                    payload:PERSONAL_OPPORTUNITY.V3.OpportunityCreate):
        return PERSONAL_OPPORTUNITY.create(business,current(request)["id"],
                                          cid,payload)

    @app.patch("/api/v3/opportunities/{oid}")
    def original_opportunity_update(request:Request,oid:str,
                    payload:PERSONAL_OPPORTUNITY.V3.OpportunityPatch):
        return PERSONAL_OPPORTUNITY.edit(business,current(request)["id"],
                                        oid,payload)

    @app.post("/api/v3/samples/{sid}/shipment")
    def original_sample_record_shipment(request:Request,sid:str,
                    payload:PERSONAL_OPPORTUNITY.V3.SampleShipmentIn):
        return PERSONAL_OPPORTUNITY.shipment(business,current(request)["id"],
                                            sid,payload)

    @app.post("/api/v3/samples/{sid}/delivery")
    def original_sample_record_delivery(request:Request,sid:str,
                    payload:PERSONAL_OPPORTUNITY.V3.SampleDeliveryIn):
        return PERSONAL_OPPORTUNITY.delivery(business,current(request)["id"],
                                            sid,payload)

    @app.post("/api/v3/samples/{sid}/feedback-complete")
    def original_sample_complete_feedback(request:Request,sid:str,
                    payload:PERSONAL_OPPORTUNITY.V3.SampleFeedbackIn):
        return PERSONAL_OPPORTUNITY.feedback(business,current(request)["id"],
                                            sid,payload)

    @app.get("/api/quotes")
    def original_api_quotes(request:Request,customer:str=""):
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            return ORIGINAL_API.quotes(conn,uid,customer_id=customer)

    @app.get("/api/products")
    def original_api_products(request:Request,limit:int=600):
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            return ORIGINAL_API.products(conn,uid,limit=limit)

    @app.get("/api/board")
    def original_api_board(request:Request,excluded:str="0",limit_per_col:int=40):
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            try:return ORIGINAL_NAV.board(conn,uid,excluded=excluded,
                                           limit_per_col=limit_per_col)
            except ValueError as exc:raise HTTPException(422,str(exc)) from exc

    @app.get("/api/search")
    def original_api_search(request:Request,q:str="",limit:int=60):
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            try:return ORIGINAL_NAV.search(conn,uid,q=q,limit=limit)
            except ValueError as exc:raise HTTPException(422,str(exc)) from exc

    # Original Alex /api paths; all rows are scoped before rendering by the
    # UNMODIFIED web/app.js. No sidecar-proxy calls to Alex 4180 exist.
    @app.get("/api/email-approvals")
    def original_personal_email_approvals(request:Request,sent_history_limit:int=20):
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            return ORIGINAL_VIEWS.approvals(conn,uid,sent_history_limit=sent_history_limit)

    @app.get('/api/mailboxes/{account_id}/step4/workflow')
    def unified_mailbox_workflow(request:Request,account_id:str,limit:int=40):
        """No account-discovery wildcard or cross-owner private row fallback."""
        with closing(open_business()) as conn:
            return STEP4_BUSINESS.worklist(conn,current(request)['id'],
                                           account_id,limit=limit)

    @app.get("/api/whatsapp-approvals")
    def original_personal_wa_approvals(request:Request):
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            return ORIGINAL_VIEWS.wa_approvals(conn,uid)

    @app.get("/api/notifications")
    def original_personal_notifications(request:Request,limit:int=150,
                                        unread_only:bool=False):
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            return ORIGINAL_VIEWS.notifications(conn,uid,limit=limit,
                                                unread_only=unread_only)

    @app.post("/api/notifications/read-all")
    def original_personal_notifications_read_all(request:Request):
        return ORIGINAL_VIEWS.mark_notifications(business,current(request)["id"])

    @app.post("/api/notifications/{notification_id}/read")
    def original_personal_notification_read(request:Request,notification_id:str):
        try:
            return ORIGINAL_VIEWS.mark_notifications(business,current(request)["id"],
                                                    notification_id)
        except PermissionError as exc:
            raise HTTPException(403,"Not your notification") from exc

    @app.get("/api/reply-review/tasks/{task_id}")
    def original_employee_reply_review(request:Request,task_id:str):
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            return PERSONAL_REPLY.detail(conn,uid,task_id)

    @app.post("/api/email-inbound/{inbound_id}/analyze")
    def original_employee_analyze_reply(request:Request,inbound_id:str,
                                        payload:PERSONAL_REPLY.AnalyzeIn):
        return PERSONAL_REPLY.analyze_personal_inbound(
            business,current(request)["id"],inbound_id,payload)

    @app.post("/api/email-ai/analyze-pending")
    def original_employee_analyze_pending(request:Request):
        actor=current(request)
        if actor["role"] not in ("sales","admin"):
            raise HTTPException(403,"当前角色无权分析客户来信")
        return PERSONAL_REPLY.analyze_pending_personal(
            business,actor["id"],limit=5)

    @app.post("/api/email-inbound/{inbound_id}/ignore-ai")
    def original_employee_ignore_ai(request:Request,inbound_id:str,
                                    payload:PERSONAL_REPLY.IgnoreIn):
        return PERSONAL_REPLY.ignore_personal_inbound(
            business,current(request)["id"],inbound_id,payload)

    @app.post("/api/email-inbound/{inbound_id}/reanalyze")
    def original_employee_reanalyze(request:Request,inbound_id:str,
                                    payload:PERSONAL_REPLY.ReanalyzeIn):
        return PERSONAL_REPLY.reanalyze_personal_inbound(
            business,current(request)["id"],inbound_id,payload)

    @app.post("/api/email-inbound/{inbound_id}/analysis-draft")
    def original_employee_analysis_draft(request:Request,inbound_id:str):
        return PERSONAL_REPLY.current_analysis_draft_personal(
            business,current(request)["id"],inbound_id)

    @app.post("/api/email-inbound/{inbound_id}/manual-review-draft")
    def original_employee_manual_ai_draft(request:Request,inbound_id:str,
                                          payload:PERSONAL_REPLY.ManualDraftIn):
        return PERSONAL_REPLY.manual_analysis_draft_personal(
            business,current(request)["id"],inbound_id,payload)

    @app.post("/api/reply-review/tasks/{task_id}/no-reply-needed")
    def original_employee_reply_no_action(request:Request,task_id:str):
        return PERSONAL_REPLY.no_reply_needed(business,current(request)["id"],task_id)

    @app.post("/api/reply-review/tasks/{task_id}/next-task")
    def original_employee_reply_next_task(request:Request,task_id:str,
                                          payload:PERSONAL_REPLY.NextTaskIn):
        return PERSONAL_REPLY.create_next(business,current(request)["id"],
                                          task_id,payload)

    @app.patch("/api/reply-review/tasks/{task_id}/opportunity")
    def original_employee_reply_opportunity(request:Request,task_id:str,
                                            payload:PERSONAL_REPLY.OpportunityIn):
        return PERSONAL_REPLY.set_opportunity(business,current(request)["id"],
                                              task_id,payload)

    @app.get("/api/prospects")
    def original_shared_prospects(request:Request,limit:int=200,compact:int=0,
            summary_only:int=1,ids:str="",q:str="",status:str="",country:str="",
            buyer_fit:str="",min_priority:int=0,reviewable_only:bool=False,
            discovery_run_id:str="",offset:int=0):
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            try:return SHARED_PIPELINE.prospects(conn,uid,compact=compact,
                summary_only=summary_only,limit=limit,
                ids=ids,q=q,status=status,country=country,buyer_fit=buyer_fit,
                min_priority=min_priority,reviewable_only=reviewable_only,
                discovery_run_id=discovery_run_id,offset=offset)
            except ValueError as exc:raise HTTPException(422,str(exc)) from exc

    @app.get("/api/daily-acquisition/report-snapshots")
    def original_employee_acquisition_snapshots(request:Request,kind:str="diagnostics"):
        import acquisition_report_snapshots as SNAP
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            try:
                return SNAP.read_results(conn,uid,root=SNAP.root_for(business),kind=kind)
            except ValueError as exc:
                raise HTTPException(400,str(exc)) from exc

    @app.get("/api/ai-reply/clarifications")
    def employee_ai_clarifications(request:Request):
        import ai_reply_clarification_service as CL
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            return CL.employee_pending(conn,uid)

    @app.post("/api/ai-reply/clarifications/{question_id}/answer")
    def employee_ai_clarification_answer(request:Request,question_id:str,payload:EmployeeClarificationAnswerIn):
        import ai_reply_clarification_service as CL
        uid=current(request)["id"]
        def work(conn):
            if not CL.employee_can_answer(conn,uid,question_id):
                raise HTTPException(404,"Question not found")
            try:
                result=CL.answer(conn,question_id,payload.answers,actor=uid)
                return {"ok":True,"status":result["state"],"id":result["id"],
                        "next_step":"AI resume after human answer; approval still required"}
            except ValueError as exc:
                # Commit the original service's deliberate stale-source transition only.
                if "\u5df2\u6807\u8bb0\u8fc7\u671f" in str(exc):
                    return JSONResponse(status_code=409,content={"detail":str(exc)})
                raise HTTPException(409,str(exc)) from exc
        return BUSINESS._tx(business,work)

    @app.get("/api/today/owner-work")
    def original_employee_today_owner_work(request:Request):
        import acquisition_report_snapshots as SNAP
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            conn.execute("BEGIN")
            tasks=ORIGINAL_VIEWS.original_task_worker(conn,uid)
            agent=ORIGINAL_VIEWS.original_agent_queue(conn,uid)
            health=SNAP.read_results(conn,uid,root=SNAP.root_for(business),kind="health")["reports"].get("operational-health")
            return {"task_work":tasks,"agent_work":agent,"health":health}

    @app.get("/api/daily-acquisition/today-results")
    def original_employee_acquisition_today_results(request:Request):
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            import acquisition_report_snapshots as SNAP
            result=SHARED_PIPELINE.today_results(conn,uid)
            result["worker_outcomes"]=SNAP.read_results(conn,uid,root=SNAP.root_for(business),kind="outcomes")["reports"]["outcomes"]
            result["review_candidates"]=SNAP.today_review_candidates(conn,uid,root=SNAP.root_for(business))
            return result

    @app.get("/api/daily-acquisition/workbench")
    def original_employee_shared_acquisition_pipeline(request:Request,compact:int=0):
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            return SHARED_PIPELINE.report(conn,uid,compact=bool(compact))

    @app.get("/api/discovery/runs")
    def original_employee_shared_discovery_runs(request:Request,limit:int=30):
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            return SHARED_PIPELINE.discovery_runs(conn,uid,limit=limit)

    @app.get("/api/daily-acquisition/commercial-review")
    def original_employee_shared_commercial_review(request:Request):
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            return SHARED_PIPELINE.commercial_review_queue(conn,uid)

    @app.get("/api/daily-acquisition/commercial-review/{candidate_id}")
    def original_employee_shared_commercial_review_detail(
            request:Request,candidate_id:str):
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            return SHARED_PIPELINE.commercial_review_detail(conn,uid,candidate_id)

    @app.post("/api/daily-acquisition/commercial-review/{candidate_id}")
    def original_employee_shared_commercial_review_record(
            request:Request,candidate_id:str,payload:ScopedCommercialReviewIn):
        uid=current(request)["id"]
        return BUSINESS._tx(business,lambda conn:
            SHARED_PIPELINE.record_commercial_review(
                conn,uid,candidate_id,decision=payload.decision,
                review_hash=payload.review_hash,note=payload.note))

    @app.get("/api/prospects/{candidate_id}/category-promotion-preflight")
    def original_employee_category_preflight(request:Request,candidate_id:str):
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            return SHARED_PIPELINE.category_preflight(conn,uid,candidate_id)

    @app.post("/api/prospects/{candidate_id}/add-to-customer-pool")
    def original_employee_add_prospect(request:Request,candidate_id:str):
        uid=current(request)["id"]
        return BUSINESS._tx(business,lambda conn:
            SHARED_PIPELINE.add_to_customer_pool(conn,uid,candidate_id))

    @app.get("/api/workbench")
    def original_employee_workbench(request:Request,compact:int=1,
            wa_in_hours:int=0,wa_window:int=0,summary:int=0):
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            return ORIGINAL_VIEWS.original_workbench(conn,uid)

    @app.get("/api/agent-work/queue")
    def original_employee_agent_queue(request:Request,limit:int=12,compact:int=1):
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            return ORIGINAL_VIEWS.original_agent_queue(conn,uid)

    @app.get("/api/task-work/overview")
    def original_employee_task_overview(request:Request,limit:int=8):
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            return ORIGINAL_VIEWS.original_task_worker(conn,uid)

    @app.get("/api/discovery/products")
    def original_discovery_products(request:Request,compact:int=1):
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            ORIGINAL_VIEWS._verified(conn,uid)
            rows=conn.execute("SELECT code,name,category FROM products ORDER BY category,code").fetchall()
            return {"items":[{"product_code":r["code"],"display_label":r["name"] or r["code"],
                "category":r["category"]} for r in rows],"company_shared":True}

    @app.get("/api/discovery/countries")
    def original_discovery_countries(request:Request):
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            ORIGINAL_VIEWS._verified(conn,uid)
            countries=[r[0] for r in conn.execute("""SELECT DISTINCT target_country
                FROM prospect_candidates WHERE target_country IS NOT NULL
                AND target_country<>'' ORDER BY target_country""")]
            return {"groups":[{"region":"现有潜客目标国家","countries":countries}]}

    @app.get("/api/discovery/promotions/ledger")
    def original_employee_promotion_ledger(
        request:Request,
        order:str="desc",
        origin_channel:str="",
        country:str="",
        date_from:str="",
        date_to:str="",
        q:str="",
        limit:int=100,
        offset:int=0,
    ):
        import prospect_promotion_ledger_service as PROMO_LEDGER
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            ORIGINAL_VIEWS._verified(conn,uid)
            res=PROMO_LEDGER.query_promotion_ledger(
                conn,
                order=order,
                origin_channel=origin_channel or None,
                country=country or None,
                redact_other_owner_id=uid,
                date_from=date_from or None,
                date_to=date_to or None,
                q=q or None,
                limit=limit,
                offset=offset,
            )
            res["owner_scoped"]=True
            return res

    @app.get("/api/discovery/promotions/stats")
    def original_employee_promotion_stats(
        request:Request,
        country:str="",
        date_from:str="",
        date_to:str="",
    ):
        import prospect_promotion_ledger_service as PROMO_LEDGER
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            ORIGINAL_VIEWS._verified(conn,uid)
            res=PROMO_LEDGER.query_promotion_ledger(
                conn,
                order="desc",
                country=country or None,
                redact_other_owner_id=uid,
                date_from=date_from or None,
                date_to=date_to or None,
                limit=1,
                offset=0,
            )
            return {
                "version":res["version"],
                "total":res["total"],
                "summary":res["summary"],
                "owner_scoped":True,
            }

    @app.get("/api/discovery/google-maps/status")
    def original_employee_google_maps_status(request:Request):
        import lanjing_maps_acquisition_worker as LM_WORKER
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            ORIGINAL_VIEWS._verified(conn,uid)
            res=LM_WORKER.status(conn)
            res["read_only_employee_view"]=True
            return res

    @app.post("/api/customers/{cid}/contacts")
    def original_api_add_contact(request:Request,cid:str,
            payload:ORIGINAL_API.OriginalContactCreate):
        return ORIGINAL_API.create_contact(business,current(request)["id"],cid,payload)

    @app.post("/api/customers/{cid}/research-buyers")
    def original_api_research_buyer_contacts(request:Request,cid:str,
                                             contact_id:str|None=None):
        if not formal_writes:
            raise HTTPException(405,"员工写入能力尚未启用")
        import lanjing_manual_buyer_research as BUYER_RESEARCH
        return BUSINESS._tx(business,lambda conn:BUYER_RESEARCH.request(
            conn,current(request)["id"],cid,contact_id=contact_id))

    @app.get("/api/customers/{cid}/profile")
    def original_api_customer_profile(request:Request,cid:str):
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            ORIGINAL_VIEWS._verified(conn,uid)
            return PROFILE_SHARED.read(conn,cid)

    @app.put("/api/customers/{cid}/profile")
    def original_api_save_customer_profile(request:Request,cid:str,
                                           payload:PROFILE_SHARED.ProfileIn):
        uid=current(request)["id"]
        def change(conn):
            BUSINESS._active_owner(conn,uid,cid)
            return PROFILE_SHARED.write(conn,cid,payload,actor=uid)
        return BUSINESS._tx(business,change)

    @app.post("/api/customers/{cid}/quotes")
    def original_api_add_quote(request:Request,cid:str,
            payload:ORIGINAL_API.OriginalQuoteCreate):
        return ORIGINAL_API.create_quote(business,current(request)["id"],cid,payload)

    @app.patch("/api/customers/{cid}/fields")
    def original_api_edit_fields(request:Request,cid:str,
            payload:ORIGINAL_EDITS.CustomerFieldsIn):
        return ORIGINAL_EDITS.customer_fields(business,current(request)["id"],cid,payload)

    @app.patch("/api/contacts/{cid}")
    def original_api_edit_contact(request:Request,cid:str,
            payload:ORIGINAL_EDITS.ContactPatchIn):
        return ORIGINAL_EDITS.contact_patch(business,current(request)["id"],cid,payload)

    @app.patch("/api/quotes/{qid}")
    def original_api_edit_quote(request:Request,qid:str,
            payload:ORIGINAL_EDITS.QuotePatchIn):
        return ORIGINAL_EDITS.quote_patch(business,current(request)["id"],qid,payload)

    @app.patch("/api/tasks/{tid}")
    def original_api_complete_manual_task(request:Request,tid:str,
            payload:ORIGINAL_EDITS.TaskPatchIn):
        return ORIGINAL_EDITS.task_patch(business,current(request)["id"],tid,payload)

    @app.patch("/api/email-outbox/{email_id}")
    def original_api_edit_draft(request:Request,email_id:str,
            payload:ORIGINAL_DRAFT.DraftPatchIn):
        return ORIGINAL_DRAFT.edit(business,current(request)["id"],email_id,payload)

    @app.delete("/api/email-outbox/{email_id}")
    def original_api_delete_draft(request:Request,email_id:str):
        if not formal_writes:
            raise HTTPException(423,"员工 CRM 写入权限未启用")
        return ORIGINAL_DRAFT.delete(business,current(request)["id"],email_id)

    @app.post("/api/email-outbox/{email_id}/rebind-retired-mailbox")
    def original_api_rebind_retired_email(request:Request,email_id:str,
            payload:RETIRED_REBIND.RebindIn):
        # A real signed owner action. It revokes the old approval, freezes
        # the already-present exact personal signature, and NEVER dispatches.
        return RETIRED_REBIND.rebind(
            business,current(request)['id'],email_id,payload)

    @app.get("/api/email-outbox/{email_id}")
    def original_api_employee_own_draft_preview(request:Request,email_id:str):
        with closing(open_business()) as conn:
            return ORIGINAL_DRAFT.preview(conn,current(request)["id"],email_id)

    @app.post("/api/email-outbox/{email_id}/ai-rewrite")
    def owner_ai_review_rewrite(request:Request,email_id:str,payload:dict):
        """Signed employee rewrites only their own unsent mailbox draft.

        This goes through the SAME safe rewriter as Alex's legacy route,
        but never delegates access to the unscoped legacy API.
        """
        uid=current(request)["id"]
        if not formal_writes:
            raise HTTPException(423,"员工 CRM 写入权限未启用")
        import email_review_rewrite_service as REWRITE
        from router_email import AIRewriteIn
        try:
            entry=AIRewriteIn.model_validate(payload)
        except Exception:
            raise HTTPException(422,"AI 重写请求参数不合法")
        with closing(sqlite3.connect(str(business),timeout=15)) as conn:
            conn.row_factory=sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=10000")
            ORIGINAL_DRAFT._mine(conn,uid,email_id)
            try:
                result=REWRITE.rewrite(
                    conn,email_id,actor=uid,
                    expected_hash=entry.expected_content_hash,
                    request_id=entry.request_id,
                    guidance=entry.guidance)
            except REWRITE.RewriteError as exc:
                raise HTTPException(409,str(exc)) from exc
            result["item"]=ORIGINAL_DRAFT.preview(conn,uid,result["new_id"])
            return result

    @app.get("/api/email-outbox/{email_id}/next-local-send-time")
    def original_api_employee_next_local_time(request:Request,email_id:str):
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            return ORIGINAL_DRAFT.suggest_local_time(conn,uid,email_id)

    @app.post("/api/email-outbox/{email_id}/refresh-local-send-time")
    def original_api_employee_refresh_local_time(request:Request,email_id:str,
            payload:ORIGINAL_DRAFT.ApprovalIn):
        return ORIGINAL_DRAFT.refresh_local_time(
            business,current(request)["id"],email_id,payload.expected_content_hash)

    @app.post("/api/email-outbox/{email_id}/revoke-approval")
    def original_api_revoke_draft(request:Request,email_id:str,
            payload:ORIGINAL_DRAFT.RevokeIn):
        return ORIGINAL_DRAFT.revoke(business,current(request)["id"],email_id,payload)

    @app.post("/api/email-outbox/{email_id}/approve")
    def original_api_approve_draft(request:Request,email_id:str,
            payload:ORIGINAL_DRAFT.ApprovalIn):
        return ORIGINAL_DRAFT.approve(business,current(request)["id"],email_id,payload)

    @app.post("/api/email-outbox/{email_id}/approve-and-schedule")
    def original_api_approve_and_schedule(request:Request,email_id:str,
            payload:ORIGINAL_DRAFT.ApprovalIn):
        if not formal_writes: raise HTTPException(405,"员工审批权限尚未启用")
        import multi_sales_one_click_schedule as ONE_CLICK
        return ONE_CLICK.submit(business,current(request)["id"],email_id,payload)

    @app.get("/api/email-outbox/{email_id}/approval-preflight")
    def original_api_personal_approval_preflight(request:Request,email_id:str,
              expected_content_hash:str=""):
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            return APPROVAL_CHECK.inspect(conn,uid,email_id,
                                          expected_content_hash=expected_content_hash)

    @app.get("/api/email-outbox/{email_id}/content-review")
    def original_api_personal_content_review(request:Request,email_id:str,
               expected_content_hash:str=""):
        with closing(open_business()) as conn:
            return EMPLOYEE_CONTENT_REVIEW.inspect(
                conn,current(request)["id"],email_id,expected_content_hash)

    @app.post("/api/email-outbox/{email_id}/content-review")
    def original_api_personal_content_review_decision(request:Request,email_id:str,
               payload:EMPLOYEE_CONTENT_REVIEW.ContentReviewIn):
        return EMPLOYEE_CONTENT_REVIEW.decide(
            business,current(request)["id"],email_id,payload)

    @app.get("/api/email-outbox/{email_id}/personal-trial-readiness")
    def original_api_personal_trial_readiness(request:Request,email_id:str,
              expected_content_hash:str=""):
        # M6-56: read-only preflight for one employee-owned message; no
        # approved/scheduled transition even if transport switches are set.
        import multi_sales_personal_trial_m656 as TRIAL
        with closing(open_business()) as conn:
            return TRIAL.inspect(conn,current(request)["id"],email_id,
                                 expected_content_hash=expected_content_hash)

    @app.post("/api/email-outbox/{email_id}/prepare-personal-handoff")
    def original_prepare_personal_handoff(request:Request,email_id:str,
                                          expected_content_hash:str=""):
        # Local intent only: no 4193 queue call and no outbound side effect.
        import multi_sales_personal_writer_m651 as WRITER
        return WRITER.prepare_handoff(business,current(request)["id"],
                                      email_id,expected_content_hash)

    @app.post("/api/email-outbox/{email_id}/dispatch-personal-handoff")
    def original_dispatch_personal_handoff(request:Request,email_id:str):
        # Human-signed original CRM route, no background automatic dispatch.
        import multi_sales_personal_handoff_live_m652 as HANDOFF
        return HANDOFF.dispatch_once(business,current(request)["id"],email_id)

    @app.post("/api/email-outbox/{email_id}/reconcile-personal-handoff")
    def original_reconcile_personal_handoff(request:Request,email_id:str):
        # A second call to reconcile NEVER posts to an email queue.
        import multi_sales_personal_handoff_live_m652 as HANDOFF
        return HANDOFF.reconcile(business,current(request)["id"],email_id)

    @app.post("/api/email-outbox/{email_id}/rearm-personal-handoff")
    def original_rearm_personal_handoff(request:Request,email_id:str,
                                         payload:VerifiedHandoffRearmIn):
        # Explicit owner-only recovery after signed v2 absence proof; never
        # dispatches any physical mail. Another owner click schedules later.
        import multi_sales_personal_handoff_live_m652 as HANDOFF
        return HANDOFF.rearm_after_verified_absence(
            business,current(request)["id"],email_id,
            payload.expected_content_hash,
            confirmed_by_owner=payload.confirmed_by_owner)

    @app.post("/api/email-outbox/{email_id}/reconcile-personal-delivery")
    def original_reconcile_personal_delivery(request:Request,email_id:str):
        import multi_sales_personal_delivery_writer_m653 as DELIVERY
        return DELIVERY.reconcile(business,current(request)["id"],email_id)

    @app.post("/api/email-outbox/{email_id}/cancel-personal-delivery")
    def original_cancel_personal_delivery(request:Request,email_id:str):
        import multi_sales_personal_delivery_writer_m653 as DELIVERY
        return DELIVERY.cancel_once(business,current(request)["id"],email_id)

    @app.post("/api/email-outbox/{email_id}/send-personal-immediate")
    def original_send_personal_immediate(request:Request,email_id:str,
                                         expected_content_hash:str):
        import multi_sales_personal_immediate_m700 as IMMEDIATE
        return IMMEDIATE.send_once(business,current(request)["id"],email_id,
                                   expected_content_hash)

    @app.post("/api/email-outbox/{email_id}/reconcile-personal-immediate")
    def original_reconcile_personal_immediate(request:Request,email_id:str):
        import multi_sales_personal_immediate_m700 as IMMEDIATE
        return IMMEDIATE.reconcile(business,current(request)["id"],email_id)

    @app.get("/api/email-outbox/{email_id}/dispatch-dry-run")
    def original_personal_dispatch_dry_run(request:Request,email_id:str,
                                           mode:str="schedule"):
        with closing(open_business()) as conn:
            return PERSONAL_DISPATCH.inspect(conn,current(request)["id"],
                                              email_id,mode)

    @app.get("/api/email-outbox/{email_id}/mailbox-receipt")
    def original_personal_mailbox_receipt(request:Request,email_id:str):
        """Private read-only reconciliation, even with Iris outbound OFF."""
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            try:return PERSONAL_JOB_CLIENT.read(conn,uid,email_id)
            except PERSONAL_JOB_CLIENT.PrivateJobReadError as exc:
                raise HTTPException(404,str(exc)) from exc

    @app.post("/api/email-attachments/upload")
    async def original_api_upload_personal_attachment(request:Request):
        return await PERSONAL_FILES.upload(request,current(request)["id"])

    @app.get("/api/email-outbox/{email_id}/attachments/{attachment_index}")
    def original_api_preview_personal_attachment(request:Request,email_id:str,
                                                  attachment_index:int):
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            draft,_=ORIGINAL_DRAFT._mine(conn,uid,email_id)
            try:items=json.loads(draft.get("attachments_json") or "[]")
            except (TypeError,ValueError):raise HTTPException(409,"无效附件列表")
            if not 0<=attachment_index<len(items):raise HTTPException(404,"附件不存在")
            return PERSONAL_FILES.preview(uid,items[attachment_index])

    @app.get("/api/intake/preview")
    def original_api_customer_intake_preview(request:Request,website:str="",name:str=""):
        actor=current(request)
        values=INTAKE.cleaned(INTAKE.Lead(company_name=name,website=website))
        with closing(open_business()) as conn:
            OWN.verified_user(conn,actor["id"],external_actor=actor)
            duplicate=INTAKE.customer_match(conn,values)
        return {"ok":True,"domain":values["domain"],"name":values["name"],
                "existing_customer_id":duplicate,"website_fetched":False,
                "name_verified":False}

    @app.get("/styles.css")
    def original_styles():
        return FileResponse(WEB/"styles.css",media_type="text/css")

    @app.get("/knowledge.css")
    def canonical_knowledge_styles(request:Request):
        current(request)
        return FileResponse(WEB/"knowledge.css",media_type="text/css")

    @app.get("/favicon.svg")
    def canonical_favicon(request:Request):
        current(request)
        return FileResponse(WEB/"favicon.svg",media_type="image/svg+xml")

    @app.get("/icon-192.png")
    def canonical_app_icon(request:Request):
        current(request)
        return FileResponse(WEB/"icon-192.png",media_type="image/png")

    @app.get("/manifest.webmanifest")
    def canonical_app_manifest(request:Request):
        current(request)
        return FileResponse(WEB/"manifest.webmanifest",
                            media_type="application/manifest+json")

    @app.get("/employee-original.js")
    def original_customers_readonly_script():
        return FileResponse(WEB/"employee_original_customers.js",
                            media_type="text/javascript")

    @app.get("/employee-original.css")
    def original_customers_readonly_styles():
        return FileResponse(WEB/"employee_original_customers.css",
                            media_type="text/css")

    @app.get("/workspace.js")
    def js():
        return FileResponse(WEB/"pilot_workspace.js",media_type="text/javascript")

    @app.get("/workspace.css")
    def css():
        return FileResponse(WEB/"pilot_workspace.css",media_type="text/css")

    @app.get("/api/session/me")
    def me(request:Request):
        actor=current(request)
        return {"ok":True,"user":{k:actor[k] for k in
                 ("id","username","display_name","role")},
                "multi_user_enabled":True,"live_business_data":True,
                "read_only":not formal_writes,"business_write":formal_writes,
                "email_send":False,"whatsapp_send":False}

    @app.get("/api/employee-workspace/summary")
    def summary(request:Request):
        actor=current(request)
        with closing(open_business()) as conn:
            result=OWN.overview(conn,actor["id"],external_actor=actor)
        result.update(trial=False,mode="live_company_readonly",live_business_data=True)
        if formal_writes:
            result["mode"]="formal_scoped_business_writes"
            result["permissions"].update(create_customer=True,edit_customer=True,
                create_contact=True,register_quote=True,manage_own_tasks=True)
        return result

    @app.get("/api/employee-workspace/directory")
    def directory(request:Request,limit:int=100,offset:int=0):
        actor=current(request)
        with closing(open_business()) as conn:
            return OWN.directory(conn,actor["id"],limit=limit,offset=offset,
                                 external_actor=actor)

    @app.get("/api/employee-workspace/intake/capabilities")
    def employee_intake_capabilities(request:Request):
        current(request)
        return {"ok":True,"source":"original_customer_intake",
            "create_customer":formal_writes,"preview":True,
            "company_shared_read":True,
            "owner_rule":"authenticated_creator","sending":False}

    @app.post("/api/intake/quick")
    def employee_quick_customer(request:Request,payload:INTAKE.Lead):
        return BUSINESS.quick_customer(business,current(request)["id"],payload)

    @app.get("/api/employee-workspace/channels")
    def employee_channel_readiness(request:Request):
        return CHANNELS.readiness(business,current(request)["id"])

    @app.get("/api/employee-workspace/ai-draft-readiness")
    def employee_ai_draft_readiness(request:Request):
        uid=current(request)["id"]
        with closing(open_business()) as conn:
            return EMPLOYEE_ONBOARDING.inspect(conn,uid,database=business)

    @app.get("/api/employee-workspace/channels/email/connection")
    def employee_email_connection(request:Request):
        return CHANNELS.mailbox_connection(business,current(request)["id"])

    @app.get("/api/employee-workspace/channels/email/inbox-preview")
    def employee_inbox_preview(request:Request,limit:int=10):
        return CHANNELS.inbox_headers(business,current(request)["id"],limit)

    @app.post("/api/employee-workspace/channels/email/prepare")
    def employee_prepare_email(request:Request):
        return CHANNELS.prepare_email(business,current(request)["id"])

    @app.post("/api/employee-workspace/channels/email/connect")
    def employee_connect_email(request:Request,payload:CHANNELS.EmailBridgeConnectIn):
        return CHANNELS.connect_email_bridge(business,current(request)["id"],payload)

    @app.post("/api/employee-workspace/channels/email/disconnect")
    def employee_disconnect_email(request:Request):
        return CHANNELS.disconnect_email_bridge(business,current(request)["id"])

    @app.post("/api/employee-workspace/channels/email/reconnect-request")
    def employee_request_email_reconnect(request:Request):
        return CHANNELS.request_email_reconnect(business,current(request)["id"])

    @app.post("/api/employee-workspace/channels/email/signature")
    def employee_save_signature(request:Request,payload:CHANNELS.SignatureIn):
        return CHANNELS.signature(business,current(request)["id"],payload)

    @app.post("/api/employee-workspace/channels/whatsapp/stage")
    def employee_stage_whatsapp(request:Request,payload:CHANNELS.WAStageIn):
        return CHANNELS.stage_whatsapp(business,current(request)["id"],payload)

    @app.get("/api/employee-workspace/channels/whatsapp/connection")
    def employee_whatsapp_connection(request:Request):
        return CHANNELS.whatsapp_connection(business,current(request)["id"])

    @app.patch("/api/employee-workspace/customers/{customer_id}")
    def employee_edit_customer(request:Request,customer_id:str,payload:BUSINESS.CustomerEdit):
        return BUSINESS.edit_customer(business,current(request)["id"],customer_id,payload)

    @app.post("/api/employee-workspace/customers/{customer_id}/contacts")
    def employee_add_contact(request:Request,customer_id:str,payload:BUSINESS.ContactCreate):
        return BUSINESS.add_contact(business,current(request)["id"],customer_id,payload)

    @app.post("/api/employee-workspace/customers/{customer_id}/quotes")
    def employee_add_quote(request:Request,customer_id:str,payload:BUSINESS.QuoteCreate):
        return BUSINESS.add_quote(business,current(request)["id"],customer_id,payload)

    @app.post("/api/employee-workspace/customers/{customer_id}/card-application-evidence")
    def employee_card_application_evidence(request:Request,customer_id:str,
            payload:OWNER_CARD.CardApplicationIn):
        if not formal_writes:
            raise HTTPException(423,"员工CRM写入权限未启用")
        return OWNER_CARD.attest_and_prepare(
            business,current(request)["id"],customer_id,payload)

    @app.post("/api/employee-workspace/customers/{customer_id}/tasks")
    def employee_add_task(request:Request,customer_id:str,payload:BUSINESS.TaskCreate):
        return BUSINESS.add_task(business,current(request)["id"],customer_id,payload)

    @app.post("/api/employee-workspace/tasks/{task_id}/complete")
    def employee_complete_task(request:Request,task_id:str):
        return BUSINESS.complete_task(business,current(request)["id"],task_id)

    @app.patch("/api/employee-workspace/tasks/{task_id}/reschedule")
    def employee_reschedule_task(request:Request,task_id:str,payload:BUSINESS.TaskReschedule):
        return BUSINESS.reschedule_task(business,current(request)["id"],task_id,payload)

    @app.get("/api/employee-workspace/workday/tasks")
    def employee_tasks(request:Request,status:str="open",limit:int=80,offset:int=0):
        with closing(open_business()) as conn:
            return OPERATIONS.tasks(conn,current(request)["id"],status=status,
                                    limit=limit,offset=offset)

    @app.get("/api/employee-workspace/prospects/list")
    def employee_prospects(request:Request,status:str="all",limit:int=50,offset:int=0,q:str=""):
        with closing(open_business()) as conn:
            return OPERATIONS.prospects(conn,current(request)["id"],status=status,
                                        limit=limit,offset=offset,q=q)

    @app.get("/api/employee-workspace/notifications/list")
    def employee_notifications(request:Request,limit:int=60,offset:int=0):
        with closing(open_business()) as conn:
            return OPERATIONS.notifications(conn,current(request)["id"],
                                            limit=limit,offset=offset)

    @app.get("/api/employee-workspace/board/stats")
    def employee_dashboard(request:Request):
        with closing(open_business()) as conn:
            return OPERATIONS.dashboard(conn,current(request)["id"])

    @app.get("/api/employee-workspace/intake/preview")
    def employee_intake_preview(request:Request,website:str="",name:str=""):
        actor=current(request)
        values=INTAKE.cleaned(INTAKE.Lead(company_name=name,website=website))
        with closing(open_business()) as conn:
            OWN.verified_user(conn,actor["id"],external_actor=actor)
            duplicate=INTAKE.customer_match(conn,values)
        return {"ok":True,"domain":values["domain"],"name":values["name"],
                "existing_customer_id":duplicate,
                "website_fetched":False,"name_verified":False}


    @app.get("/api/employee-workspace/accounts")
    def accounts(request:Request):
        uid=current(request)["id"]
        with closing(sqlite3.connect(identity.as_uri()+"?mode=ro",
                                     uri=True,timeout=5)) as conn:
            conn.row_factory=sqlite3.Row
            items=[dict(r) for r in conn.execute(
                """SELECT a.channel,a.address_normalized AS address,
                          a.verification_status,a.enabled
                   FROM channel_accounts a
                   JOIN user_channel_bindings b ON b.account_id=a.id
                   WHERE b.user_id=? AND b.active=1
                   AND a.company_id='LANJING'
                   ORDER BY a.channel,a.address_normalized""",(uid,))]
        return {"ok":True,"accounts":items,"read_only":True}

    @app.get("/api/employee-workspace/customers/{customer_id}/detail")
    def detail(request:Request,customer_id:str):
        actor=current(request)
        with closing(open_business()) as conn:
            result=OWN.customer_detail(
                conn,actor["id"],customer_id,external_actor=actor)
        if not result:raise HTTPException(404,"Customer not found")
        return result

    @app.get("/api/employee-workspace/tools/{tool}")
    def original_tools(request:Request,tool:str,limit:int=100,offset:int=0):
        actor=current(request)
        if tool not in ORIGINAL_TOOLS.LABELS:
            raise HTTPException(404,"Unknown original CRM tool")
        with closing(open_business()) as conn:
            # The signed session is mandatory; read projections are company
            # business data only. There is no write/sync/send operation here.
            OWN.verified_user(conn,actor["id"],external_actor=actor)
            return ORIGINAL_TOOLS.read(conn,tool,limit=limit,offset=offset,
                                       user_id=actor["id"])

    @app.get("/api/employee-workspace/{module}")
    def collection(request:Request,module:str,limit:int=100,offset:int=0):
        if module not in MODULES:raise HTTPException(404,"Unsupported module")
        actor=current(request)
        with closing(open_business()) as conn:
            return OWN.collection(conn,actor["id"],module,
                       limit=limit,offset=offset,external_actor=actor)

    return app
