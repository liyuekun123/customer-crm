"""QG-09 independent third-party research leads, NOT verified trade evidence.

Never consumes/resets official-site research attempts, upgrades purchase score,
promotes CRM records, or creates/sends outbound communications.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import uuid
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import prospect_web_search as PWS
import acquisition_provider_monitor as PROVIDER_MONITOR
import prospect_identity_risk as IDENTITY_RISK
from db import get_conn, now_str

VERSION="qg09-dynamic-budget-v3"
# The hard budget is deliberately separate from expensive AI/JEV inference.
WEEKDAY_DAILY_CAP=8
WEEKEND_DAILY_CAP=12
DAILY_ATTEMPT_CAP=WEEKEND_DAILY_CAP  # hard ceiling, for legacy callers/tests
PER_CYCLE_CAP=2
QUERIES_PER_ATTEMPT=3
SEARCH_RESULTS_PER_QUERY=5
RECHECK_DAYS=7
MAX_ATTEMPTS_PER_30_DAYS=2
TZ=ZoneInfo("Asia/Shanghai")
RECENT_SOURCE_RUNS=6
SOURCE_ERROR_TRIP=3
SOURCE_ERROR_COOLDOWN_HOURS=6
ZERO_YIELD_REDUCED_DAILY_CAP=4
EVIDENCE_TYPE="third_party_research_hint"
DDL="""CREATE TABLE IF NOT EXISTS qg09_external_research_runs(
 id TEXT PRIMARY KEY,candidate_id TEXT NOT NULL,status TEXT NOT NULL,
 query_json TEXT NOT NULL,query_count INTEGER NOT NULL,
 lead_count INTEGER NOT NULL DEFAULT 0,new_lead_count INTEGER NOT NULL DEFAULT 0,
 error TEXT,created_at TEXT NOT NULL,finished_at TEXT
)"""
SKIP_HOSTS={
    "google.com","bing.com","duckduckgo.com","facebook.com",
    "linkedin.com","instagram.com","youtube.com",
}
BUYER_ROLES={"target_buyer","distributor_buyer"}


def _host(url):
    try:
        parsed=urlparse(str(url or ""))
        if parsed.scheme not in {"http","https"}:return ""
        return (parsed.hostname or "").casefold().removeprefix("www.")
    except ValueError:return ""


def _same_domain(a,b):
    return bool(a and b and (a==b or a.endswith("."+b) or b.endswith("."+a)))


def _normalized(s):
    return " ".join(str(s or "").casefold().split())


def _table(conn):
    return bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='qg09_external_research_runs'"
    ).fetchone())

def budget(conn,*,as_of=None):
    as_of=as_of or dt.datetime.now(TZ)
    base=WEEKEND_DAILY_CAP if as_of.weekday()>=5 else WEEKDAY_DAILY_CAP
    history=list(conn.execute(
        """SELECT status,new_lead_count,created_at FROM qg09_external_research_runs
           ORDER BY created_at DESC,id DESC LIMIT ?""",
        (RECENT_SOURCE_RUNS,),
    )) if _table(conn) else []
    # A source is paused only on a full sample of unequivocal failures.
    three_failures=(len(history)>=SOURCE_ERROR_TRIP and
                    all(x["status"]=="source_unavailable"
                        for x in history[:SOURCE_ERROR_TRIP]))
    last_at=None
    if history:
        try:last_at=dt.datetime.fromisoformat(str(history[0]["created_at"])[:19])
        except ValueError:pass
    source_errors=bool(three_failures and last_at and
                       as_of.replace(tzinfo=None)-last_at<
                       dt.timedelta(hours=SOURCE_ERROR_COOLDOWN_HOURS))
    recovering=bool(three_failures and not source_errors)
    low_yield=(len(history)>=RECENT_SOURCE_RUNS and
               all(int(x["new_lead_count"] or 0)==0 for x in history)
               and not source_errors)
    if source_errors:
        limit=0
        reason="third_party_source_error_circuit"
        cycle=0
    elif recovering:
        limit=min(base,1)
        reason="source_error_recovery_probe"
        cycle=1
    elif low_yield:
        limit=min(base,ZERO_YIELD_REDUCED_DAILY_CAP)
        reason="repeated_zero_new_hints"
        cycle=1
    else:
        limit=base
        reason="initial_controlled_expansion"
        cycle=PER_CYCLE_CAP
    day=as_of.strftime("%Y-%m-%d")
    used=conn.execute(
        "SELECT COUNT(*) FROM qg09_external_research_runs WHERE created_at>=? AND created_at<?",
        (day,(as_of+dt.timedelta(days=1)).strftime("%Y-%m-%d")),
    ).fetchone()[0] if _table(conn) else 0
    requested=conn.execute(
        "SELECT COALESCE(SUM(query_count),0) FROM qg09_external_research_runs WHERE created_at>=? AND created_at<?",
        (day,(as_of+dt.timedelta(days=1)).strftime("%Y-%m-%d")),
    ).fetchone()[0] if _table(conn) else 0
    return {
        "version":VERSION,"timezone":"Asia/Shanghai",
        "day_type":"weekend" if as_of.weekday()>=5 else "weekday",
        "baseline_cap":base,"effective_daily_cap":limit,
        "daily_used":used,"daily_remaining":max(0,limit-used),
        "per_cycle_cap":cycle,"query_cap_per_company":QUERIES_PER_ATTEMPT,
        "query_slots_reserved_today":int(requested),
        "circuit_reason":reason,"source_failed_consecutively":source_errors,
        "source_zero_yield_cooldown":low_yield,
        "source_recovery_probe":recovering,
        "source_error_cooldown_hours":SOURCE_ERROR_COOLDOWN_HOURS,
        "candidate_cooldown_days":RECHECK_DAYS,
        "candidate_monthly_attempt_cap":MAX_ATTEMPTS_PER_30_DAYS,
        "cost_unavailable":True,
        "promotion_requires_independent_proof":True,
    }


def _eligible(conn,*,as_of=None):
    as_of=as_of or dt.datetime.now()
    rows=[dict(x) for x in conn.execute(
        """SELECT id,company_name,country,domain,website,
                  discovery_status,contact_research_attempts,
                  buyer_fit,country_validation_status,crm_customer_id,
                  review_priority
           FROM prospect_candidates
           WHERE discovery_status IN ('discovered','qualified')
             AND crm_customer_id IS NULL
             AND buyer_fit IN ('target_buyer','distributor_buyer')
             AND country_validation_status='confirmed'
             AND LENGTH(TRIM(COALESCE(company_name,'')))>=5
           ORDER BY (CASE WHEN contact_research_attempts>=2 THEN 0 ELSE 1 END),
                    review_priority DESC,id
           LIMIT 100"""
    )]
    recent_start=(as_of-dt.timedelta(days=RECHECK_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    thirty_start=(as_of-dt.timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
    items=[]
    for row in rows:
        company_host=_host(row["website"] or "https://"+str(row["domain"] or ""))
        if not company_host:
            continue
        if IDENTITY_RISK.needs_repair(row["company_name"],company_host):
            continue
        # Do not spend independent-source budget on a prospect whose own
        # corporate identity lacks an accepted official-site source.
        if not any(
            _same_domain(_host(page["source_url"]),company_host)
            for page in conn.execute(
                """SELECT source_url FROM prospect_evidence
                   WHERE candidate_id=? AND evidence_type='website_page'
                     AND LENGTH(TRIM(COALESCE(raw_text,'')))>=25""",
                (row["id"],),
            )
        ):
            continue
        if _table(conn):
            last=conn.execute(
                """SELECT status,created_at FROM qg09_external_research_runs
                   WHERE candidate_id=? ORDER BY created_at DESC LIMIT 1""",
                (row["id"],),
            ).fetchone()
            if last and last["created_at"]>=recent_start:
                continue
            total=conn.execute(
                """SELECT COUNT(*) FROM qg09_external_research_runs
                   WHERE candidate_id=? AND created_at>=?""",
                (row["id"],thirty_start),
            ).fetchone()[0]
            if total>=MAX_ATTEMPTS_PER_30_DAYS:continue
        # Do not use a prior AI classification as a claim of actual purchase.
        items.append(row)
    return items


def _queries(p):
    name=str(p["company_name"]).strip()
    country=str(p["country"] or "").strip()
    return [
        f'"{name}" {country} plastics association exhibition member directory',
        f'"{name}" {country} polymer additives trade import distributor',
        f'"{name}" {country} polymer masterbatch compounds trade fair exhibitor business profile',
    ]


def _candidate_match(p,title,description):
    # Name attribution is required; "masterbatch supplier" alone is not.
    name=_normalized(p["company_name"])
    hay=_normalized(title+" "+description)
    meaningful=[x for x in re.findall(r"[\w-]+",name) if len(x)>=5
                and x not in {"company","limited","gmbh","group","plastics",
                              "plastic","international","co","ltd"}]
    return bool(meaningful and
                (name in hay or
                 (len(meaningful)>=2 and
                  sum(x in hay for x in meaningful)>=min(2,len(meaningful)))))


def _accept(p,row):
    url=str(row.get("url") or "").strip()
    host=_host(url)
    official=_host(p["website"] or "https://"+str(p["domain"] or ""))
    if not host or any(_same_domain(host,x) for x in SKIP_HOSTS):
        return None
    if _same_domain(host,official):return None
    title=" ".join(str(row.get("title") or "").split())[:280]
    snippet=" ".join(str(row.get("description") or "").split())[:950]
    if not title or not snippet or not _candidate_match(p,title,snippet):
        return None
    source_kind=("association_directory" if
                 any(x in host+" "+title.lower() for x in
                     ("association","directory","expo","exhibition","fair"))
                 else "public_trade_search_hint" if
                 any(x in host+" "+title.lower()+" "+snippet.lower() for x in
                     ("trade","shipment","import","bill of lading","consignee"))
                 else "third_party_business_profile")
    return {
        "source_url":url,"source_host":host,"title":title,
        "snippet":snippet,"source_kind":source_kind,
        "verification_state":"unverified_search_result",
        "not_purchase_or_grade_evidence":True,
        "contact_info_requires_official_verification":True,
    }


def _reserve(conn,p):
    conn.execute(DDL)
    stamp=now_str()
    policy=budget(conn)
    if policy["daily_remaining"]<=0:return None
    if not any(x["id"]==p["id"] for x in _eligible(conn)):return None
    ident="QG09-"+str(uuid.uuid4())
    queries=_queries(p)
    conn.execute(
        """INSERT INTO qg09_external_research_runs(
           id,candidate_id,status,query_json,query_count,created_at)
           VALUES(?,?,'running',?,?,?)""",
        (ident,p["id"],json.dumps(queries,ensure_ascii=False),len(queries),stamp),
    )
    return ident,queries


def run_once(*,limit=PER_CYCLE_CAP,searcher=None):
    """Called by normal Orchestrator, with strict per-run/per-day budgets."""
    searcher=searcher or PWS.search
    conn=get_conn()
    outcomes=[]
    try:
        cap=max(0,min(int(limit),budget(conn)["per_cycle_cap"]))
        if budget(conn)["daily_remaining"]==0:
            return {"ok":True,"version":VERSION,"selected":0,
                    "reason":budget(conn)["circuit_reason"],
                    "budget":budget(conn),"results":[],"no_outbound":True}
        for p in _eligible(conn):
            if len(outcomes)>=cap:break
            stamp=now_str()
            # Persistent reservation protects against the second scheduler
            # instance rerunning a network search on the same prospect.
            conn.execute("BEGIN IMMEDIATE")
            try:
                reservation=_reserve(conn,p)
                if not reservation:
                    conn.rollback()
                    break
                run_id,queries=reservation
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            leads=[]
            errors=[]
            queried=0
            for query in queries[:QUERIES_PER_ATTEMPT]:
                queried+=1
                try:
                    results=searcher(query,limit=SEARCH_RESULTS_PER_QUERY) or []
                    for item in results[:SEARCH_RESULTS_PER_QUERY]:
                        if not isinstance(item,dict):
                            continue
                        hint=_accept(p,item)
                        if hint:leads.append({**hint,"query":query})
                except Exception as exc:
                    errors.append(type(exc).__name__+":"+str(exc)[:180])
            new=0
            try:
                # Results are *unverified hints* even if snippet says
                # "shipment". No contact creation or import scoring here.
                if leads:
                    from db import IdGen
                    generator=IdGen(conn,"prospect_evidence","PEV")
                    unique=set()
                    for lead in leads:
                        url=lead["source_url"]
                        if url in unique:continue
                        unique.add(url)
                        if conn.execute(
                            """SELECT 1 FROM prospect_evidence WHERE candidate_id=?
                               AND evidence_type=? AND source_url=? LIMIT 1""",
                            (p["id"],EVIDENCE_TYPE,url),
                        ).fetchone():continue
                        time=now_str()
                        conn.execute(
                            """INSERT INTO prospect_evidence(
                               id,candidate_id,evidence_type,source_url,source_title,
                               raw_text,confidence,metadata_json,provenance,observed_at,created_at)
                               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                            (generator.next(),p["id"],EVIDENCE_TYPE,url,
                             lead["title"],lead["snippet"],0.25,
                             json.dumps(lead,ensure_ascii=False),
                             "qg09:independent:unverified_search_hint",time,time),
                        )
                        new+=1
                state=("completed" if not errors else
                       "partial" if queried>len(errors) else "source_unavailable")
                conn.execute(
                    """UPDATE qg09_external_research_runs
                       SET status=?,lead_count=?,new_lead_count=?,error=?,finished_at=?
                       WHERE id=?""",
                    (state,len(leads),new,"; ".join(errors)[:600] or None,
                     now_str(),run_id),
                )
                conn.commit()
                outcomes.append({"candidate_id":p["id"],"company_name":p["company_name"],
                                 "status":state,"queries":queried,
                                 "hints":len(leads),"new_hints":new,
                                 "errors":errors})
            except Exception:
                conn.rollback()
                raise
        return {"ok":True,"version":VERSION,
                "selected":len(outcomes),"results":outcomes,
                "query_cap_per_candidate":QUERIES_PER_ATTEMPT,
                "daily_attempt_cap":budget(conn)["effective_daily_cap"],
                "budget":budget(conn),
                "evidence_is_unverified":True,
                "no_official_research_attempts_used":True,
                "no_customer_or_outbound":True}
    finally:conn.close()


def report(conn):
    state={"total_attempts":0,"today_attempts":0,"completed":0,"partial":0,
           "source_unavailable":0,"new_unverified_hints":0}
    if _table(conn):
        for r in conn.execute(
            "SELECT status,created_at,new_lead_count FROM qg09_external_research_runs"
        ):
            state["total_attempts"]+=1
            if r["created_at"]>=dt.datetime.now().date().isoformat():
                state["today_attempts"]+=1
            if r["status"] in state:state[r["status"]]+=1
            state["new_unverified_hints"]+=int(r["new_lead_count"] or 0)
    recent=[]
    for r in conn.execute(
        """SELECT pe.candidate_id,pc.company_name,pe.source_url,
                  pe.source_title,pe.raw_text,pe.created_at
           FROM prospect_evidence pe JOIN prospect_candidates pc ON pc.id=pe.candidate_id
           WHERE pe.evidence_type=? ORDER BY pe.created_at DESC LIMIT 15""",
        (EVIDENCE_TYPE,),
    ):
        recent.append(dict(r))
    return {
        "ok":True,"version":VERSION,"metrics":state,
        "eligible_now":len(_eligible(conn)),
        "daily_cap":budget(conn)["effective_daily_cap"],
        "budget":budget(conn),"provider_usage":PROVIDER_MONITOR.report(conn),
        "candidate_recheck_days":RECHECK_DAYS,
        "max_attempts_per_30_days":MAX_ATTEMPTS_PER_30_DAYS,
        "new_leads":recent,
        "safety":{"unverified_leads_only":True,"no_trade_scoring":True,
                  "no_auto_contact":True,"no_auto_promotion":True,
                  "no_drafts":True,"no_send":True,
                  "official_research_attempts_unchanged":True},
    }
