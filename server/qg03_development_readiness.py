"""QG-03: source-grounded readiness to research, human-review, or auto-promote.

This is NOT a new promotion policy. It adds a conservative, explicit-SKU
preflight for autonomous lanes. Category-level evidence is retained as
potential business fit, but never re-labelled as proof of a purchased grade.
"""
from __future__ import annotations

import datetime as dt
from collections import Counter
from urllib.parse import urlparse

import prospect_discovery_service as DISCOVERY
import prospect_identity_risk as IDENTITY_RISK
import prospect_exact_grade_evidence as EXACT
import prospect_official_gateway_cache as OFFICIAL_GATEWAY_CACHE
import prospect_contact_role_intelligence as ROLE_INTELLIGENCE
import prospect_buyer_handoff as BUYER_HANDOFF
import prospect_buyer_yield_projection as BUYER_YIELD
from prospect_category_promotion_service import eligible_contact

VERSION = "qg03-development-readiness-v2-action-budget-alignment"
CONTACT_ROLES = {"procurement","supply_chain","rd","technical","product","management"}


def host(text):
    val = str(text or "").strip()
    if not val: return ""
    try: return (urlparse(val if "://" in val else "https://"+val).hostname or "").lower().removeprefix("www.")
    except ValueError:return ""


def evidence_profile(conn, cid, company_domain, *, repository=None):
    import prospect_product_readiness_v3 as PRODUCT
    return PRODUCT.grade_profile(conn,{"id":cid,"domain":company_domain},repository=repository)


def candidate(conn, row, *, preloaded_contacts: list[dict] | None = None, repository=None):
    r=dict(row)
    cid=r["id"]
    status=str(r.get("discovery_status") or "")
    domain=r.get("domain") or r.get("website")
    identity=DISCOVERY.company_identity_quality(r.get("company_name"),host(domain))
    identity_ok=bool(host(domain) and not IDENTITY_RISK.needs_repair(r.get("company_name"),host(domain)))
    buyer=r.get("buyer_fit") in {"target_buyer","distributor_buyer"}
    country=r.get("country_validation_status")=="confirmed"
    if preloaded_contacts is not None:
        contacts=[x for x in preloaded_contacts if x.get("verification_status")=="accepted"]
        unaccepted=[
            x for x in preloaded_contacts
            if x.get("verification_status") in {"likely","verified","discovered"}
            and str(x.get("email") or "").strip()
        ]
    else:
        contacts=[dict(x) for x in conn.execute(
            "SELECT * FROM prospect_contacts WHERE candidate_id=? AND verification_status='accepted'",(cid,),
        )]
        unaccepted=[dict(x) for x in conn.execute(
            """SELECT * FROM prospect_contacts
               WHERE candidate_id=? AND verification_status IN ('likely','verified','discovered')
                 AND email IS NOT NULL AND TRIM(email)<>''""",(cid,),
        )]
    official=[x for x in contacts if eligible_contact(x,domain)]
    cache_generic_ready=sum(1 for x in unaccepted if (
        not IDENTITY_RISK.needs_repair(r.get("company_name"),host(domain))
        and OFFICIAL_GATEWAY_CACHE.proof(conn,r,x)
    ))
    cache_department_ready=sum(1 for x in unaccepted if (
        not IDENTITY_RISK.needs_repair(r.get("company_name"),host(domain))
        and (proof:=OFFICIAL_GATEWAY_CACHE.proof(
            conn,r,x,allow_department_mailbox=True
        ))
        and proof.get("department_function")
    ))
    contact_role_summary=ROLE_INTELLIGENCE.summary(contacts)
    source_verified_buyer_roles=sum(
        bool(ROLE_INTELLIGENCE.named_buyer_page_proof(conn,r,x))
        for x in contacts
    )
    buyer_handoff=BUYER_HANDOFF.projection(conn,r,preloaded_contacts=preloaded_contacts)
    import lanjing_contact_priority as PURPOSE
    relevant=[x for x in official if PURPOSE.effective_prospect_role(x) in CONTACT_ROLES]
    gateway=[x for x in official if x.get("is_gateway")]
    evidence=evidence_profile(conn,cid,domain,repository=repository)
    terminal=status in {"rejected","promoted_to_crm"}
    on_hold=status=="on_hold"
    attempts=int(r.get("contact_research_attempts") or 0)
    country_status=str(r.get("country_validation_status") or "unknown")
    next_action=(
        "terminal" if terminal else
        "held_evidence_change_required" if on_hold else
        "verify_company_identity" if not identity_ok else
        "country_mismatch_review" if country_status=="mismatch" else
        "verify_buyer_role" if not buyer and attempts<2 else
        "buyer_role_verification_exhausted" if not buyer else
        "verify_country" if not country and attempts<2 else
        "country_verification_exhausted" if not country else
        "find_official_contact" if not official and attempts<2 else
        "contact_research_exhausted" if not official else
        "confirm_category_development_human_only" if not evidence["explicit_grade_verified"] else
        "normal_promotion_guard_review"
    )
    research_eligible=bool(
        not terminal and not on_hold and identity_ok and buyer
        and r.get("country_validation_status")!="mismatch"
        and r.get("website") and attempts<2
    )
    focus=(
        28 if buyer else 0
    ) + (20 if country else 0) + (14 if identity_ok else 0) + (
        14 if evidence["official_site_page_count"] else 0
    ) + (20 if official else 0) + (12 if relevant else 0) + (
        10 if evidence["explicit_grade_verified"] else 0
    )
    return {
        "id":cid,"name":r.get("company_name"),"country":r.get("country"),
        "status":status,"next_action":next_action,
        "research_priority_score":focus,"research_eligible":research_eligible,
        "research_attempts":attempts,"max_research_attempts":2,
        "buyer_fit_evidence":buyer,"country_confirmed":country,
        "identity_verified":identity_ok,
        "official_contacts":len(official),"relevant_contacts":len(relevant),
        "gateway_contacts":len(gateway),
        "cached_official_general_gateway_ready":cache_generic_ready,
        "cached_official_department_gateway_ready":cache_department_ready,
        "contact_role_intelligence":contact_role_summary,
        "verified_named_buyer_roles":source_verified_buyer_roles,
        "buyer_contact_handoff":buyer_handoff,
        "explicit_grade_codes":evidence["explicit_official_grade_codes"],
        "generic_match_count":evidence["category_only_match_count"],
        "official_pages":evidence["official_site_page_count"],
        "auto_promotion_preflight":bool(
            not terminal and not on_hold and identity_ok and buyer and country
            and official and evidence["explicit_grade_verified"]
        ),
        "category_approval_required":bool(
            not terminal and not on_hold and identity_ok and buyer and country
            and official and not evidence["explicit_grade_verified"]
        ),
    }


def batch_candidates(conn, rows, *, repository=None) -> dict[str, dict]:
    """Evaluate readiness for many candidates with batch-preloaded contacts, matches & evidence."""
    items = [dict(r) for r in (rows or [])]
    if not items:
        return {}
    cids = [str(r["id"]) for r in items]
    contacts_by_cid: dict[str, list[dict]] = {cid: [] for cid in cids}
    chunk_size = 400
    for i in range(0, len(cids), chunk_size):
        chunk = cids[i : i + chunk_size]
        marks = ",".join(["?"] * len(chunk))
        for raw in conn.execute(
            f"SELECT * FROM prospect_contacts WHERE candidate_id IN ({marks})",
            tuple(chunk),
        ).fetchall():
            d = dict(raw)
            contacts_by_cid.setdefault(str(d["candidate_id"]), []).append(d)
    if repository is None:
        from prospect_score_repository import ProspectScoreRepository
        repo = ProspectScoreRepository(conn).preload_candidates(cids)
    else:
        repo = repository
    return {
        str(r["id"]): candidate(
            conn,
            r,
            preloaded_contacts=contacts_by_cid.get(str(r["id"]), []),
            repository=repo,
        )
        for r in items
    }


def report(conn, *, limit=20):
    rows=[dict(r) for r in conn.execute(
        """SELECT * FROM prospect_candidates ORDER BY updated_at DESC,id DESC"""
    )]
    gates=batch_candidates(conn,rows)
    all_items=[gates[str(r["id"])] for r in rows]
    counts=Counter(x["next_action"] for x in all_items)
    source_counts=Counter()
    for item in all_items:
        if item["research_eligible"]:source_counts["research_eligible"]+=1
        if item["auto_promotion_preflight"]:source_counts["eligible_for_standard_guard_check"]+=1
        if item["category_approval_required"]:source_counts["human_category_review_needed"]+=1
        if item["official_contacts"]:source_counts["has_verified_official_contact"]+=1
        if (item["status"] in {"discovered","qualified"}
                and item["official_pages"] and not item["official_contacts"]):
            source_counts["active_official_page_without_accepted_email"]+=1
        if (item["status"] in {"discovered","qualified"}
                and item["cached_official_general_gateway_ready"]):
            source_counts["active_cached_official_general_gateway_ready"]+=1
        if (item["status"] in {"discovered","qualified"}
                and item["cached_official_department_gateway_ready"]):
            source_counts["active_cached_official_department_gateway_ready"]+=1
        if (item["status"] in {"discovered","qualified"}
                and item["verified_named_buyer_roles"]):
            source_counts["active_verified_named_buyer_role"]+=1
        if (item["status"] in {"discovered","qualified"}
                and item["buyer_contact_handoff"]["cached_verified_named_contacts"]):
            source_counts["active_cached_named_buyer_verification_ready"]+=1
        if (item["status"] in {"discovered","qualified"}
                and item["buyer_contact_handoff"]["accepted_named_contacts"]):
            source_counts["active_accepted_named_buyer_handoff"]+=1
        if item["explicit_grade_codes"]:source_counts["explicit_grade"]+=1
    attempts=Counter()
    for item in all_items:
        count=int(item["research_attempts"])
        attempts["never_researched" if count==0 else
                 "one_attempt" if count==1 else "two_or_more_attempts"]+=1
        if count>0:
            attempts["researched_candidates"]+=1
            if item["official_contacts"]:attempts["researched_with_official_contact"]+=1
            if item["explicit_grade_codes"]:attempts["researched_with_explicit_grade"]+=1
            if item["status"]=="promoted_to_crm":attempts["researched_promoted"]+=1
        if item["status"]=="on_hold" and count>=2:
            attempts["held_exhausted"]+=1
    active=[x for x in all_items if x["status"] in {"discovered","qualified"}]
    active.sort(key=lambda x:(
        -int(x["research_eligible"]),-x["research_priority_score"],
        x["research_attempts"],x["id"]
    ))
    return {
        "version":VERSION,"candidate_count":len(all_items),
        "active_count":len(active),"stage_counts":dict(source_counts),
        "buyer_contact_yield":BUYER_YIELD.report(conn,all_items),
        "research_effectiveness":{
            **dict(attempts),
            "official_contact_rate_among_researched_pct":round(
                100*attempts["researched_with_official_contact"]/
                max(1,attempts["researched_candidates"]),1),
            "specific_grade_rate_among_researched_pct":round(
                100*attempts["researched_with_explicit_grade"]/
                max(1,attempts["researched_candidates"]),1),
            "definition":"Cohort snapshot, not source-level causal lift or AI cost measurement",
        },
        "next_action_counts":dict(counts),"top_active":active[:max(1,min(int(limit),50))],
        "definitions":{
            "standard_guard":"This report is a preflight; normal promotion_guard still required.",
            "category_review":"No auto promotion, no SKU purchase claim; human review required.",
            "contact":"Only accepted official same-domain gateway or relevant contact counts.",
        },
        "safety":{"read_only":True,"no_auto_send":True,"no_auto_promotion_override":True,
                  "on_hold_requires_AQ03_recovery":True,"research_attempts_not_reset":True,
                  "country_must_be_confirmed_before_recommended_or_gateway":True,
                  "exhausted_country_or_buyer_verification_never_restarts_research":True},
    }
