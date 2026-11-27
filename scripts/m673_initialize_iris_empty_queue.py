"""One-account disabled-only Iris storage enrollment; no mail transport.

Read-only --preflight by default. --initialize-disabled creates only empty
account-specific metadata/control, without CRM business writes, SMTP, IMAP,
Keychain, job claims, or changes to existing Alex/Iris mail queues.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import httpx

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))
import multi_sales_mail_hub_commission_m670 as C
import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as RUNTIME
import multi_sales_mail_hub_sidecar_m672 as SIDECAR
import multi_sales_mail_hub_queue_audit_m673 as QUEUE
import multi_sales_mail_hub_queue_init_m673 as INIT


class EnrollmentBlocked(ValueError):
    pass


def _health(port):
    with httpx.Client(timeout=5,trust_env=False,
                      follow_redirects=False) as client:
        r=client.get(f"http://127.0.0.1:{port}/health")
    if r.status_code!=200:
        raise EnrollmentBlocked("Mail service health is not 200")
    return r.json()


def _last_backup():
    backups=sorted((ROOT/"backups").glob(
        "multi_sales_m654_before_4180_reload_*"),reverse=True)
    if not backups:
        raise EnrollmentBlocked("Backup is required")
    current=backups[0]
    if not current.is_dir() or not any(current.iterdir()):
        raise EnrollmentBlocked("Latest backup is not usable")
    return current.name


def _sidecar(spec):
    path=SIDECAR.status_path(spec)
    if path.is_symlink() or not path.is_file():
        raise EnrollmentBlocked("Read-only employee process is missing")
    try:
        status=json.loads(path.read_text())
    except (ValueError,OSError):
        raise EnrollmentBlocked("Invalid read-only employee status") from None
    if (status.get("slot")!=spec.slot
        or status.get("account_id")!=spec.account_id
        or status.get("owner_user_id")!=spec.owner_user_id
        or status.get("owner_verified") is not True
        or status.get("can_send") is not False
        or status.get("outbound_enabled") is not False
        or status.get("credential_loaded") is not False
        or not 0<=int(time.time())-int(status.get("last_checked_unix",0))<=25):
        raise EnrollmentBlocked("Employee monitor unavailable or not safe")
    p=subprocess.run(["/bin/ps","-p",str(status["pid"])],
                     capture_output=True,timeout=6)
    if p.returncode:
        raise EnrollmentBlocked("Employee monitor process not running")
    return status


def preflight():
    crm=ROOT/"server/data/lanjing_crm.db"
    owner,account=C.exact_owner_account(crm,C.IRIS)
    info=HUB.inspect_readonly(crm,owner,account)
    spec=RUNTIME.spec_for(info,ROOT/"runtime")
    a=_health(4192)
    i=_health(4193)
    if (a.get("mailbox_id")!="alex@lanjingchemical.com"
        or a.get("outbound_enabled") is not True
        or i.get("mailbox_id")!=C.IRIS
        or i.get("outbound_enabled") is not False
        or i.get("read_only") is not True
        or i.get("mail_gate_version")!="m671-iris-dual-release-locked-v1"
        or i.get("m671_enqueue_release_enabled") is not False
        or i.get("m670_smtp_release_enabled") is not False):
        raise EnrollmentBlocked("Legacy mail locks changed; do not initialize")
    state=QUEUE.inspect(spec)
    monitor=_sidecar(spec)
    if (state["state"] not in ("absent","disabled_empty")
        or monitor.get("queue_state")!=state["state"]
        or monitor.get("queue_present") is not state["queue_present"]):
        raise EnrollmentBlocked("Current queue and monitor disagree")
    backup=_last_backup()
    return spec,{"ok":True,"slot":spec.slot,
                 "mailbox_id":spec.sender,"owner_user_id":owner,
                 "queue_state":state["state"],
                 "monitor_pid":monitor["pid"],
                 "backup":backup,
                 "can_send":False,"dispatch_enabled":False,
                 "real_mail_sent":0,"legacy_services_changed":False}


def initialize_disabled():
    spec,report=preflight()
    result=INIT.enroll_disabled(
        ROOT/"server/data/lanjing_crm.db",ROOT/"runtime",
        spec.owner_user_id,spec.account_id)
    if result["state"]!="disabled_empty" or result["can_send"]:
        raise EnrollmentBlocked("New queue not disabled")
    # The sidecar checks once per 10 seconds. During attached SQLite COMMIT
    # it may choose to fail closed; never revive any old mail service.
    for _ in range(50):
        try:
            status=_sidecar(spec)
            if status.get("queue_state")=="disabled_empty":
                return {**report,"queue_state":"disabled_empty",
                        "created":result["created"],"queue_jobs":0,
                        "monitor_pid":status["pid"],
                        "can_send":False,"dispatch_enabled":False}
        except EnrollmentBlocked:
            pass
        time.sleep(.2)
    raise EnrollmentBlocked(
        "Empty queue created, but read-only monitor has not attested; "
        "do not enable or send")


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    action=parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--preflight",action="store_true")
    action.add_argument("--initialize-disabled",action="store_true")
    args=parser.parse_args()
    try:
        if args.preflight:
            _,out=preflight()
        else:
            out=initialize_disabled()
        print(json.dumps(out,ensure_ascii=False,sort_keys=True))
    except (EnrollmentBlocked,C.CommissionAuditError,
            HUB.MailHubRegistryError,RUNTIME.RuntimeIsolationError,
            QUEUE.QueueAuditError,INIT.QueueEnrollmentError,
            OSError,ValueError,sqlite3.Error,httpx.HTTPError) as exc:
        print(json.dumps({"ok":False,"error":str(exc),
                          "real_mail_sent":0,"can_send":False},
                         ensure_ascii=False))
        raise SystemExit(1)
