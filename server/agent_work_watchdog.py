"""Independent watchdog for the 10-minute CRM Agent worker.

It distinguishes:
- healthy idle: no automatic work and no uncovered due work;
- paused for approval: expected human gate;
- stalled: repeated no-progress runs while auto work remains;
- heartbeat lost: worker thread stopped or stopped ticking;
- idle with backlog: worker is alive but current capabilities do not cover remaining work.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import threading
import time
from typing import Any

import agent_work_service as AWS
import agent_work_sync as AWSYNC
import notification_service as NS
import crm_runtime_control as RUNTIME_CONTROL
import prospect_mail_decoupled_acquisition as MAIL_DECOUPLED_ACQ
from db import get_conn

WATCH_INTERVAL_SECONDS = max(30, int(os.getenv("CRM_AGENT_WATCHDOG_INTERVAL_SECONDS", "180")))
STALL_RUN_THRESHOLD = max(3, int(os.getenv("CRM_AGENT_WATCHDOG_STALL_RUNS", "3")))
HEARTBEAT_MULTIPLIER = max(2.0, float(os.getenv("CRM_AGENT_WATCHDOG_HEARTBEAT_MULTIPLIER", "2.5")))

_stop = threading.Event()
_thread: threading.Thread | None = None
_guard = threading.Lock()
_started_monotonic = time.monotonic()
_status: dict[str, Any] = {
    "running": False,
    "health": "starting",
    "checked_at": None,
    "last_progress_at": None,
    "last_progress_run_id": None,
    "stalled_runs": 0,
    "coverage_gap": None,
    "heartbeat_age_seconds": None,
    "last_error": None,
}


def _now() -> str:
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _parse_dt(value: Any) -> dt.datetime | None:
    if not value:
        return None
    try:
        return dt.datetime.fromisoformat(str(value)[:19])
    except Exception:
        return None

def merge_orchestrator_status(legacy: dict[str, Any], orchestrator: dict[str, Any] | None) -> dict[str, Any]:
    """Expose the real execution owner when unified Orchestrator suppresses the legacy loop."""
    out = dict(legacy or {})
    orch = orchestrator or {}
    if not bool(orch.get("background_enabled")):
        out["execution_mode"] = "legacy"
        return out
    last = orch.get("last_run") or {}
    budget=orch.get("approval_budget") or {}
    if budget:
        out.update(approval_scope=budget.get("scope"),approval_remaining=budget.get("remaining"),
                   approval_cap=(budget.get("caps") or {}).get("total"))
    out.update({
        "enabled": True,
        "running": bool(orch.get("background_running")),
        "interval_seconds": int(orch.get("interval_seconds") or out.get("interval_seconds") or AWS.AUTO_INTERVAL_SECONDS),
        "last_tick": last.get("finished_at") or last.get("started_at") or out.get("last_tick"),
        "last_action": f"orchestrator:{last.get('status') or 'waiting'}",
        "last_error": last.get("error"),
        "last_run_id": last.get("id"),
        "execution_mode": "orchestrator",
        "legacy_running": bool((legacy or {}).get("running")),
    })
    return out


def effective_worker_status() -> dict[str, Any]:
    legacy = AWSYNC.status()
    try:
        import worker_orchestrator_service as ORCHESTRATOR
        return merge_orchestrator_status(legacy, ORCHESTRATOR.status())
    except Exception as exc:
        out = dict(legacy)
        out["execution_mode"] = "legacy_fallback"
        out["orchestrator_status_error"] = str(exc)
        return out



def status() -> dict[str, Any]:
    with _guard:
        return dict(_status)


def _set(**kwargs):
    with _guard:
        _status.update(kwargs)


def _run_payload(row: dict[str, Any]) -> dict[str, Any]:
    try:
        return json.loads(row.get("result_json") or "{}")
    except Exception:
        return {}


def _run_summary(row: dict[str, Any]) -> dict[str, Any]:
    return (_run_payload(row).get("summary") or {})


def _run_refs(row: dict[str, Any]) -> tuple[str, ...]:
    payload = _run_payload(row)
    refs: list[str] = []
    for result in payload.get("results") or []:
        item = result.get("item") or {}
        ref = str(item.get("source_ref") or "").strip()
        if ref:
            refs.append(ref)
    return tuple(sorted(set(refs)))


def _made_progress(summary: dict[str, Any]) -> bool:
    before = int(summary.get("auto_before") or 0)
    after = int(summary.get("auto_after") or 0)
    return bool(
        int(summary.get("processed") or 0) > 0
        or int(summary.get("researched") or 0) > 0
        or int(summary.get("approval_delta") or 0) > 0
        or after < before
    )


def _recent_runs(conn, limit: int = 12) -> list[dict[str, Any]]:
    return [
        dict(r)
        for r in conn.execute(
            """SELECT id,status,started_at,finished_at,result_json
               FROM agent_work_runs
               WHERE status='completed'
               ORDER BY finished_at DESC,id DESC LIMIT ?""",
            (limit,),
        )
    ]


def _last_progress(recent_runs: list[dict[str, Any]]) -> tuple[str | None, str | None]:
    for row in recent_runs:
        if _made_progress(_run_summary(row)):
            return row.get("finished_at"), row.get("id")
    return None, None


def _stall_info(recent_runs: list[dict[str, Any]]) -> dict[str, Any] | None:
    runs = recent_runs[:STALL_RUN_THRESHOLD]
    if len(runs) < STALL_RUN_THRESHOLD:
        return None
    summaries = [_run_summary(r) for r in runs]
    if not all(
        int(s.get("selected") or 0) > 0
        and not _made_progress(s)
        and int(s.get("auto_after") or 0) > 0
        for s in summaries
    ):
        return None
    refs = [_run_refs(r) for r in runs]
    same_refs = bool(refs[0]) and all(x == refs[0] for x in refs)
    return {
        "run_ids": [r.get("id") for r in runs],
        "refs": list(refs[0]) if same_refs else sorted({x for group in refs for x in group}),
        "same_refs": same_refs,
        "count": len(runs),
    }


def assess(
    *,
    worker_status: dict[str, Any],
    counts: dict[str, Any],
    recent_runs: list[dict[str, Any]],
    due_non_send: int,
    now: dt.datetime | None = None,
    startup_age_seconds: float | None = None,
) -> dict[str, Any]:
    now = now or dt.datetime.now()
    interval = int(worker_status.get("interval_seconds") or AWS.AUTO_INTERVAL_SECONDS)
    approval = int(counts.get("approval") or 0)
    auto = int(counts.get("auto") or 0)
    backlog = int(counts.get("review_backlog") or 0)
    gates = int(counts.get("agent_gate") or 0)
    identity = int(counts.get("identity_repair") or 0)

    last_tick = _parse_dt(worker_status.get("last_tick"))
    heartbeat_age = (now - last_tick).total_seconds() if last_tick else None
    grace = float(startup_age_seconds if startup_age_seconds is not None else 10**9)
    heartbeat_lost = False
    heartbeat_reason = None
    if bool(worker_status.get("enabled", True)):
        if not bool(worker_status.get("running")) and grace > 120:
            heartbeat_lost = True
            heartbeat_reason = "worker_thread_not_running"
        elif last_tick and heartbeat_age is not None and heartbeat_age > interval * HEARTBEAT_MULTIPLIER:
            heartbeat_lost = True
            heartbeat_reason = "last_tick_too_old"
        elif not last_tick and grace > interval * HEARTBEAT_MULTIPLIER:
            heartbeat_lost = True
            heartbeat_reason = "no_tick_after_startup_grace"

    last_progress_at, last_progress_run_id = _last_progress(recent_runs)
    stall = _stall_info(recent_runs)

    if heartbeat_lost:
        health = "heartbeat_lost"
    elif auto > 0 and (
        (isinstance(worker_status.get("approval_remaining"),dict)
         and int(worker_status["approval_remaining"].get("total") or 0)<=0)
        or (not isinstance(worker_status.get("approval_remaining"),dict)
            and worker_status.get("approval_scope")!="accounts_aggregate"
            and worker_status.get("approval_cap") is not None
            and approval>=int(worker_status["approval_cap"]))
    ):
        health = "paused_for_approval"
    elif stall:
        health = "stalled"
    elif auto == 0 and (backlog > 0 or gates > 0 or due_non_send > 0):
        health = "idle_with_backlog"
    else:
        health = "healthy"

    coverage_gap = None
    if health == "idle_with_backlog":
        coverage_gap = {
            "review_backlog": backlog,
            "identity_repair": identity,
            "agent_gate": gates,
            "due_non_send_tasks": int(due_non_send),
        }

    return {
        "health": health,
        "heartbeat_age_seconds": round(heartbeat_age, 1) if heartbeat_age is not None else None,
        "heartbeat_reason": heartbeat_reason,
        "last_progress_at": last_progress_at,
        "last_progress_run_id": last_progress_run_id,
        "stalled_runs": int((stall or {}).get("count") or 0),
        "stall_refs": (stall or {}).get("refs") or [],
        "stall_run_ids": (stall or {}).get("run_ids") or [],
        "coverage_gap": coverage_gap,
        "counts": {
            "auto": auto,
            "approval": approval,
            "review_backlog": backlog,
            "identity_repair": identity,
            "agent_gate": gates,
            "due_non_send_tasks": int(due_non_send),
        },
    }


def _ensure_notice(conn, *, dedupe_key: str, kind: str, severity: str, title: str, body: str):
    row = conn.execute(
        """SELECT id,kind,severity,title,body,is_resolved
           FROM crm_notifications WHERE dedupe_key=?""",
        (dedupe_key,),
    ).fetchone()
    if row and not int(row["is_resolved"] or 0):
        if (
            str(row["kind"] or "") == kind
            and str(row["severity"] or "") == severity
            and str(row["title"] or "") == title
            and str(row["body"] or "") == body
        ):
            return {"id": row["id"], "unchanged": True}
    return NS.upsert_notification(
        conn,
        dedupe_key=dedupe_key,
        kind=kind,
        severity=severity,
        title=title,
        body=body,
    )


def _resolve(conn, key: str):
    NS.resolve_notification(conn, key)


def check_once() -> dict[str, Any]:
    if not RUNTIME_CONTROL.automation_enabled():
        conn = get_conn()
        try:
            for key in (
                "agent-watchdog:heartbeat",
                "agent-watchdog:stalled",
                "agent-watchdog:coverage-gap",
            ):
                _resolve(conn, key)
            conn.commit()
            _set(running=True, checked_at=_now(), health="paused_by_operator",
                 last_error=None, stalled_runs=0, coverage_gap=None)
            return {"ok": True, "health": "paused_by_operator", "paused": True}
        finally:
            conn.close()
    worker = effective_worker_status()
    snap = AWS.queue_snapshot(limit=500)
    counts = snap.get("counts") or {}
    budget=snap.get("approval_budget") or {}
    if budget:
        worker={**worker,"approval_scope":budget.get("scope"),
                "approval_remaining":budget.get("remaining"),
                "approval_cap":(budget.get("caps") or {}).get("total")}
    conn = get_conn()
    try:
        recent = _recent_runs(conn)
        import database_access as DB_ACCESS
        due_non_send = int(
            conn.execute(
                DB_ACCESS.sql_for(
                    conn,
                    sqlite="""SELECT COUNT(*) FROM tasks
                   WHERE status='open' AND is_send=0
                     AND due_date IS NOT NULL
                     AND due_date<=datetime('now','localtime')""",
                    pg="""SELECT COUNT(*) FROM tasks
                   WHERE status='open' AND is_send=0
                     AND due_date IS NOT NULL
                     AND btrim(due_date)<>''
                     AND CAST(due_date AS timestamp)<=now() AT TIME ZONE 'Asia/Shanghai'""",
                )
            ).fetchone()[0]
        )
        state = assess(
            worker_status=worker,
            counts=counts,
            recent_runs=recent,
            due_non_send=due_non_send,
            startup_age_seconds=time.monotonic() - _started_monotonic,
        )

        health = state["health"]
        if health == "heartbeat_lost":
            _ensure_notice(
                conn,
                dedupe_key="agent-watchdog:heartbeat",
                kind="agent_worker_heartbeat",
                severity="error",
                title="CRM Agent 10分钟任务心跳异常",
                body=(
                    f"Worker enabled={worker.get('enabled')} running={worker.get('running')}；"
                    f"last_tick={worker.get('last_tick')}；原因={state.get('heartbeat_reason')}。"
                    "需要检查后台线程/CRM进程；系统不会把“线程还活着”误判为业务已推进。"
                ),
            )
        else:
            _resolve(conn, "agent-watchdog:heartbeat")

        if health == "stalled":
            refs = ", ".join(state.get("stall_refs") or []) or "多个对象"
            runs = ", ".join(state.get("stall_run_ids") or [])
            _ensure_notice(
                conn,
                dedupe_key="agent-watchdog:stalled",
                kind="agent_worker_stalled",
                severity="error",
                title="CRM Agent 检测到连续空转/阻塞",
                body=(
                    f"连续 {state['stalled_runs']} 轮存在自动队列但没有 processed/researched/approval_delta，"
                    f"涉及：{refs}；运行：{runs}。"
                    "这通常表示重复门禁、错误去重、状态没有退出自动队列或同一任务反复撞墙。"
                ),
            )
        else:
            _resolve(conn, "agent-watchdog:stalled")

        if health == "idle_with_backlog":
            gap = state.get("coverage_gap") or {}
            _ensure_notice(
                conn,
                dedupe_key="agent-watchdog:coverage-gap",
                kind="agent_worker_coverage_gap",
                severity="warning",
                title="CRM Agent 当前无自动队列，但仍有未覆盖工作",
                body=(
                    f"auto=0，但 review_backlog={gap.get('review_backlog',0)}、"
                    f"identity_repair={gap.get('identity_repair',0)}、agent_gate={gap.get('agent_gate',0)}、"
                    f"到期非发送Task={gap.get('due_non_send_tasks',0)}。"
                    "这不是线程故障，而是当前 Worker 能力边界导致的假空闲；应由 General Task Worker / "
                    "Identity Repair / Gate Recovery 继续消费。"
                ),
            )
        else:
            _resolve(conn, "agent-watchdog:coverage-gap")

        conn.commit()
        decoupled = None
        try:
            decoupled = MAIL_DECOUPLED_ACQ.maybe_run(conn)
        except Exception as exc:
            decoupled = {"ok": False, "triggered": False, "error": f"{type(exc).__name__}:{exc}"}
        _set(
            running=True,
            checked_at=_now(),
            last_error=None,
            **{k: v for k, v in state.items() if k != "counts"},
            counts=state.get("counts"),
            mail_decoupled_acquisition=decoupled,
        )
        return {"ok": True, **state, "mail_decoupled_acquisition": decoupled}
    finally:
        conn.close()


def _worker():
    import release_drain as DRAIN
    _set(running=True)
    if _stop.wait(20):
        _set(running=False)
        return
    while not _stop.is_set():
        try:
            DRAIN.run("crm",check_once)
        except Exception as exc:
            _set(checked_at=_now(), last_error=str(exc))
            print("[agent-work-watchdog]", exc)
        if _stop.wait(WATCH_INTERVAL_SECONDS):
            break
    _set(running=False)


def start():
    global _thread
    if _thread and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_worker, daemon=True, name="agent-work-watchdog")
    _thread.start()


def stop():
    _stop.set()
    t = _thread
    if t and t.is_alive():
        t.join(timeout=2)
