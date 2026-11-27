"""Evidence-triggered release of obsolete *contact-only* holds.

A previously held Lanjing buyer may acquire an independently accepted official
email after its low-frequency deferral. The date is not a ban on responding to
new material evidence; it prevents repeatedly spending on unchanged sources.
Only remove this narrowly defined obsolete contact hold. Never create or send
mail, research a website, reset attempts, auto-promote or bypass other holds.
"""
from __future__ import annotations

import datetime as dt
import sqlite3
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import company_runtime_scope as SCOPE
import prospect_identity_risk as IDENTITY
import prospect_held_contact_cache_recovery as CACHE
import services as SV
from prospect_category_promotion_service import eligible_contact
from db import get_conn, now_str

VERSION="held-verified-contact-reassessment-v1"
PER_CYCLE_CAP=2
DAILY_CAP=3
ACTOR="held_official_contact_reassessment"
PAGE_AGE_DAYS=90
TZ=ZoneInfo("Asia/Shanghai")


def _proof(conn,candidate,*,as_of=None):
    if candidate.get("discovery_status")!="on_hold" or candidate.get("crm_customer_id"):
        return None
    if candidate.get("contact_research_outcome")!="relevant_no_verified_contact":
        return None
    if (candidate.get("buyer_fit") not in {"target_buyer","distributor_buyer"}
            or candidate.get("country_validation_status")!="confirmed"):
        return None
    domain=CACHE._host(candidate.get("domain") or candidate.get("website"))
    if not domain or IDENTITY.needs_repair(candidate.get("company_name"),domain):
        return None
    last=str(candidate.get("last_contact_research_at") or "")
    if not last or not candidate.get("next_contact_review_at"):
        return None
    now=as_of or dt.datetime.now(TZ).replace(tzinfo=None)
    oldest=(now-dt.timedelta(days=PAGE_AGE_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    max_created=(now+dt.timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    for row in conn.execute(
        """SELECT * FROM prospect_contacts
           WHERE candidate_id=? AND verification_status='accepted'
             AND email IS NOT NULL
           ORDER BY updated_at DESC,id LIMIT 20""",(candidate["id"],),
    ):
        contact=dict(row)
        # Accepted *after* the original triage stopped the candidate.
        # A historical accepted contact cannot silently override a new hold.
        if str(contact.get("updated_at") or "")<=last:
            continue
        if not eligible_contact(contact,domain):
            continue
        url=str(contact.get("source_url") or "")
        if not CACHE._exact_official_https(url,domain):
            continue
        for page in conn.execute(
            """SELECT id,raw_text,created_at FROM prospect_evidence
               WHERE candidate_id=? AND evidence_type='website_page'
                 AND source_url=? AND created_at BETWEEN ? AND ?
               ORDER BY created_at DESC,id DESC LIMIT 5""",
            (candidate["id"],url,oldest,max_created),
        ):
            if CACHE._match_email_excerpt(page["raw_text"],contact["email"]):
                return {
                    "contact_id":contact["id"],"page_id":page["id"],
                    "source_url":url,"accepted_at":contact["updated_at"],
                }
    return None


def _eligible(conn,*,as_of=None):
    if SCOPE.active_company()!="LANJING":
        return []
    import prospect_inventory_v3 as INV
    _,duplicates=INV.canonical(conn)
    selected=[]
    for row in conn.execute(
        """SELECT * FROM prospect_candidates
           WHERE discovery_status='on_hold' AND crm_customer_id IS NULL
             AND contact_research_outcome='relevant_no_verified_contact'
             AND buyer_fit IN ('target_buyer','distributor_buyer')
             AND country_validation_status='confirmed'
           ORDER BY review_priority DESC,id LIMIT 100"""
    ):
        p=dict(row)
        if p["id"] in duplicates:continue
        proof=_proof(conn,p,as_of=as_of)
        if proof:selected.append((p,proof))
    return selected


def report(conn,*,as_of=None):
    eligible=_eligible(conn,as_of=as_of)
    return {
        "version":VERSION,"ready_to_reassess":len(eligible),
        "eligible_candidate_count":len({c["id"] for c,_ in eligible}),
        "per_cycle_max":PER_CYCLE_CAP,"daily_cap":DAILY_CAP,
        "no_website_requests":True,"no_budget_reset":True,
        "no_promotion":True,"no_outbound":True,
    }


def run_once(*,limit=PER_CYCLE_CAP):
    conn=get_conn()
    changed=[]
    try:
        if SCOPE.active_company()!="LANJING":
            return {"ok":True,"processed":0,"no_outbound":True}
        for candidate,_ in _eligible(conn):
            if len(changed)>=max(0,min(int(limit),PER_CYCLE_CAP)):
                break
            conn.execute("BEGIN IMMEDIATE")
            try:
                today=now_str()[:10]
                used=conn.execute(
                    "SELECT COUNT(DISTINCT entity_id) FROM change_log WHERE actor=? AND changed_at>=?",
                    (ACTOR,today+" 00:00:00"),
                ).fetchone()[0]
                if used>=DAILY_CAP:
                    conn.rollback()
                    break
                fresh=conn.execute(
                    "SELECT * FROM prospect_candidates WHERE id=?",
                    (candidate["id"],),
                ).fetchone()
                if not fresh:
                    conn.rollback();continue
                before=dict(fresh)
                proof=_proof(conn,before)
                if not proof:
                    conn.rollback();continue
                stamp=now_str()
                updated=conn.execute(
                    """UPDATE prospect_candidates
                       SET discovery_status='discovered',
                           hold_reason=NULL,next_contact_review_at=NULL,
                           contact_research_outcome='verified_official_contact_reassessment',
                           updated_at=?
                       WHERE id=? AND discovery_status='on_hold'
                         AND contact_research_outcome='relevant_no_verified_contact'
                         AND crm_customer_id IS NULL""",
                    (stamp,candidate["id"]),
                )
                if updated.rowcount!=1:
                    conn.rollback();continue
                after=dict(conn.execute(
                    "SELECT * FROM prospect_candidates WHERE id=?",
                    (candidate["id"],),
                ).fetchone())
                SV.log_changes(conn,"prospect_candidates",candidate["id"],before,after,
                    reason=("Accepted official same-domain email after contact-only hold; "
                            "exact recent original company page corroborated the address. "
                            "No model-specific purchase claim, no outbound authorization."),
                    actor=ACTOR)
                conn.commit()
                changed.append({"candidate_id":candidate["id"],
                                "state":"review_eligible_not_promoted",
                                "evidence_id":proof["page_id"]})
            except Exception:
                conn.rollback()
                raise
        return {"ok":True,"version":VERSION,"processed":len(changed),
                "items":changed,"website_requests":0,"provider_calls":0,
                "contact_research_attempts_reset":0,"no_promotion":True,
                "no_approval":True,"no_outbound":True}
    finally:
        conn.close()
