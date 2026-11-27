"""SLO-08 read-only policy decision gate.

Turns SLO-07 observations into an auditable human decision packet.  It never
changes acquisition targets, quality gates, sources, workers, or outreach.
"""
from __future__ import annotations
from typing import Any
import acquisition_supply_trend as TREND

VERSION = "acquisition-supply-policy-gate-v1"
PHASE = "SLO-08"

def evaluate(conn, *, through_date: str | None = None, trend_review: dict[str, Any] | None = None) -> dict[str, Any]:
    trend = trend_review or TREND.analyze(conn, through_date=through_date)
    observed = int(trend.get("observed_days") or 0)
    coverage_complete = bool(trend.get("coverage_complete"))
    review = trend.get("policy_review") or {}
    review_available = bool(trend.get("policy_review_available"))
    status = str(review.get("status") or "observe")

    gate = "locked"
    decision = "observe"
    reason = f"仅有 {observed}/7 个真实观测日；策略变更闸门保持锁定。"
    allowed_actions: list[str] = []

    if review_available and coverage_complete:
        if status == "review_recommended":
            gate = "human_review"
            decision = "review_recommended"
            reason = str(review.get("reason") or "完整 7 天窗口发现持续性供给问题，需要人工复核。")
            allowed_actions = [
                "review_icp_and_evidence_configuration",
                "review_source_capacity_and_quality",
                "keep_quality_gate_unchanged_during_review",
            ]
        elif status == "healthy":
            gate = "hold"
            decision = "keep_policy"
            reason = str(review.get("reason") or "完整 7 天窗口未发现结构性供给问题。")
            allowed_actions = ["keep_current_policy"]

    persistent = trend.get("persistent_deficit") or {}
    evidence = {
        "observed_days": observed,
        "coverage_complete": coverage_complete,
        "trend": trend.get("trend"),
        "persistent_deficit": {
            "primary": persistent.get("primary"),
            "days": int(persistent.get("days") or 0),
            "share": persistent.get("share"),
        },
        "burn_rate": trend.get("burn_rate") or {},
        "policy_review_status": status,
    }
    return {
        "version": VERSION,
        "phase": PHASE,
        "read_only": True,
        "gate": gate,
        "decision": decision,
        "reason": reason,
        "human_approval_required": True,
        "allowed_actions": allowed_actions,
        "evidence": evidence,
        "automatic_change": False,
        "safety": {
            "changes_targets": False,
            "changes_quality_gates": False,
            "changes_source_registry": False,
            "starts_discovery": False,
            "creates_task": False,
            "creates_outbox": False,
            "creates_second_worker": False,
            "auto_approve": False,
            "auto_schedule": False,
            "auto_send": False,
        },
    }
