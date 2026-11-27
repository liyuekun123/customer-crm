"""Iris's independently authenticated Hostinger Email MCP on 4193.

Never imports Alex's environment/queue/credentials. Started only after the
independent credential is stored in macOS Keychain and IMAP/SMTP auth passes.
Inbound endpoints are read-only unless authorized by the CRM source's own
account binding. Outbound requires the *current* formal CRM account status,
approved immutable draft identity, and manual approval. There is no fallback.
"""
from __future__ import annotations

import importlib
import base64
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import asynccontextmanager,closing
from pathlib import Path

from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

import multi_sales_iris_dispatch_proof as PROOF
import multi_sales_personal_job_receipt_m646 as RECEIPT
import multi_sales_personal_cancel_m647 as PRIVATE_CANCEL
import multi_sales_personal_enqueue_m652 as PRIVATE_ENQUEUE
import multi_sales_personal_immediate_wire_m700 as PRIVATE_IMMEDIATE
import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as HUB_RUNTIME
import multi_sales_mail_hub_imap_m722 as HUB_IMAP
import multi_sales_mailbox_readonly_pipeline as READONLY_PIPELINE
import multi_sales_mail_hub_supervisor_m660 as SYNTHETIC_SUPERVISOR
import multi_sales_mailbox_synthetic_http_auth as SYNTHETIC_HTTP_AUTH
import multi_sales_mail_hub_outbound_m723 as HUB_OUTBOUND_AUDIT
import multi_sales_mail_hub_supervisor_m726 as HUB_SUPERVISOR
import multi_sales_mailbox_vault_supervisor as VAULT_SUPERVISOR
import multi_sales_mailbox_runtime_pool as VAULT_RUNTIME
import multi_sales_step3_http as STEP3_IMAP
import multi_sales_step3_outbound as STEP3_OUTBOUND
import multi_sales_vault_bootstrap_http_auth as VAULT_BOOTSTRAP_AUTH
import email_reply_builder as THREAD
import multi_sales_imap_attestation_m710 as IMAP_ATTEST
import multi_sales_sent_attestation as SENT_ATTEST
import multi_sales_imap_keychain_m710 as IMAP_KEYCHAIN


BASE=Path(__file__).resolve().parents[1]
MAIL_ROOT=BASE.parent/"luoke-email-mcp"
CRM_DB=BASE/"server/data/lanjing_crm.db"
VAULT_RUNTIME_POOL=VAULT_RUNTIME.RuntimePool(CRM_DB,BASE/"runtime",MAIL_ROOT)
QUEUE=BASE/"runtime/iris_email_outbox.db"
EMAIL="iris@lanjingchemical.com"
PORT=4193
SOURCE=None
ATTESTATION_SEED=None
ATTESTATION_SERVICE="com.lanjing.crm.imap-attestation.4193"
SMTP_RELEASE_ENV="LANJING_MAILHUB_M670_SMTP_RELEASE_ENABLED"
IMMEDIATE_RELEASE_ENV="IRIS_PRIVATE_IMMEDIATE_RELEASE_ENABLED"
MAIL_GATE_VERSION="m671-iris-dual-release-locked-v1"


def _send_release_ready():
    """Two explicit independent gates, plus CURRENT formal CRM owner.

    A released enqueue alone cannot permit an old scheduler job to send.
    This is enforced at the physical SMTP boundary, not just in a UI.
    """
    return (os.environ.get("IRIS_PRIVATE_ENQUEUE_RELEASE_ENABLED")=="1"
            and os.environ.get(SMTP_RELEASE_ENV)=="1"
            and _crm_state())


def _startup_config():
    if os.environ.get("IRIS_MAIL_BRIDGE_LIVE")!="1":
        raise RuntimeError("Iris Email MCP not explicitly commissioned")
    if (os.environ.get("MAIL_USER","").lower()!=EMAIL
        or not os.environ.get("MAIL_PASS")
        or os.environ.get("MAIL_ENV_FILE")!=str(BASE/"runtime/iris_do_not_load_env")
        or os.environ.get("IMAP_HOST")!="imap.hostinger.com"
        or os.environ.get("SMTP_HOST")!="smtp.hostinger.com"
        or os.environ.get("IMAP_PORT")!="993"
        or os.environ.get("SMTP_PORT")!="465"
        or Path(os.environ.get("QUEUE_DB","")).resolve()!=QUEUE.resolve()
        or not MAIL_ROOT.joinpath("http_bridge.py").is_file()):
        raise RuntimeError("Iris independent mailbox / queue / host mismatch")
    if str(MAIL_ROOT.resolve()) not in sys.path:
        sys.path.insert(0,str(MAIL_ROOT.resolve()))
    # The external mail package's config.py is loaded only AFTER the above
    # checks. Never read its old Alex/Luoke .env in this process.
    config=importlib.import_module("config")
    if (config.MAIL_USER!=EMAIL or Path(config.DB_PATH).resolve()!=QUEUE.resolve()
            or config.MAIL_PASS!=os.environ["MAIL_PASS"]):
        raise RuntimeError("Iris mail bridge unexpectedly imported another mailbox")
    return importlib.import_module("http_bridge")


def _load_attestation_seed(*,reader=IMAP_KEYCHAIN.read_seed):
    """Only the physical mailbox process reads the private signing key."""
    if os.environ.get("LANJING_IRIS_IMAP_ATTESTATION_ENABLED")!="1":
        return None
    try:
        seed=reader(ATTESTATION_SERVICE,EMAIL)
        if seed is None:
            raise ValueError("Keychain item not installed")
        IMAP_ATTEST.public_key_b64(seed)
        return seed
    except (OSError,ValueError,IMAP_KEYCHAIN.KeychainAccessError) as exc:
        raise RuntimeError("Iris IMAP attestation key unavailable") from exc


def _attestation_account_id():
    """Re-check the exact active physical mailbox binding, not a caller ID."""
    with closing(sqlite3.connect(
            CRM_DB.resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as conn:
        conn.row_factory=sqlite3.Row
        rows=conn.execute("""SELECT c.id FROM channel_accounts c
            JOIN user_channel_bindings b ON b.account_id=c.id
            JOIN crm_users u ON u.id=b.user_id
            JOIN mailbox_transport_profiles p ON p.mailbox_account_id=c.id
            WHERE c.company_id='LANJING' AND c.channel='email'
              AND c.address_normalized=? AND c.enabled=1
              AND c.verification_status='verified' AND b.active=1
              AND b.permission='owner' AND u.status='active'
              AND u.role IN ('admin','sales') AND p.status='ready'
              AND p.transport_key='http://127.0.0.1:4193'""",
            (EMAIL,)).fetchall()
    if len(rows)!=1:
        raise IMAP_ATTEST.AttestationError(
            "Iris IMAP attestation: mailbox identity not uniquely bound")
    return rows[0]["id"]


def _crm_state():
    """Always query current formal owner, never cache a revoked outbound grant."""
    try:
        with closing(sqlite3.connect(CRM_DB.resolve().as_uri()+"?mode=ro",
                                    uri=True,timeout=5)) as conn:
            conn.row_factory=sqlite3.Row
            row=conn.execute("""SELECT u.status user_status,u.role,c.enabled,
                c.verification_status,b.active,p.status transport_status,
                p.transport_key,c.id FROM crm_users u
                JOIN user_channel_bindings b ON b.user_id=u.id AND b.permission='owner'
                JOIN channel_accounts c ON c.id=b.account_id
                JOIN mailbox_transport_profiles p ON p.mailbox_account_id=c.id
                WHERE u.username=? AND c.company_id='LANJING' AND c.channel='email'""",
                (EMAIL,)).fetchall()
            if len(row)!=1:return False
            a=row[0]
            return (a[0]=="active" and a[1]=="sales" and bool(a[2])
                and a[3]=="verified" and bool(a[4]) and a[5]=="ready"
                and a[6]==f"http://127.0.0.1:{PORT}")
    except (sqlite3.Error,OSError):
        return False


def _guarded_smtp(original_send):
    """Re-check exact CRM-approved bytes against dedicated durable queue."""
    def send(message,*args,**kwargs):
        if not _send_release_ready():
            raise RuntimeError("Iris email dispatch revoked or sender scope mismatch")
        # A queued immediate reply can be retried later after a *pre-SMTP*
        # connection failure. Disabling immediate release must revoke those
        # retries too, not just prevent new HTTP requests.
        with closing(sqlite3.connect(QUEUE.resolve().as_uri()+"?mode=ro",
                                    uri=True,timeout=5)) as queue:
            job=queue.execute("""SELECT mode FROM outbox
                WHERE smtp_message_id=? AND status='sending' LIMIT 2""",
                (str(message.get("Message-ID") or ""),)).fetchall()
            if (len(job)==1 and job[0][0]=="immediate"
                and os.environ.get(IMMEDIATE_RELEASE_ENV)!="1"):
                raise RuntimeError("Iris immediate SMTP release revoked")
        try:
            PROOF.verify_physical_send(CRM_DB,QUEUE,message)
        except PROOF.ApprovalProofError as exc:
            raise RuntimeError("Current Iris CRM approval/queue proof missing") from exc
        return original_send(message,*args,**kwargs)
    return send


@asynccontextmanager
async def lifespan(app):
    global SOURCE,ATTESTATION_SEED
    SOURCE=_startup_config()
    ATTESTATION_SEED=_load_attestation_seed()
    # Both immediate and APScheduler-delayed SMTP must check the employee's
    # CURRENT account grant when the network send actually begins. An already
    # queued job must not escape an administrator's subsequent suspension.
    from importlib import import_module
    smtp=import_module("mailsmtp")
    scheduler=import_module("scheduler")
    original_send=smtp.send_message
    guarded_send=_guarded_smtp(original_send)
    smtp.send_message=guarded_send
    scheduler.send_message=guarded_send
    SOURCE.SVC.send_message=guarded_send
    SOURCE.SVC.ensure_runtime()  # dedicated queue only; no other user's queue
    try:
        yield
    finally:
        HUB_SUPERVISOR.PRODUCTION_POOL.close_all()
        ATTESTATION_SEED=None
        SOURCE.SVC.sched.shutdown(wait=False) if SOURCE.SVC.sched.running else None
        smtp.send_message=original_send
        scheduler.send_message=original_send
        SOURCE.SVC.send_message=original_send


async def health(request):
    ready=bool(SOURCE and _send_release_ready())
    return JSONResponse({"ok":bool(SOURCE),"company_id":"LANJING",
        "mailbox_id":EMAIL,"service":"lanjing-iris-email-mcp",
        "read_only":not ready,"outbound_enabled":ready,
        "mail_gate_version":MAIL_GATE_VERSION,
        "m671_enqueue_release_enabled":
            os.environ.get("IRIS_PRIVATE_ENQUEUE_RELEASE_ENABLED")=="1",
        "m670_smtp_release_enabled":os.environ.get(SMTP_RELEASE_ENV)=="1",
        "m700_immediate_release_enabled":os.environ.get(IMMEDIATE_RELEASE_ENV)=="1",
        "imap_attestation":{"version":IMAP_ATTEST.VERSION,
                            "signing_ready":bool(ATTESTATION_SEED),
                            "challenge_required_for_signature":True},
        "account_isolated":True,"port":PORT,
        "scheduler_running":bool(SOURCE and SOURCE.SVC.sched.running)})


async def account_hub_status(request):
    """Signed read-only owner view for Alex, Iris and future staff on port 4193.

    The existing Iris /health, IMAP and immutable queue endpoints remain
    unchanged. Not a second way to enqueue or send personal mail.
    """
    headers={k.lower():v for k,v in request.headers.items()}
    try:
        actor,account=HUB.verify_headers(request.method,request.url.path,headers)
        status=HUB.inspect_readonly(CRM_DB,actor,account,
                                   iris_source_running=SOURCE is not None)
    except (HUB.MailHubAuthError,HUB.MailHubRegistryError):
        return JSONResponse({"ok":False,"detail":"Account status not authorized"},
                            status_code=401,headers=HUB.NO_STORE)
    return JSONResponse(status,headers=HUB.NO_STORE)


async def account_hub_runtime(request):
    """Shared 4193 control-plane: no queue creation or worker activation."""
    headers={k.lower():v for k,v in request.headers.items()}
    try:
        actor,account=HUB_RUNTIME.verify_headers(
            request.method,request.url.path,headers)
        status=HUB_RUNTIME.inspect_runtime(
            CRM_DB,actor,account,BASE/"runtime",
            iris_source_running=SOURCE is not None)
    except (HUB.MailHubAuthError,HUB.MailHubRegistryError,
            HUB_RUNTIME.RuntimeIsolationError):
        return JSONResponse({"ok":False,"detail":"Account runtime not authorized"},
                            status_code=401,headers=HUB.NO_STORE)
    return JSONResponse(status,headers=HUB.NO_STORE)


async def account_hub_signed_scan(request):
    """M722 reserved 4193 shadow ingress, disabled in production by default.

    Explicit, separate commission is required before any live IMAP read.
    Existing CRM 4180 continues to use original 4192 and 4193 endpoints.
    """
    return await HUB_IMAP.fetch_signed(
        request,database=CRM_DB,
        key_file=BASE/"runtime/imap_attestation_public_keys.json")


async def account_hub_vault_imap_readiness(request):
    """Signed 4193 owner route; no secrets or mailbox access by default.

    This is a route integration checkpoint, NOT a live IMAP scan. It
    deliberately does not run the pipeline in the HTTP parent process.
    """
    headers={k.lower():v for k,v in request.headers.items()}
    try:
        actor,account=HUB.verify_headers(request.method,request.url.path,headers)
        HUB.inspect_readonly(CRM_DB,actor,account)
    except (HUB.MailHubAuthError,HUB.MailHubRegistryError,
            OSError,sqlite3.Error):
        return JSONResponse({"ok":False,"status":"not_authorized"},
                            status_code=401,headers=HUB.NO_STORE)
    return JSONResponse({
        "ok":True,"account_id":account,
        "pipeline_available":callable(READONLY_PIPELINE.execute),
        "credential_source":"crm_server_vault",
        "imap_shadow_commissioned":False,
        "real_imap_connected":False,"send_enabled":False,
        "status":"worker_route_not_commissioned",
    },headers=HUB.NO_STORE)


async def account_hub_vault_imap_synthetic(request):
    """Signed 4193 -> actual OS child IPC, strictly test-fixture only."""
    headers={k.lower():v for k,v in request.headers.items()}
    try:
        actor,account=SYNTHETIC_HTTP_AUTH.verify_headers(request.method,request.url.path,headers)
        supervisor=getattr(request.app.state,"synthetic_vault_imap_supervisor",None)
        if (os.environ.get("CRM_TEST_MODE")!="1"
                or not isinstance(supervisor,SYNTHETIC_SUPERVISOR.SyntheticMailboxSupervisor)
                or CRM_DB.resolve()!=supervisor.database):
            return JSONResponse({"ok":False,"status":"not_commissioned"},
                                status_code=423,headers=HUB.NO_STORE)
        HUB.inspect_readonly(CRM_DB,actor,account)
        result=supervisor.request(actor,account,{"action":"readonly_vault_imap_mock"})
        return JSONResponse(result,headers=HUB.NO_STORE)
    except (HUB.MailHubAuthError,HUB.MailHubRegistryError,
            SYNTHETIC_SUPERVISOR.SupervisorError,ValueError,OSError,sqlite3.Error):
        return JSONResponse({"ok":False,"status":"not_authorized"},
                            status_code=401,headers=HUB.NO_STORE)


async def account_hub_outbound_readiness(request):
    """M723 owner-signed queue reconciliation report. NEVER dispatch."""
    headers={k.lower():v for k,v in request.headers.items()}
    try:
        actor,account=HUB_OUTBOUND_AUDIT.verify_headers(
            request.method,request.url.path,headers)
        report=HUB_OUTBOUND_AUDIT.inspect_readonly(
            CRM_DB,actor,account,BASE/"runtime")
    except (HUB_OUTBOUND_AUDIT.OutboundAuditError,
            HUB.MailHubAuthError,HUB.MailHubRegistryError):
        return JSONResponse(
            {"ok":False,"status":"not_authorized_or_unavailable"},
            status_code=401,headers=HUB.NO_STORE)
    return JSONResponse(report,headers=HUB.NO_STORE)


async def account_hub_vault_worker_bootstrap(request):
    """Owner-signed, explicitly commissioned Vault worker bootstrap.

    No sending or scheduling. Explicit persistent mode retains an isolated
    per-mailbox original-engine process without enabling mail operations.
    Existing Iris service lifecycle and all legacy routes are untouched.
    """
    headers={k.lower():v for k,v in request.headers.items()}
    try:
        actor,account=VAULT_BOOTSTRAP_AUTH.verify_headers(
            request.method,request.url.path,headers)
        HUB.inspect_readonly(CRM_DB,actor,account)
    except (VAULT_BOOTSTRAP_AUTH.BootstrapAuthDenied,
            HUB.MailHubAuthError,HUB.MailHubRegistryError):
        return JSONResponse({'ok':False,'status':'not_authorized'},
                            status_code=401,headers=HUB.NO_STORE)
    if request.url.query:
        return JSONResponse({'ok':False,'status':'invalid_query'},
                            status_code=400,headers=HUB.NO_STORE)
    if os.environ.get('LANJING_4193_VAULT_WORKER_BOOTSTRAP_ENABLED')!='1':
        return JSONResponse({'ok':False,'status':'vault_worker_not_commissioned'},
                            status_code=423,headers=HUB.NO_STORE)
    try:
        from starlette.concurrency import run_in_threadpool
        if os.environ.get('LANJING_4193_PERSISTENT_RUNTIME_ENABLED')=='1':
            result=await run_in_threadpool(
                VAULT_RUNTIME_POOL.activate,actor,account,enabled=True)
        else:
            supervisor=VAULT_SUPERVISOR.VaultMailboxSupervisor(
                CRM_DB,BASE/'runtime',MAIL_ROOT)
            result=await run_in_threadpool(supervisor.bootstrap,actor,account,
                                           enabled=True)
    except (VAULT_SUPERVISOR.SupervisorDenied,VAULT_RUNTIME.RuntimeDenied):
        return JSONResponse({'ok':False,'status':'worker_bootstrap_refused'},
                            status_code=403,headers=HUB.NO_STORE)
    return JSONResponse(result,headers=HUB.NO_STORE)


async def account_hub_step3_imap(request):
    """Single 4193 signed entry for any owner's original-engine IMAP worker.

    Default OFF; no account-specific legacy port, Keychain mail secret,
    SMTP dispatcher or CRM record mutation. Customer-side ingestion keeps
    using the existing signed M710 cursor and application pipeline.
    """
    return await STEP3_IMAP.handle(
        request,database=CRM_DB,runtime_root=BASE/'runtime',
        pool=VAULT_RUNTIME_POOL,
        pin_file=BASE/'runtime/imap_attestation_public_keys.json')


async def account_hub_step3_outbound(request):
    """Per-account signed v2 queue and original 4192 SMTP, off by default."""
    return await STEP3_OUTBOUND.handle(
        request,database=CRM_DB,root=BASE/'runtime',
        pool=VAULT_RUNTIME_POOL)


async def account_hub_worker_readiness(request):
    """M726 future unified 4193 audit supervisor; OFF by default.

    Signed GET only. No public process control, worker restart, queue
    mutation, credential lookup, SMTP or IMAP. A crash is quarantined.
    """
    headers={k.lower():v for k,v in request.headers.items()}
    actor=None
    account=None
    try:
        actor,account=HUB_SUPERVISOR.verify_headers(
            request.method,request.url.path,headers)
        # First verify owner even while disabled: never reveal whether a
        # different employee's account is commissioned.
        HUB.inspect_readonly(CRM_DB,actor,account)
    except (HUB_SUPERVISOR.SupervisorGuardError,
            HUB.MailHubAuthError,HUB.MailHubRegistryError):
        # If a valid signed owner request now fails the separate formal
        # entitlement check, retire *that owner's* existing audit child.
        # An invalid signature or a foreign actor cannot terminate it.
        if actor and account:
            HUB_SUPERVISOR.PRODUCTION_POOL.invalidate_owned_account(actor,account)
        return JSONResponse({"ok":False,"status":"not_authorized"},
                            status_code=401,headers=HUB.NO_STORE)
    if request.url.query:
        # Authenticated route is a fixed GET snapshot, not a general
        # email-id or command proxy into the child process.
        return JSONResponse({"ok":False,"status":"invalid_query"},
                            status_code=400,headers=HUB.NO_STORE)
    if os.environ.get(HUB_SUPERVISOR.ENABLED_ENV)!="1":
        return JSONResponse({"ok":False,"status":"supervisor_not_commissioned"},
                            status_code=423,headers=HUB.NO_STORE)
    try:
        from starlette.concurrency import run_in_threadpool
        report=await run_in_threadpool(
            HUB_SUPERVISOR.PRODUCTION_POOL.audit,actor,account)
    except (HUB_SUPERVISOR.SupervisorGuardError,
            HUB.MailHubAuthError,HUB.MailHubRegistryError):
        return JSONResponse({"ok":False,"status":"worker_reconciliation_required"},
                            status_code=503,headers=HUB.NO_STORE)
    return JSONResponse(report,headers=HUB.NO_STORE)


async def _blocked(request):
    return JSONResponse({"ok":False,"status":"locked","detail":
        "Independent Iris Email MCP has not been verified and authorized"},status_code=423)


async def outbound(request):
    if not _crm_state():
        return await _blocked(request)
    # Even after the account is commissioned, a random localhost caller must
    # never be able to bypass the signed employee-specific enqueue protocol.
    # Do not change Alex's separate 4192 /email/schedule implementation.
    return JSONResponse({"ok":False,"status":"signed_enqueue_required"},
                        status_code=403,headers={"Cache-Control":"no-store"})


async def private_enqueue(request):
    """4193 authenticated write boundary: exact intent, exact job, no blind retry."""
    from starlette.concurrency import run_in_threadpool
    no_store={"Cache-Control":"no-store","X-Content-Type-Options":"nosniff"}
    if not _send_release_ready():
        return JSONResponse({"ok":False,"status":"enqueue_not_commissioned"},
                            status_code=423,headers=no_store)
    if SOURCE is None:
        return JSONResponse({"ok":False,"status":"unavailable"},
                            status_code=503,headers=no_store)
    try:
        size=int(request.headers.get("content-length") or "0")
    except ValueError:size=PRIVATE_ENQUEUE.MAX_BYTES+1
    if size>PRIVATE_ENQUEUE.MAX_BYTES:
        return JSONResponse({"ok":False,"status":"invalid_request"},
                            status_code=413,headers=no_store)
    body=await request.body()
    try:
        actor,envelope=PRIVATE_ENQUEUE.verify(request.method,request.url.path,
            {k.lower():v for k,v in request.headers.items()},body)
    except (PRIVATE_ENQUEUE.EnqueueAuthError,KeyError,TypeError):
        return JSONResponse({"ok":False,"status":"enqueue_not_authorized"},
                            status_code=401,headers=no_store)
    if not PRIVATE_ENQUEUE.authorized_intent(CRM_DB,actor,envelope):
        return JSONResponse({"ok":False,"status":"enqueue_not_authorized"},
                            status_code=401,headers=no_store)
    payload=envelope["payload"]
    try:
        PROOF.verify_live(CRM_DB,payload,mode="schedule",
                          worker_sender=EMAIL,
                          worker_endpoint=f"http://127.0.0.1:{PORT}")
    except PROOF.ApprovalProofError:
        return JSONResponse({"ok":False,"status":"approval_mismatch"},
                            status_code=403,headers=no_store)
    # Query before writing. An existing *different* message, an already-sent
    # message, or an uncertain queue state all block another enqueue.
    try:
        before=await run_in_threadpool(SOURCE.SVC.schedule_get_result,
                                       envelope["email_id"])
    except Exception:
        return JSONResponse({"ok":False,"status":"needs_reconcile"},
                            status_code=503,headers=no_store)
    if before.get("ok"):
        if PRIVATE_ENQUEUE.exact_pending(before,envelope):
            return JSONResponse({"ok":True,"status":"scheduled",
                "external_id":envelope["email_id"],"request_hash":envelope["request_hash"],
                "send_at_beijing":envelope["send_at_beijing"],
                "msgid":before["msgid"],"durable_replay":True},headers=no_store)
        return JSONResponse({"ok":False,"status":"idempotency_conflict"},
                            status_code=409,headers=no_store)
    if before.get("status")!="not_found":
        return JSONResponse({"ok":False,"status":"needs_reconcile"},
                            status_code=503,headers=no_store)
    try:
        acknowledged=await run_in_threadpool(
            SOURCE.SVC.schedule_add_result,to=payload["to"],cc=payload["cc"],
            subject=payload["subject"],body=payload["body"],html=payload["html"],
            attachments=payload["attachments"],approved=True,
            send_at_beijing=payload["send_at_beijing"],
            external_id=payload["external_id"],request_hash=payload["request_hash"],
            in_reply_to=payload["in_reply_to"],references=payload["references"])
        stored=await run_in_threadpool(SOURCE.SVC.schedule_get_result,
                                      envelope["email_id"])
    except Exception:
        return JSONResponse({"ok":False,"status":"needs_reconcile"},
                            status_code=503,headers=no_store)
    # The initial service ACK does not include the scheduled timestamp;
    # the durable read is the authority, not the HTTP result alone.
    if (not PRIVATE_ENQUEUE.exact_pending(stored,envelope)
        or not acknowledged.get("ok")
        or acknowledged.get("external_id")!=envelope["email_id"]
        or acknowledged.get("request_hash")!=envelope["request_hash"]
        or acknowledged.get("msgid")!=stored["msgid"]):
        return JSONResponse({"ok":False,"status":"needs_reconcile"},
                            status_code=409,headers=no_store)
    return JSONResponse({"ok":True,"status":"scheduled",
        "external_id":envelope["email_id"],"request_hash":envelope["request_hash"],
        "send_at_beijing":envelope["send_at_beijing"],
        "msgid":stored["msgid"],"durable_replay":False},headers=no_store)


async def private_immediate_send(request):
    """Single owner-signed send-now attempt; durable read first, never blind retry."""
    from starlette.concurrency import run_in_threadpool
    no_store={"Cache-Control":"no-store","X-Content-Type-Options":"nosniff"}
    if not _send_release_ready() or os.environ.get(IMMEDIATE_RELEASE_ENV)!="1":
        return JSONResponse({"ok":False,"status":"not_commissioned"},status_code=423,headers=no_store)
    if SOURCE is None:
        return JSONResponse({"ok":False,"status":"unavailable"},status_code=503,headers=no_store)
    try: declared=int(request.headers.get("content-length") or "0")
    except ValueError: declared=PRIVATE_IMMEDIATE.MAX_BYTES+1
    if declared>PRIVATE_IMMEDIATE.MAX_BYTES:
        return JSONResponse({"ok":False,"status":"invalid_request"},status_code=413,headers=no_store)
    body=await request.body()
    try:
        actor,envelope=PRIVATE_IMMEDIATE.verify(request.method,request.url.path,
            {k.lower():v for k,v in request.headers.items()},body)
    except (PRIVATE_IMMEDIATE.ImmediateAuthError,KeyError,TypeError):
        return JSONResponse({"ok":False,"status":"unauthorized"},status_code=401,headers=no_store)
    if not PRIVATE_IMMEDIATE.authorized_intent(CRM_DB,actor,envelope):
        return JSONResponse({"ok":False,"status":"unauthorized"},status_code=401,headers=no_store)
    payload=envelope["payload"]
    try:
        PROOF.verify_live(CRM_DB,payload,mode="send",
                          worker_sender=EMAIL,worker_endpoint=f"http://127.0.0.1:{PORT}")
        # Recheck same commercial, contact, local-hour and thread policy at
        # the actual remote boundary; approval proof alone is not sufficient.
        import email_outbox_service as EOS
        import email_local_hours_policy as HOURS
        with closing(sqlite3.connect(CRM_DB.resolve().as_uri()+"?mode=ro",
                                    uri=True,timeout=6)) as conn:
            conn.row_factory=sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            found=conn.execute("SELECT * FROM email_outbox WHERE id=?",
                               (envelope["email_id"],)).fetchone()
            if not found:
                raise ValueError("Approved source unavailable")
            frozen=dict(found)
            parent=conn.execute("SELECT * FROM email_inbound WHERE id=?",
                                (frozen.get("reply_to_inbound_id"),)).fetchone()
            if not parent:
                raise ValueError("Missing original inbound reply")
            source=dict(parent)
            mid,refs=THREAD.reply_thread_fields(source)
            try: stored_refs=json.loads(frozen.get("references_json") or "[]")
            except (TypeError,ValueError): stored_refs=[]
            if (not frozen.get("reply_to_inbound_id") or frozen.get("send_at_beijing")
                or source.get("mailbox_account_id")!=frozen.get("mailbox_account_id")
                or source.get("customer_id")!=frozen.get("customer_id")
                or mid!=frozen.get("in_reply_to") or refs!=stored_refs
                or source.get("from_addr","").casefold()!=str(frozen.get("to_addr") or "").casefold()
                or not THREAD.has_matching_parent_quote(
                    frozen.get("body_text"),frozen.get("body_html"),source)
                or HOURS.plan_errors(conn,frozen,"send_now")
                or EOS.pre_send_errors(conn,frozen,"send_now")):
                raise ValueError("Immediate send commercial safety policy blocked")
    except (PROOF.ApprovalProofError,ValueError,sqlite3.Error):
        return JSONResponse({"ok":False,"status":"approval_or_policy_mismatch"},
                            status_code=403,headers=no_store)
    try: prior=await run_in_threadpool(SOURCE.SVC.schedule_get_result,envelope["email_id"])
    except Exception:
        return JSONResponse({"ok":False,"status":"needs_reconcile"},status_code=503,headers=no_store)
    if prior.get("ok"):
        if (prior.get("external_id")==envelope["email_id"]
            and prior.get("request_hash")==envelope["request_hash"]
            and prior.get("mode")=="immediate"):
            return JSONResponse({"ok":True,"status":"receipt_only","durable_replay":True,
                "external_id":envelope["email_id"]},headers=no_store)
        return JSONResponse({"ok":False,"status":"idempotency_conflict"},status_code=409,headers=no_store)
    if prior.get("status")!="not_found":
        return JSONResponse({"ok":False,"status":"needs_reconcile"},status_code=503,headers=no_store)
    # Physical SMTP can happen here, but only after the 4180 one-use durable
    # claim, signed owner assertion and all live source/SMTP proof checks.
    try:
        await run_in_threadpool(SOURCE.SVC.smtp_send_result,
            to=payload["to"],cc=payload["cc"],subject=payload["subject"],
            body=payload["body"],html=payload["html"],
            attachments=payload["attachments"],approved=True,
            external_id=payload["external_id"],request_hash=payload["request_hash"],
            in_reply_to=payload["in_reply_to"],references=payload["references"])
    except Exception:
        return JSONResponse({"ok":False,"status":"needs_reconcile"},status_code=503,headers=no_store)
    # Never claim SMTP delivery from this untrusted HTTP ACK.
    return JSONResponse({"ok":True,"status":"receipt_required",
        "external_id":envelope["email_id"],"safe_to_auto_retry":False},
        headers=no_store)


async def queue_action(request):
    if not _crm_state():return await _blocked(request)
    path=request.url.path
    if path=="/email/jobs" or path.startswith("/email/jobs/"):
        # Historical unsigned queue-list/job endpoints must NOT suddenly
        # disclose personal mail when a future operator enables outbound.
        # The only supported reader is the HMAC + CRM owner-verified route.
        return JSONResponse({"ok":False,"status":"signed_receipt_required"},
                            status_code=403,headers={"Cache-Control":"no-store"})
    if path=="/email/cancel":
        # IMPORTANT: an outbound-enabled mailbox does not authorize a random
        # localhost HTTP caller to cancel another person's durable job.
        # Only the signed, CRM-intent-validated M6-47 route may cancel Iris.
        return JSONResponse({"ok":False,"status":"signed_cancel_required"},
                            status_code=403,headers={"Cache-Control":"no-store"})
    return await _blocked(request)


async def private_cancel(request):
    """Signed 4180 cancellation; sender pause does NOT prevent safe revocation.

    Both the current CRM cancel_requested intent and the exact pending 4193
    job are verified before asking the underlying scheduler to cancel. A
    missing formal schema locks the endpoint, without writing business data.
    """
    from starlette.concurrency import run_in_threadpool
    no_store={"Cache-Control":"no-store","X-Content-Type-Options":"nosniff"}
    try:declared_size=int(request.headers.get("content-length") or "0")
    except ValueError:declared_size=PRIVATE_CANCEL.MAX_BODY+1
    if declared_size>PRIVATE_CANCEL.MAX_BODY:
        return JSONResponse({"ok":False,"status":"invalid_cancel_request"},
                            status_code=413,headers=no_store)
    raw=await request.body()
    headers={k.lower():v for k,v in request.headers.items()}
    try:
        actor,data=PRIVATE_CANCEL.verify(request.method,request.url.path,
                                         headers,raw)
        allowed=PRIVATE_CANCEL.authorized_intent(CRM_DB,actor,data)
    except PRIVATE_CANCEL.CancelAuthError:
        allowed=False
    if not allowed:
        return JSONResponse({"ok":False,"status":"cancel_not_authorized"},
                            status_code=401,headers=no_store)
    if SOURCE is None:
        return JSONResponse({"ok":False,"status":"unavailable"},
                            status_code=503,headers=no_store)
    try:
        current=await run_in_threadpool(SOURCE.SVC.schedule_get_result,
                                        data["email_id"])
        if not PRIVATE_CANCEL.exact_pending_remote(current,data,allowed):
            return JSONResponse({"ok":False,"status":"needs_reconcile"},
                                status_code=409,headers=no_store)
        cancelled=await run_in_threadpool(SOURCE.SVC.schedule_cancel_result,
                                          data["msgid"])
        # Do not trust a cancellation ACK alone. Retrieve the durable result.
        verified=await run_in_threadpool(SOURCE.SVC.schedule_get_result,
                                         data["email_id"])
        if (cancelled.get("ok") is not True or verified.get("ok") is not True
            or verified.get("external_id")!=data["email_id"]
            or verified.get("request_hash")!=data["request_hash"]
            or verified.get("msgid")!=data["msgid"]
            or verified.get("status")!="cancelled"):
            return JSONResponse({"ok":False,"status":"needs_reconcile"},
                                status_code=409,headers=no_store)
    except Exception:
        return JSONResponse({"ok":False,"status":"needs_reconcile"},
                            status_code=503,headers=no_store)
    return JSONResponse({"ok":True,"status":"cancelled",
                         "external_id":data["email_id"],
                         "safe_to_auto_retry":False},headers=no_store)


async def private_job_receipt(request):
    """Safe 4180->4193 read-only reconciliation even while Iris is disabled.

    No public job-list and no unauthenticated job-identifier oracle. A signed
    service assertion alone is insufficient: we independently confirm owner
    and frozen personal mailbox against the FORMAL CRM DB in read-only mode.
    This never invokes _crm_state(), which controls *outbound*, not receipts.
    """
    headers={k.lower():v for k,v in request.headers.items()}
    try:
        actor,email_id=RECEIPT.verify_headers(request.method,request.url.path,headers)
        authorized=RECEIPT.approved_owner(CRM_DB,actor,email_id)
    except RECEIPT.ReceiptAuthError:
        authorized=False
    if not authorized:
        return JSONResponse({"ok":False,"detail":"Private receipt not authorized"},
                            status_code=401,headers={"Cache-Control":"no-store"})
    if SOURCE is None:
        return JSONResponse({"ok":False,"status":"unavailable"},status_code=503,
                            headers={"Cache-Control":"no-store"})
    try:
        from starlette.concurrency import run_in_threadpool
        job=await run_in_threadpool(SOURCE.SVC.schedule_get_result,email_id)
        if job.get("ok") and job.get("external_id")!=email_id:
            return JSONResponse({"ok":False,"status":"unavailable"},
                                status_code=409,headers={"Cache-Control":"no-store"})
        clean=RECEIPT.clean_receipt(job)
    except Exception:
        return JSONResponse({"ok":False,"status":"unavailable"},status_code=503,
                            headers={"Cache-Control":"no-store"})
    return JSONResponse(clean,status_code=200 if clean["ok"] else 404,
                        headers={"Cache-Control":"no-store",
                                 "X-Content-Type-Options":"nosniff"})


async def imap_action(request):
    if not SOURCE:return await _blocked(request)
    # IMAP commands do not authorize outbound, nor mutate the CRM; distinct
    # sync cursors / receipts live under the mailbox account ID in CRM.
    methods={"/imap/readiness":"imap_readiness",
             "/imap/bootstrap":"imap_bootstrap",
             "/imap/history-search":"imap_history_search",
             "/imap/thread-headers":"imap_thread_headers",
             "/imap/replies":"imap_replies",
             "/imap/bounces":"imap_bounces"}
    method=methods.get(request.url.path)
    handler=getattr(SOURCE,method,None) if method else None
    if not handler:return await _blocked(request)
    if request.url.path=="/imap/history-search":
        params=await request.json()
        challenge=params.get("receipt_nonce") if isinstance(params,dict) else None
        if not challenge or not IMAP_ATTEST.NONCE_PATTERN.fullmatch(challenge):
            return JSONResponse({"ok":False,"status":"nonce_required"},status_code=422)
        if (params.get("folder")!="Sent" or ATTESTATION_SEED is None):
            return JSONResponse({"ok":False,"status":"signed_sent_unavailable"},status_code=503)
        try:
            from starlette.concurrency import run_in_threadpool
            import multi_sales_sent_single_session as SENT_SINGLE
            result=await run_in_threadpool(SENT_SINGLE.collect,SOURCE.SVC,params.get("criterion"))
            if (result.get("total_matches")!=1 or result.get("returned")!=1
                or result.get("truncated") or len(result.get("items",[]))!=1
                or result.get("criterion")!=params.get("criterion")):
                raise IMAP_ATTEST.AttestationError("Sent match not unique")
            item=result["items"][0]
            uid=str(item.get("uid") or "")
            if not uid.isdigit() or int(uid)<1 or item.get("folder")!="Sent":
                raise IMAP_ATTEST.AttestationError("Invalid Sent UID")
            signed=SENT_ATTEST.sign(result,private_seed=ATTESTATION_SEED,
                account_id=_attestation_account_id(),mailbox_id=EMAIL,
                nonce=challenge,criterion=params.get("criterion"))
        except Exception:
            return JSONResponse({"ok":False,"status":"signed_sent_unavailable"},status_code=503)
        return JSONResponse(signed,headers={"Cache-Control":"no-store"})
    if request.url.path not in ("/imap/replies","/imap/bounces"):
        return await handler(request)
    params=await request.json()
    challenge=params.get("receipt_nonce") if isinstance(params,dict) else None
    if challenge and (not isinstance(challenge,str) or
                      not IMAP_ATTEST.NONCE_PATTERN.fullmatch(challenge)):
        return JSONResponse({"ok":False,"status":"bad_attestation_nonce"},
                            status_code=422)
    # Compatibility: an old 4180 caller without a challenge still reads
    # unsigned data. It MUST NOT label this as signed. Only new signed
    # requests with a nonce receive the local mailbox service's attestation.
    response=await handler(request)
    if not challenge or ATTESTATION_SEED is None or response.status_code!=200:
        return response
    try:
        result=json.loads(response.body)
        if not result.get("ok"):
            return response
        signed=IMAP_ATTEST.sign_scan(
            result,private_seed=ATTESTATION_SEED,
            account_id=_attestation_account_id(),mailbox_id=EMAIL,
            endpoint=request.url.path,request_nonce=challenge,
            folder=str(params.get("folder") or "INBOX"),
            after_uid=int(params.get("after_uid") or 0))
    except (ValueError,TypeError,sqlite3.Error,
            IMAP_ATTEST.AttestationError):
        return JSONResponse({"ok":False,"status":"imap_attestation_unavailable"},
                            status_code=503)
    return JSONResponse(signed,headers={"Cache-Control":"no-store",
                                       "X-Content-Type-Options":"nosniff"})


app=Starlette(debug=False,lifespan=lifespan,routes=[
    Route("/health",health,methods=["GET"]),
    Route("/_internal/mailboxes/{account_id}/status",account_hub_status,methods=["GET"]),
    Route("/_internal/mailboxes/{account_id}/runtime",account_hub_runtime,methods=["GET"]),
    Route("/_internal/mailboxes/{account_id}/imap/{stream}",
          account_hub_signed_scan,methods=["POST"]),
    Route("/_internal/mailboxes/{account_id}/vault-imap-synthetic",
          account_hub_vault_imap_synthetic,methods=["GET"]),
    Route("/_internal/mailboxes/{account_id}/vault-imap-readiness",
          account_hub_vault_imap_readiness,methods=["GET"]),
    Route("/_internal/mailboxes/{account_id}/outbound-readiness",
          account_hub_outbound_readiness,methods=["GET"]),
    Route("/_internal/mailboxes/{account_id}/worker-readiness",
          account_hub_worker_readiness,methods=["GET"]),
    Route("/_internal/mailboxes/{account_id}/vault-worker-bootstrap",
          account_hub_vault_worker_bootstrap,methods=["GET"]),
    Route("/_internal/mailboxes/{account_id}/step3/imap/{stream}",
          account_hub_step3_imap,methods=["POST"]),
    Route("/_internal/employee-mail/{account_id}/{operation}/{email_id}",
          account_hub_step3_outbound,methods=["GET","POST"]),
    Route("/_internal/iris/enqueue/{ref}",private_enqueue,methods=["POST"]),
    Route("/_internal/iris/send-immediate/{ref}",private_immediate_send,methods=["POST"]),
    Route("/_internal/iris/jobs/{ref}",private_job_receipt,methods=["GET"]),
    Route("/_internal/iris/cancel/{ref}",private_cancel,methods=["POST"]),
    Route("/email/send",outbound,methods=["POST"]),
    Route("/email/schedule",outbound,methods=["POST"]),
    Route("/email/cancel",queue_action,methods=["POST"]),
    Route("/email/jobs",queue_action,methods=["GET"]),
    Route("/email/jobs/{ref}",queue_action,methods=["GET"]),
    Route("/imap/readiness",imap_action,methods=["POST"]),
    Route("/imap/bootstrap",imap_action,methods=["POST"]),
    Route("/imap/history-search",imap_action,methods=["POST"]),
    Route("/imap/thread-headers",imap_action,methods=["POST"]),
    Route("/imap/replies",imap_action,methods=["POST"]),
    Route("/imap/bounces",imap_action,methods=["POST"]),
])
