#!/usr/bin/env python3
"""M735 HUMAN-ONLY future Alex/Iris private Keychain credential enrollment.

PLAN (no Keychain access):
    .venv/bin/python scripts/m735_future_mailbox_keychain_enrollment.py --account alex --plan
OPTIONAL item existence lookup (no password access):
    .venv/bin/python scripts/m735_future_mailbox_keychain_enrollment.py --account alex --inspect-item
HUMAN-ONLY interactive enrollment after separate owner approval:
    .venv/bin/python scripts/m735_future_mailbox_keychain_enrollment.py --account alex --enroll-interactive

NEVER invoke --enroll-interactive from an AI agent, automated shell,
scheduler, web request, or an unattended machine. The operator enters the
NEW future mailbox password directly into macOS security(1)'s own native
TTY prompt. Python never sees, receives, copies or logs the password.
Even successfully enrolled Keychain metadata does NOT authorize delivery.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))

import multi_sales_mail_hub_owner_enrollment_m735 as M735
import multi_sales_mail_hub_auth_readiness_m674 as METADATA

TARGETS={
    "alex":("mail_alex_lanjing","alex@lanjingchemical.com"),
    "iris":("mail_a6e786a997ce430bb9f5","iris@lanjingchemical.com"),
}


def _formal_spec(account:str):
    if account not in TARGETS:
        raise M735.FutureEnrollmentRefused("Unknown nominated mailbox")
    account_id,sender=TARGETS[account]
    db=ROOT/"server/data/lanjing_crm.db"
    with closing(sqlite3.connect(
            db.resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as conn:
        conn.execute("PRAGMA query_only=ON")
        owners=conn.execute(
            """SELECT b.user_id FROM channel_accounts a
               JOIN user_channel_bindings b ON b.account_id=a.id
               JOIN crm_users u ON u.id=b.user_id
               WHERE a.id=? AND a.address_normalized=?
                 AND a.company_id='LANJING' AND a.channel='email'
                 AND u.status='active' AND u.role IN ('admin','sales')
                 AND b.permission='owner' AND b.active=1""",
            (account_id,sender)).fetchall()
        if len(owners)!=1:
            raise M735.FutureEnrollmentRefused("Formal owner unavailable")
    owner=owners[0][0]
    spec=M735.resolve_future_spec(
        db,ROOT/"runtime",owner,account_id)
    if spec.sender!=sender:
        raise M735.FutureEnrollmentRefused("Unexpected email identity")
    return db,owner,account_id,spec


def plan(account:str)->dict:
    db,owner,account_id,spec=_formal_spec(account)
    return M735.planned_enrollment(db,ROOT/"runtime",owner,account_id)


def inspect_item(account:str,*,reader=None)->dict:
    db,owner,account_id,spec=_formal_spec(account)
    reader=reader if reader is not None else METADATA.KeychainMetadataReader()
    if not isinstance(reader,METADATA.KeychainMetadataReader):
        raise M735.FutureEnrollmentRefused("Metadata-only reader required")
    try:
        exists=reader.exists(spec)
        M735.require_fresh_same_owner(db,ROOT/"runtime",
                                      owner,account_id,spec)
    except METADATA.CredentialReadinessError:
        raise M735.FutureEnrollmentRefused("Keychain metadata unavailable") from None
    return {"ok":True,"account_id":account_id,
            "mailbox":spec.sender,"future_item_present":exists,
            "password_read_by_python":False,
            "smtp_authenticated":False,"can_send":False}


def enroll_interactive(account:str,*,tty_check=None,confirm=None,
                       runner=None,reader=None,platform=None)->dict:
    injected=any(arg is not None for arg in
                 (tty_check,confirm,runner,reader,platform))
    # No caller may fake TTY/confirmation/native storage from a normal
    # production Python process. Dependency injection is for disposable
    # example.test tests only.
    if injected and os.environ.get("CRM_TEST_MODE")!="1":
        raise M735.FutureEnrollmentRefused("Human terminal cannot be simulated")
    platform=sys.platform if platform is None else platform
    tty_check=tty_check or (lambda:sys.stdin.isatty() and sys.stderr.isatty())
    confirm=confirm or input
    runner=runner or subprocess.run
    reader=reader if reader is not None else METADATA.KeychainMetadataReader()
    if (not tty_check() or platform!="darwin"):
        # Fail before even looking up a Keychain item or resolving CRM.
        raise M735.FutureEnrollmentRefused("Human macOS Terminal required")
    db,owner,account_id,spec=_formal_spec(account)
    if injected and not spec.sender.endswith("@example.test"):
        raise M735.FutureEnrollmentRefused("Injected enrollment requires fake mailbox")
    if not isinstance(reader,METADATA.KeychainMetadataReader):
        raise M735.FutureEnrollmentRefused("Metadata-only Keychain reader required")
    if inspect_item(account,reader=reader)["future_item_present"]:
        raise M735.FutureEnrollmentRefused("Future Keychain item already exists")
    phrase="ENROLL "+spec.sender
    if confirm("Create an independent FUTURE Keychain item for "+
               spec.sender+" (NO SMTP send)? Type "+phrase+": ")!=phrase:
        raise M735.FutureEnrollmentRefused("Explicit human approval missing")
    M735.require_fresh_same_owner(db,ROOT/"runtime",owner,account_id,spec)
    # Protect against a different process adding the item while the human
    # was at the confirmation prompt. No silent Keychain overwrite.
    if reader.exists(spec):
        raise M735.FutureEnrollmentRefused("Future item appeared during confirmation")
    args=M735.safe_native_prompt_args(spec)
    # The new native prompt must never inherit process-global legacy
    # MAIL_PASS/SMTP_PASSWORD/IMAP_PASSWORD/QUEUE_DB or CRM secrets.
    child_env={k:os.environ[k] for k in
               ("HOME","USER","LOGNAME","TMPDIR","LANG")
               if k in os.environ}
    child_env["PATH"]="/usr/bin:/bin"
    try:
        outcome=runner(args,stdin=None,stdout=subprocess.DEVNULL,
                       stderr=None,env=child_env,
                       check=False,timeout=150)
    except (OSError,subprocess.SubprocessError):
        raise M735.FutureEnrollmentRefused("Native Keychain prompt failed") from None
    if outcome.returncode!=0:
        raise M735.FutureEnrollmentRefused("Keychain enrollment not completed")
    if not reader.exists(spec):
        raise M735.FutureEnrollmentRefused("Future Keychain item not confirmed")
    M735.require_fresh_same_owner(db,ROOT/"runtime",owner,account_id,spec)
    return {"ok":True,"mailbox":spec.sender,
            "future_item_present":True,
            "password_ever_read_by_python":False,
            "old_4192_or_4193_credential_copied":False,
            "crm_enabled_state_changed":False,
            "smtp_authenticated":False,"smtp_messages_sent":0,
            "can_send":False,"physical_services_restarted":0}


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--account",required=True,choices=sorted(TARGETS))
    group=parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--plan",action="store_true")
    group.add_argument("--inspect-item",action="store_true")
    group.add_argument("--enroll-interactive",action="store_true")
    args=parser.parse_args()
    try:
        result=(plan(args.account) if args.plan
                else inspect_item(args.account) if args.inspect_item
                else enroll_interactive(args.account))
        print(json.dumps(result,ensure_ascii=False,sort_keys=True))
        return 0
    except (M735.FutureEnrollmentRefused,METADATA.CredentialReadinessError,
            sqlite3.Error,OSError,ValueError):
        print(json.dumps({
            "ok":False,"reason":"future_private_enrollment_not_completed",
            "password_read_by_python":False,"can_send":False,
            "smtp_messages_sent":0}))
        return 2


if __name__=="__main__":
    sys.exit(main())
