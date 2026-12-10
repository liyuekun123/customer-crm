"""Server-side Prospect Discovery worker.

Discovery runs are persisted in SQLite. This worker owns execution; browser
clients only create runs and read progress. Pending/running runs are resumed
after server restart/reload, so closing or refreshing the browser cannot stop a
run.
"""
from __future__ import annotations

import os
import threading
from typing import Any, Callable

from db import get_conn, now_str
import prospect_discovery_run_service as RUN
import crm_runtime_control as RUNTIME_CONTROL


_ENABLED = os.environ.get("DISCOVERY_WORKER_ENABLED", "1").strip().lower() not in {"0", "false", "no"}
_IDLE_POLL_SECONDS = max(1.0, float(os.environ.get("DISCOVERY_WORKER_IDLE_POLL_SECONDS", "5")))
_BUSY_RETRY_SECONDS = max(0.2, float(os.environ.get("DISCOVERY_WORKER_BUSY_RETRY_SECONDS", "0.75")))

_stop = threading.Event()
_wake = threading.Event()
_thread: threading.Thread | None = None
_guard = threading.Lock()
_state: dict[str, Any] = {
    "enabled": _ENABLED,
    "running": False,
    "current_run_id": None,
    "last_run_id": None,
    "last_action": "not_started",
    "last_error": None,
    "last_tick": None,
}


def _set(**kwargs) -> None:
    with _guard:
        _state.update(kwargs)


def _next_run_id(conn) -> str | None:
    row = conn.execute(
        """SELECT id
           FROM discovery_runs
           WHERE status IN ('pending','running')
           ORDER BY started_at ASC,id ASC
           LIMIT 1"""
    ).fetchone()
    return str(row["id"]) if row else None


def process_run(
    run_id: str,
    *,
    conn_factory: Callable = get_conn,
    execute_batch: Callable = RUN.execute_run_batch,
    stop_event: threading.Event = _stop,
) -> dict[str, Any]:
    """Run one persisted Discovery Run to a terminal state."""
    _set(running=True, current_run_id=run_id, last_run_id=run_id,
         last_action="running", last_error=None, last_tick=now_str())
    import release_drain as DRAIN
    last_result: dict[str, Any] = {"id": run_id, "status": "running"}
    while not stop_event.is_set():
        if DRAIN.bg_holding("crm"):
            _set(running=False, current_run_id=None, last_run_id=run_id,
                 last_action="release_drain", last_error=None, last_tick=now_str())
            return {**last_result, "release_drained": True}
        if not RUNTIME_CONTROL.automation_enabled():
            _set(running=False, current_run_id=run_id, last_run_id=run_id,
                 last_action="crm_paused", last_error=None, last_tick=now_str())
            if stop_event.wait(min(_IDLE_POLL_SECONDS, 5.0)):
                break
            continue
        _set(running=True, current_run_id=run_id, last_run_id=run_id,
             last_action="running", last_error=None, last_tick=now_str())
        conn = conn_factory()
        try:
            try:
                last_result = execute_batch(conn, run_id)
            except ValueError as exc:
                if "already executing" in str(exc):
                    _set(last_action="waiting_for_run_lock", last_tick=now_str())
                    if stop_event.wait(_BUSY_RETRY_SECONDS):
                        break
                    continue
                raise
        except Exception as exc:
            _set(running=False, current_run_id=None, last_run_id=run_id,
                 last_action="failed", last_error=str(exc), last_tick=now_str())
            return {"id": run_id, "status": "failed", "error": str(exc)}
        finally:
            conn.close()

        status = str(last_result.get("status") or "")
        _set(last_action="batch_" + (status or "unknown"), last_tick=now_str())
        if status in {"completed", "failed"}:
            _set(running=False, current_run_id=None, last_run_id=run_id,
                 last_action=status, last_error=None, last_tick=now_str())
            return last_result

    _set(running=False, current_run_id=None, last_run_id=run_id,
         last_action="stopped", last_tick=now_str())
    return {**last_result, "stopped": True}


def _find_next_run() -> str | None:
    conn = get_conn()
    try:
        return _next_run_id(conn)
    finally:
        conn.close()


def _loop() -> None:
    import release_drain as DRAIN
    _set(last_action="started", last_error=None, last_tick=now_str())
    while not _stop.is_set():
        if DRAIN.bg_holding("crm") or not RUNTIME_CONTROL.automation_enabled():
            _set(running=False, current_run_id=None, last_action="crm_paused", last_error=None, last_tick=now_str())
            _wake.clear()
            _wake.wait(_IDLE_POLL_SECONDS)
            continue
        try:
            run_id = _find_next_run()
        except Exception as exc:
            _set(running=False, current_run_id=None, last_action="poll_error", last_error=str(exc), last_tick=now_str())
            _wake.clear()
            _wake.wait(_IDLE_POLL_SECONDS)
            continue
        if run_id:
            try:
                result = DRAIN.run("crm", process_run, run_id)
            except Exception as exc:
                _set(running=False, current_run_id=None, last_run_id=run_id,
                     last_action="failed", last_error=str(exc), last_tick=now_str())
                _wake.clear()
                _wake.wait(_IDLE_POLL_SECONDS)
                continue
            if isinstance(result, dict) and result.get("status") == "failed":
                _wake.clear()
                _wake.wait(_IDLE_POLL_SECONDS)
            continue
        _set(running=False, current_run_id=None, last_action="idle", last_tick=now_str())
        _wake.clear()
        _wake.wait(_IDLE_POLL_SECONDS)


def start() -> None:
    global _thread
    if not _ENABLED:
        _set(enabled=False, running=False, last_action="disabled")
        return
    if _thread and _thread.is_alive():
        return
    _stop.clear()
    _wake.set()
    _thread = threading.Thread(target=_loop, name="prospect-discovery-worker", daemon=True)
    _thread.start()


def wake() -> None:
    _wake.set()


def stop() -> None:
    _stop.set()
    _wake.set()
    t = _thread
    if t and t.is_alive():
        t.join(timeout=3)


def status() -> dict[str, Any]:
    with _guard:
        out = dict(_state)
    out["thread_alive"] = bool(_thread and _thread.is_alive())
    out["runtime_control"] = RUNTIME_CONTROL.status()
    try:
        conn = get_conn()
        try:
            row = conn.execute(
                """SELECT COUNT(*) n FROM discovery_runs
                   WHERE status IN ('pending','running')"""
            ).fetchone()
            out["queued_or_running"] = int(row["n"] or 0)
        finally:
            conn.close()
    except Exception as exc:
        out["status_error"] = str(exc)
    return out
