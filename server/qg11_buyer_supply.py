"""QG-11: use verified discovery yield to diversify buyer search, not loosen gates.

One optional local-language application query replaces a repetitive search
slot after measurable zero-yield streaks. Existing country/product, QG-04/05/06
query caps, company validation, research budgets and outbound stay authoritative.
"""
from __future__ import annotations

import datetime as dt
import json
from collections import Counter
from zoneinfo import ZoneInfo

import qg06_novelty_conversion as NOVELTY

VERSION="qg11-buyer-supply-v1"
TZ=ZoneInfo("Asia/Shanghai")
LOOKBACK_HOURS=48
MIN_COMPLETED_RUNS=6
MIN_ZERO_STREAK=5
MIN_SEARCH_RESULTS=45
MAX_PROBES_PER_RUN=1

# Search for real end users and distributors, not generic additive sellers.
# Localization diversifies sources while staying in the *same* target market.
LOCAL_APPLICATION_QUERIES={
    "Netherlands":[
        "kunststof compounder masterbatch producent Nederland",
        "polymeer additieven distributie kunststofcompoundeur Nederland",
    ],
    "Italy":[
        "produttore masterbatch compound plastici stabilizzanti Italia",
        "distributore additivi polimerici compound plastica Italia",
    ],
    "France":[
        "fabricant masterbatch compoundage plastique additifs France",
        "distributeur additifs polymères transformateurs plastiques France",
    ],
    "Thailand":[
        "ผู้ผลิตมาสเตอร์แบทช์ โรงงาน คอมพาวด์พลาสติก ประเทศไทย",
        "โรงงานเม็ดพลาสติกผสมสารเติมแต่ง ผู้ผลิต ประเทศไทย",
    ],
    "Vietnam":[
        "nhà sản xuất hạt nhựa masterbatch compound phụ gia nhựa Việt Nam",
        "công ty phân phối phụ gia polymer nhựa Việt Nam",
    ],
    "Germany":[
        "kunststoff compoundierung masterbatch hersteller Deutschland",
        "polymeradditive kunststoff verarbeiter distributor Deutschland",
    ],
    "Spain":[
        "fabricante masterbatch compuestos plásticos aditivos España",
        "distribuidor aditivos polímeros transformadores plástico España",
    ],
    "South Korea":[
        "플라스틱 컴파운딩 마스터배치 제조업체 한국",
        "고분자 첨가제 유통 플라스틱 제조업체 한국",
    ],
}
DEFAULT_PROBES=[
    "polymer masterbatch compound manufacturer factory purchasing {country}",
    "plastic compounder technical polymer additives distributor {country}",
]


def _obj(raw):
    if isinstance(raw,dict):return raw
    try:decoded=json.loads(raw or "{}")
    except (ValueError,TypeError):return {}
    return decoded if isinstance(decoded,dict) else {}


def _recent(conn,*,as_of=None):
    as_of=as_of or dt.datetime.now(TZ)
    now=as_of.replace(tzinfo=None)
    since=(now-dt.timedelta(hours=LOOKBACK_HOURS)).strftime("%Y-%m-%d %H:%M:%S")
    return [dict(r) for r in conn.execute(
        """SELECT id,started_at,country_scope,product_scope,found_companies,
                  new_candidates,qualified_candidates,funnel_stats_json,
                  progress_json
           FROM discovery_runs
           WHERE created_by='daily_acquisition' AND status='completed'
             AND started_at>=? AND started_at<=?
           ORDER BY started_at DESC,id DESC LIMIT 70""",
        (since,now.strftime("%Y-%m-%d %H:%M:%S")),
    )]


def _streak(rows):
    streak=0
    for r in rows:
        if int(r.get("new_candidates") or 0)>0:break
        streak+=1
    return streak


def report(conn,*,as_of=None):
    rows=_recent(conn,as_of=as_of)
    recent=rows[:12]
    found=sum(int(r["found_companies"] or 0) for r in recent)
    produced=sum(int(r["new_candidates"] or 0) for r in recent)
    funnel=Counter()
    for run in recent:
        for key,value in _obj(run.get("funnel_stats_json")).items():
            if isinstance(value,(int,float)):funnel[key]+=int(value)
    zero_streak=_streak(rows)
    trials=[]
    for r in rows:
        progress=_obj(r.get("progress_json"))
        strategy=_obj(progress.get("strategy_context"))
        pilot=_obj(strategy.get("qg11_buyer_supply"))
        probe=_obj(pilot.get("actual_probe"))
        if not probe.get("applied"):
            continue
        processed=max(0,int(progress.get("processed_queries") or
                            progress.get("next_query_index") or 0))
        trials.append({
            "id":r["id"],"started_at":r["started_at"],
            "query":probe.get("selected_query"),
            "probe_executed":processed>=1,
            "whole_run_results":int(r.get("found_companies") or 0),
            "whole_run_new_candidates":int(r.get("new_candidates") or 0),
        })
    stagnated=(len(rows)>=MIN_COMPLETED_RUNS
               and zero_streak>=MIN_ZERO_STREAK
               and sum(int(r["found_companies"] or 0) for r in rows[:MIN_COMPLETED_RUNS])
                   >=MIN_SEARCH_RESULTS)
    verified_source={"checked":0,"company_profile_matched":0,"confirmed_purchase":0,
                     "unavailable_or_mismatched":0}
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name='qg10_source_checks' AND type='table'"
    ).fetchone():
        stats=conn.execute(
            """SELECT COUNT(*) AS n,
               COALESCE(SUM(CASE WHEN status='company_page_matched' THEN 1 ELSE 0 END),0) AS matching
               FROM qg10_source_checks"""
        ).fetchone()
        verified_source["checked"]=int(stats["n"] or 0)
        verified_source["company_profile_matched"]=int(stats["matching"] or 0)
        verified_source["unavailable_or_mismatched"]=(
            verified_source["checked"]-verified_source["company_profile_matched"])
    return {
        "ok":True,"version":VERSION,"window_hours":LOOKBACK_HOURS,
        "completed_runs":len(rows),"last_12_runs":len(recent),
        "last_12_results":found,"last_12_new_candidates":produced,
        "last_12_qualified":sum(int(x["qualified_candidates"] or 0) for x in recent),
        "consecutive_zero_yield_runs":zero_streak,
        "existing_prospect_match_events":funnel["existing_prospect_already_matched"],
        "existing_crm_match_events":funnel["existing_crm_customer"],
        "duplicate_domain_events":funnel["duplicate_domain_in_run"],
        "noncommercial_events":funnel["noncommercial_result"],
        "retrieval_stagnant":stagnated,
        "qg11_completed_trial_runs":len(trials),
        "qg11_probes_executed":sum(x["probe_executed"] for x in trials),
        "qg11_trial_whole_run_new":sum(x["whole_run_new_candidates"] for x in trials),
        "recent_qg11_trials":trials[:6],
        "trial_attribution_note":"新企业数是整轮结果，不能直接归因于本地化单条查询",
        "independent_source_verification":verified_source,
        "retrieval_actions":{
            "local_buyer_application_probe":stagnated,
            "max_queries_replaced_per_run":MAX_PROBES_PER_RUN,
            "preserves_existing_qg04_qg05_qg06_caps":True,
            "confidence":"observed_zero_yield" if stagnated else "sample_not_stagnant",
        },
        "safety":{"no_grade_purchase_inference":True,
                  "no_category_promotion":True,"no_official_research_reset":True,
                  "no_auto_approve":True,"no_outbound":True},
    }


def configure(conn,scope,*,as_of=None):
    if not scope or scope.get("blocked"):return scope
    data=report(conn,as_of=as_of)
    scope=dict(scope)
    overlay=dict(scope.get("learning_overlay") or {})
    overlay["qg11_buyer_supply"]={
        "version":VERSION,"enabled":bool(data["retrieval_stagnant"]),
        "mode":"localized_buyer_probe" if data["retrieval_stagnant"] else "observe",
        "source_checked":data["independent_source_verification"]["checked"],
        "source_confirmed_customs_shipments":0,
        "consecutive_zero_yield_runs":data["consecutive_zero_yield_runs"],
        "query_replacements":MAX_PROBES_PER_RUN if data["retrieval_stagnant"] else 0,
        "same_country_product_scope":True,
        "does_not_increase_search_queries":True,
        "candidate_quality_and_outbound_gates_unchanged":True,
    }
    scope["learning_overlay"]=overlay
    return scope


def diversify_queries(conn,*,country,product_codes,queries,as_of=None):
    """Choose one novel localized query; don't add provider requests.

    QG-06 still reorders by what really ran, and all original QG-05 query caps
    remain in force. No directory listing is treated as an applicant company.
    """
    query_list=[dict(q) for q in queries]
    if not query_list:return query_list,{"applied":False,"reason":"no_queries"}
    code=str(next(iter(product_codes), "") or "")
    if not code:return query_list,{"applied":False,"reason":"no_active_product"}
    templates=LOCAL_APPLICATION_QUERIES.get(country) or [
        x.format(country=country) for x in DEFAULT_PROBES
    ]
    seen=NOVELTY.recent_executed(conn,country=country,product_codes=product_codes,as_of=as_of)["queries"]
    existing={" ".join(str(q.get("query") or "").split()).casefold() for q in query_list}
    candidate=next((x for x in templates
        if " ".join(x.split()).casefold() not in seen
        and " ".join(x.split()).casefold() not in existing),None)
    if not candidate:
        return query_list,{"applied":False,"reason":"local_probes_in_cooldown"}
    new={
        "product_code":code,"country":country,
        "query":candidate,"query_type":"application",
        "qg11_source_probe":True,"local_language":country in LOCAL_APPLICATION_QUERIES,
        "purchase_not_inferred":True,
    }
    return [new]+query_list[:-1],{
        "applied":True,"query_type":"application","selected_query":candidate,
        "replaces_one_first_query_slot":True,
        "extra_provider_calls":0,
    }
