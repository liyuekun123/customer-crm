"""Cooperative P3 throttling: bounded optional work and persisted discovery yield.

Only completed, autonomous discovery runs count toward cooling-off. Neither
policy changes applicant/contact eligibility, approval, or sending.
"""
from __future__ import annotations

import datetime as dt
import os
import sqlite3
import threading
import time
from typing import Any, Callable
from zoneinfo import ZoneInfo


VERSION = "p3-work-budget-v1"
_rotation_lock = threading.Lock()
_rotation_offset = 0


def _enabled(name: str, default: str = "1") -> bool:
    return str(os.environ.get(name, default)).strip().lower() not in {
        "0", "false", "no", "off",
    }


def _beijing_now() -> dt.datetime:
    return dt.datetime.now(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)


def _number_env(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, str(default)))
        return value if value == value and value not in {float("inf"), float("-inf")} else default
    except (ValueError, TypeError, OverflowError):
        return default


def discovery_backoff(conn, *, now: dt.datetime | None = None) -> dict[str, Any]:
    """Read-only cooldown after successive zero-yield autonomous discoveries."""
    if not _enabled("CRM_P3_DISCOVERY_BACKOFF_ENABLED"):
        return {"enabled": False, "active": False, "reason": "feature_disabled"}
    current = now or _beijing_now()
    since = (current - dt.timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")
    try:
        rows = conn.execute(
            """SELECT id,completed_at,new_candidates,qualified_candidates
               FROM discovery_runs
               WHERE created_by='daily_acquisition' AND status='completed'
                 AND completed_at>=? AND completed_at<=?
               ORDER BY completed_at DESC,id DESC LIMIT 24""",
            (since, current.strftime("%Y-%m-%d %H:%M:%S")),
        ).fetchall()
    except sqlite3.OperationalError:
        return {
            "enabled": True, "active": False, "degraded": True,
            "reason": "discovery_history_read_unavailable",
        }
    streak = 0
    for row in rows:
        if int(row["new_candidates"] or 0) > 0 or int(row["qualified_candidates"] or 0) > 0:
            break
        streak += 1
    result: dict[str, Any] = {
        "enabled": True, "active": False,
        "reason": "productive_or_insufficient_zero_yield",
        "consecutive_zero_yield": streak,
        "checked_completed_runs": len(rows),
        "source": "autonomous_discovery_completed_only",
    }
    if streak < 3:
        return result
    minutes = 30 if streak < 6 else 60 if streak < 9 else 120
    try:
        last = dt.datetime.fromisoformat(str(rows[0]["completed_at"]))
    except (TypeError, ValueError):
        result["reason"] = "invalid_completion_timestamp"
        return result
    until = last + dt.timedelta(minutes=minutes)
    result.update({
        "active": current < until,
        "reason": ("zero_yield_cooldown" if current < until else "cooldown_elapsed"),
        "cooldown_minutes": minutes,
        "last_run_id": str(rows[0]["id"]),
        "next_discovery_after": until.strftime("%Y-%m-%d %H:%M:%S"),
        "remaining_seconds": max(0, int((until - current).total_seconds())),
    })
    return result


def same_scope_backoff(
    conn, *, country: str, product_codes: list[str],
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Avoid immediate reuse of a country/product pair that yielded nothing."""
    import json

    if not _enabled("CRM_P3_DISCOVERY_BACKOFF_ENABLED"):
        return {"enabled": False, "active": False, "reason": "feature_disabled"}
    current = now or _beijing_now()
    minutes = 30
    cutoff = (current - dt.timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")
    import database_access as DB_ACCESS
    try:
        row = conn.execute(
            DB_ACCESS.sql_for(
                conn,
                sqlite="""SELECT id,completed_at,new_candidates,qualified_candidates
                   FROM discovery_runs
                   WHERE created_by='daily_acquisition' AND status='completed'
                     AND EXISTS (SELECT 1 FROM json_each(CASE WHEN json_valid(country_scope) AND json_type(country_scope)='array' THEN country_scope ELSE '[]' END) WHERE lower(trim(value))=lower(trim(?)))
                     AND (SELECT count(DISTINCT upper(trim(value))) FROM json_each(CASE WHEN json_valid(product_scope) AND json_type(product_scope)='array' THEN product_scope ELSE '[]' END))=
                         (SELECT count(DISTINCT upper(trim(value))) FROM json_each(CASE WHEN json_valid(?) AND json_type(?)='array' THEN ? ELSE '[]' END))
                     AND NOT EXISTS (SELECT upper(trim(value)) FROM json_each(CASE WHEN json_valid(product_scope) AND json_type(product_scope)='array' THEN product_scope ELSE '[]' END)
                         EXCEPT SELECT upper(trim(value)) FROM json_each(CASE WHEN json_valid(?) AND json_type(?)='array' THEN ? ELSE '[]' END))
                     AND completed_at>=? AND completed_at<=?
                   ORDER BY completed_at DESC,id DESC LIMIT 1""",
                pg="""SELECT id,completed_at,new_candidates,qualified_candidates
                   FROM discovery_runs
                   WHERE created_by='daily_acquisition' AND status='completed'
                     AND EXISTS (SELECT 1 FROM jsonb_array_elements_text(
                         CASE WHEN pg_input_is_valid(country_scope,'jsonb') AND jsonb_typeof(country_scope::jsonb)='array'
                              THEN country_scope::jsonb ELSE '[]'::jsonb END) AS v WHERE lower(trim(v))=lower(trim(?)))
                     AND (SELECT count(DISTINCT upper(trim(v))) FROM jsonb_array_elements_text(
                         CASE WHEN pg_input_is_valid(product_scope,'jsonb') AND jsonb_typeof(product_scope::jsonb)='array'
                              THEN product_scope::jsonb ELSE '[]'::jsonb END) AS v)=
                         (SELECT count(DISTINCT upper(trim(v))) FROM jsonb_array_elements_text(
                         CASE WHEN pg_input_is_valid(?,'jsonb') AND jsonb_typeof(?::jsonb)='array'
                              THEN ?::jsonb ELSE '[]'::jsonb END) AS v)
                     AND NOT EXISTS (SELECT upper(trim(v)) FROM jsonb_array_elements_text(
                         CASE WHEN pg_input_is_valid(product_scope,'jsonb') AND jsonb_typeof(product_scope::jsonb)='array'
                              THEN product_scope::jsonb ELSE '[]'::jsonb END) AS v
                         EXCEPT SELECT upper(trim(v)) FROM jsonb_array_elements_text(
                         CASE WHEN pg_input_is_valid(?,'jsonb') AND jsonb_typeof(?::jsonb)='array'
                              THEN ?::jsonb ELSE '[]'::jsonb END) AS v)
                     AND completed_at>=? AND completed_at<=?
                   ORDER BY completed_at DESC,id DESC LIMIT 1""",
            ),
            (
                country,
                json.dumps(product_codes, ensure_ascii=False),
                json.dumps(product_codes, ensure_ascii=False),
                json.dumps(product_codes, ensure_ascii=False),
                json.dumps(product_codes, ensure_ascii=False),
                json.dumps(product_codes, ensure_ascii=False),
                json.dumps(product_codes, ensure_ascii=False),
                cutoff, current.strftime("%Y-%m-%d %H:%M:%S"),
            ),
        ).fetchone()
    except (sqlite3.OperationalError, DB_ACCESS.DBError):
        return {
            "enabled": True, "active": False, "degraded": True,
            "reason": "scope_history_read_unavailable",
        }
    if row is None:
        return {"enabled": True, "active": False, "reason": "new_or_stale_scope"}
    productive = (
        int(row["new_candidates"] or 0) > 0
        or int(row["qualified_candidates"] or 0) > 0
    )
    try:
        until = dt.datetime.fromisoformat(str(row["completed_at"])) + dt.timedelta(
            minutes=minutes
        )
    except (TypeError, ValueError):
        return {
            "enabled": True, "active": False,
            "reason": "invalid_scope_completion_timestamp",
        }
    active = not productive and current < until
    return {
        "enabled": True, "active": active,
        "reason": "repeated_zero_yield_scope" if active else "scope_reeligible",
        "last_run_id": str(row["id"]),
        "country": country,
        "product_codes": list(product_codes),
        "next_discovery_after": until.strftime("%Y-%m-%d %H:%M:%S"),
        "remaining_seconds": max(0, int((until - current).total_seconds()))
        if active else 0,
    }


class OptionalWorkBudget:
    """Rotate P3 modules, checking deadline between synchronous operations.

    Calls in flight are *not* cancelled: this cannot be a hard wall-clock
    timeout without moving each downstream provider operation to a safe
    resumable protocol. Record overrun instead of silently claiming an SLA.
    """

    def __init__(
        self, modules: tuple[str, ...], *,
        seconds: float | None = None, per_cycle: int | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.enabled = _enabled("CRM_P3_SOFT_BUDGET_ENABLED")
        self.modules = modules
        self.clock = clock
        self.started = None
        self.created = clock()
        self.spent=0.0
        configured_seconds = _number_env("CRM_P3_SOFT_BUDGET_SECONDS", 15.0)
        self.seconds = max(5.0, min(120.0, float(
            seconds if seconds is not None else configured_seconds
        )))
        configured_count = int(_number_env("CRM_P3_OPTIONAL_MODULES_PER_CYCLE", 3.0))
        self.per_cycle = max(1, min(
            len(modules), per_cycle if per_cycle is not None else configured_count
        ))
        global _rotation_offset
        with _rotation_lock:
            offset = _rotation_offset
            if self.enabled and modules:
                _rotation_offset = (offset + 1) % len(modules)
        self.leader = modules[offset % len(modules)] if self.enabled and modules else None
        self.selected = {
            modules[(offset + i) % len(modules)]
            for i in range(self.per_cycle)
        } if self.enabled and modules else set(modules)
        self.executed: list[dict[str, Any]] = []
        self.deferred: list[dict[str, str]] = []

    def run(self, name: str, action: Callable[[], Any]) -> Any:
        if self.enabled and name not in self.selected:
            self.deferred.append({"module": name, "reason": "fair_rotation"})
            return {"ok": True, "deferred": True, "reason": "p3_fair_rotation"}
        # Fixed call order must not starve the tail of a rotating selection.
        if self.enabled and self.started is None and self.leader and name != self.leader:
            self.deferred.append({"module":name,"reason":"rotation_leader_first"})
            return {"ok":True,"deferred":True,"reason":"p3_rotation_leader_first"}
        if self.started is None:self.started=self.clock()
        if self.enabled and self.spent >= self.seconds:
            self.deferred.append({"module": name, "reason": "soft_time_budget"})
            return {"ok": True, "deferred": True, "reason": "p3_soft_time_budget"}
        started = self.clock()
        try:
            return action()
        finally:
            duration=max(0.0,self.clock()-started)
            self.spent+=duration
            self.executed.append({
                "module": name,
                "duration_ms": int(duration * 1000),
            })

    def summary(self) -> dict[str, Any]:
        elapsed = self.spent
        return {
            "version": VERSION,
            "enabled": self.enabled,
            "soft_budget_seconds": self.seconds,
            "elapsed_seconds": round(elapsed, 3),
            "overrun_seconds": round(max(0, elapsed - self.seconds), 3)
            if self.enabled else 0,
            "selected": sorted(self.selected),
            "rotation_leader":self.leader,
            "optional_budget_started":self.started is not None,
            "pre_optional_seconds":round((self.started if self.started is not None else self.clock())-self.created,3),
            "executed": list(self.executed),
            "deferred": list(self.deferred),
            "hard_timeout": False,
            "no_cancel_inflight": True,
        }
