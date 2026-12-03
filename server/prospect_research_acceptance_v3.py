"""V3-05: frozen 15-case evidence/independent blind review handoff, read-only.
No provider, search, verification fetch, production writes or automatic scores.
A missing reference, a missing actual result or incomplete review is not a pass.
"""
from __future__ import annotations
import argparse
from collections import Counter
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import prospect_research_benchmark_v2 as B
import prospect_research_ledger_v2 as LEDGER

VERSION="prospect-research-acceptance-v3"
TEMPLATE=Path(__file__).resolve().parent.parent/"docs/PROSPECT_RESEARCH_V2_15_CASES_TEMPLATE_20261122.json"
ACCEPTANCE_FLAG="CRM_PROSPECT_AI_RESEARCH_V2_ACCEPTANCE_FILE"

def _json(raw):
    try:
        v=json.loads(raw or "{}")
        return v if isinstance(v,dict) else {}
    except (TypeError,ValueError):return {}

def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,default=str,separators=(",",":")).encode()).hexdigest()

def fixed_cohort():
    return {r["case_id"]:r["cohort"] for r in json.loads(TEMPLATE.read_text(encoding="utf-8"))}

def _duration(a,b):
    try:
        v=(dt.datetime.fromisoformat(b)-dt.datetime.fromisoformat(a)).total_seconds()
        return v if v>=0 else None
    except (ValueError,TypeError):return None

def _archived_receipt(root,audit):
    if not root:return None
    import re
    prefix=str(audit.get("receipt_id") or "")
    if not re.fullmatch(r"[a-f0-9]{20}",prefix):return None
    paths=[p for p in Path(root).glob(prefix+"*") if p.is_dir() and re.fullmatch(r"[a-f0-9]{64}",p.name)]
    if len(paths)!=1:return None
    folder=paths[0]
    try:
        state=json.loads((folder/"state.json").read_text(encoding="utf-8"))
        raw_path=folder/"receipt.json"
        if state.get("status")!="completed" or state.get("key")!=folder.name or raw_path.stat().st_size>2_000_000:return None
        raw=raw_path.read_bytes()
        if hashlib.sha256(raw).hexdigest()!=state.get("receipt_sha256"):return None
        result=json.loads(raw)
        if not isinstance(result,dict):return None
        return {"audit_id":audit["id"],"receipt_id":prefix,"receipt_sha256":state["receipt_sha256"],
                "original_provider_output":{k:result[k] for k in ("company_identity","business_model","product_categories","commercial_hypothesis",
                    "buyer_fit_assessment","next_action","research_difficulty","search_rounds_used","evidence","contradictions","unknowns","sources_tried") if k in result},
                "evidence_status":"historical_model_output_not_independently_scored"}
    except (OSError,ValueError,TypeError,KeyError):return None

def snapshot(conn,*,as_of=None,receipt_root=None):
    stamp=as_of or dt.datetime.now().isoformat(timespec="seconds")
    cases=[];blind=[];counts=Counter()
    # Consistent SQLite read snapshot; caller uses read-only URI.
    from database_access import table_columns
    if not conn.in_transaction:conn.execute("BEGIN")
    audit_columns=table_columns(conn,"provider_call_audit")
    receipt_fields=",".join(k if k in audit_columns else "NULL AS "+k for k in ("receipt_source","receipt_id"))
    for cid,group in fixed_cohort().items():
        c=conn.execute("SELECT id,name,domain,country FROM customers WHERE id=?",(cid,)).fetchone()
        blind.append({"case_id":cid,"cohort":group,"identity_seed":dict(c) if c else None,
            "reference_instructions":"Independent reviewer: independently identify legal company and official site; verify business/category, evidence, commercial usefulness and next step. Do not view CRM results before freezing reference. Record original URLs and exact quotes; distinguish inference and unknowns.",
            "independent_reference":None})
        tasks=[dict(r) for r in conn.execute("""SELECT id,status,processing_state,attempt_index,note,created_at,updated_at
              FROM tasks WHERE customer_id=? AND task_type='prospect_business_research_v2'
                AND created_at<=? ORDER BY created_at,id""",(cid,stamp.replace('T',' ')))]
        notes=[{"task_id":t["id"],"processing_state":t["processing_state"],
                "attempt_index":t["attempt_index"],"updated_at":t["updated_at"],"result":_json(t["note"])} for t in tasks]
        verified=LEDGER.read_verified(conn,cid,limit=100); secondary=LEDGER.read_secondary(conn,cid,limit=50)
        calls=[dict(r) for r in conn.execute(f"""SELECT id,status,provider_mode,model,started_at,finished_at,crm_task_id,{receipt_fields}
             FROM provider_call_audit WHERE customer_id=? AND task_name='research_prospect_business_v2'
             AND created_at<=? ORDER BY created_at,id""",(cid,stamp.replace('T',' ')))]
        executions=[x for x in calls if x.get("receipt_source") in ("new_codex_execution","cli_output_recovered","new_http_execution","new_antigravity_execution")]
        durations=[_duration(x["started_at"],x["finished_at"]) for x in executions]
        no_call=sum(x.get("receipt_source")=="deduplicated_no_call" for x in calls)
        reused=sum(x.get("receipt_source") in ("cached","recovered") for x in calls)
        unknown=len(calls)-len(executions)-no_call-reused
        complete=sum(x["status"]=="completed" and x["provider_mode"] not in ("fake","disabled","off","none") for x in calls)
        children=[dict(r) for r in conn.execute("""SELECT t.id,t.task_type,t.status,t.processing_state,t.source_task_id
            FROM tasks t JOIN tasks b ON b.id=t.source_task_id WHERE t.customer_id=? AND b.customer_id=t.customer_id
            AND b.task_type='prospect_business_research_v2' ORDER BY t.id""",(cid,))]
        reviews=[dict(r) for r in conn.execute("""SELECT t.id,t.status,t.processing_state,t.source_task_id
            FROM tasks t JOIN tasks ct ON ct.id=t.source_task_id JOIN tasks b ON b.id=ct.source_task_id
            WHERE t.customer_id=? AND ct.customer_id=t.customer_id AND b.customer_id=t.customer_id
            AND t.task_type='human_review' AND ct.task_type='prospect_contact_verify_v2'
            AND b.task_type='prospect_business_research_v2' ORDER BY t.id""",(cid,))]
        drafts=[dict(r) for r in conn.execute("""SELECT e.id,e.status,e.approval_status,e.approved_at,e.sent_at
            FROM email_outbox e JOIN tasks d ON d.id=e.task_id JOIN tasks r ON r.id=d.source_task_id
            JOIN tasks ct ON ct.id=r.source_task_id JOIN tasks b ON b.id=ct.source_task_id
            WHERE e.customer_id=? AND d.customer_id=e.customer_id AND r.customer_id=e.customer_id
            AND ct.customer_id=e.customer_id AND b.customer_id=e.customer_id
            AND d.task_type='first_touch' AND r.task_type='human_review'
            AND ct.task_type='prospect_contact_verify_v2' AND b.task_type='prospect_business_research_v2'
            ORDER BY e.id""",(cid,))]
        covered=sorted({x["dimension"] for x in verified})
        receipts=[r for a in calls if a["status"]=="completed" for r in [_archived_receipt(receipt_root,a)] if r]
        counts["checksum_verified_original_receipts"]+=len(receipts)
        # Current archived output is a candidate for human scoring, not proof that
        # model interpretations are factual. Provider audit cannot bind a call to
        # an exact task if crm_task_id is null; retain the gap rather than guess.
        actual=bool(complete and len(tasks)==1 and notes and notes[0]["result"].get("version")=="prospect-owner-research-v2")
        actual_payload={"case_id":cid,"cohort":group,"research_tasks":notes,"first_party_quotes":verified,
          "secondary_quotes":secondary,"covered_dimensions":covered,"provider_calls":calls,
          "original_provider_receipts":receipts,
          "provider_audit_count":len(calls),"provider_execution_count":len(executions),
          "provider_no_call_count":no_call,"provider_reused_receipts":reused,"provider_execution_unknown_count":unknown,
          "completed_real_provider_calls":complete,
          "provider_audit_missing_task_id":sum(not x["crm_task_id"] for x in calls),
          "provider_duration_minutes":round(sum(x for x in durations if x is not None)/60,3) if executions and all(x is not None for x in durations) else None,
          "provider_cost_usd":None,"cost_unavailable_reason":"provider_call_audit does not record actual billable cost",
          "contact_handoff_tasks":children,"human_contact_reviews":reviews,"linked_outbox":drafts,
          "candidate_result_available":actual}
        counts["cohort"]+=1;counts["actual_result_available"]+=actual
        counts["first_party_quote_cases"]+=bool(verified);counts["first_party_quotes"]+=len(verified)
        counts["core_dimension_coverage"]+={"identity","business","category"}<=set(covered)
        counts["provider_audit_rows"]+=len(calls);counts["provider_executions"]+=len(executions)
        counts["provider_no_call_rows"]+=no_call;counts["provider_reused_receipts"]+=reused
        counts["provider_execution_unknown_rows"]+=unknown;counts["completed_provider_results"]+=complete
        counts["calls_without_task_binding"]+=actual_payload["provider_audit_missing_task_id"]
        counts["contact_handoff_cases"]+=any(x["task_type"]=="prospect_contact_verify_v2" for x in children)
        counts["human_contact_review_cases"]+=bool(reviews)
        counts["completed_human_contact_review_cases"]+=any(x["status"]=="done" for x in reviews)
        counts["linked_first_touch_draft_cases"]+=bool(drafts)
        counts["linked_sent_cases"]+=any(x["sent_at"] for x in drafts)
        cases.append({"case_id":cid,"cohort":group,"snapshot_sha256":digest(actual_payload),"archived_result":actual_payload})
    return {"version":VERSION,"snapshot_at":stamp,"counts":dict(counts),
            "candidate_packet":cases,"blind_reference_packet":blind,
            "review_template":[{"case_id":x["case_id"],"cohort":x["cohort"],
               "snapshot_sha256":x["snapshot_sha256"],"independent_reference":None,"v2_result":None} for x in cases],
            "independent_reference_available":0,"quality_gate_passed":False,"read_only":True}

def review_package(package):
    """Require fixed cohort, frozen archived outputs and actual independent ratings.
    Reviewer identity/provenance are human attestations, not cryptographic proof.
    """
    rows=package.get("reviews"); frozen=package.get("candidate_packet")
    if not isinstance(rows,list) or not isinstance(frozen,list) or len(rows)!=15 or len(frozen)!=15:
        raise ValueError("exact 15-case frozen packet and independent reviews required")
    cohort=fixed_cohort()
    if {x.get("case_id"):x.get("cohort") for x in rows}!=cohort or {x.get("case_id"):x.get("cohort") for x in frozen}!=cohort:
        raise ValueError("case IDs/cohort differ from original V2 fixed sample")
    by_id={x["case_id"]:x for x in frozen}
    for r in rows:
        f=by_id[r["case_id"]];a=f.get("archived_result")
        if not isinstance(a,dict) or not a.get("candidate_result_available") or a.get("case_id")!=r["case_id"] or a.get("cohort")!=r["cohort"]:
            raise ValueError("actual archived V2 output missing: "+r["case_id"])
        if f.get("snapshot_sha256")!=digest(a) or r.get("snapshot_sha256")!=f["snapshot_sha256"]:
            raise ValueError("frozen candidate evidence changed: "+r["case_id"])
        ref=r.get("independent_reference");v=r.get("v2_result")
        if not isinstance(ref,dict) or not isinstance(v,dict):
            raise ValueError("independent reference and actual candidate review missing: "+r["case_id"])
        for k in ("reviewer","reference_artifact","frozen_at"):
            if not isinstance(ref.get(k),str) or not ref[k].strip():raise ValueError("missing reference provenance: "+k)
        for k in ("reviewer","reviewed_at","audit_artifact"):
            if not isinstance(v.get(k),str) or not v[k].strip():raise ValueError("missing review provenance: "+k)
        if ref.get("blind_before_candidate_exposure") is not True:
            raise ValueError("independent blind reference attestation missing")
        refs=ref.get("source_urls")
        if not isinstance(refs,list) or not refs or any(not isinstance(x,str) or not x.startswith("https://") for x in refs):
            raise ValueError("reference original source URLs required")
        if v.get("provider_calls")!=a.get("provider_execution_count") or a.get("provider_execution_unknown_count"):
            raise ValueError("reviewed provider call count differs from recorded audit")
    return B.strict_acceptance(rows)

def rollout_report_valid():
    raw=os.environ.get(ACCEPTANCE_FLAG)
    if not raw:return False
    try:
        path=Path(raw)
        if not path.is_file() or path.stat().st_size>8_000_000:return False
        package=json.loads(path.read_text(encoding="utf-8"))
        return isinstance(package,dict) and review_package(package).get("strict_passed") is True
    except (ValueError,TypeError,KeyError,OSError,AttributeError,OverflowError):return False

def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db")
    parser.add_argument("--output-dir")
    parser.add_argument("--receipt-root")
    parser.add_argument("--review-package")
    args=parser.parse_args(argv)
    if args.review_package:
        try:
            result=review_package(json.loads(Path(args.review_package).read_text(encoding="utf-8")))
        except (OSError,ValueError,TypeError,KeyError,AttributeError) as exc:
            print(json.dumps({"status":"incomplete_or_invalid","reason":str(exc)},ensure_ascii=False))
            return 2
        print(json.dumps(result,ensure_ascii=False,indent=2))
        return 0 if result["strict_passed"] else 1
    if not args.db or not args.output_dir:parser.error("--db and --output-dir required for read-only snapshot")
    path=Path(args.db).resolve()
    conn=sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=10)
    conn.row_factory=sqlite3.Row;conn.execute("PRAGMA query_only=ON")
    try:
        result=snapshot(conn,receipt_root=args.receipt_root)
        result["db_writes"]=conn.total_changes
    finally:conn.close()
    out=Path(args.output_dir);out.mkdir(parents=True,exist_ok=True)
    # Use separate files so reference researcher never sees candidate results.
    for name,value in (("blind_reference_packet.json",result.pop("blind_reference_packet")),
                       ("candidate_evidence_packet.json",result.pop("candidate_packet")),
                       ("review_template.json",result.pop("review_template"))):
        (out/name).write_text(json.dumps(value,ensure_ascii=False,indent=2),encoding="utf-8")
    (out/"status.json").write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding="utf-8")
    print(json.dumps(result,ensure_ascii=False))

if __name__=="__main__":raise SystemExit(main())
