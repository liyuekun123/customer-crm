"""Central policy for user-visible CRM alerts.

Unknown notification kinds are preserved (pass-through) so a new safety signal
cannot be silently lost. Only explicitly normal business states are suppressed.
"""
from __future__ import annotations

from typing import Any

VERSION = "alert-policy-v1"

MUST_ALERT = {
    "smtp_channel_failure": {"category":"smtp_transport_failure","min_severity":"error"},
    "database_performance_attention": {"category":"database_performance","min_severity":"warning"},
    "acquisition_v3_health_attention": {"category":"acquisition_health","min_severity":"warning"},
    "agent_ai_failure": {"category": "ai_provider_failure", "min_severity": "error"},
    "agent_ai_safety_block": {"category": "ai_safety_block", "min_severity": "warning"},
    "email_delivery": {"category": "send_state_uncertain", "min_severity": "warning"},
    "stale_reply_draft": {"category": "duplicate_send_or_stale_context_risk", "min_severity": "warning"},
    "whatsapp_cancel_failed": {"category": "cancel_schedule_failed", "min_severity": "warning"},
    "email_bounce_sync_error": {"category": "email_sync_fatal", "min_severity": "error"},
    "orchestrator_step_fatal": {"category": "worker_or_sync_fatal", "min_severity": "error"},
    "orchestrator_supervisor_failure": {"category": "worker_health", "min_severity": "error"},
    "orchestrator_auto_recovered": {"category": "worker_health", "min_severity": "warning"},
    "crm_process_recovered": {"category": "service_health", "min_severity": "warning"},
    "agent_worker_heartbeat": {"category": "worker_health", "min_severity": "error"},
    "agent_worker_stalled": {"category": "worker_health", "min_severity": "warning"},
    "agent_worker_coverage_gap": {"category": "worker_health", "min_severity": "warning"},
    "terminal_outbound_attention": {"category": "terminal_outbound_risk", "min_severity": "warning"},
    "task_worker_gap": {"category": "worker_coverage_gap", "min_severity": "warning"},
    "gate_recovery_exhausted": {"category": "recovery_exhausted", "min_severity": "warning"},
    "whatsapp_identity_conflict": {"category": "data_identity_conflict", "min_severity": "warning"},
    "orchestrator_dependency_paused": {"category": "dependency_lane_paused", "min_severity": "warning"},
    "task_state_invariant": {"category": "task_state_invariant", "min_severity": "warning"},
    "task_state_auto_recovered": {"category": "task_state_recovered", "min_severity": "warning"},
    "worker_transition_loop": {"category": "worker_transition_loop", "min_severity": "warning"},
    "task_state_churn": {"category": "task_scheduler_churn", "min_severity": "error"},
    "approved_unscheduled": {"category": "workflow_stuck_after_approval", "min_severity": "warning"},
    "scheduled_overdue": {"category": "workflow_stuck_after_schedule", "min_severity": "warning"},
    "acquisition_supply_stalled": {"category": "acquisition_supply_stalled", "min_severity": "error"},
    "acquisition_supply_starvation": {"category": "acquisition_supply_starvation", "min_severity": "error"},
    "acquisition_quality_starvation": {"category": "acquisition_quality_starvation", "min_severity": "warning"},
    "acquisition_source_degraded": {"category": "acquisition_source_degraded", "min_severity": "warning"},
    "acquisition_evidence_bottleneck": {"category": "acquisition_evidence_bottleneck", "min_severity": "warning"},
    "dispatch_stuck": {"category": "workflow_stuck_during_dispatch", "min_severity": "warning"},
    "cadence_followup_draft_missing": {"category": "overdue_followup_no_draft", "min_severity": "warning"},
    "scheduler_followup_stuck": {"category": "scheduler_no_progress", "min_severity": "error"},
    "scheduler_codex_quota_wait": {"category":"ai_provider_quota_wait","min_severity":"warning"},
    "scheduler_ai_failure_burst": {"category": "ai_provider_failure_burst", "min_severity": "error"},
    "scheduler_ai_zero_yield": {"category": "ai_wasted_calls", "min_severity": "error"},
    "scheduler_prospect_research_stalled": {"category": "prospect_research_stalled", "min_severity": "error"},
    "scheduler_prospect_research_zero_yield": {"category": "prospect_research_wasted_calls", "min_severity": "error"},
    "scheduler_prospect_research_dispatch_gap": {"category": "prospect_research_dispatch_gap", "min_severity": "error"},
    "scheduler_prospect_research_ledger_gap": {"category": "prospect_research_ledger_gap", "min_severity": "error"},
}

# Company-level P0 notifications are visible only to signed administrators.
ADMIN_P0_PUSH_KINDS = frozenset({
    "smtp_channel_failure",
    "database_performance_attention",
    "scheduler_codex_quota_wait", "scheduler_followup_stuck", "scheduler_ai_failure_burst",
    "scheduler_ai_zero_yield", "task_state_churn", "worker_transition_loop",
    "orchestrator_step_fatal", "orchestrator_supervisor_failure",
    "orchestrator_dependency_paused", "agent_worker_heartbeat",
    "scheduler_prospect_research_stalled", "scheduler_prospect_research_zero_yield",
    "scheduler_prospect_research_dispatch_gap",
    "scheduler_prospect_research_ledger_gap",
})

SUPPRESS = {
    "normal_no_reply": "normal no-reply cadence is not an exception",
    "normal_pause": "normal pause is expected lifecycle behavior",
    "low_frequency": "low-frequency routing is expected lifecycle behavior",
    "task_auto_close": "deterministic task cleanup is expected maintenance",
    "contact_research_no_result": "one normal contact-research miss is not exceptional",
}

_SEVERITY_RANK = {"info": 0, "warning": 1, "error": 2}


def classify(kind: str, severity: str | None = None) -> dict[str, Any]:
    name = str(kind or "").strip()
    sev = str(severity or "info").strip().lower()
    if name in SUPPRESS:
        return {
            "version": VERSION,
            "kind": name,
            "action": "suppress",
            "reason": SUPPRESS[name],
            "severity": sev,
        }
    meta = MUST_ALERT.get(name)
    if meta:
        minimum = meta["min_severity"]
        effective = (
            minimum
            if _SEVERITY_RANK.get(sev, 0) < _SEVERITY_RANK[minimum]
            else sev
        )
        return {
            "version": VERSION,
            "kind": name,
            "action": "alert",
            "category": meta["category"],
            "minimum_severity": minimum,
            "severity": effective,
        }
    return {
        "version": VERSION,
        "kind": name,
        "action": "pass",
        "reason": "unclassified kinds are preserved fail-open-for-visibility",
        "severity": sev,
    }


def status() -> dict[str, Any]:
    return {
        "version": VERSION,
        "must_alert": {k: dict(v) for k, v in sorted(MUST_ALERT.items())},
        "suppressed_normal_states": dict(sorted(SUPPRESS.items())),
        "unknown_kind_behavior": "preserve",
    }
