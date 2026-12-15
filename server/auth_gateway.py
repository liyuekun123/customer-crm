"""Authenticated loopback gateway for the Lanjing CRM public HTTPS entrance.

The CRM itself remains on its existing port so local integrations are unchanged.
This process listens only on loopback. Public tunnels must target this gateway,
never the unprotected CRM or the LAN-only gateway.

Credentials are not stored in the project. By default the password is read
from the macOS login Keychain service com.luoke.crm.gateway for the selected
username.
"""
from __future__ import annotations

import base64
import asyncio
import binascii
import hmac
import html
import logging
import os
import re
import subprocess
import time
from contextlib import asynccontextmanager
from hashlib import sha256
from typing import Callable, Optional
from urllib.parse import parse_qs, quote, urlsplit

import httpx
import sales_auth_context as SALES_AUTH
import customer_intake as CUSTOMER_INTAKE
import crm_account_api_tokens as CRM_API_TOKENS
try:
    from .lan_gateway import is_read_only_historical_route
except ImportError:  # Support legacy direct-module test invocation.
    from lan_gateway import is_read_only_historical_route
try:
    from .public_api_docs import PUBLIC_API_DOC_PATHS
except ImportError:  # Support direct-module test invocation.
    from public_api_docs import PUBLIC_API_DOC_PATHS
from fastapi import FastAPI, Request, HTTPException
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from router_admin_mailbox_m677 import router as ADMIN_MAILBOX_ROUTER
from router_self_mailbox_m678 import router as SELF_MAILBOX_ROUTER
from router_login_password_m683 import router as LOGIN_PASSWORD_ROUTER
from router_staff_invite_m685 import router as STAFF_INVITE_ROUTER

_LOG = logging.getLogger("lanjing.auth_gateway")

DEFAULT_USERNAME = "alexli"
DEFAULT_KEYCHAIN_SERVICE = "com.luoke.crm.gateway"
DEFAULT_UPSTREAM = "http://127.0.0.1:4180"
DEFAULT_TIMEOUT_SECONDS = 60.0
DEFAULT_AI_TIMEOUT_SECONDS = 900.0
DEFAULT_SESSION_KEYCHAIN_SERVICE = "com.luoke.crm.gateway.session"
DEFAULT_SESSION_KEYCHAIN_ACCOUNT = "session"
DEFAULT_SESSION_COOKIE = "luoke_crm_session"
DEFAULT_SESSION_TTL_SECONDS = 90 * 24 * 60 * 60
DEFAULT_SESSION_REFRESH_SECONDS = 30 * 24 * 60 * 60

_HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}
_REQUEST_DROP = _HOP_BY_HOP | {"host", "authorization", "content-length",
                             "x-crm-integration-token-id",
                             "x-crm-api-token-id"} | SALES_AUTH.TRUST_HEADERS
_RESPONSE_DROP = _HOP_BY_HOP | {"content-length", "content-encoding"}
_METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]


def _keychain_password(username: str, service: str, *, allow_explicit: bool = True) -> str:
    """Read the gateway password from macOS Keychain and fail closed."""
    explicit = os.environ.get("CRM_GATEWAY_PASSWORD")
    if allow_explicit and explicit:
        return explicit

    try:
        proc = subprocess.run(
            [
                "/usr/bin/security",
                "find-generic-password",
                "-s",
                service,
                "-a",
                username,
                "-w",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("Unable to read CRM gateway credential from macOS Keychain") from exc

    password = proc.stdout.rstrip("\r\n") if proc.returncode == 0 else ""
    if not password:
        raise RuntimeError(
            f"CRM gateway credential missing in Keychain: service={service!r}, account={username!r}"
        )
    return password


def _keychain_secret(service: str, account: str) -> str:
    """Read a generic secret from macOS Keychain and fail closed."""
    explicit = os.environ.get("CRM_GATEWAY_SESSION_SECRET")
    if explicit:
        return explicit
    try:
        proc = subprocess.run(
            [
                "/usr/bin/security",
                "find-generic-password",
                "-s",
                service,
                "-a",
                account,
                "-w",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("Unable to read CRM session secret from macOS Keychain") from exc
    value = proc.stdout.rstrip("\r\n") if proc.returncode == 0 else ""
    if not value:
        raise RuntimeError(
            f"CRM session secret missing in Keychain: service={service!r}, account={account!r}"
        )
    return value


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64url_decode(value: str) -> bytes:
    padding = "=" * ((4 - len(value) % 4) % 4)
    return base64.urlsafe_b64decode(value + padding)


def _make_session(username: str, secret: str, expires_at: int) -> str:
    payload = f"{username}|{expires_at}".encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), payload, sha256).digest()
    return f"{_b64url_encode(payload)}.{_b64url_encode(sig)}"


def _read_session(
    token: Optional[str],
    *,
    username: str,
    secret: str,
    now: Optional[int] = None,
) -> Optional[int]:
    if not token or "." not in token:
        return None
    try:
        payload_part, sig_part = token.split(".", 1)
        payload = _b64url_decode(payload_part)
        supplied_sig = _b64url_decode(sig_part)
        expected_sig = hmac.new(secret.encode("utf-8"), payload, sha256).digest()
        if not hmac.compare_digest(supplied_sig, expected_sig):
            return None
        raw_user, raw_exp = payload.decode("utf-8").rsplit("|", 1)
        expires_at = int(raw_exp)
    except (ValueError, UnicodeDecodeError, binascii.Error):
        return None
    if not hmac.compare_digest(raw_user, username):
        return None
    if expires_at <= int(now if now is not None else time.time()):
        return None
    return expires_at


def _make_multi_session(user_id: str, version: int, secret: str, expires_at: int) -> str:
    if "|" in user_id or not user_id:
        raise ValueError("Invalid CRM user ID")
    payload = f"multi_v1|{user_id}|{version}|{expires_at}".encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), payload, sha256).digest()
    return f"{_b64url_encode(payload)}.{_b64url_encode(sig)}"


def _read_multi_session(token: Optional[str], *, secret: str, now: Optional[int] = None):
    if not token or "." not in token:
        return None
    try:
        raw, mac = token.split(".", 1)
        payload = _b64url_decode(raw)
        supplied = _b64url_decode(mac)
        actual = hmac.new(secret.encode("utf-8"), payload, sha256).digest()
        if not hmac.compare_digest(actual, supplied):
            return None
        kind, uid, version, expires = payload.decode("utf-8").split("|")
        if kind != "multi_v1" or not uid or int(expires) <= int(now if now is not None else time.time()):
            return None
        return uid, int(version), int(expires)
    except (ValueError, UnicodeDecodeError, binascii.Error):
        return None


def _safe_next(value: Optional[str]) -> str:
    value = str(value or "/").strip()
    if not value.startswith("/") or value.startswith("//"):
        return "/"
    return value


def _login_html(next_path: str, *, error: Optional[str] = None, default_user: str = DEFAULT_USERNAME,
                email_login: bool = False, email_suffix_enabled: bool = False) -> str:
    safe_next = html.escape(next_path, quote=True)
    show_suffix = email_suffix_enabled and not email_login
    escaped_user=html.escape(default_user, quote=True)
    if show_suffix:
        username_field=(
            '<div class="username-combo">'
            '<input id="username" name="username" type="text" '
            'value="'+escaped_user+'" placeholder="iris" '
            'autocomplete="username" spellcheck="false" autocapitalize="none" required>'
            '<span id="mail-suffix" class="mail-suffix" aria-hidden="true">'
            '@lanjingchemical.com</span></div>'
        )
        suffix_script="""<script>
(() => {
 const input=document.getElementById("username");
 const suffix=document.getElementById("mail-suffix");
 if(!input||!suffix)return;
 const sync=()=>{
   const value=input.value.trim().toLowerCase();
   suffix.hidden=value.includes("@")||value==="alexli";
 };
 input.addEventListener("input",sync);
 input.addEventListener("change",sync);
 sync();
})();
</script>"""
    else:
        input_type="email" if email_login else "text"
        username_field=('<input id="username" name="username" type="'+input_type+
            '" value="'+escaped_user+'" autocomplete="username" required>')
        suffix_script=""

    error_html = ('<div class="error">邮箱或密码不正确，请重试。</div>' if email_login else
                  '<div class="error">用户名或密码不正确，请重试。</div>') if error else ""
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#161a21">
<title>登录 · 澜晶客户开发 CRM</title>
<style>
:root{{color-scheme:dark}}*{{box-sizing:border-box}}
body{{margin:0;min-height:100vh;display:grid;place-items:center;background:#0f1115;color:#e6e9ee;font:15px/1.5 -apple-system,BlinkMacSystemFont,"PingFang SC","Helvetica Neue",sans-serif;padding:24px}}
.card{{width:min(420px,100%);background:#161a21;border:1px solid #2a313c;border-radius:20px;padding:28px;box-shadow:0 18px 50px rgba(0,0,0,.35)}}
.logo{{width:52px;height:52px;border-radius:14px;display:grid;place-items:center;background:#11151b;border:1px solid #2b3440;font-size:28px;font-weight:700;margin-bottom:18px}}
h1{{font-size:22px;margin:0 0 6px}}p{{color:#9aa4b2;margin:0 0 20px}}label{{display:block;color:#aab4c1;font-size:13px;margin:12px 0 6px}}
input{{width:100%;min-height:46px;border:1px solid #303845;border-radius:11px;background:#10141a;color:#fff;padding:0 13px;font-size:16px;outline:none}}
input:focus{{border-color:#4a90e2;box-shadow:0 0 0 3px rgba(74,144,226,.16)}}
.username-combo{{display:flex;align-items:center;border:1px solid #303845;border-radius:11px;background:#10141a;overflow:hidden}}
.username-combo:focus-within{{border-color:#4a90e2;box-shadow:0 0 0 3px rgba(74,144,226,.16)}}
.username-combo input{{border:0;box-shadow:none;outline:0;min-width:0;flex:1;width:100%;padding-right:2px}}
.username-combo input:focus{{box-shadow:none;border-color:transparent}}
.mail-suffix{{color:#9aa4b2;padding:0 12px 0 0;font-size:14px;white-space:nowrap;user-select:none}}
.mail-suffix[hidden]{{display:none}}
.username-note{{margin-top:7px;color:#8d98a8;font-size:12px}}
button{{width:100%;min-height:48px;margin-top:20px;border:0;border-radius:11px;background:#4a90e2;color:white;font-size:16px;font-weight:650}}
.note{{margin-top:16px;color:#727d8b;font-size:12px;line-height:1.55}}
.error{{margin:12px 0 4px;padding:10px 12px;border-radius:9px;background:#3a1d1c;color:#efb1ae;border:1px solid #6b2a28}}
</style>
</head>
<body>
<form class="card" method="post" action="/_auth/login">
<div class="logo">客</div>
<h1>澜晶客户开发 CRM</h1>
<p>登录后会自动保持会话；日常使用会自动续期。</p>
{error_html}
<input type="hidden" name="next" value="{safe_next}">
<label for="username">{"员工邮箱 / 管理员用户名" if show_suffix else ("登录邮箱" if email_login else "用户名")}</label>
{username_field}
<label for="password">密码</label>
<input id="password" name="password" type="password" autocomplete="current-password" required autofocus>
<button type="submit">登录</button>
<div class="note">会话采用安全 Cookie 保存。持续使用时自动续期；长期未使用后才需要重新登录。</div>
</form>
{suffix_script}
</body>
</html>"""


def _is_api_request(request: Request) -> bool:
    return request.url.path.startswith("/api/")


def _login_redirect(request: Request) -> Response:
    if _is_api_request(request):
        return Response(
            content='{"detail":"authentication required"}',
            status_code=401,
            media_type="application/json",
            headers={"Cache-Control": "no-store", "X-Luoke-Login": "/_auth/login"},
        )
    next_path = request.url.path
    if request.url.query:
        next_path += "?" + request.url.query
    return RedirectResponse(
        url="/_auth/login?next=" + quote(_safe_next(next_path), safe=""),
        status_code=303,
        headers={"Cache-Control": "no-store"},
    )


def _set_session_cookie(response: Response, *, token: str, max_age: int, cookie_name: str) -> None:
    response.set_cookie(
        key=cookie_name,
        value=token,
        max_age=max_age,
        httponly=True,
        secure=True,
        samesite="lax",
        path="/",
    )


def _authorized(header_value: Optional[str], username: str, password: str) -> bool:
    if not header_value:
        return False
    try:
        scheme, encoded = header_value.split(" ", 1)
    except ValueError:
        return False
    if scheme.lower() != "basic":
        return False

    try:
        decoded = base64.b64decode(encoded, validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return False
    if ":" not in decoded:
        return False

    supplied_user, supplied_password = decoded.split(":", 1)
    return hmac.compare_digest(supplied_user, username) and hmac.compare_digest(
        supplied_password, password
    )


def _unauthorized() -> Response:
    return Response(
        content="Authentication required.",
        status_code=401,
        media_type="text/plain",
        headers={
            "WWW-Authenticate": 'Basic realm="Luoke CRM", charset="UTF-8"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "same-origin",
        },
    )


def create_app(
    *,
    username: Optional[str] = None,
    password: Optional[str] = None,
    session_secret: Optional[str] = None,
    upstream_base_url: Optional[str] = None,
    upstream_transport: Optional[httpx.AsyncBaseTransport] = None,
    multi_user: bool | None = None,
    users_db_path: Optional[str] = None,
    user_password_resolver: Optional[Callable[[str], str]] = None,
    email_login: bool = False,
    legacy_alex_session_migrate: bool = False,
    isolated_pg_approval: bool = False,
    pg_identity=None,
) -> FastAPI:
    """Create the gateway app."""
    # Explicit in-process rehearsal only. Never mount a PG write route beside
    # the real SQLite upstream or enable this with an environment flag.
    if isolated_pg_approval and (
        os.environ.get("CRM_TEST_MODE") != "1" or multi_user is not True
        or not isinstance(upstream_transport, httpx.ASGITransport)
        or not session_secret or not password or not user_password_resolver
        or legacy_alex_session_migrate
    ):
        raise RuntimeError("Isolated PG approval gateway requires synthetic dependencies")
    if isolated_pg_approval:
        from postgres_gateway_identity import IdentityRepository,IdentityUnavailable
        if (not isinstance(pg_identity,IdentityRepository) or users_db_path is not None
                or getattr(upstream_transport.app.state,"private_pg_root",None)!=pg_identity.pool.root):
            raise RuntimeError("Isolated PG approval gateway requires matching native identity repository")
    elif pg_identity is not None:
        raise RuntimeError("PG identity is rehearsal-only")
    username = (username or os.environ.get("CRM_GATEWAY_USERNAME") or DEFAULT_USERNAME).strip()
    if not username or ":" in username:
        raise RuntimeError("CRM gateway username must be non-empty and cannot contain ':'")

    service = (
        os.environ.get("CRM_GATEWAY_KEYCHAIN_SERVICE") or DEFAULT_KEYCHAIN_SERVICE
    ).strip()
    if not service:
        raise RuntimeError("CRM gateway Keychain service name cannot be empty")

    password = password if password is not None else _keychain_password(username, service)
    if not password:
        raise RuntimeError("CRM gateway password cannot be empty")
    multi_user = SALES_AUTH.enabled() if multi_user is None else bool(multi_user)
    if multi_user and not isolated_pg_approval:
        users_db_path = users_db_path or os.environ.get("CRM_DB")
        if not users_db_path:
            raise RuntimeError("Multi-user gateway requires explicit CRM_DB")
        users_db_path = os.path.realpath(os.path.expanduser(users_db_path))
        if not os.path.isfile(users_db_path):
            raise RuntimeError("Multi-user CRM database missing")
    password_resolver = user_password_resolver or (
        lambda selected_username: _keychain_password(selected_username, service, allow_explicit=False)
    )

    def lookup_identity(**kwargs):
        if isolated_pg_approval:
            return pg_identity.lookup(**kwargs)
        return SALES_AUTH.lookup_user(users_db_path,**kwargs)

    def lookup_alias(login):
        if isolated_pg_approval:
            return pg_identity.alex_alias(login)
        return SALES_AUTH.lookup_alex_login_alias(users_db_path,login)

    def _session_person(token: Optional[str], *, now: int | None = None):
        if not multi_user:
            return None
        parsed = _read_multi_session(token, secret=session_secret, now=now)
        if not parsed:
            if not legacy_alex_session_migrate:
                return None
            # Transparent one-time conversion of the OLD 4181 Alex session:
            # the old token is HMAC-verified with the same Keychain secret
            # and only ever identifies legacy username `alexli`. It cannot
            # be used by Iris, a new employee or a query-parameter identity.
            old_expiry=_read_session(token,username="alexli",
                                     secret=session_secret,now=now)
            if not old_expiry or username!="alexli":
                return None
            admin=SALES_AUTH.lookup_user(users_db_path,username="alexli")
            if (not admin or admin["id"]!="usr_alex" or
                admin["role"]!="admin" or admin["status"]!="active"):
                return None
            # Force reissue as a multi_v1 cookie on the first proxied request
            # without requiring the Alex operator to login again.
            return admin,int(time.time())+60
        uid, version, expiry = parsed
        person = lookup_identity(user_id=uid)
        if not person or person["status"] != "active" or person["session_version"] != version:
            return None
        return person, expiry

    def _api_person(request: Request, *, now: int | None = None):
        """Resolve the *same* web user from an independent API credential.

        A Bearer header never falls back to a cookie: revoked credentials fail
        closed even if the caller happens to have a browser session.
        """
        if not multi_user or not request.url.path.startswith("/api/"):
            return None
        auth = request.headers.get("authorization", "")
        if not auth.lower().startswith("bearer "):
            return None
        token = CRM_API_TOKENS.verify(users_db_path, auth)
        if not token:
            return None
        person = SALES_AUTH.lookup_user(users_db_path,user_id=token["owner_user_id"])
        if not person or person["status"] != "active":
            return None
        return person,token

    def _actor_from_request(request: Request, *, now: int | None = None):
        if request.headers.get("authorization","").lower().startswith("bearer "):
            authenticated=_api_person(request,now=now)
            if authenticated:
                return authenticated[0],None,authenticated[1]
            return None
        authenticated=_session_person(request.cookies.get(session_cookie),now=now)
        return (authenticated[0],authenticated[1],None) if authenticated else None


    upstream = (
        upstream_base_url
        or os.environ.get("CRM_GATEWAY_UPSTREAM")
        or DEFAULT_UPSTREAM
    ).rstrip("/")
    timeout = float(os.environ.get("CRM_GATEWAY_UPSTREAM_TIMEOUT", DEFAULT_TIMEOUT_SECONDS))
    ai_timeout = float(
        os.environ.get("CRM_GATEWAY_AI_UPSTREAM_TIMEOUT", DEFAULT_AI_TIMEOUT_SECONDS)
    )
    session_service = (
        os.environ.get("CRM_GATEWAY_SESSION_KEYCHAIN_SERVICE") or DEFAULT_SESSION_KEYCHAIN_SERVICE
    ).strip()
    session_account = (
        os.environ.get("CRM_GATEWAY_SESSION_KEYCHAIN_ACCOUNT") or DEFAULT_SESSION_KEYCHAIN_ACCOUNT
    ).strip()
    session_secret = session_secret or _keychain_secret(session_service, session_account)
    session_cookie = (os.environ.get("CRM_GATEWAY_SESSION_COOKIE") or DEFAULT_SESSION_COOKIE).strip()
    session_ttl = max(3600, int(os.environ.get("CRM_GATEWAY_SESSION_TTL_SECONDS", DEFAULT_SESSION_TTL_SECONDS)))
    session_refresh = max(
        600,
        min(
            session_ttl - 60,
            int(os.environ.get("CRM_GATEWAY_SESSION_REFRESH_SECONDS", DEFAULT_SESSION_REFRESH_SECONDS)),
        ),
    )

    client = httpx.AsyncClient(
        base_url=upstream,
        follow_redirects=False,
        timeout=httpx.Timeout(timeout),
        transport=upstream_transport,
        trust_env=False,
        # Loopback service restarts invalidate pooled keepalive connections.
        limits=httpx.Limits(max_keepalive_connections=0),
    )

    @asynccontextmanager
    async def _lifespan(_: FastAPI):
        try:
            yield
        finally:
            await client.aclose()

    app = FastAPI(
        title="Lanjing CRM Auth Gateway",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=_lifespan,
    )
    app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=5)

    if isolated_pg_approval:
        @app.exception_handler(IdentityUnavailable)
        async def identity_unavailable(request,exc):
            return Response("CRM identity temporarily unavailable",status_code=503,
                            headers={"Cache-Control":"no-store"})

    @app.get("/_auth/login")
    async def login_page(request: Request):
        next_path = _safe_next(request.query_params.get("next"))
        if multi_user:
            authenticated = _session_person(request.cookies.get(session_cookie))
            if authenticated:
                return RedirectResponse(url=next_path, status_code=303)
        else:
            expires_at = _read_session(
                request.cookies.get(session_cookie), username=username, secret=session_secret
            )
            if expires_at:
                return RedirectResponse(url=next_path, status_code=303)
        return HTMLResponse(_login_html(next_path, default_user="" if multi_user else username,
                                        email_login=email_login,
                                        email_suffix_enabled=multi_user),
                            headers={"Cache-Control": "no-store"})

    @app.post("/_auth/login")
    async def login_submit(request: Request):
        raw = (await request.body()).decode("utf-8", errors="replace")
        form = parse_qs(raw, keep_blank_values=True)
        supplied_user = (form.get("username") or [""])[0].strip()
        supplied_password = (form.get("password") or [""])[0]
        next_path = _safe_next((form.get("next") or ["/"])[0])
        person = None
        if multi_user:
            # Preserve existing full-email and Alex usernames. A short employee
            # prefix is resolved only to the matching *registered* company user.
            lookup_name = supplied_user.lower() if "@" in supplied_user else supplied_user
            person = lookup_identity(username=lookup_name)
            if not person:
                person = lookup_alias(supplied_user)
            if (not person and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_.-]{0,63}", supplied_user)):
                candidate = lookup_identity(
                    username=supplied_user.lower()+"@lanjingchemical.com")
                if candidate and candidate["role"] == "sales":
                    person = candidate
            expected = ""
            if person and person["status"] == "active":
                try:
                    expected = password_resolver(person["username"])
                except (RuntimeError, OSError):
                    expected = ""
            valid = bool(person and person["status"] == "active" and expected
                         and hmac.compare_digest(supplied_password, expected))
        else:
            valid = hmac.compare_digest(supplied_user, username) and hmac.compare_digest(
                supplied_password, password
            )
        if not valid:
            return HTMLResponse(
                _login_html(next_path, error="invalid",
                            default_user="" if multi_user else username,
                            email_login=email_login,
                            email_suffix_enabled=multi_user),
                status_code=401,
                headers={"Cache-Control": "no-store"},
            )
        now_epoch = int(time.time())
        token = (_make_multi_session(person["id"], person["session_version"], session_secret,
                                     now_epoch + session_ttl) if multi_user else
                 _make_session(username, session_secret, now_epoch + session_ttl))
        response = RedirectResponse(url=next_path, status_code=303)
        _set_session_cookie(response, token=token, max_age=session_ttl, cookie_name=session_cookie)
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/_auth/logout")
    async def logout():
        response = RedirectResponse(url="/_auth/login", status_code=303)
        response.delete_cookie(
            key=session_cookie, path="/", secure=True, httponly=True, samesite="lax"
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    async def _serve_public_api_docs(request: Request) -> Response:
        if isolated_pg_approval:
            return Response(status_code=404, headers={"Cache-Control": "no-store"})
        if request.method.upper() not in {"GET", "HEAD"}:
            return Response(
                "Method Not Allowed",
                status_code=405,
                headers={"Allow": "GET, HEAD", "Cache-Control": "no-store"},
            )
        # Anonymous upstream fetch: NEVER forward Cookie, Authorization, or
        # X-CRM-* identity headers for public read-only documentation routes.
        pub_headers = {"accept-encoding": "identity"}
        if request.headers.get("accept"):
            pub_headers["accept"] = request.headers["accept"]
        fwd_host = request.headers.get("x-forwarded-host") or request.headers.get("host")
        if fwd_host:
            pub_headers["x-forwarded-host"] = fwd_host
        fwd_proto = request.headers.get("x-forwarded-proto") or request.url.scheme
        if fwd_proto:
            pub_headers["x-forwarded-proto"] = fwd_proto
        target = request.url.path
        if request.url.query:
            target += "?" + request.url.query
        try:
            for attempt in range(2):
                try:
                    upstream_response = await client.request(
                        request.method.upper(),
                        target,
                        headers=pub_headers,
                        timeout=httpx.Timeout(timeout),
                    )
                    break
                except httpx.HTTPError:
                    if attempt == 1:
                        raise
                    await asyncio.sleep(0.25)
        except httpx.HTTPError as exc:
            _LOG.error("Public API docs upstream failed: exception=%s", type(exc).__name__)
            return Response(
                "CRM API docs are temporarily unavailable; retry shortly.",
                status_code=(504 if isinstance(exc, httpx.TimeoutException) else 502),
                media_type="text/plain",
                headers={"Cache-Control": "no-store"},
            )
        downstream = Response(
            content=upstream_response.content,
            status_code=upstream_response.status_code,
        )
        for name, value in upstream_response.headers.multi_items():
            if name.lower() not in (_RESPONSE_DROP | {"set-cookie"}):
                downstream.headers.append(name, value)
        downstream.headers["X-Content-Type-Options"] = "nosniff"
        downstream.headers["X-Frame-Options"] = "DENY"
        downstream.headers["Referrer-Policy"] = "same-origin"
        downstream.headers["X-Robots-Tag"] = "noindex, nofollow"
        if request.headers.get("x-forwarded-proto", "").lower() == "https":
            downstream.headers["Strict-Transport-Security"] = "max-age=31536000"
        return downstream

    for _doc_path in sorted(PUBLIC_API_DOC_PATHS):
        app.add_api_route(_doc_path, _serve_public_api_docs, methods=_METHODS)

    @app.middleware("http")
    async def admin_mailbox_session_guard(request:Request, call_next):
        if isolated_pg_approval:
            path=request.url.path
            if path not in ("/_auth/login","/_auth/logout") and not (
                request.method=="POST" and re.fullmatch(r"/api/email-outbox/[^/]+/approve",path)
            ):
                return Response(status_code=404,headers={"Cache-Control":"no-store"})
            if request.headers.get("authorization"):
                return Response(status_code=403,headers={"Cache-Control":"no-store"})
            origin=request.headers.get("origin","")
            if request.method=="POST" and origin and origin!=str(request.base_url).rstrip("/"):
                return Response(status_code=403,headers={"Cache-Control":"no-store"})
        is_admin_mail=request.url.path.startswith("/api/admin/employee-mailboxes")
        is_self_mail=request.url.path.startswith("/api/my/employee-mailbox")
        is_login_pwd=request.url.path.startswith("/api/login-password")
        if is_admin_mail or is_self_mail or is_login_pwd:
            if not multi_user:
                return Response("Administrator login required",status_code=403)
            verified=_actor_from_request(request)
            if not verified or (is_admin_mail and verified[0].get("role")!="admin"):
                return Response("Signed account permission required",status_code=403,
                                headers={"Cache-Control":"no-store"})
            person,_,_=verified
            if person.get("status")!="active":
                return Response("Administrator session inactive",status_code=403)
            request.state.crm_gateway_user_verified=True
            request.state.crm_gateway_admin_verified=(is_admin_mail and person["role"]=="admin")
            request.state.crm_user_id=person["id"]
            request.state.crm_user_role=person["role"]
        return await call_next(request)

    app.include_router(ADMIN_MAILBOX_ROUTER)
    app.include_router(SELF_MAILBOX_ROUTER)
    app.include_router(LOGIN_PASSWORD_ROUTER)
    app.include_router(STAFF_INVITE_ROUTER)

    @app.get("/api/my/crm-api-tokens")
    async def list_crm_api_tokens(request:Request):
        verified=_actor_from_request(request)
        if not verified:
            return _login_redirect(request)
        return CRM_API_TOKENS.list_owned(users_db_path,verified[0]["id"])

    @app.post("/api/my/crm-api-tokens")
    async def issue_crm_api_token(request:Request):
        verified=_actor_from_request(request)
        if not verified:
            return _login_redirect(request)
        if "application/json" not in request.headers.get("content-type","").lower():
            raise HTTPException(415,"Only JSON token issuance is supported")
        origin=request.headers.get("origin","")
        if origin and urlsplit(origin).netloc.lower()!=request.headers.get("host","").lower():
            raise HTTPException(403,"Cross-origin token issuance denied")
        raw=await request.body()
        if len(raw)>2048:
            raise HTTPException(413,"Token issuance payload too large")
        try:
            import json
            payload=json.loads(raw)
        except (ValueError,UnicodeDecodeError):
            raise HTTPException(422,"Malformed token issuance JSON")
        if not isinstance(payload,dict):
            raise HTTPException(422,"Token issuance must be a JSON object")
        return CRM_API_TOKENS.issue(users_db_path,verified[0]["id"],
            name=payload.get("name"),valid_days=payload.get("valid_days",30))

    @app.post("/api/my/crm-api-tokens/{token_id}/revoke")
    async def revoke_crm_api_token(token_id:str,request:Request):
        verified=_actor_from_request(request)
        if not verified:
            return _login_redirect(request)
        if "application/json" not in request.headers.get("content-type","").lower():
            raise HTTPException(415,"Only JSON token revocation is supported")
        origin=request.headers.get("origin","")
        if origin and urlsplit(origin).netloc.lower()!=request.headers.get("host","").lower():
            raise HTTPException(403,"Cross-origin token revocation denied")
        return CRM_API_TOKENS.revoke(users_db_path,verified[0]["id"],token_id)

    @app.api_route("/{path:path}", methods=_METHODS)
    async def _proxy(path: str, request: Request) -> Response:
        if (path.startswith("api/admin/employee-mailboxes") or
                path.startswith("api/my/employee-mailbox") or
                path.startswith("api/login-password")):
            return Response("Unknown administrator route",status_code=404,
                            headers={"Cache-Control":"no-store"})
        if path.startswith("api/my/crm-api-tokens"):
            return Response("Unknown CRM API token route",status_code=404,
                            headers={"Cache-Control":"no-store"})
        now_epoch = int(time.time())
        person = None
        # Narrow Worker-to-CRM endpoint. The gateway never grants a CRM user
        # identity here; the legacy backend verifies a separate HMAC and
        # deduplicates the event. Both releases are disabled by default.
        engagement_path = path == "track/internal/ingest"
        is_external_engagement = (engagement_path and
            request.method.upper() == "POST" and
            os.environ.get("CRM_ENGAGEMENT_INGEST_GATEWAY_READY") == "1")
        if engagement_path:
            if not is_external_engagement:
                return Response(status_code=404,headers={"Cache-Control":"no-store"})
            if "application/json" not in request.headers.get("content-type","").lower():
                return Response(status_code=415)
            stamp=request.headers.get("x-engagement-timestamp","")
            signature=request.headers.get("x-engagement-signature","")
            if (re.fullmatch(r"[0-9]{10,11}",stamp) is None or
                    re.fullmatch(r"[0-9a-f]{64}",signature) is None):
                return Response(status_code=401)
            try:
                claimed=int(request.headers.get("content-length","0"))
            except ValueError:
                claimed=-1
            if claimed < 0 or claimed > 4096:
                return Response(status_code=413)
        is_external_intake = (
            request.method.upper() == "POST"
            and (
                path == "api/v1/integrations/customers"
                or re.fullmatch(
                    r"api/v1/integrations/customers/CUS-[0-9]+/(research|contacts)",
                    path,
                ) is not None
            )
        )
        if is_external_intake:
            try:
                claimed_size = int(request.headers.get("content-length", "0"))
            except ValueError:
                claimed_size = -1
            if claimed_size < 0 or claimed_size > 65536:
                return Response("Integration request too large", status_code=413)
        integration_token = None
        account_api_token = None
        if is_external_engagement:
            session_exp=None
            basic_ok=False
        elif is_external_intake:
            # Bearer credentials can only reach the single, narrow intake
            # route. Never allow them to authenticate the general CRM API.
            integration_db = users_db_path or os.environ.get("CRM_DB")
            integration_token = (CUSTOMER_INTAKE.verify_token(
                os.path.realpath(os.path.expanduser(integration_db)),
                request.headers.get("authorization")
            ) if integration_db else None)
            if not integration_token:
                return Response("Invalid or expired integration token", status_code=401,
                                headers={"Cache-Control": "no-store"})
            person = SALES_AUTH.lookup_user(
                integration_db, user_id=integration_token["owner_user_id"]
            )
            if not person:
                return Response("Invalid integration user", status_code=401,
                                headers={"Cache-Control": "no-store"})
            session_exp = None
            basic_ok = False
        elif multi_user:
            authenticated = _actor_from_request(request,now=now_epoch)
            if not authenticated:
                return _login_redirect(request)
            person, session_exp, account_api_token = authenticated
            basic_ok = False
        else:
            basic_ok = _authorized(request.headers.get("authorization"), username, password)
            session_exp = _read_session(
                request.cookies.get(session_cookie),
                username=username,
                secret=session_secret,
                now=now_epoch,
            )
            if not basic_ok and not session_exp:
                return _login_redirect(request)

        headers = {
            name: value
            for name, value in request.headers.items()
            if name.lower() not in _REQUEST_DROP
        }
        if is_external_engagement:
            headers.pop("cookie",None)
        if is_external_intake:
            headers.pop("cookie", None)
            headers["x-crm-integration-token-id"] = integration_token["id"]
        if account_api_token:
            # The downstream actor still receives the standard signed
            # identity, and enforces the exact same route/role/owner policy.
            headers.pop("cookie",None)
            headers["x-crm-api-token-id"]=account_api_token["id"]
        # Authentication already succeeded above; preserve loopback identity
        # for only the same two archive READ endpoints. All other routes retain
        # their usual forwarded-client metadata.
        if request.client and request.client.host and not is_read_only_historical_route(request.method, "/" + path):
            prior_forwarded_for = request.headers.get("x-forwarded-for")
            headers["x-forwarded-for"] = (
                f"{prior_forwarded_for}, {request.client.host}"
                if prior_forwarded_for
                else request.client.host
            )
        if request.headers.get("host"):
            headers["x-forwarded-host"] = request.headers["host"]
        # httpx transparently decodes its upstream response; never forward
        # browser-only compression schemes to a client decoder that may not
        # support them. The browser<->Caddy leg compresses independently.
        headers["accept-encoding"] = "identity"

        target = "/" + path
        if request.url.query:
            target += "?" + request.url.query

        if isolated_pg_approval:
            if request.method != "POST" or not re.fullmatch(r"api/email-outbox/[^/]+/approve",path):
                return Response(status_code=404,headers={"Cache-Control":"no-store"})
            if is_external_intake or is_external_engagement or account_api_token:
                return Response(status_code=403,headers={"Cache-Control":"no-store"})
            headers.pop("cookie",None)

        try:
            is_long_ai_request = (
                request.method == "POST"
                and (
                    (path.startswith("api/email-inbound/")
                     and (path.endswith("/analyze") or path.endswith("/reanalyze")))
                    or re.fullmatch(r"api/email-outbox/[^/]+/ai-rewrite",path)
                )
            )
            request_timeout = httpx.Timeout(
                ai_timeout if is_long_ai_request else timeout
            )
            payload = await request.body()
            if is_external_engagement and len(payload) > 4096:
                return Response(status_code=413)
            if is_external_intake and len(payload) > 65536:
                return Response("Integration request too large", status_code=413)
            # The Worker ingestion channel authenticates with its own HMAC in
            # router_email_engagement. It has no CRM user session and must not
            # be signed as one (person is deliberately None for this route).
            signed_forward=(multi_user or is_external_intake) and not is_external_engagement
            if account_api_token:
                CRM_API_TOKENS.record_use(users_db_path,account_api_token["id"])
            # Reads may be retried once. A write is NEVER replayed on a
            # read/write timeout (upstream may have committed it). A POST
            # ConnectError/ConnectTimeout happens before transmission and
            # can safely retry once across a brief backend restart.
            retry_reads = request.method in {"GET", "HEAD"}
            attempts = 1 if isolated_pg_approval else (2 if retry_reads or request.method == "POST" else 1)
            for attempt in range(attempts):
                try:
                    # Session validation time is not the transport signing time.
                    # Sign immediately before EVERY attempt, including a safe retry.
                    if signed_forward:
                        signer = SALES_AUTH.make_nonce_headers if isolated_pg_approval else SALES_AUTH.make_headers
                        headers.update(signer(
                            request.method,target,payload,person["id"],session_secret,
                            **({"session_version":person["session_version"]} if isolated_pg_approval else {})))
                    upstream_response = await client.request(
                        request.method,
                        target,
                        headers=headers,
                        content=payload,
                        timeout=request_timeout,
                    )
                    if (signed_forward and retry_reads and attempt+1<attempts
                            and upstream_response.status_code==401):
                        try:
                            internal_reject=upstream_response.json().get("detail")=="Invalid employee signature"
                        except (ValueError,AttributeError):
                            internal_reject=False
                        if internal_reject:
                            _LOG.warning("Retrying read after internal employee assertion rejection")
                            await asyncio.sleep(0.25)
                            continue
                    break
                except httpx.HTTPError as exc:
                    # Never fall out of this loop with undefined
                    # upstream_response. This previously turned a POST
                    # connection failure into an unrelated HTTP 500.
                    can_retry = (
                        attempt + 1 < attempts and (
                            retry_reads or isinstance(
                                exc,(httpx.ConnectError,httpx.ConnectTimeout)
                            )
                        )
                    )
                    if not can_retry:
                        raise
                    await asyncio.sleep(0.25)
        except httpx.HTTPError as exc:
            # No credentials/customer data in error logs.
            _LOG.error("Authenticated CRM upstream failed: method=%s path_root=%s exception=%s",
                       request.method, "api" if path.startswith("api/") else "page",
                       type(exc).__name__)
            ambiguous_write = (
                request.method not in {"GET", "HEAD"}
                and isinstance(exc,(httpx.ReadTimeout,httpx.ReadError,
                                    httpx.WriteTimeout,httpx.WriteError))
            )
            return Response(
                content=(
                    "CRM upstream reply timed out; check whether the draft "
                    "was generated before retrying."
                    if ambiguous_write else
                    "CRM upstream is temporarily unavailable; retry shortly."
                ),
                status_code=(504 if isinstance(exc,httpx.TimeoutException) else 502),
                media_type="text/plain",
                headers={"Cache-Control": "no-store"},
            )

        downstream = Response(
            content=upstream_response.content,
            status_code=upstream_response.status_code,
        )
        for name, value in upstream_response.headers.multi_items():
            if name.lower() not in _RESPONSE_DROP:
                downstream.headers.append(name, value)

        downstream.headers["X-Content-Type-Options"] = "nosniff"
        downstream.headers["X-Frame-Options"] = "DENY"
        downstream.headers["Referrer-Policy"] = "same-origin"
        # Cloudflare must never cache the session-dependent CRM entry page.
        # A shared URL "/" serves either Alex's classic CRM or Iris's
        # employee-scoped CRM according to the signed HttpOnly cookie.
        # Leave versioned static files and unrelated API cache policies alone.
        if request.method in ("GET","HEAD") and path == "":
            downstream.headers["Cache-Control"] = "private, no-store"
        if request.headers.get("x-forwarded-proto", "").lower() == "https":
            downstream.headers["Strict-Transport-Security"] = "max-age=31536000"
        if not is_external_intake and not multi_user and basic_ok and not session_exp:
            migrated = _make_session(username, session_secret, now_epoch + session_ttl)
            _set_session_cookie(
                downstream, token=migrated, max_age=session_ttl, cookie_name=session_cookie
            )
        elif not is_external_intake and session_exp and session_exp - now_epoch <= session_refresh:
            renewed = (_make_multi_session(person["id"], person["session_version"],
                                           session_secret, now_epoch + session_ttl)
                       if multi_user else
                       _make_session(username, session_secret, now_epoch + session_ttl))
            _set_session_cookie(
                downstream, token=renewed, max_age=session_ttl, cookie_name=session_cookie
            )
        if account_api_token:
            downstream.headers["Cache-Control"]="no-store"
        return downstream

    return app
