"""M723 account-scoped physical outbound queue audit for eventual 4193 merger.

Read-only by construction: the 4193 HTTP control-plane may verify Alex/4192
and Iris/4193 *existing* durable queue states and CRM immutable ownership.
It never opens SMTP, loads a mailbox credential, copies historical jobs,
marks anything sent, grants an outbound permit, or changes a production DB.

This is a migration BLOCKER report, not a signal that either worker can move.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import sqlite3
import stat
import time
from contextlib import closing
from pathlib import Path

import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as RUNTIME
import multi_sales_mail_hub_queue_audit_m673 as QUEUE_AUDIT
import multi_sales_mail_hub_history_m724 as HISTORY

DOMAIN=b"lanjing.mailhub.4193.outbound-audit.m723.v1"
PREFIX="/_internal/mailboxes/"
SUFFIX="/outbound-readiness"
SKEW=30
NO_STORE=HUB.NO_STORE
CRM_ROOT=Path(__file__).resolve().parents[1]
PHYSICAL_QUEUES={
    "alex@lanjingchemical.com":(
        4192,CRM_ROOT.parent/"luoke-email-mcp"/"lanjing_outbox.db"),
    "iris@lanjingchemical.com":(
        4193,CRM_ROOT/"runtime/iris_email_outbox.db"),
}
TERMINAL=frozenset(("sent","cancelled","failed"))
ALLOWED_STATES=frozenset((
    "sent","cancelled","failed","scheduled","queued","pending",
    "sending","processing","retrying","delivery_unknown","unknown",
    "cancel_requested","archive_pending","created","awaiting_approval"))


class OutboundAuditError(ValueError):
    pass


def target(account_id:str)->str:
    HUB.target(account_id)
    return PREFIX+account_id+SUFFIX


def _key(key:bytes|None)->bytes:
    return hmac.new(HUB._key(key),DOMAIN,hashlib.sha256).digest()


def _signature(path:str,actor:str,stamp:int,key:bytes)->str:
    account=path[len(PREFIX):-len(SUFFIX)] if (
        path.startswith(PREFIX) and path.endswith(SUFFIX)) else ""
    if path!=target(account) or not HUB.USERS.fullmatch(actor or ""):
        raise OutboundAuditError("Invalid account-bound migration check")
    return hmac.new(key,
         "\n".join(("GET",path,actor,str(stamp))).encode("utf-8"),
         hashlib.sha256).hexdigest()


def signed_headers(account_id:str,actor:str,*,timestamp:int|None=None,
                   key:bytes|None=None)->dict:
    stamp=int(time.time() if timestamp is None else timestamp)
    return {
        "x-lanjing-audit-actor":actor,
        "x-lanjing-audit-time":str(stamp),
        "x-lanjing-audit-mac":_signature(
            target(account_id),actor,stamp,_key(key))}


def verify_headers(method:str,path:str,headers,*,now:int|None=None,
                   key:bytes|None=None)->tuple[str,str]:
    if method!="GET" or not path.startswith(PREFIX) or not path.endswith(SUFFIX):
        raise OutboundAuditError("Only signed GET may inspect one mailbox")
    account=path[len(PREFIX):-len(SUFFIX)]
    if path!=target(account):
        raise OutboundAuditError("Invalid account route")
    raw=str(headers.get("x-lanjing-audit-time") or "")
    if not re.fullmatch(r"[0-9]{10,12}",raw):
        raise OutboundAuditError("Invalid audit timestamp")
    stamp=int(raw)
    if abs((int(time.time()) if now is None else int(now))-stamp)>SKEW:
        raise OutboundAuditError("Expired audit signature")
    actor=str(headers.get("x-lanjing-audit-actor") or "")
    expected=_signature(path,actor,stamp,_key(key))
    if not hmac.compare_digest(
          str(headers.get("x-lanjing-audit-mac") or ""),expected):
        raise OutboundAuditError("Audit request not authorized")
    return actor,account


def _physical_queue(path:Path)->dict:
    """Inspect only known immutable metadata and counts, never message text."""
    if path.is_symlink() or not path.is_file():
        raise OutboundAuditError("Physical mailbox queue unavailable")
    info=path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise OutboundAuditError("Mailbox queue is not a regular file")
    # Some legacy queues are mode 0644; flag rather than change permissions
    # on a live SMTP scheduler's database.
    unsafe_permissions=bool(stat.S_IMODE(info.st_mode)&0o077)
    try:
        with closing(sqlite3.connect(
            path.resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as c:
            c.execute("PRAGMA query_only=ON")
            if c.execute("PRAGMA quick_check").fetchone()[0]!="ok":
                raise OutboundAuditError("Physical queue quick_check failed")
            required={"external_id","status","smtp_status","archive_status"}
            names={r[1] for r in c.execute("PRAGMA table_info(outbox)")}
            if not required.issubset(names):
                raise OutboundAuditError("Physical queue schema incompatible")
            rows=c.execute(
                """SELECT status,COUNT(*) FROM outbox GROUP BY status
                   ORDER BY status""").fetchall()
            counts={str(k or "unclassified"):int(v) for k,v in rows}
            row=c.execute(
                """SELECT COUNT(*),COUNT(DISTINCT external_id),
                    SUM(CASE WHEN external_id IS NULL OR external_id=''
                             THEN 1 ELSE 0 END)
                   FROM outbox""").fetchone()
            totals,distinct_ids,missing_ids=row
            unarchived_sent=c.execute(
                """SELECT COUNT(*) FROM outbox
                   WHERE status='sent' AND
                     COALESCE(archive_status,'')!='archived'""").fetchone()[0]
    except (OSError,sqlite3.Error) as exc:
        raise OutboundAuditError("Physical outbound queue cannot be inspected") from exc
    unknown=sum(value for k,value in counts.items() if k not in ALLOWED_STATES)
    in_flight=sum(value for k,value in counts.items() if k not in TERMINAL)
    return {
        "record_count":int(totals),
        "terminal_status_counts":{
            name:counts.get(name,0) for name in ("sent","cancelled","failed")},
        "in_flight_count":in_flight,
        "unknown_status_count":unknown,
        "missing_external_id_count":int(missing_ids or 0),
        "duplicate_external_id_count":int(totals-distinct_ids-int(missing_ids or 0)),
        "sent_not_archived_count":int(unarchived_sent),
        "legacy_file_permissions_private":not unsafe_permissions,
        "queue_integrity_ok":True,
    }


def _crm_outbox(conn:sqlite3.Connection,account:str,actor:str)->dict:
    known={str(k):int(n) for k,n in conn.execute(
        """SELECT status,COUNT(*) FROM email_outbox
           WHERE mailbox_account_id=? AND sales_owner_user_id=?
           GROUP BY status""",(account,actor))}
    legacy=conn.execute(
        """SELECT status,COUNT(*) FROM email_outbox
           WHERE mailbox_account_id IS NULL AND sales_owner_user_id=?
           GROUP BY status""",(actor,)).fetchall()
    unbound={str(k):int(n) for k,n in legacy}
    return {
        "bound_record_count":sum(known.values()),
        "bound_status_counts":known,
        "legacy_unbound_record_count":sum(unbound.values()),
        "legacy_unbound_sent_count":unbound.get("sent",0),
        "legacy_unbound_delivery_unconfirmed_count":
            unbound.get("delivery_unconfirmed",0),
        "legacy_unbound_pending_approval_count":
            unbound.get("awaiting_approval",0),
    }


def inspect_readonly(database:Path,actor:str,account_id:str,runtime_root:Path,
                     *,queue_map=None)->dict:
    """One owner, one fixed queue. No production DB/queue write operations."""
    mapping=PHYSICAL_QUEUES if queue_map is None else queue_map
    try:
        with closing(sqlite3.connect(
            Path(database).resolve().as_uri()+"?mode=ro",
            uri=True,timeout=5)) as conn:
            conn.row_factory=sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            row=HUB._mailbox(conn,actor,account_id)
            sender=row["email"]
            physical=mapping.get(sender)
            if not physical:
                raise OutboundAuditError("No immutable physical worker mapping")
            port,path=physical
            if (port not in (4192,4193) or
                row["transport_key"]!=f"http://127.0.0.1:{port}" or
                row["transport_status"]!="ready" or
                row["verification_status"]!="verified"):
                raise OutboundAuditError("Physical profile binding mismatch")
            physical_status=_physical_queue(Path(path))
            formal=_crm_outbox(conn,account_id,actor)
            try:
                history=HISTORY.inspect(conn,Path(path),actor=actor,
                                        account_id=account_id)
            except HISTORY.HistoryProofError:
                history={
                    "ok":False,"status":"history_proof_schema_or_integrity_unavailable",
                    "migration_blockers":["historical_transport_proof_unavailable"],
                    "sent_or_retried":0,"approved_for_migration":False,
                }
            registry=HUB.inspect(conn,actor,account_id)
            spec=RUNTIME.spec_for(registry,runtime_root)
            if (spec.account_id!=account_id or
                spec.owner_user_id!=actor or spec.sender!=sender):
                raise OutboundAuditError("Isolated runtime identity mismatch")
            if not spec.control_path.exists() and not spec.queue_path.exists():
                future_state="absent"
            else:
                try:
                    future=QUEUE_AUDIT.inspect(spec)
                    future_state=future["state"]
                except QUEUE_AUDIT.QueueAuditError:
                    future_state="conflict_or_unreadable"
    except (sqlite3.Error,OSError,RUNTIME.RuntimeIsolationError,
            HUB.MailHubRegistryError) as exc:
        raise OutboundAuditError("Formal account audit unavailable") from exc
    blockers=["physical_sender_not_migrated",
              "no_production_isolated_multisender_worker",
              "credential_and_signer_cutover_unapproved",
              "independent_delivery_replay_proof_not_reconciled"]
    blockers.extend(history["migration_blockers"])
    if not physical_status["legacy_file_permissions_private"]:
        blockers.append("legacy_queue_file_permissions_not_private")
    if physical_status["in_flight_count"]:
        blockers.append("physical_queue_jobs_in_flight")
    if physical_status["terminal_status_counts"]["failed"]:
        blockers.append("historical_physical_failures_require_reconciliation")
    if (physical_status["missing_external_id_count"] or
        physical_status["duplicate_external_id_count"]):
        blockers.append("physical_queue_idempotency_gap")
    if physical_status["unknown_status_count"]:
        blockers.append("unrecognized_physical_job_state")
    if physical_status["sent_not_archived_count"]:
        blockers.append("physical_sent_archive_uncertain")
    if formal["legacy_unbound_record_count"]:
        blockers.append("formal_crm_legacy_outbox_ownership_unbound")
    if formal["legacy_unbound_delivery_unconfirmed_count"]:
        blockers.append("formal_crm_delivery_unconfirmed")
    if future_state not in ("absent","disabled_empty"):
        blockers.append("future_account_queue_identity_conflict")
    return {
        "ok":True,"scope":"signed_current_owner_physical_queue_audit",
        "company_id":"LANJING","account_id":account_id,
        "owner_user_id":actor,"mailbox_id":sender,
        "existing_physical_port":port,
        "physical_queue":physical_status,"crm_outbox":formal,
        "historical_exact_reconciliation":history,
        "future_account_queue_state":future_state,
        "queue_separate_per_account":True,
        "credential_values_read":False,"password_migration_performed":False,
        "private_signer_migration_performed":False,
        "smtp_attempts":0,"imap_requests":0,
        "production_queue_writes":0,"formal_crm_writes":0,
        "outbound_authorized":False,"can_send":False,
        "ready_to_stop_legacy_4192":False,
        "migration_blockers":sorted(set(blockers)),
    }
