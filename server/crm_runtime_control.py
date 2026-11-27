"""Persistent operator control for CRM background automation.

This gate pauses proactive/background work only. Passive inbound/result sync and
explicit user actions remain available so customer replies are not lost while
automation is paused.
"""
from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from db import now_str

STATE_PATH = Path(__file__).resolve().parent / "data" / "crm_runtime_control.json"
_lock = threading.Lock()
_DEFAULT = {
    "automation_enabled": True,
    "updated_at": None,
    "updated_by": None,
}


def _read() -> dict[str, Any]:
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write(payload: dict[str, Any]) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(STATE_PATH.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_PATH)


def automation_enabled() -> bool:
    data = _read()
    value = data.get("automation_enabled")
    return True if value is None else bool(value)


def status() -> dict[str, Any]:
    data = {**_DEFAULT, **_read()}
    enabled = automation_enabled()
    return {
        **data,
        "automation_enabled": enabled,
        "paused": not enabled,
        "policy": {
            "paused_stops": [
                "orchestrator_active_steps",
                "general_task_worker",
                "prospect_agent_worker",
                "daily_acquisition",
                "prospect_discovery_worker",
                "automatic_research_enrichment",
                "automatic_ai_and_followup_generation",
                "automatic_recovery_and_watchdogs",
            ],
            "paused_keeps": [
                "email_inbound_and_transport_sync",
                "email_bounce_sync",
                "whatsapp_inbound_and_transport_sync",
                "website_inquiry_sync",
                "web_push_delivery",
                "manual_user_actions",
            ],
        },
    }


def save_automation_enabled(enabled: bool, *, actor: str = "web") -> dict[str, Any]:
    with _lock:
        payload = {**_DEFAULT, **_read()}
        payload.update({
            "automation_enabled": bool(enabled),
            "updated_at": now_str(),
            "updated_by": str(actor or "web"),
        })
        _write(payload)
    return status()


def paused_result(*, source: str) -> dict[str, Any]:
    return {
        "ok": True,
        "paused": True,
        "skipped": "crm_paused",
        "source": source,
        "automation_enabled": False,
    }
