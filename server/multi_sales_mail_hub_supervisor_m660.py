"""4193 multi-mailbox process isolation supervisor (synthetic-only M6-60).

Each account is served by a *different OS subprocess* with no shared SMTP
connection, scheduler, queue or environment. Production spawning is disabled;
the M6-59/legacy Iris production API remains read-only and unchanged.
"""
from __future__ import annotations

import json
import secrets
import os
import select
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as RUNTIME
import multi_sales_mailbox_child_bootstrap as CHILD_BOOTSTRAP
import multi_sales_mailbox_ipc_auth as IPC

WORKER=Path(__file__).with_name("multi_sales_mail_hub_worker_m660.py")


class SupervisorError(RuntimeError):
    pass


def _check_fixture(database:Path,runtime_root:Path):
    if os.environ.get("CRM_TEST_MODE")!="1":
        raise SupervisorError("Production multi-mailbox worker spawn not enabled")
    tmp=Path(tempfile.gettempdir()).resolve()
    for path in (database,runtime_root):
        if tmp not in Path(path).resolve().parents:
            raise SupervisorError("Synthetic worker must use temporary fixtures")


class OfflineWorker:
    def __init__(self,process,slot:str,owner_user_id:str,account_id:str,ipc_key:bytes):
        self.process=process
        self.slot=slot
        self.owner_user_id=owner_user_id
        self.account_id=account_id
        self.lock=threading.Lock()
        self.ipc_key=ipc_key
        self.ipc_identity={'account_id':account_id,'owner':owner_user_id,'slot':slot}
        self.receipts_seen=set()
        self.quarantined=False

    def call(self,payload:dict,timeout=5)->dict:
        with self.lock:
            if self.quarantined:
                raise SupervisorError("Mailbox worker quarantined; reconcile before retry")
            if self.process.poll() is not None:
                raise SupervisorError("Mailbox worker terminated; reconcile before retry")
            envelope=IPC.sign(self.ipc_key,self.ipc_identity,payload)
            line=json.dumps(envelope,sort_keys=True,separators=(",",":"))
            if len(line)>2048:
                raise SupervisorError("Oversized command")
            try:
                self.process.stdin.write(line+"\n")
                self.process.stdin.flush()
                ready,_,_=select.select([self.process.stdout],[],[],timeout)
                if not ready:
                    self.quarantined=True
                    raise SupervisorError("Mailbox worker timed out; no blind replay")
                result=json.loads(self.process.stdout.readline())
                try:
                    verified=IPC.verify(self.ipc_key,self.ipc_identity,result,self.receipts_seen)
                except IPC.IPCDenied as exc:
                    self.quarantined=True
                    raise SupervisorError('Unsigned or mismatched worker receipt') from exc
                if verified.get('request_nonce')!=envelope['nonce']:
                    self.quarantined=True
                    raise SupervisorError('Worker receipt belongs to another request')
                return verified['result']
            except (OSError,ValueError,BrokenPipeError) as exc:
                raise SupervisorError("Unknown worker response; reconcile first") from exc

    def close(self):
        if self.process.poll() is None:
            try:self.call({"action":"stop"},timeout=1.5)
            except SupervisorError:pass
            if self.process.poll() is None:
                self.process.terminate()
            try:self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=3)
        for stream in (self.process.stdin,self.process.stdout,self.process.stderr):
            if stream:stream.close()


class SyntheticMailboxSupervisor:
    def __init__(self,database:Path,runtime_root:Path):
        _check_fixture(database,runtime_root)
        self.database=Path(database).resolve()
        self.runtime_root=Path(runtime_root).resolve()
        self.workers:dict[str,OfflineWorker]={}
        self.lock=threading.RLock()

    def start(self,actor:str,account_id:str)->dict:
        _check_fixture(self.database,self.runtime_root)
        account=HUB.inspect_readonly(self.database,actor,account_id)
        spec=RUNTIME.spec_for(account,self.runtime_root)
        if not spec.sender.endswith("@example.test"):
            raise SupervisorError("Real mailboxes cannot start rehearsal workers")
        if RUNTIME._read_control(spec)!="provisioned_inactive":
            raise SupervisorError("Synthetic account control not provisioned")
        with self.lock:
            existing=self.workers.get(spec.slot)
            if existing and existing.process.poll() is None:
                raise SupervisorError("Duplicate mailbox worker prohibited")
            if existing:
                # A crashed child must not retain pipes or a stale process
                # handle when the same mailbox is explicitly reconciled.
                existing.close()
                self.workers.pop(spec.slot,None)
            # Process environment has NO real SMTP/IMAP credentials or
            # inherited CRM release toggles; never use shell=True.
            env=CHILD_BOOTSTRAP.sanitized_parent_environment()
            env.update({"CRM_TEST_MODE":"1","TMPDIR":tempfile.gettempdir()})
            args=CHILD_BOOTSTRAP.synthetic_child_command(
                spec,self.database,self.runtime_root,sys.executable,WORKER)
            process=subprocess.Popen(args,stdin=subprocess.PIPE,
                  stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                  text=True,bufsize=1,env=env)
            ipc_key=secrets.token_bytes(32)
            # Secret goes through the already-open private stdin pipe, never argv/env.
            process.stdin.write(json.dumps({'ipc_bootstrap_key':ipc_key.hex()})+'\n')
            process.stdin.flush()
            ready,_,_=select.select([process.stdout],[],[],8)
            if not ready:
                process.kill();process.wait(timeout=5)
                raise SupervisorError("Mailbox worker failed startup")
            try:status=json.loads(process.stdout.readline())
            except (ValueError,OSError):
                process.kill();process.wait(timeout=5)
                raise SupervisorError("Invalid worker startup response")
            if (status.get("ok") is not True or status.get("slot")!=spec.slot
                    or status.get("sender")!=spec.sender
                    or status.get("send_enabled") is not False):
                process.kill();process.wait(timeout=5)
                raise SupervisorError("Worker identity mismatch")
            worker=OfflineWorker(process,spec.slot,spec.owner_user_id,spec.account_id,ipc_key)
            self.workers[spec.slot]=worker
            return {"ok":True,"slot":spec.slot,"pid":process.pid,
                    "send_enabled":False}

    def request(self,actor:str,account_id:str,payload:dict)->dict:
        _check_fixture(self.database,self.runtime_root)
        data=HUB.inspect_readonly(self.database,actor,account_id)
        spec=RUNTIME.spec_for(data,self.runtime_root)
        with self.lock:worker=self.workers.get(spec.slot)
        if worker is None:
            raise SupervisorError("Mailbox worker not active")
        if payload.get("action") not in (
            "ping","enqueue_preview","observe_due","cancel_preview",
            "list_preview","probe_transport","approval_preflight",
            "handoff_preflight","receipt_reconcile","signed_handoff",
            "signed_handoff_v2","pilot_readiness",
            "boundary_attempt","boundary_status",
            "evidence_capture_mock","evidence_status_mock","readonly_probe_mock","readonly_imap_mock","readonly_vault_imap_mock"):
            raise SupervisorError("SMTP, IMAP, send and dynamic worker actions prohibited")
        return worker.call(payload)

    def stop(self,actor:str,account_id:str):
        # Shutdown must still work AFTER CRM owner suspension. Use the
        # immutable worker identity bound at startup, never reauthorize a
        # retired sender merely to terminate its existing process.
        with self.lock:
            matching=[slot for slot,w in self.workers.items()
                      if w.owner_user_id==actor and w.account_id==account_id]
            if len(matching)>1:
                raise SupervisorError("Duplicate worker identity")
            worker=self.workers.pop(matching[0],None) if matching else None
        if worker:worker.close()

    def close_all(self):
        with self.lock:
            workers=list(self.workers.values())
            self.workers.clear()
        for worker in workers:worker.close()
