"""M6-75: HUMAN-initiated per-employee Keychain enrollment, Iris only.

RUN BY THE OPERATOR IN AN INTERACTIVE MAC TERMINAL, NEVER WEB CODEX:
    .venv/bin/python scripts/m675_enroll_iris_keychain_interactive.py --preflight
    .venv/bin/python scripts/m675_enroll_iris_keychain_interactive.py --enroll-interactive

The password is entered directly into Apple's security prompt, not
Python. No password in argv, stdin pipes, environment, log files, database,
the terminal shell's history, or assistant transcripts. No old Iris item
is read/copied; existing items cannot be silently overwritten.

Enrollment is NOT IMAP/SMTP authentication, sending approval, or release.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys

import m674_iris_credential_metadata_readonly as READY
import multi_sales_mail_hub_auth_readiness_m674 as AUTH


class EnrollmentRefused(ValueError):
    pass


def _descriptor():
    db,actor,account,spec,_=READY.preflight()
    if (spec.sender!="iris@lanjingchemical.com"
        or spec.keychain_service=="com.lanjing.crm.email.iris"
        or not spec.keychain_service.startswith(
            "com.lanjing.crm.mailhub.4193.")
        or spec.keychain_account!=spec.sender):
        raise EnrollmentRefused("Independent Iris credential scope invalid")
    return db,actor,account,spec


def preflight(*,reader=None):
    db,actor,account,spec=_descriptor()
    reader=reader if reader is not None else AUTH.KeychainMetadataReader()
    current=AUTH.inspect_metadata(db,actor,account,READY.ROOT/"runtime",
                                  reader=reader)
    return {"ok":True,"mailbox_id":spec.sender,
        "keychain_service":spec.keychain_service,
        "keychain_item_exists":current["keychain_item_exists"],
        "existing_item_will_not_be_overwritten":True,
        "credential_password_read":False,"mail_auth_tested":False,
        "outbound_enabled":False,"can_send":False}


def enrollment_command(spec):
    """Immutable argv without any secret; macOS security prompts itself."""
    if (spec.sender!="iris@lanjingchemical.com"
        or spec.keychain_service=="com.lanjing.crm.email.iris"
        or not spec.keychain_service.startswith("com.lanjing.crm.mailhub.4193.")
        or spec.keychain_account!=spec.sender):
        raise EnrollmentRefused("Only the new isolated Iris item may be created")
    # Mac security help says: specify -w as the LAST option to be prompted.
    # -T "" removes the broad default ACL; later worker processes require
    # explicit Keychain authorization rather than inherited trust.
    return ["/usr/bin/security","add-generic-password",
            "-a",spec.keychain_account,
            "-s",spec.keychain_service,
            "-l","Lanjing M6-75 separate Iris mailbox credential",
            "-T","","-w"]


def enroll_interactive(*,reader=None,runner=None,
                       tty_check=None,confirm=None):
    """No local password handling, and no noninteractive agent enrollment."""
    reader=reader if reader is not None else AUTH.KeychainMetadataReader()
    runner=runner if runner is not None else subprocess.run
    tty_check=tty_check if tty_check is not None else (
        lambda:sys.stdin.isatty() and sys.stderr.isatty())
    confirm=confirm if confirm is not None else input
    # Check TTY before ANY Keychain or CRM work, to prevent automation.
    if not tty_check():
        raise EnrollmentRefused("Must be run directly in a human Mac Terminal")
    db,actor,account,spec=_descriptor()
    status=preflight(reader=reader)
    if status["keychain_item_exists"]:
        raise EnrollmentRefused("Separate Keychain item already exists: no overwrite")
    response=confirm(
        "Create a separate Keychain entry for Iris (no email send)? Type ENROLL: ")
    if response!="ENROLL":
        raise EnrollmentRefused("Operator did not approve local Keychain creation")
    # No password argument after -w. Apple's utility prompts in the terminal.
    # No shell=True, logging, capture_output, input=secret or timeout leak.
    try:
        result=runner(enrollment_command(spec),stdin=None,
                      stdout=subprocess.DEVNULL,stderr=None,
                      check=False,timeout=150)
    except (OSError,subprocess.SubprocessError):
        raise EnrollmentRefused("Local Keychain enrollment interrupted") from None
    if result.returncode!=0:
        raise EnrollmentRefused("Keychain enrollment failed or was cancelled")
    # Verify exactly the same owner+account; password is never read here.
    after=AUTH.inspect_metadata(
        db,actor,account,READY.ROOT/"runtime",reader=reader)
    if not after["keychain_item_exists"]:
        raise EnrollmentRefused("Keychain item not detected after enrollment")
    if AUTH.prepared_spec(db,actor,account,READY.ROOT/"runtime")!=spec:
        raise EnrollmentRefused("Mailbox owner changed during enrollment")
    return {"ok":True,"mailbox_id":spec.sender,
        "keychain_item_exists":True,
        "password_ever_read_by_python":False,
        "credential_auth_verified":False,
        "outbound_enabled":False,"can_send":False,
        "messages_sent":0,"mail_services_restarted":0}


def main():
    parser=argparse.ArgumentParser()
    group=parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--preflight",action="store_true")
    group.add_argument("--enroll-interactive",action="store_true")
    args=parser.parse_args()
    try:
        result=preflight() if args.preflight else enroll_interactive()
        print(json.dumps(result,ensure_ascii=False,sort_keys=True))
        return 0
    except (EnrollmentRefused,AUTH.CredentialReadinessError,
            READY.InspectionBlocked,OSError,ValueError):
        print(json.dumps({"ok":False,
            "reason":"local_credential_enrollment_not_completed",
            "password_read_by_python":False,
            "can_send":False,"messages_sent":0}))
        return 1


if __name__=="__main__":
    sys.exit(main())
