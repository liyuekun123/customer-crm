"""Policy V2 schema constants.

P2-01 deliberately contains no customer projection or execution logic.
Importing this module must not mutate CRM state, tasks, cadence, or outboxes.
"""
from __future__ import annotations

POLICY_VERSION = "customer-followup-policy-v2-20261006"

ACCOUNT_TIERS = frozenset({"A", "B", "C", "unclassified"})

RELATIONSHIP_STATES = frozenset({
    "prospect", "research", "ready_for_outreach", "contacted", "engaged",
    "qualified", "active_opportunity", "nurture", "stopped", "do_not_contact",
})

EXECUTION_STATES = frozenset({
    "idle", "researching", "drafting", "awaiting_approval", "approved",
    "scheduled", "sending", "waiting_delivery_receipt", "waiting_reply",
    "needs_human", "blocked",
})

DISPOSITION_CODES = frozenset({
    # Positive / commercial
    "interest_general", "quote_requested", "sample_requested",
    "technical_info_requested", "technical_evaluation", "trial_in_progress",
    "commercial_negotiation", "purchase_timing_shared",
    # Routing / contact
    "wrong_contact", "referral_given", "forwarded_internally",
    "procurement_contact_found", "technical_contact_found", "bounce_primary",
    "no_valid_contact",
    # Nurture
    "no_current_need", "local_source", "incumbent_supplier", "future_review",
    "seasonal_or_budget_timing", "project_not_started",
    # Commercial barriers
    "origin_barrier", "supplier_type_barrier", "price_barrier", "moq_barrier", "payment_barrier",
    "leadtime_barrier", "certification_gap", "technical_gap",
    # Negative / stop
    "explicit_no", "not_relevant_business", "identity_unverified",
    "do_not_contact_requested", "policy_market_pause",
    # Non-business inbound
    "ack_only", "emoji_reaction", "auto_reply", "out_of_office",
    "platform_notification", "spam_or_third_party",
})

TRIGGER_TYPES = frozenset({
    # External
    "new_import_evidence", "new_purchase_evidence", "new_product_line",
    "new_application_evidence", "new_factory_or_capacity",
    "new_procurement_contact", "contact_job_change", "trade_show_signal",
    "website_change", "regulatory_change", "origin_policy_change",
    "supply_disruption", "price_market_change",
    # Customer
    "new_reply", "rfq_received", "sample_request", "technical_question",
    "quote_feedback", "sample_delivered", "trial_feedback",
    "purchase_timing_update", "referral_received",
    # Internal
    "new_verified_contact", "new_product_match", "new_technical_evidence",
    "new_quote_basis", "new_supplier_evidence", "bounce_recovered",
})

VALUE_DELTA_CODES = frozenset({
    "none", "new_purchase_evidence", "new_import_evidence",
    "new_product_match", "new_application_insight", "new_technical_document",
    "new_test_data", "new_price_or_commercial_condition",
    "new_supply_condition", "new_contact", "new_project_signal",
    "new_company_event", "new_supply_risk", "new_referral_route",
    "lower_friction_cta",
})

# P2-01 defines a stable vocabulary only. Decision reasons remain additive:
# later phases may add reason codes without changing current execution behavior.
DECISION_REASONS = frozenset({
    "hard_stop", "active_opportunity", "reliable_new_reply",
    "active_outbound_exists", "strong_trigger", "nurture_wait",
    "cold_cadence_fallback", "research_required", "value_delta_missing",
    "tier_c_cadence_complete",
})

OPPORTUNITY_STAGES = frozenset({
    "new", "researching", "ready_to_contact", "contacted", "engaged",
    "qualified", "quote_sample", "trial", "negotiating", "won", "lost",
    "nurture",
})


def is_known(value: str | None, vocabulary: frozenset[str]) -> bool:
    """Return whether a value belongs to one of the Policy V2 vocabularies."""
    return bool(value) and str(value).strip() in vocabulary

