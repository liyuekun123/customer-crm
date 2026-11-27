"""AQ-03C evidence-based conversion funnel (read-only). 

A discovered company is not a promoted CRM customer. Legacy imported customers,
mailbox-only inbound, drafts and source ROI snapshots are never counted as
actual Source→CRM conversions. Business dates are Asia/Shanghai.
"""
from __future__ import annotations
import datetime as dt
import json
import re
from urllib.parse import urlparse

from db import now_str
from prospect_category_promotion_service import eligible_contact

VERSION = "aq03c-real-conversion-v1"
_SOURCE_TYPES = {"exhibition_directory","association_directory","web_search_result"}


def _date(value):
    value = str(value or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}",value):
        raise ValueError("business_date must be YYYY-MM-DD")
    try:
        dt.date.fromisoformat(value)
    except ValueError as e:
        raise ValueError("invalid business_date") from e
    return value


def _json(value):
    try:
        j = json.loads(value or "{}")
        return j if isinstance(j,dict) else {}
    except (ValueError,TypeError):
        return {}


def _source(conn, cid, run):
    row=conn.execute(
        """SELECT evidence_type,source_url,raw_text FROM prospect_evidence
           WHERE candidate_id=? AND evidence_type IN ('exhibition_directory','association_directory','public_directory','trade_directory','trade_council_directory','web_search_result')
             AND COALESCE(provenance,'') NOT IN ('discovery_run_enrichment','prospect-multisource-v3')
           ORDER BY created_at,id LIMIT 1""",(cid,),
    ).fetchone()
    origin=str(run.get("created_by") or "unattributed")
    if not row:
        return {"id":"unknown","name":"来源未核实","type":"unknown","origin":origin,"attribution":"missing"}
    r=dict(row)
    m=_json(r.get("raw_text"))
    sid=str(m.get("source_id") or "").strip()
    provider=str(m.get("provider_id") or m.get("provider") or "").strip()
    typ=r["evidence_type"]
    key="lookalike_pilot" if origin=="lookalike_pilot" and m.get("lookalike_profile_id") else sid or (provider if typ=="web_search_result" and provider else ("web_search" if typ=="web_search_result" else typ))
    name=str(m.get("source_name") or (provider if typ=="web_search_result" else "") or key)
    return {"id":key,"name":name[:120],"type":typ,"origin":origin,
            "attribution":"explicit_source_id" if sid else "source_type_or_provider"}


def _eligible_customer(conn, candidate):
    cid = candidate["id"]
    custid=candidate.get("crm_customer_id")
    if candidate.get("discovery_status")!="promoted_to_crm" or not custid:
        return None
    row=conn.execute(
        "SELECT id,source_ref,source_primary FROM customers WHERE id=?",(custid,)
    ).fetchone()
    if not row or row["source_ref"]!=cid or row["source_primary"]!="Prospect Discovery":
        return None
    history=conn.execute(
        """SELECT 1 FROM change_log WHERE entity='prospect_candidates'
           AND entity_id=? AND field='crm_customer_id' AND new_value=?
           AND actor IN ('web','human_category_review') LIMIT 1""",(cid,custid),
    ).fetchone()
    return custid if history else None


def _commercial_events(conn, customer_id, *, date=None):
    # All records must be linked to the *same* audited prospect-derived customer.
    day = " AND substr({column},1,10)=?" if date else ""
    params=(customer_id,date) if date else (customer_id,)
    queries={
        "sent":("SELECT COUNT(*) FROM email_outbox WHERE customer_id=? AND status='sent' "
                "AND sent_at IS NOT NULL"+day.format(column="sent_at")),
        "replied":("SELECT COUNT(*) FROM email_inbound WHERE customer_id=? AND kind='reply' "
                   "AND match_status='applied'"+day.format(column="received_at_bj")),
        "quoted":"SELECT COUNT(*) FROM quotes WHERE customer_id=?"+day.format(column="created_at"),
        "sampled":("SELECT COUNT(*) FROM opportunity_samples WHERE customer_id=? "
                   "AND status NOT IN ('cancelled','void','draft')"+day.format(column="created_at")),
    }
    return {k:int(conn.execute(sql,params).fetchone()[0]) for k,sql in queries.items()}


def calculate(conn, business_date=None):
    date=_date(business_date or now_str()[:10])
    candidates=[dict(r) for r in conn.execute(
        "SELECT * FROM prospect_candidates ORDER BY created_at,id"
    )]
    runs={r["id"]:dict(r) for r in conn.execute(
        "SELECT id,created_by,acquisition_run_id FROM discovery_runs"
    )}
    quality={r["candidate_id"]:r["grade"] for r in conn.execute(
        "SELECT candidate_id,grade FROM prospect_quality_scores"
    )}
    accepted={}
    for r in conn.execute("SELECT * FROM prospect_contacts WHERE verification_status='accepted'"):
        d=dict(r); accepted.setdefault(d["candidate_id"],[]).append(d)
    source_items={}
    results=[]
    def blank():return {"discovered":0,"buyer_icp_candidate":0,"grade_ab":0,
                        "verified_official_channel":0,"human_promoted":0,
                        "sent":0,"replied":0,"quoted":0,"sampled":0}
    cumulative=blank();today=blank()
    activity_today={"human_promoted":0,"sent":0,"replied":0,"quoted":0,"sampled":0}
    for c in candidates:
        origin=_source(conn,c["id"],runs.get(c.get("discovery_run_id"),{}))
        key=(origin["id"],origin["origin"])
        if key not in source_items:
            source_items[key]={**origin,"all_time":blank(),"created_today":blank(),
                               "activity_on_day":dict.fromkeys(activity_today,0)}
        group=source_items[key]
        day=str(c.get("created_at") or "")[:10]
        has_channel=any(eligible_contact(contact,c.get("domain") or c.get("website") or "")
                        for contact in accepted.get(c["id"],[]))
        buyer=c.get("buyer_fit") in {"target_buyer","distributor_buyer"} and c.get("country_validation_status") in {"confirmed","likely"} and c.get("discovery_status")!="rejected"
        grade=quality.get(c["id"]) in {"A","B"}
        customer_id=_eligible_customer(conn,c)
        is_promoted_today=bool(customer_id and conn.execute(
            """SELECT 1 FROM change_log WHERE entity='prospect_candidates'
               AND entity_id=? AND field='crm_customer_id' AND new_value=?
               AND actor IN ('web','human_category_review')
               AND substr(changed_at,1,10)=? LIMIT 1""",
            (c["id"],customer_id,date),
        ).fetchone())
        day_activity={"human_promoted":int(is_promoted_today),
                      **(_commercial_events(conn,customer_id,date=date) if customer_id else
                         {"sent":0,"replied":0,"quoted":0,"sampled":0})}
        for metric,val in day_activity.items():
            activity_today[metric]+=val
            group["activity_on_day"][metric]+=val
        facts={"discovered":1,"buyer_icp_candidate":int(buyer),"grade_ab":int(grade),
               "verified_official_channel":int(has_channel),"human_promoted":int(bool(customer_id)),
               **(_commercial_events(conn,customer_id) if customer_id else
                  {"sent":0,"replied":0,"quoted":0,"sampled":0})}
        for n,v in facts.items():
            cumulative[n]+=v;group["all_time"][n]+=v
            if day==date:
                today[n]+=v;group["created_today"][n]+=v
        results.append({"id":c["id"],"source_id":origin["id"],"created":day,
                        "promoted":bool(customer_id),"official_channel":bool(has_channel)})
    # Operational activity is a separate, non-attributed ledger; never blend it
    # with cohort funnel or source scores, especially during the Luoke cutover.
    ops={
        "all_customers":conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0],
        "historical_knowledge_customers":conn.execute(
            "SELECT COUNT(*) FROM customers WHERE source_primary='shared_knowledge_luoke'"
        ).fetchone()[0],
        "sent_outbox_total":conn.execute("SELECT COUNT(*) FROM email_outbox WHERE status='sent'").fetchone()[0],
        "confirmed_replies_total":conn.execute(
            "SELECT COUNT(*) FROM email_inbound WHERE kind='reply' AND match_status='applied'"
        ).fetchone()[0],
        "quotes_total":conn.execute("SELECT COUNT(*) FROM quotes").fetchone()[0],
        "samples_total":conn.execute(
            "SELECT COUNT(*) FROM opportunity_samples WHERE status NOT IN ('cancelled','void','draft')"
        ).fetchone()[0],
    }
    sources=sorted(source_items.values(),key=lambda x:(-x["all_time"]["discovered"],x["id"],x["origin"]))
    return {"version":VERSION,"business_date":date,"timezone":"Asia/Shanghai",
            "source_cohort":cumulative,"new_candidate_cohort_today":today,
            "activity_on_day":activity_today,
            "sources":sources,"operations_not_attributed":ops,
            "attribution":{"rule":"candidate earliest first-party acquisition source evidence; missing -> unknown",
                           "source_derived_status":"source_id when available; otherwise provider/type-level attribution",
                           "date_cohort":"created_today counts candidate creation date, later outcomes attached to creation cohort",
                           "no_stage_fabrication":True,"unique_candidate_count":len(results)},
            "safety":{"read_only":True,"no_outbound_side_effects":True,"no_automatic_promotion":True,
                      "legacy_imports_excluded_from_funnel":True,"drafts_not_sends":True,
                      "category_fit_not_purchase":True,"source_roi_snapshots_not_commercial_proof":True}}
