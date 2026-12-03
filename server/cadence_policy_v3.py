"""Customer follow-up cadence v3: tier x market offsets (owner-approved 2026-12-03).

Replaces the single D7 / D15 / D30 / D90 schedule for *newly materialised*
cadence tasks.  Tier B in a neutral-speed market keeps exactly the legacy
7/15/30/90 schedule; other tiers / markets scale it.  Every v3 task carries an
immutable note stamp so approval / dispatch gates, repair jobs and the stage
projector re-use the policy that created the task instead of re-deriving it
from data that may have changed later.  Tasks without a stamp keep the legacy
offsets (no mass rebasing of in-flight tasks).

A cadence due date only makes the customer *eligible* for a follow-up; every
draft still needs new business value, all existing gates and human approval.
"""
from __future__ import annotations

import os
import re
from typing import Any

import market_profile_policy as MARKET

VERSION = "customer-cadence-v3-20261203"

LEGACY_OFFSETS = (7, 15, 30, 90)
LEGACY_GAPS = (7, 8, 15, 60)

# Calendar-day offsets from the first real outbound and minimum gaps from the
# previous real outbound, for follow-up 1 / 2 / 3 and the quiet review.
TIER_BASE: dict[str, tuple[tuple[int, ...], tuple[int, ...]]] = {
    "A": ((4, 10, 24, 60), (4, 5, 10, 30)),
    "B": (LEGACY_OFFSETS, LEGACY_GAPS),
    "C": ((10, 21, 45, 120), (10, 10, 20, 60)),
    "D": ((14, 35, 70, 180), (14, 14, 28, 90)),
}
TIERS = tuple(TIER_BASE)

STEP_PURPOSE = {
    1: "简短提醒：确认相关性或转介，不重复完整介绍",
    2: "价值补充：给出新的角度（资料/价格区间/小样/应用），否则先研究",
    3: "礼貌收尾：低压力，询问何时再联系；无新增价值则不写",
    4: "低频复核：复核真实回复/项目/联系人变化，无新增价值转培育",
}

_STAMP_RE = re.compile(
    r"\[cadence_v3:tier=([ABCD]);market=([A-Z]{2}|--);o=(\d+),(\d+),(\d+),(\d+);"
    r"g=(\d+),(\d+),(\d+),(\d+)\]")
_STEP_RE = re.compile(r"\[cadence_step=([1-4])\]")

_LOW_FIT = re.compile(
    r"directory|marketplace|platform|consult|service provider|logistics|"
    r"媒体|黄页|平台|咨询|物流|服务商", re.I)


def enabled() -> bool:
    return os.environ.get("CRM_CADENCE_V3", "1") != "0"


def _scaled(values: tuple[int, ...], factor: float, floor: int = 3) -> tuple[int, ...]:
    out: list[int] = []
    for value in values:
        scaled = max(floor, int(value * factor + 0.5))
        if out and scaled <= out[-1]:
            scaled = out[-1] + 1
        out.append(scaled)
    return tuple(out)


def offsets_for(tier: str, factor: float) -> tuple[tuple[int, ...], tuple[int, ...]]:
    base_o, base_g = TIER_BASE.get(tier, TIER_BASE["B"])
    if abs(factor - 1.0) < 1e-9:
        return tuple(base_o), tuple(base_g)
    offsets = _scaled(base_o, factor)
    gaps = tuple(max(3, int(g * factor + 0.5)) for g in base_g)
    return offsets, gaps


def _signal_tier(conn, customer: dict[str, Any]) -> tuple[str, str]:
    """Evidence-only tier for cadence. Manual tier always wins.

    ``priority`` (SOP grade) is deliberately *not* used for cadence speed: it
    is a historical scoring field and feeds the daily planner instead.
    """
    manual = str(customer.get("account_tier") or "").strip().upper()
    if manual in TIER_BASE:
        return manual, "manual_account_tier"
    cid = customer.get("id")
    if conn is not None and cid:
        try:
            quote = conn.execute(
                "SELECT 1 FROM quotes WHERE customer_id=? LIMIT 1", (cid,)).fetchone()
            sample = conn.execute(
                "SELECT 1 FROM opportunity_samples WHERE customer_id=? LIMIT 1", (cid,)).fetchone()
            if quote or sample:
                return "A", "historical_quote_or_sample"
            click = conn.execute(
                """SELECT 1 FROM email_engagement_rollups r
                   JOIN email_outbox e ON e.id=r.email_id
                   WHERE e.customer_id=? AND COALESCE(r.qualified_clicks,0)>0 LIMIT 1""",
                (cid,)).fetchone()
            if click:
                return "A", "qualified_click"
        except Exception:
            # Optional evidence tables missing in a minimal/test schema.
            pass
    if _LOW_FIT.search(str(customer.get("customer_type") or "")):
        return "C", "low_fit_customer_type"
    return "B", "default"


def policy_for(conn, customer: dict[str, Any]) -> dict[str, Any]:
    if not enabled():
        return legacy_policy(customer)
    tier, tier_source = _signal_tier(conn, customer)
    profile = MARKET.profile_for(customer.get("country"))
    factor = float(profile.get("cadence_factor") or 1.0)
    offsets, gaps = offsets_for(tier, factor)
    return {"version": VERSION, "tier": tier, "tier_source": tier_source,
            "market": profile.get("iso2") or "--", "market_group": profile.get("market_group"),
            "cadence_speed": profile.get("cadence_speed"),
            "offsets": offsets, "gaps": gaps, "stamped": True}


def legacy_policy(customer: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"version": "customer-cadence-v2", "tier": "B", "tier_source": "legacy",
            "market": MARKET.iso2((customer or {}).get("country")) or "--",
            "market_group": None, "cadence_speed": "normal",
            "offsets": LEGACY_OFFSETS, "gaps": LEGACY_GAPS, "stamped": False}


def stamp(policy: dict[str, Any]) -> str:
    o, g = policy["offsets"], policy["gaps"]
    return (f"[cadence_v3:tier={policy['tier']};market={policy.get('market') or '--'};"
            f"o={o[0]},{o[1]},{o[2]},{o[3]};g={g[0]},{g[1]},{g[2]},{g[3]}]")


def step_marker(index: int) -> str:
    return f"[cadence_step={int(index)}]"


def from_note(note: Any) -> dict[str, Any] | None:
    match = _STAMP_RE.search(str(note or ""))
    if not match:
        return None
    values = [int(x) for x in match.groups()[2:]]
    return {"version": VERSION, "tier": match.group(1), "tier_source": "task_stamp",
            "market": match.group(2), "offsets": tuple(values[:4]),
            "gaps": tuple(values[4:]), "stamped": True}


def step_from_note(note: Any) -> int | None:
    match = _STEP_RE.search(str(note or ""))
    return int(match.group(1)) if match else None


def policy_for_task(note: Any, customer: dict[str, Any] | None = None) -> dict[str, Any]:
    """Stamped tasks use their own policy; unstamped tasks stay legacy."""
    return from_note(note) or legacy_policy(customer)
