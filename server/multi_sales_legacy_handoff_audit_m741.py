"""M741: privacy-safe legacy 4192 queue / CRM approval correspondence audit.

The live 4192 scheduler remains authoritative for its *existing* jobs.
Legacy NULL owner/account fields cannot be interpreted as a new 4193 send
grant. No job IDs, recipients, content, paths, credentials or exact send
times are returned. No queue/CRM state is changed, copied or replayed.

This module deliberately DOES NOT claim a cross-ledger atomic reservation,
delivery guarantee, or permission to stop/replace the 4192 writer.
"""
from __future__ import annotations

from collections import Counter
from contextlib import closing
from datetime import datetime
import hmac
from pathlib import Path
import re
import sqlite3
from zoneinfo import ZoneInfo

import multi_sales_mail_hub_outbound_m723 as OUTBOUND

BJ=ZoneInfo("Asia/Shanghai")
MAX_PENDING=1500
MAX_ALL=20000
TERMINAL=("sent","cancelled","failed")
HEX_SHA256=re.compile(r"[a-f0-9]{64}\Z")
QUEUE_FIELDS={
    "id","external_id","status","msgid","request_hash","send_at_cst",
    "to_addr","cc","last_attempt_at","retry_count","smtp_message_id","sent_at",
}
FORMAL_FIELDS={
    "id","customer_id","task_id","status","approval_status",
    "approved_by","approved_at","approved_by_user_id","content_hash",
    "approved_content_hash","send_at_beijing","email_mcp_msgid",
    "to_addr","cc","sales_owner_user_id","mailbox_account_id",
    "sent_at","smtp_message_id",
}


class LegacyQueueAuditError(ValueError):
    pass


def _same(a,b)->bool:
    if not isinstance(a,str) or not isinstance(b,str):
        return False
    return hmac.compare_digest(a.encode("utf-8"),b.encode("utf-8"))


def _required(conn,table,fields):
    cols={r[1] for r in conn.execute("PRAGMA table_info("+table+")")}
    if not fields.issubset(cols):
        raise LegacyQueueAuditError("Legacy ledger schema unavailable")


def _future(when:str,at:datetime)->bool|None:
    if not isinstance(when,str) or len(when)>40:
        return None
    try:
        moment=datetime.fromisoformat(when.replace("Z","+00:00"))
        if moment.tzinfo is None:
            moment=moment.replace(tzinfo=BJ)
        return moment.astimezone(BJ)>at.astimezone(BJ)
    except (ValueError,OverflowError,TypeError):
        return None


def _summary(crm_path:Path,physical_path:Path,*,actor:str,account:str,
             now_beijing:datetime)->dict:
    """Two databases are opened read-only. Snapshot consistency is not a lock."""
    if (not isinstance(now_beijing,datetime) or now_beijing.tzinfo is None
            or now_beijing.utcoffset() is None):
        raise LegacyQueueAuditError("Timezone-aware reference required")
    if physical_path.is_symlink() or not physical_path.is_file():
        raise LegacyQueueAuditError("Legacy queue path unavailable")
    flags=Counter()
    physical_states=Counter()
    with closing(sqlite3.connect(
            Path(crm_path).resolve().as_uri()+"?mode=ro",uri=True,timeout=6)) as crm, \
         closing(sqlite3.connect(
            Path(physical_path).resolve().as_uri()+"?mode=ro",uri=True,timeout=6)) as q:
        crm.execute("PRAGMA query_only=ON")
        q.execute("PRAGMA query_only=ON")
        _required(crm,"email_outbox",FORMAL_FIELDS)
        _required(crm,"tasks",{"id","customer_id","status"})
        _required(q,"outbox",QUEUE_FIELDS)
        all_count=q.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]
        if all_count>MAX_ALL:raise LegacyQueueAuditError("Queue audit limit exceeded")
        query="""SELECT external_id,status,msgid,request_hash,send_at_cst,
                        to_addr,cc,last_attempt_at,retry_count,smtp_message_id,sent_at
                 FROM outbox WHERE status NOT IN ('sent','cancelled','failed')
                 ORDER BY id LIMIT ?"""
        pending=q.execute(query,(MAX_PENDING+1,)).fetchall()
        if len(pending)>MAX_PENDING:
            raise LegacyQueueAuditError("Pending queue audit limit exceeded")
        # Check uniqueness against *all* historical states, not just active
        # ones: a collision with an already sent row prohibits replay.
        ids={r[0] for r in pending if isinstance(r[0],str) and r[0]}
        duplicates=set()
        for value in ids:
            n=q.execute("SELECT COUNT(*) FROM outbox WHERE external_id=?",
                        (value,)).fetchone()[0]
            if n!=1:duplicates.add(value)
        for row in pending:
            (ext,state,msgid,hashvalue,scheduled,to,cc,
             attempted,retries,smtp_mid,sent_at)=row
            physical_states[str(state)]+=1
            if not ext or ext in duplicates:
                flags["missing_or_duplicate_legacy_external_id"]+=1
                continue
            if state!="pending":
                flags["nonpending_or_uncertain_legacy_state"]+=1
                continue
            if attempted or (isinstance(retries,int) and retries>0) or smtp_mid or sent_at:
                flags["legacy_prior_attempt_requires_reconciliation"]+=1
                continue
            matches=crm.execute(
                """SELECT customer_id,task_id,status,approval_status,
                          approved_by,approved_at,approved_by_user_id,
                          content_hash,approved_content_hash,
                          send_at_beijing,email_mcp_msgid,to_addr,cc,
                          sales_owner_user_id,mailbox_account_id,
                          sent_at,smtp_message_id
                   FROM email_outbox WHERE id=? LIMIT 2""",(ext,)).fetchall()
            if len(matches)!=1:
                flags["formal_correspondence_missing_or_ambiguous"]+=1
                continue
            if (not msgid or
                    q.execute("SELECT COUNT(*) FROM outbox WHERE msgid=?",
                              (msgid,)).fetchone()[0]!=1 or
                    crm.execute("""SELECT COUNT(*) FROM email_outbox
                                   WHERE email_mcp_msgid=?""",
                                (msgid,)).fetchone()[0]!=1):
                flags["rfc_message_id_not_unique_across_ledgers"]+=1
                continue
            (customer_id,task_id,formal_state,approval,approver,approved_at,
             signed_approver,content_hash,approved_hash,formal_when,formal_mid,
             formal_to,formal_cc,owner,mailbox,formal_sent_at,
             formal_smtp_mid)=matches[0]
            if (owner not in (None,actor) or mailbox not in (None,account)):
                flags["other_owner_or_mailbox_conflict"]+=1
                continue
            if (formal_state!="scheduled" or approval!="approved"
                    or formal_sent_at or formal_smtp_mid):
                flags["approval_or_terminal_state_conflict"]+=1
                continue
            # The old CRM approval signer may be textual. Its continued
            # presence is only evidence of old compatibility, NOT a new
            # employee signature or a dispatch authorization.
            if not approver or not approved_at:
                flags["old_approval_provenance_incomplete"]+=1
                continue
            if (not all(isinstance(x,str) for x in (
                    hashvalue,content_hash,approved_hash,scheduled,
                    formal_when,msgid,formal_mid,to,formal_to))
                    or not HEX_SHA256.fullmatch(hashvalue)
                    or not (_same(hashvalue,content_hash)
                            and _same(hashvalue,approved_hash)
                            and _same(scheduled,formal_when)
                            and _same(msgid,formal_mid)
                            and _same(to,formal_to)
                            and _same(cc or "",formal_cc or ""))):
                flags["frozen_message_or_schedule_conflict"]+=1
                continue
            if not task_id:
                flags["open_legacy_task_not_proven"]+=1
                continue
            tasks=crm.execute(
                "SELECT customer_id,status FROM tasks WHERE id=? LIMIT 2",
                (task_id,)).fetchall()
            if (len(tasks)!=1 or tasks[0][1]!="open"
                    or tasks[0][0]!=customer_id):
                flags["open_legacy_task_not_proven"]+=1
                continue
            when_future=_future(scheduled,now_beijing)
            flags["time_future" if when_future is True
                  else "time_due_or_overdue" if when_future is False
                  else "time_unparseable"]+=1
            if owner is None and mailbox is None:
                flags["legacy_unbound_verified_correspondence"]+=1
                if signed_approver:
                    flags["legacy_also_has_new_approver_marker"]+=1
                else:
                    flags["legacy_new_approver_marker_absent"]+=1
            elif owner==actor and mailbox==account:
                flags["account_bound_existing_4192_job_not_portable"]+=1
            else:
                flags["partial_ownership_binding_no_transfer"]+=1
    # A read-only cross-ledger snapshot is never a writer-exclusion fence;
    # an independent active 4192 scheduler can change everything afterwards.
    return {
        "nonterminal_legacy_count":len(pending),
        "physical_state_counts":dict(sorted(physical_states.items())),
        "classifications":dict(sorted(flags.items())),
        "new_4193_eligible_jobs":0,
        "unverified_sent_replay_allowed":False,
        "legacy_4192_job_updates":0,
        "crm_business_updates":0,
        "smtp_messages_sent":0,
        "writer_exclusion_acquired":False,
        "can_migrate":False,
        "can_send":False,
    }


def inspect_readonly(database:Path,runtime_root:Path,
                     actor:str,account_id:str,*,queue_map=None,
                     now_beijing:datetime|None=None)->dict:
    """Owner-bound wrapper. Test mapping only supports fictional mailboxes."""
    mapping=OUTBOUND.PHYSICAL_QUEUES if queue_map is None else queue_map
    status=OUTBOUND.inspect_readonly(
        database,actor,account_id,runtime_root,queue_map=queue_map)
    sender=status["mailbox_id"]
    if queue_map is not None and not sender.endswith("@example.test"):
        raise LegacyQueueAuditError("Production queue override refused")
    if (status["existing_physical_port"]!=4192
            or status["owner_user_id"]!=actor or status["account_id"]!=account_id
            or sender not in mapping or mapping[sender][0]!=4192):
        raise LegacyQueueAuditError("Only formal old 4192 owner may be audited")
    root=Path(mapping[sender][1])
    now=now_beijing if now_beijing is not None else datetime.now(BJ)
    before=_summary(database,root,actor=actor,account=account_id,now_beijing=now)
    after=_summary(database,root,actor=actor,account=account_id,now_beijing=now)
    count=status["physical_queue"]["in_flight_count"]
    stable=(before==after and after["nonterminal_legacy_count"]==count)
    history=status["historical_exact_reconciliation"]
    physically_sent=status["physical_queue"]["terminal_status_counts"]["sent"]
    exact=history.get("exact_sent_evidence_count",0)
    if not isinstance(exact,int) or not 0<=exact<=physically_sent:
        raise LegacyQueueAuditError("Invalid historical sent audit count")
    unproven=physically_sent-exact
    classes=history.get("classifications") or {}
    missing_owner=classes.get("sent_missing_formal_owner",0)
    missing_job=classes.get("sent_no_formal_crm_job",0)
    if not all(isinstance(n,int) and n>=0 for n in (missing_owner,missing_job)):
        raise LegacyQueueAuditError("Invalid historical classification")
    if missing_owner+missing_job>unproven:
        raise LegacyQueueAuditError("Historical classifications exceed total")
    pending_exception_keys=set(after["classifications"])-{
        "legacy_unbound_verified_correspondence",
        "legacy_new_approver_marker_absent",
        "legacy_also_has_new_approver_marker",
        "account_bound_existing_4192_job_not_portable",
        "time_future","time_due_or_overdue",
    }
    return {
        "ok":True,"phase":"m741_existing_4192_pending_cross_ledger_readonly",
        "account_id":account_id,"owner_user_id":actor,
        "observations_stable":stable,
        "physical_pending_snapshot":after["nonterminal_legacy_count"],
        "physical_sent_unproven":unproven,
        "historical_sent_breakdown":{
            "physical_sent":physically_sent,"exact_strong_match":exact,
            "missing_formal_owner":missing_owner,
            "no_formal_crm_job":missing_job,
            "other_unproven":unproven-missing_owner-missing_job,
            "history_proof_available":history.get("ok") is True,
        },
        "pending_legacy_exception_count":sum(
            v for k,v in after["classifications"].items()
            if k in pending_exception_keys),
        "historical_evidence_review_needed":unproven>0,
        "legacy_active_dispatcher_replaced":False,
        "legacy_writer_exclusion_acquired":False,
        "new_worker_mime_approval_atomic_boundary_commissioned":False,
        "actions":"retain_old_4192_no_copy_no_replay",
        "snapshot":after,
        "requires_manual_reconciliation":(
            unproven>0 or not stable or bool(pending_exception_keys)
            or history.get("ok") is not True
        ),
        "identifiers_disclosed":False,"recipient_addresses_disclosed":False,
        "body_or_attachments_read":False,"smtp_credentials_read":False,
        "smtp_attempted":False,"smtp_messages_sent":0,
        "production_database_writes":0,"queue_writes":0,
        "can_migrate":False,"can_send":False,
    }


def no_live_cutover(*_a,**_kw):
    raise LegacyQueueAuditError("M741 is read-only; no cutover or replay permitted")
