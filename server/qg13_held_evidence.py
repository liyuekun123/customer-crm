"""QG-13: bounded, independent *lead* searches for held downstream buyers.

The search result is never a verified legal entity, a shipment, a confirmed
procurement contact, or the independent evidence needed to release AQ-03 holds.
In particular, an off-domain Wix/marketplace profile may be self-published.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import uuid
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import aq03_evidence_recovery_policy as RECOVERY
import prospect_web_search as WEB
import prospect_identity_risk as IDENTITY_RISK
import qg09_independent_evidence as QG09
from db import get_conn,now_str,IdGen

VERSION="qg13-held-independent-source-watch-v3-evidence-state-gate"
TZ=ZoneInfo("Asia/Shanghai")
DAILY_CAP=2
PRE_DUE_DAILY_CAP=1
PER_CYCLE_CAP=2
QUERIES_PER_CANDIDATE=2
RESULTS_PER_QUERY=5
RESEARCH_COOLDOWN_DAYS=14
MONTHLY_MAX_PER_CANDIDATE=2
EVIDENCE_TYPE="held_external_search_hint"
DDL="""CREATE TABLE IF NOT EXISTS qg13_held_research_runs(
 id TEXT PRIMARY KEY,
 candidate_id TEXT NOT NULL,
 gap_type TEXT NOT NULL,
 status TEXT NOT NULL,
 queries_json TEXT NOT NULL,
 query_count INTEGER NOT NULL,
 result_count INTEGER NOT NULL DEFAULT 0,
 new_hints INTEGER NOT NULL DEFAULT 0,
 error TEXT,
 created_at TEXT NOT NULL,
 finished_at TEXT,
 candidate_state_hash TEXT NOT NULL DEFAULT '',
 material_evidence_keys_json TEXT NOT NULL DEFAULT '[]'
)"""
ELIGIBLE_OUTCOMES={"relevant_no_verified_contact","identity_unresolved_low_frequency",
                   "relevant_gateway_guard_blocked","uncertain_low_frequency"}


def _table(conn):
    import database_access as DB_ACCESS
    return DB_ACCESS.table_exists(conn,"qg13_held_research_runs")


def _host(url):
    return QG09._host(url)


def _gap(conn,candidate):
    from prospect_category_promotion_service import eligible_contact
    domain=str(candidate.get("domain") or candidate.get("website") or "")
    contacts=[dict(r) for r in conn.execute(
        "SELECT * FROM prospect_contacts WHERE candidate_id=? AND email IS NOT NULL",
        (candidate["id"],),
    )]
    verified=any(eligible_contact(r,domain) for r in contacts)
    if candidate.get("country_validation_status")!="confirmed":
        return "legal_identity_country",verified
    if not verified:
        return "official_contact_source",False
    return "buyer_application_or_trade",True


def _review_due(candidate,as_of):
    """Review-date priority is not permission to release a hold."""
    raw=str(candidate.get("next_contact_review_at") or "")[:19]
    try:due=dt.datetime.fromisoformat(raw)
    except (ValueError,TypeError):return False
    return due<=as_of.replace(tzinfo=None)


def _date(value):
    try:return dt.datetime.fromisoformat(str(value or "")[:19])
    except (ValueError,TypeError):return None


def _candidate_state_hash(conn,candidate):
    """Fingerprint only substantive identity/qualification state, never the due date or retry counter."""
    from prospect_category_promotion_service import eligible_contact
    domain=candidate.get("domain") or candidate.get("website")
    contacts=[contact for contact in (dict(r) for r in conn.execute(
        """SELECT id,email,verification_status,source_url,source_type,role_type,
                  is_gateway,confidence
           FROM prospect_contacts
           WHERE candidate_id=? AND verification_status='accepted'
           ORDER BY id""",(candidate["id"],),
    )) if eligible_contact(contact,domain)]
    state={
        "company_name":str(candidate.get("company_name") or "").strip(),
        "domain":_host(candidate.get("domain") or candidate.get("website")),
        "website":str(candidate.get("website") or "").strip().rstrip("/"),
        "country":str(candidate.get("country") or "").strip(),
        "country_validation_status":str(candidate.get("country_validation_status") or ""),
        "buyer_fit":str(candidate.get("buyer_fit") or ""),
        "discovery_status":str(candidate.get("discovery_status") or ""),
        "contact_research_outcome":str(candidate.get("contact_research_outcome") or ""),
        "accepted_contacts":contacts,
    }
    return hashlib.sha256(json.dumps(
        state,sort_keys=True,ensure_ascii=False,default=str,
    ).encode()).hexdigest()


def _material_evidence_snapshot(conn,candidate,*,as_of=None,created_after=None,created_before=None):
    """Return deduplicated, source-grounded evidence keys plus freshness metadata.

    Duplicate database rows for the same URL/content are one item. Search
    snippets, derived signals, and QG-13's own weak hints are never material.
    """
    as_of=as_of or dt.datetime.now(TZ).replace(tzinfo=None)
    if as_of.tzinfo is not None:
        as_of=as_of.replace(tzinfo=None)
    host=_host(candidate.get("website") or candidate.get("domain"))
    rows=[]
    for row in conn.execute(
        """SELECT evidence_type,source_url,raw_text,metadata_json,observed_at,created_at
           FROM prospect_evidence WHERE candidate_id=?
             AND evidence_type IN (
               'website_page','official_product','manual_trade_public','importyeti_trade')
           ORDER BY created_at,id""",(candidate["id"],),
    ):
        typ=str(row["evidence_type"] or "")
        url=str(row["source_url"] or "").strip()
        if not url.lower().startswith("https://"):continue
        source_host=_host(url)
        if not source_host:continue
        created=_date(row["created_at"])
        if created_after is not None and (not created or created<=created_after):continue
        if created_before is not None and (not created or created>created_before):continue
        raw=" ".join(str(row["raw_text"] or "").split())
        if typ in {"website_page","official_product"}:
            if not host or source_host!=host or len(raw)<50 or raw.lstrip().startswith(("{","[")):
                continue
            metadata_key=""
        else:
            # These are independent-source leads, not purchase proof. They
            # may trigger re-evaluation only when a genuinely new source/content
            # pair appears; AQ-03 still classifies the underlying claim.
            if source_host==host or len(raw)<40:continue
            try:meta=json.loads(row["metadata_json"] or "{}")
            except (ValueError,TypeError):meta={}
            metadata_key=json.dumps(meta,sort_keys=True,ensure_ascii=False,default=str)
        try:
            parsed=urlparse(url)
            canonical_url=(parsed.scheme.lower()+"://"+(parsed.hostname or "").lower()
                + ((":"+str(parsed.port)) if parsed.port else "")
                + (parsed.path.rstrip("/") or "/")
                + (("?"+parsed.query) if parsed.query else ""))
        except ValueError:continue
        payload={
            "type":typ,"url":canonical_url,
            "raw_hash":hashlib.sha256(raw.encode()).hexdigest(),
            "metadata_hash":hashlib.sha256(metadata_key.encode()).hexdigest() if metadata_key else "",
        }
        key=hashlib.sha256(json.dumps(payload,sort_keys=True).encode()).hexdigest()
        observed=_date(row["observed_at"]) or created
        fresh=bool(observed and observed<=as_of+dt.timedelta(days=1)
                   and observed>=as_of-dt.timedelta(days=365))
        rows.append({"key":key,"fresh":fresh,"created_at":str(row["created_at"] or "")})
    # Duplicate rows for the same URL and exact content do not count twice.
    unique={}
    for row in rows:
        old=unique.get(row["key"])
        if old is None or (row["fresh"] and not old["fresh"]):
            unique[row["key"]]=row
    return sorted(unique.values(),key=lambda x:x["key"])


def _new_material_evidence(conn,candidate,*,since,as_of=None):
    """Legacy-run fallback: require fresh, new URL/content, not just a new row."""
    cutoff=_date(since)
    if not cutoff:return False
    old_keys={x["key"] for x in _material_evidence_snapshot(
        conn,candidate,as_of=as_of,created_before=cutoff)}
    return any(
        x["fresh"] and x["key"] not in old_keys
        for x in _material_evidence_snapshot(
            conn,candidate,as_of=as_of,created_after=cutoff)
    )


def _ensure_schema(conn):
    """Add snapshot columns to existing installations without rewriting business rows."""
    import database_access as DB_ACCESS
    columns=DB_ACCESS.table_columns(conn,"qg13_held_research_runs")
    if "candidate_state_hash" not in columns:
        conn.execute("ALTER TABLE qg13_held_research_runs ADD COLUMN candidate_state_hash TEXT NOT NULL DEFAULT ''")
    if "material_evidence_keys_json" not in columns:
        conn.execute("ALTER TABLE qg13_held_research_runs ADD COLUMN material_evidence_keys_json TEXT NOT NULL DEFAULT '[]'")


def _candidate_order(conn,p,as_of):
    gap,_=_gap(conn,p)
    # One missing official contact is closer to a verifiable customer than
    # another speculative trade/application search for a blocked buyer.
    gap_score={"official_contact_source":3,"legal_identity_country":2,
               "buyer_application_or_trade":1}.get(gap,0)
    return (-int(_review_due(p,as_of)),-gap_score,
            -int(p.get("review_priority") or 0),
            str(p.get("next_contact_review_at") or "9999"),str(p["id"]))


def _eligible(conn,*,as_of=None):
    as_of=as_of or dt.datetime.now(TZ)
    rows=[dict(r) for r in conn.execute(
        """SELECT * FROM prospect_candidates
           WHERE discovery_status='on_hold' AND crm_customer_id IS NULL
             AND buyer_fit IN ('target_buyer','distributor_buyer')
             AND contact_research_attempts>=1
             AND contact_research_outcome IN (
                 'relevant_no_verified_contact',
                 'identity_unresolved_low_frequency',
                 'relevant_gateway_guard_blocked',
                 'uncertain_low_frequency')
             AND domain IS NOT NULL AND LENGTH(TRIM(domain))>4
           ORDER BY review_priority DESC,id LIMIT 100""",
    )]
    start=(as_of.replace(tzinfo=None)-dt.timedelta(days=RESEARCH_COOLDOWN_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    month=(as_of.replace(tzinfo=None)-dt.timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
    import prospect_inventory_v3 as INV
    _,duplicates=INV.canonical(conn)
    selected=[]
    for candidate in rows:
        if candidate["id"] in duplicates:continue
        # An absent review schedule is a hold, not consent to indefinite
        # public-source probing. Such cases stay outside this budget.
        if not candidate.get("next_contact_review_at"):
            continue
        if not _host(candidate.get("website") or "https://"+str(candidate.get("domain"))):
            continue
        # Do not expend capped public searches on titles accidentally saved as
        # company names (search/navigation header, SEO page heading, etc.).
        name=str(candidate.get("company_name") or "").casefold()
        nav={"search","news","contact","welcome","home","login","phone","menu"}
        tokens=set(re.findall(r"[a-z]+",name))
        if len(tokens & nav)>=3 or name.startswith(("home -","search news ")):
            continue
        if IDENTITY_RISK.needs_repair(
            candidate.get("company_name"),candidate.get("domain") or candidate.get("website")
        ):
            continue
        # A third-party page accidentally labelled website_page does not
        # qualify a prospect for more independent search spending.
        host=_host(candidate.get("website") or candidate.get("domain"))
        pages=conn.execute(
            """SELECT source_url FROM prospect_evidence WHERE candidate_id=?
               AND evidence_type='website_page'
               AND LENGTH(TRIM(COALESCE(raw_text,'')))>=50""",
            (candidate["id"],),
        )
        if not any(_host(row["source_url"])==host for row in pages):
            continue
        if _table(conn):
            recent=conn.execute(
                """SELECT COUNT(*) FROM qg13_held_research_runs
                   WHERE candidate_id=? AND created_at>=?""",
                (candidate["id"],start),
            ).fetchone()[0]
            month_count=conn.execute(
                """SELECT COUNT(*) FROM qg13_held_research_runs
                   WHERE candidate_id=? AND created_at>=?""",
                (candidate["id"],month),
            ).fetchone()[0]
            if recent or month_count>=MONTHLY_MAX_PER_CANDIDATE:continue
            previous_row=conn.execute(
                """SELECT * FROM qg13_held_research_runs
                   WHERE candidate_id=? ORDER BY created_at DESC,id DESC LIMIT 1""",
                (candidate["id"],),
            ).fetchone()
            if previous_row:
                previous=dict(previous_row)
                gap,_=_gap(conn,candidate)
                # Review-date passage alone is not a trigger. A prior failed
                # search is not exempt: unchanged state and unchanged evidence
                # must not repeatedly spend the held-research budget.
                gap_changed=previous.get("gap_type")!=gap
                state_hash=_candidate_state_hash(conn,candidate)
                prior_state_hash=str(previous.get("candidate_state_hash") or "")
                state_changed=bool(prior_state_hash and prior_state_hash!=state_hash)
                snapshot_raw=str(previous.get("material_evidence_keys_json") or "")
                has_snapshot=bool(prior_state_hash and snapshot_raw)
                if has_snapshot:
                    try:prior_keys=set(json.loads(snapshot_raw))
                    except (TypeError,ValueError):prior_keys=set()
                else:
                    prior_keys=set()
                current_snapshot=_material_evidence_snapshot(conn,candidate,as_of=as_of)
                if has_snapshot:
                    evidence_changed=any(
                        item["fresh"] and item["key"] not in prior_keys
                        for item in current_snapshot
                    )
                else:
                    evidence_changed=_new_material_evidence(
                        conn,candidate,since=previous["created_at"],as_of=as_of)
                if not (gap_changed or state_changed or evidence_changed):
                    continue
        selected.append(candidate)
    return sorted(selected,key=lambda p:_candidate_order(conn,p,as_of))


def _queries(candidate,gap):
    from lanjing_procurement_contact_research_service import _english_country
    name=str(candidate["company_name"] or "").strip()
    country=_english_country(candidate["country"])
    head=f'"{name}" {country}' if country else f'"{name}"'
    if gap=="legal_identity_country":
        return [f'{head} registered company legal entity registry',
                f'{head} plastic masterbatch manufacturer address exhibition']
    if gap=="official_contact_source":
        return [f'{head} association exhibitor member company contact',
                f'{head} plastic masterbatch exhibition directory']
    return [f'{head} polymer masterbatch raw material industry application',
            f'{head} actual buyer importer bill of lading additive products']


def _accept(candidate,result):
    if not isinstance(result,dict):return None
    accepted=QG09._accept(candidate,result)
    if not accepted:return None
    host=accepted["source_host"]
    source_class=(
        "company_self_published_officiality_unproven"
        if host.endswith(("wixsite.com","wordpress.com","blogspot.com"))
        else "third_party_search_result_unverified"
    )
    return {**accepted,
            "source_class":source_class,
            "claim_level":"unverified_search_snippet_only",
            "evidence_not_usable_to_release_hold":True,
            "not_confirmed_company_registration":True,
            "not_confirmed_import":True,
            "not_contact_authority":True}


def run_once(*,limit=PER_CYCLE_CAP,searcher=None):
    """Run capped searches for on-hold buyers without website/AI/outbound."""
    searcher=searcher or WEB.search
    conn=get_conn()
    outcomes=[]
    try:
        for p in _eligible(conn):
            if len(outcomes)>=max(0,min(int(limit),PER_CYCLE_CAP)):break
            stamp=now_str()
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(DDL)
                _ensure_schema(conn)
                today_count=conn.execute(
                    "SELECT COUNT(*) FROM qg13_held_research_runs WHERE created_at>=?",
                    (stamp[:10],),
                ).fetchone()[0]
                # Before the original hold-review date, allow only ONE
                # independent-source exploratory probe per day overall.
                # Preserve the second slot for due reviews when available.
                if today_count>=DAILY_CAP:
                    conn.rollback();break
                pre_due=not _review_due(p,dt.datetime.now(TZ))
                if pre_due and today_count>=PRE_DUE_DAILY_CAP:
                    conn.rollback();continue
                current_candidate=next(
                    (x for x in _eligible(conn) if x["id"]==p["id"]),None)
                if current_candidate is None:
                    conn.rollback();continue
                p=current_candidate
                gap,verified=_gap(conn,p)
                queries=_queries(p,gap)[:QUERIES_PER_CANDIDATE]
                run_id="QG13-"+str(uuid.uuid4())
                state_hash=_candidate_state_hash(conn,p)
                evidence_keys=sorted({
                    item["key"] for item in _material_evidence_snapshot(conn,p)
                })
                conn.execute(
                    """INSERT INTO qg13_held_research_runs(
                       id,candidate_id,gap_type,status,queries_json,query_count,created_at,
                       candidate_state_hash,material_evidence_keys_json)
                       VALUES(?,?,?,'running',?,?,?,?,?)""",
                    (run_id,p["id"],gap,json.dumps(queries,ensure_ascii=False),len(queries),
                     stamp,state_hash,json.dumps(evidence_keys,ensure_ascii=False)),
                )
                conn.commit()
            except Exception:
                conn.rollback();raise
            results=[]
            failures=[]
            for q in queries:
                try:
                    hits=searcher(q,limit=RESULTS_PER_QUERY) or []
                    for item in hits[:RESULTS_PER_QUERY]:
                        evidence=_accept(p,item)
                        if evidence:results.append({**evidence,"query":q})
                except Exception as ex:
                    failures.append(type(ex).__name__+":"+str(ex)[:150])
            created=0
            unique=set()
            try:
                ids=IdGen(conn,"prospect_evidence","PEV")
                for item in results:
                    url=item["source_url"]
                    if url in unique:continue
                    unique.add(url)
                    if conn.execute(
                        "SELECT 1 FROM prospect_evidence WHERE candidate_id=? AND source_url=? LIMIT 1",
                        (p["id"],url),
                    ).fetchone():continue
                    record_at=now_str()
                    conn.execute(
                        """INSERT INTO prospect_evidence(
                           id,candidate_id,evidence_type,source_url,source_title,raw_text,
                           confidence,metadata_json,provenance,observed_at,created_at)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                        (ids.next(),p["id"],EVIDENCE_TYPE,url,item["title"],
                         item["snippet"],0.2,json.dumps(item,ensure_ascii=False),
                         "qg13:search_snippet_not_independent_verified",record_at,record_at),
                    )
                    created+=1
                status=("source_unavailable" if len(failures)==len(queries)
                        else "partial" if failures else "completed")
                conn.execute(
                    """UPDATE qg13_held_research_runs SET
                       status=?,result_count=?,new_hints=?,error=?,finished_at=?
                       WHERE id=?""",
                    (status,len(results),created,"; ".join(failures)[:650] or None,
                     now_str(),run_id),
                )
                conn.commit()
            except Exception:
                conn.rollback();raise
            outcomes.append({"run_id":run_id,"candidate_id":p["id"],
                             "name":p["company_name"],"gap":gap,
                             "allocation":"pre_due_independent_probe" if pre_due else "due_review_probe",
                             "has_verified_official_channel":verified,
                             "status":status,"queries":len(queries),
                             "hits":len(results),"new_unverified_hints":created})
        return {"ok":True,"version":VERSION,"processed":len(outcomes),
                "results":outcomes,"provider_calls":0,"official_site_fetches":0,
                "no_hold_release":True,"no_outbound":True}
    finally:conn.close()


def report(conn):
    from collections import Counter
    runs=[dict(r) for r in conn.execute(
        """SELECT r.*,p.company_name,p.discovery_status,p.next_contact_review_at
           FROM qg13_held_research_runs r JOIN prospect_candidates p
           ON p.id=r.candidate_id ORDER BY r.created_at DESC,r.id DESC""",
    )] if _table(conn) else []
    target_ids={"PRO-0074","PRO-0075"}
    targets=[]
    for cid in sorted(target_ids):
        row=conn.execute(
            "SELECT * FROM prospect_candidates WHERE id=?",(cid,),
        ).fetchone()
        if not row:continue
        candidate=dict(row)
        gap,verified=_gap(conn,candidate)
        candidates=[x for x in runs if x["candidate_id"]==cid]
        targets.append({
            "id":cid,"name":candidate["company_name"],"status":candidate["discovery_status"],
            "country_status":candidate["country_validation_status"],
            "research_attempts":candidate["contact_research_attempts"],
            "next_review":candidate.get("next_contact_review_at"),
            "independent_gap":gap,"verified_official_channel":verified,
            "independent_searches":len(candidates),
            "new_unverified_hints":sum(int(x["new_hints"] or 0) for x in candidates),
            "can_auto_release_hold":False,
            "recovery":RECOVERY.recovery_decision(candidate,
                accepted_official_email=verified,new_evidence=False,
                now=dt.datetime.now(TZ).replace(tzinfo=None)),
        })
    today=dt.datetime.now(TZ).strftime("%Y-%m-%d")
    tally=Counter(x["status"] for x in runs)
    leads=[dict(r) for r in conn.execute(
        """SELECT e.candidate_id,p.company_name,e.source_title,e.source_url,
                  e.raw_text,e.metadata_json,e.created_at
           FROM prospect_evidence e
           JOIN prospect_candidates p ON p.id=e.candidate_id
           WHERE e.evidence_type=?
           ORDER BY e.created_at DESC,e.id DESC LIMIT 18""",(EVIDENCE_TYPE,),
    )]
    for lead in leads:
        try:meta=json.loads(lead.pop("metadata_json") or "{}")
        except (ValueError,TypeError):meta={}
        lead["source_class"]=meta.get("source_class","third_party_search_result_unverified")
        lead["verification_level"]="search_snippet_unverified"
    return {"ok":True,"version":VERSION,
            "today_searches":sum(str(x["created_at"]).startswith(today) for x in runs),
            "daily_limit":DAILY_CAP,"per_cycle_limit":PER_CYCLE_CAP,
            "pre_due_daily_limit":PRE_DUE_DAILY_CAP,
            "candidate_cooldown_days":RESEARCH_COOLDOWN_DAYS,
            "total_runs":len(runs),
            "new_unverified_leads":sum(int(x["new_hints"] or 0) for x in runs),
            "error_runs":tally["source_unavailable"]+tally["partial"],
            "eligible_now":len(_eligible(conn)),
            "due_eligible_now":sum(
                _review_due(p,dt.datetime.now(TZ)) for p in _eligible(conn)),
            "allocation_order":"due_review_then_official_contact_then_identity_then_application",
            "same_gap_repeats_require_material_change":True,
            "weak_hints_do_not_restart_search":True,
            "recent_runs":[{
                "candidate_id":x["candidate_id"],"name":x["company_name"],
                "status":x["status"],"gap_type":x["gap_type"],
                "query_count":x["query_count"],"new_unverified_hints":x["new_hints"]
            } for x in runs[:12]],"targets":targets,
            "recent_unverified_sources":leads,
            "independent_registrations_verified":0,
            "new_confirmed_trade_records":0,
            "automatic_hold_releases":0,
            "safety":{"source_snippets_not_purchase_proof":True,
                      "no_new_official_website_research":True,
                      "no_ai_provider_calls":True,"no_contact_auto_accept":True,
                      "no_hold_release":True,"no_outbound":True,
                      "review_date_alone_never_restarts_research":True,
                      "same_gap_requires_fresh_material_evidence_or_substantive_state_change":True,
                      "identity_risk_excluded":True}}
