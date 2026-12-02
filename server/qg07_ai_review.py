"""QG-07B automatic, strictly advisory AI research using CRM Provider + JEV routing.

No customer/outbox/task promotion, no invented contacts, no resetting holds.
All claimed buyer classifications require independently matched official quotes.
"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
import uuid
from zoneinfo import ZoneInfo

import agent_work_service as AWS
import email_ai_provider as AIP
import qg07_commercial_review as QG07
import acquisition_provider_monitor as PROVIDER_MONITOR
from db import get_conn, now_str

VERSION="qg07b-auto-provider-jev-v2"
DAILY_CAP=None  # no arbitrary daily AI Provider limit
PER_CYCLE_CAP=4  # concurrency work slice, not a daily cap
MAX_PER_EVIDENCE=2
ERROR_RETRY_HOURS=24
RUN_STALE_HOURS=6
TZ=ZoneInfo("Asia/Shanghai")
DDL="""CREATE TABLE IF NOT EXISTS qg07_ai_reviews(
 id TEXT PRIMARY KEY,candidate_id TEXT NOT NULL,review_hash TEXT NOT NULL,
 status TEXT NOT NULL,attempts INTEGER NOT NULL DEFAULT 0,
 decision TEXT,confidence REAL,business_role TEXT,reason TEXT,
 evidence_refs_json TEXT NOT NULL DEFAULT '[]',
 provider_error TEXT,provider_mode TEXT,model TEXT,
 started_at TEXT NOT NULL,finished_at TEXT,updated_at TEXT NOT NULL,
 UNIQUE(candidate_id,review_hash)
)"""


def _table(conn):
    import database_access as DB_ACCESS
    return DB_ACCESS.table_exists(conn,"qg07_ai_reviews")


def _recent(conn,cid,hash_):
    if not _table(conn):return None
    row=conn.execute(
        "SELECT * FROM qg07_ai_reviews WHERE candidate_id=? AND review_hash=?",
        (cid,hash_),
    ).fetchone()
    return dict(row) if row else None


def _safe_json(value):
    try:return json.loads(value or "[]")
    except (ValueError,TypeError):return []


def _decision(check,triage):
    decision=str(triage.get("decision") or "uncertain")
    confidence=max(0.0,min(1.0,float(triage.get("confidence") or 0)))
    refs=list(triage.get("evidence_refs") or [])
    grounded=bool(refs) and not triage.get("provider_error")
    if grounded and decision=="nonbuyer" and confidence>=0.9:
        return "not_priority_now",confidence,"auto_grounded"
    if grounded and decision=="relevant_buyer" and confidence>=0.78:
        if not check["accepted_official_emails"]:
            return "needs_official_contact",confidence,"auto_grounded"
        if check["category_review_ready"]:
            return "category_worth_researching",confidence,"auto_grounded"
    return (
        "needs_official_contact" if not check["accepted_official_emails"] else
        "needs_application_proof"
    ),confidence,"human_only_uncertain"


def _row_out(row):
    if not row:return None
    data={k:row.get(k) for k in (
        "candidate_id","status","decision","confidence","business_role","reason",
        "provider_error","provider_mode","model","attempts","finished_at")}
    data["evidence_refs"]=_safe_json(row.get("evidence_refs_json"))
    data["advisory_only"]=True
    data["authorizes_promotion"]=False
    data["authorizes_outbound"]=False
    return data


def summary(conn):
    if not _table(conn):
        return {"enabled":True,"total":0,"classified":0,"needs_human":0,
                "errors":0,"in_progress":0,"today_provider_attempts":0}
    today=dt.datetime.now(TZ).date().isoformat()
    rows=conn.execute(
        "SELECT status,COUNT(*) AS n FROM qg07_ai_reviews GROUP BY status"
    ).fetchall()
    c={x["status"]:x["n"] for x in rows}
    used=conn.execute(
        "SELECT COALESCE(SUM(attempts),0) FROM qg07_ai_reviews WHERE started_at>=?",
        (today,),
    ).fetchone()[0]
    return {
        "enabled":True,"total":sum(c.values()),
        "classified":int(c.get("completed",0)),
        "needs_human":int(c.get("needs_human",0)),
        "errors":int(c.get("failed",0)),
        "in_progress":int(c.get("running",0)),
        "today_provider_attempts":int(used or 0),
        "daily_provider_cap":DAILY_CAP,"per_cycle_cap":PER_CYCLE_CAP,
    }


def lookup(conn,cid,hash_=None):
    if not _table(conn):return None
    if hash_:
        row=conn.execute(
            "SELECT * FROM qg07_ai_reviews WHERE candidate_id=? AND review_hash=?",
            (cid,hash_),
        ).fetchone()
    else:
        row=conn.execute(
            "SELECT * FROM qg07_ai_reviews WHERE candidate_id=? ORDER BY started_at DESC LIMIT 1",
            (cid,),
        ).fetchone()
    return _row_out(dict(row)) if row else None


def _candidate_ids(conn):
    return [x["id"] for x in conn.execute(
        """SELECT id FROM prospect_candidates
           WHERE discovery_status IN ('discovered','qualified')
             AND buyer_fit IN ('target_buyer','distributor_buyer')
           ORDER BY review_priority DESC,updated_at DESC LIMIT 35"""
    )]


def _reserve(conn,check):
    cid=check["candidate_id"];hash_=check["review_hash"]
    now=now_str()
    prior=_recent(conn,cid,hash_)
    if prior and prior["status"]=="running":
        try:
            age=dt.datetime.fromisoformat(now[:19])-dt.datetime.fromisoformat(
                str(prior["updated_at"])[:19])
        except ValueError:
            return False
        if age<dt.timedelta(hours=RUN_STALE_HOURS):
            return False
        # A stale reservation may be a provider still finishing; fail closed
        # and cool down rather than blind re-requesting a second billable call.
        conn.execute(
            """UPDATE qg07_ai_reviews SET status='failed',provider_error=?,
               updated_at=? WHERE candidate_id=? AND review_hash=?""",
            ("stale_provider_reservation_requires_cooldown",now,cid,hash_),
        )
        return False
    if prior and prior["status"] in {"completed","needs_human"}:
        return False
    if prior:
        if int(prior["attempts"])>=MAX_PER_EVIDENCE:return False
        if prior["status"]!="provider_quota_wait":
            try:
                last=dt.datetime.fromisoformat(str(prior["updated_at"])[:19])
                if dt.datetime.fromisoformat(now[:19])-last<dt.timedelta(hours=ERROR_RETRY_HOURS):
                    return False
            except ValueError:return False
        conn.execute(
            """UPDATE qg07_ai_reviews SET status='running',attempts=attempts+1,
               started_at=?,updated_at=?,provider_error=NULL
               WHERE candidate_id=? AND review_hash=?""",
            (now,now,cid,hash_),
        )
    else:
        conn.execute(DDL)
        conn.execute(
            """INSERT INTO qg07_ai_reviews
               (id,candidate_id,review_hash,status,attempts,started_at,updated_at)
               VALUES(?,?,?,'running',1,?,?)""",
            ("QG07AI-"+str(uuid.uuid4()),cid,hash_,now,now),
        )
    return True


def run_once(*,limit=PER_CYCLE_CAP,provider=None):
    """Called by scheduled CRM Orchestrator, not by a web button."""
    if provider is None and AIP.quota_wait_state("classify_prospect_relevance_v1"):
        return {"ok":True,"action":"provider_quota_wait","processed":0,"results":[],"no_outbound":True}
    conn=get_conn()
    provider=provider or AWS._provider_triage_decision
    results=[]
    max_items=max(0,min(int(limit),PER_CYCLE_CAP))
    try:
        enabled=AIP.provider_status()
        if not enabled.get("configured"):
            return {"ok":True,"action":"provider_unavailable_no_retry","processed":0,
                    "provider_status":"unavailable","read_only":True}
        monitor=PROVIDER_MONITOR.report(conn)
        if not monitor["background_classification_allowed"]:
            return {"ok":True,"action":"provider_background_budget_guard",
                    "processed":0,"reason":monitor["background_gate_reason"],
                    "provider_calls_today":monitor["today_calls"],
                    "no_outbound":True}
        import release_drain as DRAIN
        for cid in _candidate_ids(conn):
            if DRAIN.holding("crm"):break
            if len(results)>=max_items:break
            check=QG07.preflight(conn,cid)
            if check["status"] not in {"discovered","qualified"}:
                continue
            # Do not spend provider budget classifying a name/domain pair
            # that the shared identity gate says is a portal or page title.
            if check.get("identity_repair_required"):
                continue
            if check["latest_review_current"]:
                # An already explicit human-reviewed conclusion on identical
                # evidence should not consume another model request.
                continue
            # A real official text is the prerequisite for requesting AI.
            if not check["official_page_count"]:
                continue
            current=_recent(conn,cid,check["review_hash"])
            if current and current["status"] in {"running","completed","needs_human"}:
                continue
            # Reserve before contacting Provider to prevent concurrent duplicate
            # requests; release the sqlite write lock before slow inference.
            conn.execute("BEGIN IMMEDIATE")
            try:
                fresh=QG07.preflight(conn,cid)
                if fresh["review_hash"]!=check["review_hash"] or not _reserve(conn,fresh):
                    conn.rollback();continue
                conn.commit()
            except Exception:
                conn.rollback();raise
            try:
                result=provider(conn,cid)
                if result.get("provider_error")=="provider_quota_wait":
                    raise AIP.ProviderQuotaError("provider_quota_wait")
                if result.get("provider_error"):
                    raise RuntimeError(str(result["provider_error"])[:300])
                # Independently verify that every AI quoted excerpt actually
                # appears in a stored official-source page. Never trust a
                # model's own claim of successful citation checking.
                evidence_context,_=AWS._provider_triage_context(conn,cid)
                host=QG07._host(conn.execute(
                    "SELECT domain FROM prospect_candidates WHERE id=?",(cid,)
                ).fetchone()["domain"])
                evidence_context["official_evidence"]=[
                    item for item in evidence_context.get("official_evidence") or []
                    if QG07._host(item.get("source_url"))==host
                    and item.get("evidence_type") in {"website_page","official_product"}
                ]
                result=dict(result)
                result["evidence_refs"]=AWS._provider_triage_valid_refs(
                    evidence_context,list(result.get("evidence_refs") or [])
                )
                fresh=QG07.preflight(conn,cid)
                if fresh["review_hash"]!=check["review_hash"]:
                    # AI reasoning is stale; do not claim it for new evidence.
                    action="needs_application_proof"
                    confidence=0.0
                    state="needs_human"
                    result={**dict(result),"provider_error":"evidence_changed_during_ai"}
                else:
                    action,confidence,reasoning=_decision(fresh,result)
                    state="completed" if reasoning=="auto_grounded" else "needs_human"
                status=AIP.provider_status()
                conn.execute(
                    """UPDATE qg07_ai_reviews
                       SET status=?,decision=?,confidence=?,business_role=?,
                           reason=?,evidence_refs_json=?,provider_error=?,
                           provider_mode=?,model=?,finished_at=?,updated_at=?
                       WHERE candidate_id=? AND review_hash=? AND status='running'""",
                    (state,action,confidence,str(result.get("business_role") or "unknown")[:160],
                     str(result.get("reason") or "")[:1000],
                     json.dumps(result.get("evidence_refs") or [],ensure_ascii=False),
                     result.get("provider_error"),
                     status.get("mode"),status.get("effective_model"),now_str(),now_str(),
                     cid,check["review_hash"]),
                )
                conn.commit()
                results.append({"id":cid,"status":state,"decision":action,"confidence":confidence})
            except AIP.ProviderQuotaError:
                conn.rollback()
                import database_access as DB_ACCESS
                conn.execute(
                    DB_ACCESS.sql_for(
                        conn,
                        sqlite="""UPDATE qg07_ai_reviews SET status='provider_quota_wait',
                    attempts=MAX(0,attempts-1),provider_error=NULL,finished_at=NULL,updated_at=?
                    WHERE candidate_id=? AND review_hash=? AND status='running'""",
                        pg="""UPDATE qg07_ai_reviews SET status='provider_quota_wait',
                    attempts=GREATEST(0,attempts-1),provider_error=NULL,finished_at=NULL,updated_at=%s
                    WHERE candidate_id=%s AND review_hash=%s AND status='running'""",
                    ),
                    (now_str(),cid,check["review_hash"]),
                )
                conn.commit()
                return {"ok":True,"action":"provider_quota_wait","processed":len(results),"results":results,"no_outbound":True}
            except Exception as exc:
                conn.rollback()
                conn.execute(
                    """UPDATE qg07_ai_reviews SET status='failed',provider_error=?,
                       finished_at=?,updated_at=? WHERE candidate_id=? AND review_hash=?""",
                    (str(exc)[:300],now_str(),now_str(),cid,check["review_hash"]),
                )
                conn.commit()
                results.append({"id":cid,"status":"failed"})
        return {"ok":True,"version":VERSION,"action":"auto_triage","processed":len(results),
                "results":results,"daily_cap":DAILY_CAP,
                "no_promotion":True,"no_outbound":True}
    finally:conn.close()
