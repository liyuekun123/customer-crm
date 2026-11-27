"""M6-06 employee onboarding and independent mailbox shadow validation.

Staging creates suspended users and DISABLED mailboxes, no passwords or tokens.
Shadow check touches only a pinned localhost /health endpoint. It never sends,
receives, schedules, updates CRM customers or silently activates employees.
All mutations require a verified active CRM admin, with audit references.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import uuid
import httpx

import multi_sales_identity as SALES
import multi_sales_mailbox as MAIL


class OnboardingError(ValueError):
    pass


def _admin(conn:sqlite3.Connection, actor_user_id:str) -> None:
    row=conn.execute("SELECT role,status FROM crm_users WHERE id=?",(actor_user_id,)).fetchone()
    if not row or row[0]!="admin" or row[1]!="active":
        raise OnboardingError("Only a verified active CRM administrator can manage employee onboarding")


def _audit(conn,actor,uid,account,event,details=None):
    conn.execute(
        """INSERT INTO crm_sales_onboarding_audit(
           id,actor_user_id,subject_user_id,mailbox_account_id,event_type,details_json)
           VALUES(?,?,?,?,?,?)""",
        (uuid.uuid4().hex,actor,uid,account,event,
         json.dumps(details or {},ensure_ascii=False,sort_keys=True)),
    )


def stage(conn:sqlite3.Connection, *, actor_user_id:str,
          username:str, display_name:str, email:str) -> dict:
    _admin(conn,actor_user_id)
    username=str(username or "").strip().lower()
    display_name=str(display_name or "").strip()
    email=str(email or "").strip().lower()
    # CRM users may sign in with their verified business email address.
    short_name = bool(re.fullmatch(r"[a-z][a-z0-9_.-]{2,39}",username))
    full_email = username == email and "@" in username and len(username) <= 254
    if not (short_name or full_email):
        raise OnboardingError("Employee login must be a sales username or their mailbox email")
    if username in {"alexli","admin","root","system"}:
        raise OnboardingError("Reserved CRM login identity")
    if not 2<=len(display_name)<=100 or any(ord(c)<32 for c in display_name):
        raise OnboardingError("Display name is missing or invalid")
    if (not re.fullmatch(r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9.-]+\.[a-z]{2,}",email)
            or len(email)>254):
        raise OnboardingError("Valid independent employee mailbox required")
    if conn.execute("SELECT 1 FROM crm_users WHERE username=?",(username,)).fetchone():
        raise OnboardingError("CRM login already exists")
    if conn.execute(
            """SELECT 1 FROM channel_accounts WHERE company_id='LANJING'
               AND channel='email' AND address_normalized=?""",(email,)).fetchone():
        raise OnboardingError("Mailbox already registered; never share employee sender identity")
    uid="usr_"+uuid.uuid4().hex[:20]
    aid="mail_"+uuid.uuid4().hex[:20]
    conn.execute(
        """INSERT INTO crm_users(id,username,display_name,role,status,credential_ref)
           VALUES(?,?,?,'sales','suspended',NULL)""",(uid,username,display_name),
    )
    conn.execute(
        """INSERT INTO channel_accounts(
           id,company_id,channel,address_normalized,verification_status,enabled,
           health_status)
           VALUES(?,'LANJING','email',?,'unverified',0,'unknown')""",(aid,email),
    )
    conn.execute(
        """INSERT INTO user_channel_bindings(user_id,account_id,permission,is_default,active)
           VALUES(?,?,'owner',1,0)""",(uid,aid),
    )
    conn.execute(
        """INSERT INTO crm_user_preferences(user_id,default_email_account_id)
           VALUES(?,?)""",(uid,aid),
    )
    conn.execute(
        """INSERT INTO mailbox_transport_profiles(
           mailbox_account_id,status,provider_type,version)
           VALUES(?,'unconfigured','email_mcp',1)""",(aid,),
    )
    _audit(conn,actor_user_id,uid,aid,"staged",{"username":username,"mailbox":email})
    return {"user_id":uid,"username":username,"display_name":display_name,
            "mailbox_account_id":aid,"mailbox":email,"user_status":"suspended",
            "email_enabled":False,"can_login":False,"can_send":False}


def preflight(conn:sqlite3.Connection, *,actor_user_id:str,
              credential_checker=None) -> dict:
    _admin(conn,actor_user_id)
    rows=conn.execute(
        """SELECT u.id AS user_id,u.username,u.display_name,u.status,u.session_version,
                  c.id AS mailbox_account_id,c.address_normalized,c.verification_status,c.health_status,c.enabled,
                  b.active,b.permission,b.is_default,
                  COALESCE(p.status,'unconfigured') transport_status,
                  COALESCE(p.transport_key,'') transport_endpoint,
                  COALESCE(s.version,0) signature_version
           FROM crm_users u
           LEFT JOIN user_channel_bindings b ON b.user_id=u.id
           LEFT JOIN channel_accounts c ON c.id=b.account_id AND c.channel='email'
           LEFT JOIN mailbox_transport_profiles p ON p.mailbox_account_id=c.id
           LEFT JOIN email_account_signatures s ON s.account_id=c.id
           WHERE u.id<>? ORDER BY u.username,c.address_normalized""",
        (SALES.ALEX_ID,),
    ).fetchall()
    accounts=[]
    for r in rows:
        d=dict(r)
        failures=[]
        if d["status"]!="active":failures.append("user_not_active")
        if not d["active"] or d["permission"]!="owner":failures.append("mailbox_owner_not_enabled")
        if not d["mailbox_account_id"]:failures.append("mailbox_missing")
        if d["verification_status"]!="verified":failures.append("mailbox_identity_not_verified")
        if d["transport_status"]!="ready":failures.append("mailbox_bridge_not_ready")
        if not d["enabled"]:failures.append("outbound_disabled")
        if not d["signature_version"]:failures.append("personal_signature_missing")
        # Mailbox connection is not proof of an independent login secret.
        # Never treat an Alex credential as evidence for a second person.
        if credential_checker is None:
            failures.append("independent_login_credential_not_checked")
        elif not credential_checker(d["username"]):
            failures.append("independent_login_credential_missing")
        # Login staging readiness is different from outbound readiness.
        # A CRM-only employee does not need an IMAP/SMTP bridge or signature.
        login_blockers=[]
        if d["status"] not in ("active","suspended"):
            login_blockers.append("employee_status_invalid")
        if not d["mailbox_account_id"]:
            login_blockers.append("mailbox_identity_record_missing")
        if credential_checker is None:
            login_blockers.append("credential_record_not_checked")
        elif "independent_login_credential_missing" in failures:
            login_blockers.append("credential_record_missing")
        accounts.append({
            "login_record_ready_for_admin_review":not login_blockers,
            "login_review_blockers":login_blockers,
            "mailbox_setup_not_required_for_crm_only":True,
            "user_id":d["user_id"],"username":d["username"],"display_name":d["display_name"],
            "status":d["status"],"mailbox_account_id":d["mailbox_account_id"],
            "mailbox":d["address_normalized"],
            "ready_for_outbound":not failures,"blockers":failures,
        })
    return {"ok":True,"multi_user_enabled":os.environ.get("CRM_MULTI_USER_AUTH")=="1","eligible_staff_count":sum(
        not a["blockers"] for a in accounts),"accounts":accounts,
        "production_activation_not_authorized":True}


def shadow_health(conn:sqlite3.Connection, *,actor_user_id:str,
                  account_id:str,port:int,transport=None,
                  allowed_ports:set[int]|None=None) -> dict:
    """GET bridge /health only; compare actual sender with CRM registry.

    No secret lookup, no IMAP, no SMTP, no mutation, no persistent VERIFIED flag.
    """
    _admin(conn,actor_user_id)
    row=conn.execute(
        """SELECT c.id,c.address_normalized,c.company_id,c.channel,c.enabled,
                  b.user_id,u.status FROM channel_accounts c
           JOIN user_channel_bindings b ON b.account_id=c.id AND b.permission='owner'
           JOIN crm_users u ON u.id=b.user_id WHERE c.id=?""",
        (account_id,),
    ).fetchone()
    if not row or row[2]!="LANJING" or row[3]!="email":
        raise OnboardingError("Lanjing email account not found")
    if row[4]:
        raise OnboardingError("Shadow validation requires disabled mailbox")
    allowed=MAIL.allowed_ports_from_env() if allowed_ports is None else allowed_ports
    endpoint=MAIL._endpoint("http://127.0.0.1:"+str(port),allowed)
    try:
        with httpx.Client(transport=transport,trust_env=False,timeout=8) as client:
            response=client.get(endpoint+"/health")
            response.raise_for_status()
            health=response.json()
    except (httpx.HTTPError,ValueError) as exc:
        return {"ok":False,"account_id":account_id,
                "identity_verified":False,"reason":"bridge_unavailable"}
    valid=(health.get("ok") is True
            and health.get("company_id")=="LANJING"
            and str(health.get("mailbox_id") or "").lower()==row[1]
            and health.get("read_only") is False)
    return {"ok":True,"account_id":account_id,"mailbox":row[1],
            "bridge_responding":True,"identity_verified":valid,
            "read_only":health.get("read_only") is True,
            "reason":"identity_matches" if valid else "bridge_identity_mismatch_or_read_only",
            "changes_committed":False,"outbound_enabled":False}


def _staged_mailbox(conn:sqlite3.Connection, user_id:str, account_id:str):
    row=conn.execute(
        """SELECT u.id,u.username,u.role,u.status,u.session_version,
                  c.id,c.address_normalized,c.enabled,c.verification_status,
                  b.permission,b.active,p.transport_key,p.status
           FROM crm_users u
           JOIN user_channel_bindings b ON b.user_id=u.id
           JOIN channel_accounts c ON c.id=b.account_id
           LEFT JOIN mailbox_transport_profiles p ON p.mailbox_account_id=c.id
           WHERE u.id=? AND c.id=? AND c.company_id='LANJING' AND c.channel='email'""",
        (user_id,account_id),
    ).fetchone()
    if not row or row[2]!='sales' or row[9]!='owner':
        raise OnboardingError("Employee must own this Lanjing email account")
    others=conn.execute(
        """SELECT count(*) FROM user_channel_bindings
           WHERE account_id=? AND user_id<>? AND permission='owner' AND active=1""",
        (account_id,user_id),
    ).fetchone()[0]
    if others:
        raise OnboardingError("Mailbox has another active owner")
    return dict(zip(("user_id","username","role","status","session_version",
                     "account_id","mailbox","mail_enabled","verification_status",
                     "permission","binding_active","endpoint","transport_status"),tuple(row)))


def activate_crm_only(conn:sqlite3.Connection, *,actor_user_id:str,user_id:str,
                      account_id:str,confirmation:str,credential_checker=None) -> dict:
    """Authorize CRM login without touching email or WhatsApp channel state.

    Caller owns the transaction. A dedicated Keychain password must already
    exist. The disconnected mailbox is a negative safety assertion, not a
    requirement to provision an email MCP.
    """
    _admin(conn,actor_user_id)
    row=_staged_mailbox(conn,user_id,account_id)
    if (row["status"]!="suspended" or row["mail_enabled"]
            or row["binding_active"] or row["verification_status"]!="unverified"
            or row["transport_status"]!="unconfigured" or row["endpoint"]):
        raise OnboardingError("CRM-only activation requires suspended employee and untouched disabled mailbox")
    if row["username"]!=row["mailbox"]:
        raise OnboardingError("CRM-only activation requires an exact independent email login")
    if confirmation != "ACTIVATE CRM ONLY "+row["username"]:
        raise OnboardingError("Explicit CRM-only administrator approval missing")
    if not credential_checker or not credential_checker(row["username"]):
        raise OnboardingError("Independent employee CRM Keychain credential missing")
    if conn.execute(
        """SELECT 1 FROM user_channel_bindings b
           JOIN channel_accounts c ON c.id=b.account_id
           WHERE b.user_id=? AND (b.active=1 OR c.enabled=1) LIMIT 1""",
        (user_id,),
    ).fetchone():
        raise OnboardingError("Employee already has an active communication channel")
    changed=conn.execute(
        """UPDATE crm_users SET status='active',session_version=session_version+1
           WHERE id=? AND status='suspended' AND role='sales'""",(user_id,),
    ).rowcount
    if changed!=1:
        raise OnboardingError("Employee activation was not unique")
    _audit(conn,actor_user_id,user_id,account_id,"crm_only_login_activated",
           {"mailbox":row["mailbox"],"email_enabled":False,
            "whatsapp_enabled":False,"business_write_enabled":False})
    return {"ok":True,"user_id":user_id,"account_id":account_id,
            "login_enabled":True,"email_enabled":False,
            "whatsapp_enabled":False,"business_write_enabled":False,
            "identity_registry":"formal_crm"}


def activate_login(conn:sqlite3.Connection, *,actor_user_id:str,user_id:str,
                   account_id:str,local_port:int,confirmation:str,
                   credential_checker=None,transport=None,
                   allowed_ports:set[int]|None=None) -> dict:
    """Verify employee-owned bridge+password and enable LOGIN ONLY.

    Never enables SMTP/IMAP worker/email sending; administrator must later
    separately authorize outbound. No password bytes or SMTP credentials are
    copied into the DB. Caller commits the complete transaction.
    """
    _admin(conn,actor_user_id)
    row=_staged_mailbox(conn,user_id,account_id)
    if row["status"]!="suspended" or row["mail_enabled"] or row["binding_active"]:
        raise OnboardingError("Only a staged, suspended, disabled mailbox can be activated")
    if confirmation != "ACTIVATE LOGIN "+row["username"]:
        raise OnboardingError("Explicit login-only approval missing")
    if not credential_checker or not credential_checker(row["username"]):
        raise OnboardingError("Independent login Keychain record not confirmed")
    checked=shadow_health(conn,actor_user_id=actor_user_id,
                          account_id=account_id,port=local_port,
                          transport=transport,allowed_ports=allowed_ports)
    if not checked.get("identity_verified"):
        raise OnboardingError("Real MCP identity mismatch; login activation blocked")
    allowed=MAIL.allowed_ports_from_env() if allowed_ports is None else allowed_ports
    endpoint=MAIL._endpoint("http://127.0.0.1:"+str(local_port),allowed)
    # Another registered mailbox must never share this bridge endpoint.
    conflict=conn.execute(
        """SELECT 1 FROM mailbox_transport_profiles
           WHERE transport_key=? AND mailbox_account_id<>? LIMIT 1""",
        (endpoint,account_id),
    ).fetchone()
    if conflict:
        raise OnboardingError("Email MCP endpoint already assigned to another employee")
    from db import now_str
    now=now_str()
    conn.execute(
        """UPDATE channel_accounts
           SET verification_status='verified',health_status='healthy',
               verified_at=?,enabled=0 WHERE id=?""",(now,account_id),
    )
    conn.execute(
        """UPDATE mailbox_transport_profiles
           SET status='ready',transport_key=?,version=version+1
           WHERE mailbox_account_id=?""",(endpoint,account_id),
    )
    conn.execute(
        """UPDATE user_channel_bindings SET active=1
           WHERE user_id=? AND account_id=?""",(user_id,account_id),
    )
    conn.execute(
        """UPDATE crm_users SET status='active',session_version=session_version+1
           WHERE id=?""",(user_id,),
    )
    _audit(conn,actor_user_id,user_id,account_id,"login_activated_email_disabled",
           {"mailbox":row["mailbox"],"bridge_port":local_port})
    return {"ok":True,"user_id":user_id,"account_id":account_id,
            "login_enabled":True,"email_enabled":False,
            "requires_individual_signature":True}


def suspend_employee(conn:sqlite3.Connection, *,actor_user_id:str,
                     user_id:str,confirmation:str) -> dict:
    """Emergency fail-closed lockout: no login or new dispatch, no outbox edits.

    Existing externally scheduled jobs may still fire at their original MCP.
    Count them for explicit administrator followup, never silently mark
    cancelled or delivered.
    """
    _admin(conn,actor_user_id)
    if user_id==SALES.ALEX_ID or not user_id:
        raise OnboardingError("Alex company owner cannot be suspended by employee action")
    row=conn.execute(
        "SELECT id,username,role,status FROM crm_users WHERE id=?",(user_id,),
    ).fetchone()
    if not row or row[2]!="sales":
        raise OnboardingError("Employee not found")
    if confirmation != "SUSPEND "+row[1]:
        raise OnboardingError("Explicit suspend approval missing")
    if row[3]=="suspended":
        raise OnboardingError("Employee already suspended")
    accounts=[r[0] for r in conn.execute(
        """SELECT c.id FROM channel_accounts c
           JOIN user_channel_bindings b ON b.account_id=c.id
           WHERE b.user_id=? AND c.company_id='LANJING'""",(user_id,),
    )]
    pending=conn.execute(
        """SELECT status,count(*) FROM email_outbox
           WHERE sales_owner_user_id=? AND status IN
               ('scheduled','sending','delivery_unconfirmed')
           GROUP BY status""",(user_id,),
    ).fetchall()
    import multi_sales_suspended_jobs as SUSPENDED_JOBS
    review_summary=SUSPENDED_JOBS.capture(conn,user_id)
    conn.execute(
        """UPDATE crm_users SET status='suspended',session_version=session_version+1
           WHERE id=?""",(user_id,),
    )
    conn.execute("UPDATE user_channel_bindings SET active=0 WHERE user_id=?",(user_id,))
    for aid in accounts:
        conn.execute(
            """UPDATE channel_accounts SET enabled=0,health_status='paused'
               WHERE id=?""",(aid,),
        )
        conn.execute(
            """UPDATE email_account_sync_leases
               SET lease_token=NULL,worker_id=NULL,lease_expires_at=0
               WHERE account_id=?""",(aid,),
        )
    status_counts=dict(pending)
    _audit(conn,actor_user_id,user_id,None,"suspended",
           {"original_external_jobs_not_cancelled":status_counts,
            "account_count":len(accounts),"suspended_job_reviews":review_summary})
    return {"ok":True,"user_id":user_id,"login_enabled":False,
            "new_email_sending_blocked":True,
            "original_external_jobs_unchanged":status_counts,
            "external_schedules_require_manual_review":bool(status_counts.get("scheduled")),
            "pending_original_job_review":review_summary}


def enable_outbound(conn:sqlite3.Connection, *,actor_user_id:str,user_id:str,
                    account_id:str,confirmation:str,credential_checker=None,
                    transport=None,allowed_ports:set[int]|None=None) -> dict:
    """Strict opt-in for ONE mailbox, never activated by login alone."""
    _admin(conn,actor_user_id)
    if os.environ.get("CRM_MULTI_EMAIL_OUTBOUND_APPROVED")!="1":
        raise OnboardingError("Independent outgoing mail activation gate is disabled")
    row=_staged_mailbox(conn,user_id,account_id)
    if row["status"]!="active" or not row["binding_active"]:
        raise OnboardingError("Employee login not active")
    if row["mail_enabled"]:
        raise OnboardingError("Mailbox already enabled")
    if row["verification_status"]!="verified" or row["transport_status"]!="ready":
        raise OnboardingError("Mailbox ownership and bridge not verified")
    if confirmation != "ENABLE EMAIL "+row["mailbox"]:
        raise OnboardingError("Explicit mailbox approval missing")
    if not credential_checker or not credential_checker(row["username"]):
        raise OnboardingError("Independent employee Keychain login missing")
    if not conn.execute(
        """SELECT 1 FROM email_account_signatures WHERE account_id=?
           AND trim(signature_text)<>''""",(account_id,),
    ).fetchone():
        raise OnboardingError("Employee must configure their own email signature first")
    endpoint=MAIL._endpoint(row["endpoint"],MAIL.allowed_ports_from_env()
                           if allowed_ports is None else allowed_ports)
    port=int(endpoint.rsplit(":",1)[-1])
    tested=shadow_health(conn,actor_user_id=actor_user_id,
                         account_id=account_id,port=port,transport=transport,
                         allowed_ports=allowed_ports)
    if not tested.get("identity_verified"):
        raise OnboardingError("Mailbox identity changed since staged activation")
    conn.execute(
        "UPDATE channel_accounts SET enabled=1,health_status='healthy' WHERE id=?",
        (account_id,),
    )
    _audit(conn,actor_user_id,user_id,account_id,"outbound_activated",
           {"mailbox":row["mailbox"],"health_verified":True})
    return {"ok":True,"user_id":user_id,"account_id":account_id,
            "email_enabled":True,"needs_human_mail_approval":True}


def keychain_password_present(username:str,*,service:str="com.luoke.crm.gateway") -> bool:
    """Keychain credentials are never returned or stored in the CRM database."""
    import subprocess
    try:
        res=subprocess.run(
            ["/usr/bin/security","find-generic-password","-s",service,
             "-a",username],
            capture_output=True,text=False,timeout=8,check=False,
        )
        # Probe metadata only; do not request password bytes with -w.
        return res.returncode == 0
    except (OSError,subprocess.SubprocessError):
        return False
