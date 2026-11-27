"""M725 actual-account OS process isolation, strictly audit-only.

Unlike M660's simulated example.test worker, this process can verify the
existing Alex and Iris production mailbox identities, legacy queue, future
private queue and frozen approval intent. It has NO SMTP/IMAP, no Keychain
lookup, no SQLite write, no enqueue/claim/cancel/retry or mail body output.

Never confuse this milestone with enabling a new real sender. M725 is a
per-account audit worker; its sole effect is JSON on a private stdio pipe.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path

import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_outbound_m723 as OUTBOUND
import multi_sales_mail_hub_smtp_contract_m728 as SMTP_CONTRACT
import multi_sales_mail_hub_admission_m729 as ADMISSION
import multi_sales_mail_hub_commission_preflight_m730 as COMMISSION

ROOT=Path(__file__).resolve().parents[1]
CRM=ROOT/"server/data/lanjing_crm.db"
RUNTIME=ROOT/"runtime"
PRODUCTION={
    "mail_alex_lanjing":("alex@lanjingchemical.com",4192),
    "mail_a6e786a997ce430bb9f5":("iris@lanjingchemical.com",4193),
}
ALLOWED=frozenset(("ping","snapshot","approval_probe","stop"))
FORBIDDEN_AMBIENT=frozenset((
    "MAIL_PASS","MAIL_USER","QUEUE_DB","SMTP_HOST","IMAP_HOST",
    "CRM_PERSONAL_ENQUEUE_RELEASE_ENABLED",
    "IRIS_PRIVATE_ENQUEUE_RELEASE_ENABLED",
    "LANJING_MAILHUB_M670_SMTP_RELEASE_ENABLED",
))
FORBIDDEN_PREFIXES=("MAIL_","SMTP_","IMAP_")
EMAIL_ID=re.compile(r"EML-[A-Za-z0-9_-]{1,96}\Z")


class WorkerGuardError(ValueError):
    pass


def _transport_env_present()->bool:
    return (any(os.environ.get(k) for k in FORBIDDEN_AMBIENT)
            or any(value and name.upper().startswith(FORBIDDEN_PREFIXES)
                   for name,value in os.environ.items()))


def _ro_database(path:Path):
    if path.is_symlink() or not path.is_file():
        raise WorkerGuardError("Formal CRM path unavailable")
    db=sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=5)
    db.row_factory=sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    return db


def _owner(db:Path,account_id:str)->tuple[str,str]:
    with closing(_ro_database(db)) as c:
        rows=c.execute(
            """SELECT b.user_id,c.address_normalized FROM channel_accounts c
               JOIN user_channel_bindings b ON b.account_id=c.id
               JOIN crm_users u ON u.id=b.user_id
               WHERE c.id=? AND c.company_id='LANJING' AND c.channel='email'
                 AND b.active=1 AND b.permission='owner'
                 AND u.status='active' AND u.role IN ('sales','admin')""",
            (account_id,)).fetchall()
        if len(rows)!=1:
            raise WorkerGuardError("Formal mailbox owner is not unique")
        actor,sender=rows[0]
        state=HUB._mailbox(c,actor,account_id)
        if state["email"]!=sender:
            raise WorkerGuardError("Formal sender identity changed")
    return actor,sender


def _immutable_approval(db:Path,actor:str,account:str,email_id:str,
                        physical_queue:Path)->dict:
    """Cross-check existing CRM intent and physical queue, never grant SMTP.

    We deliberately DO NOT claim an approval alone is a complete physical
    MIME/attachment/sending-hour proof; real SMTP requires additional future
    gated implementation and an atomic reservation protocol.
    """
    if not isinstance(email_id,str) or not EMAIL_ID.fullmatch(email_id):
        raise WorkerGuardError("Malformed frozen CRM email ID")
    with closing(_ro_database(db)) as c:
        row=c.execute(
            """SELECT e.status,e.approval_status,e.approved_content_hash,
                      e.content_hash,e.approved_by,e.approved_at,
                      e.send_at_beijing,e.mailbox_account_id,
                      e.sales_owner_user_id,
                      cust.owner_user_id AS customer_owner,
                      cust.excluded,cust.merged_into
               FROM email_outbox e
               JOIN customers cust ON cust.id=e.customer_id
               WHERE e.id=?""",(email_id,)).fetchone()
        intents=c.execute(
            """SELECT state,mailbox_account_id,sales_owner_user_id,
                      approved_content_hash,send_at_beijing,remote_msgid
               FROM personal_email_handoff_intents WHERE email_id=? LIMIT 2""",
            (email_id,)).fetchall()
        accepted=False
        if row is not None and len(intents)==1:
            h=intents[0]
            accepted=bool(
                row["status"]=="approved"
                and row["approval_status"]=="approved"
                and row["approved_by"] and row["approved_at"]
                and row["approved_content_hash"]
                and re.fullmatch(
                    r"[0-9a-fA-F]{64}",row["approved_content_hash"])
                and row["content_hash"]==row["approved_content_hash"]
                and row["mailbox_account_id"]==account
                and row["sales_owner_user_id"]==actor
                and row["customer_owner"]==actor
                and not row["excluded"] and not row["merged_into"]
                and h["state"]=="in_flight"
                and not h["remote_msgid"]
                and h["mailbox_account_id"]==account
                and h["sales_owner_user_id"]==actor
                and h["approved_content_hash"]==row["approved_content_hash"]
                and h["send_at_beijing"]==row["send_at_beijing"]
            )
    if physical_queue.is_symlink() or not physical_queue.is_file():
        raise WorkerGuardError("Physical queue evidence unavailable")
    with closing(sqlite3.connect(
            physical_queue.resolve().as_uri()+"?mode=ro",
            uri=True,timeout=5)) as q:
        q.execute("PRAGMA query_only=ON")
        existing=q.execute(
            "SELECT COUNT(*) FROM outbox WHERE external_id=?",
            (email_id,)).fetchone()[0]
    return {
        "ok":True,"account_id":account,
        "formal_immutable_approval_intent_consistent":bool(accepted),
        "physical_queue_already_has_job":bool(existing),
        "physical_queue_job_count":min(int(existing),2),
        "requires_physical_mime_and_current_policy":True,
        "requires_independent_human_approval_attestation":True,
        "requires_atomic_submission_guard":True,
        "safe_to_auto_retry":False,
        "would_send":False,"can_send":False,"smtp_calls":0,
        "customer_or_recipient_details_exposed":False,
    }


class AccountWorker:
    def __init__(self,db:Path,runtime:Path,account:str,actor:str,sender:str,
                 queue_map:dict,*,synthetic:bool):
        self.db=db
        self.runtime=runtime
        self.account=account
        self.actor=actor
        self.sender=sender
        self.queue_map=queue_map
        self.synthetic=synthetic

    def _prove(self):
        if _transport_env_present():
            raise WorkerGuardError("Transport credential or sender env inherited")
        actor,sender=_owner(self.db,self.account)
        if actor!=self.actor or sender!=self.sender:
            raise WorkerGuardError("Mailbox owner changed")
        entry=self.queue_map.get(sender)
        if entry is None:
            raise WorkerGuardError("Physical queue identity missing")
        report=OUTBOUND.inspect_readonly(
            self.db,self.actor,self.account,self.runtime,
            queue_map=self.queue_map)
        if report["owner_user_id"]!=self.actor or report["mailbox_id"]!=self.sender:
            raise WorkerGuardError("Worker account report mismatch")
        identity=SMTP_CONTRACT.inspect_one_readonly(
            self.db,self.runtime,self.actor,self.account,
            physical_map=self.queue_map)
        if (identity["can_send"] is not False
                or identity["credential_loaded"] is not False
                or identity["account_id"]!=self.account
                or identity["original_physical_port"]!=
                   report["existing_physical_port"]):
            raise WorkerGuardError("Isolated SMTP account identity mismatch")
        return report

    def dispatch(self,request:dict)->dict:
        if (not isinstance(request,dict)
                or request.get("op") not in ALLOWED
                or request.get("account_id")!=self.account
                or set(request)-{"op","account_id","email_id"}):
            raise WorkerGuardError("Unrecognized process command")
        op=request["op"]
        if op=="approval_probe":
            if set(request)!={"op","account_id","email_id"}:
                raise WorkerGuardError("Approval proof must have exact fields")
        elif set(request)!={"op","account_id"}:
            raise WorkerGuardError("No extra fields accepted")
        status=self._prove()     # re-check owner and queue on EVERY command
        if op=="stop":
            return {"ok":True,"stopping":True,"can_send":False}
        if op=="ping":
            return {"ok":True,"account_id":self.account,
                    "pid":os.getpid(),"actor_bound":True,
                    "credential_scope":"not_loaded",
                    "queue_namespace":status["future_account_queue_state"],
                    "smtp_enabled":False,"imap_enabled":False,"can_send":False}
        if op=="snapshot":
            pre_send=ADMISSION.inspect_account_readonly(
                self.db,self.runtime,self.actor,self.account,
                physical_map=self.queue_map)
            provisioning=COMMISSION.inspect_one(
                self.db,self.runtime,self.actor,self.account,
                physical_map=self.queue_map)
            if (pre_send.get("can_send") is not False
                    or pre_send.get("ready_to_retire_4192") is not False
                    or pre_send.get("smtp_messages_sent")!=0
                    or provisioning.get("ready_to_switch") is not False
                    or provisioning.get("credential_value_read") is not False
                    or provisioning.get("keychain_item_metadata_status")!="not_checked"):
                raise WorkerGuardError("Future SMTP admission is not disabled")
            return {"ok":True,"account_id":self.account,
                    "physical_port":status["existing_physical_port"],
                    "physical_queue_jobs":status["physical_queue"]["record_count"],
                    "physical_in_flight":status["physical_queue"]["in_flight_count"],
                    "future_queue":status["future_account_queue_state"],
                    "historical_exact_matches":status[
                        "historical_exact_reconciliation"].get(
                            "exact_sent_evidence_count",0),
                    "credential_reference_derived":True,
                    "credential_secret_loaded":False,
                    "smtp_identity_preflight_only":True,
                    "future_smtp_admission_ready":False,
                    "future_smtp_release_blocker_count":
                        len(pre_send["migration_blockers"]),
                    "formal_mailbox_enabled":pre_send["formal_mailbox_enabled"],
                    "future_keychain_metadata_status":"not_checked",
                    "future_smtp_commissioned":False,
                    "blockers":status["migration_blockers"],
                    "real_worker_connected":False,
                    "independent_process":True,
                    "can_send":False,"smtp_calls":0,"imap_calls":0}
        if op=="approval_probe":
            queue=self.queue_map[self.sender][1]
            return _immutable_approval(
                self.db,self.actor,self.account,request["email_id"],Path(queue))
        raise WorkerGuardError("Worker operation forbidden")


def _fixture_path(path:str)->Path:
    raw=Path(path)
    if raw.is_symlink():
        raise WorkerGuardError("Fixture symlink not allowed")
    p=raw.resolve()
    temp=Path(tempfile.gettempdir()).resolve()
    if temp not in p.parents or p.is_symlink():
        raise WorkerGuardError("Synthetic account fixtures must be temp files")
    return p


def load_worker(args)->AccountWorker:
    if _transport_env_present():
        raise WorkerGuardError("Process inherited a real transport environment")
    if args.synthetic:
        if (os.environ.get("CRM_TEST_MODE")!="1"
                or not all((args.database,args.runtime,args.queue,
                            args.actor,args.sender))
                or not args.sender.endswith("@example.test")):
            raise WorkerGuardError("Synthetic worker requires fictional temp data")
        db=_fixture_path(args.database)
        root=_fixture_path(args.runtime)
        queue=_fixture_path(args.queue)
        if args.port not in (4192,4193):
            raise WorkerGuardError("Invalid fixture port")
        data={args.sender:(args.port,queue)}
        account=args.account_id
        actor=args.actor
        sender=args.sender
    else:
        if (args.account_id not in PRODUCTION or
                any((args.database,args.runtime,args.queue,
                     args.actor,args.sender,args.port))):
            raise WorkerGuardError("Only registered production read-only workers")
        db=CRM
        root=RUNTIME
        actor,sender=_owner(db,args.account_id)
        expected_sender,expected_port=PRODUCTION[args.account_id]
        if sender!=expected_sender or expected_port not in (4192,4193):
            raise WorkerGuardError("Production mailbox identity mismatch")
        account=args.account_id
        data=OUTBOUND.PHYSICAL_QUEUES
    w=AccountWorker(db,root,account,actor,sender,data,synthetic=args.synthetic)
    w._prove()
    return w


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--account-id",required=True)
    parser.add_argument("--synthetic",action="store_true")
    parser.add_argument("--database")
    parser.add_argument("--runtime")
    parser.add_argument("--queue")
    parser.add_argument("--actor")
    parser.add_argument("--sender")
    parser.add_argument("--port",type=int)
    args=parser.parse_args()
    try:
        worker=load_worker(args)
    except (WorkerGuardError,HUB.MailHubRegistryError,
            OUTBOUND.OutboundAuditError,SMTP_CONTRACT.SMTPContractError,
            ADMISSION.AdmissionError,
            COMMISSION.CommissionPreflightError,
            sqlite3.Error,OSError,TypeError):
        print(json.dumps({"ok":False,"status":"startup_refused"}),flush=True)
        return 2
    print(json.dumps({"ok":True,"pid":os.getpid(),
                      "account_id":worker.account,
                      "mode":"isolated_readonly",
                      "smtp_enabled":False,"can_send":False}),flush=True)
    for raw in sys.stdin:
        try:
            if len(raw)>512:
                raise WorkerGuardError("Oversized worker request")
            response=worker.dispatch(json.loads(raw))
        except (WorkerGuardError,HUB.MailHubRegistryError,
                OUTBOUND.OutboundAuditError,SMTP_CONTRACT.SMTPContractError,
                ADMISSION.AdmissionError,
                COMMISSION.CommissionPreflightError,
                sqlite3.Error,
                OSError,TypeError,KeyError,ValueError):
            response={"ok":False,"status":"account_or_evidence_conflict",
                      "can_send":False}
        print(json.dumps(response,separators=(",",":")),flush=True)
        if response.get("stopping"):break
    return 0


if __name__=="__main__":
    raise SystemExit(main())
