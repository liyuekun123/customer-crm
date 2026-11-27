"""Independent supervisor for the unified CRM Worker Orchestrator.

This thread is intentionally separate from worker_orchestrator_service.  It may
restart a dead/stale scheduler, but it never bypasses approval/scheduling/send
gates and never starts a second orchestrator while a run lock is busy.
"""
from __future__ import annotations

import datetime
import os
import threading
from typing import Any

from db import get_conn, now_str
import notification_service as NS
import crm_runtime_control as RUNTIME_CONTROL
import worker_orchestrator_service as ORC


VERSION = "orchestrator-supervisor-v1"
CHECK_INTERVAL_SECONDS = max(
    10, min(300, int(os.environ.get("CRM_ORCHESTRATOR_SUPERVISOR_INTERVAL_SECONDS", "30")))
)
STARTUP_GRACE_SECONDS = max(
    30, min(300, int(os.environ.get("CRM_ORCHESTRATOR_SUPERVISOR_STARTUP_GRACE_SECONDS", "75")))
)
STALE_AFTER_SECONDS = max(
    ORC.INTERVAL_SECONDS * 2 + 120,
    int(os.environ.get("CRM_ORCHESTRATOR_SUPERVISOR_STALE_SECONDS", "1320")),
)
CONSECUTIVE_FAILURE_ALERT = max(
    2, min(10, int(os.environ.get("CRM_ORCHESTRATOR_SUPERVISOR_FAILURE_THRESHOLD", "3")))
)

_stop = threading.Event()
_thread: threading.Thread | None = None
_state_lock = threading.Lock()
_state: dict[str, Any] = {
    "running": False,
    "checked_at": None,
    "health": "starting",
    "last_action": None,
    "last_error": None,
    "auto_recoveries": 0,
    "last_recovered_at": None,
}


def _dt(value: str | None) -> datetime.datetime | None:
    if not value:
        return None
    try:
        return datetime.datetime.fromisoformat(str(value)[:19])
    except (TypeError, ValueError):
        return None


def _set(**fields: Any) -> None:
    with _state_lock:
        _state.update(fields)


def status() -> dict[str, Any]:
    with _state_lock:
        state = dict(_state)
    return {
        "version": VERSION,
        "enabled": bool(ORC.BACKGROUND_ENABLED),
        "thread_running": bool(_thread and _thread.is_alive()),
        "check_interval_seconds": CHECK_INTERVAL_SECONDS,
        "startup_grace_seconds": STARTUP_GRACE_SECONDS,
        "stale_after_seconds": STALE_AFTER_SECONDS,
        "failure_threshold": CONSECUTIVE_FAILURE_ALERT,
        **state,
    }


def _background_rows(conn, limit: int = 10) -> list[dict]:
    return [
        dict(r) for r in conn.execute(
            """SELECT id,status,started_at,finished_at,completed_steps,stopped_after,error
               FROM worker_orchestrator_runs
               WHERE requested_by='orchestrator_background'
               ORDER BY started_at DESC,id DESC LIMIT ?""",
            (max(1, min(int(limit), 50)),),
        )
    ]


def inspect(*, conn=None, now: datetime.datetime | None = None) -> dict[str, Any]:
    own = conn is None
    conn = conn or get_conn()
    now = now or datetime.datetime.now()
    try:
        runtime = ORC.status()
        rows = _background_rows(conn, limit=max(10, CONSECUTIVE_FAILURE_ALERT + 2))
        latest = rows[0] if rows else None
        latest_at = _dt((latest or {}).get("started_at"))
        latest_age = (
            max(0.0, (now - latest_at).total_seconds())
            if latest_at else None
        )
        consecutive_failures = 0
        for row in rows:
            if row.get("status") == "failed":
                consecutive_failures += 1
            else:
                break
        stale = bool(
            runtime.get("background_enabled")
            and latest_age is not None
            and latest_age > STALE_AFTER_SECONDS
        )
        no_runs = bool(runtime.get("background_enabled") and not rows)
        return {
            "runtime": runtime,
            "latest": latest,
            "latest_age_seconds": round(latest_age, 1) if latest_age is not None else None,
            "stale": stale,
            "no_runs": no_runs,
            "consecutive_failures": consecutive_failures,
            "run_lock_busy": bool(runtime.get("run_lock_busy")),
        }
    finally:
        if own:
            conn.close()


def _notice(conn, *, key: str, kind: str, severity: str, title: str, body: str) -> dict:
    return NS.upsert_notification(
        conn,
        dedupe_key=key,
        kind=kind,
        severity=severity,
        title=title,
        body=body,
    )


def _resolved(conn, key: str) -> None:
    NS.resolve_notification(conn, key)


def _record_recovery(conn, body: str) -> None:
    _notice(
        conn,
        key="orchestrator-supervisor:auto-recovered",
        kind="orchestrator_auto_recovered",
        severity="warning",
        title="CRM 自动维护已自动恢复",
        body=body,
    )
    with _state_lock:
        recoveries = int(_state.get("auto_recoveries") or 0) + 1
    _set(
        auto_recoveries=recoveries,
        last_recovered_at=now_str(),
        last_action="auto_recovered",
        last_error=None,
    )


def check_once() -> dict[str, Any]:
    conn = get_conn()
    try:
        snap = inspect(conn=conn)
        runtime = snap["runtime"]
        if not RUNTIME_CONTROL.automation_enabled():
            for key in (
                "orchestrator-supervisor:thread-down",
                "orchestrator-supervisor:stale",
                "orchestrator-supervisor:consecutive-failures",
            ):
                _resolved(conn, key)
            conn.commit()
            _set(
                checked_at=now_str(), health="paused_by_operator",
                last_action="paused_by_operator", last_error=None,
            )
            return {"ok": True, "health": "paused_by_operator", "paused": True, **snap}
        if not runtime.get("background_enabled"):
            _resolved(conn, "orchestrator-supervisor:thread-down")
            _resolved(conn, "orchestrator-supervisor:stale")
            _resolved(conn, "orchestrator-supervisor:consecutive-failures")
            conn.commit()
            _set(
                checked_at=now_str(),
                health="disabled",
                last_action="disabled",
                last_error=None,
            )
            return {"ok": True, "health": "disabled", **snap}

        if not runtime.get("background_running"):
            _notice(
                conn,
                key="orchestrator-supervisor:thread-down",
                kind="orchestrator_supervisor_failure",
                severity="error",
                title="CRM Orchestrator 已停止，正在自动恢复",
                body=(
                    "Supervisor 检测到统一 Orchestrator 后台线程未运行；"
                    "正在调用安全 start() 拉起。不会自动批准、排程或发送。"
                ),
            )
            result = ORC.start()
            after = ORC.status()
            if after.get("background_running"):
                _resolved(conn, "orchestrator-supervisor:thread-down")
                _record_recovery(
                    conn,
                    f"Orchestrator 线程已自动拉起；start={result}。",
                )
                conn.commit()
                _set(checked_at=now_str(), health="recovered")
                return {"ok": True, "health": "recovered", "recovery": result, **snap}

            _notice(
                conn,
                key="orchestrator-supervisor:thread-down",
                kind="orchestrator_supervisor_failure",
                severity="error",
                title="CRM Orchestrator 自动恢复失败",
                body=f"Supervisor 调用 start() 后仍未运行；result={result}。",
            )
            conn.commit()
            _set(
                checked_at=now_str(),
                health="thread_down",
                last_action="restart_failed",
                last_error=str(result),
            )
            return {"ok": False, "health": "thread_down", "recovery": result, **snap}

        _resolved(conn, "orchestrator-supervisor:thread-down")

        if snap["stale"]:
            if not snap["run_lock_busy"]:
                ORC.stop()
                result = ORC.start()
                after = ORC.status()
                if after.get("background_running"):
                    _resolved(conn, "orchestrator-supervisor:stale")
                    _record_recovery(
                        conn,
                        (
                            "检测到 Orchestrator 线程仍存活但后台周期长期未更新；"
                            f"latest_age={snap['latest_age_seconds']}s，已安全重启调度线程。"
                        ),
                    )
                    conn.commit()
                    _set(checked_at=now_str(), health="recovered_stale")
                    return {
                        "ok": True,
                        "health": "recovered_stale",
                        "recovery": result,
                        **snap,
                    }
            _notice(
                conn,
                key="orchestrator-supervisor:stale",
                kind="orchestrator_supervisor_failure",
                severity="error",
                title="CRM Orchestrator 周期卡住",
                body=(
                    f"最近后台周期距今 {snap['latest_age_seconds']} 秒，"
                    f"run_lock_busy={snap['run_lock_busy']}。"
                    "为避免双跑/重复处理，Supervisor 未强行启动第二个 Orchestrator。"
                ),
            )
            conn.commit()
            _set(
                checked_at=now_str(),
                health="stale",
                last_action="stale_alert",
                last_error="run_lock_busy" if snap["run_lock_busy"] else "restart_failed",
            )
            return {"ok": False, "health": "stale", **snap}

        _resolved(conn, "orchestrator-supervisor:stale")

        if snap["consecutive_failures"] >= CONSECUTIVE_FAILURE_ALERT:
            latest = snap.get("latest") or {}
            _notice(
                conn,
                key="orchestrator-supervisor:consecutive-failures",
                kind="orchestrator_supervisor_failure",
                severity="error",
                title="CRM Orchestrator 连续失败",
                body=(
                    f"连续失败 {snap['consecutive_failures']} 轮；"
                    f"最近失败={latest.get('id')} / {latest.get('stopped_after')} / "
                    f"{latest.get('error') or '-'}。调度线程仍在运行，系统保持 fail-closed。"
                ),
            )
            conn.commit()
            _set(
                checked_at=now_str(),
                health="consecutive_failures",
                last_action="failure_alert",
                last_error=latest.get("error"),
            )
            return {"ok": False, "health": "consecutive_failures", **snap}

        _resolved(conn, "orchestrator-supervisor:consecutive-failures")
        conn.commit()
        _set(
            checked_at=now_str(),
            health="healthy",
            last_action="checked",
            last_error=None,
        )
        return {"ok": True, "health": "healthy", **snap}
    finally:
        conn.close()


def _worker() -> None:
    import release_drain as DRAIN
    _set(running=True, health="starting")
    if _stop.wait(STARTUP_GRACE_SECONDS):
        _set(running=False)
        return
    while not _stop.is_set():
        try:
            DRAIN.run("crm",check_once)
        except Exception as exc:
            _set(checked_at=now_str(), health="supervisor_error", last_error=str(exc))
            print("[orchestrator-supervisor]", exc)
        if _stop.wait(CHECK_INTERVAL_SECONDS):
            break
    _set(running=False)


def start() -> dict[str, Any]:
    global _thread
    if _thread and _thread.is_alive():
        return {"started": False, "reason": "already_running"}
    _stop.clear()
    _thread = threading.Thread(
        target=_worker,
        daemon=True,
        name="crm-orchestrator-supervisor",
    )
    _thread.start()
    return {"started": True, "interval_seconds": CHECK_INTERVAL_SECONDS}


def stop() -> None:
    _stop.set()
    thread = _thread
    if thread and thread.is_alive():
        thread.join(timeout=3)
