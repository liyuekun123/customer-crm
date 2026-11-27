"""M6-14 isolated read-only employee login pilot, NOT the production CRM.

Independent FastAPI application; does not import production app or launch any
workers, AI, SMTP, IMAP or WA. Exposes only owner-scoped summaries and a small
standalone browser preview. A dedicated signed gateway must sit in front; direct
requests without its assertion are refused. No mutations, ever.

Requires a separate explicitly provisioned staging SQLite DB; refuses either
production CRM DB path even if routed through a symlink. Default entrypoint is
OFF until an operator explicitly enables the PILOT on a separate localhost port.
"""
from __future__ import annotations

import html
from contextlib import closing
import os
import sqlite3
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse

import sales_auth_context as AUTH
import multi_sales_pilot_workspace as WORKSPACE

BASE=Path(__file__).resolve().parent
WEB=(BASE.parent/"web").resolve()
PRODUCTION_PATHS=frozenset({
    (BASE/"data"/"lanjing_crm.db").resolve(),
    (BASE/"data"/"luoke_crm.db").resolve(),
})


def _safe_path(path: str) -> Path:
    db=Path(path).expanduser().resolve(strict=True)
    if not db.is_file() or db in PRODUCTION_PATHS:
        raise RuntimeError("Pilot requires a separate existing staging SQLite DB")
    # Prevent an ordinary hardlink to a production database from bypassing
    # the resolved-path guard. Never create or write a DB in this app.
    if any(p.is_file() and os.path.samefile(db,p) for p in PRODUCTION_PATHS):
        raise RuntimeError("Pilot database aliases production; access refused")
    return db


def create_pilot_app(*, db_path: str, auth_secret: str,
                     test_only: bool=False) -> FastAPI:
    if not (test_only and os.environ.get("CRM_TEST_MODE")=="1") and (
            os.environ.get("CRM_MULTI_PILOT_ENABLED")!="1"):
        raise RuntimeError("Standalone read-only pilot not authorized")
    if not auth_secret or len(auth_secret)<16:
        raise RuntimeError("Pilot gateway signing key unavailable")
    db=_safe_path(db_path)
    app=FastAPI(title="Lanjing Employee Read-only Pilot",
                docs_url=None,redoc_url=None,openapi_url=None)

    def open_ro():
        conn=sqlite3.connect(db.as_uri()+"?mode=ro",uri=True,timeout=6)
        conn.row_factory=sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        return conn

    @app.middleware("http")
    async def guard(request: Request, call_next):
        # Even accidental POSTs on valid GET URL paths cannot mutate or
        # leak internal app business behavior.
        if request.method not in {"GET","HEAD"}:
            return JSONResponse({"detail":"Read-only pilot; no changes permitted"},
                                status_code=405)
        if request.url.path=="/health":
            response=JSONResponse({"ok":True,"mode":"isolated_read_only_pilot"})
        else:
            try:
                body=await request.body()
                person=AUTH.get_verified_user(
                    request.method,AUTH.target_from_request(request),body,
                    request.headers,str(db),secret=auth_secret)
            except (AUTH.IdentityAssertionError,ValueError,OSError,sqlite3.Error):
                return JSONResponse({"detail":"Verified personal session required"},
                                    status_code=401,headers={"Cache-Control":"no-store"})
            request.state.crm_user_id=person["id"]
            request.state.crm_role=person["role"]
            response=await call_next(request)
        response.headers["Cache-Control"]="no-store, max-age=0"
        response.headers["X-Content-Type-Options"]="nosniff"
        response.headers["X-Frame-Options"]="DENY"
        response.headers["Referrer-Policy"]="no-referrer"
        response.headers["Content-Security-Policy"]=(
            "default-src 'none'; script-src 'self'; style-src 'self'; "
            "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'")
        return response

    @app.get("/health")
    def health():
        return {"ok":True,"mode":"isolated_read_only_pilot"}

    @app.get("/api/session/me")
    def me(request:Request):
        with closing(open_ro()) as conn:
            user=conn.execute(
                """SELECT id,username,display_name,role,status
                   FROM crm_users WHERE id=? AND status='active'""",
                (request.state.crm_user_id,),
            ).fetchone()
            if user is None:
                raise HTTPException(401,"Employee no longer active")
            return {"ok":True,"user":dict(user),"pilot":True,
                    "permissions":["owned_customers.read"],"email_send":False,
                    "whatsapp_send":False,"worker_access":False}

    @app.get("/api/pilot/customers")
    def own_customers(request:Request,limit:int=100,offset:int=0):
        limit=max(1,min(limit,100))
        offset=max(0,min(offset,10000))
        uid=request.state.crm_user_id
        with closing(open_ro()) as conn:
            total=conn.execute(
                "SELECT COUNT(*) FROM customers WHERE owner_user_id=?",
                (uid,),
            ).fetchone()[0]
            items=[dict(r) for r in conn.execute(
                """SELECT id,name,country,owner_user_id FROM customers
                   WHERE owner_user_id=? ORDER BY name,id LIMIT ? OFFSET ?""",
                (uid,limit,offset),
            )]
        return {"ok":True,"scope":"mine","total":total,"items":items,
                "limit":limit,"offset":offset,"read_only":True}

    @app.get("/api/pilot/customers/{customer_id}")
    def own_customer(request:Request,customer_id:str):
        with closing(open_ro()) as conn:
            data=conn.execute(
                """SELECT id,name,country,owner_user_id FROM customers
                   WHERE id=? AND owner_user_id=?""",
                (customer_id,request.state.crm_user_id),
            ).fetchone()
            if data is None:
                # Use the same 404 for missing and another employee's client.
                raise HTTPException(404,"Customer not found")
            return {"ok":True,"item":dict(data),"read_only":True}

    @app.get("/api/pilot/accounts")
    def personal_accounts(request:Request):
        with closing(open_ro()) as conn:
            rows=[dict(r) for r in conn.execute(
                """SELECT a.channel,a.address_normalized AS address,
                          a.verification_status,a.enabled
                   FROM channel_accounts a
                   JOIN user_channel_bindings b ON b.account_id=a.id
                   WHERE b.user_id=? AND b.active=1
                     AND a.company_id='LANJING'
                   ORDER BY a.channel,a.address_normalized""",
                (request.state.crm_user_id,),
            )]
        # No credentials, raw transport endpoint, or other employee's account.
        return {"ok":True,"accounts":rows,"read_only":True}

    @app.get("/api/workspace/summary")
    def workspace_summary(request:Request):
        with closing(open_ro()) as conn:
            return WORKSPACE.overview(conn,request.state.crm_user_id)

    @app.get("/api/workspace/customers/{customer_id}/detail")
    def workspace_customer_detail(request:Request,customer_id:str):
        with closing(open_ro()) as conn:
            result=WORKSPACE.customer_detail(
                conn,request.state.crm_user_id,customer_id)
        if result is None:
            raise HTTPException(404,"Customer not found")
        return result

    @app.get("/api/workspace/{module}")
    def workspace_module(request:Request,module:str,limit:int=100,offset:int=0):
        if module not in {"customers","contacts","tasks","quotes","events","outbox"}:
            raise HTTPException(404,"Module not available in employee pilot")
        with closing(open_ro()) as conn:
            return WORKSPACE.collection(
                conn,request.state.crm_user_id,module,limit=limit,offset=offset)

    @app.get("/",response_class=HTMLResponse)
    def browser_preview():
        return FileResponse(WEB/"pilot_workspace.html",media_type="text/html")

    @app.get("/workspace.css")
    def scoped_css():
        return FileResponse(WEB/"pilot_workspace.css",media_type="text/css")

    @app.get("/workspace.js")
    @app.get("/pilot.js")
    def scoped_javascript():
        return FileResponse(WEB/"pilot_workspace.js",
                            media_type="text/javascript")

    # Do not mount legacy API, StaticFiles, production Workbench or workers.
    return app
