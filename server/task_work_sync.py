"""Background cadence for the General Task Worker.

The Orchestrator may promote this adapter from shadow to deterministic
Safe Write via CRM_TASK_WORK_ORCHESTRATOR_MODE. Draft/approval/send are never
enabled through this adapter.
"""
from __future__ import annotations

import os
import threading

import task_work_service as TWS
import crm_runtime_control as RUNTIME_CONTROL

BACKGROUND_MODE = os.getenv(
    "CRM_TASK_WORK_ORCHESTRATOR_MODE", "shadow"
).strip().lower()
if BACKGROUND_MODE not in {"shadow", "safe_write"}:
    BACKGROUND_MODE = "shadow"


_stop = threading.Event()
_thread: threading.Thread | None = None
_guard = threading.Lock()
_status = {
    **TWS.service_status(),
    "running": False,
    "last_tick": None,
    "last_action": None,
    "last_error": None,
    "last_run_id": None,
}


def _now() -> str:
    import datetime
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _set(**kwargs):
    with _guard:
        _status.update(kwargs)


def status() -> dict:
    with _guard:
        return dict(_status)


def _tick():
    out = TWS.process_batch(TWS.AUTO_BATCH_LIMIT, mode=BACKGROUND_MODE)
    audit = TWS.sync_classification_audit(limit=1000)
    out["classification_audit"] = audit
    _set(
        last_tick=_now(),
        last_action=(
            f"{BACKGROUND_MODE}:{out.get('selected', 0)}"
            f":audit={audit.get('changed', 0)}"
        ),
        last_error=None,
        last_run_id=out.get("run_id"),
        classification_audit=audit,
    )
    return out


def run_once() -> dict:
    """Public single-cycle adapter used by the Orchestrator.

    Only shadow or deterministic Safe Write is permitted here. Draft creation,
    approval, scheduling and sending remain outside this background adapter.
    """
    return _tick()


def _worker():
    import release_drain as DRAIN
    _set(running=True)
    # Avoid competing with startup migrations and the Prospect worker.
    if _stop.wait(30.0):
        _set(running=False)
        return
    while not _stop.is_set():
        if not RUNTIME_CONTROL.automation_enabled():
            _set(last_tick=_now(), last_action="crm_paused", last_error=None)
            if _stop.wait(min(30.0, TWS.AUTO_INTERVAL_SECONDS)):
                break
            continue
        try:
            DRAIN.run("crm",_tick)
        except Exception as exc:
            _set(last_tick=_now(), last_action="error", last_error=str(exc))
            print("[task-work-sync]", exc)
        if _stop.wait(TWS.AUTO_INTERVAL_SECONDS):
            break
    _set(running=False)


def start():
    global _thread
    if not TWS.AUTO_BACKGROUND_ENABLED:
        _set(enabled=False, running=False, last_action="disabled")
        return
    if _thread and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_worker, daemon=True, name="task-work-sync")
    _thread.start()


def stop():
    _stop.set()
    t = _thread
    if t and t.is_alive():
        t.join(timeout=2)
