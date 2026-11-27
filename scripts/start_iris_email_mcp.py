"""Dedicated Iris mail bridge: Keychain password read only in this process.

No password is stored in launchd XML, CRM SQLite, stdout or shell command args.
"""
from __future__ import annotations
import os
import subprocess
import sys
from pathlib import Path

EMAIL="iris@lanjingchemical.com"
SERVICE="com.lanjing.crm.email.iris"
ATTESTATION_SERVICE="com.lanjing.crm.imap-attestation.4193"
ROOT=Path(__file__).resolve().parents[1]


def main():
    project=ROOT.parent/"luoke-email-mcp"
    if not (project/"http_bridge.py").is_file():
        raise SystemExit("Email MCP dependency missing")
    try:
        record=subprocess.run(["/usr/bin/security","find-generic-password",
            "-s",SERVICE,"-a",EMAIL,"-w"],capture_output=True,text=True,
            check=False,timeout=10)
    except (OSError,subprocess.SubprocessError):
        raise SystemExit("Iris mailbox Keychain credential unavailable")
    secret=record.stdout.rstrip("\r\n") if record.returncode==0 else ""
    if not secret:
        raise SystemExit("Iris mailbox Keychain credential not configured")
    # Keychain presence is not proof that the real mailbox can be accessed.
    # Authenticate IMAP + SMTP (NOOP only) without sending any email before
    # binding a bridge port or starting its scheduler.
    from setup_iris_email_mcp import verify
    checked=verify(EMAIL,secret)
    if not checked["ok"]:
        raise SystemExit("Iris mailbox IMAP/SMTP authentication failed; no bridge started")
    # Private signing key stays in Keychain, never in a launchd plist, env
    # value, argv or CRM SQLite. Absent key = compatible unsigned operation;
    # an active CRM account-level signature requirement will fail closed.
    sys.path.insert(0,str(ROOT/"server"))
    import multi_sales_imap_keychain_m710 as IMAP_KEYCHAIN
    try:
        signing_key_present=bool(IMAP_KEYCHAIN.read_seed(
            ATTESTATION_SERVICE,EMAIL))
    except (OSError,IMAP_KEYCHAIN.KeychainAccessError):
        signing_key_present=False
    queue=ROOT/"runtime/iris_email_outbox.db"
    queue.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    os.environ.update({"IRIS_MAIL_BRIDGE_LIVE":"1","MAIL_USER":EMAIL,
        "LANJING_IRIS_IMAP_ATTESTATION_ENABLED":
            "1" if signing_key_present else "0",
        "IRIS_PRIVATE_ENQUEUE_RELEASE_ENABLED":"1",
        "LANJING_MAILHUB_M670_SMTP_RELEASE_ENABLED":"1",
        "IRIS_PRIVATE_IMMEDIATE_RELEASE_ENABLED":"1",
        "MAIL_PASS":secret,"IMAP_HOST":"imap.hostinger.com","IMAP_PORT":"993",
        "SMTP_HOST":"smtp.hostinger.com","SMTP_PORT":"465",
        "IMAP_CONNECT_HOST":"imap.hostinger.com","IMAP_CONNECT_PORT":"993",
        "SMTP_CONNECT_HOST":"smtp.hostinger.com","SMTP_CONNECT_PORT":"465",
        "SMTP_FALLBACK_CONNECT_HOST":"","SMTP_FALLBACK_CONNECT_PORT":"0",
        "QUEUE_DB":str(queue),"DAILY_QUOTA":"150",
        "MAIL_ENV_FILE":str(ROOT/"runtime/iris_do_not_load_env")})
    del secret,record
    # This script runs under the existing Email MCP's own Python environment,
    # not the CRM API venv (which intentionally has no APScheduler dependency).
    sys.path.insert(0,str(ROOT/"server"))
    # The Email MCP venv deliberately contains APScheduler, while CRM's
    # approval/attachment proof modules import FastAPI's HTTPException.
    # Append the CRM package directory only in THIS 4193 interpreter,
    # without installing/upgrading anything in the shared email venv or
    # changing Alex 4192's process.  Verified by an import-only probe.
    crm_site=(ROOT/".venv"/"lib"/
              f"python{sys.version_info.major}.{sys.version_info.minor}"/
              "site-packages")
    if not (crm_site/"fastapi").is_dir():
        raise SystemExit("4193 cannot load CRM approval dependencies")
    if str(crm_site) not in sys.path:
        sys.path.append(str(crm_site))
    import uvicorn
    from iris_email_bridge import app
    uvicorn.run(app,host="127.0.0.1",port=4193,log_level="warning",
                access_log=False,timeout_graceful_shutdown=5)


if __name__=="__main__":main()
