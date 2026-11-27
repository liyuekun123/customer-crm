"""Background runner for safe CRM Agent work.

This worker intentionally stops at approval gates. It never approves or sends.
"""
from __future__ import annotations

import threading
import time

import agent_work_service as AWS
import crm_runtime_control as RUNTIME_CONTROL
from db import get_conn

_stop = threading.Event()
_thread: threading.Thread | None = None
_guard = threading.Lock()
_status = {
    "enabled": AWS.AUTO_BACKGROUND_ENABLED,
    "running": False,
    "interval_seconds": AWS.AUTO_INTERVAL_SECONDS,
    "batch_limit": AWS.AUTO_BATCH_LIMIT,
    "approval_cap": None,
    "approval_scope": "unknown",
    "last_tick": None,
    "last_action": None,
    "last_error": None,
    "last_run_id": None,
}


def _now() -> str:
    import datetime
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def status() -> dict:
    with _guard:
        return dict(_status)


def _set(**kwargs):
    with _guard:
        _status.update(kwargs)


def _tick():
    snap = AWS.queue_snapshot(limit=500)
    auto_count = int((snap.get("counts") or {}).get("auto") or 0)
    approval_count = int((snap.get("counts") or {}).get("approval") or 0)
    # Use current owner-local availability; a sum of pending approvals is
    # never a company admission ceiling when individual mode is selected.
    budget=snap.get("approval_budget")
    if not budget:
        conn=get_conn()
        try:budget=AWS.ABS.snapshot(conn)
        finally:conn.close()
    approval_count=int(budget["counts"]["total"])
    slots=int(budget["remaining"]["total"])
    cap=budget["caps"]["total"]
    _set(approval_cap=cap,approval_scope=budget["scope"],
         approval_remaining=budget["remaining"])
    if auto_count <= 0:
        _set(last_tick=_now(), last_action="idle_no_auto_work", last_error=None)
        return {
            "ok": True,
            "action": "idle_no_auto_work",
            "selected": 0,
            "approval_count": approval_count,
            "approval_cap": cap,
            "approval_budget":budget,
        }
    if slots <= 0:
        deep_count = int((snap.get("counts") or {}).get("deep_research") or 0)
        if deep_count > 0:
            out = AWS.process_deep_research_batch(min(AWS.AUTO_BATCH_LIMIT, deep_count))
            _set(
                last_tick=_now(),
                last_action=f"research_only:{(out.get('summary') or {}).get('selected', 0)}",
                last_error=None,
                last_run_id=out.get("run_id"),
            )
            return {
                "ok": True,
                "action": "research_only",
                "result": out,
                "approval_count": approval_count,
                "approval_cap": cap,
                "approval_budget":budget,
            }
        _set(
            last_tick=_now(),
            last_action="paused_approval_capacity:no_eligible_slots",
            last_error=None,
        )
        return {
            "ok": True,
            "action": "paused_approval_cap",
            "selected": 0,
            "approval_count": approval_count,
            "approval_cap": cap,
            "approval_budget":budget,
        }
    limit = min(AWS.AUTO_BATCH_LIMIT, auto_count, slots)
    out = AWS.process_batch(limit)
    _set(
        last_tick=_now(),
        last_action=f"processed:{(out.get('summary') or {}).get('selected', 0)}",
        last_error=None,
        last_run_id=out.get("run_id"),
    )


    return {
        "ok": True,
        "action": "processed",
        "result": out,
        "approval_count": approval_count,
        "approval_cap": cap,
        "approval_budget":budget,
    }


def run_once() -> dict:
    """Public safe Prospect/Agent worker cycle for the Orchestrator."""
    out = _tick()
    return out or {"ok": True, "action": "idle", "selected": 0}


def _initial_wait_seconds() -> float:
    """Preserve cadence across uvicorn reloads instead of re-running every reload."""
    conn = get_conn()
    try:
        row = conn.execute(
            """SELECT finished_at FROM agent_work_runs
               WHERE finished_at IS NOT NULL ORDER BY finished_at DESC,id DESC LIMIT 1"""
        ).fetchone()
    finally:
        conn.close()
    if not row or not row["finished_at"]:
        return 15.0
    import datetime
    try:
        finished = datetime.datetime.fromisoformat(str(row["finished_at"])[:19])
        elapsed = max(0.0, (datetime.datetime.now() - finished).total_seconds())
        return max(15.0, float(AWS.AUTO_INTERVAL_SECONDS) - elapsed)
    except Exception:
        return 15.0


def _worker():
    import release_drain as DRAIN
    _set(running=True)
    # Preserve the 10-minute cadence even across hot reloads/restarts.
    if _stop.wait(_initial_wait_seconds()):
        _set(running=False)
        return
    while not _stop.is_set():
        if not RUNTIME_CONTROL.automation_enabled():
            _set(last_tick=_now(), last_action="crm_paused", last_error=None)
            if _stop.wait(min(30.0, AWS.AUTO_INTERVAL_SECONDS)):
                break
            continue
        try:
            DRAIN.run("crm",_tick)
        except Exception as exc:
            _set(last_tick=_now(), last_action="error", last_error=str(exc))
            print("[agent-work-sync]", exc)
        if _stop.wait(AWS.AUTO_INTERVAL_SECONDS):
            break
    _set(running=False)


def start():
    global _thread
    if not AWS.AUTO_BACKGROUND_ENABLED:
        _set(enabled=False, running=False, last_action="disabled")
        return
    if _thread and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_worker, daemon=True, name="agent-work-sync")
    _thread.start()


def stop():
    _stop.set()
    t = _thread
    if t and t.is_alive():
        t.join(timeout=2)
