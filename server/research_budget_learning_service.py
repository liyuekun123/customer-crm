"""P2-01 stable runtime learning for Discovery website research budget.

This service is read-only. It uses only completed Discovery Run outcomes and never
writes Discovery Settings or outbound state. A stable result may be consumed as a
bounded runtime overlay (at most +/-1 website from the configured base budget).
"""
from __future__ import annotations

import datetime
import json
from typing import Any


VERSION = "research-budget-learning-v1"
WINDOW_DAYS = 14
WINDOW_COUNT = 3
MATURITY_LAG_DAYS = 2
MIN_RUNS_PER_WINDOW = 5
MIN_RESEARCHED_PER_WINDOW = 20
INCREASE_MIN_QUALIFICATION_YIELD = 0.08
INCREASE_MIN_SKIPPED_SHARE = 0.15
DECREASE_MAX_QUALIFICATION_YIELD = 0.03
MAX_RUNTIME_DELTA = 1


def _dt(value: datetime.datetime | str | None) -> datetime.datetime:
    if isinstance(value, datetime.datetime):
        return value.replace(microsecond=0)
    if value:
        try:
            return datetime.datetime.fromisoformat(str(value)).replace(microsecond=0)
        except ValueError:
            pass
    return datetime.datetime.now().replace(microsecond=0)


def _loads(raw: Any) -> dict:
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw or "{}")
    except (TypeError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _researched_count(intent_stats_raw: Any) -> int:
    stats = _loads(intent_stats_raw)
    total = 0
    for bucket in stats.values():
        if isinstance(bucket, dict):
            total += int(bucket.get("website_researched") or 0)
    return total


def _window_bounds(as_of: datetime.datetime | str | None = None) -> list[tuple[datetime.datetime, datetime.datetime]]:
    anchor = _dt(as_of) - datetime.timedelta(days=MATURITY_LAG_DAYS)
    windows = []
    for index in range(WINDOW_COUNT):
        end = anchor - datetime.timedelta(days=WINDOW_DAYS * index)
        start = end - datetime.timedelta(days=WINDOW_DAYS)
        windows.append((start, end))
    return windows


def _window_snapshot(conn, start: datetime.datetime, end: datetime.datetime) -> dict[str, Any]:
    rows = conn.execute(
        """SELECT id,started_at,intent_stats_json,funnel_stats_json,
                  COALESCE(qualified_candidates,0) qualified_candidates
           FROM discovery_runs
           WHERE status='completed' AND started_at>=? AND started_at<?
           ORDER BY started_at,id""",
        (start.strftime("%Y-%m-%d %H:%M:%S"), end.strftime("%Y-%m-%d %H:%M:%S")),
    ).fetchall()
    researched = 0
    skipped = 0
    qualified = 0
    usable_runs = 0
    for row in rows:
        researched_run = _researched_count(row["intent_stats_json"])
        funnel = _loads(row["funnel_stats_json"])
        if researched_run > 0 or int(funnel.get("research_budget_skipped") or 0) > 0:
            usable_runs += 1
        researched += researched_run
        skipped += int(funnel.get("research_budget_skipped") or 0)
        qualified += int(row["qualified_candidates"] or 0)
    qualification_yield = float(qualified) / float(researched) if researched > 0 else 0.0
    considered = researched + skipped
    skipped_share = float(skipped) / float(considered) if considered > 0 else 0.0
    ready = usable_runs >= MIN_RUNS_PER_WINDOW and researched >= MIN_RESEARCHED_PER_WINDOW
    direction = "insufficient_data"
    reason = "window_sample_below_gate"
    if ready:
        if (
            qualification_yield >= INCREASE_MIN_QUALIFICATION_YIELD
            and skipped_share >= INCREASE_MIN_SKIPPED_SHARE
        ):
            direction = "increase"
            reason = "qualified_yield_strong_and_budget_skips_material"
        elif qualification_yield <= DECREASE_MAX_QUALIFICATION_YIELD:
            direction = "decrease"
            reason = "qualified_yield_persistently_low"
        else:
            direction = "hold"
            reason = "research_yield_or_skip_pressure_not_decisive"
    return {
        "start": start.strftime("%Y-%m-%d %H:%M:%S"),
        "end": end.strftime("%Y-%m-%d %H:%M:%S"),
        "runs": len(rows),
        "usable_runs": usable_runs,
        "researched": researched,
        "skipped_by_budget": skipped,
        "qualified": qualified,
        "qualification_yield": qualification_yield,
        "skipped_share": skipped_share,
        "ready": ready,
        "direction": direction,
        "reason": reason,
    }


def calculate(conn, *, as_of: datetime.datetime | str | None = None) -> dict[str, Any]:
    windows = [_window_snapshot(conn, start, end) for start, end in _window_bounds(as_of)]
    all_ready = all(bool(window.get("ready")) for window in windows)
    directions = [str(window.get("direction") or "") for window in windows]
    stable_direction = None
    if all_ready and directions and len(set(directions)) == 1 and directions[0] in {"increase", "decrease"}:
        stable_direction = directions[0]
    runtime_delta = 1 if stable_direction == "increase" else (-1 if stable_direction == "decrease" else 0)
    status = "stable_budget_ready" if stable_direction else (
        "insufficient_data" if not all_ready else "stable_hold_or_conflict"
    )
    return {
        "version": VERSION,
        "status": status,
        "stable_direction": stable_direction,
        "runtime_delta": max(-MAX_RUNTIME_DELTA, min(MAX_RUNTIME_DELTA, runtime_delta)),
        "max_runtime_delta": MAX_RUNTIME_DELTA,
        "settings_auto_apply": False,
        "mutates_settings": False,
        "windows": windows,
        "rules": {
            "window_days": WINDOW_DAYS,
            "window_count": WINDOW_COUNT,
            "maturity_lag_days": MATURITY_LAG_DAYS,
            "min_runs_per_window": MIN_RUNS_PER_WINDOW,
            "min_researched_per_window": MIN_RESEARCHED_PER_WINDOW,
            "increase_min_qualification_yield": INCREASE_MIN_QUALIFICATION_YIELD,
            "increase_min_skipped_share": INCREASE_MIN_SKIPPED_SHARE,
            "decrease_max_qualification_yield": DECREASE_MAX_QUALIFICATION_YIELD,
        },
    }
