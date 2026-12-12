"""Single-cycle CRM Worker Orchestrator.

The orchestrator preserves the existing safety boundaries:
- inbound/reconciliation work runs before any worker can create a new draft;
- General Task Worker remains shadow-only;
- Prospect/Agent and Gate Recovery may prepare only approval-gated drafts;
- no step approves, schedules or sends;
- background scheduling is intentionally disabled in this phase.
"""
from __future__ import annotations

import datetime
import sqlite3
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable

from db import IdGen, get_conn, now_str
import orchestrator_log_codec as LOG_CODEC
import orchestrator_checkpoint_repository as CHECKPOINTS
import orchestrator_run_heartbeat as RUN_HEARTBEAT
from orchestrator_priority_policy import prospect_priority
import sqlite_connection_policy as SQLITE
import orchestrator_log_lifecycle as LOG_LIFECYCLE
import approval_budget_service as ABS
import approved_unscheduled_watchdog as APPROVED_UNSCHEDULED
import scheduled_overdue_watchdog as SCHEDULED_OVERDUE
import dispatch_stuck_watchdog as DISPATCH_STUCK
import alert_policy as ALERT_POLICY
import agent_work_service as AWS
import agent_work_sync as AGENT_WORK_SYNC
import attention_task_sync as ATTENTION_TASK_SYNC
import customer_lifecycle_service as CLS
import customer_cadence_service as CADENCE_SYNC
import commercial_progress_projector as COMMERCIAL_PROJECTOR
import crm_runtime_control as RUNTIME_CONTROL
import daily_acquisition_controller as DAILY_ACQ
import qg07_ai_review as QG07_AI
import qg09_independent_evidence as QG09
import qg10_source_verification as QG10
import qg12_candidate_conversion as QG12
import qg13_held_evidence as QG13
import p3_work_budget as P3_BUDGET
import category_first_touch_service as CATEGORY_FIRST_TOUCH
import prospect_official_category_enrichment as CATEGORY_SUPPLY
import prospect_held_contact_cache_recovery as HELD_CONTACT_CACHE
import prospect_held_verified_contact_reassessment as HELD_CONTACT_REASSESS
import prospect_held_evidence_gap as HELD_GAP
import prospect_cached_official_mailbox_service as CACHED_OFFICIAL_MAILBOX
import prospect_provider_evidence_recovery as PROVIDER_GAP
import daily_acquisition_service as DAILY_ACQ_STATE
import acquisition_idle_recovery as IDLE_RECOVERY
import acquisition_supply_alert_service as SUPPLY_ALERTS
import email_mcp_client as EMC
import email_bounce_sync as EMAIL_BOUNCE_SYNC
import email_reply_sync as EMAIL_REPLY_SYNC
import multi_sales_legacy_imap_cutover_m713 as SIGNED_CUTOVER
import multi_sales_signed_inbound_health_m716 as SIGNED_HEALTH
import email_result_sync as EMAIL_RESULT_SYNC
import inbound_reply_task_service as IRT
import notification_recovery_service as NOTIFICATION_RECOVERY
import notification_service as NS
import opportunity_task_service as OTS
import existing_customer_growth_service as RETAINED_GROWTH
import p1_auto_verification_service as P1_AUTO_VERIFY
import prospect_whatsapp_lookup as PWL
import referral_workflow_service as REFERRAL_WORKFLOW
import provider_usage_policy as PROVIDER_POLICY
import reply_draft_context_guard as RDG
import task_gate_failure_service as TGF
import task_gate_recovery_service as TGR
import task_gate_recovery_source_service as TGRS
import terminal_outbound_cleanup_service as TERMINAL_CLEANUP
import services as SV
import lanjing_pool_research_service as LANJING_POOL
import prospect_research_v2_worker as PROSPECT_RESEARCH_V2
import prospect_contact_verify_v2_worker as PROSPECT_CONTACT_V2
import prospect_first_touch_v2_worker as PROSPECT_DRAFT_V2
import lanjing_intake_research_service as LANJING_INTAKE_RESEARCH
import lanjing_procurement_contact_research_service as PROCUREMENT_RESEARCH
import lanjing_employee_sender_provisioning as LANJING_EMPLOYEE_MAILBOX
import lanjing_intake_trial_service as LANJING_INTAKE_TRIAL
import lanjing_existing_remediation_service as LANJING_EXISTING_REMEDIATION
import lanjing_historical_contact_sync_service as LANJING_REFERRAL_SYNC
import lanjing_legacy_card_contact_sync as LANJING_CARD_SYNC
import lanjing_parallel_named_contact_service as LANJING_PARALLEL_PERSON
import lanjing_development_activation_service as LANJING_DEVELOPMENT
import lanjing_development_followup_service as LANJING_FOLLOWUP
import lanjing_verified_research_outreach_service as LANJING_OFFICIAL_OUTREACH
import lanjing_retained_ai_fit_service as LANJING_RETAINED_AI_FIT
import lanjing_outreach_funnel_service as LANJING_FUNNEL
import lanjing_actionable_dispatcher as ACTION_DISPATCH
import company_runtime_scope as SCOPE
import task_work_service as TWS
import task_work_sync as TASK_WORK_SYNC
import state_invariant_watchdog as STATE_INVARIANTS
import scheduler_incident_watchdog as SCHEDULER_INCIDENTS
import whatsapp_history_sync as WHS
import whatsapp_result_sync as WHATSAPP_RESULT_SYNC
import whatsapp_scheduler_client as WSC

ORCHESTRATOR_VERSION = "worker-orchestrator-v2"
PRIORITY_VERSION = "orchestrator-priority-v1"
BACKGROUND_ENABLED = os.environ.get(
    "CRM_ORCHESTRATOR_ENABLED", "0"
).strip().lower() in {"1", "true", "yes"}
INTERVAL_SECONDS = max(
    60, int(os.environ.get("CRM_ORCHESTRATOR_INTERVAL_SECONDS", "180"))
)
DEFAULT_LIMIT = max(
    1, min(int(os.environ.get("CRM_ORCHESTRATOR_BATCH_LIMIT", "5")), 20)
)
GENERAL_DRAFT_LIMIT = max(
    1, min(int(os.environ.get("CRM_GENERAL_DRAFT_BATCH_LIMIT", "5")), 10)
)
STALE_RUN_SECONDS = max(1800, INTERVAL_SECONDS * 3)
RESUME_POLL_SECONDS = max(
    5.0, min(float(os.environ.get("CRM_ORCHESTRATOR_RESUME_POLL_SECONDS", "15")), 60.0)
)
RESUME_GAP_SECONDS = max(
    45.0, float(os.environ.get("CRM_ORCHESTRATOR_RESUME_GAP_SECONDS", "90"))
)
RESUME_GRACE_SECONDS = max(
    0.0, min(float(os.environ.get("CRM_ORCHESTRATOR_RESUME_GRACE_SECONDS", "20")), 120.0)
)
RESUME_RETRY_SECONDS = max(
    5.0, min(float(os.environ.get("CRM_ORCHESTRATOR_RESUME_RETRY_SECONDS", "10")), 60.0)
)

STEP_ORDER = (
    "inbound_sync",
    "bounce_sync",
    "whatsapp_inbound_sync",
    "commercial_progress_projector",
    "resolve_stale_drafts",
    "intake_research",
    "general_task_worker",
    "prospect_worker",
    "gate_recovery",
    "daily_acquisition",
    "notification_cleanup",
    "recalculate_today",
)
# When the operator pauses during an in-flight background cycle, only these
# passive evidence-sync steps are allowed to finish/start. All proactive steps
# are skipped immediately at their next checkpoint.
PAUSED_BACKGROUND_ALLOWED_STEPS = {"inbound_sync", "bounce_sync"}
_RUN_LOCK = threading.Lock()
_stop = threading.Event()
_thread: threading.Thread | None = None
_resume_lock = threading.Lock()
_resume_state: dict[str, Any] = {
    "pending": False,
    "last_detected_at": None,
    "last_gap_seconds": None,
    "readiness_attempts": 0,
    "last_readiness_at": None,
    "last_error": None,
    "last_recovered_at": None,
}


class OrchestratorStepError(RuntimeError):
    def __init__(self, step: str, message: str, result: dict | None = None):
        super().__init__(message)
        self.step = step
        self.result = result or {}


class OrchestratorBusyError(RuntimeError):
    pass


def _thread_snapshot(module, *, default_enabled: bool = True) -> dict[str, Any]:
    enabled = bool(getattr(module, "_ENABLED", default_enabled))
    thread = getattr(module, "_thread", None)
    return {
        "enabled": enabled,
        "thread_alive": bool(thread and thread.is_alive()),
    }


def _legacy_worker_snapshot() -> dict[str, Any]:
    workers = {
        "email_result_sync": _thread_snapshot(EMAIL_RESULT_SYNC),
        "email_reply_sync": _thread_snapshot(EMAIL_REPLY_SYNC),
        "email_bounce_sync": _thread_snapshot(EMAIL_BOUNCE_SYNC),
        "whatsapp_result_sync": _thread_snapshot(WHATSAPP_RESULT_SYNC),
        "notification_recovery": _thread_snapshot(NOTIFICATION_RECOVERY),
        "p1_auto_verification": _thread_snapshot(P1_AUTO_VERIFY),
        "attention_task_sync": _thread_snapshot(
            ATTENTION_TASK_SYNC, default_enabled=True
        ),
        "general_task_sync": {
            "enabled": bool(TWS.AUTO_BACKGROUND_ENABLED),
            "thread_alive": bool(
                getattr(TASK_WORK_SYNC, "_thread", None)
                and TASK_WORK_SYNC._thread.is_alive()
            ),
        },
        "prospect_agent_sync": {
            "enabled": bool(AWS.AUTO_BACKGROUND_ENABLED),
            "thread_alive": bool(
                getattr(AGENT_WORK_SYNC, "_thread", None)
                and AGENT_WORK_SYNC._thread.is_alive()
            ),
        },
    }
    configured = [
        name for name, item in workers.items()
        if item.get("enabled")
    ]
    running = [
        name for name, item in workers.items()
        if item.get("thread_alive")
    ]
    # Result polling only reads authoritative durable jobs and applies
    # idempotent terminal state; the shared batch lock prevents overlap with
    # the orchestrator's full inbox reconciliation. It is not a competing
    # prospect/task execution worker.
    allowed_transport = ["email_result_sync"] if BACKGROUND_ENABLED else []
    conflicting = [name for name in running if name not in allowed_transport]
    return {
        "workers": workers,
        "configured_enabled": configured,
        "running_workers": running,
        "active_or_enabled": sorted(set(configured + running)),
        "startup_cutover_suppresses_legacy": BACKGROUND_ENABLED,
        "transport_result_polling": workers["email_result_sync"],
        "must_stop_before_orchestrator_background": conflicting,
        "conflict_free": not bool(conflicting),
    }


def _parse_dt(value: str | None) -> datetime.datetime | None:
    if not value:
        return None
    try:
        return datetime.datetime.fromisoformat(str(value)[:19])
    except (TypeError, ValueError):
        return None


def _resume_snapshot() -> dict[str, Any]:
    with _resume_lock:
        state = dict(_resume_state)
    return {
        "enabled": True,
        "poll_seconds": RESUME_POLL_SECONDS,
        "gap_seconds": RESUME_GAP_SECONDS,
        "grace_seconds": RESUME_GRACE_SECONDS,
        "retry_seconds": RESUME_RETRY_SECONDS,
        **state,
    }


def _resume_update(**fields: Any) -> None:
    with _resume_lock:
        _resume_state.update(fields)


def _resume_gap_detected(expected_wait: float, actual_elapsed: float) -> bool:
    return actual_elapsed >= max(0.0, expected_wait) + RESUME_GAP_SECONDS


def _resume_readiness_once() -> dict[str, Any]:
    """Prove live IMAP readiness before the first post-resume cycle."""
    checked_at = now_str()
    try:
        result = EMC.imap_readiness(folder="INBOX")
    except EMC.EmailMCPError as exc:
        result = {
            "ok": False,
            "status": "imap_not_ready",
            "error": str(exc),
        }
    with _resume_lock:
        attempts = int(_resume_state.get("readiness_attempts") or 0) + 1
        _resume_state.update({
            "readiness_attempts": attempts,
            "last_readiness_at": checked_at,
            "last_error": None if result.get("ok") else str(
                result.get("error") or result.get("status") or "imap_not_ready"
            ),
        })
    return result


def recover_orphaned_runs_on_startup() -> list[str]:
    """Close runs left 'running' by a previous application process.

    This is called only before this process starts its Orchestrator thread.
    A prior Uvicorn child cannot continue once startup reaches this point, so
    these rows are process-orphans rather than concurrent work.
    """
    conn = get_conn()
    try:
        rows = [
            dict(r) for r in conn.execute(
                """SELECT * FROM worker_orchestrator_runs
                   WHERE status='running'
                   ORDER BY started_at,id"""
            )
        ]
        if not rows:
            return []
        now = now_str()
        recovered = []
        for run in rows:
            conn.execute(
                """UPDATE worker_orchestrator_steps
                   SET status='failed',
                       finished_at=COALESCE(finished_at,?),
                       error=COALESCE(
                         error,
                         'orchestrator previous process stopped during restart'
                       ),
                       updated_at=?
                   WHERE run_id=? AND status='running'""",
                (now, now, run["id"]),
            )
            conn.execute(
                """UPDATE worker_orchestrator_runs
                   SET status='failed',finished_at=?,
                       stopped_after='process_restart_recovery',
                       error='orchestrator previous process stopped during restart',
                       updated_at=?
                   WHERE id=? AND status='running'""",
                (now, now, run["id"]),
            )
            recovered.append(str(run["id"]))
        conn.commit()
        return recovered
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _recover_stale_running_run(conn) -> str | None:
    row = conn.execute(
        """SELECT * FROM worker_orchestrator_runs
           WHERE status='running'
           ORDER BY started_at,id LIMIT 1"""
    ).fetchone()
    if not row:
        return None
    run = dict(row)
    heartbeat = _parse_dt(run.get("updated_at") or run.get("started_at"))
    age = (
        (datetime.datetime.now() - heartbeat).total_seconds()
        if heartbeat else 0
    )
    if age < STALE_RUN_SECONDS:
        raise OrchestratorBusyError(
            f"orchestrator DB run already active: {run['id']}"
        )
    now = now_str()
    conn.execute(
        """UPDATE worker_orchestrator_steps
           SET status='failed',finished_at=COALESCE(finished_at,?),
               error=COALESCE(error,'stale orchestrator process recovered'),
               updated_at=?
           WHERE run_id=? AND status='running'""",
        (now, now, run["id"]),
    )
    conn.execute(
        """UPDATE worker_orchestrator_runs
           SET status='failed',finished_at=?,stopped_after='stale_process_recovery',
               error='stale orchestrator process recovered',updated_at=?
           WHERE id=? AND status='running'""",
        (now, now, run["id"]),
    )
    conn.commit()
    return str(run["id"])


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str, sort_keys=True)


def _require_ok(step: str, result: dict, message: str | None = None) -> dict:
    if result.get("ok") is False:
        raise OrchestratorStepError(
            step,
            message or str(result.get("error") or f"{step} failed"),
            result,
        )
    return result


def _last_run(conn) -> dict | None:
    row = conn.execute(
        """SELECT * FROM worker_orchestrator_runs
           ORDER BY started_at DESC,id DESC LIMIT 1"""
    ).fetchone()
    if not row:
        return None
    out = dict(row)
    try:
        out["result"] = LOG_CODEC.decode(conn, out["id"], out.get("result_json"))
        out["result_json"] = _json(out["result"])
    except (ValueError, TypeError, KeyError, IndexError):
        out["result"] = {}
        out["result_integrity_error"] = True
    out["display_status"]=out["result"].get("outcome") or out["status"]
    return out


def status() -> dict[str, Any]:
    last = None
    approval_budget = None
    schema_ready = True
    try:
        conn = get_conn()
        try:
            last = _last_run(conn)
            approval_budget = ABS.snapshot(conn)
        finally:
            conn.close()
    except Exception:
        schema_ready = False
    import email_ai_provider as AIP
    quota = AIP.active_quota_state()
    return {
        "version": ORCHESTRATOR_VERSION,
        "provider_quota": quota,
        "background_enabled": BACKGROUND_ENABLED,
        "background_running": bool(_thread and _thread.is_alive()),
        "runtime_control": RUNTIME_CONTROL.status(),
        "scheduler_wired": True,
        "interval_seconds": INTERVAL_SECONDS,
        "resume_recovery": _resume_snapshot(),
        "default_limit": DEFAULT_LIMIT,
        "run_lock_busy": _RUN_LOCK.locked(),
        "run_heartbeat": RUN_HEARTBEAT.status(),
        "step_order": list(STEP_ORDER),
        "schema_ready": schema_ready,
        "last_run": last,
        "approval_budget": approval_budget,
        "provider_usage_policy": PROVIDER_POLICY.status(),
        "alert_policy": ALERT_POLICY.status(),
        "database_run_guard": {
            "enabled": True,
            "stale_after_seconds": STALE_RUN_SECONDS,
        },
        "legacy_workers": _legacy_worker_snapshot(),
        "safety": {
            "general_task_worker_mode": getattr(TASK_WORK_SYNC, "BACKGROUND_MODE", "shadow"),
            "auto_approve": False,
            "auto_schedule": False,
            "auto_send": False,
            "linkedin_auto_message": False,
            "stop_after_failed_step": True,
            "dependency_failures_are_lane_scoped": True,
        },
    }


def _preview_db_state(conn) -> dict[str, Any]:
    email_transport_pending = int(conn.execute(
        """SELECT COUNT(*) FROM email_outbox
           WHERE status IN ('scheduled','sending')"""
    ).fetchone()[0])
    wa_transport_pending = int(conn.execute(
        """SELECT COUNT(*) FROM whatsapp_outbox
           WHERE bridge_task_id IS NOT NULL
             AND status IN ('scheduled','sending','awaiting_confirmation','failed')"""
    ).fetchone()[0])
    stale_reply_contexts = int(conn.execute(
        """SELECT
             (SELECT COUNT(*) FROM email_reply_analysis
              WHERE status IN ('analyzed','needs_review'))
             +
             (SELECT COUNT(*) FROM whatsapp_reply_assist
              WHERE status IN ('analyzed','needs_review'))"""
    ).fetchone()[0])
    active_notifications = int(conn.execute(
        "SELECT COUNT(*) FROM crm_notifications WHERE is_resolved=0"
    ).fetchone()[0])
    return {
        "email_transport_pending": email_transport_pending,
        "wa_transport_pending": wa_transport_pending,
        "stale_reply_context_candidates": stale_reply_contexts,
        "active_notifications": active_notifications,
        "known_wa_phones": WHS.known_inbound_phones(conn, limit=30),
    }


def _priority_snapshot(
    *,
    task_queue: dict | None = None,
    prospect_queue: dict | None = None,
    gate_plan: dict | None = None,
) -> dict[str, Any]:
    task_queue = task_queue or TWS.queue_snapshot(limit=1000)
    prospect_queue = prospect_queue or AWS.queue_snapshot(limit=500)
    gate_plan = gate_plan or TGRS.preview(due_only=True, limit=100)

    due_tasks = [
        x for x in (task_queue.get("items") or [])
        if x.get("queue") in {"auto_due", "stale"}
    ]
    p1_task_types = {"waiting_reply", "no_reply_followup", "provider_retry"}
    p2_task_types = {"contact_research", "bounce_recovery"}
    p3_task_types = {"low_frequency_review"}
    counts = prospect_queue.get("counts") or {}
    return {
        "version": PRIORITY_VERSION,
        "lanes": {
            "P0": {
                "meaning": "inbound/bounce/transport/stale safety reconciliation",
                "owned_by_steps": [1, 2, 3, 4],
            },
            "P1": {
                "meaning": "due follow-up/waiting reply/provider failure recovery",
                "general_task_due": sum(
                    1 for x in due_tasks
                    if (x.get("task_type") or x.get("inferred_task_type"))
                    in p1_task_types
                ),
                "provider_retry": int(counts.get("provider_retry") or 0),
            },
            "P2": {
                "meaning": "existing-customer contact/gate recovery before new prospect research",
                "general_task_due": sum(
                    1 for x in due_tasks
                    if (x.get("task_type") or x.get("inferred_task_type"))
                    in p2_task_types
                ),
                "due_gate_recovery": int(gate_plan.get("count") or 0),
                "prospect_contact_research": sum(
                    int(counts.get(k) or 0) for k in ("contacts",)
                ),
            },
            "P3": {
                "meaning": "low-frequency review / prospect deep research",
                "general_task_due": sum(
                    1 for x in due_tasks
                    if (x.get("task_type") or x.get("inferred_task_type"))
                    in p3_task_types
                ),
                "prospect_deep_research": int(counts.get("deep_research") or 0),
            },
        },
        "policy": {
            "provider_retry_before_gate": True,
            "due_gate_before_new_prospect_research": True,
            "human_blocked_tasks_do_not_freeze_lower_lanes": True,
            "existing_customer_before_new_prospect": True,
        },
    }


def preview(*, limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
    """Read-only orchestration plan. No network calls and no worker execution."""
    cap = max(1, min(int(limit or DEFAULT_LIMIT), 20))
    conn = get_conn()
    try:
        db_state = _preview_db_state(conn)
        approval_budget = ABS.snapshot(conn)
        task_queue = TWS.queue_snapshot(limit=1000, conn=conn)
        actionable = (ACTION_DISPATCH.plan(
            conn,limit=20,
            approval_remaining=(approval_budget.get("remaining") or {}).get("total"),
            general_queue=task_queue)
            if SCOPE.active_company()=="LANJING" else None)
        notification_plan = NOTIFICATION_RECOVERY.plan(conn, limit=500)
        today = TWS.task_work_overview(conn=conn, limit=8)
        acquisition = DAILY_ACQ_STATE.preview(conn, runtime=status())
    finally:
        conn.close()

    prospect = AWS.queue_snapshot(limit=500)
    gate = TGRS.preview(due_only=True, limit=max(20, cap))
    exhausted = TGF.preview(limit=max(20, cap))
    priority = _priority_snapshot(task_queue=task_queue, prospect_queue=prospect, gate_plan=gate)
    return {
        "ok": True,
        "mode": "preview",
        "version": ORCHESTRATOR_VERSION,
        "read_only": True,
        "network_calls": False,
        "step_order": list(STEP_ORDER),
        "steps": [
            {
                "index": 1,
                "name": "inbound_sync",
                "would": "email transport reconcile, then ordinary inbound email sync",
                "pending_transport": db_state["email_transport_pending"],
            },
            {
                "index": 2,
                "name": "bounce_sync",
                "would": "permanent/unparsed bounce sync before follow-up decisions",
            },
            {
                "index": 3,
                "name": "whatsapp_inbound_sync",
                "would": "WA transport reconcile, then cached history for known chats only",
                "pending_transport": db_state["wa_transport_pending"],
                "known_phones": db_state["known_wa_phones"],
                "starts_history_jobs": False,
            },
            {
                "index": 4,
                "name": "commercial_progress_projector",
                "would": "deterministic timeline/task/sent-result projection into quotes/opportunities/samples",
                "provider_required": False,
            },
            {
                "index": 5,
                "name": "resolve_stale_drafts",
                "would": "stale reply context + invalid no-reply + reply-review + P1 reconcile",
                "candidate_contexts": db_state["stale_reply_context_candidates"],
            },
            {
                "index": 6,
                "name": "intake_research",
                "would": "new held customer official-site research, evidence and pending contact candidates only",
                "creates_outbound_drafts": False,
                "keeps_intake_hold": True,
            },
            {
                "index": 7,
                "name": "general_task_worker",
                "would": (
                    "deterministic safe write only"
                    if getattr(TASK_WORK_SYNC, "BACKGROUND_MODE", "shadow") == "safe_write"
                    else "shadow only"
                ),
                "mode": getattr(TASK_WORK_SYNC, "BACKGROUND_MODE", "shadow"),
                "queue_counts": task_queue.get("counts") or {},
            },
            {
                "index": 8,
                "name": "prospect_worker",
                "would": "existing approval-capped Agent Worker",
                "queue_counts": prospect.get("counts") or {},
                "approval_cap": approval_budget["caps"]["total"],
                "approval_budget": approval_budget,
            },
            {
                "index": 9,
                "name": "gate_recovery",
                "would": "due Gate Recovery + exhausted finalization",
                "due_gate_count": gate.get("count") or 0,
                "exhausted_gate_count": exhausted.get("count") or 0,
            },
            {
                "index": 10,
                "name": "daily_acquisition",
                "would": "one bounded DA-03/05 lane; Email first-touch may stop at awaiting_approval only",
                "execution_enabled": acquisition.get("execution_enabled"),
                "decision": acquisition.get("decision") or {},
                "deficits": acquisition.get("deficits") or {},
                "creates_outbound_drafts": bool(
                    (acquisition.get("safety") or {}).get("creates_outbound_drafts")
                ),
            },
            {
                "index": 11,
                "name": "notification_cleanup",
                "would": "resolve only notifications with deterministic recovery evidence",
                "checked": notification_plan.get("checked") or 0,
                "resolvable": notification_plan.get("resolvable") or 0,
            },
            {
                "index": 12,
                "name": "recalculate_today",
                "would": "read-only Today/Worker projection",
                "today_counts": today.get("counts") or {},
            },
        ],
        "priority": priority,
        "actionable_dispatch": actionable,
        "approval_budget": approval_budget,
        "safety": status()["safety"],
        "summary": {
            "would_execute": 0,
            "would_approve": 0,
            "would_schedule": 0,
            "would_send": 0,
            "active_notifications": db_state["active_notifications"],
        },
    }


def _dependency_pause(dependency: str, operation: str, exc: Exception) -> dict[str, Any]:
    return {
        "ok": True,
        "degraded": True,
        "dependency_paused": True,
        "dependency": dependency,
        "operation": operation,
        "error": str(exc),
        "auto_approve": False,
        "auto_schedule": False,
        "auto_send": False,
    }


def _looks_like_provider_dependency_error(exc: Exception) -> bool:
    text = str(exc or "").lower()
    module = str(exc.__class__.__module__ or "").lower()
    name = str(exc.__class__.__name__ or "").lower()
    if "email_ai_provider" in module or "provider" in name:
        return True
    provider_tokens = (
        "codex cli", "codex provider", "provider timed out", "provider timeout",
        "provider unavailable", "provider is unavailable", "provider is disabled",
        "ai provider", "model access denied", "rate limit", "capacity", "overloaded",
    )
    transport_tokens = ("connection refused", "connection reset", "network", "502", "503", "504", "429")
    return any(token in text for token in provider_tokens) or (
        "codex" in text and any(token in text for token in transport_tokens)
    )


def _provider_isolated(operation: str, fn):
    try:
        return fn()
    except Exception as exc:
        if _looks_like_provider_dependency_error(exc):
            return _dependency_pause("ai_provider_or_codex_cli", operation, exc)
        raise


def _whatsapp_bridge_isolated(operation: str, fn):
    try:
        return fn()
    except WSC.WhatsAppSchedulerError as exc:
        return _dependency_pause("whatsapp_bridge", operation, exc)


def _signed_cutover_inbound_preflight(stream: str) -> dict | None:
    """After M715 trust transfer the old IMAP scanner stays permanently off.

    Check the real signed account Worker and cursor/signer evidence. Any
    failure stops business Orchestrator work instead of resuming legacy IMAP
    or declaring a broken mailbox healthy.
    """
    if not SIGNED_CUTOVER.legacy_scanner_frozen(get_conn):
        return None
    # Step5 uses independently pinned signed 4193 inboxes. The old M715
    # cutover flag is intentionally unset by launchd after migration.
    if os.environ.get("LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED") == "1":
        if (SCOPE.active_company() != "LANJING"
                or os.environ.get("LANJING_4193_STEP4_INBOUND_TRANSPORT_ENABLED") != "1"
                or os.environ.get("EMAIL_MCP_HTTP_URL") != "http://127.0.0.1:4193"):
            return {"ok": False, "error": "unified 4193 signed inbound not commissioned"}
        # A recent signed scan is not a certificate that the shared mail
        # service still runs the current safety policy.
        import mailbox_health_scope as MHS
        if not MHS.hub_ready(MHS.live_hub_health()):
            return {"ok":False,"error":"unified 4193 shared business health unavailable"}
        root = Path(__file__).resolve().parents[1]
        conn = get_conn()
        try:
            health = SIGNED_HEALTH.audit(
                conn, accounts={"Alex": "mail_alex_lanjing",
                                "Iris": "mail_a6e786a997ce430bb9f5"},
                alex_account_id="mail_alex_lanjing",
                key_file=root/"runtime/step5_imap_attestation_public_keys.json",
                activation_marker=root/"runtime/alex_inbound_cutover_m715.active",
                require_legacy_handoff=False)
        except (OSError, ValueError, sqlite3.Error) as exc:
            return {"ok": False, "error": "unified signed inbox inspection unavailable",
                    "error_kind": type(exc).__name__}
        finally:
            conn.close()
        if not health["healthy"]:
            return {"ok": False, "error": "unified signed inbox worker not healthy",
                    "findings": health.get("findings", [])}
        return {"ok": True, "skipped": "step5_legacy_scanner_retired",
                "source": "unified_4193_signed_inbound_worker", "stream": stream,
                "worker_health_verified": True}
    if (SCOPE.active_company()!="LANJING" or
        os.environ.get("CRM_LEGACY_INBOUND_CUTOVER_ACCOUNT_ID")!="mail_alex_lanjing"):
        return {"ok":False,"error":"signed cutover present but account not commissioned"}
    root=Path(__file__).resolve().parents[1]
    conn=get_conn()
    try:
        account=SIGNED_CUTOVER.assess(conn,"mail_alex_lanjing")
        health=SIGNED_HEALTH.audit(
            conn,accounts={"Alex":"mail_alex_lanjing",
                           "Iris":"mail_a6e786a997ce430bb9f5"},
            alex_account_id="mail_alex_lanjing",
            key_file=root/"runtime/imap_attestation_public_keys.json",
            activation_marker=root/"runtime/alex_inbound_cutover_m715.active")
    except (OSError,ValueError,sqlite3.Error) as exc:
        return {"ok":False,"error":"signed inbox safety inspection unavailable",
                "error_kind":type(exc).__name__}
    finally:
        conn.close()
    if not account["ok"] or not health["healthy"]:
        return {"ok":False,"error":"signed inbox signature/cursor not healthy",
                "reasons":account.get("reasons",[]),
                "findings":health.get("findings",[])}
    return {"ok":True,"skipped":"m715_legacy_scanner_retired",
            "source":"signed_account_inbound_worker","stream":stream,
            "checked_by_orchestrator":0,"worker_health_verified":True}


def _step_inbound_sync(limit: int) -> dict:
    transport = _require_ok(
        "inbound_sync",
        EMAIL_RESULT_SYNC.sync_all(),
        "email transport reconciliation failed",
    )
    migrated=_signed_cutover_inbound_preflight("replies")
    if migrated is not None:
        inbound=_require_ok("inbound_sync",migrated,
                            "signed inbox worker/cursor check failed")
        return {"ok":True,"transport":transport,"inbound":inbound,
                "legacy_imap_not_invoked":True}
    sync_limit=max(1,min(limit * 4,50))
    inbound_result=EMAIL_REPLY_SYNC.sync_once(limit=sync_limit)
    # A mailbox bridge may briefly refuse connections during a restart.
    # Retry only a *zero-effect* connection refusal, exactly once. Unknown
    # outcomes, partial mail imports and all other errors remain fail-closed;
    # this never bypasses inbound/reply suppression before outbound work.
    transient_refusal=(
        isinstance(inbound_result,dict)
        and inbound_result.get("ok") is False
        and "connection refused" in str(inbound_result.get("error") or "").lower()
        and not int(inbound_result.get("checked") or 0)
        and not int(inbound_result.get("applied") or 0)
    )
    if transient_refusal:
        time.sleep(2.0)
        inbound_result=EMAIL_REPLY_SYNC.sync_once(limit=sync_limit)
    inbound = _require_ok(
        "inbound_sync",
        inbound_result,
        "ordinary inbound email sync failed",
    )
    return {"ok": True, "transport": transport, "inbound": inbound,
            "connection_refused_retry_recovered":bool(transient_refusal)}


def _step_bounce_sync(limit: int) -> dict:
    migrated=_signed_cutover_inbound_preflight("bounces")
    if migrated is not None:
        return _require_ok("bounce_sync",migrated,
                           "signed bounce worker/cursor check failed")
    return _require_ok(
        "bounce_sync",
        EMAIL_BOUNCE_SYNC.sync_once(limit=max(1, min(limit * 4, 50))),
        "bounce sync failed",
    )


def _step_whatsapp_inbound_sync(limit: int) -> dict:
    transport_raw = _whatsapp_bridge_isolated(
        "whatsapp_transport_reconciliation", WHATSAPP_RESULT_SYNC.sync_all
    )
    if transport_raw.get("dependency_paused"):
        return transport_raw
    transport = _require_ok(
        "whatsapp_inbound_sync",
        transport_raw,
        "WhatsApp transport reconciliation failed",
    )
    pending_raw = _whatsapp_bridge_isolated(
        "whatsapp_pending_registration",
        lambda: PWL.sync_pending(limit=max(1, min(limit * 6, 30))),
    )
    if pending_raw.get("dependency_paused"):
        return pending_raw
    pending_lookup = _require_ok(
        "whatsapp_inbound_sync",
        pending_raw,
        "WhatsApp pending registration reconciliation failed",
    )
    referral_raw = _whatsapp_bridge_isolated(
        "whatsapp_referral_registration",
        lambda: REFERRAL_WORKFLOW.sync_phone_only_referrals(limit=max(1, min(limit * 6, 30))),
    )
    if referral_raw.get("dependency_paused"):
        return referral_raw
    referral_lookup = _require_ok(
        "whatsapp_inbound_sync",
        referral_raw,
        "WhatsApp referral registration reconciliation failed",
    )
    inbound_raw = _whatsapp_bridge_isolated(
        "whatsapp_cached_inbound",
        lambda: WHS.sync_known_inbound(
            limit=max(1, min(limit * 6, 30)),
            history_limit=120,
        ),
    )
    if inbound_raw.get("dependency_paused"):
        return inbound_raw
    inbound = _require_ok(
        "whatsapp_inbound_sync",
        inbound_raw,
        "WhatsApp cached inbound sync failed",
    )
    return {
        "ok": True,
        "transport": transport,
        "pending_lookup": pending_lookup,
        "referral_lookup": referral_lookup,
        "inbound": inbound,
        "starts_history_jobs": False,
    }


def _step_commercial_progress_projector(limit: int) -> dict:
    out = COMMERCIAL_PROJECTOR.run_once(
        limit=max(100, min(int(limit or DEFAULT_LIMIT) * 100, 1000)),
        actor="orchestrator_commercial_projector",
    )
    # Phase-1 Art. 28: idempotent 08:30 Beijing daily focus report generation
    # with planner lease deduplication. Never fails commercial projection or sends.
    try:
        import commercial_intel_service as INTEL
        import daily_outreach_planner as PLANNER
        conn = get_conn()
        try:
            owners = [r[0] for r in conn.execute(
                """SELECT DISTINCT owner_user_id FROM customers
                   WHERE excluded=0 AND COALESCE(merged_into,'')=''
                     AND COALESCE(owner_user_id,'')<>'' ORDER BY owner_user_id"""
            ).fetchall()]
            focus_results = {}
            for uid in owners:
                focus_results[uid] = INTEL.ensure_morning_focus_report(
                    conn, owner_user_id=uid, claim_leases=(PLANNER.mode() == "on"),
                )
            conn.commit()
            out["daily_focus_report"] = focus_results
        finally:
            conn.close()
    except Exception as exc:
        out["daily_focus_report_error"] = f"{type(exc).__name__}:{str(exc)[:160]}"
    return _require_ok(
        "commercial_progress_projector", out,
        "Commercial Progress Projector failed",
    )


def _step_resolve_stale_drafts(limit: int) -> dict:
    # M6-12: this legacy mixed-lane reconciler edits personal customers and
    # email drafts without a per-employee worker account. In multiuser mode
    # only the company-level alert projection may run. Never borrow Alex.
    if os.environ.get("CRM_MULTI_USER_AUTH")=="1":
        conn=get_conn()
        try:
            import aq04g_send_time_refresh as AQ04G
            import cadence_revoked_alert_service as REVOKED_ALERT
            alerts=REVOKED_ALERT.reconcile(conn)
            conn.commit()
            collision_retry=AQ04G.recover_collision_retry_drafts(
                conn, limit=max(10, limit * 2), commit_each=True
            )
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return {"ok":True,"commercial_mutations_blocked":True,
                "reason":"per_employee_reconciler_not_activated",
                "revoked_followup_alerts":alerts,
                "collision_retry_recovery":collision_retry,
                "sent":False,"approved":False}

    conn = get_conn()
    try:
        if SCOPE.active_company()=="LANJING":
            import lanjing_country_only_policy as COUNTRY_ONLY
            # Customer inclusion/exclusion mutations require an authorized
            # owner operation. Background monitoring only projects the plan.
            projection=COUNTRY_ONLY.plan(conn)
            country_only={"ok":True,"version":projection["version"],
                          "pending":projection["counts"],
                          "read_only":True}
        else:
            country_only={"ok":True,"released":[],"excluded":[],"merged":[],"unknown":[]}
        # Quote follow-ups never belong in a first-contact review.
        # Only pristine/unapproved drafts are retired; no customer send.
        if SCOPE.active_company()=="LANJING":
            import email_cancelled_job_replacement as CANCELLED_REPLACE
            wrong_stage_replacements=CANCELLED_REPLACE.reconcile_wrong_stage_replacements(
                conn,limit=20)
        else:
            wrong_stage_replacements={"ok":True,"retired":0,"items":[]}
        # Ensure quote followups preserve genuine same-recipient email threads.
        # Only fresh, untouched, unapproved drafts may be repaired.
        if SCOPE.active_company()=="LANJING":
            import email_followup_service as QUOTE_FOLLOWUP
            followup_subject_repair=QUOTE_FOLLOWUP.reconcile_untouched_followup_subjects(
                conn,limit=32)
            quote_thread_repair=QUOTE_FOLLOWUP.reconcile_untouched_quote_followup_threads(
                conn,limit=12)
            edited_quote_repair=QUOTE_FOLLOWUP.reconcile_edited_quote_followup_quotes(
                conn,limit=24)
            cadence_quote_repair=LANJING_FOLLOWUP.reconcile_missing_cadence_quotes(
                conn,limit=48)
            quote_thread_repair={
                **quote_thread_repair,
                "repaired":(quote_thread_repair["repaired"]+
                            edited_quote_repair["repaired"]+
                            cadence_quote_repair["repaired"]+
                            followup_subject_repair["repaired"]),
                "items":(quote_thread_repair["items"]+
                         edited_quote_repair["items"]+cadence_quote_repair["items"]+
                         followup_subject_repair["items"]),
                "subject_repaired":followup_subject_repair["repaired"],
                "edited_repaired":edited_quote_repair["repaired"],
                "cadence_repaired":cadence_quote_repair["repaired"],
            }
        else:
            quote_thread_repair={"ok":True,"repaired":0,"items":[]}
        import lanjing_retained_lifecycle_reconcile as LIFECYCLE
        lifecycle = LIFECYCLE.reconcile(conn,apply=True,limit=50) if SCOPE.active_company()=="LANJING" else {}
        import lanjing_bounce_cadence_reconcile as BOUNCE_CADENCE
        import lanjing_bounce_false_dnc_reconcile as BOUNCE_FALSE_DNC
        import lanjing_d15_completed_receipt_reconcile as D15_RECEIPT_REPAIR
        bounce_dnc_corrections=(BOUNCE_FALSE_DNC.reconcile(conn,apply=True,limit=80)
            if SCOPE.active_company()=="LANJING" else {"corrected":[]})
        d15_receipt_repair=(D15_RECEIPT_REPAIR.reconcile(conn,apply=True,limit=4)
            if SCOPE.active_company()=="LANJING" else {"corrected":[]})
        bounced_cadence = (BOUNCE_CADENCE.reconcile(conn,apply=True)
            if SCOPE.active_company()=="LANJING" else {"closed":[]})
        invariants = STATE_INVARIANTS.reconcile(conn)
        stale = RDG.reconcile_all_stale_reply_contexts(conn)
        invalid = IRT.reconcile_all_invalidated_no_reply_followups(conn)
        sent_state_gates = TWS.reconcile_sent_state_gates(conn)
        reply_reviews = IRT.reconcile_all_reply_review_tasks(conn)
        terminal_cleanup = TERMINAL_CLEANUP.reconcile(conn)
        attention = ATTENTION_TASK_SYNC.reconcile(conn)
        approved_unscheduled = APPROVED_UNSCHEDULED.reconcile(conn)
        scheduled_overdue = SCHEDULED_OVERDUE.reconcile(conn)
        dispatch_stuck = DISPATCH_STUCK.reconcile(conn)
        cadence = CADENCE_SYNC.reconcile_all(
            conn,
            limit=max(200, min(limit * 100, 2000)),
            actor="orchestrator_cadence",
        )
        # Idempotent on overdue tasks. Never generates an email or executes a
        # provider: notification-only projection after cadence reconciliation.
        if SCOPE.active_company()=="LANJING":
            import cadence_revoked_alert_service as REVOKED_ALERT
            revoked_followup_alerts=REVOKED_ALERT.reconcile(conn)
        else:
            revoked_followup_alerts={"ok":True,"skipped":"not_lanjing"}
        conn.commit()
        import aq04g_send_time_refresh as AQ04G
        collision_retry = AQ04G.recover_collision_retry_drafts(
            conn, limit=max(10, limit * 2), commit_each=True
        )
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    p1 = _require_ok(
        "resolve_stale_drafts",
        P1_AUTO_VERIFY.sync_all(dry_run=False, limit=max(10, limit * 4)),
        "P1 automatic verification failed",
    )
    uncertain_sent=None
    generic_mailbox_review=None
    if SCOPE.active_company()=="LANJING":
        import email_uncertain_sent_reconcile as UNCERTAIN_SENT
        # Autonomous, bounded Sent/history reconciliation; only updates
        # audit and the human-attention projection, never submits SMTP jobs.
        uncertain_sent=UNCERTAIN_SENT.run_batch(limit=3)
        if os.environ.get("CRM_LANJING_PROACTIVE_WORKERS_READY")=="1":
            import lanjing_generic_recipient_review as GENERIC_REVIEW
            # Uses the existing orchestrator cadence, not a second scheduler.
            # All mutations remain limited to unapproved, untouched drafts.
            generic_mailbox_review=GENERIC_REVIEW.run_background(limit=1)
    return {
        "ok": True,
        "uncertain_sent_reconciliation":uncertain_sent,
        "generic_mailbox_review":generic_mailbox_review,
        "country_only_reconciliation":country_only,
        "wrong_stage_replacements":wrong_stage_replacements,
        "quote_followup_thread_repair":quote_thread_repair,
        "retained_lifecycle_reconciliation": lifecycle,
        "bounce_followup_invalidation": bounced_cadence,
        "state_invariants": invariants,
        "stale_reply_contexts": stale,
        "invalidated_no_reply": invalid,
        "sent_state_gates": sent_state_gates,
        "reply_reviews": reply_reviews,
        "terminal_outbound_cleanup": terminal_cleanup,
        "attention_tasks": attention,
        "approved_unscheduled": approved_unscheduled,
        "scheduled_overdue": scheduled_overdue,
        "dispatch_stuck": dispatch_stuck,
        "cadence": cadence,
        "revoked_followup_alerts": revoked_followup_alerts,
        "collision_retry_recovery": collision_retry,
        "p1_auto_verification": p1,
    }


def _step_intake_research(_limit: int) -> dict:
    """Separate, read-evidence-only lane, including in multi-user mode.

    Intake customers remain excluded from ALL commercial workers. A failed
    website fetch must not halt the unrelated sales/inbound orchestration.
    """
    if (SCOPE.active_company() != "LANJING"
            or os.environ.get("CRM_LANJING_PROACTIVE_WORKERS_READY") != "1"):
        return {"ok":True,"action":"not_ready","sent":False}
    # Real mailbox verification is an independent pre-writing worker.
    # First-touch, follow-up, reply and rewrite gates can queue candidates;
    # this step resolves them BEFORE the task/prospect AI writer steps.
    try:
        import quickemailverification_service as QEV
        qev=QEV.run_background(limit=4)
    except Exception as exc:
        qev={"ok":False,"error":type(exc).__name__,
             "verified":0,"sent":False,"ai_called":False}
    # A provider outage must not stop reconciliation of durable cached proof.
    try:
        import prospect_first_touch_qev as QDEP
        dep_conn=get_conn()
        try:
            qev["first_touch_dependency"]=QDEP.reconcile(dep_conn)
            qev["legacy_contact_review"]=QDEP.reconcile_legacy_contact_review(dep_conn)
            dep_conn.commit()
        finally:dep_conn.close()
    except Exception as exc:
        qev["first_touch_dependency"]={"error":type(exc).__name__,"sent":False}
    try:
        import qev_delivery_policy as QEV_DELIVERY
        import company_runtime_scope
        qev["outbox_protection"]=QEV_DELIVERY.reconcile_pending(company_runtime_scope.selected_db())
    except Exception as exc:
        qev["outbox_protection"]={"error":type(exc).__name__}
    # QEV API invalid results are recovered without consuming an email
    # writer call. Seed/advance the owner-scoped contact recovery BEFORE the
    # existing budgeted procurement-contact research worker runs.
    try:
        import lanjing_qev_contact_recovery as CONTACT_RECOVERY
        recovery_conn=get_conn()
        try:
            contact_recovery=CONTACT_RECOVERY.reconcile(
                recovery_conn,limit=20,seed=True)
            recovery_conn.commit()
        finally:
            recovery_conn.close()
    except Exception as exc:
        contact_recovery={"ok":False,"error":type(exc).__name__,
                          "ai_called":False,"sent":False}
    try:
        import release_drain as DRAIN
        def _drain_bail(stage: str) -> dict:
            return {"ok":True,"release_drained":True,"stopped_before":stage,
                    "email_verification":qev,"contact_recovery":contact_recovery,
                    "sent":False,"approved":False}
        if DRAIN.bg_holding("crm"): return _drain_bail("employee_mailbox_ready")
        mailboxes=LANJING_EMPLOYEE_MAILBOX.run_once(limit=30)
        if DRAIN.bg_holding("crm"): return _drain_bail("intake_research")
        research=LANJING_INTAKE_RESEARCH.run_batch(limit=min(5,max(1,_limit)))
        RUN_HEARTBEAT.touch("intake_research:intake_batch")
        if DRAIN.bg_holding("crm"): return _drain_bail("v3_post_promotion")
        # An independent, bounded cross-source procurement lane follows the
        # company's verified first-party crawl. It records searches/weak
        # historical contacts and NEVER changes email approvals or sends.
        # Its errors cannot prevent the existing reviewed-first-touch lane.
        try:
            import prospect_post_promotion_v3 as POST
            post_conn=get_conn()
            try:
                post_handoff=POST.reconcile(post_conn)
                post_conn.commit()
                post_business={} if DRAIN.bg_holding("crm") else POST.run_due(post_conn,limit=3)
            finally:post_conn.close()
        except Exception as exc:
            post_handoff={"error":type(exc).__name__};post_business={}
        if DRAIN.bg_holding("crm"): return _drain_bail("procurement_contact_research")
        try:
            procurement=PROCUREMENT_RESEARCH.run_batch(limit=2)
            procurement["v3_post_promotion"]=post_handoff
            procurement["v3_business_evidence"]=post_business
        except Exception as exc:
            import dispatch_dependency_state as DEP
            procurement={"ok":False,**DEP.error_detail(exc,"procurement_orchestration"),
                         "research_only":True,"sent":False}
        RUN_HEARTBEAT.touch("intake_research:procurement_batch")
        if DRAIN.bg_holding("crm"): return _drain_bail("department_mx")
        # Independent MX of PUBLIC, fetched same-domain purchasing-department
        # mailboxes; historical/index-only or cross-domain channels stay held.
        try:
            procurement_conn=get_conn()
            try:
                department_mx=PROCUREMENT_RESEARCH.verify_pending_departments(
                    procurement_conn,limit=2)
                generic_named_mx=PROCUREMENT_RESEARCH.verify_pending_named_for_generic_review(
                    procurement_conn,limit=2)
                procurement_conn.commit()
            finally:
                procurement_conn.close()
        except Exception as exc:
            department_mx={"verified":0,"error":type(exc).__name__,"sent":False}
            generic_named_mx={"verified":0,"error":type(exc).__name__,"sent":False}
        if DRAIN.bg_holding("crm"): return _drain_bail("b2b_email_finder")
        # Run B2B Email Finder (Hunter/Apollo domain + person lookup) and
        # controlled corporate email pattern + QEV verification BEFORE
        # releasing any generic info@ first-touch draft.
        try:
            import procurement_b2b_email_finder_service as B2B_FINDER
            generic_named_mx["b2b_email_finder"]=B2B_FINDER.run_batch(limit=3)
        except Exception as exc:
            generic_named_mx["b2b_email_finder"]={"ok":False,"error":type(exc).__name__,"verified":0,"sent":False}
        RUN_HEARTBEAT.touch("intake_research:b2b_email_finder")
        if DRAIN.bg_holding("crm"): return _drain_bail("pattern_qev")
        try:
            import procurement_email_pattern_qev_service as PATTERN_QEV
            generic_named_mx["pattern_qev"]=PATTERN_QEV.run_batch(limit=4)
        except Exception as exc:
            generic_named_mx["pattern_qev"]={"ok":False,"error":type(exc).__name__,"verified":0,"sent":False}
        RUN_HEARTBEAT.touch("intake_research:pattern_qev")
        if DRAIN.bg_holding("crm"): return _drain_bail("procurement_stage_handoff")
        try:
            procurement_stage_conn=get_conn()
            try:
                import prospect_procurement_first_v3 as PROCUREMENT_STAGE
                generic_named_mx["procurement_stage_handoff"]=PROCUREMENT_STAGE.reconcile(procurement_stage_conn,limit=5)
                procurement_stage_conn.commit()
            finally:
                procurement_stage_conn.close()
        except Exception as exc:
            generic_named_mx["procurement_stage_handoff"]={"ok":False,"error":type(exc).__name__,"sent":False}
        if DRAIN.bg_holding("crm"): return _drain_bail("linkedin_handoff")
        # Auto-seed deduplicated, rate-capped manual LinkedIn outreach tasks for
        # verified named buyers/R&D contacts who have a LinkedIn /in/ profile
        # and no direct verified buyer email yet.
        try:
            import procurement_linkedin_handoff_service as LINKEDIN_HANDOFF
            generic_named_mx["linkedin_handoff"]=LINKEDIN_HANDOFF.run_batch(limit=3)
        except Exception as exc:
            generic_named_mx["linkedin_handoff"]={"ok":False,"error":type(exc).__name__,"created":0,"sent":False}
        if DRAIN.bg_holding("crm"): return _drain_bail("contact_recovery_after_research")
        # Newly researched buyer leads can now re-enter the SAME persisted
        # recovery task rather than being stranded behind the original
        # invalid recipient. No extra research budget is granted.
        try:
            recovery_conn=get_conn()
            try:
                contact_recovery_after=CONTACT_RECOVERY.reconcile(
                    recovery_conn,limit=20,seed=False)
                recovery_conn.commit()
            finally:
                recovery_conn.close()
        except Exception as exc:
            contact_recovery_after={"ok":False,"error":type(exc).__name__,
                                    "ai_called":False,"sent":False}
        if DRAIN.bg_holding("crm"): return _drain_bail("contact_recovery_drafts")
        # AI drafting is separated from contact/QEV/research transactions:
        # it may run only after a persisted, exact-address passed verdict.
        # Current active 4193 drafts are replaced ONLY after signed remote
        # not_found and atomic old-cancel/new-review creation.
        try:
            contact_recovery_drafts=CONTACT_RECOVERY.run_ready_drafts(limit=1)
        except Exception as exc:
            contact_recovery_drafts={"ok":False,"error":type(exc).__name__,
                                     "sent":False,"auto_approved":False}
        RUN_HEARTBEAT.touch("intake_research:contact_recovery_drafts")
        if DRAIN.bg_holding("crm"): return _drain_bail("manual_info_handoff")
        # Close explicit owner pause->procurement research->new recipient
        # handoffs AFTER verification. Never emit SMTP/approval actions.
        try:
            import lanjing_manual_info_followup as INFO_HANDOFF
            info_handoff=INFO_HANDOFF.run_background(limit=2)
        except Exception as exc:
            info_handoff={"ok":False,"error":type(exc).__name__,
                          "sent":False,"approved":False}
        if DRAIN.bg_holding("crm"): return _drain_bail("intake_trial")
        # Intake contact proof and first-touch preparation are independent
        # bounded tasks. Never send, approve, or schedule outgoing messages.
        trial=LANJING_INTAKE_TRIAL.run_batch(limit=3)
        return {"ok":True,"email_verification":qev,
                "contact_recovery":contact_recovery,
                "contact_recovery_after_research":contact_recovery_after,
                "contact_recovery_drafts":contact_recovery_drafts,
                "employee_mailbox_ready":mailboxes,
                "research":research,"procurement_contact_research":procurement,
                "procurement_department_mx":department_mx,
                "generic_named_mx":generic_named_mx,
                "manual_info_contact_handoff":info_handoff,
                "timeboxed_trial":trial,
                "sent":False,"auto_approved":False}
    except Exception as exc:
        return {"ok":True,"action":"degraded",
                "email_verification":qev,
                "error":f"{type(exc).__name__}: {exc}"[:250],
                "sent":False,"outbound_created":False}


def _isolated_intake_evidence_after_inbound_failure(
    conn, *, run_id: str, failed_index: int, failed_name: str,
    limit: int, requested_by: str,
) -> dict | None:
    """Allow background intake evidence research, never commercial work.

    The parent Orchestrator run still fails closed. No inbox polling,
    mailbox provisioning, trial draft, approval, scheduling, or send.
    Manual/test invocations and operator-paused automation never trigger this.
    """
    index = STEP_ORDER.index("intake_research") + 1
    if (failed_index >= index
            or requested_by != "orchestrator_background"
            or not RUNTIME_CONTROL.automation_enabled()
            or SCOPE.active_company() != "LANJING"
            or os.environ.get("CRM_LANJING_PROACTIVE_WORKERS_READY") != "1"):
        return None
    step_id = _step_start(conn, run_id, index, "intake_research")
    started = time.monotonic()
    try:
        with SV.audit_scope(
            run_id=run_id,
            evidence={"orchestrator_step": "intake_research",
                      "isolated_evidence_only": True,
                      "inbound_failure": failed_name},
        ):
            research = LANJING_INTAKE_RESEARCH.run_batch(limit=min(2, max(1, limit)))
        if research.get("ok") is False:
            raise ValueError("isolated intake evidence worker failed")
        result = {"ok": True, "isolated_evidence_only": True,
                  "blocked_by": failed_name, "research": research,
                  "outbound_created": False, "approved": False,
                  "scheduled": False, "sent": False}
        state = "completed"
        error = None
    except Exception as exc:
        result = {"ok": False, "isolated_evidence_only": True,
                  "outbound_created": False, "sent": False}
        state = "failed"
        error = f"{type(exc).__name__}: {exc}"[:250]
    duration = int((time.monotonic() - started) * 1000)
    _step_finish(conn, step_id, status_value=state,
                 duration_ms=duration, result=result, error=error)
    return {"index": index, "name": "intake_research", "status": state,
            "duration_ms": duration, "result": result,
            **({"error": error} if error else {})}


def _isolated_first_touch_after_inbound_failure(
    conn, *, run_id, failed_index, failed_name, failure_result, requested_by,
):
    """One reviewed first-touch lane; all other mixed commercial lanes stay fenced.

    Actual hub health plus both signed streams and the current owner/account
    must be proven again by the draft worker at claim and persistence.
    """
    import release_drain as DRAIN
    import mailbox_health_scope as MHS
    import multi_sales_inbound_worker as INBOUND
    import multi_sales_email_policy as PERSONAL
    name="prospect_worker"
    index=STEP_ORDER.index(name)+1
    if (failed_name not in ("inbound_sync","bounce_sync") or failed_index>=index
            or failure_result.get("error")!="unified signed inbox worker not healthy"
            or requested_by!="orchestrator_background"
            # Isolated first-touch is an independently commissioned pilot.
            # The ordinary V2 drafting flag is not permission for partial mode.
            or os.environ.get("CRM_MAILBOX_ISOLATION_FIRST_TOUCH_ENABLED")!="1"
            or DRAIN.holding("crm")
            or not RUNTIME_CONTROL.automation_enabled()
            or SCOPE.active_company()!="LANJING"
            or os.environ.get("CRM_LANJING_PROACTIVE_WORKERS_READY")!="1"
            or os.environ.get("LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED")!="1"
            or os.environ.get("LANJING_4193_STEP4_INBOUND_TRANSPORT_ENABLED")!="1"
            or os.environ.get("EMAIL_MCP_HTTP_URL")!=MHS.HUB_ENDPOINT
            or not INBOUND.enabled() or set(INBOUND.selected_streams())!=set(MHS.STREAMS)
            or not PERSONAL.native_employee_drafts_enabled() or not PERSONAL.legacy_alex_retired()
            or os.environ.get("CRM_PROSPECT_AI_RESEARCH_V2_FIRST_TOUCH_DRAFTS")!="1"
            or not PROSPECT_RESEARCH_V2._enabled()):
        return None
    root=Path(__file__).resolve().parents[1]
    options=dict(accounts={"Alex":"mail_alex_lanjing","Iris":"mail_a6e786a997ce430bb9f5"},
        commissioned=INBOUND.native_account_allowlist(),
        key_file=root/"runtime/step5_imap_attestation_public_keys.json",
        activation_marker=root/"runtime/alex_inbound_cutover_m715.active",
        alex_account_id="mail_alex_lanjing")
    try:
        plan=MHS.plan(conn,hub_health=MHS.live_hub_health(),**options)
        if not plan["global_ready"] or not plan["eligible"] or not plan["blocked"]:
            return None
    except (OSError,ValueError,sqlite3.Error):
        return None
    step_id=_step_start(conn,run_id,index,name)
    started=time.monotonic()
    outcomes=[]
    state="completed";error=None
    try:
        with SV.audit_scope(run_id=run_id,evidence={
                "orchestrator_step":name,"isolated_first_touch_only":True,
                "inbound_failure":failed_name}):
            # One at most across the entire partial cycle; don't invoke the
            # mixed prospect worker, global cleanup, reassignment or quota repair.
            for account,owner in sorted(plan["eligible"].items()):
                if DRAIN.holding("crm") or not RUNTIME_CONTROL.automation_enabled():break
                if not PROSPECT_DRAFT_V2.preview(conn,owner_user_id=owner,limit=1)["eligible"]:
                    continue
                scope=MHS.ScopedDraft(owner=owner,account=account,options=options,
                                      probe=MHS.live_hub_health)
                out=PROSPECT_DRAFT_V2.run_batch(owner_user_id=owner,limit=1,mailbox_scope=scope)
                outcomes.append({"owner_user_id":owner,"mailbox_account_id":account,"result":out})
                break
    except Exception as exc:
        state="failed";error=type(exc).__name__
    result={"ok":state=="completed","isolated_first_touch_only":True,
        "blocked_by":failed_name,"mailbox_scope":plan,"outcomes":outcomes,
        "approved":False,"scheduled":False,"sent":False}
    duration=int((time.monotonic()-started)*1000)
    _step_finish(conn,step_id,status_value=state,duration_ms=duration,result=result,error=error)
    return {"index":index,"name":name,"status":state,"duration_ms":duration,
            "result":result,**({"error":error} if error else {})}


def _run_owner_scoped_prospect_v2() -> tuple[dict, dict]:
    """Execute gated owner-scoped research in both employee auth modes."""
    prospect_research_v2={"enabled":False,"processed":0,"reason":"canary_disabled"}
    prospect_contact_v2={"enabled":False,"processed":0,"reason":"canary_disabled"}
    if (SCOPE.active_company()!="LANJING"
            or not PROSPECT_RESEARCH_V2._enabled()):
        return prospect_research_v2,prospect_contact_v2

    conn=get_conn()
    try:
        saved_replay={"enabled":False,"processed":0,
                      "reason":"saved_replay_not_authorized"}
        if os.environ.get(PROSPECT_RESEARCH_V2.SAVED_REPLAY_FLAG)=="1":
            replay_owners=[row[0] for row in conn.execute(
                """SELECT DISTINCT c.owner_user_id FROM tasks t
                   JOIN customers c ON c.id=t.customer_id
                   WHERE t.task_type=? AND t.status='open'
                     AND c.source_primary='Prospect Discovery'
                     AND c.owner_user_id IS NOT NULL
                     AND COALESCE(t.attempt_index,0)>=1
                   ORDER BY c.owner_user_id LIMIT 10""",
                (PROSPECT_RESEARCH_V2.TASK_TYPE,),
            )]
            replay_results=[
                PROSPECT_RESEARCH_V2.reconcile_saved_evidence(
                    conn,owner_user_id=owner,limit=3,apply=True)
                for owner in replay_owners[:3]
            ]
            conn.commit()
            saved_replay={"enabled":True,
                          "processed":sum(x.get('processed',0) for x in replay_results),
                          "inserted":sum(x.get('inserted',0) for x in replay_results),
                          "next_actions_created":sum(
                              x.get('next_actions_created',0) for x in replay_results),
                          "results":replay_results,"provider_calls":0,
                          "sent":False,"approved":False}
        # Repair a prior replay's false research_review without a new AI call.
        # Only the original canary and owner-bound saved-replay records qualify.
        review_owners=[row[0] for row in conn.execute(
            """SELECT DISTINCT c.owner_user_id FROM tasks t
               JOIN customers c ON c.id=t.customer_id
               WHERE t.task_type=? AND t.status='open'
                 AND t.processing_state='research_review'
                 AND t.note LIKE '%saved_evidence_replay_v2%'
                 AND c.owner_user_id IS NOT NULL
               ORDER BY c.owner_user_id LIMIT 10""",
            (PROSPECT_RESEARCH_V2.TASK_TYPE,))]
        review_gap_repairs=[
            PROSPECT_RESEARCH_V2.reconcile_replayed_review_gaps(
                conn,owner_user_id=owner,limit=3,apply=True)
            for owner in review_owners[:3]]
        conn.commit()
        stale=PROSPECT_RESEARCH_V2.quarantine_stale_running(
            conn,older_than_minutes=15,limit=10,apply=True)
        stale_contact=PROSPECT_CONTACT_V2.quarantine_stale_running(
            conn,minutes=15,apply=True)
        stale_draft=PROSPECT_DRAFT_V2.quarantine_stale(conn)
        conn.commit()
        contact_owners=[row[0] for row in conn.execute(
            """SELECT DISTINCT c.owner_user_id FROM tasks t JOIN customers c
               ON c.id=t.customer_id WHERE t.task_type=? AND t.status='open'
                 AND t.processing_state IN ('contact_due','contact_retry_due')
                 AND c.source_primary='Prospect Discovery'
                 AND c.owner_user_id IS NOT NULL
                 AND (t.due_date IS NULL OR t.due_date<=?)
               LIMIT 15""",
            (PROSPECT_CONTACT_V2.NEXT.CONTACT_TASK_TYPE,now_str()[:10]),
        ) if PROSPECT_CONTACT_V2.preview(
            conn,owner_user_id=row[0],limit=1)['eligible']][:3]
        owners=[owner for owner in PROSPECT_RESEARCH_V2.eligible_owners(
            conn,limit=6) if owner not in contact_owners][:max(0,3-len(contact_owners))]
    finally:
        conn.close()
    contact_outcomes=[]
    for owner in contact_owners:
        try:
            contact_outcomes.append(PROSPECT_CONTACT_V2.run_batch(
                limit=1,owner_user_id=owner))
        except Exception as exc:
            contact_outcomes.append({'processed':0,'error':type(exc).__name__})
    draft_outcomes=[]
    if os.environ.get('CRM_PROSPECT_AI_RESEARCH_V2_FIRST_TOUCH_DRAFTS')=='1':
        draft_conn=get_conn()
        try:
            review_owners=[row[0] for row in draft_conn.execute(
                """SELECT DISTINCT c.owner_user_id FROM tasks r
                   JOIN tasks ct ON ct.id=r.source_task_id
                   JOIN customers c ON c.id=r.customer_id
                   WHERE r.task_type='human_review' AND r.status='done'
                     AND ct.task_type='prospect_contact_verify_v2'
                     AND c.owner_user_id IS NOT NULL
                   ORDER BY c.owner_user_id LIMIT 10""")]
            draft_owners=[owner for owner in review_owners
                          if PROSPECT_DRAFT_V2.preview(
                              draft_conn,owner_user_id=owner,limit=1)['eligible']][:1]
        finally:
            draft_conn.close()
        for owner in draft_owners:
            try:
                draft_outcomes.append(PROSPECT_DRAFT_V2.run_batch(
                    limit=1,owner_user_id=owner))
            except Exception as exc:
                draft_outcomes.append({'processed':0,'error':type(exc).__name__})
    prospect_contact_v2={"enabled":True,"owner_lanes":len(contact_owners),
                         "processed":sum(x.get("processed",0) for x in contact_outcomes),
                         "stale_result_uncertain":stale_contact,
                         "stale_draft_result_uncertain":stale_draft,
                         "results":contact_outcomes,
                         "approved_contact_draft_handoffs":draft_outcomes,
                         "sent":False,"approved":False}
    outcomes=[]
    for owner in owners:
        try:
            outcomes.append(PROSPECT_RESEARCH_V2.run_batch(
                limit=1,owner_user_id=owner))
        except Exception as exc:
            outcomes.append({'processed':0,'error':type(exc).__name__})
    prospect_research_v2={"enabled":True,"owner_lanes":len(owners),
                          "processed":sum(x.get("processed",0) for x in outcomes),
                          "stale_result_uncertain":stale,
                          "results":outcomes,"saved_evidence_replay":saved_replay,
                          "replayed_review_gap_repairs":review_gap_repairs,
                          "sent":False,"approved":False}
    return prospect_research_v2,prospect_contact_v2


def _step_general_task_worker(_limit: int) -> dict:
    # This historical lane mixes shared research and personal draft actions.
    # Company discovery runs in its independent lanes; until every customer
    # mutation/sender is identity-frozen, never run this mixed lane for B/C.
    if os.environ.get("CRM_MULTI_USER_AUTH")=="1":
        import multi_sales_commercial_lane as PERSONAL_LANE
        conn=get_conn()
        try:
            # Read-only personal lane selection; no AI, customer mutations,
            # outbox creation or sender dispatch. Discovery has its own lanes.
            personal_plan=PERSONAL_LANE.shadow_plan(conn,limit=min(50,_limit))
            # Retain the multi-user commercial write freeze, while allowing
            # only bounded official-email DNS verification for Alex-owned
            # legacy tasks. No AI, contact search, approval or outbound.
            if (SCOPE.active_company()=="LANJING"
                    and os.environ.get("CRM_LANJING_PROACTIVE_WORKERS_READY")=="1"):
                official_mail_verification=(
                    LANJING_EXISTING_REMEDIATION.auto_verify_stalled_official_mailboxes(
                        conn,limit=3,owner_user_id="usr_alex"))
                exhausted_research=(
                    LANJING_EXISTING_REMEDIATION.auto_pause_exhausted_contact_research(
                        conn,limit=12,owner_user_id="usr_alex"))
            else:
                official_mail_verification={"checked":0,"reason":"not_ready"}
                exhausted_research={"paused":0,"reason":"not_ready"}
        finally:
            conn.close()
        # Separate non-outbound owner-scoped research lane, not the historical
        # mixed commercial worker. Only existing Alex CONTACT research tasks
        # can be processed; company/contact identity must remain proven.
        if (SCOPE.active_company()=="LANJING"
                and os.environ.get("CRM_LANJING_PROACTIVE_WORKERS_READY")=="1"):
            try:
                retained_research=LANJING_EXISTING_REMEDIATION.run_batch(
                    limit=1,owner_user_id="usr_alex",
                    task_types=(LANJING_EXISTING_REMEDIATION.CONTACT,))
            except Exception as exc:
                retained_research={"ok":False,"error":type(exc).__name__,
                                   "sent":False}
        else:
            retained_research={"processed":0,"reason":"not_ready"}
        prospect_research_v2,prospect_contact_v2=_run_owner_scoped_prospect_v2()
        return {"ok":True,"commercial_mutations_blocked":True,
                "reason":"personal_draft_execution_still_requires_account_shadow_e2e",
                "personal_followup_preflight":personal_plan,
                "alex_owned_official_email_verification":official_mail_verification,
                "alex_owned_exhausted_research_triage":exhausted_research,
                "alex_owned_retained_contact_research":retained_research,
                "owner_scoped_prospect_research_v2":prospect_research_v2,
                "owner_scoped_prospect_contact_v2":prospect_contact_v2,
                "sent":False,"approved":False,
                "company_discovery_lane_untouched":True}

    pool_result = None
    commercial_result = None
    followup_result = None
    allocation = None
    capacity = None
    dispatch_feedback = None
    dispatch_yield = None
    if (
        SCOPE.active_company() == "LANJING"
        and os.environ.get("CRM_LANJING_PROACTIVE_WORKERS_READY") == "1"
    ):
        plan_conn=get_conn()
        try:
            slots=(ABS.snapshot(plan_conn).get("remaining") or {}).get("total")
            allocation=ACTION_DISPATCH.plan(
                plan_conn,limit=15,approval_remaining=slots)
            capacity=ACTION_DISPATCH.allocate(allocation)
        finally:
            plan_conn.close()
        # Internal public-website research and a real seven-day work plan,
        # never an external touch/draft. Run before the generic Task Worker
        # so due internal research is owned by this specialized lane.
        # Historical Luoke-reply contacts are read from the immutable archive
        # and reconciled into Lanjing contact records before any research or
        # followup draft planning. Never imports old sales status or sends.
        conn = get_conn()
        try:
            # Absence of the retired Luoke archive must not crash the entire
            # multi-employee Lanjing Worker. It remains a real evidence gap
            # for Luoke-history synchronization, not permission to ignore
            # suppression or send mail. The independent shared KB and new
            # Customer Intake lanes keep their own mandatory checks.
            try:
                referral_sync = LANJING_REFERRAL_SYNC.synchronize(conn,limit=25)
            except Exception as exc:
                import legacy_customer_knowledge as LEGACY_ARCHIVE
                if not isinstance(exc,LEGACY_ARCHIVE.LegacyKnowledgeError):
                    raise
                conn.rollback()
                referral_sync={"ok":False,"reason":"legacy_snapshot_unavailable",
                               "historical_evidence_not_imported":True,
                               "sent":False}
            card_sync = LANJING_CARD_SYNC.sync(conn,limit=20)
            # Independently verify named legacy cards, never bypassing hard holds.
            try:
                parallel_person_verify = LANJING_PARALLEL_PERSON.verify_pending(conn,limit=3)
            except Exception as exc:
                conn.rollback()
                parallel_person_verify = {"ok":False,"error":type(exc).__name__}
        finally:
            conn.close()
        # Keep a single source-preserving contact/relationship read model for
        # BOTH historical Luoke and current Lanjing identities. No changes to
        # underlying contacts, outreach or already scheduled emails.
        try:
            import lanjing_unified_contact_directory as DIRECTORY
            dconn=get_conn()
            try:
                unified_sync=DIRECTORY.sync_batch(dconn,limit=60)
            finally:
                dconn.close()
        except Exception as exc:
            unified_sync={"ok":False,"error":type(exc).__name__}
        # Preserve completed customer referrals before any new first-touch
        # drafting. Previously approved or scheduled jobs are never modified.
        followup_referral_guard={"ok":False,"reason":"history_guard_unavailable"}
        try:
            import lanjing_historical_referral_intelligence as RELATION
            safe_conn=get_conn()
            try:
                referral_guard=RELATION.quarantine_redundant_first_touches(
                    safe_conn,limit=20)
                followup_referral_guard=RELATION.quarantine_redundant_followups(
                    safe_conn,limit=25)
            finally:
                safe_conn.close()
        except Exception as exc:
            referral_guard={"ok":False,"error":type(exc).__name__}
        import release_drain as _GTW_DRAIN
        def _gtw_drain_bail(stage: str) -> dict:
            return {"ok":True,"release_drained":True,"stopped_before":stage,
                    "followup":followup_result,"commercial":commercial_result,
                    "pool":pool_result,"approved":False,"scheduled":False,"sent":False}
        # HIGH PRIORITY: already-contacted customers and their commercial
        # commitments get handled before ordinary company/website research.
        # These passes only prepare human approval; never approve or send.
        if _GTW_DRAIN.bg_holding("crm"): return _gtw_drain_bail("followup_reconcile")
        followup_plan = LANJING_FOLLOWUP.reconcile()
        RUN_HEARTBEAT.touch("general_task_worker:followup_reconcile")
        # Already-sent retained accounts outrank cold research. Four Provider
        # attempts per three-minute cycle remain bounded and auditable; the
        # due/task/source protections are enforced in the service.
        if _GTW_DRAIN.bg_holding("crm"): return _gtw_drain_bail("followup_prepare_due")
        followup_drafts = LANJING_FOLLOWUP.prepare_due_approval(limit=4)
        RUN_HEARTBEAT.touch("general_task_worker:followup_prepare_due")
        followup_result = {"plan":followup_plan,"drafts":followup_drafts}
        followup_result["historical_referral_guard"]=referral_guard
        followup_result["historical_reply_followup_guard"]=followup_referral_guard
        followup_result["unified_contact_directory"]=unified_sync
        if _GTW_DRAIN.bg_holding("crm"): return _gtw_drain_bail("retained_ai_fit")
        # Prioritize evidence-backed retained customers before ANY new
        # prospect Provider classification, without a daily AI-call ceiling.
        try:
            retained_ai_fit=LANJING_RETAINED_AI_FIT.run_batch(
                limit=capacity["fit_limit"])
        except Exception as exc:
            retained_ai_fit={"ok":False,"reason":type(exc).__name__,
                             "no_auto_email":True}
        RUN_HEARTBEAT.touch("general_task_worker:retained_ai_fit")
        if _GTW_DRAIN.bg_holding("crm"): return _gtw_drain_bail("development_activate")
        commercial_result = LANJING_DEVELOPMENT.activate()
        commercial_result["retained_ai_commercial_fit"]=retained_ai_fit
        promoted = LANJING_DEVELOPMENT.promote_prepared(
            limit=capacity["promote_limit"])
        RUN_HEARTBEAT.touch("general_task_worker:development_promote")
        if _GTW_DRAIN.bg_holding("crm"): return _gtw_drain_bail("replacement_contacts")
        # Resolve blocked P2 contacts before allocating P3 copy capacity.
        # Otherwise a single impossible contact preflight permanently wins
        # priority over all eligible introductory candidates.
        replacements = LANJING_DEVELOPMENT.recover_replacement_contacts(limit=1)
        commercial_result["replacement_contacts"] = replacements
        RUN_HEARTBEAT.touch("general_task_worker:replacement_contacts")
        if _GTW_DRAIN.bg_holding("crm"): return _gtw_drain_bail("official_contact_conversion")
        try:
            verified_official = LANJING_OFFICIAL_OUTREACH.verify_batch(limit=3)
            RUN_HEARTBEAT.touch("general_task_worker:official_verify_batch")
            refreshed_conn=get_conn()
            try:
                latest_slots=(ABS.snapshot(refreshed_conn).get("remaining")
                              or {}).get("total")
                post_preflight=ACTION_DISPATCH.plan(
                    refreshed_conn,limit=15,approval_remaining=latest_slots)
                copy_capacity=ACTION_DISPATCH.allocate(
                    post_preflight,stage="after_workers")
            finally:
                refreshed_conn.close()
            if copy_capacity["official_draft_limit"] and not _GTW_DRAIN.bg_holding("crm"):
                official_drafts=LANJING_OFFICIAL_OUTREACH.prepare_batch(
                    limit=copy_capacity["official_draft_limit"])
            else:
                official_drafts={"ok":True,"created":0,"items":[],
                    "ai_provider_attempted":0,
                    "reason":"release_drain" if _GTW_DRAIN.bg_holding("crm") else copy_capacity["no_draft_reason"],
                    "approved":False,"sent":False}
            commercial_result["official_contact_conversion"] = {
                "verification":verified_official,"drafts":official_drafts,
                "adaptive_capacity":copy_capacity,
                "post_preflight_priority":post_preflight["backfill"],
                "approved":False,"sent":False}
        except Exception as exc:
            commercial_result["official_contact_conversion"] = {
                "ok":False,"error":f"{type(exc).__name__}: {exc}"[:180],
                "approved":False,"sent":False}
        RUN_HEARTBEAT.touch("general_task_worker:official_contact_conversion")
        if _GTW_DRAIN.bg_holding("crm"): return _gtw_drain_bail("parallel_person_contact")
        # Distinct named recipients may be reviewed alongside a general-mailbox
        # thread. The first person email is always a fresh human-approval draft.
        try:
            parallel_person_drafts = LANJING_PARALLEL_PERSON.prepare_batch(limit=2)
        except Exception as exc:
            parallel_person_drafts = {"ok":False,"error":type(exc).__name__,
                                      "created":0,"sent":False}
        commercial_result["parallel_person_contact"] = {
            "verification":parallel_person_verify,"drafts":parallel_person_drafts,
            "approved":False,"sent":False}
        RUN_HEARTBEAT.touch("general_task_worker:parallel_person_contact")
        if _GTW_DRAIN.bg_holding("crm"): return _gtw_drain_bail("direct_customer_first_touch")
        try:
            import direct_customer_first_touch_service as DIRECT_FT
            direct_ft_result = DIRECT_FT.run_batch(limit=2)
        except Exception as exc:
            direct_ft_result = {"ok":False,"error":type(exc).__name__,
                                "created":0,"approved":False,"sent":False}
        commercial_result["direct_customer_first_touch"] = direct_ft_result
        followup_result["existing_contacts_promoted"] = promoted
        RUN_HEARTBEAT.touch("general_task_worker:direct_customer_first_touch")
        if _GTW_DRAIN.bg_holding("crm"): return _gtw_drain_bail("existing_customer_remediation")

        # SECOND PRIORITY: valid old-account contacts and internal identity,
        # country, application research. This remains per-cycle bounded, not
        # throttled by an arbitrary count of tasks already handled today.
        remediation_result = LANJING_EXISTING_REMEDIATION.run_batch(limit=3)
        RUN_HEARTBEAT.touch("general_task_worker:existing_customer_remediation")
        if _GTW_DRAIN.bg_holding("crm"): return _gtw_drain_bail("pool_research")
        pool_result = LANJING_POOL.run_batch()
        RUN_HEARTBEAT.touch("general_task_worker:pool_research")
        pool_result["existing_customer_remediation"] = remediation_result
        pool_result["legacy_referral_contact_sync"] = referral_sync
        pool_result["legacy_saved_contact_sync"] = {"new":card_sync["new"],"sent":False}
        # Evaluate actual output, not merely the number of completed scans.
        # Read-only daily funnel metrics distinguish new mail entities from
        # no-op ticks and provider retries. Never invokes an extra worker.
        import lanjing_dispatch_yield as YIELD
        dispatch_feedback=YIELD.cycle_feedback(
            fit=retained_ai_fit,development=commercial_result,
            promoted=promoted,replacement=replacements,
            cold=commercial_result.get("official_contact_conversion"),
            allocation=capacity)
        stats_conn=get_conn()
        try:
            dispatch_yield=YIELD.snapshot(stats_conn)
        finally:
            stats_conn.close()
    import release_drain as _GTW_DRAIN_TAIL
    if _GTW_DRAIN_TAIL.bg_holding("crm"):
        return {"ok":True,"release_drained":True,"stopped_before":"prospect_v2_and_task_worker",
                "followup":followup_result,"commercial":commercial_result,
                "pool":pool_result,"approved":False,"scheduled":False,"sent":False}
    # The production 4193 login path uses CRM_MULTI_USER_AUTH=0. The V2
    # lane must be called here, after priority retained-customer work,
    # rather than only from the retired multi-user shadow branch.
    prospect_research_v2,prospect_contact_v2=_run_owner_scoped_prospect_v2()
    RUN_HEARTBEAT.touch("general_task_worker:prospect_v2")
    if _GTW_DRAIN_TAIL.bg_holding("crm"):
        return {"ok":True,"release_drained":True,"stopped_before":"task_work_sync",
                "followup":followup_result,"commercial":commercial_result,
                "pool":pool_result,"approved":False,"scheduled":False,"sent":False}
    mode = getattr(TASK_WORK_SYNC, "BACKGROUND_MODE", "shadow")
    opportunity_tasks = None
    existing_customer_growth = None
    if mode == "safe_write":
        # Materialize V3 Opportunity recommendations before the Task Worker takes
        # its queue snapshot. This creates Tasks only; never outboxes or sends.
        conn = get_conn()
        try:
            opportunity_tasks = OTS.reconcile(
                conn, limit=max(20, min(int(_limit or DEFAULT_LIMIT) * 20, 200))
            )
            # Only existing, unblocked accounts with documented blend facts;
            # at most two strictly internal reviews, no contact or outbound.
            existing_customer_growth = RETAINED_GROWTH.reconcile_internal_tasks(
                conn, limit=2
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    else:
        conn = get_conn()
        try:
            opportunity_tasks = OTS.preview(
                conn, limit=max(20, min(int(_limit or DEFAULT_LIMIT) * 20, 200))
            )
            existing_customer_growth = RETAINED_GROWTH.preview_internal_tasks(
                conn, limit=2
            )
        finally:
            conn.close()

    out = _provider_isolated("general_task_safe_write", TASK_WORK_SYNC.run_once)
    RUN_HEARTBEAT.touch("general_task_worker:task_work_sync")
    if out.get("dependency_paused"):
        return out
    draft_out = None
    approval_budget = None
    if mode == "safe_write":
        conn = get_conn()
        try:
            lifecycle = CLS.reconcile_all(conn, actor="lifecycle_worker")
            approval_budget = ABS.snapshot(conn)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

        # Deterministic verification always happens first. A separate Draft pass
        # may then prepare existing-customer follow-ups into awaiting_approval.
        # It never approves, schedules, or sends, and every generator re-checks
        # the approval budget immediately before inserting an outbox row.
        slots = int((approval_budget.get("remaining") or {}).get("total") or 0)
        if slots > 0:
            draft_out = _provider_isolated(
                "general_task_existing_customer_draft",
                lambda: TWS.process_batch(
                    min(GENERAL_DRAFT_LIMIT, slots),
                    mode="draft",
                    draft_scope="existing_customer",
                ),
            )
            if draft_out.get("dependency_paused"):
                return {
                    **draft_out,
                    "lifecycle": lifecycle,
                    "opportunity_tasks": opportunity_tasks,
                }
        else:
            draft_out = {
                "ok": True,
                "mode": "draft",
                "selected": 0,
                "items": [],
                "action": "paused_approval_cap",
                "summary": {
                    "drafts_prepared": 0,
                    "draft_candidates": 0,
                    "would_approve": 0,
                    "would_schedule": 0,
                    "would_send": 0,
                },
            }
    else:
        lifecycle = CLS.preview()
    drafts_prepared = int(((draft_out or {}).get("summary") or {}).get("drafts_prepared") or 0)
    return {
        "ok": True,
        "mode": mode,
        "actionable_dispatch": allocation,
        "adaptive_dispatch_capacity": capacity,
        "dispatch_cycle_feedback": dispatch_feedback,
        "dispatch_daily_yield": dispatch_yield,
        "lanjing_pool_research": pool_result,
        "lanjing_commercial_activation": commercial_result,
        "lanjing_multitouch_followup": followup_result,
        "owner_scoped_prospect_research_v2": prospect_research_v2,
        "owner_scoped_prospect_contact_v2": prospect_contact_v2,
        "result": out,
        "opportunity_tasks": opportunity_tasks,
        "existing_customer_growth": existing_customer_growth,
        "draft_result": draft_out,
        "approval_budget_before_draft": approval_budget,
        "lifecycle": lifecycle,
        "creates_business_writes": mode == "safe_write",
        "creates_external_drafts": drafts_prepared > 0,
        "approves_external_send": False,
        "schedules_external_send": False,
        "sends_external_message": False,
    }


def _step_prospect_worker(limit: int) -> dict:
    """Run only the highest currently executable Prospect priority lane.

    P1 provider recovery may run before Gate Recovery. If no provider retry is
    due but an existing-customer Gate is due, new-prospect work is deferred for
    this cycle so step 7 can service the existing customer first.
    """
    import outreach_conversion_recovery as CONV
    import prospect_discovery_run_service as DISCOVERY
    conn = get_conn()
    try:
        DISCOVERY.repair_cached_navigation_names(conn,limit=10)
        recovered=CONV.restore_paused_initial(conn)
        conn.commit()
        approval_budget = ABS.snapshot(conn)
        has_due_provider_wait_task = bool(
            conn.execute(
                """SELECT 1 FROM tasks
                   WHERE status='open' AND kind='waiting'
                     AND note LIKE '%agent_source=prospect:%:initial-provider-wait%'
                     AND note LIKE '%provider_retryable=1%'
                     AND (due_date IS NULL OR due_date<=?)
                   LIMIT 1""",
                (now_str(),),
            ).fetchone()
        )
    finally:
        conn.close()
    _provider_candidates_unpatched = (
        getattr(CONV.provider_candidates, "__module__", "") == "outreach_conversion_recovery"
    )
    if (
        DAILY_ACQ_STATE.CONTROLLER_ENABLED
        and not has_due_provider_wait_task
        and _provider_candidates_unpatched
    ):
        # Fast-path: when Daily Acquisition owns cold prospects and there are no
        # due initial-provider-wait tasks, queue_snapshot() cannot yield any
        # provider_retry items and prospect_priority() does not inspect
        # counts["contacts"]; skip the expensive 500-candidate queue_snapshot() scan.
        counts = {}
        provider_retry = 0
    else:
        snap = AWS.queue_snapshot(limit=500)
        counts = snap.get("counts") or {}
        conn=get_conn()
        try:
            provider_retry=len(CONV.provider_candidates(conn,snap.get("auto",[])))
        finally:conn.close()
    approval_count = int(approval_budget["counts"]["total"])
    slots = int(approval_budget["remaining"]["total"])

    priority_action,selected_limit,_=prospect_priority(provider_retry=provider_retry,slots=slots,
        limit=max(1,min(int(limit or DEFAULT_LIMIT),20)))
    if priority_action in ("provider_cap","provider_retry"):
        if priority_action=="provider_cap":
            return {
                "ok": True,
                "action": "paused_provider_retry_approval_cap",
                "selected": 0,
                "priority_lane": "P1",
                "provider_retry": provider_retry,
                "approval_count": approval_count,
                "approval_cap": approval_budget["caps"]["total"],
                "approval_budget": approval_budget,
            }
        out = _provider_isolated(
            "prospect_provider_retry",
            lambda: AWS.process_batch(selected_limit, provider_only=True),
        )
        if out.get("dependency_paused"):
            return {**out, "priority_lane": "P1"}
        return {
            "ok": True,
            "action": "provider_retry_priority",
            "priority_lane": "P1",
            "result": out,
            "approval_count": approval_count,
            "approval_cap": approval_budget["caps"]["total"],
            "approval_budget": approval_budget,
        }

    gate = TGRS.preview(
        due_only=True,
        limit=1000,
    )
    due_gate_count = len(CONV.gate_candidates(gate))
    priority_action,_,priority_lane=prospect_priority(provider_retry=0,slots=slots,
        limit=max(1,min(int(limit or DEFAULT_LIMIT),20)),due_gate_count=due_gate_count,
        controller_enabled=DAILY_ACQ_STATE.CONTROLLER_ENABLED,contacts=int(counts.get("contacts") or 0))
    if priority_action=="existing_gate":
        return {
            "ok": True,
            "action": "deferred_for_existing_customer_gate",
            "selected": 0,
            "priority_lane": "P2",
            "due_gate_count": due_gate_count,
            "reason": "existing_customer_gate_recovery_precedes_new_prospect_research",
        }

    if priority_action=="daily_acquisition":
        return {
            "ok": True,
            "action": "deferred_new_prospect_to_daily_acquisition",
            "selected": 0,
            "priority_lane": "P3",
            "reason": (
                "DA-03/05 owns cold Prospect research/promotion/first-touch draft; "
                "provider retry and existing-customer gates stay in the legacy lanes"
            ),
        }

    prospect_raw = _provider_isolated(
        "prospect_agent_worker", AGENT_WORK_SYNC.run_once
    )
    if prospect_raw.get("dependency_paused"):
        return prospect_raw
    out = _require_ok(
        "prospect_worker",
        prospect_raw,
        "Prospect/Agent worker failed",
    )
    return {
        **out,
        "priority_lane": priority_lane,
        "priority_policy": PRIORITY_VERSION,
    }


def _step_gate_recovery(limit: int) -> dict:
    recovery_raw = _provider_isolated(
        "gate_recovery_provider",
        lambda: TGR.process_batch(max(1, min(limit, 20)), mode="execute"),
    )
    if recovery_raw.get("dependency_paused"):
        return recovery_raw
    recovery = _require_ok(
        "gate_recovery",
        recovery_raw,
        "Gate Recovery failed",
    )
    finalization = _require_ok(
        "gate_recovery",
        TGF.process_batch(max(1, min(limit * 2, 40)), mode="execute"),
        "Gate exhausted finalization failed",
    )
    return {
        "ok": True,
        "recovery": recovery,
        "finalization": finalization,
    }


def _step_daily_acquisition(limit: int) -> dict:
    p3_budget = P3_BUDGET.OptionalWorkBudget((
        "qg07_commercial_review",
        "qg09_independent_leads",
        "qg10_third_party_verification",
        "qg12_candidate_conversion",
        "official_category_supply",
        "official_category_parser_repair",
        "cached_official_mailbox",
        "held_contact_cache",
        "held_contact_reassessment",
        "provider_gap_reclassified",
        "provider_gap_homepage",
        "original_page_reassessment",
        "qg13_held_independent_watch",
    ))
    import prospect_first_touch_v3 as FT_V3
    cleanup_conn=get_conn()
    try:
        stale_initial=FT_V3.retire_stale(cleanup_conn,limit=min(20,max(1,limit)))
        cleanup_conn.commit()
    finally:cleanup_conn.close()
    runtime = status()
    raw = _provider_isolated(
        "daily_acquisition_provider_lane",
        lambda: DAILY_ACQ.run_once(limit=max(1, min(limit, 20)), runtime=runtime),
    )
    if raw.get("dependency_paused"):
        return raw
    result = _require_ok(
        "daily_acquisition",
        raw,
        "Daily Acquisition controller failed",
    )
    result["v3_first_touch_stale_actions"]=stale_initial
    RUN_HEARTBEAT.touch("daily_acquisition:controller_done")
    conn = get_conn()
    try:
        supply_alerts = SUPPLY_ALERTS.reconcile(
            conn,
            runtime=status(),
            auto_recover=True,
            daily_result=result,
            defer_source_roi=True,
        )
        conn.commit()
        idle_recovery = IDLE_RECOVERY.reconcile(
            conn, daily_result=result, runtime=status()
        )
        conn.commit()
        supply_history = supply_alerts.get("history") or {
            "phase": "SLO-06",
            "ok": False,
            "error": "history_result_missing",
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    # Consume every available evidence-grounded commercial AI review within
    # this work slice, no arbitrary daily Provider quota. Failures remain
    # isolated from normal CRM reconciliation.
    try:
        commercial_ai=p3_budget.run(
            "qg07_commercial_review", lambda: QG07_AI.run_once(limit=4)
        )
    except Exception as exc:
        commercial_ai={"ok":False,"degraded":True,
                       "error":str(exc)[:250],"no_outbound":True}
    # QG09 has its own cooldown/limits and must work even when the two-pass
    # official website research budget is exhausted. Search snippets are
    # recorded ONLY as unverified third-party leads, never import proof.
    try:
        external_leads=p3_budget.run(
            "qg09_independent_leads", lambda: QG09.run_once(limit=2)
        )
    except Exception as exc:
        external_leads={"ok":False,"degraded":True,
                        "error":str(exc)[:250],"no_outbound":True}
    # Fetch at most two third-party public pages per cycle; preserve original
    # URL and distinguish verified *page existence* from a customs shipment.
    try:
        third_party_checks=p3_budget.run(
            "qg10_third_party_verification", lambda: QG10.run_once(limit=2)
        )
    except Exception as exc:
        third_party_checks={"ok":False,"degraded":True,
                            "error":str(exc)[:250],"no_outbound":True}
    # QG-12 examines cached original official pages, with no extra website
    # research attempts and no automatic release of on_hold candidates.
    try:
        candidate_conversion=p3_budget.run(
            "qg12_candidate_conversion", lambda: QG12.run_once(limit=3)
        )
    except Exception as exc:
        candidate_conversion={"ok":False,"degraded":True,
                              "error":str(exc)[:250],"no_outbound":True}
    # One bounded, NEW first-party product URL, only for candidates that have
    # already passed identity, country, buyer-fit and official-contact gates.
    # It neither resets the two-attempt contact budget nor releases holds.
    try:
        official_category_supply=p3_budget.run(
            "official_category_supply", lambda: CATEGORY_SUPPLY.run_once(limit=1)
        )
    except Exception as exc:
        official_category_supply={"ok":False,"degraded":True,
                                  "error":str(exc)[:250],"no_outbound":True}
    # Narrow compatibility recovery for search-parser runs that fetched ZERO
    # official pages; original attempts are retained and repair is audited.
    try:
        official_category_parser_repair=p3_budget.run(
            "official_category_parser_repair",
            lambda: CATEGORY_SUPPLY.recover_zero_fetch_parser_failures(limit=1),
        )
    except Exception as exc:
        official_category_parser_repair={"ok":False,"degraded":True,
                                         "error":str(exc)[:250],"no_outbound":True}
    # Parse previously saved official original company pages *before* contact
    # verification; only new, unaccepted functional mailbox candidates are
    # stored. No new web request, AI call, hold release or outbound action.
    try:
        cached_official_mailbox=p3_budget.run(
            "cached_official_mailbox", lambda: CACHED_OFFICIAL_MAILBOX.run_once(limit=1)
        )
    except Exception as exc:
        cached_official_mailbox={"ok":False,"degraded":True,
                                 "error":str(exc)[:250],"no_outbound":True}
    # Reuse exact, already-fetched company page and contact evidence for held
    # buyers, without a website/Provider request or release of their hold.
    try:
        held_contact_cache=p3_budget.run(
            "held_contact_cache", lambda: HELD_CONTACT_CACHE.run_once(limit=1)
        )
    except Exception as exc:
        held_contact_cache={"ok":False,"degraded":True,
                            "error":str(exc)[:250],"no_outbound":True}
    # Newly accepted official contacts must not languish in a 30-day
    # 'no verified contact' hold. Only material, later-in-time exact company
    # original-page evidence can remove this specific hold; other holds,
    # outbound authorization and research limits remain unchanged.
    try:
        held_contact_reassessment=p3_budget.run(
            "held_contact_reassessment",
            lambda: HELD_CONTACT_REASSESS.run_once(limit=2),
        )
    except Exception as exc:
        held_contact_reassessment={"ok":False,"degraded":True,
                                   "error":str(exc)[:250],"no_outbound":True}
    # Missing original company copy is an evidence gap, not a model outage.
    # Reclassify legacy holds without unholding; probe at most one first-party
    # HTTPS homepage using a separate 30-day/2-per-day budget, no Provider.
    try:
        provider_gap_reclassified=p3_budget.run(
            "provider_gap_reclassified", lambda: PROVIDER_GAP.reconcile(limit=8)
        )
    except Exception as exc:
        provider_gap_reclassified={"ok":False,"degraded":True,
                                   "error":str(exc)[:250],"no_outbound":True}
    try:
        provider_gap_homepage=p3_budget.run(
            "provider_gap_homepage", lambda: PROVIDER_GAP.probe(limit=1)
        )
    except Exception as exc:
        provider_gap_homepage={"ok":False,"degraded":True,
                               "error":str(exc)[:250],"no_outbound":True}
    # A later verified, exact first-party original page can resolve a missing-
    # original-only hold without new queries. It does not reset budgets.
    try:
        original_page_reassessment=p3_budget.run(
            "original_page_reassessment",
            lambda: PROVIDER_GAP.reassess_new_original(limit=1),
        )
    except Exception as exc:
        original_page_reassessment={"ok":False,"degraded":True,
                                    "error":str(exc)[:250],"no_outbound":True}
    # Search new independent hints for held buyers without reopening a hold.
    try:
        held_independent_watch=p3_budget.run(
            "qg13_held_independent_watch", lambda: QG13.run_once(limit=2)
        )
    except Exception as exc:
        held_independent_watch={"ok":False,"degraded":True,
                                "error":str(exc)[:250],"no_outbound":True}
    # Recover approval drafts after *human* category promotion only. This
    # never approves, schedules, sends, or creates a CRM customer.
    try:
        category_first_touch=CATEGORY_FIRST_TOUCH.run_once(limit=2)
    except Exception as exc:
        category_first_touch={"ok":False,"degraded":True,
                              "error":str(exc)[:250],"no_send":True}
    # Read-only typed evidence-gap distribution: informs monitoring and
    # the external hint priority router, never writes candidate state.
    try:
        gap_conn=get_conn()
        try:
            held_gap_routes=HELD_GAP.report(gap_conn)
        finally:
            gap_conn.close()
    except Exception as exc:
        held_gap_routes={"status":"unavailable","error":str(exc)[:160],
                         "no_outbound":True}
    if (supply_alerts.get("source_roi_observation") or {}).get("deferred")=="separate_background_snapshot":
        try:
            supply_alerts["source_roi_observation"]=SUPPLY_ALERTS.SOURCE_ROI_OBSERVATION.capture_background(
                business_date=str(supply_alerts.get("business_date") or now_str()[:10]))
        except Exception as exc:
            supply_alerts["source_roi_observation"]={"available":False,"error":f"{type(exc).__name__}: {exc}"[:250]}
    return {**result, "supply_alerts": supply_alerts,
            "supply_history": supply_history,
            "idle_recovery": idle_recovery,
            "p3_budget": p3_budget.summary(),
            "qg07_auto_commercial_review":commercial_ai,
            "qg09_independent_leads":external_leads,
            "qg10_third_party_verification":third_party_checks,
            "qg12_candidate_conversion":candidate_conversion,
            "official_category_supply":official_category_supply,
            "official_category_parser_repair":official_category_parser_repair,
            "held_contact_cache":held_contact_cache,
            "held_contact_reassessment":held_contact_reassessment,
            "held_gap_routes":held_gap_routes,
            "cached_official_mailbox":cached_official_mailbox,
            "provider_gap_reclassified":provider_gap_reclassified,
            "provider_gap_homepage":provider_gap_homepage,
            "original_page_reassessment":original_page_reassessment,
            "qg13_held_independent_watch":held_independent_watch,
            "category_first_touch":category_first_touch}


def _step_notification_cleanup(_limit: int) -> dict:
    cleaned = _require_ok(
        "notification_cleanup",
        NOTIFICATION_RECOVERY.reconcile(dry_run=False, limit=500),
        "notification recovery cleanup failed",
    )
    conn = get_conn()
    try:
        incidents = SCHEDULER_INCIDENTS.reconcile(conn)
        import sqlite_performance_monitor as DB_METRICS
        performance=DB_METRICS.reconcile_notifications(conn)
        import dispatch_dependency_state as DEP
        repeats=DEP.repeat_incidents(conn)
        import outreach_conversion_recovery as CONV
        zero_yield=CONV.zero_yield_alerts(conn)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    import email_ai_provider as NATIVE_AUDIT
    native_audits=NATIVE_AUDIT.flush_native_provider_audits(limit=20)
    return {**cleaned, "scheduler_incidents": incidents,"dispatch_repeat_incidents":repeats,"account_zero_yield":zero_yield,"database_performance":performance,"native_audit_replay":native_audits}


def _step_recalculate_today(_limit: int) -> dict:
    out = TWS.task_work_overview(limit=8)
    conn = get_conn()
    try:
        funnel = LANJING_FUNNEL.snapshot(conn)
        # Reassess general-mailbox approval drafts without changing approval
        # records or consuming research attempts every orchestrator tick.
        import lanjing_generic_recipient_review as GENERIC_REVIEW
        generic_review = GENERIC_REVIEW.scan_pending(conn, limit=120)
        weekly_calibration = None
        if (
            os.environ.get("CRM_OUTREACH_WEEKLY_CALIBRATION_ENABLED") == "1"
            and os.environ.get("CRM_TEST_MODE") != "1"
        ):
            try:
                import outreach_weekly_calibration as WEEKLY_CAL
                weekly_calibration = WEEKLY_CAL.maybe_run_weekly(conn)
            except Exception as _cal_exc:
                weekly_calibration = {"ok": False, "error": type(_cal_exc).__name__}
        market_radar_sync = None
        if (
            os.environ.get("CRM_MARKET_RADAR_SYNC_ENABLED", "1") == "1"
            and os.environ.get("CRM_TEST_MODE") != "1"
        ):
            try:
                import market_radar_service as MARKET_RADAR
                market_radar_sync = MARKET_RADAR.maybe_sync_scheduled(conn)
            except Exception as _mr_exc:
                import logging as _logging
                _logging.getLogger("crm.market_radar").warning(
                    "orchestrator scheduled market_radar sync failed: %s", _mr_exc
                )
                market_radar_sync = {"ok": False, "error": type(_mr_exc).__name__}
    finally:
        conn.close()
    return {
        "ok": True,
        "read_only": True,
        "counts": out.get("counts") or {},
        "today": out,
        "outreach_funnel": funnel,
        "generic_mailbox_review": generic_review,
        "weekly_calibration": weekly_calibration,
        "market_radar_sync": market_radar_sync,
    }


_STEP_FUNCS: dict[str, Callable[[int], dict]] = {
    "inbound_sync": _step_inbound_sync,
    "bounce_sync": _step_bounce_sync,
    "whatsapp_inbound_sync": _step_whatsapp_inbound_sync,
    "commercial_progress_projector": _step_commercial_progress_projector,
    "resolve_stale_drafts": _step_resolve_stale_drafts,
    "intake_research": _step_intake_research,
    "general_task_worker": _step_general_task_worker,
    "prospect_worker": _step_prospect_worker,
    "gate_recovery": _step_gate_recovery,
    "daily_acquisition": _step_daily_acquisition,
    "notification_cleanup": _step_notification_cleanup,
    "recalculate_today": _step_recalculate_today,
}


def _create_run(conn, *, limit: int, requested_by: str) -> tuple[str, str | None]:
    recovered_stale_run_id = _recover_stale_running_run(conn)
    run_id = IdGen(
        conn, "worker_orchestrator_runs", "ORC", width=6
    ).next()
    now = now_str()
    try:
        CHECKPOINTS.CREATE_RUN.execute(conn,id=run_id,limit=limit,actor=requested_by,stamp=now)
        conn.commit()
    except sqlite3.IntegrityError as exc:
        conn.rollback()
        raise OrchestratorBusyError(
            "orchestrator DB run guard rejected concurrent run"
        ) from exc
    return run_id, recovered_stale_run_id


def _step_start(conn, run_id: str, index: int, name: str) -> str:
    sid = f"{run_id}:{index:02d}"
    now = now_str()
    CHECKPOINTS.START.execute(conn,id=sid,run=run_id,idx=index,name=name,stamp=now)
    conn.execute(
        "UPDATE worker_orchestrator_runs SET updated_at=? WHERE id=? AND status='running'",
        (now, run_id),
    )
    conn.commit()
    RUN_HEARTBEAT.mark_updated(f"step_start:{name}", run_id=run_id, stamp=now)
    return sid


def _step_finish(
    conn,
    sid: str,
    *,
    status_value: str,
    duration_ms: int,
    result: dict | None = None,
    error: str | None = None,
) -> None:
    step = conn.execute("SELECT step_name FROM worker_orchestrator_steps WHERE id=?", (sid,)).fetchone()
    raw_result = _json(result or {})
    if step:
        raw_result = LOG_CODEC.encode_step(step[0], raw_result)
    CHECKPOINTS.FINISH.execute(conn,status=status_value,finished=now_str(),duration=int(duration_ms),
        result=raw_result,error=error,updated=now_str(),id=sid)
    conn.commit()


def _insert_skipped(
    conn, run_id: str, start_index: int, *, reason: str,
) -> None:
    now = now_str()
    for index, name in enumerate(STEP_ORDER, 1):
        if index < start_index:
            continue
        sid = f"{run_id}:{index:02d}"
        CHECKPOINTS.SKIP.execute(conn,id=sid,run=run_id,idx=index,name=name,stamp=now,reason=reason)
    conn.commit()


def _dependency_pause_notice_key(step_name: str, dependency: str) -> str:
    return f"orchestrator-dependency-paused:{step_name}:{dependency}"


def _persist_dependency_pause(conn, *, run_id: str, step_name: str, result: dict) -> dict:
    dependency = str(result.get("dependency") or "external_dependency")
    return NS.upsert_notification(
        conn,
        dedupe_key=_dependency_pause_notice_key(step_name, dependency),
        kind="orchestrator_dependency_paused",
        severity="warning",
        title=f"{step_name} 依赖暂不可用，已隔离本 lane",
        body=(
            f"运行 {run_id} 的 {step_name} 因 {dependency} 暂不可用而暂停："
            f"{result.get('error') or result.get('operation') or 'dependency unavailable'}。"
            "其他不依赖该服务的 Orchestrator 步骤继续执行；不会自动批准、排程或发送。"
        ),
    )


def _resolve_dependency_pause_notices(conn, step_name: str) -> int:
    return NS.resolve_notifications_by_prefix(
        conn, f"orchestrator-dependency-paused:{step_name}:"
    )


def _orchestrator_failure_notice_key(step_name: str) -> str:
    return f"orchestrator-step-fatal:{step_name}"


def _persist_orchestrator_step_failure(
    conn, *, run_id: str, step_name: str, error: str,
) -> dict:
    titles = {
        "inbound_sync": "CRM / Email MCP 同步失败",
        "bounce_sync": "Email 退信同步失败",
        "whatsapp_inbound_sync": "WhatsApp Bridge 同步失败",
        "commercial_progress_projector": "商业进展投影失败",
        "resolve_stale_drafts": "发送 / 回复安全对账失败",
        "intake_research": "新接入客户官网背调失败",
        "general_task_worker": "General Task Worker 执行失败",
        "prospect_worker": "Prospect Worker 执行失败",
        "gate_recovery": "Gate Recovery 执行失败",
        "notification_cleanup": "Notification Cleanup 执行失败",
        "recalculate_today": "Today 工作台重算失败",
    }
    return NS.upsert_notification(
        conn,
        dedupe_key=_orchestrator_failure_notice_key(step_name),
        kind="orchestrator_step_fatal",
        severity="error",
        title=titles.get(step_name, f"Orchestrator 步骤失败：{step_name}"),
        body=(
            f"运行 {run_id} 在步骤 {step_name} 失败：{error}。"
            "Orchestrator 已 fail-closed，依赖故障的业务停止；仅经过独立安全核验的隔离流程可继续，详见本轮步骤日志；"
            "不会自动批准、排程或发送。"
        ),
    )


def _resolve_orchestrator_step_failure(conn, step_name: str) -> bool:
    return NS.resolve_notification(
        conn, _orchestrator_failure_notice_key(step_name)
    )


def partial_failures(result):
    from ai_mail_validation_log import safe
    failures=[]
    if result.get("action")=="degraded" and result.get("error"):
        failures.append({"path":"degraded","error":safe(result["error"],200)})
    for k,v in result.items():
        if isinstance(v,dict) and v.get("ok") is False and v.get("error") and not v.get("dependency_paused"):
            failures.append({"path":k,"error":safe(v.get("error_detail") or v["error"],200)})
    return failures


def run_once(
    *,
    limit: int = DEFAULT_LIMIT,
    requested_by: str = "web",
) -> dict[str, Any]:
    """Run one ordered execute cycle with fail-closed step checkpoints."""
    cap = max(1, min(int(limit or DEFAULT_LIMIT), 20))
    if not _RUN_LOCK.acquire(blocking=False):
        return {
            "ok": False,
            "busy": True,
            "version": ORCHESTRATOR_VERSION,
            "error": "orchestrator_run_in_progress",
        }

    try:
        conn = get_conn()
    except BaseException:
        _RUN_LOCK.release()
        raise
    run_id = None
    recovered_stale_run_id = None
    results: list[dict[str, Any]] = []
    try:
        try:
            run_id, recovered_stale_run_id = _create_run(
                conn, limit=cap, requested_by=str(requested_by or "web")
            )
            RUN_HEARTBEAT.begin_run(run_id)
        except OrchestratorBusyError as exc:
            return {
                "ok": False,
                "busy": True,
                "version": ORCHESTRATOR_VERSION,
                "error": str(exc),
            }
        import release_drain as DRAIN
        for index, name in enumerate(STEP_ORDER, 1):
            if DRAIN.holding("crm"):
                # Finish the preceding durable step, not the entire cycle.
                # Remaining tasks keep their original due dates/status.
                _insert_skipped(conn,run_id,index,reason="release_drain")
                partial=[{"step":x["name"],**f} for x in results for f in x.get("partial_failures",[])]
                completed=sum(x["status"]=="completed" for x in results)
                payload={"ok":not partial,"run_id":run_id,"version":ORCHESTRATOR_VERSION,
                    "outcome":"partial_failure" if partial else "completed","partial_failures":partial,
                    "release_drained":True,"completed_steps":completed,"steps":results,
                    "recovered_stale_run_id":recovered_stale_run_id,
                    "approved":False,"scheduled":False,"sent":False}
                conn.execute("""UPDATE worker_orchestrator_runs
                    SET status=?,finished_at=?,completed_steps=?,error=?,
                    stopped_after=?,result_json=?,updated_at=? WHERE id=?""",
                    ("failed" if partial else "completed",now_str(),completed,
                     "partial_failure:"+",".join(x["step"]+"/"+x["path"] for x in partial)[:400] if partial else None,
                     STEP_ORDER[index-2] if index>1 else None,
                     LOG_CODEC.encode(conn, run_id, payload),now_str(),run_id))
                conn.commit()
                return payload
            sid = _step_start(conn, run_id, index, name)
            started = time.monotonic()
            try:
                # Each durable checkpoint is committed before invoking a
                # step that may use AI, IMAP, or another external service.
                SQLITE.require_no_transaction(conn)
                with SV.audit_scope(
                    run_id=run_id,
                    evidence={
                        "orchestrator_step": name,
                        "orchestrator_step_index": index,
                    },
                ):
                    if (
                        str(requested_by or "") == "orchestrator_background"
                        and not RUNTIME_CONTROL.automation_enabled()
                        and name not in PAUSED_BACKGROUND_ALLOWED_STEPS
                    ):
                        result = RUNTIME_CONTROL.paused_result(
                            source=f"orchestrator:{name}"
                        )
                    else:
                        result = _STEP_FUNCS[name](cap)
                if result.get("ok") is False:
                    raise OrchestratorStepError(
                        name,
                        str(result.get("error") or f"{name} failed"),
                        result,
                    )
                duration = int((time.monotonic() - started) * 1000)
                partial=partial_failures(result)
                step_state="failed" if partial else "completed"
                stored_result = LOG_CODEC.prepare_step_result_for_storage(name, result, conn=conn)
                _step_finish(
                    conn,
                    sid,
                    status_value=step_state,
                    duration_ms=duration,
                    result=stored_result,
                    error="partial_failure:"+",".join(x["path"] for x in partial) if partial else None,
                )
                results.append({
                    "index": index,
                    "name": name,
                    "status": "partial_failure" if partial else "completed",
                    "partial_failures":partial,
                    "duration_ms": duration,
                    "result": stored_result,
                })
                step_done_at = now_str()
                conn.execute(
                    """UPDATE worker_orchestrator_runs
                       SET completed_steps=?,updated_at=? WHERE id=?""",
                    (index, step_done_at, run_id),
                )
                RUN_HEARTBEAT.mark_updated(
                    f"step_done:{name}", run_id=run_id, stamp=step_done_at
                )
                if partial:
                    NS.upsert_notification(conn,dedupe_key="orchestrator-partial:"+name,kind="orchestrator_step_fatal",
                        severity="warning",title="调度子步骤部分失败："+name,
                        body=f"{run_id}: "+", ".join(x["path"]+" "+x["error"] for x in partial)[:600]+"；独立步骤继续执行，未批准或发送。")
                else:
                    NS.resolve_notification(conn,"orchestrator-partial:"+name)
                    _resolve_orchestrator_step_failure(conn, name)
                if result.get("dependency_paused"):
                    _persist_dependency_pause(
                        conn, run_id=run_id, step_name=name, result=result
                    )
                else:
                    _resolve_dependency_pause_notices(conn, name)
                conn.commit()
            except Exception as exc:
                duration = int((time.monotonic() - started) * 1000)
                failure_result = (
                    exc.result if isinstance(exc, OrchestratorStepError) else {}
                )
                _step_finish(
                    conn,
                    sid,
                    status_value="failed",
                    duration_ms=duration,
                    result=failure_result,
                    error=str(exc),
                )
                results.append({
                    "index": index,
                    "name": name,
                    "status": "failed",
                    "duration_ms": duration,
                    "error": str(exc),
                    "result": failure_result,
                })
                # A failed inbox still blocks every commercial lane. Only
                # independently bounded new-customer evidence collection may
                # continue on a scheduled CRM background cycle.
                isolated = None if DRAIN.holding("crm") else _isolated_intake_evidence_after_inbound_failure(
                    conn, run_id=run_id, failed_index=index,
                    failed_name=name, limit=cap,
                    requested_by=str(requested_by or "web"))
                if isolated is not None:
                    results.append(isolated)
                scoped=_isolated_first_touch_after_inbound_failure(
                    conn,run_id=run_id,failed_index=index,failed_name=name,
                    failure_result=failure_result,requested_by=str(requested_by or "web"))
                if scoped is not None:
                    results.append(scoped)
                _insert_skipped(
                    conn,
                    run_id,
                    index + 1,
                    reason=f"fail_closed_after:{name}",
                )
                _persist_orchestrator_step_failure(
                    conn,
                    run_id=run_id,
                    step_name=name,
                    error=str(exc),
                )
                payload = {
                    "ok": False,
                    "run_id": run_id,
                    "version": ORCHESTRATOR_VERSION,
                    "stopped_after": name,
                    "completed_steps":sum(x["status"]=="completed" for x in results),
                    "steps": results,
                    "recovered_stale_run_id": recovered_stale_run_id,
                    "approved": False,
                    "scheduled": False,
                    "sent": False,
                }
                conn.execute(
                    """UPDATE worker_orchestrator_runs
                       SET status='failed',finished_at=?,stopped_after=?,
                           completed_steps=?,error=?,result_json=?,updated_at=?
                       WHERE id=?""",
                    (
                        now_str(),
                        name,
                        payload["completed_steps"],
                        str(exc),
                        LOG_CODEC.encode(conn, run_id, payload),
                        now_str(),
                        run_id,
                    ),
                )
                conn.commit()
                return payload

        partial=[{"step":x["name"],**f} for x in results for f in x.get("partial_failures",[])]
        payload = {
            "ok": not partial,
            "outcome":"partial_failure" if partial else "completed",
            "partial_failures":partial,
            "run_id": run_id,
            "version": ORCHESTRATOR_VERSION,
            "completed_steps": sum(x["status"]=="completed" for x in results),
            "steps": results,
            "recovered_stale_run_id": recovered_stale_run_id,
            "approved": False,
            "scheduled": False,
            "sent": False,
        }
        conn.execute(
            """UPDATE worker_orchestrator_runs
               SET status=?,finished_at=?,completed_steps=?,error=?,
                   result_json=?,updated_at=?
               WHERE id=?""",
            (
                "failed" if partial else "completed",
                now_str(),
                payload["completed_steps"],
                "partial_failure:"+",".join(x["step"]+"/"+x["path"] for x in partial)[:400] if partial else None,
                LOG_CODEC.encode(conn, run_id, payload),
                now_str(),
                run_id,
            ),
        )
        conn.commit()
        return payload
    finally:
        RUN_HEARTBEAT.end_run(run_id)
        try:
            conn.close()
        finally:
            _RUN_LOCK.release()


def recent_runs(*, limit: int = 20, include_details: bool = True) -> dict[str, Any]:
    conn = get_conn()
    try:
        cap = max(1, min(int(limit or 20), 100))
        if not include_details:
            rows = [dict(r) for r in conn.execute(
                """SELECT id,mode,status,requested_limit,requested_by,started_at,
                          finished_at,completed_steps,stopped_after,error,created_at,updated_at
                   FROM worker_orchestrator_runs
                   ORDER BY started_at DESC,id DESC LIMIT ?""", (cap,))]
            return {"ok": True, "items": rows, "count": len(rows), "details": False}
        rows = [
            dict(r) for r in conn.execute(
                """SELECT * FROM worker_orchestrator_runs
                   ORDER BY started_at DESC,id DESC LIMIT ?""", (cap,))
        ]
        for row in rows:
            try:
                payload = LOG_CODEC.decode(conn, row["id"], row.get("result_json"))
                row["display_status"] = payload.get("outcome") or row["status"]
                row["result_json"] = _json(payload)
            except (ValueError, TypeError):
                row["display_status"] = row["status"]
                row["result_integrity_error"] = True
            row["steps"] = [
                dict(x) for x in conn.execute(
                    """SELECT * FROM worker_orchestrator_steps
                       WHERE run_id=? ORDER BY step_index""",
                    (row["id"],),
                )
            ]
            for step in row["steps"]:
                step["result_json"] = LOG_CODEC.decode_step(step["step_name"], step["result_json"], conn=conn)
        return {"ok": True, "items": rows, "count": len(rows)}
    finally:
        conn.close()


def _paused_passive_sync_once() -> dict[str, Any]:
    """Keep inbound/result evidence fresh while proactive automation is paused."""
    results: dict[str, Any] = {"ok": True, "paused": True, "mode": "passive_sync_only"}
    steps = (
        ("email_transport", EMAIL_RESULT_SYNC.sync_all),
        ("email_inbound",lambda: _signed_cutover_inbound_preflight("replies")
         or EMAIL_REPLY_SYNC.sync_once(limit=max(1,min(DEFAULT_LIMIT*4,50)))),
        ("email_bounce",lambda: _signed_cutover_inbound_preflight("bounces")
         or EMAIL_BOUNCE_SYNC.sync_once(limit=max(1,min(DEFAULT_LIMIT*4,50)))),
        ("whatsapp_transport", WHATSAPP_RESULT_SYNC.sync_all),
        ("whatsapp_inbound", lambda: WHS.sync_known_inbound(limit=max(1, min(DEFAULT_LIMIT * 6, 30)), history_limit=120)),
    )
    for name, fn in steps:
        try:
            results[name] = fn()
            if isinstance(results[name],dict) and results[name].get("ok") is False:
                results["ok"] = False
        except Exception as exc:
            results[name] = {"ok": False, "error": str(exc)[:500]}
            results["ok"] = False
    return results


def _background_loop() -> None:
    import release_drain as DRAIN
    # Give FastAPI startup/reconciliation a short head start.
    if _stop.wait(30.0):
        return
    next_run_at = time.time()
    next_passive_sync_at = time.time()
    lifecycle_preview = LOG_LIFECYCLE.DailyPreview()
    resume_pending = False
    resume_grace_applied = False
    while not _stop.is_set():
        if DRAIN.bg_holding("crm"):
            if _stop.wait(2.0):break
            continue
        now = time.time()
        if not RUNTIME_CONTROL.automation_enabled():
            # Operator pause: keep passive inbound evidence fresh but create no
            # active Orchestrator run / Agent business log.
            resume_pending = False
            resume_grace_applied = False
            _resume_update(pending=False, last_error=None)
            if now >= next_passive_sync_at:
                try:
                    DRAIN.run("crm",_paused_passive_sync_once)
                except Exception as exc:
                    print("[worker-orchestrator paused-passive-sync]", exc)
                next_passive_sync_at = time.time() + INTERVAL_SECONDS
            if _stop.wait(min(RESUME_POLL_SECONDS, 30.0)):
                break
            continue

        if resume_pending:
            if not resume_grace_applied:
                if _stop.wait(RESUME_GRACE_SECONDS):
                    break
                resume_grace_applied = True
            readiness = DRAIN.run("crm",_resume_readiness_once)
            if not readiness.get("ok"):
                if _stop.wait(RESUME_RETRY_SECONDS):
                    break
                continue
            try:
                DRAIN.run("crm",run_once,
                    limit=DEFAULT_LIMIT,
                    requested_by="orchestrator_background",
                )
            except Exception as exc:
                print("[worker-orchestrator resume]", exc)
            _resume_update(
                pending=False,
                last_recovered_at=now_str(),
                last_error=None,
            )
            resume_pending = False
            resume_grace_applied = False
            next_run_at = time.time() + INTERVAL_SECONDS
            continue

        if now >= next_run_at:
            try:
                inventory = DRAIN.run("crm", lifecycle_preview.maybe_run, LOG_LIFECYCLE.open_preview_connection)
                if inventory is not None and inventory.get("mode") == "read_only":
                    print("[worker-log-lifecycle-preview]", _json(inventory), flush=True)
            except Exception as exc:
                print("[worker-log-lifecycle-preview]", type(exc).__name__, flush=True)
            try:
                DRAIN.run("crm",run_once,
                    limit=DEFAULT_LIMIT,
                    requested_by="orchestrator_background",
                )
            except Exception as exc:
                print("[worker-orchestrator]", exc)
            next_run_at = time.time() + INTERVAL_SECONDS
            continue

        wait_for = min(
            RESUME_POLL_SECONDS,
            max(0.0, next_run_at - now),
        )
        wait_started = time.time()
        if _stop.wait(wait_for):
            break
        actual_elapsed = max(0.0, time.time() - wait_started)
        if _resume_gap_detected(wait_for, actual_elapsed):
            resume_pending = True
            resume_grace_applied = False
            _resume_update(
                pending=True,
                last_detected_at=now_str(),
                last_gap_seconds=round(actual_elapsed, 3),
                readiness_attempts=0,
                last_readiness_at=None,
                last_error=None,
            )


def start() -> dict[str, Any]:
    """Start the unified scheduler only when explicitly enabled.

    App startup is responsible for not starting overlapping legacy workers.
    This function refuses to create a second scheduler thread.
    """
    global _thread
    if not BACKGROUND_ENABLED:
        return {"started": False, "reason": "disabled"}
    if _thread and _thread.is_alive():
        return {"started": False, "reason": "already_running"}
    recovered = recover_orphaned_runs_on_startup()
    _stop.clear()
    _thread = threading.Thread(
        target=_background_loop,
        daemon=True,
        name="crm-worker-orchestrator",
    )
    _thread.start()
    return {
        "started": True,
        "interval_seconds": INTERVAL_SECONDS,
        "recovered_orphaned_run_ids": recovered,
    }


def stop() -> None:
    _stop.set()
    thread = _thread
    if thread and thread.is_alive():
        thread.join(timeout=3)
