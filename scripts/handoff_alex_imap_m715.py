#!/usr/bin/env python3
"""M715 explicit stopped-service Alex IMAP handoff.

Default --check is READ ONLY. --apply and --resume are intentionally
inaccessible without a fully unloaded CRM launchd job and an explicit
owner backup decision. NEVER run these from an engineering chat until the
owner has approved the backup decision for this risky cursor cutover.

No real IMAP scan, SMTP operation, mail-body access, customer mutation or
prior record backfill is performed.
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import sqlite3
import subprocess
import sys
from pathlib import Path

import httpx

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))
import multi_sales_legacy_imap_handoff_m715 as HANDOFF

CRM=ROOT/"server/data/lanjing_crm.db"
KEYS=ROOT/"runtime/imap_attestation_public_keys.json"
MARKER=ROOT/"runtime/alex_inbound_cutover_m715.active"
EXPLICIT_CONFIRM="AUTHORIZE ALEX TWO-STREAM IMAP HANDOFF"


def _physical_signing():
    try:
        with httpx.Client(trust_env=False,timeout=5) as client:
            r=client.get(HANDOFF.ENDPOINT+"/health")
            r.raise_for_status()
            health=r.json()
    except (httpx.HTTPError,ValueError,TypeError):
        return False
    return (health.get("ok") is True
            and health.get("company_id")=="LANJING"
            and health.get("service")=="lanjing-email"
            and health.get("mailbox_id")==HANDOFF.MAIL
            and (health.get("imap_attestation") or {}).get("signing_ready") is True)


def _service_unloaded(*,launchctl=None,processes=None,port_reachable=None):
    """Reject a merely restarting/asleep launchd job, not just HTTP down."""
    if launchctl is None:
        run=subprocess.run(["/bin/launchctl","list"],
                           capture_output=True,text=True,timeout=8,check=False)
        if run.returncode!=0:
            return False
        launchctl=run.stdout
    if processes is None:
        run=subprocess.run(["/bin/ps","-axo","pid=,command="],
                           capture_output=True,text=True,timeout=8,check=False)
        if run.returncode!=0:
            return False
        processes=run.stdout
    if port_reachable is None:
        try:
            with socket.create_connection(("127.0.0.1",4180),timeout=0.3):
                port_reachable=True
        except OSError:
            port_reachable=False
    loaded=any(line.split() and line.split()[-1]=="com.luoke.customercrm"
               for line in launchctl.splitlines())
    running=any("uvicorn server.app:app" in line
                and "--port 4180" in line for line in processes.splitlines())
    return not (loaded or running or port_reachable)


def _validated_backup(choice,file):
    if choice=="without-backup":
        if file:
            raise HANDOFF.HandoffRefused("Unexpected backup file with no-backup choice")
        return True
    if choice!="verified-existing-backup" or not file:
        raise HANDOFF.HandoffRefused("Explicit owner backup decision missing")
    candidate=Path(file).resolve()
    if (not candidate.is_file() or candidate.is_symlink()
        or candidate.samefile(CRM.resolve())):
        raise HANDOFF.HandoffRefused("Independent backup copy unavailable")
    try:
        with sqlite3.connect(candidate.as_uri()+"?mode=ro",
                             uri=True,timeout=5) as db:
            db.execute("PRAGMA query_only=ON")
            if db.execute("PRAGMA quick_check").fetchone()[0]!="ok":
                raise HANDOFF.HandoffRefused("Provided backup failed integrity check")
    except sqlite3.Error as exc:
        raise HANDOFF.HandoffRefused("Provided backup unreadable") from exc
    return True


def main():
    parser=argparse.ArgumentParser()
    mode=parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check",action="store_true")
    mode.add_argument("--apply",action="store_true")
    mode.add_argument("--resume",action="store_true")
    parser.add_argument("--owner-backup-decision",
                        choices=("without-backup","verified-existing-backup"))
    parser.add_argument("--backup-file")
    parser.add_argument("--confirmation")
    args=parser.parse_args()
    signed=_physical_signing()
    unloaded=_service_unloaded()
    if args.check:
        with sqlite3.connect(CRM.resolve().as_uri()+"?mode=ro",
                             uri=True,timeout=7) as conn:
            conn.execute("PRAGMA query_only=ON")
            try:
                report=HANDOFF.inspect(conn,pin_path=KEYS,marker_path=MARKER,
                           physical_signing_ready=signed)
                report.update({"crm_service_completely_unloaded":unloaded,
                        "production_commit_authorized":False,
                        "owner_backup_decision_still_required":True,
                        "writes_performed":False})
            except HANDOFF.HandoffRefused as exc:
                report={"ok":False,"reason":str(exc),"writes_performed":False,
                        "crm_service_completely_unloaded":unloaded,
                        "physical_signing_ready":signed}
    else:
        if args.confirmation!=EXPLICIT_CONFIRM:
            raise HANDOFF.HandoffRefused(
                "Explicit authorization phrase required")
        if not unloaded:
            raise HANDOFF.HandoffRefused(
                "CRM 4180 launchd job still loaded or server reachable")
        _validated_backup(args.owner_backup_decision,args.backup_file)
        with sqlite3.connect(CRM,timeout=15) as conn:
            if args.apply:
                report=HANDOFF.apply_offline(
                    conn,pin_path=KEYS,marker_path=MARKER,
                    confirmed_stopped=True,backup_decision_recorded=True,
                    physical_signing_ready=signed)
            else:
                report=HANDOFF.resume_marker_offline(
                    conn,pin_path=KEYS,marker_path=MARKER,
                    confirmed_stopped=True,backup_decision_recorded=True,
                    physical_signing_ready=signed)
    print(json.dumps(report,ensure_ascii=False,sort_keys=True,default=list))


if __name__=="__main__":
    main()
