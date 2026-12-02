"""SLO-01 Acquisition Supply SLO policy + read model.

This module is intentionally read-only. It measures supply, inventory, pacing
and bottlenecks on top of the existing Daily Acquisition controller. It does
not execute recovery actions; SLO-03 owns the Recovery Planner.
"""
from __future__ import annotations

import datetime
import json
import math
from typing import Any
from zoneinfo import ZoneInfo

import daily_acquisition_service as DAS

VERSION = "acquisition-supply-slo-v1"
SETTING_KEY = "acquisition_supply_slo_v1"
DEFAULT_TIMEZONE = "Asia/Shanghai"
VALID_BUYER_FITS = {"target_buyer", "distributor_buyer", "mixed_peer_buyer"}
ACTIVE_STATUSES = {"discovered", "qualified", "on_hold"}

DEFAULT_POLICY: dict[str, Any] = {
    "enabled": True,
    "timezone": DEFAULT_TIMEZONE,
    "daily_buyer_icp_target": 3,
    "daily_application_ready_target": 2,
    "daily_development_ready_target": 1,
    "discovery_buffer_floor": 15,
    "discovery_buffer_target": 25,
    "research_buffer_floor": 6,
    "research_buffer_target": 10,
    "buyer_evidence_buffer_floor": 3,
    "buyer_evidence_buffer_target": 5,
    "development_ready_floor": 1,
    "development_ready_target": 3,
    "source_empty_streak_cooldown": 2,
    "source_error_streak_cooldown": 2,
    "source_cooldown_minutes": 120,
    "max_recovery_cycles_per_day": 8,
    "controller_stall_minutes": 30,
    "checkpoints": [
        {"time": "10:30", "ratio": 0.25},
        {"time": "14:30", "ratio": 0.60},
        {"time": "17:30", "ratio": 0.90},
        {"time": "20:00", "ratio": 1.00},
    ],
}

QUALITY_TARGET_MAP = {
    "buyer_icp": "daily_buyer_icp_target",
    "application_ready": "daily_application_ready_target",
    "development_ready": "daily_development_ready_target",
}

BUFFER_MAP = {
    "discovery_backlog": ("discovery_buffer_floor", "discovery_buffer_target"),
    "research_ready": ("research_buffer_floor", "research_buffer_target"),
    "buyer_evidence": ("buyer_evidence_buffer_floor", "buyer_evidence_buffer_target"),
    "development_ready": ("development_ready_floor", "development_ready_target"),
}


def _json(raw: Any, default):
    try:
        value = json.loads(raw or "")
        return value if isinstance(value, type(default)) else default
    except (TypeError, json.JSONDecodeError):
        return default


def _positive_int(value: Any, default: int) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return int(default)


def _normalize_checkpoints(value: Any) -> list[dict]:
    raw = value if isinstance(value, list) else DEFAULT_POLICY["checkpoints"]
    out = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        time_value = str(item.get("time") or "").strip()
        try:
            hour, minute = [int(x) for x in time_value.split(":", 1)]
            if not (0 <= hour <= 23 and 0 <= minute <= 59):
                raise ValueError
            ratio = float(item.get("ratio"))
            if not (0.0 <= ratio <= 1.0):
                raise ValueError
        except (ValueError, TypeError):
            continue
        out.append({"time": f"{hour:02d}:{minute:02d}", "ratio": round(ratio, 4)})
    if not out:
        out = [dict(x) for x in DEFAULT_POLICY["checkpoints"]]
    out.sort(key=lambda x: x["time"])
    return out


def normalize_policy(raw: dict[str, Any] | None) -> dict[str, Any]:
    raw = raw or {}
    out = dict(DEFAULT_POLICY)
    out.update({key: raw[key] for key in DEFAULT_POLICY if key in raw})
    for key in (
        "daily_buyer_icp_target",
        "daily_application_ready_target",
        "daily_development_ready_target",
        "discovery_buffer_floor",
        "discovery_buffer_target",
        "research_buffer_floor",
        "research_buffer_target",
        "buyer_evidence_buffer_floor",
        "buyer_evidence_buffer_target",
        "development_ready_floor",
        "development_ready_target",
        "source_empty_streak_cooldown",
        "source_error_streak_cooldown",
        "source_cooldown_minutes",
        "max_recovery_cycles_per_day",
        "controller_stall_minutes",
    ):
        out[key] = _positive_int(out.get(key), DEFAULT_POLICY[key])
    for floor, target in (
        ("discovery_buffer_floor", "discovery_buffer_target"),
        ("research_buffer_floor", "research_buffer_target"),
        ("buyer_evidence_buffer_floor", "buyer_evidence_buffer_target"),
        ("development_ready_floor", "development_ready_target"),
    ):
        out[target] = max(out[floor], out[target])
    out["enabled"] = bool(out.get("enabled", True))
    tz = str(out.get("timezone") or DEFAULT_TIMEZONE).strip()
    try:
        ZoneInfo(tz)
    except Exception:
        tz = DEFAULT_TIMEZONE
    out["timezone"] = tz
    out["checkpoints"] = _normalize_checkpoints(out.get("checkpoints"))
    out["version"] = VERSION
    return out


def get_policy(conn) -> dict[str, Any]:
    row = conn.execute(
        "SELECT value_json FROM discovery_settings WHERE setting_key=?",
        (SETTING_KEY,),
    ).fetchone()
    return normalize_policy(_json(row["value_json"], {}) if row else {})


def _day_bounds(day: str) -> tuple[str, str]:
    start = datetime.datetime.fromisoformat(day + "T00:00:00")
    end = start + datetime.timedelta(days=1)
    return start.strftime("%Y-%m-%d %H:%M:%S"), end.strftime("%Y-%m-%d %H:%M:%S")


def _current_local(as_of: datetime.datetime | None, timezone: str) -> datetime.datetime:
    zone = ZoneInfo(timezone)
    current = as_of or datetime.datetime.now(zone)
    if current.tzinfo is None:
        return current.replace(tzinfo=zone)
    return current.astimezone(zone)


def _latest_signal_maps(conn, *, repository=None) -> tuple[dict[str, dict], dict[str, dict]]:
    app: dict[str, dict] = {}
    purchase: dict[str, dict] = {}
    if repository is not None:
        rows=repository.rows("latest_signals")
    else:
        rows = conn.execute(
        """SELECT candidate_id,evidence_type,metadata_json,created_at,observed_at
           FROM prospect_evidence
           WHERE (evidence_type='application_signal' AND provenance='hq03:application:v1')
              OR (evidence_type='purchase_signal' AND provenance='hq03:purchase:v1')
           ORDER BY created_at,id"""
    ).fetchall()
    for row in rows:
        meta = _json(row["metadata_json"], {})
        payload = {
            "metadata": meta,
            "created_at": row["created_at"],
            "observed_at": row["observed_at"],
        }
        if row["evidence_type"] == "application_signal":
            app[row["candidate_id"]] = payload
        else:
            purchase[row["candidate_id"]] = payload
    return app, purchase


def _verified_contact_set(conn, *, repository=None) -> set[str]:
    if repository is not None:
        return {str(r["candidate_id"]) for r in repository.rows("verified_contacts")}
    return {
        str(r["candidate_id"])
        for r in conn.execute(
            """SELECT DISTINCT candidate_id
               FROM prospect_contacts
               WHERE verification_status IN ('accepted','verified')
                 AND (
                   COALESCE(email,'')<>'' OR COALESCE(phone,'')<>''
                   OR COALESCE(whatsapp,'')<>'' OR COALESCE(linkedin,'')<>''
                   OR COALESCE(is_gateway,0)=1
                 )"""
        )
    }


def _verified_contact_activity(conn) -> dict[str, str]:
    out: dict[str, str] = {}
    for row in conn.execute(
        """SELECT candidate_id,created_at,updated_at
           FROM prospect_contacts
           WHERE verification_status IN ('accepted','verified')
             AND (
               COALESCE(email,'')<>'' OR COALESCE(phone,'')<>''
               OR COALESCE(whatsapp,'')<>'' OR COALESCE(linkedin,'')<>''
               OR COALESCE(is_gateway,0)=1
             )"""
    ):
        stamp = max(str(row["created_at"] or ""), str(row["updated_at"] or ""))
        cid = str(row["candidate_id"])
        out[cid] = max(out.get(cid, ""), stamp)
    return out


def _specific_product_set(conn, *, repository=None) -> set[str]:
    if repository is not None:
        return {str(r["candidate_id"]) for r in repository.rows("specific_products")}
    return {
        str(r["candidate_id"])
        for r in conn.execute(
            """SELECT DISTINCT candidate_id
               FROM prospect_product_matches
               WHERE COALESCE(match_score,0)>0"""
        )
    }


def _purchase_verified(meta: dict) -> bool:
    return bool(
        str(meta.get("level") or "") in {"P2", "P3"}
        and meta.get("has_confirmed_trade_buyer")
    )


def _application_ready(meta: dict) -> bool:
    return str(meta.get("strength") or "").lower() == "strong"


def _is_active_candidate(candidate: dict) -> bool:
    return (
        candidate.get("crm_customer_id") is None
        and str(candidate.get("discovery_status") or "") in ACTIVE_STATUSES
        and str(candidate.get("country_validation_status") or "") != "mismatch"
    )


def _has_contact(candidate: dict, candidate_id: str, verified_contacts: set[str]) -> bool:
    return bool(
        candidate_id in verified_contacts
        or str(candidate.get("email") or "").strip()
        or str(candidate.get("phone") or "").strip()
    )


def _development_ready(
    candidate: dict,
    *,
    app_meta: dict,
    purchase_meta: dict,
    verified_contacts: set[str],
    specific_products: set[str],
) -> bool:
    cid = str(candidate["id"])
    if not _is_active_candidate(candidate):
        return False
    if str(candidate.get("buyer_fit") or "") not in VALID_BUYER_FITS:
        return False
    if str(candidate.get("country_validation_status") or "") not in {"confirmed", "likely"}:
        return False
    evidence_ready = (
        _application_ready(app_meta)
        or _purchase_verified(purchase_meta)
        or cid in specific_products
    )
    return bool(evidence_ready and _has_contact(candidate, cid, verified_contacts))


def quality_metrics(conn, *, day: str) -> dict[str, int]:
    start, end = _day_bounds(day)
    try:
        import acquisition_quality_transition as AQT
        transition_counts = AQT.daily_counts(conn, start, end)
        has_entered = bool(conn.execute("SELECT 1 FROM prospect_quality_transitions WHERE event_kind='entered' LIMIT 1").fetchone()) if transition_counts is not None else False
    except Exception:
        transition_counts = None
        has_entered = False
    app_map, purchase_map = _latest_signal_maps(conn)
    verified_contacts = _verified_contact_set(conn)
    verified_contact_activity = _verified_contact_activity(conn)
    specific_products = _specific_product_set(conn)
    candidates = [dict(r) for r in conn.execute("SELECT * FROM prospect_candidates")]

    buyer_icp = 0
    application_ready = 0
    purchase_verified = 0
    development_ready = 0

    for candidate in candidates:
        cid = str(candidate["id"])
        created = str(candidate.get("created_at") or "")
        app_signal = app_map.get(cid) or {}
        purchase_signal = purchase_map.get(cid) or {}
        app_meta = app_signal.get("metadata") or {}
        purchase_meta = purchase_signal.get("metadata") or {}
        if (
            start <= created < end
            and _is_active_candidate(candidate)
            and str(candidate.get("buyer_fit") or "") in VALID_BUYER_FITS
        ):
            buyer_icp += 1
        app_created = str(app_signal.get("created_at") or "")
        if start <= app_created < end and _application_ready(app_meta):
            application_ready += 1
        purchase_created = str(purchase_signal.get("created_at") or "")
        if start <= purchase_created < end and _purchase_verified(purchase_meta):
            purchase_verified += 1
        if _development_ready(
            candidate,
            app_meta=app_meta,
            purchase_meta=purchase_meta,
            verified_contacts=verified_contacts,
            specific_products=specific_products,
        ):
            evidence_activity = max(
                created,
                str(app_signal.get("created_at") or ""),
                str(purchase_signal.get("created_at") or ""),
                str(verified_contact_activity.get(cid) or ""),
            )
            if start <= evidence_activity < end:
                development_ready += 1

    result = {
        "buyer_icp": buyer_icp,
        "application_ready": application_ready,
        "development_ready": development_ready,
        "purchase_verified": purchase_verified,
    }
    if transition_counts is not None and has_entered:
        result["buyer_icp"] = transition_counts["buyer_icp"]
        result["application_ready"] = transition_counts["application_ready"]
        result["development_ready"] = transition_counts["development_ready"]
    return result


def inventory(conn, *, daily_inventory: dict[str, Any] | None = None) -> dict[str, int]:
    app_map, purchase_map = _latest_signal_maps(conn)
    verified_contacts = _verified_contact_set(conn)
    specific_products = _specific_product_set(conn)
    candidates = [dict(r) for r in conn.execute("SELECT * FROM prospect_candidates")]

    discovery_backlog = 0
    research_ready = 0
    buyer_evidence = 0
    development_ready = 0

    for candidate in candidates:
        cid = str(candidate["id"])
        if not _is_active_candidate(candidate):
            continue
        discovery_backlog += 1
        app_meta = (app_map.get(cid) or {}).get("metadata") or {}
        purchase_meta = (purchase_map.get(cid) or {}).get("metadata") or {}
        has_identity = bool(candidate.get("website") or candidate.get("domain"))
        has_verified_contact = _has_contact(candidate, cid, verified_contacts)
        buyer_fit = str(candidate.get("buyer_fit") or "")
        app_ready = _application_ready(app_meta)
        purchase_ready = _purchase_verified(purchase_meta)
        product_ready = cid in specific_products

        if has_identity and (
            buyer_fit not in VALID_BUYER_FITS
            or not app_ready
            or not has_verified_contact
        ):
            research_ready += 1

        if buyer_fit in VALID_BUYER_FITS and (
            not app_ready or not purchase_ready or not has_verified_contact or not product_ready
        ):
            buyer_evidence += 1

        if _development_ready(
            candidate,
            app_meta=app_meta,
            purchase_meta=purchase_meta,
            verified_contacts=verified_contacts,
            specific_products=specific_products,
        ):
            development_ready += 1

    daily_inventory = daily_inventory or {}
    # Prefer the already-audited Daily Acquisition queue counts when supplied.
    # They reflect the executable Agent queue instead of every historically
    # active candidate in the database.
    # A declared zero is meaningful: full held stock is not research-ready.
    if "discovery_backlog" in daily_inventory:
        discovery_backlog = int(daily_inventory["discovery_backlog"])
    if "research_backlog" in daily_inventory:
        research_ready = int(daily_inventory["research_backlog"])
    return {
        "discovery_backlog": discovery_backlog,
        "research_ready": research_ready,
        "buyer_evidence": buyer_evidence,
        "development_ready": development_ready,
        "promotable_backlog": int(daily_inventory.get("promotable_backlog") or 0),
    }


def _quality_deficits(policy: dict, metrics: dict) -> dict[str, int]:
    return {
        key: max(0, int(policy[target_key]) - int(metrics.get(key) or 0))
        for key, target_key in QUALITY_TARGET_MAP.items()
    }


def _buffer_status(policy: dict, values: dict) -> dict[str, dict]:
    out = {}
    for key, (floor_key, target_key) in BUFFER_MAP.items():
        current = int(values.get(key) or 0)
        floor = int(policy[floor_key])
        target = int(policy[target_key])
        out[key] = {
            "current": current,
            "floor": floor,
            "target": target,
            "below_floor": current < floor,
            "target_gap": max(0, target - current),
        }
    return out


def _checkpoint(policy: dict, current: datetime.datetime) -> dict[str, Any]:
    now_hm = current.strftime("%H:%M")
    reached = [x for x in policy["checkpoints"] if x["time"] <= now_hm]
    pending = [x for x in policy["checkpoints"] if x["time"] > now_hm]
    active = reached[-1] if reached else {"time": None, "ratio": 0.0}
    return {
        "current_time": current.strftime("%Y-%m-%d %H:%M:%S%z"),
        "reached": active,
        "next": pending[0] if pending else None,
        "final_checkpoint_reached": bool(
            reached and reached[-1]["ratio"] >= 1.0
        ),
    }


def _target_rows(daily_policy: dict, supply_policy: dict) -> dict[str, int]:
    return {
        "discovered": int(daily_policy.get("daily_discovered_target") or 0),
        "researched": int(daily_policy.get("daily_researched_target") or 0),
        "buyer_icp": int(supply_policy["daily_buyer_icp_target"]),
        "application_ready": int(supply_policy["daily_application_ready_target"]),
        "development_ready": int(supply_policy["daily_development_ready_target"]),
    }


def _actual_rows(daily_metrics: dict, quality: dict) -> dict[str, int]:
    return {
        "discovered": int(daily_metrics.get("discovered") or 0),
        "researched": int(daily_metrics.get("researched") or 0),
        "buyer_icp": int(quality.get("buyer_icp") or 0),
        "application_ready": int(quality.get("application_ready") or 0),
        "development_ready": int(quality.get("development_ready") or 0),
    }


def _forecast(
    *,
    targets: dict[str, int],
    actuals: dict[str, int],
    checkpoint: dict[str, Any],
    current: datetime.datetime,
) -> dict[str, Any]:
    expected_ratio = float((checkpoint.get("reached") or {}).get("ratio") or 0.0)
    operating_start = current.replace(hour=8, minute=0, second=0, microsecond=0)
    operating_end = current.replace(hour=20, minute=0, second=0, microsecond=0)
    total_seconds = max(1.0, (operating_end - operating_start).total_seconds())
    elapsed_seconds = min(
        total_seconds,
        max(0.0, (current - operating_start).total_seconds()),
    )
    operating_ratio = elapsed_seconds / total_seconds
    rows = {}
    lagging = []
    projected_miss = []
    for key, target in targets.items():
        actual = int(actuals.get(key) or 0)
        expected = int(math.ceil(target * expected_ratio)) if target else 0
        progress_ratio = 1.0 if target <= 0 else min(1.0, actual / target)
        projected = actual
        if target > 0 and operating_ratio >= 0.10:
            projected = int(round(actual / operating_ratio))
        meets_checkpoint = actual >= expected
        if expected_ratio > 0 and not meets_checkpoint:
            lagging.append(key)
        projected_meets = target <= 0 or projected >= target
        if operating_ratio >= 0.10 and not projected_meets:
            projected_miss.append(key)
        rows[key] = {
            "actual": actual,
            "target": target,
            "expected_now": expected,
            "progress_ratio": round(progress_ratio, 4),
            "meets_checkpoint": meets_checkpoint,
            "projected_eod": projected,
            "projected_meets_target": projected_meets,
        }
    return {
        "expected_ratio": expected_ratio,
        "operating_progress_ratio": round(operating_ratio, 4),
        "metrics": rows,
        "lagging": lagging,
        "projected_miss": projected_miss,
    }


def _source_paths(conn) -> dict[str, Any]:
    enabled = [
        dict(r) for r in conn.execute(
            """SELECT id,source_name,source_type,country,crawl_health
               FROM discovery_source_registry
               WHERE is_enabled=1 ORDER BY id"""
        )
    ]
    blocked_health = {"blocked", "error", "degraded"}
    healthy = [
        r for r in enabled
        if str(r.get("crawl_health") or "").strip().lower() not in blocked_health
    ]
    active_run = conn.execute(
        """SELECT id,status,started_at,created_by
           FROM discovery_runs
           WHERE status IN ('pending','running')
           ORDER BY started_at,id LIMIT 1"""
    ).fetchone()
    return {
        "enabled_source_count": len(enabled),
        "healthy_source_count": len(healthy),
        "sources": enabled,
        "web_search_fallback_available": True,
        "acquisition_path_available": bool(healthy) or True,
        "active_discovery_run": dict(active_run) if active_run else None,
    }


def _primary_deficit(
    *,
    quality_deficits: dict[str, int],
    action_deficits: dict[str, int],
    buffers: dict[str, dict],
    forecast: dict[str, Any],
) -> str | None:
    for key in ("development_ready", "buyer_icp", "application_ready"):
        if quality_deficits.get(key, 0) > 0 and key in forecast.get("lagging", []):
            return key
    for key in ("research_ready", "buyer_evidence", "development_ready", "discovery_backlog"):
        if (buffers.get(key) or {}).get("below_floor"):
            return f"{key}_buffer"
    for key in ("researched", "discovered"):
        if action_deficits.get(key, 0) > 0 and key in forecast.get("lagging", []):
            return key
    return None


def snapshot(
    conn,
    *,
    runtime: dict[str, Any] | None = None,
    as_of: datetime.datetime | None = None,
    daily_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    policy = get_policy(conn)
    current = _current_local(as_of, policy["timezone"])
    if daily_snapshot is None:
        daily_snapshot = DAS.preview(conn, runtime=runtime, as_of=current)

    day = str(daily_snapshot["business_date"])
    quality = quality_metrics(conn, day=day)
    supply_inventory = inventory(
        conn, daily_inventory=daily_snapshot.get("inventory") or {}
    )
    quality_deficits = _quality_deficits(policy, quality)
    buffer_status = _buffer_status(policy, supply_inventory)
    checkpoint = _checkpoint(policy, current)
    targets = _target_rows(daily_snapshot.get("policy") or {}, policy)
    actuals = _actual_rows(daily_snapshot.get("metrics") or {}, quality)
    forecast = _forecast(
        targets=targets,
        actuals=actuals,
        checkpoint=checkpoint,
        current=current,
    )
    # Daily "new discovered" is an action target, but the existing controller
    # intentionally stops Discovery when the candidate buffer is already full.
    # Supply SLO must not call that a shortage. Existing inventory can satisfy
    # the raw-supply need while Research/Evidence consumes the backlog.
    discovery_buffer = buffer_status.get("discovery_backlog") or {}
    if int(discovery_buffer.get("current") or 0) >= int(discovery_buffer.get("target") or 0):
        row = (forecast.get("metrics") or {}).get("discovered") or {}
        row["satisfied_by_inventory"] = True
        row["inventory_current"] = int(discovery_buffer.get("current") or 0)
        row["inventory_target"] = int(discovery_buffer.get("target") or 0)
        forecast["lagging"] = [x for x in forecast.get("lagging") or [] if x != "discovered"]
        forecast["projected_miss"] = [x for x in forecast.get("projected_miss") or [] if x != "discovered"]
    paths = _source_paths(conn)
    health = daily_snapshot.get("system_health") or {"healthy": True, "reasons": []}

    any_buffer_below_floor = any(
        bool(row.get("below_floor")) for row in buffer_status.values()
    )
    daily_metrics = daily_snapshot.get("metrics") or {}
    daily_policy = daily_snapshot.get("policy") or {}
    daily_discovered_target = int(daily_policy.get("daily_discovered_target") or 0)
    daily_research_hard_cap = int(daily_policy.get("daily_research_hard_cap") or 0)
    commercial_conversion = {
        "qualified": int(daily_metrics.get("qualified") or 0),
        "promoted": int(daily_metrics.get("promoted") or 0),
        "first_touch_drafts": int(daily_metrics.get("first_touch_drafts") or 0),
    }
    quality_conversion_stalled = bool(
        daily_discovered_target > 0
        and int(daily_metrics.get("discovered") or 0) >= daily_discovered_target
        and daily_research_hard_cap > 0
        and (int(daily_metrics["research_budget_remaining"])<=0 if "research_budget_remaining" in daily_metrics else int(daily_metrics.get("researched") or 0) >= daily_research_hard_cap)
        and not any(commercial_conversion.values())
    )
    action_deficits = daily_snapshot.get("deficits") or {}
    final_target_miss = bool(
        checkpoint["final_checkpoint_reached"]
        and (
            any(value > 0 for value in quality_deficits.values())
            or any(
                int(action_deficits.get(key) or 0) > 0
                for key in ("discovered", "researched", "qualified", "promoted", "first_touch_drafts")
            )
        )
    )
    if not policy["enabled"]:
        state = "PAUSED"
        state_reason = "supply_slo_disabled"
    elif not health.get("healthy", True):
        state = "DEGRADED"
        state_reason = "system_unhealthy"
    elif not paths["acquisition_path_available"]:
        state = "DEGRADED"
        state_reason = "no_acquisition_path"
    elif quality_conversion_stalled:
        state = "DEFICIT"
        state_reason = "quality_conversion_stalled"
    elif any_buffer_below_floor or final_target_miss:
        state = "DEFICIT"
        state_reason = "buffer_below_floor" if any_buffer_below_floor else "final_target_miss"
    elif forecast["lagging"] or forecast["projected_miss"]:
        state = "AT_RISK"
        state_reason = "pacing_below_target"
    else:
        state = "HEALTHY"
        state_reason = "supply_on_track"

    primary_deficit = _primary_deficit(
        quality_deficits=quality_deficits,
        action_deficits=daily_snapshot.get("deficits") or {},
        buffers=buffer_status,
        forecast=forecast,
    )
    return {
        "version": VERSION,
        "phase": "SLO-01",
        "business_date": day,
        "timezone": policy["timezone"],
        "read_only": True,
        "policy": policy,
        "state": state,
        "state_reason": state_reason,
        "quality_conversion": {
            "stalled": quality_conversion_stalled,
            "reason": "research_cap_reached_zero_commercial_conversion" if quality_conversion_stalled else None,
            "daily_discovered": int(daily_metrics.get("discovered") or 0),
            "daily_discovered_target": daily_discovered_target,
            "daily_researched": int(daily_metrics.get("researched") or 0),
            "daily_research_hard_cap": daily_research_hard_cap,
            "commercial_conversion": commercial_conversion,
        },
        "primary_deficit": primary_deficit,
        "metrics": {
            "daily_acquisition": daily_snapshot.get("metrics") or {},
            "quality_supply": quality,
        },
        "targets": {
            "daily_acquisition": {
                key: int((daily_snapshot.get("policy") or {}).get(value) or 0)
                for key, value in DAS.TARGET_KEYS.items()
            },
            "quality_supply": {
                key: int(policy[target_key])
                for key, target_key in QUALITY_TARGET_MAP.items()
            },
        },
        "deficits": {
            "daily_acquisition": daily_snapshot.get("deficits") or {},
            "quality_supply": quality_deficits,
        },
        "inventory": supply_inventory,
        "buffer_status": buffer_status,
        "checkpoint": checkpoint,
        "forecast": forecast,
        "source_paths": paths,
        "system_health": health,
        "diagnostics": {
            "recovery_planner_enabled": False,
            "recovery_planner_phase": "SLO-03",
            "state_history_available": False,
            "state_history_phase": "SLO-06",
            "measurement_semantics": {
                "buyer_icp": "SLO-09 transition ledger after its first real entered transition; conservative candidate-created fallback while the ledger is absent or baseline-only",
                "application_ready": "HQ-03 strong application_signal created within the business day",
                "purchase_verified": "HQ-03 P2/P3 confirmed buyer/importer purchase_signal created within the business day",
                "development_ready": "currently Development Ready candidate with candidate/evidence activity within the business day",
            },
        },
        "safety": {
            "mutates_business_data": False,
            "starts_discovery": False,
            "runs_research": False,
            "runs_trade_enrichment": False,
            "promotes_candidates": False,
            "creates_customer": False,
            "creates_task": False,
            "creates_outbox": False,
            "auto_approve": False,
            "auto_schedule": False,
            "auto_send": False,
            "changes_quality_gates": False,
            "changes_source_registry": False,
        },
    }
