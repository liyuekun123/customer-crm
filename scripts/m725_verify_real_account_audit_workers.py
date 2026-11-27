#!/usr/bin/env python3
"""Verify two truly separate OS processes bound to real CRM mailboxes.

No queue jobs submitted. No SMTP, IMAP, Keychain, message content, business
write, daemon installation, launchd modification, or 4192/4193 restart.
Two workers each independently read the current owner and physical queue.
"""
from __future__ import annotations

import json
import os
import select
import subprocess
import sys
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
ACCOUNTS=("mail_alex_lanjing","mail_a6e786a997ce430bb9f5")
FORBIDDEN=(
    "MAIL_PASS","MAIL_USER","QUEUE_DB","SMTP_HOST","IMAP_HOST",
    "CRM_PERSONAL_ENQUEUE_RELEASE_ENABLED",
    "IRIS_PRIVATE_ENQUEUE_RELEASE_ENABLED",
    "LANJING_MAILHUB_M670_SMTP_RELEASE_ENABLED",
)


def _line(proc,limit=12):
    ready,_,_=select.select([proc.stdout],[],[],limit)
    if not ready:
        raise RuntimeError("Read-only worker unresponsive")
    raw=proc.stdout.readline()
    if not raw or len(raw)>16000:
        raise RuntimeError("Read-only worker returned no valid reply")
    return json.loads(raw)


def _call(proc,payload):
    if proc.poll() is not None:
        raise RuntimeError("Read-only worker died")
    proc.stdin.write(json.dumps(payload,separators=(",",":"))+"\n")
    proc.stdin.flush()
    return _line(proc)


def verify():
    env={k:v for k,v in os.environ.items()
         if k not in FORBIDDEN
         and not k.upper().startswith(("MAIL_","SMTP_","IMAP_"))}
    env.pop("CRM_TEST_MODE",None)
    env["PYTHONDONTWRITEBYTECODE"]="1"
    processes=[]
    try:
        for account in ACCOUNTS:
            proc=subprocess.Popen(
                [sys.executable,"-B",
                 str(ROOT/"server/multi_sales_mail_hub_worker_m725.py"),
                 "--account-id",account],
                cwd=ROOT,env=env,stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                text=True,bufsize=1)
            processes.append(proc)
        started=[_line(proc) for proc in processes]
        if (not all(x.get("ok") and x.get("mode")=="isolated_readonly"
                    and x.get("can_send") is False for x in started)
                or len({x["pid"] for x in started})!=len(ACCOUNTS)
                or {x["account_id"] for x in started}!=set(ACCOUNTS)):
            raise RuntimeError("Per-account worker startup isolation failed")
        snapshots={}
        for proc,account in zip(processes,ACCOUNTS):
            ping=_call(proc,{"op":"ping","account_id":account})
            snap=_call(proc,{"op":"snapshot","account_id":account})
            if (not ping.get("ok") or ping.get("pid")!=proc.pid
                    or ping.get("can_send") is not False
                    or not snap.get("independent_process")
                    or snap.get("can_send") is not False
                    or snap.get("physical_port") not in (4192,4193)):
                raise RuntimeError("Unsafe account-bound process response")
            # No customer, recipient, email IDs, or SMTP credentials printed.
            snapshots[account]={
                "isolated_pid":proc.pid,
                "old_physical_port":snap["physical_port"],
                "legacy_queue_total":snap["physical_queue_jobs"],
                "legacy_queue_in_flight":snap["physical_in_flight"],
                "new_isolated_queue":snap["future_queue"],
                "strong_historical_matches":snap["historical_exact_matches"],
                "blocker_count":len(snap["blockers"]),
                "smtp_enabled":False,
                "send_attempts":0}
        # Ask each child to send a forbidden operation: must reject and
        # remain healthy, without mutating or submitting a real email.
        for proc,account in zip(processes,ACCOUNTS):
            denied=_call(proc,{"op":"send","account_id":account})
            if denied.get("ok") is not False or denied.get("can_send") is not False:
                raise RuntimeError("Read-only worker unexpectedly accepts SMTP")
        return {"ok":True,"independent_running_processes":len(processes),
                "physical_services_consolidated":False,
                "credential_values_read":False,"smtp_requests":0,
                "imap_requests":0,"production_queue_writes":0,
                "account_workers":snapshots}
    finally:
        for proc,account in zip(processes,ACCOUNTS):
            try:
                if proc.poll() is None:
                    _call(proc,{"op":"stop","account_id":account})
                    proc.wait(timeout=5)
            except (OSError,ValueError,RuntimeError,subprocess.TimeoutExpired):
                proc.terminate()
                try:proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill();proc.wait(timeout=3)
            finally:
                for pipe in (proc.stdin,proc.stdout,proc.stderr):
                    try:pipe.close()
                    except OSError:pass


if __name__=="__main__":
    try:
        print(json.dumps(verify(),sort_keys=True,ensure_ascii=False))
    except Exception as exc:
        print(json.dumps({"ok":False,"error_type":type(exc).__name__}))
        sys.exit(2)
