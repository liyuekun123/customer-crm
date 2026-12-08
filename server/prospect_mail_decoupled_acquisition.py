"""Fail-closed read-only prospect discovery/research decoupling during mail-hub outages.

When upstream mail gateways (4192 IMAP / 4193 Mail Hub) experience prolonged
maintenance or HTTP 503 outages, the unified Worker Orchestrator intentionally
fails closed at `inbound_sync` / `bounce_sync` so outbound drafts and replies
never run on stale inbox state.

That mail-safety stop must NOT starve strictly non-sending prospect evidence
work (web discovery + official website research). This module is invoked by
`agent_work_watchdog.check_once()` ONLY when:
1. Active company is LANJING, automation is enabled, and CRM is not draining;
2. `worker_orchestrator_runs` shows >= 2 consecutive recent failures specifically
   stopping at `inbound_sync` or `bounce_sync` (never on process restarts or
   unrelated failures);
3. Process-wide cooldown (default 600s) has elapsed since the last decoupled run.

When triggered, it invokes `daily_acquisition_controller.run_once(...,
isolated_evidence_only=True)` which hard-restricts execution to `research` or
`discovery` lanes ONLY — never promoting into CRM, never creating outbound
drafts, never touching inbox/outbox/approvals/SMTP, and strictly respecting
dual-pool daily caps and the hourly release curve.
"""
from __future__ import annotations

import datetime as dt
import os
import threading
from typing import Any, Callable

import company_runtime_scope as SCOPE
import crm_runtime_control as RUNTIME_CONTROL
import daily_acquisition_controller as DAC
import release_drain as DRAIN
from db import get_conn

VERSION = "prospect-mail-decoupled-acquisition-v1"
ENABLED_ENV = "CRM_MAIL_DECOUPLED_ACQUISITION_ENABLED"
MIN_CONSECUTIVE_MAIL_FAILURES = max(
    2, int(os.getenv("CRM_MAIL_DECOUPLED_MIN_FAILURES", "2"))
)
COOLDOWN_SECONDS = max(
    120, int(os.getenv("CRM_MAIL_DECOUPLED_COOLDOWN_SECONDS", "600"))
)
MAX_FAILURE_AGE_MINUTES = max(
    15, int(os.getenv("CRM_MAIL_DECOUPLED_MAX_AGE_MINUTES", "45"))
)
DEFAULT_LIMIT = max(1, min(5, int(os.getenv("CRM_MAIL_DECOUPLED_LIMIT", "3"))))
MAIL_OUTAGE_STEPS = frozenset(("inbound_sync", "bounce_sync"))

_guard = threading.Lock()
_last_run_at: dt.datetime | None = None
_last_state: dict[str, Any] = {
    "version": VERSION,
    "triggered_count": 0,
    "last_checked_at": None,
    "last_triggered_at": None,
    "last_action": None,
    "last_reason": "not_checked",
    "last_error": None,
}


def _parse_dt(value: Any) -> dt.datetime | None:
    if not value:
        return None
    try:
        return dt.datetime.fromisoformat(str(value)[:19])
    except Exception:
        return None


def status() -> dict[str, Any]:
    with _guard:
        return dict(_last_state)


def reset_cooldown_for_tests() -> None:
    global _last_run_at
    with _guard:
        _last_run_at = None
        _last_state.update(
            triggered_count=0,
            last_checked_at=None,
            last_triggered_at=None,
            last_action=None,
            last_reason="reset",
            last_error=None,
        )


def detect_mail_hub_outage(
    conn,
    *,
    min_consecutive: int = MIN_CONSECUTIVE_MAIL_FAILURES,
    max_age_minutes: int = MAX_FAILURE_AGE_MINUTES,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Return outage=True ONLY on consecutive recent orchestrator mail-sync failures."""
    needed = max(2, int(min_consecutive or 2))
    ref_now = now or dt.datetime.now()
    try:
        rows = [
            dict(r)
            for r in conn.execute(
                """SELECT id, status, started_at, finished_at, stopped_after, error
                     FROM worker_orchestrator_runs
                    ORDER BY started_at DESC, id DESC
                    LIMIT ?""",
                (needed,),
            ).fetchall()
        ]
    except Exception as exc:
        return {
            "outage": False,
            "reason": f"orchestrator_table_unavailable:{type(exc).__name__}",
            "consecutive_failures": 0,
            "run_ids": [],
        }

    if len(rows) < needed:
        return {
            "outage": False,
            "reason": "insufficient_orchestrator_runs",
            "consecutive_failures": 0,
            "run_ids": [r.get("id") for r in rows],
        }

    run_ids = [str(r.get("id") or "") for r in rows]
    for r in rows:
        if str(r.get("status") or "").strip().lower() != "failed":
            return {
                "outage": False,
                "reason": "orchestrator_healthy_or_running",
                "consecutive_failures": 0,
                "run_ids": run_ids,
            }
        stopped = str(r.get("stopped_after") or "").strip().lower()
        if stopped not in MAIL_OUTAGE_STEPS:
            return {
                "outage": False,
                "reason": f"non_mail_failure_step:{stopped or 'unknown'}",
                "consecutive_failures": 0,
                "run_ids": run_ids,
            }

    latest_ts = _parse_dt(rows[0].get("finished_at") or rows[0].get("started_at"))
    if latest_ts is None:
        return {
            "outage": False,
            "reason": "missing_failure_timestamp",
            "consecutive_failures": 0,
            "run_ids": run_ids,
        }
    age_seconds = (ref_now - latest_ts).total_seconds()
    if age_seconds > max_age_minutes * 60:
        return {
            "outage": False,
            "reason": f"stale_mail_failure:{int(age_seconds)}s",
            "consecutive_failures": 0,
            "run_ids": run_ids,
        }

    return {
        "outage": True,
        "reason": "consecutive_mail_hub_sync_failures",
        "consecutive_failures": len(rows),
        "stopped_steps": sorted({str(r.get("stopped_after") or "") for r in rows}),
        "latest_failure_at": rows[0].get("finished_at") or rows[0].get("started_at"),
        "age_seconds": round(max(0.0, age_seconds), 1),
        "run_ids": run_ids,
    }


def maybe_run(
    conn=None,
    *,
    now: dt.datetime | None = None,
    limit: int = DEFAULT_LIMIT,
    runner: Callable[..., dict[str, Any]] | None = None,
    force_ignore_cooldown: bool = False,
) -> dict[str, Any]:
    """Conditionally run one isolated discovery/research cycle during mail-hub outages."""
    global _last_run_at
    ref_now = now or dt.datetime.now()
    stamp = ref_now.strftime("%Y-%m-%d %H:%M:%S")

    if str(os.getenv(ENABLED_ENV, "1")).strip().lower() in {"0", "false", "no"}:
        with _guard:
            _last_state.update(last_checked_at=stamp, last_reason="disabled_by_env")
        return {"ok": True, "version": VERSION, "triggered": False, "reason": "disabled_by_env"}

    if SCOPE.active_company() != "LANJING":
        with _guard:
            _last_state.update(last_checked_at=stamp, last_reason="non_lanjing_scope")
        return {"ok": True, "version": VERSION, "triggered": False, "reason": "non_lanjing_scope"}

    if not RUNTIME_CONTROL.automation_enabled():
        with _guard:
            _last_state.update(last_checked_at=stamp, last_reason="automation_paused")
        return {"ok": True, "version": VERSION, "triggered": False, "reason": "automation_paused"}

    if DRAIN.holding("crm"):
        with _guard:
            _last_state.update(last_checked_at=stamp, last_reason="release_draining")
        return {"ok": True, "version": VERSION, "triggered": False, "reason": "release_draining"}

    own_conn = conn is None
    db_conn = get_conn() if own_conn else conn
    try:
        outage = detect_mail_hub_outage(db_conn, now=ref_now)
    finally:
        if own_conn:
            db_conn.close()

    if not outage.get("outage"):
        with _guard:
            _last_state.update(last_checked_at=stamp, last_reason=str(outage.get("reason") or "no_outage"))
        return {
            "ok": True,
            "version": VERSION,
            "triggered": False,
            "reason": outage.get("reason"),
            "outage": outage,
        }

    with _guard:
        if (
            not force_ignore_cooldown
            and _last_run_at is not None
            and (ref_now - _last_run_at).total_seconds() < COOLDOWN_SECONDS
        ):
            rem = int(COOLDOWN_SECONDS - (ref_now - _last_run_at).total_seconds())
            _last_state.update(last_checked_at=stamp, last_reason=f"cooldown_active:{rem}s")
            return {
                "ok": True,
                "version": VERSION,
                "triggered": False,
                "reason": "cooldown_active",
                "cooldown_remaining_seconds": rem,
                "outage": outage,
            }
        _last_run_at = ref_now

    exec_fn = runner or DAC.run_once
    try:
        res = exec_fn(
            limit=max(1, min(int(limit or DEFAULT_LIMIT), 5)),
            runtime={
                "source": "mail_decoupled_acquisition",
                "isolated_evidence_only": True,
                "outage_run_ids": outage.get("run_ids") or [],
            },
            isolated_evidence_only=True,
        )
    except Exception as exc:
        err = f"{type(exc).__name__}:{exc}"
        with _guard:
            _last_state.update(
                last_checked_at=stamp,
                last_triggered_at=stamp,
                last_action="error",
                last_reason="decoupled_execution_error",
                last_error=err,
            )
        return {
            "ok": False,
            "version": VERSION,
            "triggered": True,
            "error": err,
            "outage": outage,
            "outbound_created": False,
            "approved": False,
            "scheduled": False,
            "sent": False,
        }

    action = str((res or {}).get("action") or "unknown")
    with _guard:
        _last_state.update(
            triggered_count=int(_last_state.get("triggered_count") or 0) + 1,
            last_checked_at=stamp,
            last_triggered_at=stamp,
            last_action=action,
            last_reason="executed_isolated_evidence_lane",
            last_error=None,
        )
    return {
        "ok": True,
        "version": VERSION,
        "triggered": True,
        "action": action,
        "selected": int((res or {}).get("selected") or 0),
        "isolated_evidence_only": True,
        "outage": outage,
        "result": res,
        "outbound_created": False,
        "approved": False,
        "scheduled": False,
        "sent": False,
    }
