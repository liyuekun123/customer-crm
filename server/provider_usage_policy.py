"""Policy boundary for CRM AI Provider usage.

Provider calls are reserved for semantic interpretation or customer-facing
language generation. Deterministic CRM facts and state transitions must never
be delegated to the model.
"""
from __future__ import annotations

from typing import Any

VERSION = "provider-usage-policy-v1"

_ALLOWED = {
    "research_prospect_business_v2": {
        "category": "semantic_research",
        "purpose": "bounded multi-source prospect business investigation, cited evidence and commercial hypothesis only; no CRM writes or outbound authority",
    },
    "discover_procurement_contacts_v1": {
        "category": "semantic_research",
        "purpose": "read-only public-source procurement contact discovery with URLs and exact evidence, no email creation or send authority",
    },
    "extract_bounce_replacement_contacts_v1": {
        "category": "semantic_judgment",
        "purpose": "extract only explicitly evidenced replacement mailbox addresses from supplied official-site text after a bounce",
    },
    "classify_inbound_inquiry_v1": {
        "category": "semantic_judgment",
        "purpose": "classify new incoming business inquiries with exact source quotations",
    },
    "classify_prospect_relevance_v1": {
        "category": "semantic_judgment",
        "purpose": "classify prospect business-role relevance from supplied evidence",
    },
    "verify_official_domain_v1": {
        "category": "semantic_judgment",
        "purpose": "verify whether an ambiguous non-brand-matching website belongs to the target company rather than a directory, news portal, association, or unrelated firm",
    },
    "analyze_customer_reply_v1": {
        "category": "semantic_analysis_and_draft",
        "purpose": "understand a real customer reply and suggest response language",
    },
    "generate_whatsapp_reply_assist_v1": {
        "category": "customer_facing_language",
        "purpose": "suggest a WhatsApp reply to a real inbound message",
    },
    "generate_bounce_recovery_whatsapp_v1": {
        "category": "customer_facing_language",
        "purpose": "draft approval-gated WhatsApp bounce-recovery outreach",
    },
    "generate_opportunity_whatsapp_v1": {
        "category": "customer_facing_language",
        "purpose": "draft approval-gated WhatsApp follow-up for a structured CRM opportunity stage",
    },
    "generate_customer_followup_v1": {
        "category": "customer_facing_language",
        "purpose": "draft approval-gated Email follow-up language",
    },
    "generate_initial_outreach_v1": {
        "category": "customer_facing_language",
        "purpose": "draft personalized approval-gated first outreach",
    },
    "generate_linkedin_outreach_v1": {
        "category": "customer_facing_language",
        "purpose": "draft research-grounded manual LinkedIn outreach language",
    },
}

DETERMINISTIC_ONLY = (
    "task_close",
    "due_date_check",
    "mx_check",
    "wa_registration",
    "reply_exists",
    "bounce_exists",
    "do_not_send",
    "duplicate_task",
    "customer_lifecycle",
    "notification_resolve",
    "approval_budget",
    "transport_state",
)


class ProviderUsagePolicyError(RuntimeError):
    pass


def require_task(task_name: str) -> dict[str, Any]:
    name = str(task_name or "").strip()
    item = _ALLOWED.get(name)
    if not item:
        raise ProviderUsagePolicyError(
            f"Provider task is not allowlisted by {VERSION}: {name or '<empty>'}"
        )
    return {
        "task": name,
        **item,
        "policy_version": VERSION,
    }


def status() -> dict[str, Any]:
    return {
        "version": VERSION,
        "allowed_tasks": {
            name: dict(meta) for name, meta in sorted(_ALLOWED.items())
        },
        "deterministic_only": list(DETERMINISTIC_ONLY),
        "principle": (
            "deterministic facts first; Provider only for semantic judgment "
            "or language generation"
        ),
    }
