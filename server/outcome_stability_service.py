"""P2-01 multi-window stability gate for Outcome Learning.

Three mature, non-overlapping acquisition cohorts must independently support the
same reply-rate-based direction before a recommendation becomes an apply
*candidate*. This service still never applies anything.
"""
from __future__ import annotations

import datetime
from typing import Any

import outcome_strategy_advisory as OSA

VERSION = "outcome-stability-gate-v1"
DEFAULT_WINDOW_DAYS = 30
DEFAULT_MATURITY_LAG_DAYS = 30
DEFAULT_WINDOWS = 3


def _date(value: str | datetime.date | datetime.datetime | None) -> datetime.date:
    if value is None:
        return datetime.date.today()
    if isinstance(value, datetime.datetime):
        return value.date()
    if isinstance(value, datetime.date):
        return value
    return datetime.date.fromisoformat(str(value)[:10])


def cohort_windows(
    *,
    as_of: str | datetime.date | datetime.datetime | None = None,
    window_days: int = DEFAULT_WINDOW_DAYS,
    maturity_lag_days: int = DEFAULT_MATURITY_LAG_DAYS,
    windows: int = DEFAULT_WINDOWS,
) -> list[dict[str, Any]]:
    window_days = max(7, min(int(window_days or DEFAULT_WINDOW_DAYS), 180))
    maturity_lag_days = max(7, min(int(maturity_lag_days or DEFAULT_MATURITY_LAG_DAYS), 180))
    windows = max(2, min(int(windows or DEFAULT_WINDOWS), 6))
    current = _date(as_of)
    latest_end = current - datetime.timedelta(days=maturity_lag_days + 1)
    out = []
    end = latest_end
    for index in range(windows):
        start = end - datetime.timedelta(days=window_days - 1)
        out.append({
            "index": index,
            "label": "recent_mature" if index == 0 else f"prior_{index}",
            "date_from": start.isoformat(),
            "date_to": end.isoformat(),
            "window_days": window_days,
            "maturity_lag_days": maturity_lag_days,
            "as_of": current.isoformat(),
        })
        end = start - datetime.timedelta(days=1)
    return out


def _key(row: dict[str, Any]) -> tuple[str, str, str]:
    return (
        str(row.get("dimension") or ""),
        str(row.get("value") or ""),
        str(row.get("target") or ""),
    )


def assess_advisory_windows(windows: list[dict[str, Any]]) -> dict[str, Any]:
    """Assess already-computed independent window advisories without mutation."""
    if len(windows) < 2:
        raise ValueError("stability gate requires at least two independent windows")
    rec_maps = []
    global_ready = []
    for item in windows:
        advisory = item.get("advisory") or item
        global_ready.append(bool((advisory.get("global_gate") or {}).get("ready")))
        rec_maps.append({_key(r): r for r in advisory.get("recommendations") or []})

    keys = set()
    for mapping in rec_maps:
        keys.update(mapping)
    stable = []
    unstable = []
    for key in sorted(keys):
        rows = [mapping.get(key) for mapping in rec_maps]
        if any(r is None for r in rows):
            unstable.append({
                "dimension": key[0], "value": key[1], "target": key[2],
                "reason": "missing_in_one_or_more_windows",
                "auto_apply": False,
            })
            continue
        statuses = [str(r.get("status") or "") for r in rows]
        directions = [r.get("direction") for r in rows]
        bases = [str((r.get("evidence") or {}).get("basis") or "") for r in rows]
        same_direction = len(set(directions)) == 1
        direction = directions[0] if same_direction else None
        all_ready = all(s == "advisory_ready" for s in statuses)
        reply_based = all(b == "reply_rate" for b in bases)
        eligible = (
            all(global_ready)
            and all_ready
            and same_direction
            and direction in {"increase", "decrease"}
            and reply_based
        )
        record = {
            "dimension": key[0],
            "value": key[1],
            "target": key[2],
            "direction": direction,
            "window_directions": directions,
            "window_bases": bases,
            "window_samples": [r.get("sample") or {} for r in rows],
            "all_windows_ready": all_ready and all(global_ready),
            "reply_rate_basis_all_windows": reply_based,
            "eligible_for_apply_candidate": eligible,
            "auto_apply": False,
        }
        if eligible:
            max_changes = [
                float(r["max_change_fraction"])
                for r in rows
                if r.get("max_change_fraction") is not None
            ]
            record["max_change_fraction"] = min(max_changes) if max_changes else None
            stable.append(record)
        else:
            if not all(global_ready):
                record["reason"] = "one_or_more_global_windows_insufficient"
            elif not all_ready:
                record["reason"] = "one_or_more_buckets_insufficient"
            elif not same_direction:
                record["reason"] = "direction_not_stable"
            elif direction not in {"increase", "decrease"}:
                record["reason"] = "stable_hold_not_apply_candidate"
            elif not reply_based:
                record["reason"] = "not_reply_rate_based_in_all_windows"
            unstable.append(record)

    return {
        "version": VERSION,
        "status": "stable_candidates_ready" if stable else "insufficient_or_unstable",
        "window_count": len(windows),
        "all_global_windows_ready": all(global_ready),
        "stable_apply_candidates": stable,
        "unstable_or_insufficient": unstable,
        "auto_apply": False,
        "safety": {
            "read_only": True,
            "auto_apply": False,
            "reply_rate_basis_required": True,
            "locked_controls": list(OSA.LOCKED_SAFETY_CONTROLS),
        },
    }


def calculate(
    conn,
    *,
    as_of: str | None = None,
    window_days: int = DEFAULT_WINDOW_DAYS,
    maturity_lag_days: int = DEFAULT_MATURITY_LAG_DAYS,
    windows: int = DEFAULT_WINDOWS,
    country: str = "",
    product_code: str = "",
    limit: int = 1000,
) -> dict[str, Any]:
    ranges = cohort_windows(
        as_of=as_of,
        window_days=window_days,
        maturity_lag_days=maturity_lag_days,
        windows=windows,
    )
    results = []
    for spec in ranges:
        advisory = OSA.calculate(
            conn,
            country=country,
            product_code=product_code,
            date_from=spec["date_from"],
            date_to=spec["date_to"],
            limit=limit,
        )
        results.append({**spec, "advisory": advisory})
    assessed = assess_advisory_windows(results)
    assessed["windows"] = results
    assessed["filters"] = {
        "country": country or None,
        "product_code": product_code or None,
        "as_of": ranges[0]["as_of"],
        "window_days": ranges[0]["window_days"],
        "maturity_lag_days": ranges[0]["maturity_lag_days"],
    }
    assessed["cohort_semantics"] = (
        "Prospects are grouped by candidate created_at into non-overlapping windows. "
        "The newest cohort ends before the maturity lag. Stable apply candidates require "
        "the same reply-rate-based direction in every window. Deep outcomes remain evidence only."
    )
    return assessed
