"""DS-07 maturity-gated Source Allocation planner.

This layer deliberately separates "we have a directional signal" from
"runtime is allowed to use it".  Allocation never disables a source and never
loosens any discovery or promotion gate.
"""
from __future__ import annotations

import os

import outcome_stability_service as OST
import prospect_source_roi as ROI

VERSION = "ds07-source-allocation-v1"
MAX_CHANGE_FRACTION = 0.20
EXPLORATION_FLOOR = 0.10
RUNTIME_ENABLED = str(os.getenv("CRM_DS07_SOURCE_ALLOCATION_RUNTIME", "0")).strip().lower() in {"1","true","yes","on"}


def _enabled_sources(conn) -> list[dict]:
    return [dict(r) for r in conn.execute(
        """SELECT id,source_name,source_type,country,priority,quality_tier,crawl_health
           FROM discovery_source_registry WHERE is_enabled=1 ORDER BY id"""
    )]


def calculate(conn, *, roi: dict | None = None, stability: dict | None = None, portfolio: dict | None = None) -> dict:
    roi = roi or ROI.calculate(conn)
    try:
        stability = stability or OST.calculate(conn)
    except Exception as exc:
        stability = {
            "version": getattr(OST, "VERSION", None),
            "status": "unavailable",
            "stable_apply_candidates": [],
            "error": f"{type(exc).__name__}:{exc}",
        }

    if portfolio is None:
        import prospect_source_portfolio_acceptance as PORTFOLIO
        portfolio = PORTFOLIO.calculate(conn)
    portfolio_rows = {
        str(r.get("source_id") or ""): r for r in (portfolio.get("sources") or [])
    }
    roi_rows = {str(r.get("source_key") or ""): r for r in roi.get("primary_attribution") or []}
    stable = {
        str(r.get("value") or ""): r
        for r in stability.get("stable_apply_candidates") or []
        if r.get("target") == "source_allocation" and r.get("dimension") == "source"
    }
    enabled = _enabled_sources(conn)
    plan = []
    runtime_directions = {}
    advisory_ready = 0

    for source in enabled:
        sid = source["id"]
        row = roi_rows.get(sid)
        maturity = (row or {}).get("maturity") or {}
        stage = maturity.get("stage") or "insufficient_data"
        rec = stable.get(sid)
        direction = str((rec or {}).get("direction") or "")
        stable_ready = bool((rec or {}).get("eligible_for_apply_candidate"))
        mature = stage == "mature_roi"
        ready = bool(mature and stable_ready and direction in {"increase","decrease"})
        change = 0.0
        if ready:
            change = min(
                MAX_CHANGE_FRACTION,
                max(0.0, float((rec or {}).get("max_change_fraction") or MAX_CHANGE_FRACTION)),
            )
            if direction == "decrease":
                change = -change
            advisory_ready += 1

        runtime_apply = bool(ready and RUNTIME_ENABLED)
        if runtime_apply:
            runtime_directions[sid] = direction

        p = portfolio_rows.get(sid) or {}
        p_tier = str((p.get("portfolio_tier") or {}).get("tier") or "P3_OBSERVE")
        p_state = str((p.get("acceptance") or {}).get("state") or "unknown")
        bounded_pref = (
            "priority" if p_tier in {"P0_SCALE_GATE","P1_BOUNDED_PRIORITY"}
            else "standard" if p_tier == "P2_BOUNDED_STANDARD"
            else "low" if p_tier.startswith("P3_")
            else "skip"
        )
        plan.append({
            "source_id": sid,
            "source_name": source.get("source_name"),
            "source_type": source.get("source_type"),
            "country": source.get("country"),
            "crawl_health": source.get("crawl_health"),
            "roi_stage": stage,
            "discovered": int((row or {}).get("discovered") or 0),
            "qualified": int((row or {}).get("qualified") or 0),
            "promoted": int((row or {}).get("promoted") or 0),
            "replied": int((row or {}).get("replied") or 0),
            "stable_direction": direction or None,
            "three_window_stable": stable_ready,
            "allocation_advisory_ready": ready,
            "change_fraction": round(change, 4),
            "candidate_cap_multiplier": round(1.0 + change, 2),
            "research_priority_delta": 1 if change > 0 else -1 if change < 0 else 0,
            "runtime_apply": runtime_apply,
            "portfolio_tier": p_tier,
            "portfolio_acceptance_state": p_state,
            "bounded_discovery_preference": bounded_pref,
            "portfolio_rank": p.get("portfolio_rank"),
            "exploration_floor": EXPLORATION_FLOOR,
            "missing": [
                *([] if mature else ["mature_roi"]),
                *([] if stable_ready else ["3_stable_mature_windows"]),
            ],
        })

    mature_count = sum(1 for x in plan if x["roi_stage"] == "mature_roi")
    if runtime_directions:
        status = "runtime_active"
    elif advisory_ready:
        status = "advisory_ready"
    else:
        status = "locked_insufficient_maturity"

    return {
        "version": VERSION,
        "status": status,
        "runtime_enabled": RUNTIME_ENABLED,
        "runtime_directions": runtime_directions,
        "summary": {
            "enabled_sources": len(enabled),
            "mature_sources": mature_count,
            "allocation_advisory_ready": advisory_ready,
            "runtime_direction_count": len(runtime_directions),
        },
        "plan": plan,
        "source_roi": {
            "status": roi.get("status"),
            "decision_ready": roi.get("decision_ready"),
            "roi_maturity": roi.get("roi_maturity"),
        },
        "portfolio_advisory": {
            "version": portfolio.get("version"),
            "summary": portfolio.get("summary") or {},
            "scaled_allocation_eligible": int((portfolio.get("summary") or {}).get("scaled_allocation_eligible") or 0),
            "controls_scaled_allocation": False,
        },
        "stability": {
            "version": stability.get("version"),
            "status": stability.get("status"),
            "window_count": stability.get("window_count"),
            "all_global_windows_ready": stability.get("all_global_windows_ready"),
        },
        "safety": {
            "max_change_fraction": MAX_CHANGE_FRACTION,
            "exploration_floor": EXPLORATION_FLOOR,
            "can_disable_source": False,
            "web_search_fallback_locked": True,
            "hard_gates_locked": True,
            "mutates_registry": False,
            "mutates_settings": False,
            "auto_apply": RUNTIME_ENABLED,
            "portfolio_tier_cannot_bypass_maturity": True,
        },
    }
