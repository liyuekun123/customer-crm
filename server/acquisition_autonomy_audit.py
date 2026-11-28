"""Read-only origin/quality/yield audit of the CRM's OWN acquisition work.

Engineering agents never perform candidate discovery or research here.
Source labels refer to recorded invocation paths, not assumed autonomous
intent. Search hits, qualified buyers, CRM customers and replies are distinct
populations with explicitly named denominators.
"""
from __future__ import annotations

import datetime as dt
import json
from collections import Counter

import acquisition_cohort_v3 as COHORT
import prospect_category_production as CATEGORY
import prospect_identity_risk as IDENTITY
import qg03_development_readiness as READINESS

VERSION="crm-autonomy-effectiveness-audit-v1"
AUTO_DISCOVERY_ACTOR="daily_acquisition"
BACKGROUND_CYCLE_ACTOR="orchestrator_background"


def _one(conn,sql,args=()):
    row=conn.execute(sql,args).fetchone()
    return int(row[0] or 0) if row is not None else 0


def _pct(n,denominator):
    return round(100*n/denominator,1) if denominator else None


def _safe_json(data):
    try:return json.loads(data or "{}")
    except (TypeError,ValueError):return {}


def _all_rows(conn,sql,args=()):
    return [dict(row) for row in conn.execute(sql,args)]


def _cohort(conn,cutoff,readiness=None):
    """7d/24h observed CRM-controller cohort; not all historic customers."""
    rows=_all_rows(conn,
        """SELECT p.* FROM prospect_candidates p
           JOIN discovery_runs r ON r.id=p.discovery_run_id
           WHERE r.created_by=? AND p.created_at>=?
           ORDER BY p.created_at DESC,p.id DESC""",
        (AUTO_DISCOVERY_ACTOR,cutoff),
    )
    accepted_buyer=0
    website_accepted=0
    official_contacts=0
    direct_category=0
    promoted=0
    human_hold=0
    source_contacts=0
    early_bad_identity=0
    statuses=Counter()
    for p in rows:
        status=str(p.get("discovery_status") or "")
        statuses[status]+=1
        approved=not IDENTITY.needs_repair(p.get("company_name"),p.get("domain"))
        if not approved:early_bad_identity+=1
        buyer=(p.get("buyer_fit") in {"target_buyer","distributor_buyer"})
        country=(p.get("country_validation_status")=="confirmed")
        if approved and buyer and country:accepted_buyer+=1
        if p.get("domain") and approved:website_accepted+=1
        gate=readiness.get(p["id"]) if readiness else None
        if gate is None:gate=READINESS.candidate(conn,p)
        if gate.get("official_contacts"):
            official_contacts+=1
            if approved and buyer and country:source_contacts+=1
        # Strict first-party *category offering*, NOT evidence the prospect
        # buys any particular SKU. This is an independently stronger stage.
        if CATEGORY._evidence(conn,p["id"],CATEGORY._host(p.get("domain") or p.get("website")))[0]:
            direct_category+=1
        if status=="promoted_to_crm" and p.get("crm_customer_id"):
            promoted+=1
        if status=="on_hold":human_hold+=1
    return {
        "crm_controller_discovered_candidates":len(rows),
        "identity_buyer_country_verified":accepted_buyer,
        "company_identity_suspicious":early_bad_identity,
        "official_domain_verified_contact":official_contacts,
        "source_credible_and_contact_verified":source_contacts,
        "official_company_category_offering":direct_category,
        "promoted_to_crm":promoted,
        "on_hold":human_hold,
        "identity_buyer_country_pct":_pct(accepted_buyer,len(rows)),
        "official_contact_pct":_pct(official_contacts,len(rows)),
        "promotion_pct":_pct(promoted,len(rows)),
        "statuses":dict(statuses),
        "denominator":"Only prospect_candidates joined by discovery_run_id to a daily_acquisition run and created in this period",
    }


def _repeat_work(conn,cutoff):
    repeated=Counter()
    for r in conn.execute(
        """SELECT result_json FROM agent_work_runs WHERE started_at>=?
           AND actor='daily_acquisition'""",
        (cutoff,),
    ):
        data=_safe_json(r["result_json"])
        for entry in data.get("results",[]):
            if not isinstance(entry,dict):continue
            item=entry.get("item") or {}
            cid=item.get("source_ref") if isinstance(item,dict) else None
            if cid and str(cid).startswith("PRO-"):repeated[cid]+=1
    count=sum(1 for n in repeated.values() if n>=2)
    return {
        "candidates_touched_at_least_twice":count,
        "extra_candidate_work_cycles":sum(n-1 for n in repeated.values() if n>=2),
        "most_repeated_candidate_ids":[
            {"candidate_id":cid,"work_cycles":n}
            for cid,n in sorted(repeated.items(),key=lambda x:(-x[1],x[0]))[:5]
            if n>=2
        ],
        "meaning":"Repeated Agent work cycles, not necessarily repeated website fetches or violations of per-prospect limits",
    }


def report(conn,*,now=None,readiness=None,include_mature_cohort=True):
    now=now or dt.datetime.now()
    since_24=(now-dt.timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
    since_7=(now-dt.timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
    cycle_records=_all_rows(conn,
        """SELECT requested_by,status,COUNT(*) n FROM worker_orchestrator_runs
           WHERE started_at>=? GROUP BY requested_by,status""",
        (since_24,),
    )
    by_cycle=Counter()
    for r in cycle_records:
        by_cycle[str(r["requested_by"] or "unknown")]+=int(r["n"])
    discovery=_all_rows(conn,
        """SELECT created_by,status,COUNT(*) runs,
                  SUM(COALESCE(found_companies,0)) search_hits,
                  SUM(COALESCE(new_candidates,0)) declared_new,
                  SUM(COALESCE(qualified_candidates,0)) declared_qualified
           FROM discovery_runs WHERE started_at>=?
           GROUP BY created_by,status""",
        (since_24,),
    )
    by_source=Counter()
    completed=0
    completion_failures=0
    search_hits=0
    new_claimed=0
    qualified_claimed=0
    for r in discovery:
        src=str(r["created_by"] or "unknown")
        count=int(r["runs"])
        by_source[src]+=count
        if src==AUTO_DISCOVERY_ACTOR:
            if r["status"]=="completed":
                completed+=count
                search_hits+=int(r["search_hits"] or 0)
                new_claimed+=int(r["declared_new"] or 0)
                qualified_claimed+=int(r["declared_qualified"] or 0)
            else:completion_failures+=count
    import provider_efficiency_guard as QUOTA
    provider_rows=QUOTA.audit_rows(conn,since=since_24)
    provider_outcomes=QUOTA.audit_counts(provider_rows)
    provider_calls=len(provider_rows)
    provider_noncompletion=provider_outcomes["failed"]
    provider_acquisition=sum(1 for x in provider_rows
                             if "prospect" in str(x["task_name"] or "").lower()
                             or "acquisition" in str(x["task_name"] or "").lower())
    twenty_four=_cohort(conn,since_24,readiness=readiness)
    seven_days=_cohort(conn,since_7,readiness=readiness)
    repeat=_repeat_work(conn,since_24)
    warnings=[]
    if completed>=8 and qualified_claimed==0:
        warnings.append({
            "code":"zero_qualified_in_completed_discovery_runs",
            "message":"自动发现任务数量较多，但 Discovery 阶段直接合格候选仍为 0；应检查目标来源和准入漏斗",
        })
    if completed>=8 and new_claimed and new_claimed*4<completed:
        warnings.append({
            "code":"low_new_candidate_yield",
            "message":"每四轮以上自动发现才增加一名候选，检索产出偏低，优先审查重复来源/查询",
        })
    if repeat["candidates_touched_at_least_twice"]>0:
        warnings.append({
            "code":"repeat_auto_research",
            "message":"部分候选在 24 小时内重复进入研究任务；核查是否获得新增证据，避免循环占用资源",
        })
    if by_source.get("manual_api",0)>0:
        warnings.append({
            "code":"manual_discovery_mixed_with_background",
            "message":"存在手动触发的发现任务；不能归功于 CRM 完全自主获客",
        })
    if twenty_four["crm_controller_discovered_candidates"]>=4 and (
        twenty_four["identity_buyer_country_pct"] is not None
        and twenty_four["identity_buyer_country_pct"]<40
    ):
        warnings.append({
            "code":"weak_new_candidate_identity_or_buyer_fit",
            "message":"新候选的真实主体/买家类型/国家联合通过率偏低，应修复来源筛选而非继续扩大搜索",
        })
    return {
        "ok":True,"version":VERSION,
        "as_of":now.strftime("%Y-%m-%d %H:%M:%S"),
        "period":"24h",
        "orchestration":{
            "background_cycles":by_cycle.get(BACKGROUND_CYCLE_ACTOR,0),
            "non_background_cycles":sum(n for k,n in by_cycle.items()
                                        if k!=BACKGROUND_CYCLE_ACTOR),
            "all_cycles":sum(by_cycle.values()),
        },
        "discovery":{
            "controller_runs_completed":completed,
            "controller_runs_incomplete":completion_failures,
            "manual_api_runs":by_source.get("manual_api",0),
            "other_actor_runs":sum(n for k,n in by_source.items()
                                   if k not in {"manual_api",AUTO_DISCOVERY_ACTOR}),
            "crm_controller_new_candidates_reported":new_claimed,
            "crm_controller_directly_qualified_reported":qualified_claimed,
            "crm_controller_search_hit_events":search_hits,
            "new_candidates_per_10_completed_runs":(
                round(10*new_claimed/completed,2) if completed else None
            ),
            "label_note":"daily_acquisition is a controller-created record; only the background orchestration cycle count directly proves a background-triggered run",
        },
        "crm_sourced_24h":twenty_four,
        "crm_sourced_7d":seven_days,
        **({"mature_cohort_v3":COHORT.report(conn,start=now-dt.timedelta(days=90),end=now,as_of=now)} if include_mature_cohort else {}),
        "research_efficiency":repeat,
        "provider":{
            "total_audited_calls_24h":provider_calls,
            "acquisition_named_calls_24h":provider_acquisition,
            "non_completed_calls_24h":provider_noncompletion,
            "non_completed_pct":_pct(provider_noncompletion,provider_outcomes["completed"]+provider_outcomes["failed"]),
            "outcomes":provider_outcomes,
            "token_or_spend_amount_available":False,
            "note":"Provider call audit records invocation/status, not tokens or billed costs. These are ALL provider tasks, not only prospect acquisition.",
        },
        "warnings":warnings,
        "boundary":{
            "assistant_prospect_development_forbidden":True,
            "data_access":"read_only",
            "no_prospect_research_run":True,
            "no_outbound":True,
            "engineering_focus":"autonomous_crm_quality_cost_conversion_and_logic",
        },
    }
