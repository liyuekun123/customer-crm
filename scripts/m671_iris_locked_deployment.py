"""Controlled Iris 4193-only locked-gate deployment and runtime attestation.

Does NOT send/fetch mail, read Keychain itself, change CRM/queue, touch Alex
4192, or enable outbound. 4193's pre-existing startup script performs its
normal Hostinger IMAP/SMTP AUTH-only checks and Keychain access on restart.
The script never handles or logs those credentials.

Usage:
  python scripts/m671_iris_locked_deployment.py --preflight
  python scripts/m671_iris_locked_deployment.py --deploy-locked

The deploy command requires a healthy existing 4193 process, empty Iris
queue, unchanged loaded launchd definition, current locked source, and a
previously saved CRM/Iris backup. No forced bootstrap or broad kill command.
"""
from __future__ import annotations

import argparse
import json
import os
import plistlib
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import httpx

ROOT=Path(__file__).resolve().parents[1]
SERVICE="com.lanjing.crm.iris.emailmcp"
VERSION="m671-iris-dual-release-locked-v1"
IRIS="iris@lanjingchemical.com"
AGENT=Path.home()/"Library/LaunchAgents"/(SERVICE+".plist")
SOURCE=ROOT/"scripts/com.lanjing.crm.iris.emailmcp.plist"
QUEUE=ROOT/"runtime/iris_email_outbox.db"
CRM=ROOT/"server/data/lanjing_crm.db"
BACKUPS=ROOT/"backups"


class DeploymentRefused(ValueError):
    pass


def _get(port):
    with httpx.Client(trust_env=False,timeout=4,follow_redirects=False) as c:
        response=c.get(f"http://127.0.0.1:{port}/health")
    if response.status_code!=200:
        raise DeploymentRefused("Service health not HTTP 200")
    return response.json()


def _launch():
    target=f"gui/{os.getuid()}/{SERVICE}"
    p=subprocess.run(["/bin/launchctl","print",target],capture_output=True,
                     text=True,timeout=12)
    if p.returncode!=0:
        raise DeploymentRefused("Iris launchd agent not running")
    pid=re.search(r"(?m)^\s*pid\s*=\s*(\d+)\s*$",p.stdout)
    if not pid or "state = running" not in p.stdout:
        raise DeploymentRefused("Iris launchd PID not available")
    return target,int(pid.group(1)),p.stdout


def _check_queued():
    if QUEUE.is_symlink() or not QUEUE.is_file():
        raise DeploymentRefused("Iris queue absent or unsafe")
    with sqlite3.connect(QUEUE.resolve().as_uri()+"?mode=ro",
                         uri=True,timeout=5) as q:
        q.execute("PRAGMA query_only=ON")
        if q.execute("PRAGMA quick_check").fetchone()[0]!="ok":
            raise DeploymentRefused("Iris queue integrity not ok")
        count=q.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]
    if count:
        raise DeploymentRefused("Iris queue is not empty; preserve pending jobs")
    return count


def _check_plist():
    try:
        with AGENT.open("rb") as fh: installed=plistlib.load(fh)
        with SOURCE.open("rb") as fh: source=plistlib.load(fh)
    except (OSError,plistlib.InvalidFileException):
        raise DeploymentRefused("Iris launchd definition cannot be verified")
    if installed!=source or source.get("Label")!=SERVICE:
        raise DeploymentRefused("Installed Iris launchd configuration differs")
    expected=[str(ROOT.parent/"luoke-email-mcp/.venv/bin/python"),
              str(ROOT/"scripts/start_iris_email_mcp.py")]
    if source.get("ProgramArguments")!=expected:
        raise DeploymentRefused("Iris entrypoint is not the approved executable")
    return True


def _source_locked():
    source=(ROOT/"scripts/start_iris_email_mcp.py").read_text()
    impl=(ROOT/"server/iris_email_bridge.py").read_text()
    needed=(
        '"IRIS_PRIVATE_ENQUEUE_RELEASE_ENABLED":"0"' in source,
        '"LANJING_MAILHUB_M670_SMTP_RELEASE_ENABLED":"0"' in source,
        'MAIL_GATE_VERSION="'+VERSION+'"' in impl,
        "if not _send_release_ready():" in impl,
    )
    if not all(needed):
        raise DeploymentRefused("Source does not contain locked gate contract")


def _snapshot_exists():
    candidates=sorted(BACKUPS.glob("multi_sales_m654_before_4180_reload_*"),
                      reverse=True)
    if not candidates:
        raise DeploymentRefused("Production backup absent")
    found=candidates[0]
    if not any(found.iterdir()):
        raise DeploymentRefused("Latest backup folder is empty")
    return found.name


def preflight():
    if not CRM.is_file():
        raise DeploymentRefused("Formal CRM database missing")
    _check_plist()
    _source_locked()
    count=_check_queued()
    backup=_snapshot_exists()
    target,pid,_=_launch()
    alex=_get(4192)
    iris=_get(4193)
    if (alex.get("mailbox_id")!="alex@lanjingchemical.com"
        or alex.get("outbound_enabled") is not True
        or iris.get("mailbox_id")!=IRIS
        or iris.get("read_only") is not True
        or iris.get("outbound_enabled") is not False
        or iris.get("ok") is not True):
        raise DeploymentRefused("Preflight mailbox identity or lock unsafe")
    return {"ok":True,"launchd_target":target,
            "previous_iris_pid":pid,"backup":backup,
            "iris_jobs":count,"alex_4192_untouched":True,
            "new_gateway_release_authorized":False,
            "iris_mailbox":IRIS,
            "runtime_gate_loaded":iris.get("mail_gate_version")==VERSION}


def deploy():
    before=preflight()
    if before["runtime_gate_loaded"]:
        return {**before,"changed":False,"status":"already_attested"}
    # This is the ONLY service mutation, scoped to one loaded Iris agent.
    # Its normal startup performs an AUTH-only probe, not a message send.
    kick=subprocess.run(["/bin/launchctl","kickstart","-k",
                         before["launchd_target"]],
                        capture_output=True,text=True,timeout=15)
    if kick.returncode!=0:
        raise DeploymentRefused("Iris-only launchctl kickstart rejected")
    deadline=time.monotonic()+65
    while time.monotonic()<deadline:
        try:
            target,pid,_=_launch()
            current=_get(4193)
            if (pid!=before["previous_iris_pid"]
                and current.get("mailbox_id")==IRIS
                and current.get("mail_gate_version")==VERSION
                and current.get("m671_enqueue_release_enabled") is False
                and current.get("m670_smtp_release_enabled") is False
                and current.get("read_only") is True
                and current.get("outbound_enabled") is False):
                alex=_get(4192)
                if (alex.get("mailbox_id")!="alex@lanjingchemical.com"
                    or alex.get("outbound_enabled") is not True):
                    raise DeploymentRefused("Alex 4192 check failed")
                _check_queued()
                return {"ok":True,"changed":True,
                        "status":"live_dual_locked_attested",
                        "previous_iris_pid":before["previous_iris_pid"],
                        "current_iris_pid":pid,
                        "runtime_gate_version":VERSION,
                        "iris_outbound_enabled":False,
                        "iris_read_only":True,
                        "iris_jobs":0,
                        "alex_4192_untouched":True,
                        "real_mail_sent_by_deploy":0}
        except (DeploymentRefused,OSError,httpx.HTTPError):
            pass
        time.sleep(1)
    raise DeploymentRefused(
        "Iris 4193 failed to attest new locked runtime; do not enable outbound")


def main():
    parser=argparse.ArgumentParser()
    options=parser.add_mutually_exclusive_group(required=True)
    options.add_argument("--preflight",action="store_true")
    options.add_argument("--deploy-locked",action="store_true")
    args=parser.parse_args()
    result=preflight() if args.preflight else deploy()
    print(json.dumps(result,sort_keys=True,ensure_ascii=False))


if __name__=="__main__":
    try:main()
    except (DeploymentRefused,OSError,subprocess.SubprocessError,
            sqlite3.Error,httpx.HTTPError) as error:
        print(json.dumps({"ok":False,"error":str(error),
                          "real_smtp_messages_sent_by_script":0},
                         ensure_ascii=False))
        raise SystemExit(1)
