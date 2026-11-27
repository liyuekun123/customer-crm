"""P2-01 advisory-only strategy learning gate.

Consumes Outcome Fact v1 and produces bounded recommendations only when the
sample is large enough. It has no persistence path and cannot mutate discovery,
daily acquisition, cadence, approval or transport settings.
"""
from __future__ import annotations

from typing import Any

import outcome_learning_service as OLS

VERSION = "outcome-strategy-advisory-v1"
MIN_TOTAL_CONTACTED = 30
MIN_BUCKET_PROSPECTS = 20
MIN_BUCKET_CONTACTED = 10
MIN_BUCKET_REPLIES = 2
REPLY_LIFT = 0.10
QUALIFICATION_LIFT = 0.15
MAX_ALLOCATION_CHANGE = 0.20

ACTIONABLE_DIMENSIONS = {
    "source": "source_allocation",
    "country": "discovery_scope_priority",
    "product": "discovery_scope_priority",
    "application": "discovery_scope_priority",
    "company_type": "discovery_scope_priority",
    "contact_role": "contact_role_priority",
}
OBSERVATION_ONLY_DIMENSIONS = {
    "outreach_channel": "channel_observation_only",
    "message_intent": "message_intent_observation_only",
}
LOCKED_SAFETY_CONTROLS = [
    "outbound_requires_human_approval",
    "email_send_authority",
    "whatsapp_send_authority",
    "do_not_send_rules",
    "bounce_suppression",
    "whatsapp_identity_verification",
    "provider_failure_retry_safety",
]


def _rate(row: dict[str, Any], key: str) -> float | None:
    value = (row.get("rates") or {}).get(key)
    return None if value is None else float(value)


def _eligible(row: dict[str, Any]) -> tuple[bool, list[str]]:
    missing = []
    if int(row.get("prospects") or 0) < MIN_BUCKET_PROSPECTS:
        missing.append(f"prospects<{MIN_BUCKET_PROSPECTS}")
    if int(row.get("contacted") or 0) < MIN_BUCKET_CONTACTED:
        missing.append(f"contacted<{MIN_BUCKET_CONTACTED}")
    if int(row.get("replied") or 0) < MIN_BUCKET_REPLIES:
        missing.append(f"replied<{MIN_BUCKET_REPLIES}")
    return not missing, missing


def _direction(
    row: dict[str, Any], *, baseline_reply: float | None, baseline_qualification: float | None,
    dimension: str,
) -> tuple[str, dict[str, Any]]:
    reply = _rate(row, "reply_rate")
    qualification = _rate(row, "qualification_rate")
    reply_delta = None if reply is None or baseline_reply is None else round(reply - baseline_reply, 4)
    qualification_delta = (
        None if qualification is None or baseline_qualification is None
        else round(qualification - baseline_qualification, 4)
    )
    downstream = int(row.get("quoted") or 0) + int(row.get("sampled") or 0) + int(row.get("trial") or 0) + 2 * int(row.get("won") or 0)

    role_like = dimension in {"contact_role"}
    basis = "mixed"
    if reply_delta is not None and reply_delta >= REPLY_LIFT:
        direction = "increase"
        basis = "reply_rate"
    elif (
        not role_like
        and qualification_delta is not None
        and qualification_delta >= QUALIFICATION_LIFT
        and downstream > 0
        and (reply_delta is None or reply_delta >= 0)
    ):
        direction = "increase"
        basis = "qualification_plus_downstream"
    elif (
        reply_delta is not None and reply_delta <= -REPLY_LIFT
        and (role_like or qualification_delta is None or qualification_delta <= 0)
    ):
        direction = "decrease"
        basis = "reply_rate"
    else:
        direction = "hold"
    return direction, {
        "basis": basis,
        "reply_rate": reply,
        "baseline_reply_rate": baseline_reply,
        "reply_delta": reply_delta,
        "qualification_rate": qualification,
        "baseline_qualification_rate": baseline_qualification,
        "qualification_delta": qualification_delta,
        "downstream_signal_count": downstream,
    }


def advise_from_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    totals = snapshot.get("totals") or {}
    total_contacted = int(totals.get("contacted") or 0)
    baseline_reply = _rate(totals, "reply_rate")
    baseline_qualification = _rate(totals, "qualification_rate")
    global_ready = (
        int(totals.get("prospects") or 0) >= MIN_BUCKET_PROSPECTS
        and total_contacted >= MIN_TOTAL_CONTACTED
        and baseline_reply is not None
    )

    recommendations = []
    observations = []
    dimensions = snapshot.get("dimensions") or {}
    for dimension, target in ACTIONABLE_DIMENSIONS.items():
        for row in dimensions.get(dimension) or []:
            eligible, missing = _eligible(row)
            if not global_ready or not eligible:
                recommendations.append({
                    "dimension": dimension,
                    "value": row.get("value"),
                    "target": target,
                    "status": "insufficient_data",
                    "direction": None,
                    "sample": {
                        "prospects": int(row.get("prospects") or 0),
                        "contacted": int(row.get("contacted") or 0),
                        "replied": int(row.get("replied") or 0),
                    },
                    "missing": ([f"total_contacted<{MIN_TOTAL_CONTACTED}"] if not global_ready else []) + missing,
                    "auto_apply": False,
                })
                continue
            direction, evidence = _direction(
                row,
                baseline_reply=baseline_reply,
                baseline_qualification=baseline_qualification,
                dimension=dimension,
            )
            recommendations.append({
                "dimension": dimension,
                "value": row.get("value"),
                "target": target,
                "status": "advisory_ready",
                "direction": direction,
                "max_change_fraction": MAX_ALLOCATION_CHANGE if target == "source_allocation" else None,
                "sample": {
                    "prospects": int(row.get("prospects") or 0),
                    "contacted": int(row.get("contacted") or 0),
                    "replied": int(row.get("replied") or 0),
                    "quoted": int(row.get("quoted") or 0),
                    "sampled": int(row.get("sampled") or 0),
                    "trial": int(row.get("trial") or 0),
                    "won": int(row.get("won") or 0),
                },
                "evidence": evidence,
                "auto_apply": False,
            })

    for dimension, target in OBSERVATION_ONLY_DIMENSIONS.items():
        for row in dimensions.get(dimension) or []:
            observations.append({
                "dimension": dimension,
                "value": row.get("value"),
                "target": target,
                "status": "observation_only",
                "sample": {
                    "prospects": int(row.get("prospects") or 0),
                    "contacted": int(row.get("contacted") or 0),
                    "replied": int(row.get("replied") or 0),
                    "quoted": int(row.get("quoted") or 0),
                    "won": int(row.get("won") or 0),
                },
                "rates": row.get("rates") or {},
                "auto_apply": False,
            })

    ready_count = sum(1 for x in recommendations if x["status"] == "advisory_ready")
    changed_count = sum(
        1 for x in recommendations
        if x["status"] == "advisory_ready" and x["direction"] in {"increase", "decrease"}
    )
    return {
        "version": VERSION,
        "status": "advisory_ready" if global_ready and ready_count else "insufficient_data",
        "global_gate": {
            "ready": global_ready,
            "total_prospects": int(totals.get("prospects") or 0),
            "total_contacted": total_contacted,
            "baseline_reply_rate": baseline_reply,
            "baseline_qualification_rate": baseline_qualification,
            "requirements": {
                "total_contacted": MIN_TOTAL_CONTACTED,
                "bucket_prospects": MIN_BUCKET_PROSPECTS,
                "bucket_contacted": MIN_BUCKET_CONTACTED,
                "bucket_replies": MIN_BUCKET_REPLIES,
            },
        },
        "recommendations": recommendations,
        "observations": observations,
        "summary": {
            "advisory_ready": ready_count,
            "increase_or_decrease": changed_count,
            "insufficient": sum(1 for x in recommendations if x["status"] == "insufficient_data"),
        },
        "research_budget_advisory": {
            "status": "observation_only",
            "reason": "Outcome Fact v1 can expose qualification/reply differences, but this revision does not map them directly into website_research_budget changes.",
            "auto_apply": False,
        },
        "daily_quota_advisory": {
            "status": "not_enabled",
            "reason": "Daily quota changes require stable multi-window evidence; one aggregate cohort is not sufficient.",
            "auto_apply": False,
        },
        "safety": {
            "read_only": True,
            "auto_apply": False,
            "mutates_discovery_settings": False,
            "mutates_daily_acquisition_policy": False,
            "mutates_cadence": False,
            "mutates_outbound_policy": False,
            "locked_controls": list(LOCKED_SAFETY_CONTROLS),
        },
        "rules": {
            "reply_lift": REPLY_LIFT,
            "qualification_lift": QUALIFICATION_LIFT,
            "max_source_allocation_change_fraction": MAX_ALLOCATION_CHANGE,
        },
    }


def calculate(conn, **filters) -> dict[str, Any]:
    snapshot = OLS.snapshot(conn, **filters)
    advisory = advise_from_snapshot(snapshot)
    advisory["outcome_fact"] = {
        "version": snapshot.get("version"),
        "filters": snapshot.get("filters"),
        "totals": snapshot.get("totals"),
        "fact_count": snapshot.get("fact_count"),
    }
    return advisory
