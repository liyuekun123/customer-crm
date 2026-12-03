"""Original approval URL and signed gateway contract, on private PG only.

Deliberately a separate, single-route application. Never mount alongside the
live SQLite write application or give it a production database selector.
The caller provisions both isolated pools, a gateway test secret and isolated
knowledge/health dependencies; this module never retrieves credentials.
"""
import hashlib

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

import sales_auth_context as AUTH
import multi_sales_original_draft_m632 as DRAFT
import multi_sales_personal_writer_m651 as WRITER
import multi_sales_attachment_receipt_m643 as FILES
import postgres_approval_transaction as TX
from postgres_runtime_pool import RuntimePool, OutcomeUnknown, error_kind, endpoint

PATH="/api/email-outbox/{email_id}/approve"
MAX_BODY=16384


def create_app(*,writer,authorizer,auth_secret,knowledge,health_reader):
    if not all(isinstance(p,RuntimePool) for p in (writer,authorizer)):
        raise ValueError("Private PostgreSQL pools required")
    if (writer.role,authorizer.role)!=("p3_approval_writer","p3_session_authorizer") or writer.root!=authorizer.root:
        raise ValueError("Distinct approval roles on the same private instance required")
    # Revalidate isolated endpoint (including CRM_TEST_MODE and directory)
    # before exposing any route. This does not initiate a connection.
    endpoint(writer.root,writer.role,"rehearsal-marker")
    if not isinstance(auth_secret,str) or len(auth_secret)<32 or not callable(health_reader) or knowledge is None:
        raise ValueError("Explicit isolated gateway and business dependencies required")

    app=FastAPI(openapi_url=None,docs_url=None,redoc_url=None)
    app.state.private_pg_root=writer.root

    @app.middleware("http")
    async def response_policy(request,call_next):
        response=await call_next(request)
        response.headers["Cache-Control"]="no-store,max-age=0"
        response.headers["X-Content-Type-Options"]="nosniff"
        response.headers["X-Frame-Options"]="DENY"
        response.headers["Referrer-Policy"]="no-referrer"
        return response

    def perform(actor,email_id,payload,fingerprint,epoch,version):
        WRITER._hash(payload.expected_content_hash)
        if payload.approved_by not in (None,actor):
            raise HTTPException(409,"不能代其他员工审批")
        # The actor is obtained solely from the authenticated gateway assertion.
        # Neither the body nor the caller can supply a pre-issued ticket.
        with authorizer.transaction() as conn:
            ticket=conn.execute("SELECT issue_session_human_approval(%s,%s,%s,%s,%s,%s)",
                (fingerprint,epoch,actor,email_id,payload.expected_content_hash,version)).fetchone()[0]
        if ticket is None:
            raise HTTPException(409,"审批请求已使用，请刷新邮件并重新确认")
        return TX.approve(writer,actor,email_id,payload,authorization=ticket,
                          knowledge=knowledge,health_reader=health_reader)

    @app.post(PATH)
    async def approve(request:Request,email_id:str):
        body=bytearray()
        async for chunk in request.stream():
            if len(body)+len(chunk)>MAX_BODY:
                raise HTTPException(413,"审批请求过大")
            body.extend(chunk)
        try:
            actor=AUTH.verify_nonce_headers(request.method,AUTH.target_from_request(request),
                                      bytes(body),request.headers,auth_secret,require_session=True)
        except AUTH.IdentityAssertionError:
            raise HTTPException(401,"Signed employee session required")
        try:
            payload=DRAFT.ApprovalIn.model_validate_json(body)
        except ValidationError:
            raise HTTPException(422,"审批请求格式无效")
        try:
            fingerprint=hashlib.sha256(str(request.headers[AUTH.HDR_MAC]).strip().encode('ascii')).hexdigest()
            epoch=int(request.headers[AUTH.HDR_TIME])
            version=int(request.headers[AUTH.HDR_SESSION_VERSION])
            return await run_in_threadpool(perform,actor,email_id,payload,fingerprint,epoch,version)
        except HTTPException:
            raise
        except FILES.AttachmentReceiptError:
            raise HTTPException(409,"附件审批凭证无法核验，请重新审核")
        except OutcomeUnknown:
            return JSONResponse(status_code=409,content={
                "detail":"审批提交结果待核实，请刷新原邮件状态，不要重复提交",
                "code":"approval_outcome_unknown","retry_automatically":False})
        except Exception as exc:
            # Do not disclose SQL, paths or connection details. In particular,
            # never fallback to SQLite or automatically replay a request.
            if getattr(exc,"sqlstate",None)=="42501":
                raise HTTPException(403,"审批授权无效或已过期") from exc
            kind=error_kind(exc)
            if kind in ("pool_capacity","lock_timeout","transaction_conflict",
                        "statement_cancelled","connection_lost","statement_outcome_unknown"):
                return JSONResponse(status_code=503,content={
                    "detail":"审批暂不可用，请核实原邮件状态",
                    "code":"approval_unavailable","retry_automatically":False})
            raise
    return app
