"""SPA-03 read-only Source Portfolio advisory overlay."""
from __future__ import annotations

VERSION = "source-portfolio-advisory-v1"

TIER_ORDER = {
    "P0_SCALE_GATE": 0,
    "P1_BOUNDED_PRIORITY": 1,
    "P2_BOUNDED_STANDARD": 2,
    "P3_LOW_EFFICIENCY": 3,
    "P3_RESEARCH_CONTACTS": 3,
    "P3_OBSERVE": 3,
    "P4_DEPRIORITIZE": 4,
}
SKIP_TIERS = {"P4_DEPRIORITIZE"}


def apply(source_health: dict, portfolio: dict) -> dict:
    """Overlay portfolio priority on operationally eligible source health.

    Health/cooldown remains the first hard gate. Portfolio tier only orders
    sources that are currently operationally eligible. P4 is skipped from the
    recommended recovery pool but never disabled in Registry.
    """
    portfolio_map = {
        str(row.get("source_id") or ""): row
        for row in portfolio.get("sources") or []
    }
    enriched = []
    skipped = []
    for position, source in enumerate(source_health.get("sources") or []):
        row = dict(source)
        p = portfolio_map.get(str(row.get("source_id") or "")) or {}
        tier = str((p.get("portfolio_tier") or {}).get("tier") or "P3_OBSERVE")
        tier_order = int(TIER_ORDER.get(tier, 3))
        acceptance_state = str((p.get("acceptance") or {}).get("state") or "unknown")
        portfolio_rank = int(p.get("portfolio_rank") or 999)
        operationally_eligible = bool(row.get("eligible_now"))
        portfolio_eligible = tier not in SKIP_TIERS
        advisory_eligible = operationally_eligible and portfolio_eligible
        row.update({
            "portfolio_tier": tier,
            "portfolio_tier_order": tier_order,
            "portfolio_rank": portfolio_rank,
            "portfolio_acceptance_state": acceptance_state,
            "portfolio_advisory_eligible": advisory_eligible,
            "portfolio_skip_reason": (
                "portfolio_deprioritized"
                if operationally_eligible and not portfolio_eligible
                else None
            ),
            "_health_position": position,
        })
        enriched.append(row)
        if operationally_eligible and not portfolio_eligible:
            skipped.append(row["source_id"])

    recommended = [x for x in enriched if x["portfolio_advisory_eligible"]]
    recommended.sort(key=lambda x: (
        int(x.get("portfolio_tier_order") or 9),
        int(x.get("portfolio_rank") or 999),
        # Keep operational exploration/fairness inside an equal portfolio tier.
        str(x.get("last_attempt_at") or ""),
        str(x.get("source_id") or ""),
    ))
    enriched.sort(key=lambda x: (
        0 if x["portfolio_advisory_eligible"] else 1,
        int(x.get("portfolio_tier_order") or 9),
        int(x.get("portfolio_rank") or 999),
        int(x.get("_health_position") or 0),
    ))
    for row in enriched:
        row.pop("_health_position", None)

    return {
        **source_health,
        "version": VERSION,
        "base_health_version": source_health.get("version"),
        "portfolio_version": portfolio.get("version"),
        "portfolio_advisory": True,
        "selected_source_id": recommended[0]["source_id"] if recommended else None,
        "ordered_source_ids": [x["source_id"] for x in recommended],
        "portfolio_skipped_source_ids": skipped,
        "portfolio_eligible_count": len(recommended),
        "sources": enriched,
        "safety": {
            "read_only": True,
            "mutates_registry": False,
            "auto_disable_source": False,
            "changes_quality_gates": False,
            "scaled_allocation_enabled": False,
            "web_search_fallback_preserved": True,
        },
    }
