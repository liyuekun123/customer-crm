"""Independent per-employee SMTP worker; no shared global Iris/Alex sender.

Runs only on loopback with a *separately commissioned* v2 account queue,
per-mailbox SMTP Keychain credentials, and account-scoped signing material.
No new worker is started and no live credentials are read by importing this.
The currently installed 4200-4215 IMAP bridges are unaffected.
"""
from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import mimetypes
import os
import smtplib
import sqlite3
import sqlite_connection_policy as SQLITE
import ssl
from contextlib import asynccontextmanager,closing
from email.message import EmailMessage
from email.utils import getaddresses
from pathlib import Path

from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.concurrency import run_in_threadpool

import multi_sales_employee_queue_v2 as QUEUE
import multi_sales_employee_transport_protocol as CONTROL
import multi_sales_iris_dispatch_proof as PROOF

SMTP_HOST="smtp.hostinger.com"
SMTP_PORT=465
NO_STORE={"Cache-Control":"private, no-store",
          "X-Content-Type-Options":"nosniff"}
LIVE_FLAG="LANJING_EMPLOYEE_SMTP_RELEASE_ENABLED"
PROCESS_FLAG="LANJING_EMPLOYEE_WORKER_LIVE"


class SMTPWorkerRefused(RuntimeError):
    pass


def _owner_active(crm_db:Path,identity:CONTROL.Identity):
    """No global cached send permission: read formal CRM for each claim."""
    identity.validate()
    if identity.endpoint=='http://127.0.0.1:4193':
        # The single 4193 hub can serve both admin Alex (alexli login alias)
        # and sales Iris. Ownership is proved by their unique CURRENT CRM
        # binding, not by comparing a username to an email address. Release
        # and writer exclusivity are independently enforced by the caller.
        import multi_sales_mail_hub_m658 as HUB
        try:
            with closing(SQLITE.read_only(Path(crm_db), timeout=6)) as db:
                db.row_factory=sqlite3.Row
                db.execute('PRAGMA query_only=ON')
                row=HUB._mailbox(db,identity.owner_user_id,
                                 identity.mailbox_account_id)
                return bool(row['email']==identity.sender
                    and row['enabled']==1
                    and row['verification_status']=='verified'
                    and row['transport_key']==identity.endpoint
                    and row['transport_status']=='ready')
        except (sqlite3.Error,HUB.MailHubRegistryError,OSError):
            return False
    try:
        with closing(SQLITE.read_only(Path(crm_db), timeout=6)) as conn:
            conn.row_factory=sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            rows=conn.execute("""SELECT u.username,u.role,u.status,
                    c.enabled,c.verification_status,b.permission,b.active,
                    p.transport_key,p.status transport_status
                FROM crm_users u
                JOIN user_channel_bindings b ON b.user_id=u.id
                JOIN channel_accounts c ON c.id=b.account_id
                LEFT JOIN mailbox_transport_profiles p ON p.mailbox_account_id=c.id
                WHERE u.id=? AND c.id=? AND c.company_id='LANJING'
                  AND c.channel='email'""",
                (identity.owner_user_id,identity.mailbox_account_id)).fetchall()
            if len(rows)!=1:return False
            r=rows[0]
            if not (r["username"]==identity.sender and r["role"]=="sales"
                    and r["status"]=="active" and r["enabled"]==1
                    and r["verification_status"]=="verified"
                    and r["permission"]=="owner" and r["active"]==1
                    and r["transport_key"]==identity.endpoint
                    and r["transport_status"]=="ready"):
                return False
            other=conn.execute("""SELECT COUNT(*) FROM user_channel_bindings b
                JOIN channel_accounts a ON a.id=b.account_id
                WHERE b.account_id=? AND b.permission='owner'""",
                (identity.mailbox_account_id,)).fetchone()[0]
            if other!=1:return False
            duplicate=conn.execute("""SELECT COUNT(*) FROM mailbox_transport_profiles
                WHERE transport_key=? AND mailbox_account_id<>?""",
                (identity.endpoint,identity.mailbox_account_id)).fetchone()[0]
            return duplicate==0
    except (sqlite3.Error,OSError):
        return False


def _commercial_send_guard(crm_db:Path,job:dict,*,now_beijing=None):
    """Legacy read-only business-hours diagnostic; NOT a physical send gate.

    After human approval, a customer-local schedule is validated before the
    immutable 4193 job is enqueued. The scheduled worker only waits until due;
    dispatch latency must not invalidate a previously accepted queue item.
    """
    from datetime import datetime,timedelta,time
    from zoneinfo import ZoneInfo
    import email_local_hours_policy as HOURS
    import services as SV
    bj=ZoneInfo("Asia/Shanghai")
    if now_beijing is None:
        now=datetime.now(bj)
    elif isinstance(now_beijing,str):
        now=datetime.fromisoformat(now_beijing.replace("T"," ")).replace(tzinfo=bj)
    else:
        raise SMTPWorkerRefused("Invalid dispatcher clock")
    try:
        with closing(SQLITE.read_only(Path(crm_db), timeout=6)) as conn:
            conn.row_factory=sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            row=conn.execute("""SELECT e.* FROM email_outbox e
                WHERE e.id=? AND e.sales_owner_user_id=?
                AND e.mailbox_account_id=?""",
                (job["external_id"],job["owner_user_id"],
                 job["mailbox_account_id"])).fetchone()
            if not row:
                raise SMTPWorkerRefused("Frozen CRM mail no longer available")
            approved=dict(row)
            if not HOURS.is_development(approved):
                return
            if HOURS.plan_errors(conn,approved,"dispatch",ref=now):
                raise SMTPWorkerRefused("Original customer-local schedule invalid")
            if HOURS.owner_manual_time(approved):
                raw=str(approved.get("send_at_beijing") or "")
                try:
                    due=datetime.fromisoformat(raw.replace("T"," "))
                    if due.tzinfo is not None:raise ValueError("offset")
                    due=due.replace(tzinfo=bj)
                except (TypeError,ValueError,OverflowError) as exc:
                    raise SMTPWorkerRefused("Owner-confirmed Beijing time invalid") from exc
                if now<due or now-due>timedelta(hours=4):
                    raise SMTPWorkerRefused("Owner-confirmed Beijing slot not due or stale")
                return
            # A strictly identified owner self-test has no buyer time zone.
            # Recheck its frozen Beijing due slot at the final boundary;
            # never fall through to the cold-prospect country requirement.
            import lanjing_internal_delivery_selftest as SELFTEST
            if SELFTEST.is_selftest(approved):
                raw=str(approved.get('send_at_beijing') or '')
                try:
                    due=datetime.fromisoformat(raw.replace('T',' ')).replace(tzinfo=bj)
                except (ValueError,TypeError,OverflowError) as exc:
                    raise SMTPWorkerRefused('Self-test due time invalid') from exc
                if now<due or now-due>timedelta(hours=4):
                    raise SMTPWorkerRefused('Self-test due time early or expired')
                return
            # CRM human approval treats a precisely linked first-party
            # website inquiry as an inbound response, not cold prospecting.
            # Reverify that immutable form/task/contact provenance at the
            # LAST physical boundary. Never infer this from the customer
            # name, the subject, or editable AI metadata alone.
            import lanjing_web_form_reply_evidence as WEB_REPLY
            if WEB_REPLY.verified_manual_form_response(conn,approved):
                raw=str(approved.get('send_at_beijing') or '')
                if not raw:
                    raise SMTPWorkerRefused('Website reply has no frozen Beijing due time')
                try:
                    due=datetime.fromisoformat(raw.replace('T',' ')).replace(tzinfo=bj)
                except (ValueError,OverflowError) as exc:
                    raise SMTPWorkerRefused('Website reply due time invalid') from exc
                if now<due or now-due>timedelta(hours=4):
                    raise SMTPWorkerRefused('Website reply due time early or stale')
                return
            customer=conn.execute("SELECT country,tz FROM customers WHERE id=?",
                                  (approved["customer_id"],)).fetchone()
            effective_country=customer["country"] if customer else None
            zone=SV.tz_for(effective_country,customer["tz"]) if customer else None
            if not zone:
                import customer_timezone_inference as TZ_INFER
                inferred=TZ_INFER.resolve_for_customer(
                    conn,approved["customer_id"],to_addr=approved.get("to_addr"),
                    allow_fallback=True,
                )
                if inferred and inferred.get("tz"):
                    zone=inferred["tz"]
                    effective_country=inferred.get("country") or effective_country
            if not zone:
                raise SMTPWorkerRefused("Recipient time zone not verified")
            raw=str(approved.get("send_at_beijing") or "")
            if not raw:
                raise SMTPWorkerRefused("Scheduled customer-local slot missing")
            due=datetime.fromisoformat(raw.replace("T"," ")).replace(tzinfo=bj)
            if now<due or now-due>timedelta(hours=4):
                raise SMTPWorkerRefused("Due slot too early or expired for automatic send")
            local=now.astimezone(ZoneInfo(zone))
            if (not SV.is_workday(local.date(), effective_country)
                    or not time(*SV.EMAIL_LOCAL_HHMM)<=local.time()
                           <=time(*SV.EMAIL_LATEST_LOCAL_HHMM)):
                raise SMTPWorkerRefused("Customer is outside local working hours")
    except (sqlite3.Error,OSError) as exc:
        raise SMTPWorkerRefused("Current CRM local-time policy unavailable") from exc


def _mime(identity:CONTROL.Identity,job:dict)->EmailMessage:
    if job.get("owner_user_id")!=identity.owner_user_id or job.get(
            "mailbox_account_id")!=identity.mailbox_account_id or job.get(
            "sender")!=identity.sender or job.get("status")!="sending":
        raise SMTPWorkerRefused("Queue claim is not owned by this employee")
    try:
        attachments=json.loads(job["attachments"] or "[]")
        references=json.loads(job["references_json"] or "[]")
    except (TypeError,ValueError) as exc:
        raise SMTPWorkerRefused("Invalid approved MIME manifest") from exc
    if (not isinstance(attachments,list) or not isinstance(references,list)
            or len(attachments)>10 or
            not all(isinstance(v,str) for v in attachments+references)):
        raise SMTPWorkerRefused("Invalid MIME attachment or reference list")
    message=EmailMessage()
    message["From"]=identity.sender
    message["To"]=job["to_addr"]
    if job["cc"]:message["Cc"]=job["cc"]
    message["Subject"]=job["subject"]
    message["Message-ID"]=job["msgid"]
    if job["in_reply_to"]:message["In-Reply-To"]=job["in_reply_to"]
    if references:message["References"]=" ".join(references)
    message.set_content(job["body"] or "")
    if job["html"]:message.add_alternative(job["html"],subtype="html")
    for raw in attachments:
        path=Path(raw)
        if (not path.is_absolute() or not path.is_file() or path.is_symlink()
            or not 0<path.stat().st_size<=20*1024*1024):
            raise SMTPWorkerRefused("Approved attachment absent")
        typ,_=mimetypes.guess_type(path.name)
        main,sub=(typ or "application/octet-stream").split("/",1)
        message.add_attachment(path.read_bytes(),maintype=main,
                               subtype=sub,filename=path.name)
    return message


def smtp_send_account(identity:CONTROL.Identity,secret:str,message:EmailMessage,
                      *,smtp_factory=None):
    """One actual SMTP invocation; return only when server accepted all RCPTs.

    On exception the caller quarantines the durable job. Never auto-retry.
    """
    identity.validate()
    if not isinstance(secret,str) or not secret:
        raise SMTPWorkerRefused("Private SMTP credential unavailable")
    sender=[addr.casefold() for _,addr in getaddresses(message.get_all("From",[]))]
    if sender!=[identity.sender]:
        raise SMTPWorkerRefused("SMTP envelope sender identity mismatch")
    recipients=[addr for _,addr in getaddresses(
        message.get_all("To",[])+message.get_all("Cc",[])+message.get_all("Bcc",[]))]
    if not recipients:
        raise SMTPWorkerRefused("No verified recipients")
    factory=smtp_factory or smtplib.SMTP_SSL
    with factory(SMTP_HOST,SMTP_PORT,context=ssl.create_default_context(),
                 timeout=20) as client:
        client.login(identity.sender,secret)
        refused=client.send_message(message,from_addr=identity.sender,
                                     to_addrs=recipients)
        if refused:
            # Some recipients may already have accepted the message.
            raise SMTPWorkerRefused("Partial SMTP recipient acceptance is ambiguous")
    return {"accepted":True}


def deliver_one(crm_db:Path,queue_db:Path,identity:CONTROL.Identity,
                smtp_sender,*,now=None,email_id=None,release_check=None):
    """Scheduler claim + actual SMTP boundary. Once claimed, never auto-retry.

    SMTP calls happen only when an explicit commissioned worker passes its
    live release check. Inject a fake sender for isolated tests.
    """
    if not callable(smtp_sender) or not callable(release_check):
        raise SMTPWorkerRefused("Independent SMTP and release callback required")
    if not release_check() or not _owner_active(crm_db,identity):
        return {"ok":False,"status":"not_commissioned","smtp_called":False}
    job=QUEUE.claim_due(identity,queue_db,now=now,email_id=email_id,
                        mode="immediate" if email_id else "scheduled")
    if not job:return {"ok":True,"status":"no_due_job","smtp_called":False}
    smtp_called=False
    stage='owner_revoked'
    try:
        if not release_check() or not _owner_active(crm_db,identity):
            raise SMTPWorkerRefused("Employee sender was revoked after claim")
        stage='mime_invalid'
        message=_mime(identity,job)
        # Recheck exact human approval and every MIME part BEFORE any SMTP.
        stage='approval_changed'
        PROOF.verify_physical_send(crm_db,queue_db,message,
                                   employee_identity=identity)
        # Customer timezone and planned slot were checked by CRM BEFORE the
        # immutable signed handoff. Once queued and due, never recheck actual
        # wall-clock business hours: a one-second scheduler delay at 16:00
        # otherwise converts an approved send into permanent pre-SMTP failure.
        stage='release_revoked'
        if not release_check() or not _owner_active(crm_db,identity):
            raise SMTPWorkerRefused("Employee sender was revoked before SMTP")
        stage='smtp_delivery'
        smtp_called=True
        result=smtp_sender(message)
        if not isinstance(result,dict) or result.get("accepted") is not True:
            raise SMTPWorkerRefused("SMTP acceptance not conclusively proven")
    except Exception as exc:
        # The queue stores the actual failure boundary, not a catch-all
        # 'SMTP ambiguous'. Before invoking the transport callback it is
        # PROVEN no SMTP request was made by this scheduler attempt.
        # A child can also provide a narrowly typed, authenticated
        # pre-SMTP denial (TLS/login/circuit before sendmail()). Never
        # interpret an ordinary exception, timeout or missing child answer
        # as evidence SMTP did not accept the message.
        presend=(stage if not smtp_called else
                 str(getattr(exc,'presend_reason','smtp_connect'))
                 if getattr(exc,'confirmed_before_smtp',False) else None)
        if presend not in QUEUE.PRESEND_REASONS:
            presend=None
        settled=QUEUE.finalize(identity,queue_db,job["external_id"],
                               accepted=False,presend_reason=presend)
        return {"ok":False,"status":settled["status"],
                "error_stage":presend or 'smtp_delivery',
                "safe_to_auto_retry":False,"smtp_called":smtp_called}
    archive=('failed' if result.get('archive_failed') is True else
             'archived' if result.get('archive_confirmed') is True else
             'unverified')
    settled=QUEUE.finalize(identity,queue_db,job["external_id"],
                           accepted=True,archive_status=archive)
    return {"ok":True,"status":settled["status"],
            "external_id":job["external_id"],"safe_to_auto_retry":False,
            "smtp_accepted":True,"archive_status":settled["archive_status"]}


def create_app(*,crm_db:Path,queue_db:Path,identity:CONTROL.Identity,
               root_key:bytes,smtp_sender=None,release_check=None,
               schedule_seconds=10):
    """Private loopback Starlette application; locked unless fully commissioned.

    Default release_check=False means not even a synthetically signed request
    can cause SMTP. Do not mount these routes on public CRM port 4180.
    """
    identity.validate()
    QUEUE.inspect(identity,queue_db)
    if not isinstance(root_key,bytes) or len(root_key)<32:
        raise SMTPWorkerRefused("Dedicated signing key unavailable")
    if release_check is None:release_check=lambda:False

    def ready():
        return bool(smtp_sender is not None and callable(smtp_sender)
                    and release_check() and _owner_active(crm_db,identity))

    async def health(request):
        active=ready()
        return JSONResponse({
            "ok":True,"service":"lanjing-employee-independent-smtp",
            "company_id":"LANJING","mailbox_id":identity.sender,
            "account_isolated":True,"port":int(identity.endpoint.rsplit(":",1)[1]),
            "queue_schema_version":2,
            "read_only":not active,"outbound_enabled":active,
            "scheduler_running":bool(getattr(request.app.state,"scheduler",False))},
            headers=NO_STORE)

    async def control(request):
        try:
            if (request.method!="GET" and
                    int(request.headers.get("content-length","0"))>CONTROL.MAX_BODY):
                return JSONResponse({"ok":False,"status":"oversized"},
                                    status_code=413,headers=NO_STORE)
            body=await request.body() if request.method=="POST" else b""
            if len(body)>CONTROL.MAX_BODY:
                return JSONResponse({"ok":False,"status":"oversized"},
                                    status_code=413,headers=NO_STORE)
            verified=CONTROL.verify(identity,request.method,request.url.path,
                {k.lower():v for k,v in request.headers.items()},body,root_key)
            CONTROL.authorize_live(crm_db,identity,verified)
        except (CONTROL.ControlAuthError,KeyError,TypeError,ValueError,
                sqlite3.Error,OSError):
            return JSONResponse({"ok":False,"status":"unauthorized"},
                                status_code=401,headers=NO_STORE)
        op=verified["operation"]
        eid=verified["email_id"]
        try:
            if op=="receipt":
                value=QUEUE.receipt(identity,queue_db,eid)
                return JSONResponse(value,
                    status_code=200 if value["ok"] else 404,headers=NO_STORE)
            if op=="cancel":
                value=await run_in_threadpool(QUEUE.cancel,identity,queue_db,verified)
                return JSONResponse(value,headers=NO_STORE)
            if not ready():
                return JSONResponse({"ok":False,"status":"not_commissioned"},
                                    status_code=423,headers=NO_STORE)
            value=await run_in_threadpool(QUEUE.enqueue,identity,queue_db,verified)
            if op=="immediate" and not value.get("durable_replay"):
                # The caller already owns one durable in_flight claim.
                # Never retry this request even if the SMTP result is unknown.
                await run_in_threadpool(deliver_one,crm_db,queue_db,identity,
                    smtp_sender,email_id=eid,release_check=ready)
                value=QUEUE.receipt(identity,queue_db,eid)
            return JSONResponse(value,headers=NO_STORE)
        except (QUEUE.QueueRefused,SMTPWorkerRefused,sqlite3.Error,OSError):
            return JSONResponse({"ok":False,"status":"needs_reconcile",
                                 "safe_to_auto_retry":False},
                                status_code=409,headers=NO_STORE)

    async def schedule_loop():
        while True:
            try:
                if ready():
                    await asyncio.to_thread(
                        deliver_one,crm_db,queue_db,identity,smtp_sender,
                        release_check=ready)
            except Exception:
                # Never restart a claimed job. Crash recovery marks it unknown.
                pass
            await asyncio.sleep(schedule_seconds)

    @asynccontextmanager
    async def lifespan(app):
        lock_path=Path(queue_db).with_suffix(".process.lock")
        flags=os.O_CREAT|os.O_RDWR
        if hasattr(os,"O_NOFOLLOW"):flags|=os.O_NOFOLLOW
        fd=os.open(str(lock_path),flags,0o600)
        try:
            if os.stat(lock_path).st_mode & 0o077:
                raise SMTPWorkerRefused("Worker process lock not private")
            try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise SMTPWorkerRefused("Another worker owns this mailbox queue") from exc
            QUEUE.quarantine_interrupted(identity,queue_db)
            app.state.scheduler=False
            task=asyncio.create_task(schedule_loop())
            app.state.scheduler=True
            try:yield
            finally:
                app.state.scheduler=False
                task.cancel()
                try:await task
                except asyncio.CancelledError:pass
        finally:
            os.close(fd)

    return Starlette(debug=False,routes=[
        Route("/health",health,methods=["GET"]),
        Route(CONTROL.PREFIX+"{account}/{op}/{email_id}",control,
              methods=["GET","POST"])],lifespan=lifespan)


def main():
    """Refuse uncommissioned launch. Not installed by this engineering stage."""
    parser=argparse.ArgumentParser(description="Independent employee SMTP worker")
    parser.add_argument("--crm-db",type=Path,required=True)
    parser.add_argument("--runtime-root",type=Path,required=True)
    parser.add_argument("--owner-user-id",required=True)
    parser.add_argument("--account-id",required=True)
    parser.add_argument("--port",type=int,required=True)
    args=parser.parse_args()
    if (os.environ.get(PROCESS_FLAG)!="1"
            or os.environ.get(LIVE_FLAG)!="1"
            or os.environ.get("CRM_ACTIVE_COMPANY")!="LANJING"):
        raise SystemExit("No commissioned independent employee SMTP sender")
    import multi_sales_mail_hub_m658 as HUB
    import multi_sales_mail_hub_runtime_m659 as RUNTIME
    import multi_sales_mail_hub_credential_m662 as CREDENTIAL
    import multi_sales_mail_hub_keychain_m666 as KEYCHAIN
    record=HUB.inspect_readonly(args.crm_db,args.owner_user_id,args.account_id)
    spec=RUNTIME.spec_for(record,args.runtime_root)
    identity=CONTROL.Identity(spec.owner_user_id,spec.account_id,spec.sender,
                              f"http://127.0.0.1:{args.port}").validate()
    if not _owner_active(args.crm_db,identity):
        raise SystemExit("Formal CRM employee is not ready for independent SMTP")
    try:
        QUEUE.inspect(identity,spec.queue_path)
        ref=KEYCHAIN.reference(spec,"e1")
        signing_key=KEYCHAIN.KeychainSigningReader().read(ref)
        secret=CREDENTIAL.KeychainReader().read(spec)
    except (QUEUE.QueueRefused,KEYCHAIN.SigningKeyError,
            CREDENTIAL.CredentialAuthError):
        raise SystemExit("Independent account queue or Keychain uncommissioned")
    def release():
        return (os.environ.get(LIVE_FLAG)=="1"
                and os.environ.get("CRM_ACTIVE_COMPANY")=="LANJING")
    def smtp_sender(message):
        return smtp_send_account(identity,secret,message)
    app=create_app(crm_db=args.crm_db,queue_db=spec.queue_path,
                   identity=identity,root_key=signing_key,
                   smtp_sender=smtp_sender,release_check=release)
    import uvicorn
    uvicorn.run(app,host="127.0.0.1",port=args.port,
                log_level="warning",access_log=False)


if __name__=="__main__":
    main()
