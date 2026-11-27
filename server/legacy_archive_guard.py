"""Permanent fail-closed Luoke archive status for the old CRM.

This status is not the existing pause flag: once lock exists, all active Luoke
operations must stop even after restart. LANJING has a separate business DB.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
LOCK_PATH = HERE / "data/luoke_frozen.json"
PRODUCTION_DB = (HERE / "data/luoke_crm.db").resolve()
BLOCKED_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
LOCK_REASON = "luoke_business_permanently_archived"


def is_luoke_db(path: str | Path) -> bool:
    return Path(path).expanduser().resolve() == PRODUCTION_DB


def is_frozen(path: str | Path | None = None) -> bool:
    """Presence of the irreversible archive marker is authoritative.

    Parsing failures must NOT silently reactivate Luoke sends.
    """
    return LOCK_PATH.exists() and (path is None or is_luoke_db(path))


def archive_status() -> dict[str, Any]:
    frozen = is_frozen()
    payload = {}
    if frozen:
        try:
            payload = json.loads(LOCK_PATH.read_text(encoding="utf8"))
        except (OSError, ValueError):
            payload = {"error": "unreadable marker; frozen fail-closed"}
    return {
        "company_id": "LUOKE",
        "frozen": frozen,
        "mode": "readonly_archive" if frozen else "legacy_active",
        "frozen_at": payload.get("frozen_at"),
        "reason": payload.get("reason"),
        "api_mutations_allowed": not frozen,
        "new_business_for": "LANJING",
    }


def write_marker(*, snapshot_folder: str, actor: str = "user_approved") -> dict:
    """Create once. Never overwrites an existing frozen marker."""
    from datetime import datetime, timezone
    if LOCK_PATH.exists():
        return archive_status()
    data = {
        "version": 1,
        "company_id": "LUOKE",
        "frozen_at": datetime.now(timezone.utc).isoformat(),
        "reason": "Luoke sales retired. Historical knowledge may support Lanjing.",
        "snapshot_folder": snapshot_folder,
        "actor": actor,
        "immutable": True,
    }
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(LOCK_PATH), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write(chr(10))
        f.flush()
        os.fsync(f.fileno())
    return archive_status()
