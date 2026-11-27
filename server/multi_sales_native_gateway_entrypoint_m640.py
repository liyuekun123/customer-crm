"""Production 4181 unified-login factory: Alex/Iris share one 4180 CRM backend.

Signed employee identity is verified at 4180; the legacy Alex UI is preserved
and the Iris account is restricted to its own employee-scoped resources.
"""
from __future__ import annotations

import os
from pathlib import Path

import httpx
import auth_gateway as GATEWAY
import sales_auth_context as AUTH

DB=(Path(__file__).resolve().parent/"data/lanjing_crm.db").resolve()


def create_app():
    if os.environ.get("CRM_NATIVE_EMPLOYEE_ROUTING")!="1":
        raise RuntimeError("Native 4180 single-backend permission mode not enabled")
    if os.environ.get("CRM_NATIVE_MULTI_LOGIN_ENABLED")!="1":
        raise RuntimeError("Single 4181 multi-login switch not explicitly approved")
    if os.environ.get("CRM_MULTI_USER_AUTH")=="1":
        raise RuntimeError("Do not enable the old conflicting M2 application guard")
    if not DB.is_file():raise RuntimeError("Formal multi-employee registry missing")
    if os.environ.get("CRM_GATEWAY_UPSTREAM") not in (None,"","http://127.0.0.1:4180"):
        raise RuntimeError("One-backend gateway must exclusively target 4180")
    # Use the existing 4181 gateway signing/session key, which is also read
    # by the ASGI native gate within 4180. Password stores remain separate.
    secret=GATEWAY._keychain_secret("com.luoke.crm.gateway.session","session")
    if len(secret)<32:raise RuntimeError("Legacy gateway signing key unavailable")
    GATEWAY._keychain_password("alexli","com.luoke.crm.gateway",allow_explicit=False)
    GATEWAY._keychain_password("iris@lanjingchemical.com",
                               "com.lanjing.crm.pilot.login",allow_explicit=False)

    # Prove the REAL 4180 ASGI process is already routing Iris to the
    # employee-scoped handler before accepting a single Iris public login.
    # No writes, secrets or customer data are fetched by the preflight.
    iris=AUTH.lookup_user(str(DB),username="iris@lanjingchemical.com")
    if not iris or iris["status"]!="active" or iris["role"]!="sales":
        raise RuntimeError("Formal Iris employee not active")
    target="/api/session/me"
    signed=AUTH.make_headers("GET",target,b"",iris["id"],secret)
    try:
        with httpx.Client(timeout=4,trust_env=False,follow_redirects=False) as client:
            answer=client.get("http://127.0.0.1:4180"+target,headers=signed)
            if answer.status_code!=200:
                raise RuntimeError("4180 did not accept scoped Iris identity")
            result=answer.json()
    except (httpx.HTTPError,ValueError) as exc:
        raise RuntimeError("4180 native employee preflight unavailable") from exc
    if (result.get("user",{}).get("id")!=iris["id"] or
            result.get("multi_user_enabled") is not True or
            result.get("email_send") is not False or
            result.get("whatsapp_send") is not False):
        raise RuntimeError("4180 Iris route did not meet employee safety contract")

    def user_password(username):
        if username=="alexli":
            return GATEWAY._keychain_password("alexli","com.luoke.crm.gateway",
                                              allow_explicit=False)
        person=AUTH.lookup_user(str(DB),username=username)
        if not AUTH.scoped_sales_login(str(DB),person):
            return ""
        return GATEWAY._keychain_password(username,
                         "com.lanjing.crm.pilot.login",allow_explicit=False)

    return GATEWAY.create_app(
        username="alexli",
        password=GATEWAY._keychain_password("alexli","com.luoke.crm.gateway",
                                            allow_explicit=False),
        session_secret=secret,
        multi_user=True,
        users_db_path=str(DB),
        upstream_base_url="http://127.0.0.1:4180",
        user_password_resolver=user_password,
        email_login=False,
        legacy_alex_session_migrate=True,
    )
