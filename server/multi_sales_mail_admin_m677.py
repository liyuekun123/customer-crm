"""M6-78: account-bound mailbox credential storage and AUTH-only utilities.

Only a signed self-service owner route can invoke Keychain changes. No
customer writes, no browser-readable passwords, no legacy credential reuse,
no message jobs, and no enabling outbound delivery.
"""
from __future__ import annotations

import hmac
import os
import pty
import secrets
import sqlite3
import sqlite_connection_policy as SQLITE
from contextlib import closing
import stat
import subprocess
import sys
import termios
import time
from pathlib import Path

import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as RUNTIME
import multi_sales_mail_hub_readiness_m674 as READINESS
import multi_sales_mail_hub_queue_audit_m673 as QUEUE
import multi_sales_mail_hub_credential_m662 as FUTURE_CREDENTIAL

class MailboxAdminRefused(ValueError):
    pass

_tokens={}
_ttl=180

def issue_token(actor):
    # Bound to this process and admin identity. Never stored in formal CRM.
    now=time.monotonic()
    for k,v in tuple(_tokens.items()):
        if v[1]<now: _tokens.pop(k,None)
    token=secrets.token_urlsafe(36)
    _tokens[token]=(actor,now+_ttl)
    return token

def consume_token(actor,provided):
    if not isinstance(provided,str) or len(provided)>160:
        raise MailboxAdminRefused("Action authorization missing")
    # A token is consumed even when subsequent validation fails.
    state=_tokens.pop(provided,None)
    if not state or state[1]<time.monotonic() or not hmac.compare_digest(state[0],actor):
        raise MailboxAdminRefused("Action authorization expired")

def list_accounts(database:Path,root:Path):
    with closing(SQLITE.read_only(Path(database).resolve(),timeout=5)) as db:
        db.execute("PRAGMA query_only=ON")
        rows=db.execute("""SELECT a.id, a.address_normalized, u.id, u.display_name
            FROM channel_accounts a
            JOIN user_channel_bindings b ON b.account_id=a.id AND b.active=1
            JOIN crm_users u ON u.id=b.user_id AND u.status='active'
            WHERE a.company_id='LANJING' AND a.channel='email'
            AND b.permission='owner' ORDER BY u.id,a.address_normalized""").fetchall()
    result=[]
    for account,email,owner,name in rows:
        if email==HUB.LEGACY_ALEX:
            result.append({"account_id":account,"email":email,"employee":name,
                           "owner_user_id":owner,"credential":"legacy_independent",
                           "connection":"managed_by_existing_4192",
                           "can_manage":False,"can_send_via_new_worker":False})
            continue
        try:
            info=HUB.inspect_readonly(database,owner,account)
            spec=RUNTIME.spec_for(info,root)
            state=QUEUE.inspect(spec)
            valid=(info["current_transport_is_4193"] is True
                   and info["outbound_enabled"] is False
                   and state["state"]=="disabled_empty")
        except (HUB.MailHubRegistryError,RUNTIME.RuntimeIsolationError,
                QUEUE.QueueAuditError,sqlite3.Error,ValueError):
            valid=False
        result.append({"account_id":account,"email":email,"employee":name,
                       "owner_user_id":owner,"credential":"not_checked",
                       "connection":"not_authenticated",
                       "can_manage":bool(valid),
                       "can_send_via_new_worker":False})
    return result

def require_spec(database:Path,root:Path,account_id:str):
    if not isinstance(account_id,str) or len(account_id)>128:
        raise MailboxAdminRefused("Invalid mailbox selector")
    matches=[x for x in list_accounts(database,root)
             if x["account_id"]==account_id and x["can_manage"]]
    if len(matches)!=1:
        raise MailboxAdminRefused("Mailbox not eligible for private connection")
    entry=matches[0]
    try:
        info=READINESS.inspect_readonly(
            database,root,entry["owner_user_id"],account_id)
        spec=RUNTIME.spec_for(
            HUB.inspect_readonly(database,entry["owner_user_id"],account_id),root)
        ref=READINESS.descriptor(spec)
    except (READINESS.ReadinessError,HUB.MailHubRegistryError,
            RUNTIME.RuntimeIsolationError):
        raise MailboxAdminRefused("Mailbox safety check unavailable") from None
    if info["can_send"] is not False or ref.sender!=entry["email"]:
        raise MailboxAdminRefused("Mailbox identity changed")
    return spec

def metadata_status(spec,*,reader=None):
    check=reader or READINESS.MetadataOnlyReader()
    previous=os.environ.get(READINESS.METADATA_GATE)
    os.environ[READINESS.METADATA_GATE]="1"
    try: return "present" if check.exists(spec,confirmed=True) else "missing"
    except READINESS.ReadinessError:
        return "unavailable"
    finally:
        if previous is None: os.environ.pop(READINESS.METADATA_GATE,None)
        else: os.environ[READINESS.METADATA_GATE]=previous

def store_keychain_password(spec,password,*,rotate=False,runner=None):
    """Only a short-lived child receives secret through a no-echo PTY.

    The password is NEVER a command-line argument, subprocess environment,
    log, exception, stdout or database value. security(1) -w without a value
    must be last. Tests inject runner and never contact Keychain.
    """
    try:FUTURE_CREDENTIAL.validate_spec(spec)
    except FUTURE_CREDENTIAL.CredentialAuthError:
        raise MailboxAdminRefused("Invalid future mailbox credential identity") from None
    if (sys.platform!="darwin" or not isinstance(password,str)
        or not 1<=len(password)<=1024 or "\x00" in password
        or any(x in password for x in ("\r","\n"))
        or not password.strip()):
        raise MailboxAdminRefused("Invalid or unsupported mailbox credential")
    args=["/usr/bin/security","add-generic-password",
          "-a",spec.sender,"-s",spec.keychain_service,
          "-l","Lanjing employee email - "+spec.sender,
          "-T",""]
    if rotate: args.append("-U")
    args.append("-w")
    if runner is not None:
        ok=runner(args,password)
    else:
        master,slave=pty.openpty()
        proc=None
        try:
            settings=termios.tcgetattr(slave)
            settings[3] &= ~(termios.ECHO | termios.ECHONL)
            termios.tcsetattr(slave,termios.TCSANOW,settings)
            safe_env={k:os.environ[k] for k in
                      ("HOME","USER","LOGNAME","TMPDIR","LANG")
                      if k in os.environ}
            safe_env["PATH"]="/usr/bin:/bin"
            proc=subprocess.Popen(args,stdin=slave,stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL,close_fds=True,
                                  env=safe_env)
            # TTY input is buffered until the native Keychain prompt reads
            # it. Never inspect child output or interpolate the password.
            os.write(master,password.encode("utf-8")+b"\n")
            try:ok=(proc.wait(timeout=12)==0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
                ok=False
        except (OSError,subprocess.SubprocessError):
            ok=False
        finally:
            os.close(master)
            os.close(slave)
    if not ok:
        raise MailboxAdminRefused("Secure credential storage did not complete")
    return True

def disable_keychain_credential(spec,*,runner=None):
    """Disconnect only this employee's Keychain item. No CRM/account mutation."""
    READINESS.descriptor(spec)
    if sys.platform!="darwin":
        raise MailboxAdminRefused("macOS Keychain required")
    cmd=["/usr/bin/security","delete-generic-password",
         "-s",spec.keychain_service,"-a",spec.sender]
    try:
        if runner is not None:
            result=runner(cmd)
        else:
            result=subprocess.run(cmd,capture_output=True,timeout=10,
                                  check=False)
    except (OSError,subprocess.SubprocessError):
        raise MailboxAdminRefused("Dedicated mailbox disconnect failed") from None
    if result.returncode!=0:
        # Nothing here can revoke or modify a different employee's item.
        raise MailboxAdminRefused("Dedicated mailbox disconnect failed")
    return True

def auth_only_check(spec,*,runner=None):
    """Separate short-lived process. Only sanitized boolean results cross."""
    READINESS.descriptor(spec)
    worker=Path(__file__).resolve().parents[1]/"scripts/m677_credential_auth_only_worker.py"
    env={k:v for k,v in os.environ.items()
         if k not in {"MAIL_PASS","MAIL_USER","QUEUE_DB",
                      "CRM_GATEWAY_SESSION_SECRET","SMTP_PASSWORD",
                      "IMAP_PASSWORD","CRM_GATEWAY_PASSWORD"}}
    args=[sys.executable,str(worker),spec.account_id]
    invoke=runner or subprocess.run
    try:
        response=invoke(args,cwd=str(worker.parent.parent),env=env,
                        capture_output=True,timeout=48,check=False)
        if len(response.stdout)>2000:raise ValueError()
        import json
        result=json.loads(response.stdout)
        if not isinstance(result,dict):
            raise ValueError()
        passed=(response.returncode==0
                and result.get("ok") is True
                and result.get("imap_authenticated") is True
                and result.get("smtp_authenticated") is True
                and result.get("outbound_enabled") is False)
    except (ValueError,TypeError,OSError,subprocess.SubprocessError):
        passed=False
    # No child stdout/stderr, transcript, or secret is ever forwarded.
    return {"ok":passed,"imap_authenticated":passed,
            "smtp_authenticated":passed,"outbound_enabled":False,
            "can_send":False}
