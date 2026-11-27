"""Independent, loopback-only M6-39 unified-login canary on port 4294.

All credentials are resolved from existing macOS Keychain items. Neither the
old 4181 login nor Alex/Iris business backends are modified or restarted.
"""
from __future__ import annotations

import hashlib
import hmac
import os
from pathlib import Path

import auth_gateway as AUTH_GATEWAY
import multi_sales_formal_readonly_gateway as IRIS_GATEWAY
from multi_sales_unified_gateway_m639 import create_app as unified


DB=Path(__file__).resolve().parent/"data"/"lanjing_crm.db"
IRIS_LOGIN="iris@lanjingchemical.com"
COOKIE="lanjing_unified_m639_session_v1"


def create_app():
    if os.environ.get("CRM_GATEWAY_PASSWORD") or os.environ.get("CRM_GATEWAY_SESSION_SECRET"):
        raise RuntimeError("Shared or plaintext gateway credentials are forbidden")
    if not DB.is_file():raise RuntimeError("Formal customer registry unavailable")
    base=AUTH_GATEWAY._keychain_secret("com.lanjing.crm.pilot.session","session")
    if len(base)<32:raise RuntimeError("Independent credential store insufficient")
    session=hmac.new(base.encode(),b"lanjing.m639.unified_login.session.v1",
                     hashlib.sha256).hexdigest()
    iris_signing=IRIS_GATEWAY.signing_key()
    if session==iris_signing:
        raise RuntimeError("A gateway session MUST NOT sign backend requests")
    # Fail startup unless both existing Keychain identities can be read.
    AUTH_GATEWAY._keychain_password("alexli","com.luoke.crm.gateway",allow_explicit=False)
    AUTH_GATEWAY._keychain_password(IRIS_LOGIN,"com.lanjing.crm.pilot.login",allow_explicit=False)

    def password_for(username:str):
        if username=="alexli":
            return AUTH_GATEWAY._keychain_password("alexli","com.luoke.crm.gateway",allow_explicit=False)
        if username==IRIS_LOGIN:
            return AUTH_GATEWAY._keychain_password(IRIS_LOGIN,"com.lanjing.crm.pilot.login",allow_explicit=False)
        return ""

    return unified(users_db_path=str(DB),session_secret=session,
                   iris_signing_secret=iris_signing,password_resolver=password_for,
                   cookie_name=COOKIE)
