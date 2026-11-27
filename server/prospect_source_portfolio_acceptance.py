"""Source Portfolio Production Acceptance read model.

This stage answers two separate questions:
1) Is an enabled source safe/useful enough to keep in bounded production?
2) Is there enough outcome maturity to scale allocation?

Sparse pilot quality may satisfy (1) but never satisfies (2). This module is
read-only and intentionally keeps operational quality, evidence quality,
sample confidence and ROI maturity visible as separate dimensions.
"""
from __future__ import annotations

import acquisition_supply_controller as SUPPLY
import prospect_purchase_application_evidence as HPE
import prospect_source_quality as QUALITY
import prospect_source_roi as ROI

VERSION = "source-portfolio-production-acceptance-v1"


def _rate(num: int, den: int) -> float | None:
    if not den:
        return None
    return round(max(0.0, min(1.0, float(num) / float(den))), 4)


def _confidence(candidate_count: int, run_count: int, roi_stage: str) -> dict:
    if roi_stage == "mature_roi":
        level = "mature"
    elif candidate_count >= 10:
        level = "early_comparable"
    elif candidate_count >= 3 and run_count >= 2:
        level = "low_medium"
    elif candidate_count >= 1:
        level = "low"
    elif run_count >= 1:
        level = "pilot_only"
    else:
        level = "none"
    return {
        "level": level,
        "candidate_sample": candidate_count,
        "run_sample": run_count,
        "roi_stage": roi_stage,
        "scaled_allocation_evidence": roi_stage == "mature_roi",
    }


def _application_metrics(conn, candidate_ids: list[str]) -> dict:
    application_ready = 0
    purchase_verified = 0
    for candidate_id in candidate_ids:
        profile = HPE.read_profile(conn, candidate_id)
        if profile.get("application_ready"):
            application_ready += 1
        if profile.get("purchase_verified"):
            purchase_verified += 1
    return {
        "application_ready": application_ready,
        "purchase_verified": purchase_verified,
        "application_ready_rate": _rate(application_ready, len(candidate_ids)),
        "purchase_verified_rate": _rate(purchase_verified, len(candidate_ids)),
    }


def _diagnostic_score(*, funnel: dict, app: dict, health_status: str) -> dict:
    researched = int(funnel.get("researched") or 0)
    candidates = int(funnel.get("candidate_created") or 0)
    components = {
        "buyer_precision": _rate(int(funnel.get("buyer_icp") or 0), researched),
        "candidate_yield": _rate(candidates, researched),
        "contactability": _rate(int(funnel.get("contactable") or 0), candidates),
        "product_evidence": _rate(int(funnel.get("product_evidence") or 0), candidates),
        "application_ready": app.get("application_ready_rate"),
        "operational_health": (
            1.0 if health_status == "healthy"
            else 0.7 if health_status in {"empty", "error"}
            else 0.0
        ),
    }
    weights = {
        "buyer_precision": 0.30,
        "candidate_yield": 0.20,
        "contactability": 0.15,
        "product_evidence": 0.15,
        "application_ready": 0.10,
        "operational_health": 0.10,
    }
    score = round(sum(float(components[k] or 0) * weights[k] for k in weights) * 100, 1)
    return {
        "score": score,
        "components": components,
        "weights": weights,
        "interpretation": "diagnostic ranking only; sparse samples do not authorize scaled allocation",
    }


def _acceptance(*, funnel: dict, health_status: str, run_count: int, roi_stage: str) -> dict:
    researched = int(funnel.get("researched") or 0)
    buyers = int(funnel.get("buyer_icp") or 0)
    candidates = int(funnel.get("candidate_created") or 0)
    contactable = int(funnel.get("contactable") or 0)

    bounded = False
    scaled = False
    if health_status in {"cooldown", "degraded"}:
        state = "health_hold"
        action = "cooldown"
        reason = "Source operational health is not eligible now."
    elif run_count <= 0:
        state = "unproven"
        action = "observe"
        reason = "Enabled source has no recorded source run."
    elif candidates <= 0 and researched >= 5:
        state = "deprioritize"
        action = "deprioritize"
        reason = "Repeated research has not produced a Buyer ICP candidate."
    elif candidates <= 0:
        state = "observe"
        action = "observe"
        reason = "Pilot ran but candidate sample is still empty."
    elif buyers <= 0:
        state = "deprioritize"
        action = "deprioritize"
        reason = "Candidates exist without current Buyer ICP evidence."
    elif contactable <= 0:
        state = "bounded_observe"
        action = "research_contacts"
        reason = "Buyer candidates exist but contactability is not yet demonstrated."
    elif roi_stage == "mature_roi":
        state = "production_accepted"
        action = "eligible_for_scaled_allocation_gate"
        reason = "Operational gate passed and Source ROI has reached mature sample thresholds."
        bounded = True
        scaled = True
    else:
        state = "bounded_accepted"
        action = "keep_bounded"
        reason = "Real Buyer ICP and contactable output demonstrated, but outcome sample is not mature."
        bounded = True

    return {
        "state": state,
        "recommended_action": action,
        "reason": reason,
        "accepted_for_bounded_runtime": bounded,
        "eligible_for_scaled_allocation": scaled,
    }


def _portfolio_tier(*, acceptance: dict, efficiency: dict, candidates: int, researched: int) -> dict:
    state = str(acceptance.get("state") or "")
    buyer_precision = efficiency.get("buyer_precision")
    candidate_yield = efficiency.get("candidate_yield")
    contactable_rate = efficiency.get("contactable_rate")
    if state == "production_accepted":
        return {
            "tier": "P0_SCALE_GATE",
            "order": 0,
            "reason": "Mature ROI source; may proceed to the existing scaled-allocation stability gate.",
        }
    if state == "bounded_accepted":
        if (
            candidates >= 3
            and float(buyer_precision or 0) >= 0.50
            and float(candidate_yield or 0) >= 0.40
            and float(contactable_rate or 0) >= 0.50
        ):
            return {
                "tier": "P1_BOUNDED_PRIORITY",
                "order": 1,
                "reason": "Multiple real candidates with strong Buyer precision and research efficiency.",
            }
        if researched >= 5 and (
            float(buyer_precision or 0) < 0.30
            or float(candidate_yield or 0) < 0.20
        ):
            return {
                "tier": "P3_LOW_EFFICIENCY",
                "order": 3,
                "reason": "Real Buyer output exists, but research-to-buyer efficiency is currently weak.",
            }
        return {
            "tier": "P2_BOUNDED_STANDARD",
            "order": 2,
            "reason": "Safe bounded source with real Buyer output; sample remains too small for scaling.",
        }
    if state == "bounded_observe":
        return {
            "tier": "P3_RESEARCH_CONTACTS",
            "order": 3,
            "reason": "Buyer output exists but contact evidence requires research.",
        }
    if state in {"deprioritize", "health_hold"}:
        return {
            "tier": "P4_DEPRIORITIZE",
            "order": 4,
            "reason": acceptance.get("reason"),
        }
    return {
        "tier": "P3_OBSERVE",
        "order": 3,
        "reason": acceptance.get("reason"),
    }


def calculate(
    conn,
    *,
    supply_snapshot: dict | None = None,
    source_health_model: dict | None = None,
    quality_model: dict | None = None,
    roi_model: dict | None = None,
) -> dict:
    quality = quality_model or QUALITY.build_dashboard(conn)
    roi = roi_model or ROI.calculate(conn)
    if source_health_model is not None:
        health = source_health_model
    else:
        snapshot = supply_snapshot or {
            "timezone": "Asia/Shanghai",
            "policy": {},
            "checkpoint": {},
            "source_paths": {"web_search_fallback_available": True},
        }
        health = SUPPLY.source_health(conn, snapshot)

    roi_map = {
        str(x.get("source_key") or ""): x
        for x in roi.get("primary_attribution") or []
    }
    health_map = {
        str(x.get("source_id") or ""): x
        for x in health.get("sources") or []
    }

    rows = []
    for source in quality.get("sources") or []:
        source_id = str(source.get("source_id") or "")
        funnel = source.get("funnel") or {}
        candidate_ids = list(source.get("candidate_ids") or [])
        app = _application_metrics(conn, candidate_ids)
        roi_row = roi_map.get(source_id) or {}
        roi_stage = str(((roi_row.get("maturity") or {}).get("stage")) or "insufficient_data")
        health_row = health_map.get(source_id) or {}
        health_status = str(health_row.get("status") or "unknown")
        run_count = int(source.get("run_count") or 0)
        candidates = int(funnel.get("candidate_created") or 0)
        acceptance = _acceptance(
            funnel=funnel,
            health_status=health_status,
            run_count=run_count,
            roi_stage=roi_stage,
        )
        diagnostic = _diagnostic_score(
            funnel=funnel,
            app=app,
            health_status=health_status,
        )
        confidence = _confidence(candidates, run_count, roi_stage)
        researched = int(funnel.get("researched") or 0)
        research_per_candidate = round(researched / candidates, 2) if candidates else None
        efficiency = {
            "buyer_precision": _rate(int(funnel.get("buyer_icp") or 0), researched),
            "candidate_yield": _rate(candidates, researched),
            "contactable_rate": _rate(int(funnel.get("contactable") or 0), candidates),
            "research_per_candidate": research_per_candidate,
        }
        tier = _portfolio_tier(
            acceptance=acceptance,
            efficiency=efficiency,
            candidates=candidates,
            researched=researched,
        )
        rows.append({
            "source_id": source_id,
            "source_name": source.get("source_name"),
            "source_type": source.get("source_type"),
            "country": source.get("country"),
            "registry": {
                "enabled": bool(source.get("enabled")),
                "crawl_health": source.get("crawl_health"),
            },
            "operational_health": {
                "status": health_status,
                "eligible_now": bool(health_row.get("eligible_now", True)),
                "empty_streak": int(health_row.get("empty_streak") or 0),
                "error_streak": int(health_row.get("error_streak") or 0),
                "candidate_24h": int(health_row.get("candidate_24h") or 0),
            },
            "sample": {
                "runs": run_count,
                "researched": researched,
                "buyer_icp": int(funnel.get("buyer_icp") or 0),
                "candidates": candidates,
                "contactable": int(funnel.get("contactable") or 0),
                "product_evidence": int(funnel.get("product_evidence") or 0),
                **app,
            },
            "efficiency": efficiency,
            "roi": {
                "stage": roi_stage,
                "discovered": int(roi_row.get("discovered") or 0),
                "qualified": int(roi_row.get("qualified") or 0),
                "promoted": int(roi_row.get("promoted") or 0),
                "replied": int(roi_row.get("replied") or 0),
            },
            "confidence": confidence,
            "diagnostic": diagnostic,
            "acceptance": acceptance,
            "portfolio_tier": tier,
        })

    state_order = {
        "production_accepted": 0,
        "bounded_accepted": 1,
        "bounded_observe": 2,
        "observe": 3,
        "deprioritize": 4,
        "health_hold": 5,
        "unproven": 6,
    }
    confidence_order = {
        "mature": 0,
        "early_comparable": 1,
        "low_medium": 2,
        "low": 3,
        "pilot_only": 4,
        "none": 5,
    }
    rows.sort(key=lambda x: (
        int((x.get("portfolio_tier") or {}).get("order") or 9),
        confidence_order.get((x.get("confidence") or {}).get("level"), 9),
        state_order.get((x.get("acceptance") or {}).get("state"), 9),
        -float((x.get("diagnostic") or {}).get("score") or 0),
        str(x.get("source_id") or ""),
    ))
    for index, row in enumerate(rows, start=1):
        row["portfolio_rank"] = index

    return {
        "version": VERSION,
        "status": "read_model_ready",
        "summary": {
            "enabled_sources": len(rows),
            "bounded_accepted": sum(
                1 for x in rows if (x["acceptance"] or {}).get("accepted_for_bounded_runtime")
            ),
            "scaled_allocation_eligible": sum(
                1 for x in rows if (x["acceptance"] or {}).get("eligible_for_scaled_allocation")
            ),
            "deprioritize_or_hold": sum(
                1 for x in rows if (x["acceptance"] or {}).get("state")
                in {"deprioritize", "health_hold"}
            ),
            "roi_mature_sources": sum(
                1 for x in rows if (x["roi"] or {}).get("stage") == "mature_roi"
            ),
            "tier_counts": {
                tier: sum(1 for x in rows if (x.get("portfolio_tier") or {}).get("tier") == tier)
                for tier in (
                    "P0_SCALE_GATE","P1_BOUNDED_PRIORITY","P2_BOUNDED_STANDARD",
                    "P3_LOW_EFFICIENCY","P3_RESEARCH_CONTACTS","P3_OBSERVE",
                    "P4_DEPRIORITIZE",
                )
            },
        },
        "sources": rows,
        "portfolio_policy": {
            "hard_gate_before_score": True,
            "bounded_acceptance_requires_real_buyer_output": True,
            "scaled_allocation_requires_mature_roi": True,
            "diagnostic_score_authorizes_scaling": False,
            "sparse_samples_remain_exploration_only": True,
            "tier_controls_runtime": False,
        },
        "safety": {
            "read_only": True,
            "mutates_registry": False,
            "changes_source_allocation": False,
            "auto_enable_disable": False,
            "changes_quality_gates": False,
            "creates_customer": False,
            "creates_task": False,
            "creates_outbox": False,
        },
    }
