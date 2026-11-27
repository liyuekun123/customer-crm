"""Read-only Provider-to-official-evidence outcome ledger for Lanjing.

Never extrapolate token spend or invoice costs from requests. For historical
calls without an exact audit->candidate->evidence link, keep outcomes separate
and do not claim attributable conversion.
"""
from __future__ import annotations

import datetime as dt
import json
from collections import Counter
from zoneinfo import ZoneInfo
import provider_efficiency_guard as QUOTA

VERSION="acquisition-provider-evidence-attribution-v1"
TZ=ZoneInfo("Asia/Shanghai")
TASK="classify_prospect_relevance_v1"
MIN_QUALITY_SAMPLE=8
MAX_UNGROUNDED_FOR_SAMPLE=6


def _parse(raw):
    try:
        value=json.loads(raw or "{}")
        return value if isinstance(value,dict) else {}
    except (ValueError,TypeError):
        return {}


def report(conn,*,as_of=None):
    now=as_of or dt.datetime.now(TZ)
    today=now.strftime("%Y-%m-%d")
    week=(now-dt.timedelta(days=7)).strftime("%Y-%m-%d")
    tables={
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('provider_call_audit','prospect_evidence','qg07_ai_reviews')"
        )
    }
    if "provider_call_audit" not in tables:
        return {
            "version":VERSION,"audit_available":False,"linked_calls_today":0,
            "classification_calls_today":0,"historical_unlinked_calls_today":0,
            "quality_circuit_tripped":False,"cost_usd":None,"token_usage":None,
            "cost_data_available":False,
        }
    fields={r[1] for r in conn.execute("PRAGMA table_info(provider_call_audit)")}
    has_candidate="prospect_candidate_id" in fields
    rows=[dict(r) for r in conn.execute(
        """SELECT id,status,started_at,task_name,customer_id,crm_task_id{extra} FROM provider_call_audit
           WHERE started_at>=? AND task_name=?
           ORDER BY started_at DESC,id DESC LIMIT 2000""".format(
               extra=(",prospect_candidate_id" if has_candidate else "")+(",error" if "error" in fields else "")+(",receipt_source" if "receipt_source" in fields else "")
           ),(week,TASK),
    )]
    rows=[r for r in rows if QUOTA.audit_outcome(r["status"],r.get("error"),r.get("receipt_source")) in ("completed","failed") and r.get("receipt_source") not in ("cached","recovered")]
    evidence={}
    legacy_evidence=0
    if "prospect_evidence" in tables:
        for e in conn.execute(
            """SELECT candidate_id,metadata_json,raw_text,created_at
               FROM prospect_evidence
               WHERE evidence_type='provider_triage' AND created_at>=?""",(week,),
        ):
            meta=_parse(e["metadata_json"])
            audit_id=str(meta.get("provider_audit_id") or "")
            if audit_id:
                evidence.setdefault(audit_id,[]).append({
                    "candidate_id":e["candidate_id"],
                    "payload":_parse(e["raw_text"]),
                })
            else:
                legacy_evidence+=1
    today_rows=[r for r in rows if str(r["started_at"] or "")[:10]==today]
    linked=Counter(); outcome=Counter()
    unlinked=0;attributed_without_result=0
    retained_calls=0;other_task_calls=0;unattributed_calls=0
    recent_verified=[]
    for r in rows:
        rid=r["id"]
        cid=str(r.get("prospect_candidate_id") or "")
        if is_today := (str(r["started_at"] or "")[:10]==today):
            if not cid:
                if r.get("customer_id"):retained_calls+=1
                elif r.get("crm_task_id"):other_task_calls+=1
                else:unattributed_calls+=1
        match=next((e for e in evidence.get(rid,[])
                    if cid and e["candidate_id"]==cid),None)
        if is_today and cid and not match:
            attributed_without_result+=1
        if is_today and cid and len(recent_verified)<MIN_QUALITY_SAMPLE:
            refs=(match["payload"].get("evidence_refs") or []) if match else []
            recent_verified.append(bool(
                match and str(r["status"])=="completed" and
                isinstance(refs,list) and any(
                    isinstance(x,dict) and x.get("source_url") and x.get("excerpt")
                    for x in refs
                )
            ))
        if not match:
            # True legacy missing attribution remains visible. Retained and
            # task-bound AI work has a valid owner but no new-prospect triage
            # row, and must not be counted as a prospect linkage failure.
            if is_today and (cid or not (r.get("customer_id") or r.get("crm_task_id"))):
                unlinked+=1
            continue
        if is_today:linked["calls"]+=1
        payload=match["payload"]
        decision=str(payload.get("decision") or "uncertain")
        refs=payload.get("evidence_refs")
        grounded=bool(isinstance(refs,list) and any(
            isinstance(x,dict) and x.get("source_url") and x.get("excerpt")
            for x in refs
        )) and str(r["status"])=="completed"
        if is_today:
            linked["grounded"]+=int(grounded)
            linked["ungrounded"]+=int(not grounded)
            outcome[decision]+=1
    quality_ready=len(recent_verified)>=MIN_QUALITY_SAMPLE
    quality_trip=quality_ready and (
        sum(not x for x in recent_verified)>=MAX_UNGROUNDED_FOR_SAMPLE
    )
    advisory_count=None
    if "qg07_ai_reviews" in tables:
        advisory_count=int(conn.execute(
            """SELECT COUNT(*) FROM qg07_ai_reviews
               WHERE started_at>=? AND status='completed'
                 AND decision='category_worth_researching'""",
            (today,),
        ).fetchone()[0])
    return {
        "version":VERSION,"audit_available":True,
        "scope":"CRM-acquisition prospect classification only",
        "classification_calls_today":len(today_rows),
        "classification_calls_7d":len(rows),
        "linked_calls_today":linked["calls"],
        # classification tasks can belong to retained/legacy customers, not
        # merely the new-prospect funnel. Separate them from truly missing
        # source attribution; never call customer research 'wasted' AI.
        "retained_customer_classification_calls_today":retained_calls,
        "other_task_classification_calls_today":other_task_calls,
        "unattributed_classification_calls_today":unattributed_calls,
        "new_prospect_classification_calls_today":sum(
            1 for r in today_rows if r.get("prospect_candidate_id")),
        "linked_grounded_today":linked["grounded"],
        "linked_ungrounded_today":linked["ungrounded"],
        "linked_decisions_today":dict(outcome),
        "historical_unlinked_calls_today":unlinked,
        "attributed_calls_missing_result_today":attributed_without_result,
        "historical_unlinked_evidence_7d":legacy_evidence,
        "attributable_grounding_rate":(
            round(linked["grounded"]/linked["calls"],4)
            if linked["calls"] else None
        ),
        "quality_sample_calls":len(recent_verified),
        "quality_circuit_tripped":quality_trip,
        "quality_circuit_requires_linked_calls":MIN_QUALITY_SAMPLE,
        "quality_circuit_scope":"optional background QG07 classification only",
        "today_category_review_ready_advisory":advisory_count,
        "today_category_review_note":"advisory count not causally attributable to any Provider call",
        "calls_are_not_purchases_or_qualified_buyers":True,
        "cost_usd":None,"token_usage":None,"cost_data_available":False,
        "missing_cost_reason":"provider_call_audit has no actual input/output token or billed USD fields",
    }
