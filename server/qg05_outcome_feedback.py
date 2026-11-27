"""QG-05: guarded feedback from completed real Discovery runs.

Runs with different countries/products are not interchangeable experiments.
Historical results are descriptive, not causal; current contact evidence
is labelled as post-run. Safe routing never expands query/provider budgets.
"""
from __future__ import annotations

import datetime as dt
import json
from collections import defaultdict
from zoneinfo import ZoneInfo

from prospect_category_promotion_service import eligible_contact

VERSION = "qg05-measured-acquisition-feedback-v1"
TZ = ZoneInfo("Asia/Shanghai")
LOOKBACK_DAYS = 14
MAX_RUNS = 240
MIN_ARM_RUNS = 4
MIN_MATCHED_BASELINE_RUNS = 4
MIN_MATCHED_TREATMENT_RUNS = 4
ZERO_STREAK_LIMIT = 4
ZERO_STREAK_REDUCED_CAP = 2
EXPLORATION_INTERVAL = 4
PRIORITY = {
    "application_first": ["application", "buyer_type", "buyer_strategy",
                          "exact", "generic_distributor", "generic_supplier"],
    "buyer_first": ["buyer_type", "application", "buyer_strategy",
                    "exact", "generic_distributor", "generic_supplier"],
}


def _json(value, fallback=None):
    try:
        v = json.loads(value or "{}")
        return v if isinstance(v, dict) else (fallback if fallback is not None else {})
    except (TypeError, ValueError):
        return fallback if fallback is not None else {}


def _scope(value):
    try:
        v = json.loads(value or "[]")
        return [str(x) for x in v] if isinstance(v, list) else []
    except (TypeError, ValueError):
        return []


def _runs(conn, *, as_of):
    cutoff=(as_of.date()-dt.timedelta(days=LOOKBACK_DAYS)).isoformat()
    rows=[]
    for r in conn.execute(
        """SELECT id,started_at,completed_at,country_scope,product_scope,
                  found_companies,new_candidates,qualified_candidates,
                  progress_json,funnel_stats_json,intent_stats_json
           FROM discovery_runs
           WHERE created_by='daily_acquisition' AND status='completed'
             AND started_at>=? AND started_at<=?
           ORDER BY started_at DESC,id DESC LIMIT ?""",
        (cutoff,as_of.strftime("%Y-%m-%d %H:%M:%S"),MAX_RUNS),
    ):
        d=dict(r)
        progress=_json(d.pop("progress_json"))
        strategy=progress.get("strategy_context") or {}
        if not isinstance(strategy, dict):
            strategy={}
        qg04=strategy.get("qg04_quality") or {}
        qg05=strategy.get("qg05_feedback") or {}
        countries=_scope(d.pop("country_scope"))
        products=_scope(d.pop("product_scope"))
        if not countries or not products:
            continue
        stats=_json(d.pop("funnel_stats_json"))
        intents=_json(d.pop("intent_stats_json"))
        d["country"]=countries[0]
        d["product_codes"]=sorted(products)
        d["scope_key"]=countries[0]+" | "+", ".join(sorted(products))
        d["arm"]="qg04" if qg04.get("enabled") else "pre_qg04"
        d["probe_order"]=str(qg05.get("probe_order") or qg04.get("probe_order") or
                              (strategy.get("weekend_experiment") or {}).get("query_priority",[""])[0])
        if d["probe_order"] not in PRIORITY:
            d["probe_order"]="buyer_first" if d["probe_order"]=="buyer_type" else "application_first"
        d["qg05_enabled"]=bool(qg05.get("enabled"))
        d["query_count"]=max(0,int(progress.get("processed_queries") or 0))
        d["retry_count"]=max(0,int(progress.get("retry_count") or 0))
        d["duplicates"]=int(stats.get("duplicate_domain_in_run") or 0)
        d["noncommercial"]=int(stats.get("noncommercial_result") or 0)
        d["source_mode"]=str((strategy.get("supply_recovery") or {}).get("provider") or "unknown")
        d["intent_stats"]=intents
        d["current_verified_contacts"]=0
        d["current_buyer_icp"]=0
        d["current_promoted"]=0
        rows.append(d)

    if rows:
        ids=[r["id"] for r in rows]
        placeholders=",".join("?" for _ in ids)
        by_run={r["id"]:r for r in rows}
        for p in conn.execute(
            """SELECT id,discovery_run_id,domain,website,buyer_fit,
                      country_validation_status,discovery_status
               FROM prospect_candidates WHERE discovery_run_id IN ("""+
            placeholders+")",ids,
        ):
            item=by_run[p["discovery_run_id"]]
            if (p["buyer_fit"] in {"target_buyer","distributor_buyer"}
                    and p["country_validation_status"] in {"confirmed","likely"}):
                item["current_buyer_icp"]+=1
            contacts=[dict(c) for c in conn.execute(
                """SELECT * FROM prospect_contacts
                   WHERE candidate_id=? AND verification_status='accepted'""",
                (p["id"],),
            )]
            if any(eligible_contact(x,p["domain"] or p["website"] or "") for x in contacts):
                item["current_verified_contacts"]+=1
            if p["discovery_status"]=="promoted_to_crm":
                item["current_promoted"]+=1
    return rows


def _aggregate(rows):
    n=len(rows)
    return {
        "runs":n,
        "found_results":sum(int(x["found_companies"] or 0) for x in rows),
        "new_candidates":sum(int(x["new_candidates"] or 0) for x in rows),
        "run_time_qualified":sum(int(x["qualified_candidates"] or 0) for x in rows),
        "current_buyer_icp":sum(x["current_buyer_icp"] for x in rows),
        "current_verified_contacts":sum(x["current_verified_contacts"] for x in rows),
        "current_promoted_status":sum(x["current_promoted"] for x in rows),
        "queries":sum(x["query_count"] for x in rows),
        "retries":sum(x["retry_count"] for x in rows),
        "duplicate_events":sum(x["duplicates"] for x in rows),
        "noncommercial_events":sum(x["noncommercial"] for x in rows),
        "new_per_100_search_results":round(
            100*sum(int(x["new_candidates"] or 0) for x in rows)/
            max(1,sum(int(x["found_companies"] or 0) for x in rows)),2),
        "verified_contacts_per_100_results":round(
            100*sum(x["current_verified_contacts"] for x in rows)/
            max(1,sum(int(x["found_companies"] or 0) for x in rows)),2),
    }


def _market(rows, country, codes):
    return [r for r in rows if r["country"]==country and r["product_codes"]==sorted(codes)]


def _decide(rows):
    """Choose a research probe only with enough matched observations."""
    treatment=[r for r in rows if r["arm"]=="qg04"]
    arms={
        name: [r for r in treatment if r["probe_order"]==name]
        for name in PRIORITY
    }
    counts={name:len(data) for name,data in arms.items()}
    if min(counts.values())<MIN_ARM_RUNS:
        # Same-market alternating probe, not a pseudo-random global country
        # counter or a permanent preference from two one-off samples.
        if counts["application_first"]!=counts["buyer_first"]:
            selected=min(counts,key=counts.get)
        else:
            selected="application_first" if len(treatment)%2==0 else "buyer_first"
        mode="collect_matched_samples"
    else:
        performance={name:_aggregate(data) for name,data in arms.items()}
        # Demonstrable minimum output gap and qualified downstream signals,
        # not "higher clicks" or one more raw search result.
        ordered=sorted(PRIORITY,
            key=lambda name:(
                performance[name]["current_verified_contacts"],
                performance[name]["current_buyer_icp"],
                performance[name]["new_candidates"],
                -performance[name]["queries"],
                name),
            reverse=True,
        )
        leader=ordered[0]
        lo,hi=performance[leader],performance[ordered[1]]
        credible=(
            lo["current_verified_contacts"]>=2 and
            lo["current_verified_contacts"]>=hi["current_verified_contacts"]+2 and
            lo["new_candidates"]>=hi["new_candidates"]
        )
        if credible:
            selected=ordered[1] if len(treatment)%EXPLORATION_INTERVAL==EXPLORATION_INTERVAL-1 else leader
            mode="provisional_quality_preference"
        else:
            selected="application_first" if len(treatment)%2==0 else "buyer_first"
            mode="inconclusive_continue_exploration"
    recent=treatment[:ZERO_STREAK_LIMIT]
    zero_streak=len(recent)==ZERO_STREAK_LIMIT and all(
        int(x["new_candidates"] or 0)==0 and x["current_verified_contacts"]==0
        for x in recent
    )
    return {
        "mode":mode,
        "probe_order":selected,
        "probe_counts":counts,
        "zero_value_streak":zero_streak,
        "budget_cap":ZERO_STREAK_REDUCED_CAP if zero_streak else None,
        "comparability":"same_country_and_exact_product_set",
        "no_claim_of_causal_lift":True,
    }


def report(conn, *, as_of=None, limit=18):
    as_of=as_of or dt.datetime.now(TZ)
    runs=_runs(conn,as_of=as_of)
    groups=defaultdict(list)
    for run in runs:groups[run["scope_key"]].append(run)
    comparisons=[]
    for key,items in groups.items():
        baseline=[r for r in items if r["arm"]=="pre_qg04"]
        treatment=[r for r in items if r["arm"]=="qg04"]
        before=_aggregate(baseline);after=_aggregate(treatment)
        sufficiently_matched=(
            before["runs"]>=MIN_MATCHED_BASELINE_RUNS and
            after["runs"]>=MIN_MATCHED_TREATMENT_RUNS
        )
        policy=_decide(items)
        comparisons.append({
            "scope_key":key,"country":items[0]["country"],
            "product_codes":items[0]["product_codes"],
            "baseline":before,"qg04":after,
            "sample_status":"matched_descriptive_sample" if sufficiently_matched else "insufficient_matched_runs",
            "matched_descriptive":sufficiently_matched,
            "causal_lift_valid":False,
            "decision":policy,
        })
    comparisons.sort(key=lambda x:(
        -(x["qg04"]["runs"]+x["baseline"]["runs"]),x["scope_key"]))
    before=_aggregate([r for r in runs if r["arm"]=="pre_qg04"])
    after=_aggregate([r for r in runs if r["arm"]=="qg04"])
    return {
        "ok":True,"version":VERSION,"window_days":LOOKBACK_DAYS,
        "completed_runs":len(runs),"baseline":before,"qg04":after,
        "matched_scopes":sum(int(x["matched_descriptive"]) for x in comparisons),
        "scope_count":len(comparisons),
        "comparisons":comparisons[:max(1,min(int(limit),100))],
        "notes":{
            "before_after_not_causal":True,
            "same_country_product_required":True,
            "current_contact_state_not_run_time":True,
            "stage_counters_overlap":True,
            "incomplete_runs_excluded":True,
            "missing_provider_token_costs":True,
        },
        "safety":{"read_only":True,"cannot_raise_query_budget":True,
                  "no_automatic_outbound":True,"original_eligibility_unchanged":True},
    }


def configure(conn, scope, *, as_of=None):
    if not scope or scope.get("blocked"):
        return scope
    as_of=as_of or dt.datetime.now(TZ)
    scope=dict(scope)
    overlay=dict(scope.get("learning_overlay") or {})
    quality=dict(overlay.get("qg04_quality") or {})
    if not quality.get("enabled"):
        return scope
    country=str(scope.get("country") or "")
    codes=sorted(str(x) for x in scope.get("product_codes") or [])
    rows=_market(_runs(conn,as_of=as_of),country,codes)
    decision=_decide(rows)
    # Existing pilot, QG04, weekend and provider caps remain authoritative.
    base_cap=quality.get("search_query_cap")
    if base_cap is not None and decision["budget_cap"] is not None:
        safe_cap=min(int(base_cap),int(decision["budget_cap"]))
    else:
        safe_cap=decision["budget_cap"] if base_cap is None else int(base_cap)
    overlay["qg05_feedback"]={
        "version":VERSION,"enabled":True,
        "country":country,"product_codes":codes,
        "mode":decision["mode"],"probe_order":decision["probe_order"],
        "query_priority":PRIORITY[decision["probe_order"]],
        "search_query_cap":safe_cap,
        "extra_retry_cap":1,
        "probe_counts":decision["probe_counts"],
        "zero_value_streak":decision["zero_value_streak"],
        "same_scope_only":True,"does_not_increase_qg04_budget":True,
        "existing_qualification_and_outbound_unchanged":True,
    }
    scope["learning_overlay"]=overlay
    return scope
