"""Read-only, aggregate-only V2 shadow evaluator for historical drafts.

This is NOT a dispatch eligibility report and has NO live CRM write path.
It does not call a Provider, schedule a job, or change approval/cadence.
"""
from __future__ import annotations
import argparse
from collections import Counter
import datetime as dt
import json
import sqlite3
from pathlib import Path
from zoneinfo import ZoneInfo

import communication_evidence_snapshot as SNAP
import communication_strategy_policy as STRATEGY
import communication_quality_gate as QUALITY


def evaluate_saved_draft(conn, outbox:dict, *, as_of:str) -> dict:
    snapshot=SNAP.build(conn,outbox["customer_id"],outbox.get("contact_id"),
                        as_of=as_of)
    # The draft under review is not an *additional* pending draft. Keep other
    # overlapping queued messages visible to the strategy projector.
    snap=dict(snapshot)
    history=dict(snap["timeline"])
    history["active_mail_drafts"]=[
        x for x in history.get("active_mail_drafts") or []
        if x["id"]!=outbox["id"]]
    snap["timeline"]=history
    decision=STRATEGY.decide(snap,channel="email")
    original_stage=decision["stage"]
    if original_stage=="FOLLOWUP_PENDING":
        # Quality evaluation for an ALREADY existing review draft must not
        # pretend it is requesting a new sendable follow-up. These overrides
        # affect scoring *only*. Scheduling still uses the old hard gates.
        decision={**decision,"stage":("NO_REPLY_D7" if
            snap["timeline"].get("last_real_send_id") else "FIRST_TOUCH"),
            "blockers":[x for x in decision["blockers"] if x!="no_external_draft_due"]}
    result=QUALITY.evaluate(snap,decision,
        {"subject":outbox.get("subject"),
         "body":outbox.get("body_text")})
    # Do not confuse historical draft quality with send permission; a missing
    # current cadence task means this is only copy-content evaluation.
    result["observed_stage"]=original_stage
    result["copy_scoring_stage"]=decision["stage"]
    result["inspection_only"]=True
    return result


def summarize(conn, *, limit=80, as_of=None) -> dict:
    now=as_of or dt.datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds")
    rows=[dict(r) for r in conn.execute(
        """SELECT id,customer_id,contact_id,subject,body_text,
            in_reply_to,task_id,status,created_at,ai_prompt_version FROM email_outbox
         WHERE status='awaiting_approval'
         ORDER BY created_at DESC,id DESC LIMIT ?""",(int(limit),)).fetchall()]
    decisions=Counter();reasons=Counter();stages=Counter();copy_stages=Counter()
    errors=Counter();scores=[];ids=set()
    for row in rows:
        ids.add(row["customer_id"])
        try:
            res=evaluate_saved_draft(conn,row,as_of=now)
            decisions[res["decision"]]+=1
            stages[res["observed_stage"]]+=1
            copy_stages[res["copy_scoring_stage"]]+=1
            reasons.update(res["hard_blockers"])
            reasons.update(res["reasons"])
            scores.append(res["score_total"])
        except (sqlite3.Error,ValueError,KeyError) as exc:
            errors[type(exc).__name__]+=1
    return {"schema_version":"communication_v2_shadow_summary_v1",
        "evaluation_mode":"read_only_offline_shadow",
        "no_provider_or_business_writes":True,
        "sample_scope":"awaiting_approval_emails_only",
        "rows_inspected":len(rows),"distinct_customers":len(ids),
        "rows_evaluated":len(scores),
        "decision_counts":dict(decisions),
        "observed_stage_counts":dict(stages),
        "copy_scoring_stage_counts":dict(copy_stages),
        "reason_counts":dict(reasons.most_common(15)),
        "error_types":dict(errors),
        "score_mean":round(sum(scores)/len(scores),1) if scores else None,
        "caveats":[
          "For already-existing drafts, copy tone may be scored as follow-up even if cadence is pending; this does not authorize sending.",
          "Scores are deterministic heuristics, not measured reply rates or approval decisions.",
          "Current evidence snapshots are not historical replay snapshots; website changes may alter the context.",
          "No customer identifiers, contact addresses or email text are output.",
          "The optional in-page quality preview is read-only and cannot authorize sends; P3 manual rubric calibration remains pending."
        ]}


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--db",default="server/data/lanjing_crm.db")
    parser.add_argument("--limit",type=int,default=80)
    args=parser.parse_args()
    if args.limit<=0 or args.limit>500:parser.error("limit must be 1..500")
    # SQLite read-only URI, never use default db.get_conn().
    filepath=Path(args.db).resolve()
    conn=sqlite3.connect("file:"+str(filepath)+"?mode=ro",uri=True)
    conn.row_factory=sqlite3.Row
    try:
        print(json.dumps(summarize(conn,limit=args.limit),
                         ensure_ascii=False,indent=2))
    finally:conn.close()


if __name__=="__main__":main()
