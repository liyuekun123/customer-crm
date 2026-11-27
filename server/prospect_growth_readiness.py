"""Maturity gate for HQ-04 Lookalike and HQ-05 Timing.

The module exposes readiness and explainable seed/timing inputs only.  It does
not expand candidates until the sample gate is mature.
"""
from __future__ import annotations

import datetime
import json
import aq03_evidence_recovery_policy as AQ03

VERSION = "hq04-05-growth-readiness-v1"
MIN_V3_AB = 10
MIN_STRONG_PURCHASE = 3
MIN_OUTCOME_REPLIES = 3
MIN_DATED_TIMING = 5


def _json(raw, default):
    try:
        x = json.loads(raw or "")
        return x if isinstance(x, type(default)) else default
    except Exception:
        return default


def calculate(conn) -> dict:
    import prospect_lookalike_v3 as LOOK
    plan=LOOK.build(conn)
    plan["seeds"]=[{"profile_id":p["profile_id"],"scene":p["scene"],"region":p["region"],
                    "size":p["size"],"seed_count":p["seed_count"]} for p in plan["profiles"]]
    plan["budget"]=LOOK.budget(conn)
    timing_ready=(plan["threshold"]["v3_ab"]["actual"]>=MIN_V3_AB and plan["timing_count"]>=MIN_DATED_TIMING)
    return {"version":VERSION,"lookalike":plan,"timing":{"status":"ready" if timing_ready else "locked_until_mature",
        "ready":timing_ready,"threshold":{"v3_ab":plan["threshold"]["v3_ab"],
            "dated_timing_signals":{"actual":plan["timing_count"],"required":MIN_DATED_TIMING}},
        "max_score":5,"can_upgrade_low_fit_to_a":False},
        "safety":{"lookalike_expansion_auto_start":False,"timing_changes_buyer_fit":False,
            "timing_changes_hard_gates":False,"rejected_can_seed":False,"source_platform_can_seed":False}}
