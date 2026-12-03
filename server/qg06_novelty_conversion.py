"""QG-06: bounded, evidence-based query novelty and research readiness.

Only observed *executed* queries count as searched. A scheduled/failed run's
unexecuted plan is not evidence of a search. The controller cannot increase
provider calls, reset research attempts, promote customers, or send mail.
"""
from __future__ import annotations
import datetime as dt
import json
import unicodedata
from collections import Counter
from zoneinfo import ZoneInfo
import prospect_identity_risk as IDENTITY_RISK

VERSION="qg06-search-novelty-v2-identity-gate"
TZ=ZoneInfo("Asia/Shanghai")
LOOKBACK_HOURS=48
REPEAT_PROBE_HOURS=6
EXHAUSTED_PROBE_CAP=1
MAX_HISTORY_RUNS=90


def _array(value):
    if isinstance(value,list):return value
    try:r=json.loads(value or "[]")
    except (TypeError,ValueError):return []
    return r if isinstance(r,list) else []


def _object(value):
    if isinstance(value,dict):return value
    try:r=json.loads(value or "{}")
    except (TypeError,ValueError):return {}
    return r if isinstance(r,dict) else {}


def _stamp(value):
    try:return dt.datetime.fromisoformat(str(value or "")[:19])
    except ValueError:return None


def _normalized(text):
    return " ".join(unicodedata.normalize("NFKC",str(text or "")).casefold().split())


def recent_executed(conn, *, country, product_codes, as_of=None):
    as_of=as_of or dt.datetime.now(TZ)
    now=as_of.replace(tzinfo=None)
    since=(now-dt.timedelta(hours=LOOKBACK_HOURS)).strftime("%Y-%m-%d %H:%M:%S")
    wanted=sorted(str(x) for x in product_codes)
    seen={}
    stats={"checked_runs":0,"executed_queries":0,"same_scope_runs":0,
           "duplicates":0,"results":0,"new_candidates":0}
    import database_access as DB_ACCESS
    for r in conn.execute(
        DB_ACCESS.sql_for(
            conn,
            sqlite="""SELECT id,status,started_at,product_scope,country_scope,
                      queries_json,progress_json,funnel_stats_json,found_companies,
                      new_candidates FROM discovery_runs
               WHERE created_by IN ('daily_acquisition','lookalike_pilot') AND status='completed'
                 AND started_at>=? AND started_at<=?
                 AND EXISTS(SELECT 1 FROM json_each(country_scope) WHERE lower(trim(value))=lower(trim(?)))
               ORDER BY started_at DESC,id DESC LIMIT ?""",
            pg="""SELECT id,status,started_at,product_scope,country_scope,
                      queries_json,progress_json,funnel_stats_json,found_companies,
                      new_candidates FROM discovery_runs
               WHERE created_by IN ('daily_acquisition','lookalike_pilot') AND status='completed'
                 AND started_at>=? AND started_at<=?
                 AND EXISTS(SELECT 1 FROM jsonb_array_elements_text(
                     CASE WHEN pg_input_is_valid(country_scope,'jsonb') AND jsonb_typeof(country_scope::jsonb)='array'
                          THEN country_scope::jsonb ELSE '[]'::jsonb END) AS v WHERE lower(trim(v))=lower(trim(?)))
               ORDER BY started_at DESC,id DESC LIMIT ?""",
        ),
        (since,now.strftime("%Y-%m-%d %H:%M:%S"),country,MAX_HISTORY_RUNS),
    ):
        stats["checked_runs"]+=1
        if str(country).strip().casefold() not in [str(x).strip().casefold() for x in _array(r["country_scope"])]:
            continue
        same_scope=sorted(str(x) for x in _array(r["product_scope"]))==wanted
        if same_scope:
            stats["same_scope_runs"]+=1
        if same_scope: stats["duplicates"]+=int(_object(r["funnel_stats_json"]).get("duplicate_domain_in_run") or 0)
        if same_scope: stats["results"]+=int(r["found_companies"] or 0)
        if same_scope: stats["new_candidates"]+=int(r["new_candidates"] or 0)
        progress=_object(r["progress_json"])
        attempted=max(0,int(progress.get("processed_queries") or
            progress.get("next_query_index") or 0))
        outcomes=progress.get("v3_query_outcomes")
        if isinstance(outcomes,list):
            executed=[{"query":x.get("query")} for x in outcomes if isinstance(x,dict) and x.get("status")=="success"]
        else:
            errors=[str(e) for e in progress.get("errors") or []]
            executed=[q for q in _array(r["queries_json"])[:attempted] if isinstance(q,dict) and not any(e.startswith("search "+str(q.get("query"))+":") for e in errors)]
        for q in executed:
            if not isinstance(q,dict):continue
            key=_normalized(q.get("query"))
            if key:
                seen.setdefault(key,r["started_at"])
                stats["executed_queries"]+=1
    return {"queries":seen,"stats":stats}


def query_decision(conn, *, country, product_codes, queries, as_of=None):
    history=recent_executed(
        conn,country=country,product_codes=product_codes,as_of=as_of)
    seen=history["queries"]
    novel=[]
    repeated=[]
    planned=set()
    for index,query in enumerate(queries):
        key=_normalized(query.get("query"))
        if not key or key in planned: continue
        planned.add(key)
        (repeated if key in seen else novel).append((index,query))
    # Preserve QG-05 strategy priority inside each novelty group. When all
    # results have already been searched, the oldest observed query provides
    # one bounded probe rather than a complete repetitive search.
    if novel:
        ordered=[x for _,x in novel]
    else:
        repeated.sort(key=lambda pair:(seen.get(_normalized(pair[1].get("query"))) or "",pair[0]))
        ordered=[x for _,x in repeated]
        if ordered:
            first=dict(ordered[0])
            stamp=_stamp(seen.get(_normalized(first.get("query"))))
            now=(as_of or dt.datetime.now(TZ)).replace(tzinfo=None)
            if stamp and now < stamp+dt.timedelta(hours=REPEAT_PROBE_HOURS):
                first["v3_source_only"]=True
                first["v3_probe_after"]=(stamp+dt.timedelta(hours=REPEAT_PROBE_HOURS)).isoformat()
            else:
                first["v3_repeat_probe"]=True
            ordered=[first]
    return {
        "queries":ordered,
        "original_count":len(queries),
        "novel_count":len(novel),
        "recently_used_count":len(repeated),
        "all_recently_searched":bool(repeated and not novel),
        "source_only":bool(ordered and ordered[0].get("v3_source_only")),
        "max_probe_queries":EXHAUSTED_PROBE_CAP if queries and not novel else None,
        "recent":history["stats"],
        "cooldown_hours":LOOKBACK_HOURS,
    }


def configure(conn,scope,*,as_of=None):
    if not scope or scope.get("blocked"):return scope
    scope=dict(scope)
    overlay=dict(scope.get("learning_overlay") or {})
    qg05=overlay.get("qg05_feedback") or {}
    if not qg05.get("enabled"):return scope
    # Actual query filtering occurs at create_run after its normal
    # country/product/active source validations and strategy sorting.
    country=str(scope.get("country") or "")
    codes=list(scope.get("product_codes") or [])
    history=recent_executed(conn,country=country,product_codes=codes,as_of=as_of)
    overlay["qg06_novelty"]={
        "version":VERSION,"enabled":True,
        "country":country,"product_codes":sorted(codes),
        "executed_query_history_count":history["stats"]["executed_queries"],
        "same_scope_recent_runs":history["stats"]["same_scope_runs"],
        "cooldown_hours":LOOKBACK_HOURS,
        "max_research_attempts_unchanged":True,
        "no_increased_provider_budget":True,
        "preserves_qg05_priority_within_novelty":True,
        "no_auto_promote_or_send":True,
    }
    scope["learning_overlay"]=overlay
    return scope


def research_priority(item):
    """Sorting tie-breaker only, not a new eligibility/retry gate."""
    state=str(item.get("state") or item.get("agent_state") or "")
    if state not in {"contacts","deep_research"}:
        return 0
    attempts=int(item.get("contact_research_attempts") or 0)
    if attempts>=2:return 0
    buyer=str(item.get("buyer_fit") or "") in {"target_buyer","distributor_buyer"}
    country=str(item.get("country_validation_status") or "")=="confirmed"
    official_site=bool(item.get("website")) and bool(item.get("domain"))
    return (20 if buyer else 0)+(12 if country else 0)+(
        10 if official_site else 0)+(6 if attempts==0 else 0)


def report(conn,*,as_of=None):
    as_of=as_of or dt.datetime.now(TZ)
    now=as_of.replace(tzinfo=None)
    cutoff=(now-dt.timedelta(hours=LOOKBACK_HOURS)).strftime("%Y-%m-%d %H:%M:%S")
    runs=list(conn.execute(
        """SELECT id,started_at,found_companies,new_candidates,funnel_stats_json,
                  product_scope,country_scope FROM discovery_runs
           WHERE created_by='daily_acquisition' AND status='completed'
             AND started_at>=? AND started_at<=?
           ORDER BY started_at DESC,id DESC LIMIT ?""",
        (cutoff,now.strftime("%Y-%m-%d %H:%M:%S"),MAX_HISTORY_RUNS),
    ))
    dup=sum(int(_object(x["funnel_stats_json"]).get("duplicate_domain_in_run") or 0)
            for x in runs)
    found=sum(int(x["found_companies"] or 0) for x in runs)
    new=sum(int(x["new_candidates"] or 0) for x in runs)
    candidates=[dict(p) for p in conn.execute(
        """SELECT id,company_name,country,buyer_fit,country_validation_status,
                  website,domain,contact_research_attempts,contact_research_status,
                  discovery_status,review_priority
           FROM prospect_candidates ORDER BY updated_at DESC,id DESC"""
    )]
    counters=Counter()
    research=[]
    for p in candidates:
        attempts=int(p["contact_research_attempts"] or 0)
        status=p["discovery_status"]
        if status=="on_hold":
            counters["on_hold"]+=1
            if attempts>=2:counters["held_exhausted"]+=1
            continue
        if status not in {"discovered","qualified"}:continue
        counters["active"]+=1
        if p["buyer_fit"] in {"target_buyer","distributor_buyer"}:
            counters["active_target_buyers"]+=1
        if IDENTITY_RISK.needs_repair(
            p["company_name"],p["domain"] or p["website"]
        ):
            counters["identity_repair_required"]+=1
            continue
        if attempts>=2:
            counters["active_exhausted"]+=1
            continue
        if p["country_validation_status"]=="mismatch" or not p["website"]:
            counters["identity_or_country_blocked"]+=1
            continue
        if p["buyer_fit"] not in {"target_buyer","distributor_buyer"}:
            counters["buyer_fit_missing"]+=1
            continue
        counters["possible_further_research"]+=1
        research.append({
            "id":p["id"],"company_name":p["company_name"],"country":p["country"],
            "attempts":attempts,"status":status,
            "priority":research_priority(dict(p,state="deep_research")),
            "recommendation":"official_contact_or_category_evidence_research",
            "must_pass_agent_recovery_and_normal_research_gate":True,
        })
    research.sort(key=lambda x:(-x["priority"],x["attempts"],x["id"]))
    import prospect_buyer_icp_v3 as ICP
    return {
        "buyer_icp_v3":ICP.report(conn,as_of=as_of),
        "ok":True,"version":VERSION,"window_hours":LOOKBACK_HOURS,
        "completed_runs":len(runs),"found_results":found,
        "duplicate_domain_events":dup,
        "duplicate_events_per_100_results":round(100*dup/max(1,found),1),
        "new_candidates":new,"new_per_100_results":round(100*new/max(1,found),2),
        "candidate_states":dict(counters),"top_research":research[:12],
        "caveats":{
            "duplicate_events_are_not_unique_companies":True,
            "research_recommendations_not_authorizations":True,
            "historical_searchs_observed_not_inferred":True,
        },
        "safety":{"no_automatic_contact":True,"no_auto_promotion":True,
                  "cannot_increase_search_cap":True,"on_hold_unchanged":True,
                  "identity_risk_excluded":True},
    }
