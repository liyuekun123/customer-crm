#!/usr/bin/env python3
"""Read-only V3 production acceptance snapshot and future baseline comparison.

No Provider, approval, outbox, SMTP or production database mutation.
Usage:
  .venv/bin/python -B scripts/ai_writing_v3_acceptance_snapshot.py snapshot --output docs/AI_WRITING_V3_ACCEPTANCE_BASELINE_20261113.json
  .venv/bin/python -B scripts/ai_writing_v3_acceptance_snapshot.py compare --baseline docs/AI_WRITING_V3_ACCEPTANCE_BASELINE_20261113.json

The baseline stores IDs and structural audit fields, never mail bodies,
contact details, raw prompts, provider credentials or secret tokens.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT=Path(__file__).resolve().parents[1]
DEFAULT_DB=ROOT/"server/data/lanjing_crm.db"
VERSION="lanjing-ai-writing-v3-acceptance-snapshot-v1"
BEIJING=ZoneInfo("Asia/Shanghai")
TABLES={
    "customers":("id","status","lifecycle_state","updated_at","created_at"),
    "contacts":("id","customer_id","email_status"),
    "email_outbox":("id","customer_id","task_id","status","approval_status",
        "content_hash","approved_content_hash","created_at","updated_at",
        "sent_at","scheduled_at","ai_provider","ai_model",
        "ai_prompt_version","ai_context_hash","smtp_status",
        "in_reply_to","references_json","error"),
    "provider_call_audit":("id","task_name","status","customer_id",
        "started_at","finished_at","receipt_id","model","error"),
    "provider_prompt_context_audit":("audit_id","input_bytes",
        "skill_bytes","context_bytes"),
    "email_followup_generation":("id","customer_id","status","block_reason",
        "outbox_id","created_at","updated_at","error"),
    "email_reply_analysis":("id","customer_id","status",
        "reply_outbox_id","created_at","updated_at","error"),
    "email_reply_analysis_revision":("id","analysis_id","created_at"),
    "quotes":("id","customer_id","created_at","product_code"),
    "opportunity_samples":("id","customer_id","created_at",
        "status","product_code"),
}

def _status(url="http://127.0.0.1:4180"):
    """Authenticated status (no shared secret or raw signature printed)."""
    sys.path.insert(0,str(ROOT/"server"))
    import sales_auth_context as AUTH
    target="/api/employee-workspace/ai-writing/v1/status"
    result={"signed_api_verified":False,"health_http_status":None}
    try:
        with urllib.request.urlopen(url+"/api/health",timeout=4) as resp:
            result["health_http_status"]=resp.status
    except (urllib.error.URLError,TimeoutError,ValueError):
        pass
    try:
        headers=AUTH.make_headers("GET",target,b"","usr_alex",
                                  AUTH.shared_secret())
        with urllib.request.urlopen(urllib.request.Request(
                url+target,headers=headers),timeout=6) as resp:
            d=json.loads(resp.read())
            result.update({
                "signed_api_verified":resp.status==200,
                "lane_modes":(d.get("rollout") or {}).get("lane_modes"),
                "ab_preview_enabled":d.get("ab_preview_enabled"),
                "external_compose_enabled":d.get("external_compose_enabled"),
                "external_review_enabled":d.get("external_review_enabled"),
                "send_authority":d.get("send_authority"),
                "approval_authority":d.get("approval_authority"),
            })
    except (urllib.error.URLError,TimeoutError,ValueError,OSError,Exception):
        # A failed signature/read must be visible as NOT VERIFIED. Never
        # infer four V3 lanes from a shell script instead.
        result["status_note"]="signed_status_not_available"
    return result

def capture(db_path=DEFAULT_DB,*,with_status=True):
    stamp=datetime.now(BEIJING)
    p=Path(db_path).expanduser().resolve()
    uri=p.as_uri()+"?mode=ro"
    conn=sqlite3.connect(uri,uri=True,timeout=8)
    conn.row_factory=sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    conn.execute("BEGIN")
    rows={}
    counts={}
    try:
        for table,columns in TABLES.items():
            actual={r["name"] for r in conn.execute(
                'PRAGMA table_info("'+table+'")')}
            if not actual:
                raise RuntimeError("missing production table: "+table)
            fields=[x for x in columns if x in actual]
            if fields[0]!=columns[0]:
                raise RuntimeError("primary identifier unavailable: "+table)
            sql='SELECT '+",".join('"'+x+'"' for x in fields)+' FROM "'+table+'"'
            result={}
            for r in conn.execute(sql):
                d=dict(r)
                ident=str(d.pop(fields[0]))
                if "error" in d:
                    d["has_error"]=bool(d.pop("error"))
                if "references_json" in d:
                    d["has_references"]=bool(d.pop("references_json"))
                if "in_reply_to" in d:
                    d["has_in_reply_to"]=bool(d.pop("in_reply_to"))
                result[ident]=d
            rows[table]=result
            counts[table]=len(result)
    finally:
        conn.rollback()
        conn.close()
    states={}
    for table,field in (("email_outbox","status"),
                        ("email_outbox","approval_status"),
                        ("email_followup_generation","status"),
                        ("email_reply_analysis","status"),
                        ("provider_call_audit","status")):
        states[table+"."+field]=dict(sorted(Counter(
            str(x.get(field) or "") for x in rows[table].values()).items()))
    return {
        "schema_version":VERSION,
        "captured_at_beijing":stamp.isoformat(timespec="seconds"),
        "captured_at_utc":stamp.astimezone(timezone.utc).isoformat(
            timespec="seconds"),
        "crm_db_path_label":"server/data/lanjing_crm.db",
        "runtime":_status() if with_status else {"not_checked":True},
        "counts":counts,
        "status_counts":states,
        "rows_by_id":rows,
        "data_policy":"no_raw_customer_mail_or_prompt; structural audit only",
    }

def compare(baseline,current):
    if baseline.get("schema_version")!=VERSION:
        raise ValueError("different/incompatible baseline snapshot version")
    if baseline.get("crm_db_path_label")!=current.get("crm_db_path_label"):
        raise ValueError("production data source differs from baseline")
    delta={}
    for table in TABLES:
        old=baseline["rows_by_id"][table]
        new=current["rows_by_id"][table]
        added=sorted(set(new)-set(old))
        removed=sorted(set(old)-set(new))
        changed={}
        for rid in old.keys() & new.keys():
            diff={k:{"before":old[rid].get(k),"after":new[rid].get(k)}
                  for k in old[rid].keys() | new[rid].keys()
                  if old[rid].get(k)!=new[rid].get(k)}
            if diff:changed[rid]=diff
        delta[table]={
            "new_count":len(added),"new_ids":added,
            "removed_count":len(removed),"removed_ids":removed,
            "updated_count":len(changed),"updates":changed,
        }
    # Human edits and state transitions are different signals; do not
    # label content_hash change as confirmed human edit without attribution.
    mail=delta["email_outbox"]
    mail["changed_content_hash_ids"]=[
        x for x,changes in mail["updates"].items()
        if "content_hash" in changes]
    mail["status_transition_ids"]=[
        x for x,changes in mail["updates"].items() if "status" in changes]
    providers=delta["provider_call_audit"]
    providers["new_failed_calls"]=[
        x for x in providers["new_ids"]
        if current["rows_by_id"]["provider_call_audit"][x].get("status")
            =="failed"]
    providers["new_writing_calls"]=[
        x for x in providers["new_ids"]
        if str(current["rows_by_id"]["provider_call_audit"][x].get(
            "task_name") or "").startswith(("generate_","analyze_customer_reply"))]
    return {
        "schema_version":"lanjing-ai-writing-v3-acceptance-comparison-v1",
        "baseline_at_beijing":baseline["captured_at_beijing"],
        "current_at_beijing":current["captured_at_beijing"],
        "runtime_at_comparison":current["runtime"],
        "count_before":baseline["counts"],
        "count_after":current["counts"],
        "status_before":baseline["status_counts"],
        "status_after":current["status_counts"],
        "deltas":delta,
        "interpretation_limitations":[
            "A new Provider call alone does not prove V3 was used.",
            "For each new draft, separately inspect V3 trace/metadata and the factual review.",
            "Content-hash changes are not automatically attributable to a human.",
            "Reply, inquiry, sample and quote counts are outcomes, not proof of causation.",
            "Provider token cost requires receipt usage/billing, not estimated prompt bytes.",
        ],
    }

def _write_new_exclusive(path,payload):
    p=Path(path).resolve()
    p.parent.mkdir(parents=True,exist_ok=True)
    fd=os.open(p,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    with os.fdopen(fd,"w",encoding="utf-8") as f:
        json.dump(payload,f,ensure_ascii=False,sort_keys=True,indent=2)
        f.write("\n")
    return p

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action",choices=["snapshot","compare"])
    parser.add_argument("--db",default=str(DEFAULT_DB))
    parser.add_argument("--output")
    parser.add_argument("--baseline")
    args=parser.parse_args()
    current=capture(args.db)
    if args.action=="compare":
        if not args.baseline:
            parser.error("compare requires --baseline")
        baseline=json.loads(Path(args.baseline).read_text("utf-8"))
        result=compare(baseline,current)
    else:
        result=current
    if args.output:
        out=_write_new_exclusive(args.output,result)
        print("wrote_read_only_snapshot="+str(out))
    info={
        "captured_at_beijing":current["captured_at_beijing"],
        "runtime":current["runtime"],
        "counts":current["counts"],
        "status_counts":current["status_counts"],
    }
    if args.action=="compare":
        info["delta_counts"]={k:{q:v[q] for q in (
            "new_count","removed_count","updated_count")}
            for k,v in result["deltas"].items()}
        info["new_email_ids"]=result["deltas"]["email_outbox"]["new_ids"]
        info["failed_new_provider_calls"]=result[
            "deltas"]["provider_call_audit"]["new_failed_calls"]
        info["changed_content_hash_ids"]=result[
            "deltas"]["email_outbox"]["changed_content_hash_ids"]
    print(json.dumps(info,ensure_ascii=False,indent=2))

if __name__=="__main__":
    main()
