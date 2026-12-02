"""Evidence-based Discovery conversion feedback; read-only and owner-bounded.

Cohorts are restricted to CRM-owned daily_acquisition runs. We never claim
per-query or per-provider ROI without a genuinely attributable record.
Previously approved/sent first-touch drafts remain conversion outcomes.
No approval, send, promotion, source-setting mutation, budget increase or
inferred SKU purchase can be caused by this module.
"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
from collections import defaultdict

from prospect_category_promotion_service import eligible_contact

VERSION = "crm-downstream-conversion-feedback-v2"
# Query types are declared by the existing Discovery engine, not invented.
QUERY_TYPES = frozenset({
    "application", "buyer_type", "buyer_strategy",
    "exact", "generic_distributor",
})


def _metrics():
    return {
        "completed_runs": 0, "search_results": 0, "candidates": 0,
        "buyer_country_confirmed": 0, "researched_candidates": 0,
        "accepted_official_contact": 0, "promoted": 0,
        "promoted_awaiting_approval": 0,
        "first_touch_draft_created": 0,
        "first_touch_approved_or_sent": 0,
    }


def _safe_json(raw, fallback):
    try:
        data = json.loads(raw or "")
        return data if isinstance(data, type(fallback)) else fallback
    except (ValueError, TypeError):
        return fallback


def _first_touch_outcomes(conn):
    """Original, non-reply email drafts per customer (not just current queue).

    Keep approved/scheduled/sent drafts in the numerator after they leave the
    awaiting_approval state. Count each customer once across re-generated drafts.
    Legacy schemas in isolated tests may not have newer metadata columns.
    """
    from database_access import table_columns
    columns = table_columns(conn, "email_outbox")
    fields = ["customer_id", "status"]
    if "approval_status" in columns:
        fields.append("approval_status")
    if "reply_to_inbound_id" in columns:
        fields.append("reply_to_inbound_id")
    if "in_reply_to" in columns:
        fields.append("in_reply_to")
    if "subject" in columns:
        fields.append("subject")
    results = defaultdict(lambda: {
        "draft": False, "awaiting": False, "approved_or_sent": False,
    })
    for rec in conn.execute("SELECT " + ",".join(fields) + " FROM email_outbox"):
        r = dict(rec)
        cid = r.get("customer_id")
        status = str(r.get("status") or "")
        if not cid or status in {"cancelled", "deleted"}:
            continue
        if r.get("reply_to_inbound_id") or r.get("in_reply_to"):
            continue
        # Do not infer first touch from any reply/quote subject.
        if str(r.get("subject") or "").strip().lower().startswith(("re:", "fw:", "fwd:")):
            continue
        m = results[str(cid)]
        m["draft"] = True
        if status == "awaiting_approval" and str(r.get("approval_status") or "awaiting_approval") == "awaiting_approval":
            m["awaiting"] = True
        if status in {"scheduled", "sent", "sent_archive_failed"} or r.get("approval_status") == "approved":
            m["approved_or_sent"] = True
    return results


def _direction(m, *, query_type=False):
    n = m["candidates"]
    contact = m["accepted_official_contact"]
    promoted = m["promoted"]
    drafts = m["first_touch_draft_created"]
    if query_type and m["completed_runs"] >= 30 and m["search_results"] >= 150:
        # Plenty of actual SERP results, but effectively no buyer/cohort
        # yield. This is intent-level priority only, NOT source shutdown.
        if n <= 2 and promoted == 0 and drafts == 0:
            return "decrease"
        if (n >= 6 and m["researched_candidates"] >= 5
                and contact / n < 0.20 and promoted == 0 and drafts == 0):
            return "decrease"
    if m["completed_runs"] >= 6 and n == 0 and m["search_results"] >= 80:
        return "decrease"
    if m["completed_runs"] < 5 or n < 6:
        return None
    if ((drafts >= 2 and promoted >= 2)
            or (contact >= 3 and contact / n >= 0.30
                and m["buyer_country_confirmed"] / n >= 0.50)):
        return "increase"
    if m["researched_candidates"] >= 5 and contact == 0 and promoted == 0:
        return "decrease"
    return None


def report(conn, *, as_of=None, days=14):
    now = as_of or dt.datetime.now()
    window = max(7, min(int(days), 30))
    cutoff = (now - dt.timedelta(days=window)).strftime("%Y-%m-%d %H:%M:%S")
    countries = defaultdict(_metrics)
    query_types = defaultdict(_metrics)
    run_to_unique_intent = {}
    run_to_country = {}
    try:
        for run in conn.execute(
            """SELECT id,country_scope,COALESCE(found_companies,0) found,
                      intent_stats_json,queries_json
               FROM discovery_runs
               WHERE created_by='daily_acquisition' AND status='completed'
                 AND started_at>=?""", (cutoff,),
        ):
            scope = _safe_json(run["country_scope"], [])
            country = str(scope[0] or "").strip() if scope else ""
            rid = str(run["id"])
            run_to_country[rid] = country
            if country:
                countries[country]["completed_runs"] += 1
                countries[country]["search_results"] += int(run["found"] or 0)
            intent = _safe_json(run["intent_stats_json"], {})
            queries = _safe_json(run["queries_json"], [])
            queried = {
                str(q.get("query_type") or "") for q in queries
                if isinstance(q, dict)
            } & QUERY_TYPES
            for kind in queried:
                detail = intent.get(kind) or {}
                m = query_types[kind]
                m["completed_runs"] += 1
                m["search_results"] += int(detail.get("search_results") or 0)
            # A run with multiple productive intent types cannot prove which
            # one generated a specific later-promoted candidate. Fail closed.
            positive = [
                k for k in queried
                if int((intent.get(k) or {}).get("candidates_created") or 0) > 0
            ]
            if len(positive) == 1:
                run_to_unique_intent[rid] = positive[0]

        outbox = _first_touch_outcomes(conn)
        candidates = conn.execute(
            """SELECT p.id,p.discovery_run_id,p.country,p.buyer_fit,
                      p.country_validation_status,p.domain,p.website,
                      p.contact_research_attempts,p.discovery_status,
                      p.crm_customer_id
               FROM prospect_candidates p
               JOIN discovery_runs r ON r.id=p.discovery_run_id
               WHERE r.created_by='daily_acquisition' AND r.status='completed'
                 AND r.started_at>=? AND p.created_at>=?""",
            (cutoff, cutoff),
        ).fetchall()
        for row in candidates:
            r = dict(row)
            country = str(r["country"] or "").strip()
            rid = str(r["discovery_run_id"] or "")
            # Country mismatch cannot be credited to the run's location.
            # Always attribute only to its actual validated candidate country.
            labels = []
            if country:
                labels.append(countries[country])
            kind = run_to_unique_intent.get(rid)
            if kind:
                labels.append(query_types[kind])
            if not labels:
                continue
            qualified = (r["buyer_fit"] in ("target_buyer", "distributor_buyer")
                         and r["country_validation_status"] == "confirmed")
            official = qualified and any(
                eligible_contact(dict(ct), r["domain"] or r["website"])
                for ct in conn.execute(
                    """SELECT email,source_url,source_type,verification_status,
                              is_gateway,role_type
                       FROM prospect_contacts
                       WHERE candidate_id=? AND verification_status='accepted'""",
                    (r["id"],),
                )
            )
            promoted = (r["discovery_status"] == "promoted_to_crm"
                        and bool(r["crm_customer_id"]))
            draft = outbox.get(str(r["crm_customer_id"] or ""), {})
            for m in labels:
                m["candidates"] += 1
                m["buyer_country_confirmed"] += int(qualified)
                m["researched_candidates"] += int(int(r["contact_research_attempts"] or 0)>0)
                m["accepted_official_contact"] += int(official)
                m["promoted"] += int(promoted)
                if promoted:
                    m["promoted_awaiting_approval"] += int(draft.get("awaiting",False))
                    m["first_touch_draft_created"] += int(draft.get("draft",False))
                    m["first_touch_approved_or_sent"] += int(draft.get("approved_or_sent",False))
    except (sqlite3.OperationalError, KeyError, ValueError, TypeError):
        return {
            "version": VERSION, "status": "unavailable",
            "directions": {}, "query_directions": {},
            "countries": {}, "query_types": {},
            "auto_promote": False,
        }

    def finish(items, *, query_type=False):
        directions = {}
        for name, m in items.items():
            n = m["candidates"]
            m["accepted_contact_rate"] = round(m["accepted_official_contact"]/n,3) if n else None
            m["promoted_rate"] = round(m["promoted"]/n,3) if n else None
            m["draft_created_rate"] = round(m["first_touch_draft_created"]/n,3) if n else None
            m["direction"] = _direction(m,query_type=query_type)
            if m["direction"]:
                directions[name] = m["direction"]
        return directions

    directions = finish(countries)
    query_directions = finish(query_types,query_type=True)
    return {
        "version":VERSION, "status":"measured", "window_days":window,
        "directions":directions, "countries":dict(countries),
        "query_directions":query_directions,"query_types":dict(query_types),
        "query_type_attribution":"single candidate-producing intent per run only; mixed runs excluded",
        "min_qualified_samples":6, "min_completed_runs":5,
        "max_runtime_position_shift":1, "auto_promote":False,
        "no_research_budget_reset":True,"manual_priority_authoritative":True,
        "attribution":"CRM-owned completed daily_acquisition runs; no manual_api",
    }


def bounded_query_reorder(queries, directions):
    """At most one adjacent swap; no filter, new query, or probe displacement.

    Existing QG11 source probes and QG06 novelty decision remain authoritative.
    Directional evidence is never allowed to re-enable a disabled source.
    """
    ordered = list(queries)
    if not isinstance(directions, dict) or len(ordered) < 2:
        return ordered,False
    rank = {"decrease":2,"increase":0}
    for i in range(1,len(ordered)):
        a,b = ordered[i-1],ordered[i]
        if not isinstance(a,dict) or not isinstance(b,dict):
            continue
        if a.get("qg11_source_probe") or b.get("qg11_source_probe"):
            continue
        if (rank.get(directions.get(a.get("query_type")),1)
                > rank.get(directions.get(b.get("query_type")),1)):
            ordered[i-1],ordered[i] = ordered[i],ordered[i-1]
            return ordered,True
    return ordered,False
