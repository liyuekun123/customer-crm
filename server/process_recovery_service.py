"""Detect process-level crash recovery across launchd restarts."""
from __future__ import annotations

import json
import os
from pathlib import Path

from db import get_conn, now_str
import notification_service as NS


STATE_PATH = Path(__file__).resolve().parent / "data" / "crm_process_state.json"


def _read() -> dict:
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _write(payload: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_PATH)


def mark_startup() -> dict:
    previous = _read()
    recovered = previous.get("state") == "running"
    current = {
        "state": "running",
        "pid": os.getpid(),
        "started_at": now_str(),
        "previous": previous,
    }
    _write(current)
    if recovered:
        conn = get_conn()
        try:
            NS.upsert_notification(
                conn,
                dedupe_key="crm-process:auto-recovered",
                kind="crm_process_recovered",
                severity="warning",
                title="CRM 服务异常退出后已自动恢复",
                body=(
                    "检测到上一个 CRM 进程没有留下正常 shutdown 标记；"
                    f"上次 pid={previous.get('pid')} started_at={previous.get('started_at')}。"
                    "当前服务已重新启动，launchd KeepAlive 正常接管。"
                ),
            )
            conn.commit()
        finally:
            conn.close()
    return {"recovered_unclean_exit": recovered, "previous": previous, "current": current}


def mark_shutdown() -> None:
    previous = _read()
    _write({
        "state": "stopped",
        "pid": os.getpid(),
        "started_at": previous.get("started_at"),
        "stopped_at": now_str(),
    })
