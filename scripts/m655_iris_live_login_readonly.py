#!/usr/bin/env python3
"""M6-55 safe loopback 4181/4180 Iris login/read-only commissioning check.

Uses the already configured Mac Keychain login secret only in memory.
Never emits secret, cookie, signature text, customer record or mail content.
No persistent session; GET and one normal sign-in only, no CRM writes/SMTP.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import closing
from http.cookies import SimpleCookie
from pathlib import Path

import httpx

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))
import auth_gateway as GATEWAY

IRIS="iris@lanjingchemical.com"
BASE="http://127.0.0.1:4181"


def audit():
    report={"mode":"read_only_login_audit","crm_business_mutations":0,
            "smtp_actions":0,"session_token_logged":False}
    path=ROOT/"server/data/lanjing_crm.db"
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",
                                 uri=True,timeout=6)) as db:
        db.execute("PRAGMA query_only=ON")
        personal=db.execute("""SELECT c.id FROM channel_accounts c
            JOIN user_channel_bindings b ON b.account_id=c.id
            JOIN crm_users u ON u.id=b.user_id
            WHERE u.username=? AND c.address_normalized=?
              AND b.permission='owner' AND b.active=1""",(IRIS,IRIS)).fetchall()
        if len(personal)!=1:
            report["result"]="iris_owner_binding_missing_or_ambiguous"
            return report
        iris_id=personal[0][0]
        other=db.execute("""SELECT id FROM channel_accounts
            WHERE address_normalized='alex@lanjingchemical.com'""").fetchone()
        alex_id=other[0] if other else None
    try:
        password=GATEWAY._keychain_password(IRIS,"com.lanjing.crm.pilot.login",
                                             allow_explicit=False)
    except (OSError,RuntimeError,ValueError):
        report["result"]="iris_keychain_credential_unavailable"
        return report
    if not password:
        report["result"]="iris_keychain_credential_missing"
        return report
    with httpx.Client(base_url=BASE,timeout=7,follow_redirects=False,
                      trust_env=False) as client:
        anon=client.get(f"/api/email-accounts/{iris_id}/commissioning-dossier")
        report["anonymous_dossier_http"]=anon.status_code
        login=client.post("/_auth/login",data={
            "username":IRIS,"password":password,"next":"/"})
        report["login_http"]=login.status_code
        if login.status_code!=303:
            report["result"]="real_4181_login_did_not_succeed"
            return report
        # The loopback transport is HTTP while the real browser gateway is
        # HTTPS. Browser session cookie is Secure; send it only to this fixed
        # local loopback address, never log it and never save it to disk.
        cookie=SimpleCookie()
        cookie.load(login.headers.get("set-cookie",""))
        name=GATEWAY.DEFAULT_SESSION_COOKIE
        if name not in cookie:
            report["result"]="session_cookie_missing"
            return report
        auth={"cookie":name+"="+cookie[name].value}
        status=client.get("/api/session/me",headers=auth)
        report["session_http"]=status.status_code
        if status.status_code!=200:
            report["result"]="signed_session_not_forwarded_to_4180"
            return report
        profile=status.json()
        report["iris_session_identity_correct"]=(
            profile.get("user",{}).get("username")==IRIS
            and profile.get("multi_user_enabled") is True)
        report["session_can_send"]=profile.get("email_send")
        homepage=client.get("/",headers=auth)
        report["original_home_http"]=homepage.status_code
        report["frontend_cache_version_current"]=(
            homepage.status_code==200 and "/app.js?v=230" in homepage.text)
        asset=client.get("/app.js?v=230",headers=auth)
        report["original_js_http"]=asset.status_code
        report["frontend_uses_private_dossier"]=(
            asset.status_code==200
            and "/commissioning-dossier" in asset.text)
        report["frontend_uses_trial_readonly"]=(
            asset.status_code==200
            and "/personal-trial-readiness" in asset.text)
        mine=client.get("/api/email-accounts/mine",headers=auth)
        report["own_mailboxes_http"]=mine.status_code
        if mine.status_code==200:
            addresses=[x.get("id") for x in mine.json().get("accounts",[])]
            report["only_iris_account_bound"]=(addresses==[iris_id])
        dossier=client.get(
            f"/api/email-accounts/{iris_id}/commissioning-dossier",headers=auth)
        report["dossier_http"]=dossier.status_code
        if dossier.status_code==200:
            data=dossier.json()
            report["dossier_read_only"]=data.get("read_only")
            report["dossier_can_send"]=data.get("can_send")
            report["signature_configured"]=data.get("signature_configured")
            report["release_flags_enabled_count"]=sum(
                bool(v) for v in data.get("release_switches",{}).values())
            report["blocker_codes"]=[str(x.get("code",""))
                for x in data.get("blockers",[])]
        if alex_id:
            forbidden=client.get(
                f"/api/email-accounts/{alex_id}/signature",headers=auth)
            report["foreign_alex_signature_http"]=forbidden.status_code
        # Synthetic nonexistent ID proves real 4181 -> 4180 Iris signed
        # employee routing without reading any existing business mail.
        trial=client.get(
            "/api/email-outbox/EML-M656-INVALID-NO-REAL-ROW/personal-trial-readiness",
            params={"expected_content_hash":"0"*64},headers=auth)
        report["nonexistent_trial_mail_http"]=trial.status_code
        report["result"]=("pass" if (
            report["iris_session_identity_correct"]
            and report["frontend_cache_version_current"]
            and report["frontend_uses_private_dossier"]
            and report["frontend_uses_trial_readonly"]
            and report["nonexistent_trial_mail_http"]==404
            and report.get("session_can_send") is False
            and report.get("only_iris_account_bound") is True
            and report.get("dossier_read_only") is True
            and report.get("dossier_can_send") is False
            and (not alex_id or report.get("foreign_alex_signature_http")==403)
            and report.get("anonymous_dossier_http") in (302,303,401)
        ) else "needs_review")
        return report


if __name__=="__main__":
    try:result=audit()
    except (httpx.HTTPError,sqlite3.Error,ValueError) as exc:
        result={"result":"audit_unavailable","reason":type(exc).__name__,
                "crm_business_mutations":0,"smtp_actions":0}
    print(json.dumps(result,ensure_ascii=False,sort_keys=True))
