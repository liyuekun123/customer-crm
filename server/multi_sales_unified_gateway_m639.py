"""M6-39 local-only unified Alex/Iris login canary, NOT the public 4181.

Public 4181 still uses legacy auth_gateway.create_app and is untouched.
Alex's existing private 4180 can ONLY be reached with an authenticated
usr_alex session. Iris always receives a new signed assertion for 4290.
Never treat browser-supplied identity, account, target or proxy headers as
authorization. No fallback across backends, even on transient failure.
"""
from __future__ import annotations

import hmac
import os
import re
import time
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

import auth_gateway as BASE
import sales_auth_context as AUTH

ALEX_ID="usr_alex"
ALEX_LOGIN="alexli"
IRIS_LOGIN="iris@lanjingchemical.com"
SESSION_COOKIE="lanjing_unified_m639_session_v1"
PROXY_PORT=4294
_METHODS=("GET","HEAD","POST","PATCH","PUT","DELETE","OPTIONS")
_REQUEST_DROP=BASE._REQUEST_DROP | {"cookie","x-forwarded-host","x-forwarded-for",
    "x-forwarded-proto","forwarded","x-real-ip","origin","referer","proxy-connection"}
_RESPONSE_DROP=BASE._RESPONSE_DROP | {"set-cookie","location"}


def _person(db_path:str,uid:str|None=None,username:str|None=None):
    return AUTH.lookup_user(db_path,user_id=uid) if uid else AUTH.lookup_user(db_path,username=username)


def _role(person):
    if not person or person.get("status")!="active":return None
    if person.get("id")==ALEX_ID and person.get("username")==ALEX_LOGIN and person.get("role")=="admin":
        return "alex"
    if person.get("username")==IRIS_LOGIN and person.get("role")=="sales" and person.get("id")!=ALEX_ID:
        return "iris"
    return None


def _target(request:Request):
    path=request.url.path
    if (not path.startswith("/") or path.startswith("//") or "\\" in path or
        "\x00" in path or any(segment in (".","..") for segment in path.split("/")) or
        re.search(r"%(?:2e|2f|5c|00)",str(request.scope.get("raw_path",b"")),re.I)):
        return None
    return path+("?"+request.url.query if request.url.query else "")


def _security_headers(response:Response):
    response.headers["Cache-Control"]="no-store"
    response.headers["X-Content-Type-Options"]="nosniff"
    response.headers["X-Frame-Options"]="DENY"
    response.headers["Referrer-Policy"]="same-origin"
    response.headers["Content-Security-Policy"]="frame-ancestors 'none'"
    return response


def create_app(*,users_db_path:str,session_secret:str,iris_signing_secret:str,
    password_resolver:Callable[[str],str],
    alex_base:str="http://127.0.0.1:4180",iris_base:str="http://127.0.0.1:4290",
    transport:httpx.AsyncBaseTransport|None=None,
    cookie_name:str=SESSION_COOKIE,ttl:int=24*3600):
    if len(session_secret)<32 or len(iris_signing_secret)<32 or session_secret==iris_signing_secret:
        raise RuntimeError("Unified and Iris backend signing secrets must be independent")
    db=Path(users_db_path).expanduser().resolve()
    if not db.is_file():raise RuntimeError("Formal CRM user database is missing")
    # Do not allow an environment variable or request to turn an upstream
    # into a remote destination; loopback host and port are exact.
    if (alex_base!="http://127.0.0.1:4180" or iris_base!="http://127.0.0.1:4290") and os.environ.get("CRM_TEST_MODE")!="1":
        raise RuntimeError("Non-standard upstream only allowed in isolated tests")
    if (not callable(password_resolver) or not cookie_name or
            ttl<600 or ttl>7*24*3600):
        raise RuntimeError("Invalid unified login configuration")
    app=FastAPI(title="M6-39 unified CRM canary",docs_url=None,
                openapi_url=None,redoc_url=None)

    def session(request:Request):
        decoded=BASE._read_multi_session(request.cookies.get(cookie_name),secret=session_secret)
        if not decoded:return None
        uid,version,expiry=decoded
        person=_person(str(db),uid=uid)
        role=_role(person)
        if not role or person["session_version"]!=version:return None
        return person,role,expiry

    @app.get("/_auth/login")
    async def login_get(request:Request):
        next_path=BASE._safe_next(request.query_params.get("next"))
        if session(request):return _security_headers(RedirectResponse(next_path,status_code=303))
        return _security_headers(HTMLResponse(BASE._login_html(next_path,default_user="")))

    @app.post("/_auth/login")
    async def login_post(request:Request):
        origin=request.headers.get("origin")
        if origin and origin!=f"{request.url.scheme}://{request.headers.get('host','')}":
            return _security_headers(Response("Cross-origin login denied",status_code=403))
        try:claimed=int(request.headers.get("content-length","0"))
        except ValueError:claimed=-1
        if claimed<0 or claimed>4096:return _security_headers(Response(status_code=413))
        data=await request.body()
        if len(data)>4096:return _security_headers(Response(status_code=413))
        form=parse_qs(data.decode("utf-8",errors="replace"),keep_blank_values=True)
        username=(form.get("username") or [""])[0]
        password=(form.get("password") or [""])[0]
        next_path=BASE._safe_next((form.get("next") or ["/"])[0])
        person=_person(str(db),username=username) if username in (ALEX_LOGIN,IRIS_LOGIN) else None
        kind=_role(person)
        expected=""
        if kind:
            try:expected=password_resolver(username)
            except (OSError,RuntimeError):pass
        if not kind or not expected or not hmac.compare_digest(password,expected):
            return _security_headers(HTMLResponse(BASE._login_html(next_path,error="invalid",default_user=""),status_code=401))
        token=BASE._make_multi_session(person["id"],person["session_version"],
                                       session_secret,int(time.time())+ttl)
        response=_security_headers(RedirectResponse(next_path,status_code=303))
        BASE._set_session_cookie(response,token=token,max_age=ttl,cookie_name=cookie_name)
        return response

    @app.get("/_auth/logout")
    async def logout():
        response=_security_headers(RedirectResponse("/_auth/login",status_code=303))
        response.delete_cookie(cookie_name,path="/",secure=True,httponly=True,samesite="lax")
        return response

    @app.get("/health")
    async def health():
        return {"ok":True,"canary_only":True,"port":PROXY_PORT,
                "public_gateway_unchanged":True,"email_send_disabled_for_iris":True}

    @app.api_route("/{path:path}",methods=list(_METHODS))
    async def dispatch(path:str,request:Request):
        logged=session(request)
        if not logged:return BASE._login_redirect(request)
        person,kind,expiry=logged
        method=request.method.upper()
        target=_target(request)
        if not target:return _security_headers(Response("Invalid path",status_code=400))
        if path=="api/v1/integrations/customers":
            # The existing public integration token ingestion stays on 4181;
            # it must not be accidentally repurposed by the login canary.
            return _security_headers(Response("Integration routes not commissioned",status_code=405))
        if method not in ("GET","HEAD","OPTIONS"):
            # Reject hostile CSRF origins even with a valid session. Requests
            # without Origin may be legitimate same-origin clients with the
            # signed HttpOnly session; SameSite cookie still applies.
            origin=request.headers.get("origin")
            if origin:
                expected=f"{request.url.scheme}://{request.headers.get('host','')}"
                if not hmac.compare_digest(origin,expected):
                    return _security_headers(Response("Cross-origin write denied",status_code=403))
        content=await request.body()
        if len(content)>10*1024*1024:
            return _security_headers(Response("Body too large",status_code=413))
        headers={k:v for k,v in request.headers.items()
                 if k.lower() not in _REQUEST_DROP and
                 not k.lower().startswith(("x-crm-","x-forwarded-"))}
        headers["accept-encoding"]="identity"
        if kind=="iris":
            headers.update(AUTH.make_headers(method,target,content,person["id"],iris_signing_secret))
            address=iris_base
        elif kind=="alex":
            address=alex_base
        else: return _security_headers(Response(status_code=403))
        try:
            # Crucial: one upstream HTTP client per browser request. A shared
            # httpx cookie jar would silently retain upstream Set-Cookie and
            # replay it to another employee despite stripping browser Cookie.
            async with httpx.AsyncClient(transport=transport,timeout=httpx.Timeout(65.0),
                    follow_redirects=False,trust_env=False) as client:
                upstream=await client.request(method,address+target,
                                              headers=headers,content=content)
        except httpx.HTTPError:
            # Critical: NEVER fall back from Iris 4290 to unscoped Alex 4180.
            return _security_headers(Response("CRM employee backend unavailable",status_code=502))
        response=Response(upstream.content,status_code=upstream.status_code)
        for key,value in upstream.headers.multi_items():
            if key.lower() not in _RESPONSE_DROP:
                response.headers.append(key,value)
        # Restore *safe* upstream path redirects only, never a link to
        # localhost private ports or third-party location.
        location=upstream.headers.get("location")
        if location and location.startswith("/") and not location.startswith("//"):
            response.headers["Location"]=location
        if expiry-int(time.time())<min(ttl//3,3600):
            token=BASE._make_multi_session(person["id"],person["session_version"],
                                           session_secret,int(time.time())+ttl)
            BASE._set_session_cookie(response,token=token,max_age=ttl,cookie_name=cookie_name)
        return _security_headers(response)

    return app
