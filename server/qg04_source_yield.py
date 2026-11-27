"""QG-04 source outcomes from *actual* fetches and candidate provenance.

Advisory, bounded acquisition routing only. Registry entries are not disabled,
qualification is unchanged, and no outbound or customer mutation occurs.
"""
from __future__ import annotations
import datetime as dt
import json
from collections import defaultdict
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from prospect_category_promotion_service import eligible_contact

VERSION="qg04-actual-source-yield-v2"
TZ=ZoneInfo("Asia/Shanghai")
LOOKBACK_DAYS=14
MAX_ROWS=250
MIN_WEB_RUNS=4
MIN_REGISTRY_RUNS=3
COOLDOWN_HOURS=24
MAX_SEARCH_QUERIES=3

def _json(value):
    if isinstance(value,dict):return value
    try:return json.loads(value or "{}") or {}
    except (TypeError,ValueError):return {}

def _codes(value):
    try:val=json.loads(value or "[]")
    except (TypeError,ValueError):val=[]
    return val if isinstance(val,list) else []

def _host(value):
    value=str(value or "").strip()
    try:
        return (urlparse(value if "://" in value else "https://"+value).hostname or "").lower().removeprefix("www.")
    except ValueError:
        return ""

def _run_rows(conn,as_of):
    cutoff=(as_of.date()-dt.timedelta(days=LOOKBACK_DAYS)).isoformat()
    out=[]
    for r in conn.execute(
        """SELECT id,country_scope,status,started_at,found_companies,
                  new_candidates,progress_json,funnel_stats_json
           FROM discovery_runs WHERE status='completed'
              AND created_by='daily_acquisition' AND started_at>=?
           ORDER BY started_at DESC,id DESC LIMIT ?""",
        (cutoff,MAX_ROWS),
    ):
        d=dict(r);d["country"]=(_codes(d.get("country_scope")) or [""])[0]
        prog=_json(d.pop("progress_json"))
        context=prog.get("strategy_context") or {}
        d["source"]=context.get("source_pilot") or {}
        d["supply"]=context.get("supply_recovery") or {}
        d["source_stats"]=prog.get("source_pilot_stats") or {}
        d["funnel"]=_json(d.pop("funnel_stats_json"))
        out.append(d)
    return out

def _source_row(conn,cid):
    """Earliest first-party acquisition evidence, NOT last enrichment."""
    for item in conn.execute(
        """SELECT evidence_type,raw_text FROM prospect_evidence
           WHERE candidate_id=? AND evidence_type IN (
             'web_search_result','association_directory','exhibition_directory','public_directory','trade_directory','trade_council_directory')
             AND COALESCE(provenance,'') NOT IN ('discovery_run_enrichment','prospect-multisource-v3')
           ORDER BY created_at,id""",(cid,),
    ):
        source=_json(item["raw_text"])
        if item["evidence_type"] in {"association_directory","exhibition_directory","public_directory","trade_directory","trade_council_directory"}:
            sid=str(source.get("source_id") or "")
            if sid:return sid,"registry_source"
        if item["evidence_type"]=="web_search_result":
            if source.get("lookalike_profile_id"):return "lookalike_pilot","lookalike_pilot"
            sid=str(source.get("source_id") or "")
            if sid:return sid,"registry_source"
            return "web_search","web_search"
    return "unattributed","unknown"

def _bucket(country,source):
    return {"country":country,"source_id":source,"attempts":0,"actual_fetched":0,
            "recent_attempts":0,"recent_fetched":0,"recent_new_candidates":0,
            "fetch_not_ready":0,"found_results":0,"new_candidates":0,
            "buyer_icp":0,"official_site_evidence":0,
            "verified_official_contacts":0,"human_promoted":0,
            "replies":0,"quotes":0,"last_run":"","last_mode":""}

def report(conn,*,as_of=None):
    as_of=as_of or dt.datetime.now(TZ)
    runs=_run_rows(conn,as_of)
    # Keep a per-source recent window. A successful source result from last
    # week must not mask several zero-yield attempts today; source cooling is
    # based on the last three attempts for that source and market.
    recent_source_run_ids={}
    for run in runs:
        for sid in (run.get("source_stats") or {}):
            key=(run["country"],str(sid))
            ids=recent_source_run_ids.setdefault(key,[])
            if len(ids)<MIN_REGISTRY_RUNS:
                ids.append(run["id"])
    buckets={}
    def get(country,key):
        return buckets.setdefault((country,key),_bucket(country,key))
    run_map={}
    # Attempt attribution is separate from outcome attribution. Web results in
    # a mixed source-pilot run are never credited to the registry source.
    for run in runs:
        country=run["country"]
        run_map[run["id"]]=run
        stats=run["source_stats"] or {}
        fetched=0
        for sid,raw in stats.items():
            if not isinstance(raw,dict):continue
            source=get(country,str(sid))
            source["attempts"]+=1
            f=int(raw.get("fetched") or 0)
            source["actual_fetched"]+=f
            if run["id"] in recent_source_run_ids.get((country,str(sid)),[]):
                source["recent_attempts"]+=1
                source["recent_fetched"]+=f
            if raw.get("mode")=="not_pilot_ready":source["fetch_not_ready"]+=1
            source["last_run"]=max(source["last_run"],run["started_at"] or "")
            source["last_mode"]=str(raw.get("mode") or "")
            fetched+=f
        web=get(country,"web_search")
        web["attempts"]+=1
        # Registry fetch-count is NOT the same denominator as search-result
        # rows and can be thousands; do not subtract incomparable measures.
        if not fetched:
            web["found_results"]+=int(run["found_companies"] or 0)
        else:
            web.setdefault("mixed_run_results_unattributed",0)
            web["mixed_run_results_unattributed"]+=int(run["found_companies"] or 0)
        web["last_run"]=max(web["last_run"],run["started_at"] or "")
    if run_map:
        placeholders=",".join("?" for _ in run_map)
        sql=("SELECT id,discovery_run_id,discovery_status,crm_customer_id,"
             "buyer_fit,country_validation_status,domain,website "
             "FROM prospect_candidates WHERE discovery_run_id IN ("+placeholders+")")
        for candidate in conn.execute(sql,list(run_map)):
            cid=candidate["id"];run=run_map[candidate["discovery_run_id"]]
            source_id,attribute=_source_row(conn,cid)
            rec=get(run["country"],source_id)
            rec["new_candidates"]+=1
            if run["id"] in recent_source_run_ids.get((run["country"],source_id),[]):
                rec["recent_new_candidates"]+=1
            if candidate["buyer_fit"] in {"target_buyer","distributor_buyer"} and candidate["country_validation_status"] in {"confirmed","likely"}:
                rec["buyer_icp"]+=1
            domain=_host(candidate["domain"] or candidate["website"])
            if domain and any(
                _host(x["source_url"])==domain
                for x in conn.execute(
                    """SELECT source_url FROM prospect_evidence
                       WHERE candidate_id=? AND evidence_type='website_page'""",
                    (cid,),
                )
            ):rec["official_site_evidence"]+=1
            contacts=[dict(x) for x in conn.execute(
                "SELECT * FROM prospect_contacts WHERE candidate_id=? AND verification_status='accepted'",(cid,),
            )]
            if any(eligible_contact(x,candidate["domain"] or candidate["website"] or "") for x in contacts):
                rec["verified_official_contacts"]+=1
            customer_id=candidate["crm_customer_id"]
            if customer_id and candidate["discovery_status"]=="promoted_to_crm":
                linked=conn.execute(
                    """SELECT 1 FROM customers WHERE id=? AND source_ref=?
                      AND source_primary='Prospect Discovery'""",(customer_id,cid),
                ).fetchone()
                human_audit=conn.execute(
                    """SELECT 1 FROM change_log
                       WHERE entity='prospect_candidates' AND entity_id=?
                         AND field='crm_customer_id' AND new_value=?
                         AND actor IN ('web','human_category_review') LIMIT 1""",
                    (cid,customer_id),
                ).fetchone()
                if linked and human_audit:
                    rec["human_promoted"]+=1
                    rec["replies"]+=conn.execute(
                        "SELECT COUNT(*) FROM email_inbound WHERE customer_id=? AND kind='reply' AND match_status='applied'",
                        (customer_id,),
                    ).fetchone()[0]
                    rec["quotes"]+=conn.execute(
                        "SELECT COUNT(*) FROM quotes WHERE customer_id=?",(customer_id,),
                    ).fetchone()[0]
    output=[]
    for rec in buckets.values():
        denominator=rec["attempts"]
        produced=rec["new_candidates"]
        last_at=rec["last_run"]
        try:last_dt=dt.datetime.fromisoformat(last_at[:19])
        except ValueError:last_dt=None
        cooled=bool(last_dt and (
            as_of.replace(tzinfo=None)-last_dt < dt.timedelta(hours=COOLDOWN_HOURS)))
        registry=rec["source_id"] not in {"web_search","unattributed"}
        unready=bool(registry and rec["fetch_not_ready"]>=1
                     and rec["actual_fetched"]==0 and cooled)
        weak_registry=bool(
            registry
            and rec["recent_attempts"]>=MIN_REGISTRY_RUNS
            and rec["recent_fetched"]>=20
            and rec["recent_new_candidates"]==0
            and cooled
        )
        # Repeated zero-value web runs must be judged by the four most recent
        # web-attributed run IDs, not by all historic successful discoveries.
        recent_country_runs=[r for r in runs if r["country"]==rec["country"]][:MIN_WEB_RUNS]
        recent_web_ids={r["id"] for r in recent_country_runs}
        web_recent_outcomes=0
        if rec["source_id"]=="web_search" and recent_web_ids:
            placeholders=",".join("?" for _ in recent_web_ids)
            for cid in conn.execute(
                "SELECT id,discovery_run_id FROM prospect_candidates WHERE discovery_run_id IN ("+
                placeholders+")",list(recent_web_ids),
            ):
                sid,_=_source_row(conn,cid["id"])
                if sid=="web_search":web_recent_outcomes+=1
        stagnant=bool(rec["source_id"]=="web_search"
                      and len(recent_country_runs)>=MIN_WEB_RUNS
                      and web_recent_outcomes==0
                      and sum(int(r["found_companies"] or 0) for r in recent_country_runs)>=40
                      and cooled)
        # Past per-source candidate quality must not be inferred from count of
        # fetched directory entries; sample size is exposed for every rate.
        rec.update({
            "new_per_attempt":round(produced/max(1,denominator),3),
            "recent_window_runs":rec["recent_attempts"],
            "recent_window_fetched":rec["recent_fetched"],
            "recent_window_new_candidates":rec["recent_new_candidates"],
            "official_contact_rate_pct":round(100*rec["verified_official_contacts"]/max(1,produced),1),
            "buyer_rate_pct":round(100*rec["buyer_icp"]/max(1,produced),1),
            "sample_level":"measured" if produced>=5 else "small_sample",
            "cooldown_advisory":unready or weak_registry or stagnant,
            "advisory_reason":"source_not_pilot_ready" if unready else
               "repeated_registry_source_zero_yield" if weak_registry else
               "repeated_web_search_zero_yield" if stagnant else
               "insufficient_or_active",
            "permanent_disable":False,
        })
        output.append(rec)
    output.sort(key=lambda x:(x["country"],x["source_id"]))
    return {"ok":True,"version":VERSION,"window_days":LOOKBACK_DAYS,
            "run_sample":len(runs),"sources":output,
            "quality_uses_source_attributed_candidates":True,
            "web_results_not_claimed_by_pilot":True,
            "safety":{"read_only":True,"no_registry_deletes":True,
                      "no_quality_gate_changes":True,"auto_send":False}}

def configure(conn,scope,*,as_of=None):
    """Apply reversible, capped search adjustments to one authorized scope."""
    if not scope or scope.get("blocked"):return scope
    as_of=as_of or dt.datetime.now(TZ)
    scope=dict(scope)
    overlay=dict(scope.get("learning_overlay") or {})
    recovery=dict(scope.get("supply_recovery") or overlay.get("supply_recovery") or {})
    original=str(recovery.get("source_id") or "")
    same_country=[x for x in report(conn,as_of=as_of)["sources"]
                  if x["country"]==scope.get("country")]
    source=next((x for x in same_country if x["source_id"]==original),None)
    web=next((x for x in same_country if x["source_id"]=="web_search"),None)
    pilot_unready=bool(original and source and source["cooldown_advisory"]
                       and source["advisory_reason"] in {
                           "source_not_pilot_ready","repeated_registry_source_zero_yield"
                       })
    source_changed=False
    if pilot_unready:
        overlay.pop("source_pilot",None)
        recovery.update({"provider":"web_search","web_search_only":True,"source_id":None,
                         "source_blocked":"qg04_source_quality_cooldown",
                         "fallback_from_source_id":original})
        source_changed=True
    # All weekends get bounded base-search budget; weekdays only get the QG04
    # cap when a source requires safe recovery. Never force a send-cap increase.
    weekend=as_of.weekday()>=5
    web_stagnant=bool(web and web["advisory_reason"]=="repeated_web_search_zero_yield")
    cap=2 if (pilot_unready or web_stagnant) else MAX_SEARCH_QUERIES
    # If ordinary web queries repeatedly produce no candidates, explore a
    # different buyer-intent order on alternate runs without broadening country
    # or product coverage or increasing query/provider budget.
    buyer_first=bool(web_stagnant and web and int(web["attempts"])%2)
    query_priority=(["buyer_type","application","buyer_strategy","exact"]
                    if buyer_first else
                    ["application","buyer_type","buyer_strategy","exact"])
    overlay["qg04_quality"]={
        "version":VERSION,"enabled":True,
        "search_query_cap":cap if (weekend or pilot_unready or web_stagnant) else None,
        "extra_retry_cap":1,
        "query_priority":query_priority+["generic_distributor","generic_supplier"],
        "probe_order":"buyer_first" if buyer_first else "application_first",
        "reason":source["advisory_reason"] if pilot_unready else
                 "web_search_low_yield_probe" if web_stagnant else "balanced_exploration",
        "source_changed":source_changed,
        "baseline_source_id":original or None,
        "source_score_sample_runs":source["attempts"] if source else 0,
        "never_disable_registry":True,"country_unchanged":True,
        "product_unchanged":True,"approval_unchanged":True,"outbound_unchanged":True,
    }
    overlay["supply_recovery"]=recovery
    scope["learning_overlay"]=overlay;scope["supply_recovery"]=recovery
    return scope
