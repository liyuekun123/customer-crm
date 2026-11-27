"""Readiness gate for Trade-first acquisition.

The pilot stays locked until trade-assisted enrichment proves a measurable lift.
No paid provider and no candidate creation happens in this module.
"""
from __future__ import annotations

import prospect_trade_data_decision as PTD

VERSION = "trade-first-acquisition-gate-v1"


def calculate(conn, *, country: str = "", product_code: str = "") -> dict:
    decision = PTD.calculate(conn, country=country, product_code=product_code)
    trade = decision.get("trade_evidence") or {}
    coverage = decision.get("free_source_coverage") or {}
    lift = bool(trade.get("lift_signal"))
    comparable = int(coverage.get("comparable_primary_sources") or 0)
    roi_ready = bool((decision.get("source_roi") or {}).get("status") == "sufficient_data")
    ready = bool(lift and comparable >= 2 and roi_ready)
    reasons = []
    if not roi_ready:
        reasons.append("Source ROI mature gate 未达到")
    if comparable < 2:
        reasons.append("至少需要 2 个 free primary Source 达到可比较样本")
    if not lift:
        reasons.append("trade-assisted cohort 尚未达到 qualification +10% 或 promotion +5% lift")
    return {
        "version": VERSION,
        "status": "pilot_ready" if ready else "locked",
        "pilot_ready": ready,
        "query_plan": (
            {
                "lane": "trade_first_pilot",
                "flow": "product/category → public importer lookup → company identity → normal ICP/evidence pipeline",
                "country": country or None,
                "product_code": product_code or None,
                "candidate_cap": 5,
                "requires_manual_start": True,
            }
            if ready else None
        ),
        "evidence": {
            "trade_assisted_sample": trade.get("assisted_sample", 0),
            "trade_lift_signal": lift,
            "comparable_primary_sources": comparable,
            "source_roi_ready": roi_ready,
        },
        "blocked_by": reasons,
        "authorized_record_preview":{"method":"POST","path":"/api/discovery/trade-first/preview","max_records":1000,"read_only":True,"requires_authorized_original_rows":True},
        "safety": {
            "automatic_acquisition": False,
            "automatic_paid_provider": False,
            "creates_candidate": False,
            "requires_manual_start": True,
            "same_identity_icp_evidence_pipeline_required": True,
        },
    }
