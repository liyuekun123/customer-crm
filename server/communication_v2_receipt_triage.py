"""P3-only, metadata-only Provider receipt triage for communication V2.

Never calls Provider, reserves/archives receipts, requeues tasks, opens
outboxes, changes cadence, or changes any real customer state.

A prior completed request is *not* automatically the same draft/context as
the current task; do not treat old successful receipts as an authorization.
"""
from __future__ import annotations

import collections
import datetime as dt
import json
import sqlite3
from pathlib import Path

import provider_result_receipt as RECEIPTS

VERSION="comm_v2_receipt_triage_v1"
FOLLOWUP_TASK="generate_customer_followup_v1"
_NO_NEW_CALL="no_new_paid_call"
_ALLOWED_TASK_STATES={"done","cancelled","closed"}


def classify_failure(error:str) -> str:
    msg=str(error or "").lower()
    if "uncertain receipt" in msg:
        if "owner retry" in msg:return "uncertain_owner_confirmation"
        return "uncertain_manual_verification"
    if "in flight or interrupted" in msg:return "same_request_in_flight"
    return "other_provider_failure"


def assess_task(conn:sqlite3.Connection, root:Path, task_id:str, *,
                start="2026-10-11",end="2026-11-11") -> dict:
    """Read existing task and exact audit receipt metadata; never act.

    Every outcome is non-executable. A single new paid call is *never*
    authorized by this advisory view, even when a receipt is orphaned.
    """
    task=conn.execute(
        "SELECT id,status,processing_state FROM tasks WHERE id=?",
        (task_id,)).fetchone()
    if task is None:return {"decision":"task_missing_hold","allowed_action":_NO_NEW_CALL}
    task=dict(task)
    calls=[dict(r) for r in conn.execute(
        """SELECT status,error,receipt_source,receipt_id,created_at
           FROM provider_call_audit
           WHERE crm_task_id=? AND task_name=?
             AND created_at>=? AND created_at<?
           ORDER BY created_at,id""",(task_id,FOLLOWUP_TASK,start,end)).fetchall()]
    failures=[r for r in calls if r["status"]=="failed"]
    dedup=[r for r in failures if r["receipt_source"]=="deduplicated_no_call"]
    receipt_ids=list(dict.fromkeys(
        str(r["receipt_id"])[:20] for r in calls
        if str(r["receipt_id"] or "") and len(str(r["receipt_id"]))>=20))
    inspections=[RECEIPTS.inspect(root,rid) for rid in receipt_ids]
    states=collections.Counter(str(x.get("status") or "unknown") for x in inspections)
    error_classes=collections.Counter(classify_failure(r["error"]) for r in failures)
    outbox=conn.execute(
        """SELECT COUNT(*) FROM email_outbox WHERE task_id=?
            AND status IN ('draft','awaiting_approval','approved',
                           'scheduled','sending','sent','sent_archive_failed')""",
        (task_id,)).fetchone()[0]
    result={
        "policy_version":VERSION,"allowed_action":_NO_NEW_CALL,
        "task_processing_state":task.get("processing_state"),
        "audit_rows":len(calls),"failed_attempts":len(failures),
        "deduplicated_failed_attempts":len(dedup),
        "failure_classes":dict(error_classes),
        "receipt_metadata_states":dict(states),
        "stored_output_candidate_count":sum(bool(x.get("can_recover_output"))
                                             for x in inspections),
        "orphan_review_candidate_count":sum(bool(x.get("can_confirm"))
                                            for x in inspections),
        "open_or_sent_outbox_count":int(outbox),
        "no_provider_or_customer_writes":True,
    }
    if task["status"] in _ALLOWED_TASK_STATES:
        decision="terminal_task_do_not_requeue"
    elif outbox:
        decision="existing_outbox_do_not_duplicate"
    elif task["processing_state"]=="loop_frozen":
        decision="loop_frozen_requires_review"
    elif task["processing_state"] in ("needs_human","provider_paused"):
        decision="protected_human_or_provider_hold"
    elif any(x.get("owner_process_active") for x in inspections):
        decision="active_provider_process_hold"
    elif any(x.get("can_recover_output") for x in inspections):
        decision="stored_output_needs_schema_verification"
    elif any(x.get("can_confirm") for x in inspections):
        decision="orphan_no_output_owner_review_required"
    elif any(x.get("status") in ("running","uncertain","invalid_state",
                                "missing_or_ambiguous") for x in inspections):
        decision="uncertain_receipt_hold"
    elif states.get("completed"):
        decision="completed_receipt_needs_task_context_review"
    else:
        decision="no_receipt_proof_hold"
    result["decision"]=decision
    return result


def summarize(conn:sqlite3.Connection, root:Path, *,
              start="2026-10-11",end="2026-11-11") -> dict:
    """Aggregate only: no customer IDs, task IDs, prompt text, recipient data."""
    groups=conn.execute(
        """SELECT crm_task_id,COUNT(*) n
        FROM provider_call_audit WHERE task_name=? AND status='failed'
        AND receipt_source='deduplicated_no_call'
        AND created_at>=? AND created_at<? AND crm_task_id IS NOT NULL
        GROUP BY crm_task_id ORDER BY n DESC""",
        (FOLLOWUP_TASK,start,end)).fetchall()
    decisions=collections.Counter(); errors=collections.Counter()
    totals=collections.Counter(); relevant=[]
    for raw in groups:
        entry=assess_task(conn,root,raw["crm_task_id"],start=start,end=end)
        relevant.append(entry)
        decisions[entry["decision"]]+=1
        errors.update(entry["failure_classes"])
        totals["failed_attempts"]+=entry["failed_attempts"]
        totals["deduplicated_failed_attempts"]+=entry["deduplicated_failed_attempts"]
        totals["stored_output_candidate_count"]+=entry["stored_output_candidate_count"]
        totals["orphan_review_candidate_count"]+=entry["orphan_review_candidate_count"]
    return {
        "policy_version":VERSION,"mode":"read_only_metadata_audit",
        "window_start_inclusive":start,"window_end_exclusive":end,
        "affected_distinct_tasks":len(groups),
        "attempts":dict(totals),
        "task_decision_counts":dict(decisions),
        "failure_classes":dict(errors),
        "next_step":"Review exact prior receipt/task alignment before any worker state change; "
                    "never archive or rebill from this report",
        "no_real_customer_identifiers":True,
        "no_provider_or_customer_writes":True,
        "send_permission":"none",
    }


def run_cli() -> None:
    import argparse
    a=argparse.ArgumentParser(description="Read-only Provider receipt metadata triage")
    a.add_argument("--db",required=True)
    a.add_argument("--receipt-root",required=True)
    a.add_argument("--start",default="2026-10-11")
    a.add_argument("--end",default="2026-11-11")
    args=a.parse_args()
    for value in (args.start,args.end):
        dt.date.fromisoformat(value)
    if args.start>=args.end:raise ValueError("invalid date window")
    c=sqlite3.connect("file:"+str(Path(args.db).resolve())+"?mode=ro",uri=True)
    c.row_factory=sqlite3.Row
    c.execute("PRAGMA query_only=ON")
    try:
        print(json.dumps(summarize(c,Path(args.receipt_root),
                                  start=args.start,end=args.end),
                         ensure_ascii=False,indent=2))
    finally:c.close()


if __name__=="__main__":
    run_cli()
