"""M6-76 local-only interactive enrollment of the independent Iris secret.

The password is never supplied as argv, a Python variable, environment,
script input, CRM/SQLite field, stdout/stderr, or an attachment. Apple's
security add-generic-password prompts safely when -w is the LAST option,
without a following value. Requires a real interactive TTY and a deliberate
human confirmation; machine/agent noninteractive execution is refused.

This is NOT mail activation. No SMTP/IMAP connections or send permission.

Usage (locally, on the owner's unlocked Mac Terminal):
  .venv/bin/python scripts/m676_enroll_iris_keychain_interactive.py --preflight
  .venv/bin/python scripts/m676_enroll_iris_keychain_interactive.py --enroll-interactive
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))
import multi_sales_mail_hub_commission_m670 as COMMISSION
import multi_sales_mail_hub_auth_gate_m675 as GATE
import multi_sales_mail_hub_readiness_m674 as READINESS
from m674_iris_readonly_auth_readiness import audit as service_audit


class InteractiveEnrollmentRefused(ValueError):
    pass


def account_and_state():
    """Owner, empty queue and both mail release locks read only."""
    state=service_audit()
    if (state.get("ok") is not True
        or state.get("queue_state")!="disabled_empty"
        or state.get("queue_jobs")!=0
        or state.get("credential_loaded") is not False
        or state.get("can_send") is not False):
        raise InteractiveEnrollmentRefused("Independent mailbox not safe")
    crm=ROOT/"server/data/lanjing_crm.db"
    owner,account=COMMISSION.exact_owner_account(crm,COMMISSION.IRIS)
    spec=GATE.account_spec(crm,ROOT/"runtime",owner,account)
    ref=READINESS.descriptor(spec)
    if ref.sender!=COMMISSION.IRIS:
        raise InteractiveEnrollmentRefused("Only the named Iris mailbox is eligible")
    return spec,state


def metadata_present(spec,*,metadata_reader=None):
    reader=metadata_reader or READINESS.MetadataOnlyReader()
    previous=os.environ.get(READINESS.METADATA_GATE)
    os.environ[READINESS.METADATA_GATE]="1"
    try:
        return reader.exists(spec,confirmed=True)
    except READINESS.ReadinessError:
        raise InteractiveEnrollmentRefused("Keychain metadata unavailable") from None
    finally:
        if previous is None:
            os.environ.pop(READINESS.METADATA_GATE,None)
        else:
            os.environ[READINESS.METADATA_GATE]=previous


def plan(*,metadata_reader=None):
    spec,baseline=account_and_state()
    found=metadata_present(spec,metadata_reader=metadata_reader)
    return {"ok":True,"mailbox_id":spec.sender,
            "account_id":spec.account_id,
            "keychain_service":spec.keychain_service,
            "keychain_metadata":"present" if found else "missing",
            "queue_state":"disabled_empty","queue_jobs":0,
            "legacy_4192_untouched":True,"legacy_4193_locked":True,
            "password_read_by_script":False,"auth_attempted":False,
            "enrollment_performed":False,"outbound_enabled":False,
            "can_send":False}


def add_keychain_item(spec,*,runner=subprocess.run,tty_check=os.isatty):
    """Run Apple's native hidden-password prompt after user authorization.

    Apple security(1): -w last prompts for the secret rather than
    accepting it as a shell argument. Never -U (overwrite), never -A.
    """
    if sys.platform!="darwin" or not (tty_check(0) and tty_check(2)):
        raise InteractiveEnrollmentRefused("Local unlocked Mac Terminal required")
    args=["/usr/bin/security","add-generic-password",
          "-a",spec.sender,"-s",spec.keychain_service,
          "-l","Lanjing independent employee mailbox - "+spec.sender,
          "-T","", # remove default trusted credential-reading application
          "-w"]    # MUST be LAST with no password argument
    if args[-1]!="-w" or "-U" in args or "-A" in args:
        raise InteractiveEnrollmentRefused("Unsafe Keychain arguments")
    try:
        result=runner(args,check=False,timeout=120,
                      stdin=None,stdout=subprocess.DEVNULL,
                      stderr=subprocess.DEVNULL)
    except (OSError,subprocess.SubprocessError):
        raise InteractiveEnrollmentRefused("Keychain enrollment unavailable") from None
    if result.returncode!=0:
        raise InteractiveEnrollmentRefused(
            "No Keychain item created; verify locally without sharing secrets")


def enroll_interactive(*,metadata_reader=None,runner=subprocess.run,
                       tty_check=os.isatty,prompt=input):
    if sys.platform!="darwin" or not (tty_check(0) and tty_check(2)):
        raise InteractiveEnrollmentRefused(
            "Only an interactive Mac Terminal can enroll a credential")
    spec,baseline=account_and_state()
    if metadata_present(spec,metadata_reader=metadata_reader):
        raise InteractiveEnrollmentRefused(
            "Dedicated Keychain item already exists; refusing overwrite")
    phrase="ENROLL "+spec.sender
    print("Independent employee credential enrollment.")
    print("Mailbox:",spec.sender)
    print("No legacy credential copying, no IMAP/SMTP probe, no sending.")
    print("The password prompt will be handled by macOS Security, not Python.")
    if prompt("Type "+phrase+" to authorize local enrollment: ").strip()!=phrase:
        raise InteractiveEnrollmentRefused("Local operator declined")
    latest,now=account_and_state()
    if latest!=spec or metadata_present(spec,metadata_reader=metadata_reader):
        raise InteractiveEnrollmentRefused(
            "Identity or Keychain state changed; enrollment cancelled")
    add_keychain_item(spec,runner=runner,tty_check=tty_check)
    # If ownership changed while macOS prompted, never authorize SMTP,
    # and do not automatically delete a credential that may require review.
    changed,_=account_and_state()
    if changed!=spec:
        raise InteractiveEnrollmentRefused(
            "Credential was added, but mailbox identity changed; do not use it")
    if not metadata_present(spec,metadata_reader=metadata_reader):
        raise InteractiveEnrollmentRefused(
            "Enrollment returned but account item could not be verified")
    return {"ok":True,"mailbox_id":spec.sender,
            "keychain_metadata":"present","credential_authenticated":False,
            "enrollment_performed":True,
            "auth_attempted":False,
            "password_read_by_script":False,
            "queue_state":"disabled_empty","queue_jobs":0,
            "outbound_enabled":False,"can_send":False}


def main():
    parser=argparse.ArgumentParser()
    mode=parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--preflight",action="store_true")
    mode.add_argument("--enroll-interactive",action="store_true")
    args=parser.parse_args()
    return plan() if args.preflight else enroll_interactive()


if __name__=="__main__":
    try:
        value=main()
        exit_code=0
    except (InteractiveEnrollmentRefused,READINESS.ReadinessError,
            GATE.AdmissionRefused,COMMISSION.CommissionAuditError,OSError):
        value={"ok":False,"reason":"local_enrollment_unavailable_or_denied",
               "can_send":False,"auth_attempted":False}
        exit_code=1
    print(json.dumps(value,sort_keys=True,ensure_ascii=False))
    raise SystemExit(exit_code)
