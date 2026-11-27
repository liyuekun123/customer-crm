"""Weekend prospect experiments and an evidence-based source scorecard.

Only selects a retrieval strategy. It cannot waive identity, ICP, evidence,
source allowlist, promotion, approval, scheduling or outbound requirements.
"""
from __future__ import annotations
import datetime as dt
import json
from collections import defaultdict
from zoneinfo import ZoneInfo

VERSION = "weekend-source-experiment-v1"
TZ = ZoneInfo("Asia/Shanghai")
QUERY_PRIORITY = ("application", "buyer_type", "buyer_strategy", "exact",
                  "generic_distributor", "generic_supplier")
PILOT_QUERY_LIMIT = 2
WEB_QUERY_LIMIT = 4
POOR_SOURCE_RUN_THRESHOLD = 2
LOOKBACK_DAYS = 14


def _json(value):
    if isinstance(value, dict):
        return value
    try:
        obj = json.loads(value or "{}")
        return obj if isinstance(obj, dict) else {}
    except (ValueError, TypeError):
        return {}


def _rows(conn, *, as_of=None):
    as_of = as_of or dt.datetime.now(TZ)
    cutoff = (as_of.date() - dt.timedelta(days=LOOKBACK_DAYS)).isoformat()
    rows = conn.execute(
        """SELECT id,started_at,country_scope,new_candidates,qualified_candidates,
                  found_companies,funnel_stats_json,intent_stats_json,progress_json
           FROM discovery_runs
           WHERE status='completed' AND created_by='daily_acquisition'
             AND started_at>=? ORDER BY started_at DESC,id DESC LIMIT 100""",
        (cutoff,),
    ).fetchall()
    out=[]
    for r in rows:
        d=dict(r)
        try: countries=json.loads(d["country_scope"] or "[]")
        except (ValueError, TypeError): countries=[]
        progress=_json(d["progress_json"])
        strategy=progress.get("strategy_context") or {}
        recovery=(strategy.get("supply_recovery") or {}) if isinstance(strategy,dict) else {}
        d["country"]=str(countries[0]) if countries else ""
        d["source_id"]=str(recovery.get("source_id") or "web_search")
        d["funnel"]=_json(d["funnel_stats_json"])
        d["intent"]=_json(d["intent_stats_json"])
        out.append(d)
    return out


def report(conn, *, as_of=None):
    rows=_rows(conn,as_of=as_of)
    grouped=defaultdict(list)
    intents=defaultdict(lambda: defaultdict(int))
    for r in rows:
        grouped[(r["country"],r["source_id"])].append(r)
        for kind,stats in r["intent"].items():
            if not isinstance(stats,dict):
                continue
            for key in ("search_results","website_researched","candidates_created",
                        "qualified_created","existing_prospects_enriched"):
                intents[kind][key]+=int(stats.get(key) or 0)
    sources=[]
    for (country,source_id),records in grouped.items():
        seen=sum(int(r["found_companies"] or 0) for r in records)
        new=sum(int(r["new_candidates"] or 0) for r in records)
        qualified=sum(int(r["qualified_candidates"] or 0) for r in records)
        overlaps=sum(int(r["funnel"].get(k) or 0) for r in records for k in
                     ("existing_prospect_already_matched","duplicate_domain_in_run"))
        noncommercial=sum(int(r["funnel"].get("noncommercial_result") or 0)
                          for r in records)
        # No +/− totals from stage counters: the funnel stages can overlap.
        recent=records[:POOR_SOURCE_RUN_THRESHOLD]
        recent_overlaps=sum(int(r["funnel"].get(k) or 0) for r in recent for k in
                            ("existing_prospect_already_matched","duplicate_domain_in_run"))
        recent_noncommercial=sum(int(r["funnel"].get("noncommercial_result") or 0)
                                 for r in recent)
        weak=(
            len(records)>=POOR_SOURCE_RUN_THRESHOLD
            and not any(int(r["new_candidates"] or 0)>0 for r in recent)
            and (recent_overlaps>=3 or recent_noncommercial>=5)
        )
        sources.append({
            "country":country,"source_id":source_id,"runs":len(records),
            "last_run_id":records[0]["id"],"last_run_at":records[0]["started_at"],
            "found":seen,"new":new,"qualified":qualified,
            "overlap_events":overlaps,"noncommercial_events":noncommercial,
            "new_per_100_results":round(new*100/seen,2) if seen else 0,
            "needs_alternate_source":weak,
            "assessment":"repeat_zero_yield" if weak else
                         "productive" if new else "insufficient_or_zero_yield",
        })
    sources.sort(key=lambda x:(x["country"],x["source_id"]))
    intent_rows=[]
    for kind,stats in intents.items():
        data=dict(stats)
        data.update({"type":kind,
           "candidates_per_100_website_research":round(
               100*data.get("candidates_created",0)/
               max(1,data.get("website_researched",0)),2)})
        intent_rows.append(data)
    intent_rows.sort(key=lambda x:(-x["candidates_per_100_website_research"],x["type"]))
    return {
        "ok":True,"version":VERSION,"lookback_days":LOOKBACK_DAYS,
        "sample_completed_runs":len(rows),"sources":sources,"query_intents":intent_rows,
        "outcomes":{
            "found_results":sum(int(x["found_companies"] or 0) for x in rows),
            "new_candidates":sum(int(x["new_candidates"] or 0) for x in rows),
            "qualified_candidates":sum(int(x["qualified_candidates"] or 0) for x in rows),
            "quality_gap":bool(rows) and sum(int(x["new_candidates"] or 0) for x in rows)>0
                          and not any(int(x["qualified_candidates"] or 0) for x in rows),
        },
        "safety":{"no_source_registry_mutation":True,"quality_gates_unchanged":True,
                  "auto_approve":False,"auto_schedule":False,"auto_send":False},
    }


def configure(conn, scope, *, as_of=None):
    """Select a capped weekend exploration on the already-authorized market."""
    as_of=as_of or dt.datetime.now(TZ)
    if as_of.weekday()<5 or not scope or scope.get("blocked"):
        return scope
    scope=dict(scope)
    overlay=dict(scope.get("learning_overlay") or {})
    recovery=dict(scope.get("supply_recovery") or overlay.get("supply_recovery") or {})
    original_source=str(recovery.get("source_id") or "")
    score=next((x for x in report(conn,as_of=as_of)["sources"]
         if x["country"]==scope.get("country") and x["source_id"]==original_source),None)
    weak=bool(original_source and score and score["needs_alternate_source"])
    query_limit=WEB_QUERY_LIMIT if weak or "source_pilot" not in overlay else PILOT_QUERY_LIMIT
    if weak:
        # Controlled web exploration keeps the SAME manually-enabled market,
        # product and CRM dedupe. This changes only the next run's retrieval.
        overlay.pop("source_pilot",None)
        recovery.update({"provider":"web_search","source_id":None,
            "web_search_only":True,"source_blocked":"weekend_repeat_zero_yield",
            "fallback_from_source_id":original_source})
    else:
        pilot=overlay.get("source_pilot")
        if isinstance(pilot,dict) and pilot.get("enabled"):
            pilot=dict(pilot)
            pilot["max_queries_total"]=min(PILOT_QUERY_LIMIT,WEB_QUERY_LIMIT)
            overlay["source_pilot"]=pilot
    overlay["supply_recovery"]=recovery
    overlay["weekend_experiment"]={
        "version":VERSION,"enabled":True,
        "mode":"alternate_web_search" if weak else "buyer_application_probe",
        "query_limit":query_limit,"query_priority":list(QUERY_PRIORITY),
        "baseline_source_id":original_source or None,
        "baseline_source_assessment":score["assessment"] if score else "no_sample",
        "source_changed":weak,"manual_country_priority_authoritative":True,
        "hard_evidence_gates_unchanged":True,
    }
    scope["supply_recovery"]=recovery
    scope["learning_overlay"]=overlay
    return scope
