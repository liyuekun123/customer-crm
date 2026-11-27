"""M6-72 standalone per-employee production READ-ONLY process foundation.

This independent OS process is NOT an email sender: no Keychain, SMTP,
IMAP, HTTP listener, scheduler, message queue or outbound API exists.
Only reads current owner binding from formal CRM in SQLite mode=ro and
atomically publishes a private status file in its own account slot.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import stat
import sys
import time
from pathlib import Path

import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as RUNTIME
import multi_sales_mail_hub_queue_audit_m673 as QUEUE_AUDIT

PERIOD_SECONDS=10
STATUS_FILE="m672_readonly_status.json"
BLOCKED_ENV=("MAIL_PASS","MAIL_USER","QUEUE_DB","SMTP_HOST","IMAP_HOST",
             "IRIS_PRIVATE_ENQUEUE_RELEASE_ENABLED",
             "CRM_PERSONAL_ENQUEUE_RELEASE_ENABLED",
             "LANJING_MAILHUB_M670_SMTP_RELEASE_ENABLED")


class SidecarRefused(ValueError):
    pass


def _identity(crm_db:Path,runtime_root:Path,actor:str,account_id:str):
    if any(os.environ.get(name) for name in BLOCKED_ENV):
        raise SidecarRefused("Email transport environment must not be inherited")
    data=HUB.inspect_readonly(crm_db,actor,account_id)
    if (not data["current_transport_is_4193"] or
        data["mailbox_id"]==HUB.LEGACY_ALEX or
        data["outbound_enabled"] is not False):
        raise SidecarRefused("Mailbox is not a permitted read-only 4193 tenant")
    spec=RUNTIME.spec_for(data,runtime_root)
    if (RUNTIME._unsafe_path(spec.control_path)
        or spec.control_path.parent.is_symlink()):
        raise SidecarRefused("Isolated slot is unsafe")
    try:
        QUEUE_AUDIT.inspect(spec)
    except QUEUE_AUDIT.QueueAuditError:
        raise SidecarRefused("Private queue audit rejected") from None
    return spec


def _private_slot(spec):
    folder=spec.control_path.parent
    base=folder.parent
    if not base.exists() or not folder.exists():
        raise SidecarRefused("Slot has not been explicitly prepared")
    for directory in (base,folder):
        if (directory.is_symlink() or not directory.is_dir()
            or stat.S_IMODE(directory.stat().st_mode)&0o077):
            raise SidecarRefused("Non-private mailbox runtime directory")
    try:
        QUEUE_AUDIT.inspect(spec)
    except QUEUE_AUDIT.QueueAuditError:
        raise SidecarRefused("Private queue state unsafe") from None
    return folder


def status_path(spec)->Path:
    return spec.control_path.parent/STATUS_FILE


def publish(spec,*,healthy:bool,reason:str="owner_verified"):
    folder=_private_slot(spec)
    queue_state=QUEUE_AUDIT.inspect(spec)
    value={"schema":"m672-readonly-monitor-v1",
           "account_id":spec.account_id,"owner_user_id":spec.owner_user_id,
           "slot":spec.slot,"mailbox_id":spec.sender,"pid":os.getpid(),
           "last_checked_unix":int(time.time()),
           "owner_verified":bool(healthy),"reason":reason,
           "keychain_service_descriptor":spec.keychain_service,
           "credential_loaded":False,
           "queue_present":queue_state["queue_present"],
           "queue_state":queue_state["state"],"queue_job_count":0,
           "smtp_actions":0,"imap_actions":0,
           "can_send":False,"outbound_enabled":False,
           "mode":"production_readonly"}
    path=folder/STATUS_FILE
    if path.is_symlink():
        raise SidecarRefused("Status symlink prohibited")
    raw=json.dumps(value,sort_keys=True,separators=(",",":")).encode()
    # Fixed path, private directory; temp file is always unique to this PID.
    temp=folder/(STATUS_FILE+"."+str(os.getpid())+".tmp")
    fd=os.open(temp,os.O_CREAT|os.O_WRONLY|os.O_TRUNC|os.O_NOFOLLOW,0o600)
    try:
        with os.fdopen(fd,"wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temp,path)
    finally:
        if temp.exists():
            temp.unlink()
    return value


def run(*,database:Path,runtime_root:Path,actor:str,account_id:str):
    spec=_identity(database,runtime_root,actor,account_id)
    _private_slot(spec)
    quitting=False
    def stop(_signum,_frame):
        nonlocal quitting
        quitting=True
    signal.signal(signal.SIGTERM,stop)
    signal.signal(signal.SIGINT,stop)
    while not quitting:
        try:
            current=_identity(database,runtime_root,actor,account_id)
            if current!=spec:
                raise SidecarRefused("Immutable account slot changed")
        except (HUB.MailHubRegistryError,RUNTIME.RuntimeIsolationError,
                SidecarRefused,OSError):
            try:
                publish(spec,healthy=False,reason="owner_revoked_or_changed")
            except (SidecarRefused,QUEUE_AUDIT.QueueAuditError):
                pass
            return 2
        publish(spec,healthy=True)
        # Signal-aware bounded pause; never performs any network action.
        for _ in range(PERIOD_SECONDS):
            if quitting:
                break
            time.sleep(1)
    publish(spec,healthy=False,reason="stopped")
    return 0


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--crm-db",required=True)
    parser.add_argument("--runtime-root",required=True)
    parser.add_argument("--owner-user-id",required=True)
    parser.add_argument("--account-id",required=True)
    parser.add_argument("--read-only",action="store_true",required=True)
    args=parser.parse_args()
    if not args.read_only:
        raise SidecarRefused("Readonly-only sidecar")
    return run(database=Path(args.crm_db),runtime_root=Path(args.runtime_root),
               actor=args.owner_user_id,account_id=args.account_id)


if __name__=="__main__":
    try:
        sys.exit(main())
    except (SidecarRefused,HUB.MailHubRegistryError,
            RUNTIME.RuntimeIsolationError,OSError):
        # No sensitive mailbox, keychain or business record details in logs.
        sys.stderr.write("M6-72 read-only account monitor refused startup\n")
        sys.exit(2)
