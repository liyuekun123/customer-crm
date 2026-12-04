"""Mount employee-scoped API INSIDE the ONE production 4180 ASGI process.

Alex's legacy app is untouched, Iris is routed to independently signed,
owner/mailbox-scoped adapters *before* the legacy router runs. This is an
ASGI dispatch layer, not a network proxy, server or a second CRM backend.

Never make the frontend or a caller's claimed role the authorization source.
Native mode is disabled unless the formal launch script explicitly enables it.
"""
from __future__ import annotations

import os
import re
import sqlite3
import sqlite_connection_policy as SQLITE
from contextlib import closing
from pathlib import Path

from starlette.responses import JSONResponse

import sales_auth_context as AUTH
import email_upload_service as EMAIL_UPLOAD

LIMIT=12*1024*1024
RESTRICTED=AUTH.TRUST_HEADERS
_PERSONAL_OUTBOX=re.compile(r"^/api/email-outbox/([^/]+)(?:/.*)?$")
_PERSONAL_ACCOUNT=re.compile(r"^/api/email-accounts/([^/]+)(?:/.*)?$")


def _admin_personal_route(identity_db:str,person:dict,scope:dict)->str:
    """Select only signed Alex's physically owner-bound 4193 mailbox routes.

    Returns: 'scoped' for one authorized mailbox, 'legacy' for original
    unbound records and unrelated APIs, 'deny' for other owners/invalid
    account bindings. Never trusts a request's claimed mailbox or body.
    A DB read failure is NOT permission to fall back to the legacy handler.
    """
    if (person.get("id")!="usr_alex" or person.get("username")!="alexli"
            or person.get("role")!="admin" or person.get("status")!="active"):
        return "legacy"
    path=scope.get("path","")
    # Signed company-admin observability is read-only and independent of
    # personal mailbox cutover. Route it to the explicit owner-only handler;
    # the legacy API has no cross-employee audit authorization.
    if scope.get("method","").upper()=="GET" and (
            path in ("/api/agent-execution-log","/api/daily-acquisition/report-snapshots","/api/daily-acquisition/today-results","/api/today/owner-work","/api/ai-reply/clarifications")
            or re.fullmatch(r"/api/agent-execution-log/[^/]+/[^/]+",path)):
        return "scoped"
    if scope.get("method","").upper()=="POST" and re.fullmatch(r"/api/ai-reply/clarifications/[^/]+/answer",path):
        return "scoped"
    cutover_ready=(os.environ.get("LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED")=="1"
        and os.environ.get("LANJING_4193_STEP4_UNIFIED_CLIENT_ENABLED")=="1")
    # The 4193 hub intentionally pauses if its in-memory timezone rules are
    # stale. That must not route a never-approved, never-submitted personal
    # draft's LOCAL time edit into the retired Alex Email MCP handler. This
    # narrow exception grants no approval, queue creation, SMTP or re-send.
    hold_draft_refresh=(not cutover_ready
        and scope.get("method","").upper()=="POST"
        and re.fullmatch(r"/api/email-outbox/[^/]+/refresh-local-send-time",path) is not None)
    if not cutover_ready and not hold_draft_refresh:
        return "legacy"
    # The owner's synthetic 4193 tracking test needs the existing manual
    # draft creator, not the legacy prospect/country scheduling generator.
    # This single fixture cannot broaden routing for any real customer.
    if (os.environ.get("CRM_EMAIL_ENGAGEMENT_MODE") == "owner_test"
            and scope.get("method","").upper() == "POST"
            and path == "/api/customers/CUS-0281/email-outbox"):
        return "scoped"
    # Only the signed employee engagement API is routed to the scoped app.
    # Individual customer/contact/email ownership is enforced by its handlers,
    # and none of these endpoints sends mail. Do not pass unsigned requests.
    if path.startswith("/api/employee-workspace/engagement/v1/"):
        return "scoped"
    match=_PERSONAL_OUTBOX.fullmatch(path)
    account_match=None if match else _PERSONAL_ACCOUNT.fullmatch(path)
    personal_upload=(scope.get("method","").upper()=="POST" and
        path=="/api/email-attachments/upload")
    personal_inbound_read=(scope.get("method","").upper()=="GET" and
        path in ("/api/email-inbound/assigned","/api/email-inbound/transfer-users"))
    if (not match and not account_match and path!="/api/email-accounts/mine"
            and not personal_upload and not personal_inbound_read):
        return "legacy"
    try:
        with closing(SQLITE.read_only(Path(identity_db).resolve(),timeout=5)) as conn:
            conn.row_factory=sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            if path=="/api/email-accounts/mine" or personal_inbound_read:
                return "scoped"
            if personal_upload:
                # A personal 4193 draft can only reference files staged below
                # this signed employee's private root. Sending Alex's upload
                # to the old shared 4180 handler creates an unusable path.
                owner=conn.execute("""SELECT 1
                    FROM channel_accounts a
                    JOIN user_channel_bindings b ON b.account_id=a.id
                    JOIN mailbox_transport_profiles p ON p.mailbox_account_id=a.id
                    WHERE a.company_id='LANJING' AND a.channel='email'
                      AND a.enabled=1 AND a.verification_status='verified'
                      AND p.status='ready'
                      AND p.transport_key='http://127.0.0.1:4193'
                      AND b.user_id=? AND b.active=1 AND b.permission='owner'
                    LIMIT 1""",(person["id"],)).fetchone()
                return "scoped" if owner else "deny"
            if match:
                mail=conn.execute("""SELECT mailbox_account_id,status,approval_status,
                    scheduled_at,sent_at,email_mcp_msgid,smtp_message_id,crm_event_id
                   FROM email_outbox WHERE id=?""",(match.group(1),)).fetchone()
                if mail is None or mail["mailbox_account_id"] is None:
                    return "legacy"
                if hold_draft_refresh and (
                    mail["status"] not in ("draft","awaiting_approval")
                    or mail["approval_status"]=="approved"
                    or any(mail[field] for field in (
                        "scheduled_at","sent_at","email_mcp_msgid",
                        "smtp_message_id","crm_event_id"))):
                    return "deny"
                account_id=mail["mailbox_account_id"]
            else:
                account_id=account_match.group(1)
            owned=conn.execute("""SELECT a.id
                FROM channel_accounts a
                JOIN user_channel_bindings b ON b.account_id=a.id
                JOIN mailbox_transport_profiles p ON p.mailbox_account_id=a.id
                WHERE a.id=? AND a.company_id='LANJING'
                  AND a.channel='email' AND a.enabled=1
                  AND a.verification_status='verified'
                  AND p.status='ready'
                  AND p.transport_key='http://127.0.0.1:4193'
                  AND b.user_id=? AND b.active=1 AND b.permission='owner'""",
                (account_id,person["id"])).fetchall()
            return "scoped" if len(owned)==1 else "deny"
    except (OSError,sqlite3.Error,ValueError):
        return "deny"


def native_ready():
    return (os.environ.get("CRM_NATIVE_EMPLOYEE_ROUTING")=="1" and
            os.environ.get("CRM_ACTIVE_COMPANY")=="LANJING")


def _target(scope):
    path=scope.get("path","")
    query=scope.get("query_string",b"")
    return path+("?"+query.decode("latin-1") if query else "")


async def _reject(scope,receive,send,status:int,detail:str):
    await JSONResponse({"detail":detail},status_code=status,
        headers={"Cache-Control":"no-store"})(scope,receive,send)


class NativeEmployeeGate:
    """Outer gate: consumes ANY signed-looking request, never falls through.

    For enabled mode, a verified employee signature uses the scoped business
    app in the SAME ASGI process. Alex retains original routes and background
    automation. Missing signatures cannot identify as an employee.
    """
    def __init__(self,legacy,employee,*,identity_db:Path,signing_secret:str):
        if not native_ready() or len(signing_secret or "")<32:
            raise RuntimeError("Native employee scope not securely provisioned")
        self.legacy=legacy
        self.employee=employee
        self.identity_db=str(identity_db)
        self.signing_secret=signing_secret

    async def __call__(self,scope,receive,send):
        if scope["type"]!="http":
            return await self.legacy(scope,receive,send)
        headers={name.decode("latin-1").lower():val.decode("latin-1")
                 for name,val in scope.get("headers",())}
        if not (RESTRICTED & headers.keys()):
            # No signed identity => existing Alex legacy behavior only.
            return await self.legacy(scope,receive,send)
        # The legacy endpoint accepts only its original signed protocol.
        # PG approval extensions belong to the separately verified PG route.
        if AUTH.PG_IDENTITY_EXTENSIONS & headers.keys():
            return await _reject(scope,receive,send,401,"Unexpected identity protocol")
        if not AUTH.LEGACY_IDENTITY_HEADERS.issubset(headers.keys()):
            return await _reject(scope,receive,send,401,"Incomplete signed identity")
        # Only the exact authenticated binary attachment endpoint gets the
        # same 20 MiB budget advertised by its uploader and browser. All
        # other signed requests retain the existing 12 MiB bound.
        body_limit=(EMAIL_UPLOAD.MAX_FILE_BYTES if
            scope.get("method","").upper()=="POST" and
            scope.get("path")=="/api/email-attachments/upload" else LIMIT)
        chunks=[];total=0;more=True
        while more:
            message=await receive()
            if message["type"]=="http.disconnect":
                return
            if message["type"]!="http.request":
                return await _reject(scope,receive,send,400,"Invalid request stream")
            body=message.get("body",b"")
            total+=len(body)
            if total>body_limit:
                return await _reject(scope,receive,send,413,"Signed body too large")
            chunks.append(body)
            more=message.get("more_body",False)
        content=b"".join(chunks)
        try:
            person=AUTH.get_verified_user(scope["method"],_target(scope),content,
                headers,self.identity_db,secret=self.signing_secret)
        except (AUTH.IdentityAssertionError,ValueError,OSError) as exc:
            # Diagnostic classification only: never log signature, user, URL or body.
            import logging
            reason=str(exc) if isinstance(exc,AUTH.IdentityAssertionError) else type(exc).__name__
            known={"Missing or malformed identity assertion","Invalid identity timestamp",
                   "Stale identity assertion","Identity assertion does not match request"}
            logging.getLogger(__name__).warning("employee assertion rejected: %s",
                reason if reason in known else type(exc).__name__)
            return await _reject(scope,receive,send,401,"Invalid employee signature")
        # Share ONLY the private website inquiry attachment endpoint with
        # both verified employees; never route Iris to other legacy APIs.
        website_attachment = (scope["method"].upper() == "GET" and
            re.fullmatch(r"/api/employee-workspace/website-inquiries/[1-9][0-9]*/attachment",
                         scope.get("path", "")) is not None)
        if website_attachment:
            scope["state"] = dict(scope.get("state") or {}, crm_user_id=person["id"])
        # These two exact GET routes expose only immutable Luoke history,
        # shared by all authenticated CRM employees. No other legacy route
        # or write authority is granted by this exception.
        archive_read = (scope["method"].upper()=="GET" and
            re.fullmatch(r"/api/lanjing/accounts/CUS-[0-9]+/(?:historical-context|luoke-archive)",
                         scope.get("path","")) is not None)
        # Alex retains global legacy business APIs, but his newer 4193
        # owner-bound email operations MUST use the scoped implementation.
        # Otherwise the old admin router returns 404 (or, worse, could
        # run a generic unbound approval) for migrated personal emails.
        if person["id"]=="usr_alex" and person["username"]=="alexli" and person["role"]=="admin":
            choice=_admin_personal_route(self.identity_db,person,scope)
            if choice=="deny":
                return await _reject(scope,receive,send,403,
                                     "Personal mailbox route not owned by current user")
            scope["state"]=dict(scope.get("state") or {},
                crm_native_signed_admin=(choice=="legacy"),
                crm_native_admin_personal_mail=(choice=="scoped"))
            selected=self.employee if choice=="scoped" else self.legacy
        elif AUTH.scoped_sales_login(self.identity_db,person):
            selected=self.legacy if (website_attachment or archive_read) else self.employee
        else:
            return await _reject(scope,receive,send,403,"Employee role not provisioned")
        if archive_read:
            scope["state"]=dict(scope.get("state") or {},crm_native_archive_reader=True)
        delivered=False
        async def replay():
            nonlocal delivered
            if not delivered:
                delivered=True
                return {"type":"http.request","body":content,"more_body":False}
            # ASGI HTTP responders may wait for disconnect to cancel their
            # responses. Do not invent a disconnect while response is active.
            return await receive()
        await selected(scope,replay,send)


def build_native_app(legacy,*,db_path:Path,signing_secret:str,
                     website_monitor_runtime=None):
    if not native_ready():raise RuntimeError("Native single-backend mode disabled")
    resolved=Path(db_path).resolve(strict=True)
    expected=(Path(__file__).resolve().parent/"data/lanjing_crm.db").resolve()
    if resolved!=expected and os.environ.get("CRM_TEST_MODE")!="1":
        raise RuntimeError("Native CRM employee must share the formal 4180 database")
    from multi_sales_live_readonly_app import create_app
    scoped=create_app(identity_db=resolved,company_db=resolved,
        auth_secret=signing_secret,test_only=os.environ.get("CRM_TEST_MODE")=="1",
        native_employee=os.environ.get("CRM_TEST_MODE")!="1",
        website_monitor_runtime=website_monitor_runtime)
    return NativeEmployeeGate(legacy,scoped,identity_db=resolved,
                              signing_secret=signing_secret)
