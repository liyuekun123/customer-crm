"""M726 controlled 4193 supervisor for M725 real-identity AUDIT-ONLY children.

The only external operation is owner-HMAC GET of one account snapshot.
There is no SMTP, IMAP, send, schedule, enqueue, cancel, retry, receipt
mutation, Keychain lookup, or automatic worker retry after a crash. Even
when explicitly commissioned this starts at most two restricted subprocesses
using a private stdio IPC channel, not a new listening socket.

Production feature flag is OFF; existing 4192/4193 mail delivery remains
unchanged until a separately authorized physical mail cutover.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import select
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass,field
from pathlib import Path

import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_worker_m725 as WORKER

DOMAIN=b"lanjing.mailhub.4193.readonly-supervisor.m726.v1"
PREFIX="/_internal/mailboxes/"
SUFFIX="/worker-readiness"
MAX_SKEW=30
MAX_CHILDREN=2
MAX_REQUEST=512
MAX_REPLY=16384
READ_TIMEOUT=10
ENABLED_ENV="LANJING_M726_AUDIT_SUPERVISOR_ENABLED"
NO_STORE=HUB.NO_STORE
WORKER_PATH=Path(WORKER.__file__).resolve()


class SupervisorGuardError(ValueError):
    pass


def target(account_id:str)->str:
    HUB.target(account_id)
    return PREFIX+account_id+SUFFIX


def _key(key:bytes|None)->bytes:
    return hmac.new(HUB._key(key),DOMAIN,hashlib.sha256).digest()


def _mac(path:str,actor:str,stamp:int,secret:bytes)->str:
    if not path.startswith(PREFIX) or not path.endswith(SUFFIX):
        raise SupervisorGuardError("Not an owner-scoped supervisor request")
    account=path[len(PREFIX):-len(SUFFIX)]
    if target(account)!=path or not HUB.USERS.fullmatch(actor or ""):
        raise SupervisorGuardError("Invalid worker account path")
    body="\n".join(("GET",path,actor,str(stamp))).encode("ascii")
    return hmac.new(secret,body,hashlib.sha256).hexdigest()


def signed_headers(account_id:str,actor:str,*,timestamp:int|None=None,
                   key:bytes|None=None)->dict:
    stamp=int(time.time() if timestamp is None else timestamp)
    return {"x-lanjing-worker-actor":actor,
            "x-lanjing-worker-time":str(stamp),
            "x-lanjing-worker-mac":_mac(
                target(account_id),actor,stamp,_key(key))}


def verify_headers(method:str,path:str,headers,*,now:int|None=None,
                   key:bytes|None=None)->tuple[str,str]:
    if method!="GET" or not path.startswith(PREFIX) or not path.endswith(SUFFIX):
        raise SupervisorGuardError("Only authenticated worker-readiness GET")
    account=path[len(PREFIX):-len(SUFFIX)]
    if target(account)!=path:
        raise SupervisorGuardError("Invalid worker path")
    stamp_raw=str(headers.get("x-lanjing-worker-time") or "")
    if not re.fullmatch(r"[0-9]{10,12}",stamp_raw):
        raise SupervisorGuardError("Malformed signed request timestamp")
    stamp=int(stamp_raw)
    if abs((int(time.time()) if now is None else now)-stamp)>MAX_SKEW:
        raise SupervisorGuardError("Expired request")
    actor=str(headers.get("x-lanjing-worker-actor") or "")
    expected=_mac(path,actor,stamp,_key(key))
    if not hmac.compare_digest(
            str(headers.get("x-lanjing-worker-mac") or ""),expected):
        raise SupervisorGuardError("Invalid worker signature")
    return actor,account


def _line(proc:subprocess.Popen,timeout:int=READ_TIMEOUT)->dict:
    ready,_,_=select.select([proc.stdout],[],[],timeout)
    if not ready:
        raise SupervisorGuardError("Isolated worker response timed out")
    data=proc.stdout.readline()
    if not data or len(data)>MAX_REPLY:
        raise SupervisorGuardError("Invalid worker IPC reply")
    try:
        parsed=json.loads(data)
    except (ValueError,TypeError) as exc:
        raise SupervisorGuardError("Malformed worker response") from exc
    if not isinstance(parsed,dict):
        raise SupervisorGuardError("Worker returned non-object")
    return parsed


def _close(proc:subprocess.Popen):
    if proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except (OSError,subprocess.TimeoutExpired):
            proc.kill()
            proc.wait(timeout=3)
    for stream in (proc.stdin,proc.stdout,proc.stderr):
        if stream:
            try:stream.close()
            except OSError:pass


@dataclass
class _Child:
    proc:subprocess.Popen
    account:str
    actor:str
    sender:str
    last_used:float
    lock:threading.Lock=field(default_factory=threading.Lock)

    def command(self,operation:str)->dict:
        if operation not in ("ping","snapshot"):
            raise SupervisorGuardError("No IPC mutation channel")
        with self.lock:
            if self.proc.poll() is not None:
                raise SupervisorGuardError("Audit worker exited: explicit reconciliation required")
            data=json.dumps({"op":operation,"account_id":self.account},
                            separators=(",",":"))
            if len(data)>MAX_REQUEST:
                raise SupervisorGuardError("Oversized IPC request")
            try:
                self.proc.stdin.write(data+"\n")
                self.proc.stdin.flush()
                response=_line(self.proc)
            except (OSError,ValueError,TypeError) as exc:
                raise SupervisorGuardError("Private worker IPC unavailable") from exc
            if (response.get("ok") is not True
                    or response.get("account_id")!=self.account
                    or response.get("can_send") is not False):
                raise SupervisorGuardError("Worker account proof failed")
            if operation=="ping":
                if (response.get("pid")!=self.proc.pid or
                        response.get("smtp_enabled") is not False or
                        response.get("imap_enabled") is not False):
                    raise SupervisorGuardError("Worker identity or transport gate invalid")
            else:
                if (response.get("independent_process") is not True or
                        response.get("real_worker_connected") is not False or
                        response.get("smtp_calls")!=0 or
                        response.get("imap_calls")!=0 or
                        response.get("credential_reference_derived") is not True or
                        response.get("credential_secret_loaded") is not False or
                        response.get("smtp_identity_preflight_only") is not True or
                        response.get("future_smtp_admission_ready") is not False or
                        response.get("future_keychain_metadata_status")!="not_checked" or
                        response.get("future_smtp_commissioned") is not False):
                    raise SupervisorGuardError("Unexpected worker transport action")
            self.last_used=time.monotonic()
            return response


class AuditSupervisor:
    """Process pool; parent checks owner before AND after each IPC response.

    Only a manual request to a separately enabled authenticated GET can
    start a production child. Crashed children are quarantined, never
    automatically restarted, because a future worker may gain send powers.
    """
    def __init__(self,*,fixture:dict|None=None):
        self.fixture=fixture
        if fixture is not None:
            if os.environ.get("CRM_TEST_MODE")!="1":
                raise SupervisorGuardError("Fixture supervisor requires tests")
            tmp=Path(tempfile.gettempdir()).resolve()
            for key in ("database","runtime"):
                path=Path(fixture[key]).resolve()
                if tmp not in path.parents:
                    raise SupervisorGuardError("Fixture paths must be temporary")
        self.lock=threading.RLock()
        self.workers:dict[str,_Child]={}
        self.quarantined:set[str]=set()

    def _identity(self,actor:str,account:str)->tuple[str,int,Path|None]:
        if self.fixture is None:
            if account not in WORKER.PRODUCTION:
                raise SupervisorGuardError("Account not commissioned for audited worker")
            db=WORKER.CRM
        else:
            db=Path(self.fixture["database"])
        reg=HUB.inspect_readonly(db,actor,account)
        sender=reg["mailbox_id"]
        if self.fixture is None:
            expected,port=WORKER.PRODUCTION[account]
            if sender!=expected:
                raise SupervisorGuardError("Immutable mailbox identity altered")
            return sender,port,None
        entry=self.fixture["accounts"].get(account)
        if (entry is None or (actor,sender)!=(entry["actor"],entry["sender"])
                or not sender.endswith("@example.test")
                or entry["port"] not in (4192,4193)):
            raise SupervisorGuardError("Fictional mailbox mismatch")
        return sender,entry["port"],Path(entry["queue"])

    def _spawn(self,actor:str,account:str,sender:str,port:int,queue:Path|None):
        if len(self.workers)>=MAX_CHILDREN:
            raise SupervisorGuardError("Isolated worker capacity exhausted")
        args=[sys.executable,"-B",str(WORKER_PATH),"--account-id",account]
        if self.fixture is not None:
            args.extend([
                "--synthetic","--database",str(self.fixture["database"]),
                "--runtime",str(self.fixture["runtime"]),
                "--queue",str(queue),"--actor",actor,
                "--sender",sender,"--port",str(port)])
        # Minimal environment deliberately removes every inherited SMTP,
        # IMAP, MAIL credential, HOME/Keychain hint and release feature flag.
        env={"PATH":"/usr/bin:/bin","LANG":"C","PYTHONUNBUFFERED":"1",
             "PYTHONDONTWRITEBYTECODE":"1"}
        if self.fixture is not None:
            env["CRM_TEST_MODE"]="1"
            # macOS places disposable test fixtures under /var/folders.
            # Preserve only the OS temp root for M725's fixture boundary.
            env["TMPDIR"]=tempfile.gettempdir()
        proc=subprocess.Popen(args,cwd=WORKER.ROOT,env=env,
                              stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL,text=True,bufsize=1,
                              close_fds=True)
        try:
            result=_line(proc)
            if (result.get("ok") is not True
                    or result.get("pid")!=proc.pid
                    or result.get("account_id")!=account
                    or result.get("mode")!="isolated_readonly"
                    or result.get("smtp_enabled") is not False
                    or result.get("can_send") is not False):
                raise SupervisorGuardError("Read-only child startup was not verified")
        except BaseException:
            _close(proc)
            raise
        worker=_Child(proc,account,actor,sender,time.monotonic())
        self.workers[account]=worker
        return worker

    def audit(self,actor:str,account:str)->dict:
        # Acquire account identity before any process work; repeat after.
        with self.lock:
            existing=self.workers.get(account)
            if existing and existing.actor!=actor:
                # Invalid owner claims must NOT become a cross-account
                # denial-of-service against the registered employee.
                raise SupervisorGuardError("Worker owner does not match")
        try:
            sender,port,queue=self._identity(actor,account)
        except (HUB.MailHubRegistryError,SupervisorGuardError,sqlite3.Error):
            self.invalidate_owned_account(actor,account)
            raise
        with self.lock:
            if account in self.quarantined:
                raise SupervisorGuardError("Worker requires explicit reconciliation")
            worker=self.workers.get(account)
            if worker is not None and (worker.actor!=actor or
                                        worker.sender!=sender):
                self.quarantined.add(account)
                raise SupervisorGuardError("Process owner was changed")
            if worker is not None and worker.proc.poll() is not None:
                self.quarantined.add(account)
                _close(worker.proc)
                self.workers.pop(account,None)
                raise SupervisorGuardError("Worker crash requires reconciliation")
            if worker is None:
                try:
                    worker=self._spawn(actor,account,sender,port,queue)
                except (SupervisorGuardError, OSError, ValueError):
                    # A launch failure must not become a repeated spawn loop
                    # driven by an HTTP caller; never auto-retry a failed
                    # worker lifecycle transition.
                    self.quarantined.add(account)
                    raise
            try:
                ping=worker.command("ping")
                snap=worker.command("snapshot")
                if (snap.get("physical_port")!=port
                        or snap.get("physical_in_flight") is None
                        or ping.get("pid")!=worker.proc.pid):
                    raise SupervisorGuardError("Physical queue endpoint changed")
                fresh_sender,fresh_port,_=self._identity(actor,account)
                if (fresh_sender,fresh_port)!=(sender,port):
                    raise SupervisorGuardError("Account was revoked during audit")
            except (SupervisorGuardError,HUB.MailHubRegistryError):
                self.quarantined.add(account)
                self.workers.pop(account,None)
                _close(worker.proc)
                raise
            return {
                "ok":True,"account_id":account,
                "scope":"owner_scoped_isolated_readonly_process",
                "worker_pid":worker.proc.pid,
                "per_account_process_verified":True,
                "current_physical_mail_port":port,
                "legacy_queue_jobs":snap["physical_queue_jobs"],
                "legacy_in_flight":snap["physical_in_flight"],
                "future_private_queue":snap["future_queue"],
                "history_exact_matches":snap["historical_exact_matches"],
                "formal_mailbox_enabled":snap["formal_mailbox_enabled"],
                "future_keychain_metadata_status":
                    snap["future_keychain_metadata_status"],
                "future_smtp_commissioned":False,
                "smtp_admission_blocker_count":
                    snap["future_smtp_release_blocker_count"],
                "migration_blocker_count":len(snap["blockers"]),
                "verified_against_fresh_owner":True,
                "requires_physical_sender_cutover":True,
                "credential_loaded":False,"smtp_calls":0,
                "imap_calls":0,"queue_writes":0,"can_send":False,
                "physical_services_consolidated":False,
            }

    def invalidate_owned_account(self,actor:str,account:str)->bool:
        """Revoke an already-started child when its *own* owner loses access.

        Authentication must have succeeded in the caller before using this.
        A different actor cannot use failed owner lookup to kill another
        employee's worker. No persistent queue or CRM writes.
        """
        with self.lock:
            current=self.workers.get(account)
            if current is None or current.actor!=actor:
                return False
            self.quarantined.add(account)
            self.workers.pop(account,None)
            _close(current.proc)
            return True

    def close_idle(self,*,idle_seconds:float=60)->int:
        """Explicit local hygiene; no HTTP action or scheduled worker loop.

        Stops idle audit workers only. They may be started later by a new
        separately commissioned owner GET. Crashes/unknown replies are
        quarantined rather than restarted; this function does not reset.
        """
        if idle_seconds<0:
            raise SupervisorGuardError("Negative idle cutoff")
        reaped=0
        with self.lock:
            for account,current in list(self.workers.items()):
                if current.proc.poll() is not None:
                    self.quarantined.add(account)
                    self.workers.pop(account,None)
                    _close(current.proc)
                    reaped+=1
                elif time.monotonic()-current.last_used>=idle_seconds:
                    self.workers.pop(account,None)
                    _close(current.proc)
                    reaped+=1
        return reaped

    def close_all(self):
        with self.lock:
            for worker in self.workers.values():
                _close(worker.proc)
            self.workers.clear()

    def reset_after_out_of_band_reconciliation(self,account:str,*,test_only=False):
        """No public HTTP reset. Explicit operator action after forensic audit.

        Only test fixtures may exercise reset in M726; production remains
        quarantined until an audited future release implements real recovery.
        """
        if not test_only or self.fixture is None:
            raise SupervisorGuardError("Production worker quarantine is sticky")
        with self.lock:
            worker=self.workers.pop(account,None)
            if worker:_close(worker.proc)
            self.quarantined.discard(account)


PRODUCTION_POOL=AuditSupervisor()
