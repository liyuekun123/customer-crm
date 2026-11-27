"""P2-06 read-only reply disposition router.

This phase deliberately returns a route recommendation only.  It does not
change customer/task/opportunity/outbox state; execution takeover comes after
shadow validation.
"""
from __future__ import annotations

import customer_followup_policy_v2_migration_audit as AUDIT


ROUTES = {
    "local_source": ("nurture", "suppress_cold_cadence"),
    "incumbent_supplier": ("nurture", "suppress_cold_cadence"),
    "no_current_need": ("nurture", "suppress_cold_cadence"),
    "future_review": ("nurture", "wait_for_trigger"),
    "explicit_no": ("stopped", "human_confirm_stop"),
    "do_not_contact_requested": ("do_not_contact", "human_confirm_stop"),
    "referral_given": ("contact_routing", "research_referred_contact"),
    "wrong_contact": ("contact_routing", "research_referred_contact"),
    "quote_requested": ("commercial_opportunity", "prepare_quote"),
    "sample_requested": ("commercial_opportunity", "prepare_sample"),
    "technical_info_requested": ("commercial_opportunity", "prepare_technical_response"),
    "catalog_requested": ("engaged", "prepare_requested_material"),
    "sourcing_confirmed": ("engaged", "clarify_purchase_scope"),
    "origin_barrier": ("commercial_barrier", "review_origin_barrier"),
    "supplier_type_barrier": ("commercial_barrier", "review_supplier_type_barrier"),
    "price_barrier": ("commercial_barrier", "review_price_barrier"),
}


def route_customer(conn, customer_id: str) -> dict:
    audit = AUDIT.audit_customer(conn, customer_id)
    disposition = audit.get("suggested_disposition") if audit.get("in_scope") else None
    confidence = audit.get("confidence")
    evidence_level = audit.get("evidence_level")
    route = ROUTES.get(disposition)
    authoritative = bool(
        route and confidence == "high" and
        evidence_level in {"customer_inbound", "structured_opportunity"}
    )
    audit_reason = str(audit.get("reason") or "")
    source_event_id = None
    if evidence_level == "customer_inbound" and audit_reason.startswith("inbound:"):
        parts = audit_reason.split(":", 2)
        if len(parts) >= 2:
            source_event_id = parts[1] or None
    if not route:
        relationship, action = "review", "human_review"
        reason = "disposition_not_routable"
    elif not authoritative:
        relationship, action = "review", "human_review"
        reason = "insufficient_direct_evidence"
    else:
        relationship, action = route
        reason = disposition
    return {
        "read_only": True,
        "customer_id": customer_id,
        "disposition": disposition,
        "confidence": confidence,
        "evidence_level": evidence_level,
        "route": relationship,
        "next_action": action,
        "reason": reason,
        "authoritative_candidate": authoritative,
        "source_event_id": source_event_id,
        "mutation_contract": {
            "customer_mutation": False, "task_mutation": False,
            "opportunity_mutation": False, "outbound_mutation": False,
        },
    }

