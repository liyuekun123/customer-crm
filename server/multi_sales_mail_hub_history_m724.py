"""M724: exact historical physical-SMTP ↔ CRM ledger proof, read-only.

This is reconciliation EVIDENCE, never an SMTP permit, cursor/owner backfill,
or authorization to replay an unknown delivery. A physical 'sent' record is
considered strongly matched only when the unique CRM job independently
agrees on immutable external ID, owner, sender account binding, durable
queue ID, RFC Message-ID, request hash and destination addresses.

Never return job IDs, addresses, subjects, bodies, queue paths, MIME, errors,
or customer identity. The old 4192 queue may contain legitimate historical
messages not tracked in this Lanjing CRM; these remain 'unattributed', not
automatically attributed to a buyer.
"""
from __future__ import annotations

import collections
import hmac
import sqlite3
from contextlib import closing
from pathlib import Path


class HistoryProofError(ValueError):
    pass


MAX_ROWS=20000
PHYSICAL_COLUMNS={
    "external_id","status","msgid","smtp_message_id","request_hash",
    "to_addr","cc","archive_status",
}
CRM_COLUMNS={
    "id","status","sales_owner_user_id","mailbox_account_id","email_mcp_msgid",
    "smtp_message_id","content_hash","to_addr","cc",
}


def _val(s)->str:
    return str(s or "").strip()


def _mid(s)->str:
    return _val(s).strip("<>").casefold()


def _same(a,b)->bool:
    return hmac.compare_digest(_val(a).encode(),_val(b).encode())


def inspect(conn:sqlite3.Connection,queue_path:Path,*,actor:str,
            account_id:str)->dict:
    """Uses caller's verified account ownership and fixed physical queue.

    M723 authenticates/validates path and mailbox first. This proof handles
    historical rows by exact evidence, not by customer-name inference.
    """
    if queue_path.is_symlink() or not queue_path.is_file():
        raise HistoryProofError("Physical queue file invalid")
    try:
        names={row[1] for row in conn.execute("PRAGMA table_info(email_outbox)")}
        if not CRM_COLUMNS.issubset(names):
            raise HistoryProofError("Formal outbox proof schema incomplete")
        with closing(sqlite3.connect(
                queue_path.resolve().as_uri()+"?mode=ro",
                uri=True,timeout=8)) as physical:
            physical.execute("PRAGMA query_only=ON")
            names={row[1] for row in physical.execute(
                "PRAGMA table_info(outbox)")}
            if not PHYSICAL_COLUMNS.issubset(names):
                raise HistoryProofError("Physical proof schema incomplete")
            queue=physical.execute(
                """SELECT external_id,status,msgid,smtp_message_id,
                          request_hash,to_addr,cc,archive_status
                   FROM outbox ORDER BY id LIMIT ?""",
                (MAX_ROWS+1,)).fetchall()
        if len(queue)>MAX_ROWS:
            raise HistoryProofError("Physical history exceeds bounded audit")
        # Duplicate external IDs or SMTP Message-IDs are never strong proof.
        external_counts=collections.Counter(_val(x[0]) for x in queue if _val(x[0]))
        smtp_counts=collections.Counter(_mid(x[3]) for x in queue if _mid(x[3]))
        crm_rows={}
        ids=sorted(external_counts)
        for start in range(0,len(ids),350):
            group=ids[start:start+350]
            places=",".join("?" for _ in group)
            matches=conn.execute(
                """SELECT id,status,sales_owner_user_id,mailbox_account_id,
                          email_mcp_msgid,smtp_message_id,content_hash,
                          to_addr,cc FROM email_outbox WHERE id IN ("""+
                places+")",group).fetchall()
            for row in matches:
                crm_rows[_val(row[0])]=row
        # SMTP Message-ID must uniquely identify one formal CRM record,
        # including records not in this physical queue. This is read-only.
        crm_mids=collections.Counter(
            _mid(row[0]) for row in conn.execute(
                """SELECT smtp_message_id FROM email_outbox
                   WHERE smtp_message_id IS NOT NULL""")
            if _mid(row[0]))
        outcomes=collections.Counter()
        account_binding=collections.Counter()
        for job in queue:
            (jobid,state,physical_id,smtp_id,digest,to_addr,cc,
             archive)=job
            identity=_val(jobid)
            if state!="sent":
                outcomes["preserve_non_sent_no_replay"]+=1
                if state not in ("cancelled","failed"):
                    outcomes["nonterminal_or_unknown"]+=1
                row=crm_rows.get(identity)
                if row and row[1]=="sent":
                    outcomes["physical_crm_terminal_conflict"]+=1
                continue
            if not identity or external_counts[identity]!=1:
                outcomes["sent_duplicate_or_missing_external_id"]+=1
                continue
            record=crm_rows.get(identity)
            if record is None:
                outcomes["sent_no_formal_crm_job"]+=1
                continue
            (_id,formal_state,owner,mailbox,msgid,formal_smtp,
             formal_hash,recipient,formal_cc)=record
            if owner is None or not _val(owner):
                outcomes["sent_missing_formal_owner"]+=1
                continue
            if owner!=actor:
                outcomes["sent_other_formal_owner_conflict"]+=1
                continue
            if mailbox not in (None,account_id):
                outcomes["sent_different_mailbox_conflict"]+=1
                continue
            if formal_state!="sent":
                outcomes["sent_formal_status_conflict"]+=1
                continue
            if (not _mid(smtp_id) or smtp_counts[_mid(smtp_id)]!=1
                    or crm_mids[_mid(smtp_id)]!=1):
                outcomes["sent_smtp_message_id_not_unique"]+=1
                continue
            if not all((
                _val(physical_id),_val(msgid),_val(formal_smtp),
                _val(digest),_val(formal_hash),_val(to_addr),
                _val(recipient),
            )):
                outcomes["sent_missing_immutable_evidence"]+=1
                continue
            if (not _same(physical_id,msgid)
                or not hmac.compare_digest(_mid(smtp_id),_mid(formal_smtp))
                or not _same(digest,formal_hash)
                or not _same(to_addr,recipient)
                or not _same(cc,formal_cc)):
                outcomes["sent_immutable_evidence_conflict"]+=1
                continue
            outcomes["sent_exact_physical_crm_match"]+=1
            account_binding[
                "formal_account_already_bound" if mailbox==account_id
                else "legacy_crm_account_still_null"]+=1
        sent=sum(1 for row in queue if row[1]=="sent")
        proven=outcomes["sent_exact_physical_crm_match"]
        if sum(v for k,v in outcomes.items() if k.startswith("sent_"))!=sent:
            raise HistoryProofError("Sent-classification totals do not reconcile")
    except (OSError,sqlite3.Error) as exc:
        raise HistoryProofError("Historical proof unavailable") from exc
    blockers=[]
    if outcomes["nonterminal_or_unknown"]:
        blockers.append("pending_physical_jobs_keep_existing_scheduler")
    if outcomes["physical_crm_terminal_conflict"]:
        blockers.append("terminal_status_disagreement_needs_human_review")
    if sent!=proven:
        blockers.append("physical_sent_records_not_all_immutably_proven")
    if outcomes["sent_other_formal_owner_conflict"] or outcomes[
            "sent_different_mailbox_conflict"]:
        blockers.append("cross_account_or_owner_mismatch")
    if outcomes["sent_missing_formal_owner"]:
        blockers.append("formal_crm_owner_missing_needs_attribution")
    if account_binding["legacy_crm_account_still_null"]:
        blockers.append("crm_history_not_backfilled_by_design")
    return {
        "ok":True,"classification_scope":"historical_exact_transport_only",
        "physical_history_count":len(queue),
        "physical_sent_count":sent,"exact_sent_evidence_count":proven,
        "non_sent_count":len(queue)-sent,
        "classifications":dict(sorted(outcomes.items())),
        "strong_match_binding":dict(sorted(account_binding.items())),
        "migration_blockers":sorted(set(blockers)),
        "customer_purchase_proven":False,"buyer_replied_proven":False,
        "customer_ids_disclosed":False,"outbox_ids_disclosed":False,
        "formal_mail_records_changed":0,"physical_queue_records_changed":0,
        "sent_or_retried":0,"smtp_attempts":0,
        "safe_to_replay_unknown":False,"approved_for_migration":False,
    }
