"""M2 trusted gateway assertions for opt-in multi-user CRM.

No client-supplied username, email, From address or WA number is trusted.
Feature flag CRM_MULTI_USER_AUTH=1 stays OFF until gateway/backend and
internal service callers are verified together. No production credentials here.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import sqlite_connection_policy as SQLITE
from contextlib import closing
import subprocess
import time
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

HDR_USER = "x-crm-signed-user"
HDR_TIME = "x-crm-auth-timestamp"
HDR_MAC = "x-crm-auth-signature"
HDR_NONCE = "x-crm-auth-nonce"
HDR_SESSION_VERSION = "x-crm-auth-session-version"
LEGACY_IDENTITY_HEADERS = frozenset({HDR_USER, HDR_TIME, HDR_MAC})
PG_IDENTITY_EXTENSIONS = frozenset({HDR_NONCE, HDR_SESSION_VERSION})
TRUST_HEADERS = LEGACY_IDENTITY_HEADERS | PG_IDENTITY_EXTENSIONS
MAX_SKEW_SECONDS = 45


class IdentityAssertionError(RuntimeError):
    pass


@lru_cache(maxsize=1)
def shared_secret() -> str:
    """Same macOS Keychain service/account as current gateway's session secret."""
    secret = os.environ.get("CRM_GATEWAY_SESSION_SECRET", "")
    if secret:
        return secret
    service = os.environ.get("CRM_GATEWAY_SESSION_KEYCHAIN_SERVICE", "com.luoke.crm.gateway.session")
    account = os.environ.get("CRM_GATEWAY_SESSION_KEYCHAIN_ACCOUNT", "session")
    try:
        p = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-s", service,
             "-a", account, "-w"],
            capture_output=True, text=True, timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise IdentityAssertionError("CRM identity secret unavailable") from exc
    if p.returncode or not p.stdout.strip():
        raise IdentityAssertionError("CRM identity secret missing")
    return p.stdout.rstrip("\r\n")


def enabled() -> bool:
    return os.environ.get("CRM_MULTI_USER_AUTH", "") == "1"


def _canonical(method: str, target: str, user_id: str,
               timestamp: int, body: bytes) -> bytes:
    if not target.startswith("/") or target.startswith("//"):
        raise IdentityAssertionError("Invalid CRM request target")
    return "\n".join((
        method.upper(), target, user_id, str(timestamp),
        hashlib.sha256(body).hexdigest(),
    )).encode("utf-8")


def make_headers(method: str, target: str, body: bytes, user_id: str,
                 secret: str, *, timestamp: int | None = None) -> dict[str, str]:
    if not secret or not user_id:
        raise IdentityAssertionError("Missing trusted identity context")
    ts = int(time.time()) if timestamp is None else int(timestamp)
    msg = _canonical(method, target, user_id, ts, body)
    return {
        HDR_USER: user_id,
        HDR_TIME: str(ts),
        HDR_MAC: hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest(),
    }


def verify_headers(method: str, target: str, body: bytes, headers,
                   secret: str, *, now: int | None = None) -> str:
    user_id = str(headers.get(HDR_USER, "")).strip()
    stamp = str(headers.get(HDR_TIME, "")).strip()
    signature = str(headers.get(HDR_MAC, "")).strip()
    if not user_id or len(user_id) > 128 or not signature or len(signature) != 64:
        raise IdentityAssertionError("Missing or malformed identity assertion")
    try:
        ts = int(stamp)
    except (TypeError, ValueError) as exc:
        raise IdentityAssertionError("Invalid identity timestamp") from exc
    if abs(int(time.time() if now is None else now) - ts) > MAX_SKEW_SECONDS:
        raise IdentityAssertionError("Stale identity assertion")
    expected = make_headers(method, target, body, user_id, secret, timestamp=ts)[HDR_MAC]
    if not hmac.compare_digest(expected, signature):
        raise IdentityAssertionError("Identity assertion does not match request")
    return user_id


def make_nonce_headers(method: str, target: str, body: bytes, user_id: str,
                       secret: str, *, timestamp: int | None = None,
                       nonce: str | None = None, session_version: int | None = None) -> dict[str, str]:
    """Versioned assertion for isolated PG approval only; legacy stays unchanged."""
    nonce = secrets.token_hex(16) if nonce is None else nonce
    if not isinstance(nonce, str) or not re.fullmatch(r"[0-9a-f]{32}", nonce):
        raise IdentityAssertionError("Invalid assertion nonce")
    headers = make_headers(method, target, body, user_id, secret, timestamp=timestamp)
    msg = b"crm-approval-v2\n" + _canonical(
        method, target, user_id, int(headers[HDR_TIME]), body) + b"\n" + nonce.encode("ascii")
    if session_version is not None:
        if type(session_version) is not int or not 0<=session_version<=9223372036854775807:
            raise IdentityAssertionError("Invalid session version")
        headers[HDR_SESSION_VERSION]=str(session_version)
        msg=b"crm-approval-session-v3\n"+msg+b"\n"+str(session_version).encode("ascii")
    headers[HDR_NONCE] = nonce
    headers[HDR_MAC] = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    return headers


def verify_nonce_headers(method: str, target: str, body: bytes, headers,
                         secret: str, *, now: int | None = None, require_session: bool = False) -> str:
    user_id = str(headers.get(HDR_USER, "")).strip()
    signature = str(headers.get(HDR_MAC, "")).strip()
    nonce = headers.get(HDR_NONCE, "")
    if not user_id or len(user_id) > 128 or not re.fullmatch(r"[0-9a-f]{64}", signature):
        raise IdentityAssertionError("Missing or malformed identity assertion")
    try:
        ts = int(headers.get(HDR_TIME, ""))
    except (TypeError, ValueError) as exc:
        raise IdentityAssertionError("Invalid identity timestamp") from exc
    if abs(int(time.time() if now is None else now) - ts) > MAX_SKEW_SECONDS:
        raise IdentityAssertionError("Stale identity assertion")
    version=headers.get(HDR_SESSION_VERSION)
    if version is not None and not re.fullmatch(r"0|[1-9][0-9]{0,18}",str(version)):
        raise IdentityAssertionError("Invalid session version")
    if require_session and version is None:
        raise IdentityAssertionError("Missing session version")
    expected = make_nonce_headers(method, target, body, user_id, secret,
                                  timestamp=ts, nonce=nonce,session_version=int(version) if version is not None else None)[HDR_MAC]
    if not hmac.compare_digest(expected, signature):
        raise IdentityAssertionError("Identity assertion does not match request")
    return user_id


def lookup_user(db_path: str, *, user_id: str | None = None,
                username: str | None = None) -> dict | None:
    """Read-only, never mutates the CRM business database."""
    if bool(user_id) == bool(username):
        raise ValueError("Exactly one user identifier required")
    from database_engine_config import selected_engine
    import database_access as DB_ACCESS
    p = Path(db_path).expanduser().resolve()
    if selected_engine() != "postgresql" and not p.is_file():
        return None
    with closing(DB_ACCESS.open_readonly(p, timeout=8, rows=True)) as conn:
        if user_id:
            row = conn.execute(
                "SELECT id,username,display_name,role,status,session_version FROM crm_users WHERE id=?",
                (user_id,),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT id,username,display_name,role,status,session_version FROM crm_users WHERE username=?",
                (username,),
            ).fetchone()
        return dict(row) if row else None


def lookup_alex_login_alias(db_path: str, login: str) -> dict | None:
    """Resolve the owner's explicit aliases through an existing mailbox binding.

    Never creates users/bindings or changes the canonical password lookup key.
    Delegation or an ambiguous mailbox owner cannot grant administrator login.
    """
    if login.strip().casefold() not in {"alex", "alex@lanjingchemical.com"}:
        return None
    from database_engine_config import selected_engine
    import database_access as DB_ACCESS
    p = Path(db_path).expanduser().resolve()
    if selected_engine() != "postgresql" and not p.is_file():
        return None
    try:
        with closing(DB_ACCESS.open_readonly(p, timeout=8)) as conn:
            rows = conn.execute(
                """SELECT DISTINCT b.user_id FROM user_channel_bindings b
                   JOIN channel_accounts a ON a.id=b.account_id
                   WHERE lower(a.address_normalized)='alex@lanjingchemical.com'
                     AND a.company_id='LANJING' AND a.channel='email'
                     AND b.active=1 AND b.permission='owner'"""
            ).fetchall()
    except sqlite3.OperationalError:
        return None
    if len(rows) != 1:
        return None
    person = lookup_user(db_path, user_id=rows[0][0])
    if (person and person["username"] == "alexli"
            and person["role"] == "admin" and person["status"] == "active"):
        return person
    return None


def get_verified_user(method: str, target: str, body: bytes, headers,
                      db_path: str, *, secret: str | None = None,
                      now: int | None = None) -> dict:
    user_id = verify_headers(method, target, body, headers,
                             shared_secret() if secret is None else secret, now=now)
    user = lookup_user(db_path, user_id=user_id)
    if not user or user["status"] != "active":
        raise IdentityAssertionError("User not active")
    return user


def scoped_sales_login(db_path: str, person: dict) -> bool:
    """Only active sales with one exclusively owned company email get scoped CRM entry."""
    if not person or person.get("role")!="sales" or person.get("status")!="active":
        return False
    username=str(person.get("username") or "").lower()
    if (not username.endswith("@lanjingchemical.com") or
            username.count("@")!=1 or username.startswith("@")):
        return False
    try:
        import database_access as DB_ACCESS
        db=Path(db_path).expanduser().resolve()
        with closing(DB_ACCESS.open_readonly(db, timeout=8)) as conn:
            owners=conn.execute("""
                SELECT b.user_id FROM channel_accounts a
                JOIN user_channel_bindings b ON b.account_id=a.id
                WHERE a.company_id='LANJING' AND a.channel='email'
                  AND lower(a.address_normalized)=? AND b.permission='owner'
            """,(username,)).fetchall()
    except (sqlite3.Error,OSError):
        return False
    return len(owners)==1 and owners[0][0]==person["id"]


def target_from_request(request) -> str:
    target = request.url.path
    if request.url.query:
        target += "?" + request.url.query
    return target
