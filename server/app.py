"""客户跟进系统 · FastAPI 后端 (P0, 只读为主)。"""
import os
import sys
import datetime
import json
import re
import sqlite3
from contextlib import closing

from typing import Any, List, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sqlite_connection_policy as SQLITE
import database_access as DB_ACCESS                             # noqa: E402
from db import get_conn, init_db, DB_PATH, IdGen, now_str      # noqa: E402
from importers import common as C                              # noqa: E402
import queries as Q                                            # noqa: E402
import search as S                                             # noqa: E402
import services as SV                                          # noqa: E402
import taxonomy as TAX                                         # noqa: E402
import task_completion_service as TCS                           # noqa: E402
import inbound_reply_task_service as IRT                        # noqa: E402
import email_ai_provider as AIP                                  # noqa: E402
import whatsapp_reply_assist_service as WRAS                    # noqa: E402
import customer_followup_policy_v2_projector as POLICY_V2_PROJECTOR  # noqa: E402
import customer_followup_policy_v2_migration_audit as POLICY_V2_AUDIT  # noqa: E402
import whatsapp_outbox_service as WOS                           # noqa: E402
import reply_draft_context_guard as RDG                         # noqa: E402
from router_company_workspace import router as company_workspace_router # noqa: E402
from router_employee_workspace import router as employee_workspace_router # noqa: E402
from router_staff_admin_m679 import router as staff_admin_router # noqa: E402
import multi_sales_original_customer_page as EMPLOYEE_CUSTOMERS_PAGE  # noqa: E402
from router_views import router as views_router                # noqa: E402
from public_api_docs import router as public_api_docs_router   # noqa: E402
from router_write import router as write_router                # noqa: E402
import customer_manual_event_m704 as MANUAL_EVENTS             # noqa: E402
import communication_record_maintenance as COMM_MAINTENANCE   # noqa: E402
import multi_sales_formal_business as BUSINESS                  # noqa: E402
from router_email import router as email_router                # noqa: E402
from router_email_engagement import router as engagement_router # noqa: E402
from router_ai_writing_v1 import router as ai_writing_router    # noqa: E402
from router_email_address_tools import router as email_address_tools_router # noqa: E402
from router_whatsapp import router as whatsapp_router          # noqa: E402
from router_discovery import router as discovery_router        # noqa: E402
from router_agent_work import router as agent_work_router      # noqa: E402
from router_admin_mail_gate import router as mail_gate_admin_router  # noqa: E402
from router_task_work import router as task_work_router        # noqa: E402
from router_orchestrator import router as orchestrator_router  # noqa: E402
from router_v3 import router as v3_router                            # noqa: E402
from router_daily_acquisition import router as daily_acquisition_router  # noqa: E402
from router_acquisition_supply import router as acquisition_supply_router  # noqa: E402
from router_website import router as website_router              # noqa: E402
from router_push import router as push_router                    # noqa: E402
from router_lanjing import router as lanjing_router               # noqa: E402
from router_customs_radar import router as customs_radar_router   # noqa: E402
from email_outbox_service import backfill_content_hashes       # noqa: E402
import email_result_sync as EMAIL_SYNC                          # noqa: E402
import email_bounce_sync as EMAIL_BOUNCE_SYNC                   # noqa: E402
import email_bounce_recovery_sync as BOUNCE_RECOVERY_SYNC        # noqa: E402
import email_bounce_contact_recovery as BOUNCE_RECOVERY          # noqa: E402
import email_reply_sync as EMAIL_REPLY_SYNC                     # noqa: E402
import multi_sales_inbound_worker as PERSONAL_INBOX              # noqa: E402
import multi_sales_personal_receipt_poller_m654 as PERSONAL_RECEIPTS  # noqa: E402
import email_ai_sync as EMAIL_AI_SYNC                           # noqa: E402
import email_followup_sync as EMAIL_FOLLOWUP_SYNC               # noqa: E402
import whatsapp_result_sync as WHATSAPP_RESULT_SYNC             # noqa: E402
import attention_task_sync as ATTENTION_TASK_SYNC                 # noqa: E402
import agent_work_sync as AGENT_WORK_SYNC                         # noqa: E402
import agent_work_watchdog as AGENT_WORK_WATCHDOG               # noqa: E402
import task_work_sync as TASK_WORK_SYNC                           # noqa: E402
import p1_verification_service as P1VS                            # noqa: E402
import p1_probe_service as P1PROBE                               # noqa: E402
import p1_auto_verification_service as P1_AUTO_VERIFY             # noqa: E402
import p1_user_resolution_service as P1_USER_RESOLUTION           # noqa: E402
import notification_recovery_service as NOTIFICATION_RECOVERY     # noqa: E402
import p1_retry_lifecycle as P1RL                                # noqa: E402
import prospect_discovery_worker as DISCOVERY_WORKER             # noqa: E402
import lanjing_maps_acquisition_worker as LANJING_MAPS_WORKER     # noqa: E402
import worker_orchestrator_service as ORCHESTRATOR                # noqa: E402
import acquisition_report_snapshots as ACQUISITION_REPORTS
import orchestrator_supervisor as ORCHESTRATOR_SUPERVISOR        # noqa: E402
import process_recovery_service as PROCESS_RECOVERY               # noqa: E402
import crm_runtime_control as RUNTIME_CONTROL                      # noqa: E402
import legacy_archive_guard as LEGACY_ARCHIVE                       # noqa: E402
import company_runtime_scope as COMPANY_SCOPE                        # noqa: E402
import sales_auth_context as SALES_AUTH                           # noqa: E402
import multi_sales_service_auth as SERVICE_AUTH                     # noqa: E402
import multi_sales_identity as MULTI_SALES                        # noqa: E402
import multi_sales_api_scope as SALES_SCOPE                        # noqa: E402
import customer_intake as CUSTOMER_INTAKE                           # noqa: E402
import email_signature_service as EMAIL_SIGNATURE                    # noqa: E402
import website_inquiry_sync as WEBSITE_INQUIRY_SYNC               # noqa: E402
import web_push_service as WEB_PUSH                              # noqa: E402
import step5_readonly_recovery_watchdog as STEP5_READONLY_RECOVERY  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
WEB = os.path.join(os.path.dirname(HERE), "web")

app = FastAPI(title="Luoke Customer Timeline", version="0.2.0")


@app.get("/lanjing")
@app.get("/lanjing.html")
def lanjing_workspace_html():
    """Retire the wrongly split Lanjing UI. Use the original full CRM as Lanjing."""
    return RedirectResponse(url="/?view=today",status_code=307,headers={
        "Cache-Control":"no-store",
    })



@app.middleware("http")
async def crm_verified_employee_context(request: Request, call_next):
    """M2 opt-in: require a signed gateway identity on every business API."""
    # Web Push has its own employee-scoped rollout. The trusted 4181 gateway
    # signs each request even while the old global M2 CRUD switch stays off.
    # Research-only commercial review/release ALWAYS requires a verified signed
    # human session even while CRM_MULTI_USER_AUTH stays off; never fall back to
    # an anonymous/default Alex actor.
    research_only_commercial_api = request.url.path.startswith(
        "/api/daily-acquisition/research-only/"
    )
    if (
        (
            (os.environ.get('CRM_WEB_PUSH_SCOPED') == '1' and request.url.path.startswith('/api/push/'))
            or research_only_commercial_api
        )
        and request.method.upper() != 'OPTIONS'
    ):
        try:
            body = await request.body()
            person = SALES_AUTH.get_verified_user(
                request.method, SALES_AUTH.target_from_request(request), body,
                request.headers, str(COMPANY_SCOPE.selected_db()))
        except (SALES_AUTH.IdentityAssertionError, OSError, sqlite3.Error, ValueError):
            return JSONResponse({'detail':'verified CRM employee session required'},
                                status_code=401,headers={'Cache-Control':'no-store'})
        request.state.crm_user_id = person['id']
        request.state.crm_user_role = person['role']
        return await call_next(request)
    ai_writing_signed_api=request.url.path.startswith(
        "/api/employee-workspace/ai-writing/v1/")
    # New cross-system drafting API ALWAYS requires an authenticated CRM
    # employee assertion, even when legacy multi-user authentication is
    # not globally enabled. Never fall back to an anonymous Alex session.
    if ((SALES_AUTH.enabled() or ai_writing_signed_api)
            and (request.url.path.startswith("/api/")
                 or request.url.path=="/employee-workspace")
            and request.url.path not in {"/api/health"}
            and request.method.upper() != "OPTIONS"):
        if request.url.path==SERVICE_AUTH.TARGET:
            try:
                assertion=SERVICE_AUTH.verify(
                    method=request.method,target=SALES_AUTH.target_from_request(request),
                    body=await request.body(),headers=request.headers)
                request.state.crm_service_scope=assertion["scope"]
            except (SERVICE_AUTH.ServiceAssertionError,ValueError):
                return JSONResponse({"detail":"independent service assertion required"},
                                    status_code=401,headers={"Cache-Control":"no-store"})
            return await call_next(request)
        try:
            body = await request.body()
            person = SALES_AUTH.get_verified_user(
                request.method, SALES_AUTH.target_from_request(request), body,
                request.headers, str(COMPANY_SCOPE.selected_db()),
            )
        except (SALES_AUTH.IdentityAssertionError, OSError, sqlite3.Error, ValueError):
            return JSONResponse(
                {"detail": "verified CRM employee session required"},
                status_code=401,
                headers={"Cache-Control": "no-store"},
            )
        request.state.crm_user_id = person["id"]
        request.state.crm_user_role = person["role"]
        # A signed login is not permission to read every company's inbox,
        # global CRM report or confidential employee channel. Never expose
        # the legacy UI's broad GET APIs to a second sales account.
        # Explicitly opt-in the safe workspace before switching on multiuser.
        if request.method.upper() in {"GET","HEAD"}:
            path=request.url.path
            pilot_enabled=(os.environ.get("CRM_EMPLOYEE_WORKSPACE_ENABLED")=="1")
            allowed=(path=="/api/session/me"
                     or ai_writing_signed_api
                     or (pilot_enabled and (
                          path=="/employee-workspace"
                          or path.startswith("/api/employee-workspace/"))))
            if not allowed:
                return JSONResponse(
                    {"detail":"Global CRM read API is not scoped to employee"},
                    status_code=403,headers={"Cache-Control":"no-store"})
        if (os.environ.get("CRM_EMPLOYEE_WORKSPACE_ENABLED")=="1"
                and request.method.upper() in SALES_SCOPE.WRITE_METHODS):
            # M6-22: ONLY original quick intake can be enabled after a
            # separate human-controlled feature switch; all legacy global
            # edits, sync, approvals, AI tasks and dispatch stay blocked.
            create_intake_allowed=(
                request.method.upper()=="POST"
                and (request.url.path=="/api/intake/quick"
                     or re.fullmatch(
                        r"/api/intake/submissions/INT-[a-f0-9]{20}/(?:approve|reject)",
                        request.url.path) is not None)
                and os.environ.get("CRM_MULTI_EMPLOYEE_CUSTOMER_CREATE_ENABLED")=="1"
                and COMPANY_SCOPE.active_company()=="LANJING"
            )
            ai_preview_allowed=(
                request.method.upper()=="POST"
                and re.fullmatch(
                  r"/api/employee-workspace/ai-writing/v1/customers/[^/]+/"
                  r"(?:compose|review)",request.url.path) is not None
                and ((request.url.path.endswith("/compose")
                      and os.environ.get("AI_WRITING_EXTERNAL_AUTHORING_ENABLED")=="1")
                     or (request.url.path.endswith("/review")
                      and os.environ.get("AI_WRITING_EXTERNAL_REVIEW_ENABLED")=="1")))
            # Engagement writes use the same signed-employee owner check
            # below; they never dispatch mail or certify a buyer response.
            engagement_action_allowed=(
                request.method.upper()=="POST"
                and re.fullmatch(
                  r"/api/employee-workspace/engagement/v1/(?:emails/[^/]+/(?:prepare|revoke)|contacts/[^/]+/permission)",
                  request.url.path) is not None)
            if not (create_intake_allowed or ai_preview_allowed or engagement_action_allowed):
                return JSONResponse(
                    {"detail":"Employee workspace write not enabled or reviewed"},
                    status_code=423,headers={"Cache-Control":"no-store"})
        if request.method.upper() in SALES_SCOPE.WRITE_METHODS:
            try:
                # Authorization uses resolved server routes and read-only SQL;
                # no business mutation occurs before this ownership check.
                with closing(DB_ACCESS.open_readonly(COMPANY_SCOPE.selected_db(), timeout=6)) as scope_conn:
                    request.state.crm_write_scope=SALES_SCOPE.authorize_http(
                        scope_conn,request,actor_id=person["id"],role=person["role"])
            except (SALES_SCOPE.ScopeViolation,sqlite3.Error,DB_ACCESS.DBError,ValueError):
                return JSONResponse(
                    {"detail":"employee is not authorized to modify this resource"},
                    status_code=403,headers={"Cache-Control":"no-store"})
    return await call_next(request)


@app.get("/api/internal/multi-sales/inbox-status")
def internal_lanjing_inbox_status(request:Request):
    """Authenticated service ONLY; no customer details, no write or dispatch."""
    if (not SERVICE_AUTH.enabled()
            or getattr(request.state,"crm_service_scope",None)!="inbox.monitor.read"):
        raise HTTPException(status_code=403,detail="independent service identity required")
    with closing(DB_ACCESS.open_readonly(COMPANY_SCOPE.selected_db(), timeout=5)) as conn:
        counts={
            "pending_suspended_email_reviews":conn.execute(
                "SELECT count(*) FROM email_suspended_outbox_reviews WHERE review_state='needs_review'").fetchone()[0],
            "personal_inbox_review_pending":conn.execute(
                "SELECT count(*) FROM email_account_inbound_review WHERE status='needs_review'").fetchone()[0],
            "active_mailbox_sync_leases":conn.execute(
                "SELECT count(*) FROM email_account_sync_leases WHERE lease_token IS NOT NULL").fetchone()[0],
        }
    return {"ok":True,"service_scope":"inbox.monitor.read","counts":counts}


@app.get("/api/session/me")
def crm_session_identity(request: Request):
    """Current operator and non-secret personal email/WA binding state."""
    if SALES_AUTH.enabled():
        user_id = getattr(request.state, "crm_user_id", None)
        if not user_id:
            raise HTTPException(status_code=401, detail="verified CRM employee session required")
    else:
        user_id = MULTI_SALES.ALEX_ID
    person = SALES_AUTH.lookup_user(str(COMPANY_SCOPE.selected_db()), user_id=user_id)
    if not person or person["status"] != "active":
        raise HTTPException(status_code=401, detail="CRM employee not active")
    with closing(DB_ACCESS.open_readonly(COMPANY_SCOPE.selected_db(), timeout=5, rows=True)) as conn:
        channels = [dict(r) for r in conn.execute(
            """SELECT c.id,c.channel,c.address_normalized,c.verification_status,
                      c.health_status,c.enabled,b.is_default
               FROM channel_accounts c JOIN user_channel_bindings b ON b.account_id=c.id
               WHERE b.user_id=? AND b.active=1 ORDER BY c.channel,c.id""",
            (user_id,),
        )]
    import multi_sales_email_policy as MULTI_EMAIL
    personal_email_signature_enabled = bool(
        SALES_AUTH.enabled()
        or (
            getattr(request.state, "crm_native_signed_admin", False)
            and MULTI_EMAIL.native_employee_drafts_enabled()
            and os.environ.get("LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED") == "1"
            and os.environ.get("LANJING_4193_STEP4_UNIFIED_CLIENT_ENABLED") == "1"
            and any(
                c.get("channel") == "email"
                and c.get("verification_status") == "verified"
                and c.get("enabled")
                for c in channels
            )
        )
    )
    return {"user": person, "channels": channels,
            "multi_user_enabled": bool(SALES_AUTH.enabled()),
            "personal_email_signature_enabled": personal_email_signature_enabled}


@app.middleware("http")
async def lanjing_outbound_and_recovery_guard(request: Request, call_next):
    """Protect actual dispatch and auto-recovery until Lanjing transport acceptance."""
    reason = COMPANY_SCOPE.block_request(request.method, request.url.path)
    if reason:
        return JSONResponse(
            {"ok":False, "error":reason, "company_id":"LANJING",
             "message":"澜晶当前为安全筹备模式，可研究、建立客户和审批草稿；真实发送与自动开发待验收后启用。"},
            status_code=423,
            headers={"Cache-Control":"no-store"},
        )
    return await call_next(request)


@app.middleware("http")
async def luoke_archive_http_guard(request: Request, call_next):
    """Freeze ALL Luoke API mutations regardless of user/session/scheduler."""
    if (LEGACY_ARCHIVE.is_frozen(DB_PATH)
            and request.method.upper() in LEGACY_ARCHIVE.BLOCKED_METHODS
            and not (request.method.upper() == "POST"
                     and (request.url.path in {
                         "/api/lanjing/accounts",
                         "/api/lanjing/accounts/batch-preview",
                         "/api/lanjing/accounts/batch-import",
                         "/api/lanjing/prospects",
                         "/api/lanjing/first-touch-drafts",
                     } or (request.url.path.startswith("/api/lanjing/prospects/") and request.url.path.endswith("/evaluate")) or (request.url.path.startswith("/api/lanjing/first-touch-drafts/")
                           and request.url.path.endswith("/review"))))):
        return JSONResponse(
            {"ok": False, "error": LEGACY_ARCHIVE.LOCK_REASON,
             "company_id": "LUOKE", "read_only": True,
             "message": "洛可已永久封存；请切换至澜晶独立 CRM 工作区。"},
            status_code=423,
            headers={"Cache-Control": "no-store"},
        )
    return await call_next(request)


@app.middleware("http")
async def no_cache_web_shell(request: Request, call_next):
    """Prevent mobile browsers from keeping an old CRM shell/JS in memory cache.

    The app intentionally has no background page polling.  When UI refresh behavior is
    fixed, clients must receive the new shell immediately instead of reusing a stale
    app.js that may still contain an older timer implementation.
    """
    response = await call_next(request)
    if request.url.path in {"/", "/index.html", "/app.js", "/promotion_ledger.js", "/customs_radar.js", "/styles.css", "/sw.js", "/manifest.webmanifest"}:
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response

# Compress large JS/CSS bundles and JSON list payloads (>= 1 KB) over public tunnels.
app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=5)

# The local WhatsApp extension imports read-only history from its extension origin.
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"^(chrome|edge)-extension://[a-p]{32}$",
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type"],
)

# 新读接口（看板/工作台/检索/台账…）与写接口（核验/报价/合并/批量字段…）
# 必须在 mount("/") 之前注册，否则会被 StaticFiles 抢先吃掉。
app.include_router(company_workspace_router)
app.include_router(employee_workspace_router)
app.include_router(staff_admin_router)
app.include_router(views_router)
app.include_router(public_api_docs_router)
app.include_router(write_router)
app.include_router(CUSTOMER_INTAKE.router)
app.include_router(email_router)
app.include_router(engagement_router)
app.include_router(ai_writing_router)
app.include_router(email_address_tools_router)
app.include_router(whatsapp_router)
app.include_router(discovery_router)
app.include_router(agent_work_router)
app.include_router(mail_gate_admin_router)
app.include_router(task_work_router)
app.include_router(orchestrator_router)
app.include_router(v3_router)
app.include_router(daily_acquisition_router)
app.include_router(acquisition_supply_router)
app.include_router(website_router)
app.include_router(push_router)
app.include_router(lanjing_router)
app.include_router(customs_radar_router)


def rows(cur):
    return [dict(r) for r in cur.fetchall()]


def _start_background_workers():
    """Start exactly one maintenance ownership model.

    Unified Orchestrator suppresses overlapping legacy maintenance loops.
    Email transport result reconciliation is an explicit safe exception: the
    durable SMTP job state needs sub-minute polling, independently of the
    much slower full orchestrator cadence. Its batch lock prevents overlap.
    """
    started = []
    suppressed = []
    overlapping = (
        ("email_result_sync", EMAIL_SYNC),
        ("email_bounce_sync", EMAIL_BOUNCE_SYNC),
        ("email_reply_sync", EMAIL_REPLY_SYNC),
        ("whatsapp_result_sync", WHATSAPP_RESULT_SYNC),
        ("attention_task_sync", ATTENTION_TASK_SYNC),
        ("p1_auto_verification", P1_AUTO_VERIFY),
        ("notification_recovery", NOTIFICATION_RECOVERY),
        ("prospect_agent_sync", AGENT_WORK_SYNC),
        ("general_task_sync", TASK_WORK_SYNC),
    )
    if ORCHESTRATOR.BACKGROUND_ENABLED:
        suppressed = [name for name, _ in overlapping]
        ORCHESTRATOR.start()
        started.append("worker_orchestrator")
        EMAIL_SYNC.start()
        started.append("email_result_sync")
    else:
        for name, module in overlapping:
            module.start()
            started.append(name)

    for name, module in (
        ("email_ai_sync", EMAIL_AI_SYNC),
        ("email_followup_sync", EMAIL_FOLLOWUP_SYNC),
        ("agent_work_watchdog", AGENT_WORK_WATCHDOG),
        ("orchestrator_supervisor", ORCHESTRATOR_SUPERVISOR),
        ("prospect_discovery_worker", DISCOVERY_WORKER),
        ("lanjing_maps_acquisition_worker", LANJING_MAPS_WORKER),
        ("website_inquiry_sync", WEBSITE_INQUIRY_SYNC),
        ("email_bounce_contact_recovery", BOUNCE_RECOVERY_SYNC),
        ("web_push", WEB_PUSH),
    ):
        module.start()
        started.append(name)
    if ACQUISITION_REPORTS.start():
        started.append("acquisition_report_snapshots")
    if PERSONAL_INBOX.start():
        started.append("personal_email_inbound")
    if PERSONAL_RECEIPTS.start(COMPANY_SCOPE.selected_db()):
        started.append("iris_receipt_only_m654")
    return {
        "mode": "orchestrator" if ORCHESTRATOR.BACKGROUND_ENABLED else "legacy",
        "started": started,
        "suppressed": suppressed,
    }


def _start_cutover_passive_workers():
    """Authorized inbound-only workers; never activate outbound/proactive AI."""
    EMAIL_REPLY_SYNC.start()
    EMAIL_BOUNCE_SYNC.start()
    PERSONAL_INBOX.start()
    PERSONAL_RECEIPTS.start(COMPANY_SCOPE.selected_db())
    WEBSITE_INQUIRY_SYNC.start()
    if EMAIL_AI_SYNC.lanjing_inbound_authorized():
        EMAIL_AI_SYNC.start()


def _stop_background_workers():
    ACQUISITION_REPORTS.stop()
    PERSONAL_INBOX.stop()
    PERSONAL_RECEIPTS.stop()
    ORCHESTRATOR.stop()
    for module in (
        EMAIL_SYNC,
        EMAIL_BOUNCE_SYNC,
        EMAIL_REPLY_SYNC,
        WHATSAPP_RESULT_SYNC,
        ATTENTION_TASK_SYNC,
        P1_AUTO_VERIFY,
        NOTIFICATION_RECOVERY,
        AGENT_WORK_SYNC,
        TASK_WORK_SYNC,
        EMAIL_AI_SYNC,
        EMAIL_FOLLOWUP_SYNC,
        AGENT_WORK_WATCHDOG,
        ORCHESTRATOR_SUPERVISOR,
        DISCOVERY_WORKER,
        LANJING_MAPS_WORKER,
        WEBSITE_INQUIRY_SYNC,
        BOUNCE_RECOVERY_SYNC,
        WEB_PUSH,
        STEP5_READONLY_RECOVERY,
    ):
        module.stop()


@app.on_event("startup")
def _startup():
    COMPANY_SCOPE.assert_scoped_runtime()
    from database_engine_config import selected_engine
    pg_mode = selected_engine() == "postgresql"
    if not pg_mode and LEGACY_ARCHIVE.is_frozen(DB_PATH):
        print("[startup] LUOKE ARCHIVED; all schema writes and worker loops skipped")
        # Do not run migrate/init_db/reconciliation/startup recovery on archived DB.
        return
    if not pg_mode:
        import sqlite_performance_monitor as DB_METRICS
        DB_METRICS.start_reporter(DB_PATH)
    conn = get_conn()
    # 现有表必须先补列，再执行 schema.sql 中引用新列的索引；全新库则由 init_db 一次创建。
    try:
        from migrate import ensure_wanted_columns, backfill_task_rule_schema
        ensure_wanted_columns(conn)
        conn.commit()
        init_db(conn)
        if COMPANY_SCOPE.active_company()=="LANJING":
            import procurement_schedule_policy as PROCUREMENT_SCHED
            with PROCUREMENT_SCHED.worker_lock(conn) as acquired:
                if acquired:
                    recovered=PROCUREMENT_SCHED.recover_interrupted(conn)
                    conn.commit()
                    if recovered:print("[startup] procurement research recovered:",recovered)
        signature_settings = EMAIL_SIGNATURE.load_runtime(conn)
        print(
            "[startup] email signature:",
            signature_settings.get("company_id"),
            "version",
            signature_settings.get("version"),
        )
        moved_classifier_versions = backfill_task_rule_schema(conn)
        if moved_classifier_versions:
            print(
                "[startup] task-rule schema: moved",
                moved_classifier_versions,
                "classifier versions to inference_rule_version",
            )
        backfill_content_hashes(conn)
        if RUNTIME_CONTROL.automation_enabled():
            reconcile = RDG.reconcile_all_stale_reply_contexts(conn)
            if any(reconcile.get(k) for k in (
                "staleEmailAssists", "staleWhatsAppAssists", "emailDraftsCancelled",
                "whatsappDraftsCancelled", "whatsappCancellationRequested", "needsAttention",
            )):
                print("[startup] reply-context reconcile:", reconcile)
            followup_reconcile = IRT.reconcile_all_invalidated_no_reply_followups(conn)
            if followup_reconcile.get("closed") or followup_reconcile.get("blockedRunning"):
                print("[startup] no-reply follow-up reconcile:", followup_reconcile)
            reply_review_reconcile = IRT.reconcile_all_reply_review_tasks(conn)
            if reply_review_reconcile.get("created") or reply_review_reconcile.get("updated") or reply_review_reconcile.get("closed"):
                print("[startup] reply-review reconcile:", reply_review_reconcile)
            attention_reconcile = ATTENTION_TASK_SYNC.reconcile(conn)
            if attention_reconcile.get("created") or attention_reconcile.get("closed"):
                print("[startup] attention-task reconcile:", attention_reconcile)
        else:
            print("[startup] CRM automation paused by operator; proactive startup reconciliation skipped")
        conn.commit()
    except Exception as e:                       # 迁移失败不阻塞启动
        print("[startup] migrate skipped:", e)
    conn.close()
    STEP5_READONLY_RECOVERY.start()
    if COMPANY_SCOPE.cutover_safe_mode():
        print("[startup] LANJING original CRM interface active; outbound and proactive workers locked")
        # Passive official website inquiry intake is safe while SMTP/WA and
        # automated prospecting stay disabled. New inquiries appear in Today.
        _start_cutover_passive_workers()
        print("[startup] LANJING website inquiry passive sync =", WEBSITE_INQUIRY_SYNC.status()["enabled"])
        return
    if (COMPANY_SCOPE.active_company() == "LANJING"
            and os.environ.get("CRM_LANJING_PROACTIVE_WORKERS_READY") != "1"):
        print("[startup] LANJING production email enabled; proactive workers remain independently paused")
        _start_cutover_passive_workers()
        return
    _start_background_workers()
    PROCESS_RECOVERY.mark_startup()


@app.get("/api/email-bounce-contact-recovery")
def email_bounce_contact_recovery_status():
    conn = get_conn()
    try:
        return {**BOUNCE_RECOVERY.summary(conn), "worker": BOUNCE_RECOVERY_SYNC.status()}
    finally:
        conn.close()


@app.post("/api/email-bounce-contact-recovery/resume")
def resume_email_bounce_contact_recovery():
    if COMPANY_SCOPE.active_company() != "LANJING":
        raise HTTPException(403, "仅澜晶工作区允许恢复联系人研究")
    if not RUNTIME_CONTROL.automation_enabled():
        raise HTTPException(409, "CRM 自动化已暂停，请先恢复自动化")
    conn = get_conn()
    try:
        result = BOUNCE_RECOVERY.resume_after_provider_recovery(conn)
        conn.commit()
        return result
    finally:
        conn.close()


class BounceStoredContactPrepareIn(BaseModel):
    contact_id: str


@app.post("/api/email-bounce-contact-recovery/{recovery_id}/prepare")
def prepare_bounce_stored_contact(recovery_id: str, payload: BounceStoredContactPrepareIn):
    """Queue one unapproved draft, using an operator-selected official contact.

    The HTTP request performs neither a website search nor an email send.
    Ordinary CRM Worker later rechecks the original hard restrictions.
    """
    if COMPANY_SCOPE.active_company() != "LANJING":
        raise HTTPException(403, "仅澜晶工作区允许退信联系人复核")
    if not RUNTIME_CONTROL.automation_enabled():
        raise HTTPException(409, "CRM 自动化已暂停，不能排队草稿准备")
    conn = get_conn()
    try:
        try:
            result = BOUNCE_RECOVERY.queue_reviewed_contact_draft(
                conn, recovery_id, payload.contact_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        conn.commit()
        return result
    finally:
        conn.close()


@app.on_event("shutdown")
def _shutdown():
    import sqlite_performance_monitor as DB_METRICS
    DB_METRICS.stop_reporter()
    _stop_background_workers()
    PROCESS_RECOVERY.mark_shutdown()


class RuntimeControlIn(BaseModel):
    automation_enabled: bool


@app.get("/api/runtime-control")
def runtime_control_status():
    acquisition_thread = DISCOVERY_WORKER.status()
    orchestrator_running = bool(
        getattr(ORCHESTRATOR, "_thread", None)
        and ORCHESTRATOR._thread.is_alive()
    )
    proactive_configured = (
        COMPANY_SCOPE.active_company() == "LANJING"
        and os.environ.get("CRM_LANJING_PROACTIVE_WORKERS_READY") == "1"
    )
    proactive_running = bool(
        proactive_configured and ORCHESTRATOR.BACKGROUND_ENABLED
        and orchestrator_running and acquisition_thread.get("thread_alive")
    )
    return {
        "ok": True,
        "archive": LEGACY_ARCHIVE.archive_status(),
        "workspace": COMPANY_SCOPE.workspace_status(),
        **RUNTIME_CONTROL.status(),
        "orchestrator": {
            "background_enabled": ORCHESTRATOR.BACKGROUND_ENABLED,
            "background_running": orchestrator_running,
        },
        "discovery_worker": acquisition_thread,
        "proactive_workers": {
            "configured": proactive_configured,
            "running": proactive_running,
            "reason": (
                "running" if proactive_running else
                "not_enabled_at_startup" if not proactive_configured else
                "orchestrator_disabled" if not ORCHESTRATOR.BACKGROUND_ENABLED else
                "background_thread_not_running"
            ),
        },
    }


@app.get("/api/lanjing/pool-research/status")
def lanjing_pool_research_status():
    if COMPANY_SCOPE.active_company() != "LANJING":
        raise HTTPException(status_code=403, detail="Lanjing research only")
    import lanjing_pool_research_service as POOL
    conn = get_conn()
    try:
        return {"ok":True, **POOL.status(conn)}
    finally:
        conn.close()


@app.post("/api/runtime-control")
def save_runtime_control(payload: RuntimeControlIn):
    old = RUNTIME_CONTROL.automation_enabled()
    state = RUNTIME_CONTROL.save_automation_enabled(payload.automation_enabled, actor="web")
    conn = get_conn()
    try:
        if old != bool(payload.automation_enabled):
            SV.log_change(
                conn, "runtime_control", "crm", "automation_enabled",
                str(old).lower(), str(bool(payload.automation_enabled)).lower(),
                reason=(
                    "CRM 自动运行恢复：后台 Agent / 自动潜客 / 自动研究继续"
                    if payload.automation_enabled
                    else "CRM 自动运行暂停：后台 Agent / 自动潜客 / 自动研究停止"
                ), actor="web",
            )
        conn.commit()
    finally:
        conn.close()
    DISCOVERY_WORKER.wake()
    return {"ok": True, **state}


def _health_db_descriptor(conn) -> tuple[str, str]:
    """Return (engine, sanitized_db_target) for the live connection in /api/health.

    Never exposes credentials, usernames, or raw DSN strings; never falls back
    to the legacy SQLite DB_PATH when running on PostgreSQL.
    """
    import logging as _logging
    _log = _logging.getLogger(__name__)
    engine = DB_ACCESS.db_dialect(conn)
    if engine == "postgresql":
        info = getattr(conn, "info", None)
        host = str(getattr(info, "host", "") or "").strip()
        port_raw = getattr(info, "port", None)
        port = str(port_raw).strip() if port_raw not in (None, "") else ""
        dbname = str(getattr(info, "dbname", "") or "").strip()
        schema = str(getattr(conn, "schema", "") or "").strip()
        if not dbname or not schema:
            try:
                row = conn.execute(
                    "SELECT current_database(), current_schema()"
                ).fetchone()
                if row:
                    if not dbname and row[0]:
                        dbname = str(row[0]).strip()
                    if not schema and row[1]:
                        schema = str(row[1]).strip()
            except Exception as exc:
                _log.warning("health: failed to query PostgreSQL database/schema metadata: %s", exc)
        if host and not host.startswith("/"):
            netloc = f"{host}:{port}" if port else host
            base = f"postgresql://{netloc}/{dbname}" if dbname else f"postgresql://{netloc}"
        else:
            base = f"postgresql:///{dbname}" if dbname else "postgresql"
        target = f"{base}?schema={schema}" if schema else base
        return "postgresql", target

    try:
        rows_list = conn.execute("PRAGMA database_list").fetchall()
        for row in rows_list:
            if len(row) >= 3 and str(row[1]) == "main":
                file_path = str(row[2] or "").strip()
                return "sqlite", (file_path or ":memory:")
    except Exception as exc:
        _log.warning("health: failed to inspect SQLite database_list: %s", exc)
    import db as _db_mod
    return "sqlite", str(getattr(_db_mod, "DB_PATH", DB_PATH) or DB_PATH)


@app.get("/api/health")
def health():
    conn = get_conn()
    try:
        c = conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0]
        e = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        gdec_info = None
        try:
            import gemini_decision_engine as _GDEC
            gdec_info = _GDEC.public_stats()
        except Exception:
            gdec_info = None
        customs_radar_info = None
        try:
            import customs_radar_service as _CUSTOMS_RADAR
            customs_radar_info = _CUSTOMS_RADAR.public_stats()
        except Exception as _cr_exc:
            customs_radar_info = {"error": type(_cr_exc).__name__}
        lanjing_maps_info = None
        try:
            lanjing_maps_info = LANJING_MAPS_WORKER.health_summary()
        except Exception as _lm_exc:
            lanjing_maps_info = {"error": type(_lm_exc).__name__}
        orc_runs = []
        failed_steps = []
        critical_alerts = []
        orc_supervisor = None
        try:
            orc_supervisor = ORCHESTRATOR_SUPERVISOR.status()
        except Exception:
            orc_supervisor = None
        try:
            orc_runs = [
                {
                    "id": r["id"],
                    "status": r["status"],
                    "started_at": str(r["started_at"] or ""),
                    "finished_at": str(r["finished_at"] or ""),
                    "stopped_after": r["stopped_after"],
                    "error": str(r["error"] or "")[:200] or None,
                }
                for r in conn.execute(
                    "SELECT id, status, started_at, finished_at, stopped_after, error "
                    "FROM worker_orchestrator_runs ORDER BY started_at DESC LIMIT 5"
                ).fetchall()
            ]
            failed_steps = [
                {
                    "run_id": r["run_id"],
                    "step_name": r["step_name"],
                    "finished_at": str(r["finished_at"] or ""),
                    "error": str(r["error"] or "")[:240],
                }
                for r in conn.execute(
                    "SELECT run_id, step_name, finished_at, error "
                    "FROM worker_orchestrator_steps WHERE status='failed' "
                    "ORDER BY finished_at DESC LIMIT 3"
                ).fetchall()
            ]
            critical_alerts = [
                {
                    "kind": r["kind"],
                    "title": str(r["title"] or "")[:120],
                    "body": str(r["body"] or "")[:240],
                    "updated_at": str(r["updated_at"] or ""),
                }
                for r in conn.execute(
                    "SELECT kind, title, body, updated_at FROM crm_notifications "
                    "WHERE is_resolved=0 AND kind IN ('orchestrator_supervisor_failure','email_bounce_poison_pill') "
                    "ORDER BY updated_at DESC LIMIT 5"
                ).fetchall()
            ]
        except Exception:
            pass
        db_engine, db_target = _health_db_descriptor(conn)
        return {
            "ok": True,
            "db": db_target,
            "db_engine": db_engine,
            "customers": c,
            "events": e,
            "runtime_control": RUNTIME_CONTROL.status(),
            "gemini_decision": gdec_info,
            "customs_radar": customs_radar_info,
            "lanjing_maps_provider": lanjing_maps_info,
            "orchestrator_supervisor": orc_supervisor,
            "orchestrator_runs": orc_runs,
            "failed_steps": failed_steps,
            "unresolved_critical_alerts": critical_alerts,
        }
    finally:
        conn.close()


@app.get("/api/stats")
def stats():
    conn = get_conn()
    try:
        def n(sql):
            return conn.execute(sql).fetchone()[0]
        p1_stats = P1RL.summary(conn)
        return {
            "customers": n("SELECT COUNT(*) FROM customers WHERE COALESCE(merged_into,'')=''"),
            "excluded": n("SELECT COUNT(*) FROM customers WHERE excluded=1 AND COALESCE(merged_into,'')=''"),
            "archived_merged": n("SELECT COUNT(*) FROM customers WHERE COALESCE(merged_into,'')<>''"),
            "historical_rows_total": n("SELECT COUNT(*) FROM customers"),
            "contacts": n("SELECT COUNT(*) FROM contacts"),
            "events": n("SELECT COUNT(*) FROM events"),
            "inbound": n("SELECT COUNT(*) FROM events WHERE direction='in'"),
            "tasks_open": n("SELECT COUNT(*) FROM tasks WHERE status='open'"),
            "notifications_unread": n("SELECT COUNT(*) FROM crm_notifications WHERE is_read=0"),
            "p1": p1_stats,
            "by_country": rows(conn.execute(
                "SELECT COALESCE(country,'未标注') country, COUNT(*) n FROM customers "
                "WHERE excluded=0 GROUP BY country ORDER BY n DESC LIMIT 12")),
            "by_priority": rows(conn.execute(
                "SELECT COALESCE(priority,'—') priority, COUNT(*) n FROM customers "
                "WHERE excluded=0 GROUP BY priority ORDER BY priority")),
        }
    finally:
        conn.close()


@app.get("/api/ui-pulse")
def ui_pulse(request: Request = None):
    """Tiny read-only heartbeat for navbar badges; never drives a view re-render."""
    # Reuse the SAME employee ownership rule as /api/email-approvals.
    # Unattributed historical drafts belong to Alex, never Iris.
    from router_email import _email_review_scope_sql
    email_where, email_args = _email_review_scope_sql(request, "e")
    wa_where, wa_args = _email_review_scope_sql(request, "w")
    conn = get_conn()
    try:
        email_count, email_updated = conn.execute(
            f"""SELECT COUNT(*),MAX(COALESCE(e.updated_at,e.created_at))
                FROM email_outbox e JOIN customers c ON c.id=e.customer_id
                WHERE {email_where}
                  AND e.status IN ('draft','awaiting_approval')
                  AND e.review_held_at IS NULL""",
            email_args,
        ).fetchone()
        transport_count, transport_updated = conn.execute(
            f"""SELECT COUNT(*),MAX(COALESCE(e.updated_at,e.created_at))
                FROM email_outbox e
                WHERE {email_where}
                  AND e.status IN ('scheduled','sending','sent','sent_archive_failed')""",
            email_args,
        ).fetchone()
        queued_count = conn.execute(
            f"""SELECT COUNT(*) FROM email_outbox e
                WHERE {email_where} AND e.status IN ('scheduled','sending')""",
            email_args,
        ).fetchone()[0]
        wa_count, wa_updated = conn.execute(
            f"""SELECT COUNT(*),MAX(COALESCE(w.updated_at,w.created_at))
                FROM whatsapp_outbox w JOIN customers c ON c.id=w.customer_id
                WHERE {wa_where} AND w.status IN ('draft','awaiting_approval')""",
            wa_args,
        ).fetchone()
        approval_count = int(email_count or 0) + int(wa_count or 0)
        version = f"{int(email_count or 0)}:{email_updated or ''}|{int(wa_count or 0)}:{wa_updated or ''}"
        attention_count = conn.execute(
            """SELECT
                 (SELECT COUNT(*) FROM email_outbox WHERE needs_attention=1 OR status='failed') +
                 (SELECT COUNT(*) FROM whatsapp_outbox WHERE needs_attention=1 OR status IN ('failed','missed','awaiting_confirmation'))
               """
        ).fetchone()[0]
        wa_unmatched_count = conn.execute(
            "SELECT COUNT(*) FROM whatsapp_inbound WHERE match_status IN ('unmatched','ambiguous')"
        ).fetchone()[0]
        return {
            "email_transport": {
                "queue_count": int(queued_count or 0),
                "version": f"{transport_count}:{transport_updated or ''}:{queued_count}",
            },
            "approvals": {
                "count": approval_count,
                "email": int(email_count or 0),
                "whatsapp": int(wa_count or 0),
                "version": version,
            },
            "notifications_unread": conn.execute(
                "SELECT COUNT(*) FROM crm_notifications WHERE is_read=0"
            ).fetchone()[0],
            "attention_count": int(attention_count or 0),
            "wa_unmatched_count": int(wa_unmatched_count or 0),
            "ai_reply_pending_count": conn.execute(
                "SELECT COUNT(*) FROM ai_reply_clarifications WHERE state='pending'"
            ).fetchone()[0],
            "badge_count": WEB_PUSH.active_badge_count(conn),
            "server_time": now_str(),
        }
    finally:
        conn.close()


@app.get("/api/customers")
def list_customers(
    q: str = "", country: str = "", priority: str = "", status: str = "",
    stage: str = "", excluded: str = "0", need_followup: bool = False,
    order: str = "priority", limit: int = 300, offset: int = 0, compact: int = 0,
):
    conn = get_conn()
    try:
        out = Q.fetch_customers(conn, q=q, country=country, priority=priority,
                                status=status, stage=stage, excluded=excluded,
                                need_followup=need_followup, limit=limit,
                                offset=offset, order=order)
        if compact:
            keys = {
                "id", "name", "country", "priority", "status", "excluded",
                "n_inbound_real", "n_events", "days_since_last", "need_followup", "next_due",
            }
            out["items"] = [
                {k: row.get(k) for k in keys if k in row}
                for row in out.get("items", [])
            ]
            out["compact"] = True
        return out
    finally:
        conn.close()


@app.get("/api/customers/{cid}")
def get_customer(cid: str):
    conn = get_conn()
    try:
        card = Q.customer_card(conn, cid)
        if not card:
            raise HTTPException(404, "customer not found")
        return {"customer": card, "contacts": card.get("contacts", [])}
    finally:
        conn.close()

@app.post("/api/customers/{cid}/research-buyers")
def request_customer_buyer_research(cid: str, contact_id: str | None = None):
    """Owner-triggered independent buyer research; never an email action."""
    import lanjing_manual_buyer_research as MANUAL_BUYER
    conn=get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        result=MANUAL_BUYER.request(
            conn,"usr_alex",cid,contact_id=contact_id)
        conn.commit()
        return result
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@app.get("/api/customers/{cid}/timeline")
def timeline(cid: str):
    conn = get_conn()
    try:
        c = conn.execute("SELECT id,name FROM customers WHERE id=?", (cid,)).fetchone()
        if not c:
            raise HTTPException(404, "customer not found")
        evs = rows(conn.execute(
            """SELECT e.*, ct.name contact_name, ct.email contact_email, ct.role contact_role,
                      a.sales_owner_user_id, owner.display_name sales_owner_name,
                      a.actor_user_id, actor.display_name actor_name,
                      a.channel_account_id, account.address_normalized account_address,
                      a.execution_actor, a.attribution_method
               FROM events e
               LEFT JOIN contacts ct ON ct.id=e.contact_id
               LEFT JOIN activity_attribution a ON a.event_id=e.id
               LEFT JOIN crm_users owner ON owner.id=a.sales_owner_user_id
               LEFT JOIN crm_users actor ON actor.id=a.actor_user_id
               LEFT JOIN channel_accounts account ON account.id=a.channel_account_id
               WHERE e.customer_id=? AND (
                   e.source IS NULL OR
                   e.source NOT LIKE 'signed_manual_private:%' OR
                   e.source LIKE 'signed_manual_private:usr_alex:%')
               ORDER BY (e.occurred_at_bj IS NULL), e.occurred_at_bj, e.id""", (cid,)))
        tasks = rows(conn.execute(
            """SELECT t.*, assigned.display_name assigned_user_name
               FROM tasks t LEFT JOIN crm_users assigned ON assigned.id=t.assigned_user_id
               WHERE t.customer_id=?
                 AND NOT EXISTS (
                     SELECT 1 FROM task_timeline_archive a
                     WHERE a.task_id=t.id
                 )
               ORDER BY (t.due_date IS NULL),t.due_date,t.id""", (cid,)))
        archived_count = conn.execute(
            "SELECT COUNT(*) FROM task_timeline_archive WHERE customer_id=?",(cid,)
        ).fetchone()[0]
        return {"customer": dict(c),
                "events": COMM_MAINTENANCE.attach_notes(conn,"usr_alex",evs),
                "tasks": tasks,"archived_system_tasks":archived_count}
    finally:
        conn.close()


@app.get("/api/customers/{cid}/policy-v2-shadow")
def customer_policy_v2_shadow(cid: str):
    """P2-04 read-only UI projection."""
    conn = get_conn()
    try:
        projection = POLICY_V2_PROJECTOR.project_customer(conn, cid)
        if projection.get("error") == "customer_not_found":
            raise HTTPException(404, "customer not found")
        audit = POLICY_V2_AUDIT.audit_customer(conn, cid)
        return {"shadow": True, "read_only": True, "policy_version": projection.get("policy_version"),
                "projection": projection, "migration_audit": audit if audit.get("in_scope") else None}
    finally:
        conn.close()


@app.get("/api/today")
def today():
    """兼容旧路径。新前端请用 /api/workbench（含分桶与计数）。"""
    conn = get_conn()
    try:
        w = Q.workbench(conn)
        return {"date": w["date"], "overdue": w["overdue"],
                "due_today": w["due_today"], "counts": w["counts"]}
    finally:
        conn.close()


class EventIn(BaseModel):
    channel: str
    direction: str
    event_type: Optional[str] = None
    occurred_at_bj: Optional[str] = None
    occurred_at_local: Optional[str] = None
    subject: Optional[str] = None
    body: Optional[str] = None
    summary: Optional[str] = None
    attachments: Optional[List[str]] = None
    related_products: Optional[List[str]] = None
    outcome: Optional[str] = None
    contact_id: Optional[str] = None
    update_status: Optional[str] = None
    create_task: bool = False
    task_action: Optional[str] = None
    task_due: Optional[str] = None
    task_is_send: bool = False             # 顺带创建的待办是否标记为「预约发送」


class TaskIn(BaseModel):
    action: str
    due_date: Optional[str] = None
    event_id: Optional[str] = None
    opportunity_id: Optional[str] = None
    kind: Optional[str] = "action"        # action=可执行 / info=线索备注（UP-03）
    priority: Optional[str] = None
    note: Optional[str] = None
    is_send: Optional[int] = 0            # 1=预约发送（完成后确认实际发送时间并自动记事件）


class ReplyReviewNextIn(BaseModel):
    action: str
    due_date: Optional[str] = None
    kind: Optional[str] = "action"
    priority: Optional[str] = "A"
    note: Optional[str] = None


class ReplyReviewOpportunityIn(BaseModel):
    opportunity_id: Optional[str] = None


class WhatsAppReplyDraftIn(BaseModel):
    message: str
    send_at_beijing: str
    mode: Optional[str] = "auto_send"


def _wa_reply_identity(conn, task: dict[str, Any], event: dict[str, Any]) -> dict[str, Any]:
    staged = conn.execute(
        """SELECT contact_id,phone_e164 FROM whatsapp_inbound WHERE event_id=? AND match_status='imported'
           ORDER BY updated_at DESC,id DESC LIMIT 1""", (event["id"],)
    ).fetchone()
    contact_id = event.get("contact_id") or (staged["contact_id"] if staged else None)
    contact = conn.execute(
        "SELECT * FROM contacts WHERE id=? AND customer_id=?", (contact_id, task["customer_id"])
    ).fetchone() if contact_id else None
    customer = conn.execute("SELECT * FROM customers WHERE id=?", (task["customer_id"],)).fetchone()
    wa_digits = re.sub(r"\D", "", str(contact["whatsapp"] if contact else ""))
    source_digits = re.sub(r"\D", "", str(staged["phone_e164"] if staged else ""))
    reasons: list[str] = []
    if not customer or customer["excluded"] or customer["merged_into"] or customer["status"] in {"暂停", "无效联系人", "不再开发"}:
        reasons.append("客户当前状态禁止发送")
    if not contact:
        reasons.append("未绑定唯一联系人")
    elif contact["is_do_not_send"]:
        reasons.append("联系人已标记禁止发送")
    if contact and not wa_digits:
        reasons.append("联系人没有已确认的 WhatsApp 号码")
    if source_digits and wa_digits and source_digits != wa_digits:
        reasons.append("入站号码与联系人 WhatsApp 不一致")
    return {
        "contact_id": contact_id,
        "contact_name": contact["name"] if contact else None,
        "contact_whatsapp": contact["whatsapp"] if contact else None,
        "verified_phone_e164": wa_digits or None,
        "inbound_phone_e164": source_digits or None,
        "identity_verified": not reasons,
        "blocking_reasons": reasons,
    }


class TaskPatch(BaseModel):
    status: Optional[str] = None
    due_date: Optional[str] = None
    action: Optional[str] = None
    kind: Optional[str] = None
    priority: Optional[str] = None
    note: Optional[str] = None
    is_send: Optional[int] = None
    opportunity_id: Optional[str] = None


class TaskCompleteIn(BaseModel):
    """完成「预约发送」待办：可选顺带登记一条 outbound 事件，让时间线/节奏闭环。"""
    create_event: bool = True
    sent_at: Optional[str] = None         # 实际发送时间（北京时间）
    channel: Optional[str] = "email"
    event_type: Optional[str] = "跟进"
    subject: Optional[str] = None
    body: Optional[str] = None
    contact_id: Optional[str] = None
    update_status: Optional[str] = None   # 可选：同步客户状态
    linkedin_result: Optional[str] = None  # connection_request_sent | message_sent
    manual_result: Optional[str] = None    # structured LinkedIn/phone/web-form result
    result_note: Optional[str] = None      # factual operator note / referral details


class P1VerificationIn(BaseModel):
    conclusion: str
    email_mcp_state: Optional[str] = None
    smtp_status: Optional[str] = None
    message_id: Optional[str] = None
    bridge_state: Optional[str] = None
    extension_status: Optional[str] = None
    crm_event_id: Optional[str] = None
    evidence: Optional[dict[str, Any]] = None
    note: Optional[str] = None
    checked_by: Optional[str] = "agent"
    checked_at: Optional[str] = None

class P1UserResolutionIn(BaseModel):
    outcome: str
    sent_at: Optional[str] = None
    note: Optional[str] = None


class WhatsAppUnavailableIn(BaseModel):
    checked_at: Optional[str] = None       # 核验时间（北京时间）
    contact_id: Optional[str] = None       # 可选；不填则用主联系人/任务关联联系人
    phone: Optional[str] = None            # 可选；不填则取联系人 whatsapp/phone
    note: Optional[str] = None             # 可选补充说明


class EmailBounceIn(BaseModel):
    bounced_at: Optional[str] = None       # 退信时间（北京时间）
    contact_id: Optional[str] = None       # 可选；不填则用主联系人/任务关联联系人
    email: Optional[str] = None            # 可选；不填则取联系人邮箱
    subject: Optional[str] = None          # 原邮件主题/退信主题
    reason: Optional[str] = None           # 退信原因
    note: Optional[str] = None             # 可选补充说明


class CustomerPatch(BaseModel):
    status: Optional[str] = None
    priority: Optional[str] = None
    notes: Optional[str] = None
    owner: Optional[str] = None


def _touch(conn, cid: str, when: Optional[str], status: Optional[str]):
    row = conn.execute("SELECT first_touch_at,last_touch_at FROM customers WHERE id=?", (cid,)).fetchone()
    w = when or now_str()
    first = row["first_touch_at"] or w
    last = max([x for x in (row["last_touch_at"], w) if x])
    sets, vals = [], []
    if status:
        sets.append("status=?")
        vals.append(status)
    sets += ["first_touch_at=?", "last_touch_at=?", "updated_at=?"]
    vals += [first, last, now_str(), cid]
    conn.execute(f"UPDATE customers SET {', '.join(sets)} WHERE id=?", vals)


def _dt(s: Optional[str]) -> Optional[datetime.datetime]:
    if not s:
        return None
    try:
        return datetime.datetime.fromisoformat(str(s)[:16])
    except ValueError:
        return None


_META_HEADER_RE = re.compile(
    r"^[·\-*•#]?\s*[【\[]?\s*(无回复后续分支|后续分支|触发条件|未回复分支)\s*[】\]]?\s*[:：]?\s*$"
)
_META_FIELD_RE = re.compile(
    r"^[·\-*•#]?\s*[【\[]?\s*(下一节点|下一动作|时间|渠道|对象)\s*[】\]]?\s*[:：]"
)
_ACTION_LINE_RES = (
    re.compile(r"^[·\-*•#]?\s*(?:动作|下一步|跟进内容|内容)\s*[:：]\s*(.+)$"),
    re.compile(r"^[·\-*•#]?\s*【\s*(?:动作|下一步|跟进内容|内容)\s*】\s*[:：]?\s*(.+)$"),
)


def _is_meta_line(line: str) -> bool:
    """判断一行是不是「分支段落的标题/元数据」，而非真正要执行的动作描述。"""
    s = (line or "").strip()
    return bool(_META_HEADER_RE.match(s) or _META_FIELD_RE.match(s))


def _derive_action_tail(snippet: str, due: str) -> str:
    """从「后续分支」文本里提炼一句可读的动作摘要。

    旧实现直接把关键词后的首行拼进 action，会切出半截方括号
    （实例 TSK-0347 的 action 开头是「触发条件】仅当发送前仍未收到…」），
    并与「若无回复，<时间> 后续跟进：」前缀语义重复。这里统一清洗。

    优先取结构化写法里的「动作：…」行；退而取分支段第一行非元数据文本。
    取值时**优先在本次选中的 `due` 之后找**，保证「动作」与「节点」配对
    （链式生成时，第 N 步不会照抄第 1 步的动作文案）。
    """
    snippet = snippet or ""
    pools = []
    idx = snippet.find(due)
    if idx >= 0:
        after = snippet[idx + len(due):]
        nl = after.find("\n")           # 丢掉本行剩余（"= 客户当地 10:30 | 渠道 …" 这类元数据）
        after = after[nl + 1:] if nl >= 0 else ""
        if after.strip():
            pools.append([ln.strip() for ln in after.splitlines() if ln.strip()])
    pools.append([ln.strip() for ln in snippet.splitlines() if ln.strip()])

    tail = ""
    for pool in pools:
        for ln in pool:
            for rx in _ACTION_LINE_RES:
                m = rx.match(ln)
                if m:
                    tail = m.group(1)
                    break
            if tail:
                break
        if tail:
            break
    if not tail:
        for pool in pools:
            for ln in pool:
                if not _is_meta_line(ln):
                    tail = ln
                    break
            if tail:
                break
    if not tail:
        return "按原计划进行下一次跟进"

    tail = re.sub(r"\s+", " ", tail).strip()
    # 去掉残留的段落标题（可能因截断而只剩右半截方括号）
    tail = re.sub(r"^[【\[]?\s*(无回复后续分支|后续分支|触发条件|未回复分支)\s*[】\]]?\s*[:：]?\s*", "", tail)
    # 去掉与下方「若无回复，<due> 后续跟进：」重复的引导语
    tail = re.sub(r"^若无?回复[，,、]?\s*", "", tail)
    tail = re.sub(r"^20\d{2}-\d{2}-\d{2}\s+\d{2}:\d{2}\s*(?:北京时间|北京)?\s*[，,、。:：]?\s*", "", tail)
    tail = re.sub(r"^若\s*20\d{2}-\d{2}-\d{2}\s+\d{2}:\d{2}[^，,。]{0,24}[，,、]\s*", "", tail)
    # 只清理首尾的「杂散符号」；尾部刻意不含 ）】] ——
    # 否则会把正文里成对的右括号一起吃掉落（如「发价值资料（COA / 文件齐全性）」）。
    tail = tail.lstrip("【】[]（）()：:；;，,。·-*# \t")
    tail = tail.rstrip(" \t：:；;，,。·-*#")
    if not tail:
        return "按原计划进行下一次跟进"
    if len(tail) > 140:
        tail = tail[:137].rstrip() + "…"
    return tail


def _auto_next_task_from_note(conn, *, customer_id: str, source_task, source_event_id: Optional[str],
                              base_time: Optional[str]) -> Optional[str]:
    """完成预约发送后，按待办备注里的「后续分支/若无回复」自动生成下一条待办。

    设计原则：只吃备注里已经写明的绝对北京时间，不猜 3-5 天，避免污染节奏。
    例如：`若2026-09-22 14:00仍无回复，发第14天价值资料邮件...`
    """
    note = source_task["note"] or ""
    if not note:
        return None
    # 已有 open 待办时不重复创建，保持「每家一个下一动作」
    exists = conn.execute(
        "SELECT id FROM tasks WHERE customer_id=? AND status='open' LIMIT 1",
        (customer_id,),
    ).fetchone()
    if exists:
        return None

    base = _dt(base_time) or datetime.datetime.now()
    branch_pos = max(note.rfind("后续分支"), note.rfind("触发条件"), note.rfind("未回复分支"))
    search_start = branch_pos if branch_pos >= 0 else 0
    candidates = []
    for m in re.finditer(r"(20\d{2}-\d{2}-\d{2})\s+(\d{2}:\d{2})", note[search_start:]):
        due = f"{m.group(1)} {m.group(2)}"
        d = _dt(due)
        if d and d > base + datetime.timedelta(minutes=1):
            candidates.append((search_start + m.start(), due))
    if not candidates:
        return None
    pos, due = candidates[0]

    # 从最近的「后续分支/若/触发条件」开始截取，作为新待办的依据。
    prefix_pos = max(
        note.rfind("后续分支", 0, pos),
        note.rfind("触发条件", 0, pos),
        note.rfind("若", 0, pos),
    )
    if prefix_pos < 0:
        prefix_pos = max(0, pos - 80)
    snippet = note[prefix_pos:].strip()
    if len(snippet) > 1400:
        snippet = snippet[:1400].rstrip() + "…"

    action_tail = _derive_action_tail(snippet, due)
    action = f"若无回复，{due} 后续跟进：{action_tail}"
    if len(action) > 180:
        action = action[:177].rstrip() + "…"

    tid = C.add_task(
        conn, IdGen(conn, "tasks", "TSK"), customer_id,
        action=action, due_date=due, event_id=source_event_id,
    )
    if not tid:
        return None

    is_send = 1 if re.search(r"(邮件|email|WhatsApp|WA|发送|发信|转介)", snippet, re.I) else 0
    next_note = (
        "【系统自动生成】本待办由上一条发送待办完成后，根据其备注中的后续分支创建。\n"
        f"来源待办：{source_task['id']}\n"
        f"来源事件：{source_event_id or '未生成事件'}\n"
        "本待办完成时（同样走「确认已发送并完成」）会继续按下方分支里的下一个绝对时间链式生成。\n\n"
        f"{snippet}"
    )
    next_kind = "follow_up" if is_send else "waiting"
    conn.execute(
        "UPDATE tasks SET kind=?, priority=?, note=?, is_send=?, updated_at=? WHERE id=?",
        (next_kind, source_task["priority"], next_note, is_send, now_str(), tid),
    )
    SV.log_change(conn, "tasks", tid, "status", None, "open",
                  reason="发送完成后自动生成下一步待办", actor="system")
    return tid


@app.post("/api/customers/{cid}/events")
def create_event(cid: str, payload: EventIn):
    """Original Alex page shares the exact same origin-safe manual handler."""
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        BUSINESS._active_owner(conn,"usr_alex",cid)
        result=MANUAL_EVENTS.create(
            conn,"usr_alex",cid,
            MANUAL_EVENTS.ManualEventIn.model_validate(
                payload.model_dump(exclude_none=True)),
            actor="web")
        conn.commit()
        return result
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@app.delete("/api/events/{eid}")
def delete_event(eid: str):
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        result=MANUAL_EVENTS.delete(conn,"usr_alex",eid,actor="web")
        conn.commit()
        return result
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _validate_task_opportunity(conn, cid: str, opportunity_id: Optional[str], *, allow_closed: bool = False):
    oid = str(opportunity_id or "").strip()
    if not oid:
        return None
    row = conn.execute(
        "SELECT id,customer_id,stage,title FROM sales_opportunities WHERE id=?", (oid,)
    ).fetchone()
    if not row:
        raise HTTPException(404, f"opportunity {oid} not found")
    if row["customer_id"] != cid:
        raise HTTPException(409, f"商机 {oid} 不属于客户 {cid}")
    if not allow_closed and row["stage"] in {"won", "lost"}:
        raise HTTPException(409, f"商机 {oid} 已关闭（{row['stage']}），不能创建新的开放待办")
    return oid


@app.post("/api/customers/{cid}/tasks")
def create_task(cid: str, payload: TaskIn):
    conn = get_conn()
    try:
        if not conn.execute("SELECT 1 FROM customers WHERE id=?", (cid,)).fetchone():
            raise HTTPException(404, "customer not found")
        opportunity_id = _validate_task_opportunity(conn, cid, payload.opportunity_id)
        tid = C.add_task(
            conn, IdGen(conn, "tasks", "TSK"), cid,
            action=payload.action, due_date=payload.due_date, event_id=payload.event_id,
            opportunity_id=opportunity_id,
        )
        if not tid:
            raise HTTPException(400, "action 必填")
        conn.execute("UPDATE tasks SET kind=?, priority=?, note=?, is_send=?, updated_at=? WHERE id=?",
                     (payload.kind or "action", payload.priority, payload.note,
                      1 if payload.is_send else 0, now_str(), tid))
        conn.commit()
        return {"ok": True, "task_id": tid, "is_send": 1 if payload.is_send else 0,
                "opportunity_id": opportunity_id}
    finally:
        conn.close()


@app.patch("/api/tasks/{tid}")
def update_task(tid: str, status: Optional[str] = None, payload: Optional[TaskPatch] = None):
    """兼容两种叫法：`?status=done`（旧）与 JSON body（新）。"""
    conn = get_conn()
    try:
        before = conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        if not before:
            raise HTTPException(404, "task not found")
        changes = {}
        if payload:
            for f in ("status", "due_date", "action", "kind", "priority", "note", "is_send"):
                v = getattr(payload, f)
                if v is not None:
                    changes[f] = v
            if "opportunity_id" in payload.model_fields_set:
                oid = str(payload.opportunity_id or "").strip() or None
                if oid:
                    oid = _validate_task_opportunity(
                        conn, before["customer_id"], oid,
                        allow_closed=before["status"] in {"done", "closed"},
                    )
                changes["opportunity_id"] = oid
        if status is not None:
            changes.setdefault("status", status)
        if not changes:
            return {"ok": True, "unchanged": True}
        target_status = str(changes.get("status") or "").strip().lower()
        task_type = str(before["task_type"] or before["inferred_task_type"] or "").strip().lower()
        task_text = f"{before['action'] or ''}\n{before['note'] or ''}"
        manual_external = (
            task_type in {"linkedin_manual", "phone_manual", "web_form_manual"}
            or "【LinkedIn AI准备】" in task_text
            or "LinkedIn人工发送节点" in task_text
            or "【LinkedIn连接邀请等待】" in task_text
        )
        if target_status in {"done", "closed"} and before["status"] == "open" and manual_external:
            raise HTTPException(
                409,
                "人工外部动作不能仅标记完成；请记录 LinkedIn/电话/官网表单的真实执行结果，以便写入时间线",
            )
        sets = [f"{k}=?" for k in changes] + ["updated_at=?"]
        vals = list(changes.values()) + [now_str()]
        if changes.get("status") == "open":
            sets.append("done_at=NULL")
        elif changes.get("status") in ("done", "closed"):
            sets.append("done_at=?")
            vals.append(now_str())
        vals.append(tid)
        conn.execute(f"UPDATE tasks SET {', '.join(sets)} WHERE id=?", vals)
        for k, v in changes.items():
            SV.log_change(conn, "tasks", tid, k, before[k], v,
                          reason="待办维护", actor="web")
        conn.commit()
        return {"ok": True, "changed": len(changes)}
    finally:
        conn.close()


def _reply_review_row(conn, tid: str, *, require_open: bool = True):
    row = conn.execute(
        """SELECT t.*,c.name customer_name,c.status customer_status,c.country customer_country,
                  c.priority customer_priority,c.tz customer_tz
           FROM tasks t JOIN customers c ON c.id=t.customer_id WHERE t.id=?""",
        (tid,),
    ).fetchone()
    if not row:
        raise HTTPException(404, "reply review task not found")
    d = dict(row)
    if d.get("kind") != "action" or not str(d.get("note") or "").startswith(IRT.REPLY_REVIEW_MARKER):
        raise HTTPException(409, "该待办不是客户新回复处理事项")
    if require_open and d.get("status") != "open":
        raise HTTPException(409, f"该回复处理事项已不是 open（当前 {d.get('status')}）")
    return d


@app.get("/api/reply-review/tasks/{tid}")
def reply_review_context(tid: str):
    conn = get_conn()
    try:
        task = _reply_review_row(conn, tid, require_open=False)
        event = conn.execute(
            """SELECT e.*,ct.name contact_name,ct.email contact_email,ct.whatsapp contact_whatsapp,
                      ct.phone contact_phone,ct.role contact_role
               FROM events e LEFT JOIN contacts ct ON ct.id=e.contact_id
               WHERE e.id=? AND e.customer_id=?""",
            (task.get("event_id"), task["customer_id"]),
        ).fetchone()
        if not event:
            raise HTTPException(409, "回复处理事项关联的客户回复事件不存在")
        event_d = dict(event)
        recent = [dict(r) for r in conn.execute(
            """SELECT e.*,ct.name contact_name,ct.email contact_email,ct.role contact_role
               FROM events e LEFT JOIN contacts ct ON ct.id=e.contact_id
               WHERE e.customer_id=? ORDER BY (e.occurred_at_bj IS NULL),e.occurred_at_bj DESC,e.id DESC LIMIT 8""",
            (task["customer_id"],),
        ).fetchall()]
        open_tasks = [dict(r) for r in conn.execute(
            """SELECT id,event_id,action,due_date,kind,priority,note,status,is_send,created_at
               FROM tasks WHERE customer_id=? AND status='open' AND id<>?
               ORDER BY (due_date IS NULL),due_date,id LIMIT 20""",
            (task["customer_id"], tid),
        ).fetchall()]
        inbound = None
        analysis = None
        whatsapp_assist = None
        if event_d.get("channel") == "email":
            hit = conn.execute(
                """SELECT * FROM email_inbound WHERE event_id=? AND customer_id=? AND kind='reply'
                   AND match_status='applied' ORDER BY updated_at DESC,id DESC LIMIT 1""",
                (event_d["id"], task["customer_id"]),
            ).fetchone()
            if hit:
                inbound = dict(hit)
                a = conn.execute(
                    "SELECT * FROM email_reply_analysis WHERE inbound_id=?", (inbound["id"],)
                ).fetchone()
                analysis = dict(a) if a else None
        whatsapp_identity = None
        opportunities = []
        for raw in conn.execute(
            """SELECT id,title,stage,product_codes_json,application,priority
               FROM sales_opportunities WHERE customer_id=?
               ORDER BY CASE WHEN stage IN ('won','lost') THEN 1 ELSE 0 END, updated_at DESC,id DESC""",
            (task["customer_id"],),
        ).fetchall():
            o = dict(raw)
            try:
                o["product_codes"] = json.loads(o.pop("product_codes_json") or "[]")
            except (TypeError, json.JSONDecodeError):
                o["product_codes"] = []
                o.pop("product_codes_json", None)
            opportunities.append(o)
        if event_d.get("channel") == "whatsapp":
            whatsapp_assist = WRAS.get_assist(conn, event_d["id"])
            whatsapp_identity = _wa_reply_identity(conn, task, event_d)
        return {
            "task": task,
            "reply_event": event_d,
            "recent_events": recent,
            "open_tasks": open_tasks,
            "opportunities": opportunities,
            "email_inbound": inbound,
            "email_analysis": analysis,
            "whatsapp_assist": whatsapp_assist,
            "whatsapp_identity": whatsapp_identity,
            "ai_provider": AIP.provider_status() if event_d.get("channel") == "whatsapp" else None,
            "capabilities": {
                "can_mark_no_reply": task.get("status") == "open",
                "can_create_next": task.get("status") == "open",
                "can_generate_email_draft": bool(task.get("status") == "open" and inbound),
                "can_generate_whatsapp_suggestion": bool(task.get("status") == "open" and event_d.get("channel") == "whatsapp"),
            },
        }
    finally:
        conn.close()


@app.patch("/api/reply-review/tasks/{tid}/opportunity")
def reply_review_set_opportunity(tid: str, payload: ReplyReviewOpportunityIn):
    conn = get_conn()
    try:
        task = _reply_review_row(conn, tid, require_open=True)
        oid = str(payload.opportunity_id or "").strip() or None
        selected = None
        if oid:
            row = conn.execute(
                """SELECT id,customer_id,title,stage,product_codes_json,application
                   FROM sales_opportunities WHERE id=?""", (oid,)
            ).fetchone()
            if not row:
                raise HTTPException(404, f"商机 {oid} 不存在")
            selected = dict(row)
            if selected["customer_id"] != task["customer_id"]:
                raise HTTPException(409, f"商机 {oid} 不属于客户 {task['customer_id']}")
            collision = conn.execute(
                """SELECT id FROM tasks WHERE customer_id=? AND opportunity_id=? AND id<>?
                   AND status='open' AND kind='action' AND note LIKE ? ORDER BY id LIMIT 1""",
                (task["customer_id"], oid, tid, IRT.REPLY_REVIEW_MARKER + "%"),
            ).fetchone()
            if collision:
                raise HTTPException(409, f"该商机已有未完成的回复处理事项 {collision['id']}，请先处理或合并")
            try:
                selected["product_codes"] = json.loads(selected.pop("product_codes_json") or "[]")
            except (TypeError, json.JSONDecodeError):
                selected["product_codes"] = []
                selected.pop("product_codes_json", None)
        old = task.get("opportunity_id")
        if old == oid:
            return {"ok": True, "changed": False, "task_id": tid, "opportunity_id": oid, "opportunity": selected}
        now = now_str()
        conn.execute("UPDATE tasks SET opportunity_id=?,updated_at=? WHERE id=?", (oid, now, tid))
        SV.log_change(
            conn, "tasks", tid, "opportunity_id", old, oid,
            reason="人工确认客户回复所属商机；不使用产品关键词自动猜测", actor="web",
        )
        conn.commit()
        return {"ok": True, "changed": True, "task_id": tid, "opportunity_id": oid, "opportunity": selected}
    finally:
        conn.close()


@app.post("/api/reply-review/tasks/{tid}/whatsapp-suggest")
def reply_review_whatsapp_suggest(tid: str):
    conn = get_conn()
    try:
        task = _reply_review_row(conn, tid, require_open=True)
        event = conn.execute(
            "SELECT id,channel,direction,event_type FROM events WHERE id=? AND customer_id=?",
            (task.get("event_id"), task["customer_id"]),
        ).fetchone()
        if not event or event["channel"] != "whatsapp" or event["direction"] != "in" or event["event_type"] != "客户回复":
            raise HTTPException(409, "该处理事项不是可辅助的真实 WhatsApp 客户回复")
        try:
            result = WRAS.analyze_event(conn, event["id"])
            if str(task.get("processing_state") or "") == "needs_human":
                conn.execute(
                    """UPDATE tasks
                       SET processing_state='idle',updated_at=?
                       WHERE id=? AND status='open' AND processing_state='needs_human'""",
                    (now_str(), tid),
                )
                SV.log_change(
                    conn, "tasks", tid, "processing_state",
                    "needs_human", "idle",
                    reason="WhatsApp AI 回复建议已成功重新生成，解除 Provider 异常人工门禁",
                    actor="system",
                )
            conn.commit()
            return {"ok": True, "assist": result}
        except WRAS.WhatsAppReplyAssistError as exc:
            before_state = str(task.get("processing_state") or "idle")
            conn.execute(
                """UPDATE tasks
                   SET processing_state='needs_human',updated_at=?
                   WHERE id=? AND status='open'""",
                (now_str(), tid),
            )
            if before_state != "needs_human":
                SV.log_change(
                    conn, "tasks", tid, "processing_state",
                    before_state, "needs_human",
                    reason=f"WhatsApp AI 回复建议生成失败：{exc}",
                    actor="system",
                )
            conn.commit()
            msg = str(exc)
            if msg.startswith("only ") or "not found" in msg:
                raise HTTPException(409, msg) from exc
            raise HTTPException(503, msg) from exc
    finally:
        conn.close()


@app.post("/api/reply-review/tasks/{tid}/whatsapp-draft")
def reply_review_whatsapp_draft(tid: str, payload: WhatsAppReplyDraftIn):
    conn = get_conn()
    try:
        task = _reply_review_row(conn, tid, require_open=True)
        event = conn.execute(
            "SELECT * FROM events WHERE id=? AND customer_id=?", (task.get("event_id"), task["customer_id"])
        ).fetchone()
        if not event or event["channel"] != "whatsapp" or event["direction"] != "in" or event["event_type"] != "客户回复":
            raise HTTPException(409, "该处理事项不是 WhatsApp 客户回复")
        assist = conn.execute(
            "SELECT * FROM whatsapp_reply_assist WHERE event_id=?", (event["id"],)
        ).fetchone()
        if not assist or assist["status"] != "analyzed":
            raise HTTPException(409, "请先生成无风险的 WhatsApp 回复建议")
        try:
            risks = json.loads(assist["risk_flags_json"] or "[]")
        except Exception:
            risks = ["invalid_risk_data"]
        if risks:
            raise HTTPException(409, "WhatsApp 回复建议存在风险项，禁止直接转待审批草稿")
        if assist["reply_outbox_id"]:
            existing = conn.execute("SELECT * FROM whatsapp_outbox WHERE id=?", (assist["reply_outbox_id"],)).fetchone()
            if existing and existing["status"] not in {"sent", "cancelled"}:
                return {"ok": True, "created": False, "outbox_id": existing["id"], "status": existing["status"]}

        identity = _wa_reply_identity(conn, task, dict(event))
        if not identity["identity_verified"]:
            raise HTTPException(409, "；".join(identity["blocking_reasons"]))
        contact = conn.execute("SELECT * FROM contacts WHERE id=?", (identity["contact_id"],)).fetchone()
        customer = conn.execute("SELECT * FROM customers WHERE id=?", (task["customer_id"],)).fetchone()
        wa_digits = identity["verified_phone_e164"]
        try:
            clean = WOS.validate_payload({
                "recipient_name": contact["name"] or customer["name"],
                "phone_e164": wa_digits,
                "message": payload.message,
                "send_at_beijing": payload.send_at_beijing,
                "mode": payload.mode or "auto_send",
            })
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        wid = IdGen(conn, "whatsapp_outbox", "WAO").next()
        now = now_str()
        conn.execute(
            """INSERT INTO whatsapp_outbox
               (id,customer_id,contact_id,task_id,recipient_name,phone_e164,message,send_at_beijing,mode,
                status,approval_status,content_hash,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,'awaiting_approval','awaiting_approval',?,?,?)""",
            (wid, task["customer_id"], contact["id"], None, clean["recipient_name"], clean["phone_e164"],
             clean["message"], clean["send_at_beijing"], clean["mode"], clean["content_hash"], now, now),
        )
        conn.execute(
            "UPDATE whatsapp_reply_assist SET reply_outbox_id=?,updated_at=? WHERE id=?",
            (wid, now, assist["id"]),
        )
        SV.log_change(
            conn, "whatsapp_outbox", wid, "status", None, "awaiting_approval",
            reason=f"由客户回复处理事项 {tid} 的人工确认建议创建；仍须独立审批", actor="web",
        )
        conn.commit()
        return {"ok": True, "created": True, "outbox_id": wid, "status": "awaiting_approval"}
    finally:
        conn.close()


@app.post("/api/reply-review/tasks/{tid}/no-reply-needed")
def reply_review_no_reply_needed(tid: str):
    conn = get_conn()
    try:
        task = _reply_review_row(conn, tid, require_open=True)
        done = now_str()
        conn.execute(
            "UPDATE tasks SET status='done',done_at=?,updated_at=? WHERE id=? AND status='open'",
            (done, done, tid),
        )
        SV.log_change(
            conn, "tasks", tid, "status", "open", "done",
            reason="人工判断客户回复无需继续回复；已完成回复处理事项", actor="web",
        )
        conn.commit()
        return {"ok": True, "task_id": tid, "customer_id": task["customer_id"], "status": "done"}
    finally:
        conn.close()


@app.post("/api/reply-review/tasks/{tid}/next-task")
def reply_review_create_next(tid: str, payload: ReplyReviewNextIn):
    conn = get_conn()
    try:
        task = _reply_review_row(conn, tid, require_open=True)
        action = str(payload.action or "").strip()
        if not action:
            raise HTTPException(400, "下一步 action 必填")
        kind = str(payload.kind or "action").strip()
        if kind not in {"action", "follow_up", "waiting"}:
            raise HTTPException(400, "下一步 kind 仅允许 action / follow_up / waiting")
        if task.get("opportunity_id"):
            existing = conn.execute(
                """SELECT id FROM tasks WHERE customer_id=? AND opportunity_id=? AND status='open' AND action=?
                   AND COALESCE(due_date,'')=COALESCE(?,'') AND kind=? ORDER BY id LIMIT 1""",
                (task["customer_id"], task["opportunity_id"], action, payload.due_date, kind),
            ).fetchone()
        else:
            existing = conn.execute(
                """SELECT id FROM tasks WHERE customer_id=? AND opportunity_id IS NULL AND status='open' AND action=?
                   AND COALESCE(due_date,'')=COALESCE(?,'') AND kind=? ORDER BY id LIMIT 1""",
                (task["customer_id"], action, payload.due_date, kind),
            ).fetchone()
        created = False
        if existing:
            next_id = existing["id"]
        else:
            next_id = IdGen(conn, "tasks", "TSK").next()
            now = now_str()
            conn.execute(
                """INSERT INTO tasks
                   (id,customer_id,event_id,opportunity_id,action,due_date,kind,priority,note,status,is_send,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?, 'open',0,?,?)""",
                (next_id, task["customer_id"], task.get("event_id"), task.get("opportunity_id"), action, payload.due_date,
                 kind, payload.priority, payload.note, now, now),
            )
            SV.log_change(
                conn, "tasks", next_id, "status", None, "open",
                reason=f"由客户回复处理事项 {tid} 创建下一步", actor="web",
            )
            created = True
        done = now_str()
        conn.execute(
            "UPDATE tasks SET status='done',done_at=?,updated_at=? WHERE id=? AND status='open'",
            (done, done, tid),
        )
        SV.log_change(
            conn, "tasks", tid, "status", "open", "done",
            reason=f"客户回复已分流到下一步待办 {next_id}", actor="web",
        )
        conn.commit()
        return {
            "ok": True, "task_id": tid, "next_task_id": next_id,
            "created": created, "customer_id": task["customer_id"],
            "opportunity_id": task.get("opportunity_id"),
        }
    finally:
        conn.close()


@app.post("/api/tasks/{tid}/whatsapp-unavailable")
def mark_task_whatsapp_unavailable(tid: str, payload: WhatsAppUnavailableIn):
    """一键记录：待办里的 WhatsApp 号码核验不可用。

    做三件事；若待办 note 内含备用邮件/备用短邮件，则不关闭待办，
    而是把同一个待办转换为「备用邮件待发送」，让用户继续点击
    「完成并记录」生成邮件时间线事件。

    默认：
    1) 时间线新增一条「WhatsApp 不可用」事件；
    2) 清空对应联系人的 whatsapp 字段，并在备注里说明仅电话备用；
    3) 有备用邮件 → 待办保持 open 并改为邮件预约发送；无备用路线 → 完成待办。
    """
    conn = get_conn()
    try:
        t = conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        if not t:
            raise HTTPException(404, "task not found")
        cid = t["customer_id"]
        contact_id = payload.contact_id or t["event_id"]
        contact = None
        if payload.contact_id:
            contact = conn.execute(
                "SELECT * FROM contacts WHERE id=? AND customer_id=?",
                (payload.contact_id, cid),
            ).fetchone()
        if not contact:
            contact = conn.execute(
                "SELECT * FROM contacts WHERE customer_id=? AND is_primary=1 "
                "ORDER BY id LIMIT 1", (cid,),
            ).fetchone()
        if not contact:
            contact = conn.execute(
                "SELECT * FROM contacts WHERE customer_id=? "
                "ORDER BY is_do_not_send, id LIMIT 1", (cid,),
            ).fetchone()
        contact_id = contact["id"] if contact else None
        phone = payload.phone or (contact["whatsapp"] if contact else None) or (contact["phone"] if contact else None)
        phone = phone or "未指定号码"
        when = payload.checked_at or now_str()
        cname = contact["name"] if contact else "联系人"
        body = (
            f"已核验 {phone}：未找到可用 WhatsApp 账号/无法发送。"
            f"该号码不得作为 WhatsApp 渠道；仅保留为可能电话联系方式。"
        )
        if payload.note:
            body += f"\n补充：{payload.note}"
        body += "\n后续请按该待办备注中的备用邮件/电话路线推进。"
        eid = C.add_event(
            conn, IdGen(conn, "events", "EVT"), cid,
            channel="whatsapp", direction="out", event_type="其他",
            occurred_at_bj=when,
            subject=f"WhatsApp unavailable: {phone}",
            body=body, summary=f"{phone} WhatsApp不可用",
            outcome=f"WhatsApp不可用；{cname} 仅保留电话/邮件备用路线",
            contact_id=contact_id, source="一键标记WhatsApp不可用",
        )
        if eid:
            S.index_events(conn, [eid])
        if contact:
            before_wa = contact["whatsapp"]
            before_notes = contact["notes"]
            new_notes = (
                f"{before_notes or ''}\n{when}：已一键标记 {phone} WhatsApp不可用；"
                "不得作为WA渠道，仅电话备用。"
            ).strip()
            conn.execute("UPDATE contacts SET whatsapp='', notes=? WHERE id=?",
                         (new_notes, contact["id"]))
            SV.log_change(conn, "contacts", contact["id"], "whatsapp", before_wa, "",
                          reason="一键标记WhatsApp不可用", actor="web")
        task_note = t["note"] or ""
        has_fallback = any(x in task_note for x in ("备用短邮件", "备用邮件", "若无WhatsApp", "若无 WhatsApp"))
        if has_fallback:
            new_action = (
                "WhatsApp不可用，改执行备用邮件/电话路线；"
                "发送后点击“完成并记录”生成邮件时间线事件"
            )
            new_note = (
                task_note
                + f"\n\n【系统一键处理记录】{when} 已确认 {phone} WhatsApp不可用；"
                "本待办已自动转换为备用邮件/电话路线。"
            )
            conn.execute(
                "UPDATE tasks SET action=?, status='open', is_send=1, note=?, updated_at=? WHERE id=?",
                (new_action, new_note, now_str(), tid),
            )
            SV.log_change(conn, "tasks", tid, "action", t["action"], new_action,
                          reason="WA不可用后转换备用邮件待办", actor="web")
        else:
            done = now_str()
            conn.execute(
                "UPDATE tasks SET status='done', done_at=?, updated_at=? WHERE id=?",
                (done, done, tid),
            )
            SV.log_change(conn, "tasks", tid, "status", t["status"], "done",
                          reason="一键标记WhatsApp不可用", actor="web")
        conn.commit()
        return {
            "ok": True, "task_id": tid, "event_id": eid, "contact_id": contact_id,
            "fallback_open": bool(has_fallback),
        }
    finally:
        conn.close()


@app.post("/api/tasks/{tid}/email-bounce")
def mark_task_email_bounce(tid: str, payload: EmailBounceIn):
    """一键记录：待办/联系人对应邮箱退信。

    做三件事：
    1) 时间线新增一条「退信」事件；
    2) 将对应联系人邮箱标记为退信并禁发；
    3) 把当前待办标记完成，避免重复提醒。
    """
    conn = get_conn()
    try:
        t = conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        if not t:
            raise HTTPException(404, "task not found")
        cid = t["customer_id"]
        contact = None
        if payload.contact_id:
            contact = conn.execute(
                "SELECT * FROM contacts WHERE id=? AND customer_id=?",
                (payload.contact_id, cid),
            ).fetchone()
        if not contact:
            contact = conn.execute(
                "SELECT * FROM contacts WHERE customer_id=? AND is_primary=1 "
                "ORDER BY id LIMIT 1", (cid,),
            ).fetchone()
        if not contact:
            contact = conn.execute(
                "SELECT * FROM contacts WHERE customer_id=? AND email IS NOT NULL "
                "ORDER BY is_do_not_send, id LIMIT 1", (cid,),
            ).fetchone()
        contact_id = contact["id"] if contact else None
        email = payload.email or (contact["email"] if contact else None) or "未指定邮箱"
        when = payload.bounced_at or now_str()
        subj = payload.subject or t["action"] or "Email returned"
        reason = payload.reason or "系统退信 / The email is returned"
        body = (
            f"邮箱退信：{email}\n"
            f"退信时间：{when} 北京时间\n"
            f"原/相关主题：{subj}\n"
            f"原因：{reason}\n"
            "CRM处理：该邮箱标记为退信/禁发，后续不得继续发送。"
        )
        if payload.note:
            body += f"\n补充：{payload.note}"
        eid = C.add_event(
            conn, IdGen(conn, "events", "EVT"), cid,
            channel="email", direction="in", event_type="退信",
            occurred_at_bj=when,
            subject=f"系统退信/The email is returned: {subj}",
            body=body, summary=f"{email} 退信",
            outcome=f"{email}退信；已标记禁发，需改用备用联系人/渠道",
            contact_id=contact_id, source="一键标记邮箱退信",
        )
        if eid:
            S.index_events(conn, [eid])
        if contact:
            before_dns = contact["is_do_not_send"]
            before_verify = contact["verify_result"]
            before_notes = contact["notes"]
            new_notes = (
                f"{before_notes or ''}\n{when}：一键标记邮箱 {email} 退信；"
                "后续不得继续发送。"
            ).strip()
            conn.execute(
                "UPDATE contacts SET is_do_not_send=1, verify_result='退信', "
                "verify_note=?, notes=? WHERE id=?",
                (reason, new_notes, contact["id"]),
            )
            SV.log_change(conn, "contacts", contact["id"], "is_do_not_send",
                          before_dns, 1, reason="一键标记邮箱退信", actor="web")
            SV.log_change(conn, "contacts", contact["id"], "verify_result",
                          before_verify, "退信", reason="一键标记邮箱退信", actor="web")
        done = now_str()
        conn.execute(
            "UPDATE tasks SET status='done', done_at=?, updated_at=? WHERE id=?",
            (done, done, tid),
        )
        SV.log_change(conn, "tasks", tid, "status", t["status"], "done",
                      reason="一键标记邮箱退信", actor="web")
        conn.commit()
        return {"ok": True, "task_id": tid, "event_id": eid, "contact_id": contact_id}
    finally:
        conn.close()


@app.get("/api/tasks/{tid}/p1-chain")
def get_p1_chain(tid: str):
    """Read-only visualization data for the complete P1 verification/retry/final-result chain."""
    conn = get_conn()
    try:
        try:
            return {"ok": True, "chain": P1RL.chain(conn, tid)}
        except KeyError:
            raise HTTPException(404, "task not found")
    finally:
        conn.close()


@app.get("/api/tasks/{tid}/p1-probe")
def probe_p1_evidence(tid: str):
    """Read current CRM/transport evidence without mutating any delivery state."""
    conn = get_conn()
    try:
        try:
            return {"ok": True, "probe": P1PROBE.probe(conn, tid)}
        except P1VS.VerificationError as e:
            raise HTTPException(409, str(e)) from e
    finally:
        conn.close()


@app.get("/api/tasks/{tid}/p1-disposition")
def get_p1_disposition(tid: str):
    """Read-only safe next-step suggestion based on the latest structured P1 verification."""
    conn = get_conn()
    try:
        try:
            return {"ok": True, "disposition": P1VS.disposition(conn, tid)}
        except P1VS.VerificationError as e:
            raise HTTPException(409, str(e)) from e
    finally:
        conn.close()


@app.get("/api/tasks/{tid}/p1-verifications")
def get_p1_verifications(tid: str):
    conn = get_conn()
    try:
        return {"ok": True, "task_id": tid, "items": P1VS.history(conn, tid)}
    finally:
        conn.close()


@app.post("/api/tasks/{tid}/p1-verifications")
def add_p1_verification(tid: str, payload: P1VerificationIn):
    """Record structured P1 evidence only; never dispatches or changes outbound state."""
    conn = get_conn()
    try:
        try:
            item = P1VS.record(conn, tid, **payload.model_dump())
        except P1VS.VerificationError as e:
            raise HTTPException(409, str(e)) from e
        conn.commit()
        return {"ok": True, "item": item}
    finally:
        conn.close()

@app.post("/api/tasks/{tid}/p1-user-resolution")
def resolve_p1_by_user(tid: str, payload: P1UserResolutionIn):
    """Explicit user disposition for an unresolved P1 send state.

    confirmed sent reconciles CRM only; confirmed not sent records the P1
    evidence needed by existing retry-review gates. This endpoint never
    approves, retries, schedules or sends.
    """
    try:
        return P1_USER_RESOLUTION.resolve(
            tid,
            outcome=payload.outcome,
            sent_at=payload.sent_at,
            note=payload.note,
            actor="web",
        )
    except P1_USER_RESOLUTION.P1UserResolutionError as e:
        raise HTTPException(409, str(e)) from e


@app.post("/api/tasks/{tid}/complete")
def complete_task(tid: str, payload: TaskCompleteIn):
    """完成发送待办；业务实现与自动邮件结果回写共用同一个 service。"""
    conn = get_conn()
    try:
        try:
            if payload.manual_result:
                result = TCS.complete_manual_task(
                    conn, tid,
                    manual_result=payload.manual_result,
                    occurred_at=payload.sent_at,
                    contact_id=payload.contact_id,
                    result_note=payload.result_note,
                    body=payload.body,
                    actor="web",
                )
            else:
                result = TCS.complete_send_task(
                    conn, tid,
                    create_event=payload.create_event,
                    sent_at=payload.sent_at,
                    channel=payload.channel or "email",
                    event_type=payload.event_type,
                    subject=payload.subject,
                    body=payload.body,
                    contact_id=payload.contact_id,
                    update_status=payload.update_status,
                    linkedin_result=payload.linkedin_result,
                    actor="web",
                )
        except TCS.TaskCompletionError as e:
            raise HTTPException(e.status_code, e.detail) from e
        conn.commit()
        return {"ok": True, **result}
    finally:
        conn.close()


@app.patch("/api/customers/{cid}")
def patch_customer(cid: str, payload: CustomerPatch):
    conn = get_conn()
    try:
        before = conn.execute("SELECT status,priority,notes,owner FROM customers WHERE id=?",
                              (cid,)).fetchone()
        sets, vals = [], []
        for f in ("status", "priority", "notes", "owner"):
            v = getattr(payload, f)
            if v is not None:
                sets.append(f"{f}=?")
                vals.append(v)
        if not sets:
            return {"ok": True, "unchanged": True}
        if payload.status is not None and before and before["status"] != payload.status:
            sets.append("status_raw=?")
            vals.append(before["status"])
        sets.append("updated_at=?")
        vals += [now_str(), cid]
        cur = conn.execute(f"UPDATE customers SET {', '.join(sets)} WHERE id=?", vals)
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(404, "customer not found")
        for f in ("status", "priority", "notes", "owner"):
            v = getattr(payload, f)
            if v is not None:
                SV.log_change(conn, "customers", cid, f, before[f] if before else None, v,
                              reason="客户维护", actor="web")
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


@app.get("/workspace.js")
def employee_workspace_javascript():
    # Static only. No signed business data is embedded in this file.
    return FileResponse(os.path.join(WEB,"pilot_workspace.js"),
                        media_type="text/javascript")

@app.get("/workspace.css")
def employee_workspace_stylesheet():
    return FileResponse(os.path.join(WEB,"pilot_workspace.css"),
                        media_type="text/css")


@app.get("/employee-workspace")
def employee_workspace_page(request:Request):
    """Opt-in production full-navigation READ-ONLY page, not legacy app.js."""
    if (os.environ.get("CRM_MULTI_USER_AUTH")!="1" or
            os.environ.get("CRM_EMPLOYEE_WORKSPACE_ENABLED")!="1"):
        raise HTTPException(423,"Employee workspace is disabled")
    if not getattr(request.state,"crm_user_id",None):
        raise HTTPException(401,"Signed employee login required")
    # Reuse actual #view-customers from the original index.html and its
    # styles.css; never load legacy app.js for sales sessions until global
    # mutation paths have owner-bound approval and identity guards.
    actor_id=request.state.crm_user_id
    return HTMLResponse(
        EMPLOYEE_CUSTOMERS_PAGE.page({"username":actor_id,"display_name":actor_id}),
        headers={"Cache-Control":"no-store",
                 "Content-Security-Policy":"default-src 'none'; script-src 'self'; "
                   "style-src 'self'; connect-src 'self'; base-uri 'none'; "
                   "frame-ancestors 'none'"},
    )


@app.get("/")
@app.get("/index.html")
def index(request:Request):
    # Signed canonical 4181 entrance; a direct 4180 page is NOT a login.
    if (os.environ.get("CRM_NATIVE_EMPLOYEE_ROUTING")=="1"
            and COMPANY_SCOPE.active_company()=="LANJING"
            and getattr(request.state,"crm_native_signed_admin",False) is not True):
        url="http://127.0.0.1:4181/"
        if request.url.query:url+="?"+request.url.query
        return RedirectResponse(url=url,status_code=307,
                                headers={"Cache-Control":"no-store"})
    return FileResponse(os.path.join(WEB, "index.html"))


app.mount("/", StaticFiles(directory=WEB, html=True), name="web")

# M6-40: optional native multi-employee scope INSIDE the existing 4180
# process, not a second CRM server or a 4290 reverse-proxy. Disabled in
# production until 4181 and the employee/legacy boundaries are validated.
# The old unmodified Alex router remains the only path when the flag is off.
if os.environ.get("CRM_NATIVE_EMPLOYEE_ROUTING")=="1":
    import multi_sales_native_asgi_m640 as NATIVE_EMPLOYEE
    if os.environ.get("CRM_MULTI_USER_AUTH")=="1":
        raise RuntimeError("Native employee scope requires single verified outer router; legacy M2 guard must stay off")
    app=NATIVE_EMPLOYEE.build_native_app(
        app,db_path=COMPANY_SCOPE.selected_db(),
        signing_secret=SALES_AUTH.shared_secret(),
        website_monitor_runtime=WEBSITE_INQUIRY_SYNC.runtime_snapshot)

# Outermost: track native/legacy requests through full response and side effects.
from release_drain import BarrierASGI
app=BarrierASGI(app,"crm")
