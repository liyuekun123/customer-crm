"""M6-96 local operator tool: plan/install/status/remove per-employee IMAP bridge.

One generic macOS launchd template for every active sales identity. Never
writes CRM SQLite, emails, tokens or passwords. No SMTP or WhatsApp actions.
Credential must already be in employee's macOS Keychain. Only Mac operator
with filesystem/launchctl privileges can install a process; CRM web users
cannot execute local system commands.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import plistlib
import socket
import sqlite3
import stat
import subprocess
import sys
import time
import httpx
from contextlib import closing
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))
import multi_sales_employee_imap_m696 as BRIDGE
import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_credential_m662 as CREDENTIAL

DB=ROOT/"server/data/lanjing_crm.db"
PORTS=range(4200,4216)
PREFIX="com.lanjing.crm.employee.imap."
KEYCHAIN_SERVICE=BRIDGE.KEYCHAIN_SERVICE


class ProvisionRefused(RuntimeError):
    pass


def account(db_path:Path,email_address:str,*,require_active:bool=True) -> dict:
    normalized=str(email_address or "").strip().lower()
    if not normalized.endswith("@lanjingchemical.com"):
        raise ProvisionRefused("Only Lanjing employee mailboxes supported")
    with closing(sqlite3.connect(db_path.resolve().as_uri()+"?mode=ro",
                                uri=True,timeout=8)) as conn:
        conn.row_factory=sqlite3.Row
        records=conn.execute("""SELECT u.id user_id,u.username,u.role,u.status,
           c.id account_id,c.address_normalized mailbox,c.enabled,
           b.active,b.permission,p.transport_key FROM crm_users u
           JOIN user_channel_bindings b ON b.user_id=u.id
           JOIN channel_accounts c ON c.id=b.account_id
           LEFT JOIN mailbox_transport_profiles p ON p.mailbox_account_id=c.id
           WHERE u.username=? AND c.company_id='LANJING'
             AND c.channel='email'""",(normalized,)).fetchall()
        if len(records)!=1:raise ProvisionRefused("Employee mailbox not uniquely registered")
        x=dict(records[0])
        if (x["role"]!="sales" or x["permission"]!="owner" or x["enabled"]!=0
             or x["username"].lower()!=x["mailbox"].lower()):
            raise ProvisionRefused("Employee identity or channel state not safe for provisioning")
        if require_active and (x["status"]!="active" or not x["active"]):
            raise ProvisionRefused("Employee or mailbox binding is not active")
        return x


def service_label(record:dict) -> str:
    identifier=(record["user_id"]+"|"+record["account_id"]).encode()
    return PREFIX+hashlib.sha256(identifier).hexdigest()[:20]


def _occupied(port:int) -> bool:
    with socket.socket() as sock:
        sock.settimeout(.3)
        return sock.connect_ex(("127.0.0.1",port))==0


def _existing_ports(agents_dir:Path,db_path:Path) -> set[int]:
    busy=set()
    for path in agents_dir.glob(PREFIX+"*.plist"):
        if path.is_symlink() or not path.is_file():
            raise ProvisionRefused("Unsafe existing mail agent definition")
        try:
            conf=plistlib.loads(path.read_bytes())
            args=conf.get("ProgramArguments",[])
            if "--port" in args:busy.add(int(args[args.index("--port")+1]))
        except (OSError,ValueError,IndexError,TypeError):
            raise ProvisionRefused("Existing bridge service definition invalid")
    with closing(sqlite3.connect(db_path.resolve().as_uri()+"?mode=ro",uri=True)) as conn:
        for (key,) in conn.execute("""SELECT transport_key FROM mailbox_transport_profiles
                     WHERE transport_key IS NOT NULL"""):
            if not isinstance(key,str):continue
            for port in PORTS:
                if key in (f"http://127.0.0.1:{port}",f"http://localhost:{port}"):
                    busy.add(port)
    return busy


def plan(db_path:Path,employee:str,agents_dir:Path,*,port:int|None=None) -> dict:
    record=account(db_path,employee)
    if record["transport_key"]:
        raise ProvisionRefused("Mailbox already has a CRM transport; do not duplicate existing service")
    label=service_label(record)
    path=agents_dir/(label+".plist")
    if path.is_symlink():raise ProvisionRefused("Agent plist symlink prohibited")
    used=_existing_ports(agents_dir,db_path)
    if path.exists():
        raise ProvisionRefused("Existing employee bridge must be inspected, not overwritten")
    if port is not None:
        if port not in PORTS or port in used or _occupied(port):
            raise ProvisionRefused("Requested employee bridge port is forbidden or occupied")
    else:
        port=next((x for x in PORTS if x not in used and not _occupied(x)),None)
        if port is None:raise ProvisionRefused("No unused dedicated employee mailbox port")
    return {"label":label,"plist_path":str(path),"port":port,
            "email":record["mailbox"],"user_id":record["user_id"],
            "account_id":record["account_id"],
            "keychain_service":CREDENTIAL.KEYCHAIN_PREFIX+
                HUB._slot(record["account_id"],record["mailbox"])[:32],
            "read_only":True,
            "outbound_enabled":False,"crm_write":False}


def definition(spec:dict,*,runtime_root:Path=ROOT) -> dict:
    # No mailbox password, secret or raw token in launchctl plist or argv.
    interpreter=runtime_root/".venv/bin/python"
    bridge=runtime_root/"server/multi_sales_employee_imap_m696.py"
    return {"Label":spec["label"],"ProgramArguments":[
        str(interpreter),str(bridge),"--database",
        str(runtime_root/"server/data/lanjing_crm.db"),
        "--user-id",spec["user_id"],"--account-id",spec["account_id"],
        "--port",str(spec["port"])],
        "WorkingDirectory":str(runtime_root),
        "RunAtLoad":True,"KeepAlive":{"SuccessfulExit":False},
        "ThrottleInterval":60,
        "StandardOutPath":"/dev/null","StandardErrorPath":"/dev/null"}


def installed_status(db_path:Path,employee:str,agents_dir:Path,
                     *,command_runner=subprocess.run) -> dict:
    rec=account(db_path,employee,require_active=False)
    label=service_label(rec)
    path=agents_dir/(label+".plist")
    if path.is_symlink():raise ProvisionRefused("Unsafe employee agent symlink")
    exists=path.is_file()
    result={"label":label,"installed":exists,"mailbox":rec["mailbox"],
        "read_only":True,"outbound_enabled":False}
    if not exists:return result
    try:
        job=command_runner(["/bin/launchctl","print",f"gui/{os.getuid()}/{label}"],
                           capture_output=True,text=True,timeout=7,check=False)
        result["launchd_loaded"]=job.returncode==0
    except (OSError,subprocess.SubprocessError):
        result["launchd_loaded"]=False
    args=plistlib.loads(path.read_bytes()).get("ProgramArguments",[])
    if "--port" in args:
        result["port"]=int(args[args.index("--port")+1])
        if result["launchd_loaded"] and result["port"] in PORTS:
            result["identity_healthy"]=_check_live_bridge({
                "email":rec["mailbox"],"port":result["port"]})
        else:
            result["identity_healthy"]=False
    else:
        result["identity_healthy"]=False
    result["state"]=("healthy" if result["identity_healthy"]
        else "service_unavailable_or_identity_mismatch")
    return result


def _check_live_bridge(spec:dict, *, requester=None) -> bool:
    """Require the exact read-only mailbox identity after launchd bootstrap."""
    url=f"http://127.0.0.1:{spec['port']}/health"
    if requester is None:
        with httpx.Client(timeout=1,trust_env=False) as client:
            return _check_live_bridge(spec,requester=client.get)
    try:
        response=requester(url)
        if response.status_code!=200:return False
        data=response.json()
    except (httpx.HTTPError,ValueError):
        return False
    return (data.get("ok") is True and data.get("company_id")=="LANJING"
        and data.get("mailbox_id")==spec["email"]
        and data.get("port")==spec["port"]
        and data.get("account_isolated") is True
        and data.get("read_only") is True
        and data.get("outbound_enabled") is False)


def _wait_for_live_bridge(spec:dict) -> bool:
    for attempt in range(12):
        if _check_live_bridge(spec):return True
        if attempt<11:time.sleep(0.5)
    return False


def install(spec:dict,*,project_root:Path=ROOT,
            runner=subprocess.run,health_checker=None):
    from contextlib import suppress
    path=Path(spec["plist_path"])
    if path.exists() or path.is_symlink():
        raise ProvisionRefused("Employee bridge plist already exists; refuse overwrite")
    if not (project_root/".venv/bin/python").is_file():
        raise ProvisionRefused("CRM Python environment missing")
    if _occupied(spec["port"]):
        raise ProvisionRefused("Dedicated employee bridge port has become occupied")
    # Validate the current formal identity again and authenticate IMAP before
    # creating any persistent service. No credentials on disk or command line.
    BRIDGE.check_owner(project_root/"server/data/lanjing_crm.db",
                        spec["user_id"],spec["account_id"],spec["port"])
    password=BRIDGE.read_keychain(spec["email"],service=spec["keychain_service"])
    BRIDGE.preflight_imap(spec["email"],password)
    del password
    payload=plistlib.dumps(definition(spec,runtime_root=project_root),fmt=plistlib.FMT_XML)
    path.parent.mkdir(parents=True,exist_ok=True)
    fd=os.open(path,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,0o600)
    bootstrapped=False
    try:
        with os.fdopen(fd,"wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        cmd=["/bin/launchctl","bootstrap",f"gui/{os.getuid()}",str(path)]
        proc=runner(cmd,capture_output=True,text=True,timeout=20,check=False)
        if proc.returncode!=0:
            raise ProvisionRefused("Employee read-only launchd bootstrap refused")
        bootstrapped=True
        checker=health_checker or _wait_for_live_bridge
        if not checker(spec):
            undo=runner(["/bin/launchctl","bootout",f"gui/{os.getuid()}",str(path)],
                        capture_output=True,text=True,timeout=20,check=False)
            if undo.returncode!=0:
                raise ProvisionRefused("Bridge health rejected; launchd cleanup failed, plist preserved")
            bootstrapped=False
            raise ProvisionRefused("Bridge identity or read-only health check failed")
    except BaseException:
        # If launchd cleanup failed, retain the plist so operators can
        # identify and stop the still-running process safely.
        if not bootstrapped:
            with suppress(OSError):path.unlink()
        raise
    return {"ok":True,"installed":True,"label":spec["label"],
            "port":spec["port"],"mailbox":spec["email"],
            "outbound_enabled":False,"credential_exported":False}


def uninstall(db_path:Path,employee:str,agents_dir:Path,
              *,runner=subprocess.run):
    rec=account(db_path,employee,require_active=False)
    label=service_label(rec)
    path=agents_dir/(label+".plist")
    if path.is_symlink() or not path.is_file():
        raise ProvisionRefused("No safe employee launchd plist to remove")
    # Do not stop a connected transport or one with scheduled/approved mail.
    with closing(sqlite3.connect(db_path.resolve().as_uri()+"?mode=ro",uri=True)) as conn:
        if conn.execute("""SELECT 1 FROM mailbox_transport_profiles
              WHERE mailbox_account_id=? AND status='ready' AND transport_key IS NOT NULL""",
              (rec["account_id"],)).fetchone():
            raise ProvisionRefused("Disconnect employee CRM mailbox first")
        if conn.execute("""SELECT 1 FROM email_outbox WHERE mailbox_account_id=?
             AND (status IN ('approved','scheduled','sending')
                  OR approval_status='approved') LIMIT 1""",
             (rec["account_id"],)).fetchone():
            raise ProvisionRefused("Cannot remove bridge with approved or queued mail")
    plist=plistlib.loads(path.read_bytes())
    if plist.get("Label")!=label or plist.get("ProgramArguments",[])[1] != str(ROOT/"server/multi_sales_employee_imap_m696.py"):
        raise ProvisionRefused("Installed bridge definition not recognized")
    outcome=runner(["/bin/launchctl","bootout",f"gui/{os.getuid()}",str(path)],
                   capture_output=True,text=True,timeout=20,check=False)
    if outcome.returncode!=0:
        raise ProvisionRefused("Stop bridge first; launchd bootout refused")
    path.unlink()
    return {"ok":True,"uninstalled":True,"label":label,
            "credentials_untouched":True,"crm_write":False}


def main():
    cli=argparse.ArgumentParser()
    cli.add_argument("action",choices=("plan","install","status","uninstall"))
    cli.add_argument("--email",required=True)
    cli.add_argument("--port",type=int)
    cli.add_argument("--confirm",default="")
    cli.add_argument("--database",type=Path,default=DB)
    cli.add_argument("--agents-dir",type=Path,
                     default=Path.home()/"Library/LaunchAgents")
    a=cli.parse_args()
    if a.action=="status":
        data=installed_status(a.database,a.email,a.agents_dir)
    elif a.action=="uninstall":
        if a.confirm!="UNINSTALL "+a.email:
            raise ProvisionRefused("Explicit local operator uninstall confirmation required")
        data=uninstall(a.database,a.email,a.agents_dir)
    else:
        spec=plan(a.database,a.email,a.agents_dir,port=a.port)
        if a.action=="plan":
            data=spec
        else:
            if a.confirm!="INSTALL "+a.email:
                raise ProvisionRefused("Explicit local operator install confirmation required")
            data=install(spec)
    print(json.dumps(data,ensure_ascii=False,sort_keys=True))


if __name__=="__main__":
    try:main()
    except (ProvisionRefused,BRIDGE.BridgeRefused,sqlite3.Error,OSError):
        print("Employee read-only bridge operation refused",file=sys.stderr)
        sys.exit(2)
