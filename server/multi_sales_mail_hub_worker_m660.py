"""One MAILBOX per OS process: offline durable scheduling rehearsal only.

No real SMTP, IMAP, Keychain or external network imports. This worker is
NOT the production mail sender. It exercises the critical future worker
boundary: immutable identity, isolated SQLite, per-account approvals still
needed, idempotent scheduling, cancellation, crash/restart and due claims.

Always fail closed outside explicit synthetic mode and example.test identities.
The old 4192 and Iris 4193 email engines are not imported or changed.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

import multi_sales_mailbox_ipc_auth as IPC
import multi_sales_mailbox_child_keychain as CHILD_KEYS
import multi_sales_mailbox_readonly_worker as READONLY
import multi_sales_mailbox_imap_readonly as READONLY_IMAP
import multi_sales_mailbox_server_vault as SERVER_VAULT
import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as RUNTIME
import multi_sales_mail_hub_transport_m661 as TRANSPORT
import multi_sales_mail_hub_preflight_m661 as PREFLIGHT
import multi_sales_mail_hub_probe_policy_m662 as PROBE_POLICY
import multi_sales_mail_hub_handoff_m663 as HANDOFF
import multi_sales_mail_hub_protocol_m664 as PROTOCOL
import multi_sales_mail_hub_ledger_m664 as LEDGER
import multi_sales_mail_hub_keys_m665 as KEYS
import multi_sales_mail_hub_pilot_m666 as PILOT
import multi_sales_mail_hub_boundary_m667 as BOUNDARY
import multi_sales_mail_hub_evidence_m669 as EVIDENCE

JOB_ID=re.compile(r"EML-FICT-[A-Za-z0-9_-]{1,70}\Z")
COMMANDS=frozenset({"ping","enqueue_preview","observe_due","cancel_preview",
                    "list_preview","probe_transport","approval_preflight",
                    "handoff_preflight","receipt_reconcile",
                    "signed_handoff","signed_handoff_v2","pilot_readiness",
                    "boundary_attempt","boundary_status",
                    "evidence_capture_mock","evidence_status_mock","readonly_probe_mock","readonly_imap_mock","readonly_vault_imap_mock","stop"})
FORBIDDEN_ENV=("MAIL_PASS","MAIL_USER","QUEUE_DB","SMTP_HOST","IMAP_HOST",
               "CRM_PERSONAL_ENQUEUE_RELEASE_ENABLED",
               "IRIS_PRIVATE_ENQUEUE_RELEASE_ENABLED")


class WorkerIsolationError(ValueError):
    pass


def _fake_sender(sender:str)->bool:
    return bool(sender.endswith("@example.test") and sender.count("@")==1)


def _identity(database:Path, spec:RUNTIME.RuntimeSpec):
    owner=HUB.inspect_readonly(database,spec.owner_user_id,spec.account_id)
    if not _fake_sender(owner["mailbox_id"]):
        raise WorkerIsolationError("Only fictional sender allowed")
    expected=RUNTIME.spec_for(owner,spec.control_path.parent.parent.parent)
    if expected != spec:
        raise WorkerIsolationError("Synthetic mailbox owner or sender changed")
    if RUNTIME._read_control(spec)!="provisioned_inactive":
        raise WorkerIsolationError("Durable mailbox identity is missing")


def _verify_test_gate(spec:RUNTIME.RuntimeSpec,database:Path):
    if os.environ.get("CRM_TEST_MODE")!="1":
        raise WorkerIsolationError("Synthetic worker forbidden outside test mode")
    if any(os.environ.get(k) for k in FORBIDDEN_ENV):
        raise WorkerIsolationError("Inherited real transport environment forbidden")
    if not _fake_sender(spec.sender):
        raise WorkerIsolationError("Real employee mailbox is forbidden in rehearsal")
    import tempfile
    tmp=Path(tempfile.gettempdir()).resolve()
    for path in (database,spec.control_path,spec.queue_path):
        if tmp not in path.resolve().parents:
            raise WorkerIsolationError("Rehearsal must be confined to temp files")
    if (spec.queue_path.name!=RUNTIME.QUEUE_FILE
        or spec.control_path.name!=RUNTIME.METADATA
        or spec.queue_path.parent!=spec.control_path.parent
        or spec.queue_path.parent.name!=spec.slot
        or spec.queue_path.parent.parent.name!=RUNTIME.ROOT_NAME):
        raise WorkerIsolationError("Queue path is not the bound account namespace")
    if RUNTIME._unsafe_path(spec.queue_path):
        raise WorkerIsolationError("Unsafe queue symlink")
    _identity(database,spec)


def _open_queue(spec:RUNTIME.RuntimeSpec):
    if RUNTIME._unsafe_path(spec.queue_path):
        raise WorkerIsolationError("Unsafe queue storage")
    conn=sqlite3.connect(spec.queue_path,timeout=10,isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""CREATE TABLE IF NOT EXISTS synthetic_jobs(
            account_slot TEXT NOT NULL,external_id TEXT NOT NULL,
            send_at TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN
                ('queued','observed_no_smtp','cancelled')),
            PRIMARY KEY(account_slot,external_id))""")
        # No other account's row is allowed even in this private queue.
        stray=conn.execute("SELECT COUNT(*) FROM synthetic_jobs WHERE account_slot<>?",
                           (spec.slot,)).fetchone()[0]
        if stray:
            raise WorkerIsolationError("Cross-account queue contamination")
        LEDGER.install_synthetic_queue(conn,spec)
        conn.execute(BOUNDARY.SCHEMA)
        conn.commit()
        os.chmod(spec.queue_path,0o600)
    except BaseException:
        conn.rollback()
        conn.close()
        raise
    return conn


def _date(raw):
    if not isinstance(raw,str) or len(raw)!=19:
        raise WorkerIsolationError("Expected fixed ISO local timestamp")
    try:dt=datetime.strptime(raw,"%Y-%m-%dT%H:%M:%S")
    except ValueError as exc:raise WorkerIsolationError("Invalid schedule") from exc
    if dt.strftime("%Y-%m-%dT%H:%M:%S")!=raw:
        raise WorkerIsolationError("Unnormalized schedule")
    return raw


def _job_id(value):
    if not isinstance(value,str) or not JOB_ID.fullmatch(value):
        raise WorkerIsolationError("Only fictional job references allowed")
    return value


def dispatch(conn:sqlite3.Connection,spec:RUNTIME.RuntimeSpec,data:dict,
             *,crm_database:Path|None=None)->dict:
    if not isinstance(data,dict) or data.get("action") not in COMMANDS:
        raise WorkerIsolationError("Unknown or real transport action forbidden")
    action=data["action"]
    if action=="stop":
        return {"ok":True,"stopping":True,"send_enabled":False}
    if action=="ping":
        return {"ok":True,"pid":os.getpid(),"slot":spec.slot,
                "sender":spec.sender,"send_enabled":False,
                "imap_enabled":False,"scheduler":"offline_rehearsal"}
    if action=="readonly_vault_imap_mock":
        # Synthetic signed IPC -> CRM server vault provider -> read-only IMAP.
        # The production vault and network are never opened in this path.
        from unittest.mock import patch
        with patch.object(SERVER_VAULT.SETTINGS,"resolve_owner_spec",return_value=spec),\
             patch.object(SERVER_VAULT.SETTINGS,"_load",return_value={"sealed":"fake"}),\
             patch.object(SERVER_VAULT.SETTINGS,"_aad",return_value=b"synthetic-aad"):
            password=SERVER_VAULT.load_for_worker(
                database if crm_database is None else crm_database,
                spec.queue_path.parent,spec.owner_user_id,spec.account_id,
                spec,enabled=True,reader=lambda record,aad:"fake-server-vault-secret")
        class FakeIMAP:
            def login(self,user,secret):
                if user!=spec.sender or secret!="fake-server-vault-secret":
                    raise READONLY_IMAP.ReadonlyIMAPDenied("Credential mismatch")
                return ("OK",[])
            def select(self,folder,readonly=False):
                if folder!="INBOX" or readonly is not True:
                    raise READONLY_IMAP.ReadonlyIMAPDenied("Write operation")
                return ("OK",[b"2"])
            def search(self,*args):return ("OK",[b"1 2"])
            def logout(self):pass
        result=READONLY_IMAP.AccountReadonlyIMAP(
            spec,password,enabled=True,factory=lambda *a,**k:FakeIMAP()).status()
        return dict(result,real_network_used=False,
                    credential_source="crm_vault_mock",imap_mode="mock_only",
                    pid=os.getpid())
    if action=="readonly_imap_mock":
        # Signed IPC -> child-scoped IMAP transport -> injected fake socket.
        # Real IMAP and Keychain remain prohibited.
        class FakeIMAP:
            def login(self,user,password):
                if user!=spec.sender or password!="fake-child-imap":
                    raise READONLY_IMAP.ReadonlyIMAPDenied("Wrong synthetic identity")
                return ("OK",[])
            def select(self,folder,readonly=False):
                if folder!="INBOX" or readonly is not True:
                    raise READONLY_IMAP.ReadonlyIMAPDenied("Write attempt")
                return ("OK",[b"2"])
            def search(self,*args):return ("OK",[b"1 2"])
            def logout(self):pass
        return dict(READONLY_IMAP.AccountReadonlyIMAP(
            spec,"fake-child-imap",enabled=True,
            factory=lambda *a,**k:FakeIMAP()).status(),
            real_network_used=False,imap_mode="mock_only",pid=os.getpid())
    if action=="readonly_probe_mock":
        # Synthetic child-only Keychain lookup and read-only operation.
        # No real Keychain, socket or IMAP imports.
        from types import SimpleNamespace
        from unittest.mock import patch
        scope=CHILD_KEYS.ChildCredentialScope(
            spec.account_id,spec.owner_user_id,spec.sender,spec.slot)
        def fake_security(argv,**kwargs):
            if argv[3]!=spec.keychain_service or argv[5]!=spec.sender:
                raise CHILD_KEYS.ChildCredentialDenied("Synthetic scope mismatch")
            return SimpleNamespace(returncode=0,stdout="synthetic-child-only-secret\n")
        with patch.dict(os.environ,{"LANJING_4193_CHILD_KEYCHAIN_READ_ENABLED":"1"}):
            secret=CHILD_KEYS.read_child_credential(
                spec,scope,enabled=True,runner=fake_security)
        if not secret:
            raise WorkerIsolationError("Synthetic credential unavailable")
        service=SimpleNamespace(imap_status_result=lambda: {
            "ok":True,"account_id":spec.account_id,"slot":spec.slot,
            "sender":spec.sender,"pid":os.getpid(),
            "credential_checked_in_child":True,"imap_mode":"mock_only",
            "real_network_used":False,"send_enabled":False})
        return READONLY.ReadonlyMailboxOperations(spec,service).call("health")
    if action=="probe_transport":
        # The only available connector is a pure in-memory mock; there is no
        # socket, SMTP sendmail, Keychain access, or process-global MAIL_USER.
        fake=TRANSPORT.synthetic_record(spec)
        records={spec.slot:fake}
        provider=TRANSPORT.FakeCredentialProvider(records)
        factory=TRANSPORT.FakeConnectionFactory(records)
        result=PROBE_POLICY.report_synthetic(spec,provider,factory)
        return {"ok":result.checked,"account_id":result.account_id,
                "slot":result.runtime_slot,"process_pid":os.getpid(),
                "smtp_authenticated":result.smtp_ready,
                "imap_authenticated":result.imap_ready,
                "transport":"mock_only","real_network_used":False,
                "smtp_messages_sent":0,"send_enabled":False,
                "credential_scope":"immutable_per_account",
                "real_server_authenticated":False}
    if action=="approval_preflight":
        if crm_database is None:
            raise WorkerIsolationError("Formal approval ledger not bound")
        approved=PREFLIGHT.inspect_readonly(
            crm_database,spec,data.get("external_id"),
            data.get("expected_hash"))
        return approved
    if action=="handoff_preflight":
        if crm_database is None:
            raise WorkerIsolationError("Formal CRM handoff ledger not bound")
        return HANDOFF.verify_readonly(
            crm_database,spec,data.get("external_id"),
            data.get("expected_hash"),data.get("send_at_beijing"))
    if action=="receipt_reconcile":
        if crm_database is None:
            raise WorkerIsolationError("Formal CRM receipt ledger not bound")
        with sqlite3.connect(
              crm_database.resolve().as_uri()+"?mode=ro",
              uri=True,timeout=5) as source:
            source.row_factory=sqlite3.Row
            source.execute("PRAGMA query_only=ON")
            return HANDOFF.reconcile_receipt(
                source,spec,data.get("external_id"),
                data.get("expected_hash"),data.get("receipt"))
    if action=="signed_handoff":
        if crm_database is None:
            raise WorkerIsolationError("Formal CRM ledger not bound")
        return LEDGER.handle(conn,spec,crm_database,data.get("signed"))
    if action=="signed_handoff_v2":
        if crm_database is None:
            raise WorkerIsolationError("Formal CRM ledger not bound")
        keyring=KEYS.fixture_keyring(spec)
        inner=keyring.verify(data.get("assertion"),"request",
                             new_operation=True)
        signed=inner.get("m664")
        if not isinstance(signed,dict):
            raise WorkerIsolationError("Inner immutable request missing")
        result=LEDGER.handle(conn,spec,crm_database,signed)
        return keyring.sign("receipt",{"m664":result})
    if action=="pilot_readiness":
        if crm_database is None:
            raise WorkerIsolationError("Formal CRM registry not bound")
        return PILOT.assess_readonly(crm_database,spec)
    if action=="boundary_attempt":
        if crm_database is None:
            raise WorkerIsolationError("Formal CRM ledger not bound")
        return BOUNDARY.simulate_boundary(
            spec,crm_database,data.get("assertion"),
            data.get("encoded_mime"),data.get("envelope_from"),
            data.get("envelope_to"))
    if action=="boundary_status":
        return BOUNDARY.status_readonly(spec,data.get("external_id"))
    if action=="evidence_capture_mock":
        if crm_database is None:
            raise WorkerIsolationError("Frozen CRM permit ledger not bound")
        return EVIDENCE.simulate_worker_capture(
            spec,crm_database,data.get("external_id"),
            data.get("scenario"))
    if action=="evidence_status_mock":
        if crm_database is None:
            raise WorkerIsolationError("Frozen CRM permit ledger not bound")
        return EVIDENCE.inspect_readonly(
            spec,crm_database,data.get("external_id"))
    if action=="enqueue_preview":
        eid=_job_id(data.get("external_id"))
        when=_date(data.get("send_at"))
        conn.execute("BEGIN IMMEDIATE")
        try:
            row=conn.execute("""SELECT send_at,state FROM synthetic_jobs
                WHERE account_slot=? AND external_id=?""",
                (spec.slot,eid)).fetchone()
            if row:
                if row!=(when,"queued"):
                    raise WorkerIsolationError("Immutable job conflict")
                replay=True
            else:
                conn.execute("""INSERT INTO synthetic_jobs VALUES(?,?,?,'queued')""",
                             (spec.slot,eid,when))
                replay=False
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        return {"ok":True,"state":"queued","replay":replay,
                "smtp_called":False}
    if action=="cancel_preview":
        eid=_job_id(data.get("external_id"))
        conn.execute("BEGIN IMMEDIATE")
        try:
            change=conn.execute("""UPDATE synthetic_jobs SET state='cancelled'
                WHERE account_slot=? AND external_id=? AND state='queued'""",
                (spec.slot,eid)).rowcount
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        return {"ok":True,"cancelled":bool(change),"smtp_called":False}
    if action=="observe_due":
        now=_date(data.get("now"))
        conn.execute("BEGIN IMMEDIATE")
        try:
            due=conn.execute("""SELECT external_id FROM synthetic_jobs
                 WHERE account_slot=? AND state='queued' AND send_at<=?
                 ORDER BY send_at,external_id LIMIT 50""",
                 (spec.slot,now)).fetchall()
            for (eid,) in due:
                conn.execute("""UPDATE synthetic_jobs
                    SET state='observed_no_smtp' WHERE account_slot=?
                    AND external_id=? AND state='queued'""",(spec.slot,eid))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        return {"ok":True,"observed":len(due),"smtp_called":False,
                "sent":0,"retry_attempted":False}
    if action=="list_preview":
        rows=conn.execute("""SELECT state,count(*) FROM synthetic_jobs
            WHERE account_slot=? GROUP BY state""",(spec.slot,)).fetchall()
        return {"ok":True,"counts":dict(rows),"send_enabled":False}
    raise WorkerIsolationError("Unsupported request")


def serve(spec:RUNTIME.RuntimeSpec,database:Path):
    _verify_test_gate(spec,database)
    with _open_queue(spec) as conn:
        # The parent supplies an ephemeral key on the private stdin pipe.
        # This is synthetic IPC only; no production trust is derived from it.
        bootstrap=json.loads(sys.stdin.readline())
        if set(bootstrap)!={'ipc_bootstrap_key'}:
            raise WorkerIsolationError('Missing private IPC bootstrap')
        try:ipc_key=bytes.fromhex(bootstrap['ipc_bootstrap_key'])
        except (ValueError,TypeError):raise WorkerIsolationError('Invalid IPC bootstrap') from None
        if len(ipc_key)!=32:raise WorkerIsolationError('Invalid IPC key length')
        identity={'account_id':spec.account_id,'owner':spec.owner_user_id,'slot':spec.slot}
        seen=set()
        print(json.dumps({"ok":True,"ready":True,"slot":spec.slot,
                          "sender":spec.sender,"pid":os.getpid(),
                          "send_enabled":False}),flush=True)
        for line in sys.stdin:
            try:
                if len(line)>8192:
                    raise WorkerIsolationError("Excessive request size")
                envelope=json.loads(line)
                request=IPC.verify(ipc_key,identity,envelope,seen)
                # Never trust a stale cached authorization between requests.
                _identity(database,spec)
                response=dispatch(conn,spec,request,crm_database=database)
            except (WorkerIsolationError,HUB.MailHubRegistryError,
                    RUNTIME.RuntimeIsolationError,sqlite3.Error,
                    TRANSPORT.TransportIsolationError,PREFLIGHT.PreflightError,
                    PROBE_POLICY.ProbePolicyError,
                    HANDOFF.HandoffProofError,
                    PROTOCOL.ProtocolError,LEDGER.HandoffLedgerError,
                    KEYS.KeyIsolationError,
                    PILOT.PilotGateError,
                    BOUNDARY.BoundaryIsolationError,
                    EVIDENCE.EvidenceError,
                    READONLY_IMAP.ReadonlyIMAPDenied,
                    SERVER_VAULT.ServerCredentialDenied,
                    TypeError,ValueError,AttributeError,KeyError):
                response={"ok":False,"status":"forbidden_or_conflict"}
            # Even rejected envelopes receive a signed receipt; the parent
            # matches its request nonce and rejects unrelated responses.
            request_nonce=envelope.get('nonce','') if isinstance(locals().get('envelope'),dict) else ''
            receipt=IPC.sign(ipc_key,identity,{'request_nonce':request_nonce,'result':response})
            print(json.dumps(receipt,separators=(",",":")),flush=True)
            envelope=None
            if response.get("stopping"):
                break


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--synthetic",action="store_true")
    parser.add_argument("--crm-db",required=True)
    parser.add_argument("--account-id",required=True)
    parser.add_argument("--owner-user-id",required=True)
    parser.add_argument("--runtime-root",required=True)
    args=parser.parse_args()
    if not args.synthetic or os.environ.get("CRM_TEST_MODE")!="1":
        raise SystemExit("No real mailbox workers are commissioned")
    data=HUB.inspect_readonly(Path(args.crm_db),args.owner_user_id,args.account_id)
    spec=RUNTIME.spec_for(data,Path(args.runtime_root))
    try:serve(spec,Path(args.crm_db))
    except (WorkerIsolationError,HUB.MailHubRegistryError,
            RUNTIME.RuntimeIsolationError,sqlite3.Error):
        raise SystemExit("Synthetic worker refused unsafe configuration")


if __name__=="__main__":
    main()
