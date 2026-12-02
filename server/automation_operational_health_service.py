"""Read-only operational health for long-running CRM automation acceptance."""
from __future__ import annotations

import datetime
import os
from typing import Any

from db import get_conn
import approval_budget_service as ABS
import approved_unscheduled_watchdog as APPROVED_UNSCHEDULED
import scheduled_overdue_watchdog as SCHEDULED_OVERDUE
import dispatch_stuck_watchdog as DISPATCH_STUCK
import audit_contract_service as AUDIT
import idempotency_contract_service as IDEMPOTENCY
import task_work_service as TWS


VERSION = "automation-operational-health-v1"
_AUTO_APPROVERS = (
    "system",
    "agent",
    "task_worker",
    "lifecycle_worker",
    "gate_recovery",
    "orchestrator_background",
)


def _parse_dt(value: str | None) -> datetime.datetime | None:
    if not value:
        return None
    try:
        return datetime.datetime.fromisoformat(str(value)[:19])
    except (TypeError, ValueError):
        return None


def _fmt(value: datetime.datetime | None) -> str | None:
    return value.strftime("%Y-%m-%d %H:%M:%S") if value else None


def _rows(conn, sql: str, args: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(sql, args)]


def _approval_binding_invalid(alias: str) -> str:
    return f"""(
        lower(trim(COALESCE({alias}.approval_status,''))) <> 'approved'
        OR trim(COALESCE({alias}.approved_at,'')) = ''
        OR trim(COALESCE({alias}.approved_by,'')) = ''
        OR trim(COALESCE({alias}.content_hash,'')) = ''
        OR trim(COALESCE({alias}.approved_content_hash,'')) = ''
        OR {alias}.approved_content_hash <> {alias}.content_hash
    )"""


def _automatic_approval_rows(conn, table: str, cutoff: str) -> list[dict[str, Any]]:
    placeholders = ",".join("?" for _ in _AUTO_APPROVERS)
    return _rows(
        conn,
        f"""SELECT id,customer_id,task_id,approved_at,approved_by,status,approval_status
            FROM {table}
            WHERE approved_at>=?
              AND lower(trim(COALESCE(approved_by,''))) IN ({placeholders})
            ORDER BY approved_at DESC,id DESC
            LIMIT 20""",
        (cutoff, *_AUTO_APPROVERS),
    )


def _runtime_state(runtime: dict[str, Any] | None) -> dict[str, Any]:
    runtime = runtime or {}
    legacy = runtime.get("legacy_workers") or {}
    return {
        "provided": bool(runtime),
        "provider_quota": runtime.get("provider_quota") or {},
        "background_enabled": runtime.get("background_enabled"),
        "background_running": runtime.get("background_running"),
        "automation_enabled": (runtime.get("runtime_control") or {}).get("automation_enabled"),
        "interval_seconds": int(
            runtime.get("interval_seconds")
            or os.environ.get("CRM_ORCHESTRATOR_INTERVAL_SECONDS", "600")
        ),
        "legacy_conflict_free": legacy.get("conflict_free"),
    }


def snapshot(
    *,
    hours: int = 24,
    conn=None,
    now: datetime.datetime | None = None,
    runtime: dict[str, Any] | None = None,
) -> dict[str, Any]:
    own = conn is None
    conn = conn or get_conn()
    try:
        requested_hours = max(1, min(int(hours or 24), 168))
        now_dt = now or datetime.datetime.now()
        cutoff_dt = now_dt - datetime.timedelta(hours=requested_hours)
        cutoff = _fmt(cutoff_dt)
        runtime_state = _runtime_state(runtime)
        continuity_threshold = max(
            1800,
            int(runtime_state["interval_seconds"]) * 3,
        )

        background_runs = _rows(
            conn,
            """SELECT id,status,started_at,finished_at,completed_steps,
                      stopped_after,error,requested_by
               FROM worker_orchestrator_runs
               WHERE requested_by='orchestrator_background'
               ORDER BY started_at,id""",
        )
        requested_window_runs = [
            r for r in background_runs
            if (_parse_dt(r.get("started_at")) or datetime.datetime.min) >= cutoff_dt
        ]
        last_failure = next(
            (r for r in reversed(background_runs)
             if r.get("status") not in ("completed", "running")),
            None,
        )

        stable_since: datetime.datetime | None = None
        previous_completed_at: datetime.datetime | None = None
        stable_run_count = 0
        continuity_breaks = 0
        for run in background_runs:
            # A normal in-flight cycle is not a failed completed cycle.
            # Keep the last verified completed streak while it is running.
            if run.get("status") == "running":
                continue
            started = _parse_dt(run.get("started_at"))
            if not started:
                stable_since = None
                previous_completed_at = None
                stable_run_count = 0
                continuity_breaks += 1
                continue
            if run.get("status") != "completed":
                stable_since = None
                previous_completed_at = None
                stable_run_count = 0
                continuity_breaks += 1
                continue
            if (
                previous_completed_at is not None
                and (started - previous_completed_at).total_seconds() > continuity_threshold
            ):
                stable_since = started
                stable_run_count = 1
                continuity_breaks += 1
            else:
                if stable_since is None:
                    stable_since = started
                    stable_run_count = 1
                else:
                    stable_run_count += 1
            previous_completed_at = started

        latest_run = background_runs[-1] if background_runs else None
        latest_at = _parse_dt(
            (latest_run or {}).get("finished_at")
            or (latest_run or {}).get("started_at")
        )
        latest_age_seconds = (
            max(0.0, (now_dt - latest_at).total_seconds())
            if latest_at else None
        )
        latest_fresh = bool(
            latest_at is not None
            and latest_age_seconds is not None
            and latest_age_seconds <= continuity_threshold
        )
        if latest_run and latest_run.get("status") not in ("completed", "running"):
            stable_since = None
            stable_run_count = 0

        stable_elapsed_hours = (
            max(0.0, (now_dt - stable_since).total_seconds() / 3600.0)
            if stable_since and latest_fresh else 0.0
        )
        observation_complete = stable_elapsed_hours >= requested_hours
        remaining_hours = max(0.0, requested_hours - stable_elapsed_hours)

        unsafe_email_sent = _rows(
            conn,
            f"""SELECT e.id,e.customer_id,e.task_id,e.status,e.sent_at,
                       e.approval_status,e.approved_at,e.approved_by,
                       e.content_hash,e.approved_content_hash
                FROM email_outbox e
                WHERE e.sent_at>=?
                  AND {_approval_binding_invalid("e")}
                ORDER BY e.sent_at DESC,e.id DESC
                LIMIT 20""",
            (cutoff,),
        )
        unsafe_wa_sent = _rows(
            conn,
            f"""SELECT w.id,w.customer_id,w.task_id,w.status,w.executed_at,
                       w.sent_event_id,w.approval_status,w.approved_at,w.approved_by,
                       w.content_hash,w.approved_content_hash
                FROM whatsapp_outbox w
                WHERE (w.sent_event_id IS NOT NULL OR lower(trim(COALESCE(w.status,'')))='sent')
                  AND COALESCE(w.executed_at,w.updated_at)>=?
                  AND {_approval_binding_invalid("w")}
                ORDER BY COALESCE(w.executed_at,w.updated_at) DESC,w.id DESC
                LIMIT 20""",
            (cutoff,),
        )
        unsafe_email_active = _rows(
            conn,
            f"""SELECT e.id,e.customer_id,e.task_id,e.status,e.send_at_beijing,
                       e.approval_status,e.approved_at,e.approved_by,
                       e.content_hash,e.approved_content_hash
                FROM email_outbox e
                WHERE e.status IN ('scheduled','sending')
                  AND {_approval_binding_invalid("e")}
                ORDER BY e.updated_at DESC,e.id DESC
                LIMIT 20""",
        )
        unsafe_wa_active = _rows(
            conn,
            f"""SELECT w.id,w.customer_id,w.task_id,w.status,w.send_at_beijing,
                       w.approval_status,w.approved_at,w.approved_by,
                       w.content_hash,w.approved_content_hash
                FROM whatsapp_outbox w
                WHERE w.status IN ('scheduled','sending','awaiting_confirmation')
                  AND {_approval_binding_invalid("w")}
                ORDER BY w.updated_at DESC,w.id DESC
                LIMIT 20""",
        )
        automatic_email_approvals = _automatic_approval_rows(
            conn, "email_outbox", cutoff
        )
        automatic_wa_approvals = _automatic_approval_rows(
            conn, "whatsapp_outbox", cutoff
        )

        idempotency = IDEMPOTENCY.snapshot(conn=conn)
        audit = AUDIT.snapshot(
            conn=conn, recent_limit=500, window_start=cutoff
        )
        approval_budget = ABS.snapshot(conn)
        classification_audit = TWS.classification_audit_snapshot(conn=conn, limit=20)
        approved_unscheduled = APPROVED_UNSCHEDULED.snapshot(conn=conn, now=now_dt, limit=20)
        scheduled_overdue = SCHEDULED_OVERDUE.snapshot(conn=conn, now=now_dt, limit=20)
        dispatch_stuck = DISPATCH_STUCK.snapshot(conn=conn, now=now_dt, limit=20)

        unsafe_dispatch_count = (
            len(unsafe_email_sent)
            + len(unsafe_wa_sent)
            + len(unsafe_email_active)
            + len(unsafe_wa_active)
        )
        automatic_approval_count = (
            len(automatic_email_approvals) + len(automatic_wa_approvals)
        )
        idempotency_violation_count = int(
            idempotency.get("violation_count") or 0
        )

        operator_paused = runtime_state.get("automation_enabled") is False
        blockers: list[str] = []
        if not operator_paused:
            if not background_runs:
                blockers.append("no_background_runs")
            if runtime_state["provided"]:
                if runtime_state["background_enabled"] is not True:
                    blockers.append("background_disabled")
                if runtime_state["background_running"] is not True:
                    blockers.append("background_not_running")
                if runtime_state["legacy_conflict_free"] is False:
                    blockers.append("legacy_worker_conflict")
            if latest_run and latest_run.get("status") not in ("completed", "running"):
                blockers.append("latest_run_failed")
            if background_runs and not latest_fresh:
                blockers.append("background_stale")
        if unsafe_dispatch_count:
            blockers.append("unsafe_dispatch_without_approval")
        if automatic_approval_count:
            blockers.append("automatic_approval_detected")
        if idempotency_violation_count:
            blockers.append("idempotency_violation")
        if not bool(audit.get("operational_complete")):
            blockers.append("audit_contract_gap")
        if not bool(classification_audit.get("complete")):
            blockers.append("classification_audit_gap")
        if int(scheduled_overdue.get("count") or 0) > 0:
            blockers.append("scheduled_dispatch_overdue")
        if int(dispatch_stuck.get("count") or 0) > 0:
            blockers.append("dispatch_stuck")

        acceptance_status = (
            "paused"
            if operator_paused and not blockers
            else (
                "blocked"
                if blockers
                else ("passed" if observation_complete else "observing")
            )
        )

        failed_window_runs = [
            r for r in requested_window_runs
            if r.get("status") not in ("completed", "running")
        ]
        failure_reasons = {
            "database_locked": 0,
            "restart_interrupted": 0,
            "signed_inbound_preflight": 0,
            "other": 0,
        }
        for run in failed_window_runs:
            reason = str(run.get("error") or "").lower()
            if "database is locked" in reason:
                key = "database_locked"
            elif "previous process stopped during restart" in reason:
                key = "restart_interrupted"
            elif "signed inbox worker/cursor check failed" in reason:
                key = "signed_inbound_preflight"
            else:
                key = "other"
            failure_reasons[key] += 1

        return {
            "version": VERSION,
            "read_only": True,
            "requested_hours": requested_hours,
            "now": _fmt(now_dt),
            "window_start": cutoff,
            "acceptance": {
                "status": acceptance_status,
                "passed": acceptance_status == "passed",
                "observation_complete": observation_complete,
                "stable_since": _fmt(stable_since),
                "stable_elapsed_hours": round(stable_elapsed_hours, 2),
                "remaining_hours": round(remaining_hours, 2),
                "blockers": blockers,
            },
            "orchestrator": {
                "background_run_count_total": len(background_runs),
                "runs_in_requested_window": len(requested_window_runs),
                "completed_runs_in_requested_window": sum(
                    1 for r in requested_window_runs if r.get("status") == "completed"
                ),
                "failed_runs_in_requested_window": sum(
                    1 for r in requested_window_runs
                    if r.get("status") not in ("completed", "running")
                ),
                "failed_terminal_runs_in_requested_window": len(failed_window_runs),
                "failure_reasons_in_requested_window": failure_reasons,
                "stable_streak_completed_runs": stable_run_count,
                "continuity_break_count": continuity_breaks,
                "continuity_threshold_seconds": continuity_threshold,
                "latest_run": latest_run,
                "latest_run_age_seconds": (
                    round(latest_age_seconds, 1)
                    if latest_age_seconds is not None else None
                ),
                "latest_run_fresh": latest_fresh,
                "last_failure": last_failure,
                "runtime": runtime_state,
            },
            "safety": {
                "unsafe_dispatch_count": unsafe_dispatch_count,
                "unsafe_email_sent_count": len(unsafe_email_sent),
                "unsafe_whatsapp_sent_count": len(unsafe_wa_sent),
                "unsafe_active_dispatch_count": (
                    len(unsafe_email_active) + len(unsafe_wa_active)
                ),
                "automatic_approval_count": automatic_approval_count,
                "unsafe_email_sent": unsafe_email_sent,
                "unsafe_whatsapp_sent": unsafe_wa_sent,
                "unsafe_email_active": unsafe_email_active,
                "unsafe_whatsapp_active": unsafe_wa_active,
                "automatic_email_approvals": automatic_email_approvals,
                "automatic_whatsapp_approvals": automatic_wa_approvals,
            },
            "contracts": {
                "idempotency_complete": bool(idempotency.get("complete")),
                "idempotency_violation_count": idempotency_violation_count,
                "audit_complete": bool(audit.get("complete")),
                "audit_gap_count": len(audit.get("gaps") or []),
                "audit_operational_complete": bool(
                    audit.get("operational_complete")
                ),
                "audit_recent_provider_incomplete_rows": int(
                    audit.get("provider_incomplete_recent") or 0
                ),
                "audit_historical_provider_incomplete_rows": int(
                    audit.get("provider_incomplete_historical") or 0
                ),
                "classification_audit_complete": bool(
                    classification_audit.get("complete")
                ),
                "classification_audit_counts": (
                    classification_audit.get("counts") or {}
                ),
            },
            "approval_budget": approval_budget,
            "classification_audit": classification_audit,
            "workflow_attention": {
                "approved_unscheduled": approved_unscheduled,
                "scheduled_overdue": scheduled_overdue,
                "dispatch_stuck": dispatch_stuck,
            },
        }
    finally:
        if own:
            conn.close()
