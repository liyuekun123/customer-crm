"""Read-only Discovery candidate quality and contact conversion diagnostics.

Run-time qualified_created and a candidate's CURRENT review status are separate
measurements. Official-site context is never claimed as confirmed purchasing.
"""
from __future__ import annotations

import datetime as dt
from collections import Counter
from urllib.parse import urlparse

import prospect_discovery_service as DISCOVERY
from prospect_category_promotion_service import eligible_contact

VERSION = "discovery-evidence-contact-funnel-v1"


def _host(value):
    s=str(value or "").strip()
    if not s:
        return ""
    try:
        return (urlparse(s if "://" in s else "https://"+s).hostname or "").lower().removeprefix("www.")
    except ValueError:
        return ""


def calculate(conn, *, as_of=None, days=14):
    as_of=as_of or dt.datetime.now()
    days=max(1,min(int(days),90))
    cutoff=(as_of-dt.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    # Only explicitly attributed daily-acquisition candidates, not imported
    # Luoke customers, unknown source entries or manual sales prospects.
    rows=[dict(r) for r in conn.execute(
        """SELECT p.*, r.created_by acquisition_origin
           FROM prospect_candidates p
           JOIN discovery_runs r ON r.id=p.discovery_run_id
           WHERE r.created_by='daily_acquisition' AND p.created_at>=?
           ORDER BY p.created_at DESC,p.id DESC""",(cutoff,),
    )]
    scores={r["candidate_id"]:dict(r) for r in conn.execute(
        "SELECT * FROM prospect_scores WHERE candidate_id IN "
        "(SELECT p.id FROM prospect_candidates p JOIN discovery_runs r "
        "ON r.id=p.discovery_run_id WHERE r.created_by='daily_acquisition' AND p.created_at>=?)",
        (cutoff,),
    )}
    stages=Counter()
    reasons=Counter()
    state=Counter()
    examples=[]
    for row in rows:
        cid=row["id"]
        status=str(row.get("discovery_status") or "")
        fit=str(row.get("buyer_fit") or "")
        country=str(row.get("country_validation_status") or "")
        domain=row.get("domain") or row.get("website")
        site_host=_host(domain)
        identity=DISCOVERY.company_identity_quality(row.get("company_name"),site_host)
        identity_ok=bool(site_host and not identity.get("suspicious"))
        buyer=fit in {"target_buyer","distributor_buyer"}
        country_ok=country in {"confirmed","likely"}
        score=scores.get(cid) or {}
        product=int(score.get("product_score") or 0)>0
        matched=bool(conn.execute(
            """SELECT 1 FROM prospect_product_matches
               WHERE candidate_id=? AND match_type IN ('strong','medium')
                 AND match_score>=15 LIMIT 1""",(cid,)
        ).fetchone())
        product=bool(product and matched)
        contacts=[dict(r) for r in conn.execute(
            "SELECT * FROM prospect_contacts WHERE candidate_id=? AND verification_status='accepted'",
            (cid,),
        )]
        verified=any(eligible_contact(contact,domain or "") for contact in contacts)
        official_pages=any(
            _host(ev["source_url"])==site_host for ev in conn.execute(
                """SELECT source_url FROM prospect_evidence
                   WHERE candidate_id=? AND evidence_type IN ('website_page','website_product_match')""",
                (cid,),
            )
        ) if site_host else False
        active=status not in {"rejected","on_hold","promoted_to_crm"}
        first_pass=bool(
            status=="discovered" and identity_ok and buyer and country!="mismatch"
            and row.get("website") and int(row.get("contact_research_attempts") or 0)==0
        )
        if identity_ok: stages["identity_verified"]+=1
        if buyer: stages["buyer_fit"]+=1
        if country_ok: stages["country_likely_or_confirmed"]+=1
        if official_pages: stages["official_site_evidence"]+=1
        if product: stages["specific_product_match"]+=1
        if verified: stages["accepted_official_contact"]+=1
        if active: stages["active"]+=1
        if first_pass: stages["first_research_pass_available"]+=1
        if row.get("crm_customer_id"): stages["promoted_to_crm"]+=1
        if status=="qualified": stages["currently_qualified"]+=1
        state[status]+=1
        # Each candidate receives ONE primary bottleneck for actionable ratios.
        if status=="rejected":
            reason="rejected"
        elif status=="promoted_to_crm":
            reason="already_promoted"
        elif not identity_ok:
            reason="company_identity_unconfirmed"
        elif not buyer:
            reason="buyer_fit_unconfirmed"
        elif not country_ok:
            reason="country_not_verified"
        elif not product:
            reason="specific_product_evidence_missing"
        elif not verified:
            reason="official_relevant_contact_missing"
        elif status=="on_hold":
            reason="on_hold_requires_new_evidence"
        else:
            reason="requires_guard_review"
        reasons[reason]+=1
        if len(examples)<30:
            examples.append({
                "id":cid,"company_name":row["company_name"],"country":row.get("country"),
                "state":status,"primary_blocker":reason,
                "buyer_fit":fit,"score":int(score.get("total_score") or 0),
                "official_product_evidence":product,"official_contact":verified,
                "first_research_pass_available":first_pass,
                "attempts":int(row.get("contact_research_attempts") or 0),
            })
    return {
        "version":VERSION,"lookback_days":days,
        "candidate_count":len(rows),"stages":dict(stages),
        "primary_blockers":dict(reasons),"status_counts":dict(state),
        "examples":examples,
        "explanation":{
            "run_qualified_not_current_status":True,
            "official_site_not_purchase_proof":True,
            "primary_blocker_mutually_exclusive":True,
            "contact_gate_uses_existing_eligible_contact":True,
        },
        "safety":{"read_only":True,"auto_approve":False,"auto_send":False,
                  "no_threshold_change":True,"no_on_hold_restart":True},
    }
