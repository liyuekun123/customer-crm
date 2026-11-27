"""Read-only, evidence-grounded routing for held Lanjing prospects.

This is a policy projector, not an outreach trigger. It never classifies a
search snippet as official proof, never calls providers or writes the DB.
Controllers remain responsible for eligibility, quotas, cooling and approval.
"""
from __future__ import annotations

from collections import Counter

import company_runtime_scope as SCOPE
import prospect_provider_evidence_recovery as ORIGINAL
from prospect_category_promotion_service import eligible_contact

VERSION="held-evidence-gap-routing-v1"
ACTIVE_FITS=frozenset({"target_buyer","distributor_buyer"})


def classify(conn,p):
    if p.get("discovery_status")!="on_hold" or p.get("crm_customer_id"):
        return "not_a_recovery_candidate"
    outcome=str(p.get("contact_research_outcome") or "")
    # An independent first-party page is valuable across all routes; a
    # directory/search result cannot make _has_original true.
    original=ORIGINAL._has_original(conn,p)
    contact_rows=[dict(x) for x in conn.execute(
        "SELECT * FROM prospect_contacts WHERE candidate_id=?",
        (p["id"],),
    )]
    source=p.get("domain") or p.get("website")
    accepted=any(eligible_contact(c,source) for c in contact_rows)
    pending=any(str(c.get("verification_status") or "") in {
        "likely","verified","discovered",
    } and str(c.get("source_type") or "").startswith("company_")
        for c in contact_rows)
    if outcome=="official_evidence_missing" and not original:
        url=ORIGINAL._homepage(p)
        if url and ORIGINAL._exists(conn,"prospect_provider_page_probes"):
            failed=conn.execute(
                """SELECT COUNT(*) FROM prospect_provider_page_probes
                   WHERE candidate_id=? AND source_url=?
                     AND status<>'new_official_page'""",
                (p["id"],url),
            ).fetchone()[0]
            if failed>=ORIGINAL.PROBE_MAX_FAILED_PER_ORIGIN:
                return "original_probe_exhausted"
        return "bounded_original_company_page"
    if outcome=="official_evidence_missing" and original:
        return "original_evidence_ready_for_reassessment"
    if p.get("buyer_fit") not in ACTIVE_FITS or p.get("country_validation_status")!="confirmed":
        return "verify_country_or_buyer"
    if not original:
        return "await_first_party_original"
    if accepted and outcome=="relevant_no_verified_contact":
        return "accepted_contact_reassessment"
    if outcome=="relevant_gateway_guard_blocked" and accepted:
        return "category_or_promotion_guard"
    if outcome in {"wa_lookup_pending","wa_lookup_retry"}:
        return "separate_whatsapp_channel_hold"
    if not accepted:
        if pending:return "review_saved_contact_evidence"
        if int(p.get("contact_research_attempts") or 0)>=2:
            return "await_new_official_contact_source"
        return "bounded_official_contact_research"
    return "other_evidence_hold"


def report(conn,*,limit=250):
    if SCOPE.active_company()!="LANJING":
        return {"version":VERSION,"status":"wrong_company","counts":{},
                "no_outbound":True,"no_budget_reset":True}
    counts=Counter()
    total=0
    for row in conn.execute(
        """SELECT * FROM prospect_candidates WHERE discovery_status='on_hold'
           AND crm_customer_id IS NULL ORDER BY id LIMIT ?""",
        (max(1,min(int(limit),500)),),
    ):
        total+=1
        counts[classify(conn,dict(row))]+=1
    return {"version":VERSION,"status":"measured",
            "held_candidates_scanned":total,"counts":dict(counts),
            "routes_are_advisory_only":True,
            "official_page_probe_uses_existing_cap":True,
            "no_new_queries":True,"no_outbound":True,"no_budget_reset":True}
