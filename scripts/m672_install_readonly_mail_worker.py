"""M6-72 install one separately managed real-employee READ-ONLY OS process.

Not an SMTP worker: never loads Keychain, touches mailboxes or creates email
queues. Installs a dedicated user LaunchAgent for an existing formal CRM
account, only if currently assigned to 4193. Never migrates legacy Alex.

  --preflight --owner-user-id usr_... --account-id mail_...
  --install-locked --owner-user-id usr_... --account-id mail_...
  --remove-locked --owner-user-id usr_... --account-id mail_...

No generic kill, no process-wide global MAIL_USER, no start of Iris/4192.
"""
from __future__ import annotations

import argparse
import json
import os
import plistlib
import re
import sqlite3
import stat
import subprocess
import sys
import time
from pathlib import Path

import httpx

ROOT=Path(__file__).resolve().parents[1]
CRM=ROOT/"server/data/lanjing_crm.db"
RUNTIME_ROOT=ROOT/"runtime"
BASE=RUNTIME_ROOT/"mail_hub_4193"
AGENTS=Path.home()/"Library/LaunchAgents"
CODE=ROOT/"server/multi_sales_mail_hub_sidecar_m672.py"
PYTHON=ROOT/".venv/bin/python"
sys.path.insert(0,str(ROOT/"server"))
import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as RUNTIME
import multi_sales_mail_hub_sidecar_m672 as SIDECAR
import multi_sales_mail_hub_queue_audit_m673 as QUEUE_AUDIT


class InstallationRefused(ValueError):
    pass


def account_spec(owner,account):
    try:
        data=HUB.inspect_readonly(CRM,owner,account)
        spec=RUNTIME.spec_for(data,RUNTIME_ROOT)
    except (HUB.MailHubRegistryError,RUNTIME.RuntimeIsolationError):
        raise InstallationRefused("No current unique CRM owner binding") from None
    if (not data["current_transport_is_4193"] or
        data["mailbox_id"]==HUB.LEGACY_ALEX
        or data["outbound_enabled"] is not False
        or RUNTIME._unsafe_path(spec.control_path)):
        raise InstallationRefused("Not a permitted existing 4193 tenant")
    return spec


def label(spec):
    if spec.slot!=HUB._slot(spec.account_id,spec.sender):
        raise InstallationRefused("Runtime slot identity mismatch")
    return "com.lanjing.crm.mailhub.readonly."+spec.slot[:24]


def path(spec):
    return AGENTS/(label(spec)+".plist")


def definition(spec):
    folder=spec.control_path.parent
    return {"Label":label(spec),
      "ProgramArguments":[str(PYTHON),str(CODE),
          "--crm-db",str(CRM),"--runtime-root",str(RUNTIME_ROOT),
          "--owner-user-id",spec.owner_user_id,
          "--account-id",spec.account_id,"--read-only"],
      "WorkingDirectory":str(ROOT/"server"),
      "RunAtLoad":True,"KeepAlive":False,
      "StandardOutPath":str(folder/"m672_monitor_stdout.log"),
      "StandardErrorPath":str(folder/"m672_monitor_stderr.log")}


def _agents_check():
    if (AGENTS.is_symlink() or not AGENTS.is_dir()
        or not CODE.is_file() or not PYTHON.is_file()):
        raise InstallationRefused("Expected local LaunchAgents or worker missing")


def _current_agent(spec):
    p=path(spec)
    if not p.exists():
        return False
    if p.is_symlink() or not p.is_file():
        raise InstallationRefused("Existing LaunchAgent path unsafe")
    try:
        with p.open("rb") as fh:current=plistlib.load(fh)
    except (OSError,plistlib.InvalidFileException):
        raise InstallationRefused("Installed LaunchAgent unreadable") from None
    if current!=definition(spec):
        raise InstallationRefused("Existing LaunchAgent does not match immutable spec")
    return True


def _health(port):
    if port not in (4192,4193):
        raise InstallationRefused("Only official mail service health allowed")
    try:
        with httpx.Client(timeout=4,trust_env=False,
                          follow_redirects=False) as client:
            response=client.get(f"http://127.0.0.1:{port}/health")
        if response.status_code!=200:
            raise InstallationRefused("Service health non-200")
        return response.json()
    except (ValueError,httpx.HTTPError):
        raise InstallationRefused("Official service health unavailable") from None


def preflight(owner,account):
    _agents_check()
    spec=account_spec(owner,account)
    if spec.queue_path.parent.is_symlink():
        raise InstallationRefused("Private slot symlink not permitted")
    # Existing approved disabled/empty queues are safe to *observe*.
    if spec.queue_path.parent.exists():
        try:
            queue_state=QUEUE_AUDIT.inspect(spec)
        except QUEUE_AUDIT.QueueAuditError:
            raise InstallationRefused("Private queue identity check failed") from None
    else:
        if spec.queue_path.exists() or spec.control_path.exists():
            raise InstallationRefused("Unexpected mailbox storage")
        queue_state={"state":"absent","queue_present":False}
    alex=_health(4192)
    iris=_health(4193)
    if (alex.get("mailbox_id")!="alex@lanjingchemical.com"
        or alex.get("outbound_enabled") is not True
        or iris.get("mailbox_id")!="iris@lanjingchemical.com"
        or iris.get("mail_gate_version")!="m671-iris-dual-release-locked-v1"
        or iris.get("m671_enqueue_release_enabled") is not False
        or iris.get("m670_smtp_release_enabled") is not False
        or iris.get("outbound_enabled") is not False
        or iris.get("read_only") is not True):
        raise InstallationRefused("Existing mail services not safely locked")
    installed=_current_agent(spec)
    return spec,{"ok":True,"account_id":spec.account_id,
       "owner_user_id":spec.owner_user_id,"mailbox_id":spec.sender,
       "slot":spec.slot,"launchd_label":label(spec),
       "installed":installed,"runtime_root":str(spec.control_path.parent),
       "credential_descriptor":spec.keychain_service,
       "credential_loaded":False,"queue_created":False,
       "queue_state":queue_state["state"],
       "outbound_enabled":False,"can_send":False,
       "alex_4192_unchanged":True,"iris_4193_unchanged":True}


def _launchctl(*args):
    result=subprocess.run(["/bin/launchctl",*args],capture_output=True,
                          text=True,timeout=15)
    if result.returncode:
        raise InstallationRefused("Scoped readonly LaunchAgent command failed")


def _pid(spec):
    target=f"gui/{os.getuid()}/{label(spec)}"
    result=subprocess.run(["/bin/launchctl","print",target],
                          capture_output=True,text=True,timeout=8)
    if result.returncode!=0:
        return None
    match=re.search(r"(?m)^\s*pid\s*=\s*(\d+)",result.stdout)
    return int(match.group(1)) if match else None


def _private_folder(spec):
    if (BASE.is_symlink() or spec.control_path.parent.is_symlink()
        or RUNTIME._unsafe_path(spec.control_path)):
        raise InstallationRefused("Slot path symlink not allowed")
    BASE.mkdir(mode=0o700,exist_ok=True)
    spec.control_path.parent.mkdir(mode=0o700,exist_ok=True)
    for folder in (BASE,spec.control_path.parent):
        if stat.S_IMODE(folder.stat().st_mode)&0o077:
            raise InstallationRefused("Mailbox monitor folder not private")


def _status(spec,pid):
    target=spec.control_path.parent/SIDECAR.STATUS_FILE
    if not target.is_file() or target.is_symlink():
        return None
    try:
        status=json.loads(target.read_text())
        queue_state=QUEUE_AUDIT.inspect(spec)
    except (OSError,ValueError):
        return None
    if (status.get("pid")!=pid
        or status.get("account_id")!=spec.account_id
        or status.get("owner_user_id")!=spec.owner_user_id
        or status.get("slot")!=spec.slot
        or status.get("owner_verified") is not True
        or status.get("credential_loaded") is not False
        or status.get("queue_present") is not queue_state["queue_present"]
        or status.get("queue_state")!=queue_state["state"]
        or status.get("can_send") is not False
        or status.get("outbound_enabled") is not False
        or int(time.time())-int(status.get("last_checked_unix",0))>30):
        return None
    return status


def install(owner,account):
    spec,baseline=preflight(owner,account)
    _private_folder(spec)
    newly_installed=False
    if not baseline["installed"]:
        payload=plistlib.dumps(definition(spec))
        agent=path(spec)
        try:
            descriptor=os.open(agent,os.O_WRONLY|os.O_CREAT|os.O_EXCL|
                               os.O_NOFOLLOW,0o600)
            with os.fdopen(descriptor,"wb") as stream:
                stream.write(payload)
            _launchctl("bootstrap",f"gui/{os.getuid()}",str(agent))
            newly_installed=True
        except BaseException:
            # Never clean up an agent controlled by another actor.
            if not _pid(spec) and agent.is_file() and not agent.is_symlink():
                agent.unlink()
            raise
    elif _pid(spec) is None:
        raise InstallationRefused("Previously installed worker not running")
    deadline=time.monotonic()+20
    while time.monotonic()<deadline:
        pid=_pid(spec)
        if pid and _status(spec,pid):
            return {**baseline,"installed":True,
                "pid":pid,"running":True,
                "read_only_monitor_attested":True,
                "real_mail_actions":0,"keychain_reads":0,
                "customer_business_writes":0}
        time.sleep(0.5)
    if newly_installed:
        # Roll back only the agent created by this call. Never touch the
        # legacy Iris/4192 services, and do not delete diagnostic files.
        try:
            _launchctl("bootout",f"gui/{os.getuid()}",str(path(spec)))
        except (InstallationRefused,OSError,subprocess.SubprocessError):
            pass
        if _pid(spec) is None and path(spec).is_file():
            path(spec).unlink()
    raise InstallationRefused("Read-only worker did not attest startup")


def remove(owner,account):
    spec,_=preflight(owner,account)
    if not _current_agent(spec):
        return {"removed":False,"reason":"not_installed"}
    agent=path(spec)
    _launchctl("bootout",f"gui/{os.getuid()}",str(agent))
    if _pid(spec) is not None:
        raise InstallationRefused("Read-only monitor still running")
    agent.unlink()
    # Leave the private status and logs for audit; never delete queues/CRM.
    return {"removed":True,"launchd_label":label(spec),
            "outbound_enabled":False,"mail_accounts_unchanged":True}


def main():
    parser=argparse.ArgumentParser()
    group=parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--preflight",action="store_true")
    group.add_argument("--install-locked",action="store_true")
    group.add_argument("--remove-locked",action="store_true")
    parser.add_argument("--owner-user-id",required=True)
    parser.add_argument("--account-id",required=True)
    args=parser.parse_args()
    if args.preflight:
        _,result=preflight(args.owner_user_id,args.account_id)
    elif args.install_locked:
        result=install(args.owner_user_id,args.account_id)
    else:
        result=remove(args.owner_user_id,args.account_id)
    print(json.dumps(result,sort_keys=True,ensure_ascii=False))


if __name__=="__main__":
    try:main()
    except (InstallationRefused,OSError,subprocess.SubprocessError,
            sqlite3.Error) as error:
        print(json.dumps({"ok":False,"error":str(error),
                          "emails_sent_by_install":0},ensure_ascii=False))
        raise SystemExit(1)
