"""Hard operating scope for CRM cutover.

Original CRM modules belong to LANJING after cutover, and the complete
historical LUOKE operational DB stays frozen. During staging, all active outbound
transport and automatic jobs remain off regardless of UI approvals.
"""
from __future__ import annotations

import os
import re
import sqlite3
import sqlite_connection_policy as SQLITE
from pathlib import Path
from typing import Any

BASE = Path(__file__).resolve().parent
LANJING_DB = (BASE / "data/lanjing_crm.db").resolve()
LUOKE_DB = (BASE / "data/luoke_crm.db").resolve()
_ARCHIVE_LOCK = BASE / "data/luoke_frozen.json"

_OUTBOUND_RE = re.compile(
    r"^/api/(?:"
    r"email-outbox/[^/]+/(?:send-now|send-now-expired|schedule|reschedule)"
    r"|whatsapp-outbox/[^/]+/(?:schedule|reschedule|prepare-retry)"
    r")/?$",
    re.I,
)


def active_company() -> str:
    raw = str(os.environ.get("CRM_ACTIVE_COMPANY") or "").strip().upper()
    if raw in {"LANJING","LUOKE"}:
        return raw
    return "LANJING" if str(os.environ.get("CRM_OUTBOUND_BRAND") or "").lower() == "lanjing" else "LUOKE"


def selected_db() -> Path:
    raw = str(os.environ.get("CRM_DB") or LUOKE_DB)
    return Path(raw).expanduser().resolve()


def assert_scoped_runtime() -> None:
    """Fail startup before accepting requests on a mismatched company/database."""
    from database_engine_config import selected_engine
    engine = selected_engine()
    if engine == "postgresql":
        from postgres_config import postgres_config
        postgres_config(require=True)
        if active_company() == "LANJING" and not _ARCHIVE_LOCK.is_file():
            raise RuntimeError("Luoke immutable archive marker missing - refuse new-company startup")
        return
    from database_engine_config import require_legacy_sqlite
    require_legacy_sqlite()
    active = active_company()
    selected = selected_db()
    if active == "LANJING":
        if selected != LANJING_DB:
            raise RuntimeError("LANJING runtime must use the independent Lanjing SQLite database")
        if not _ARCHIVE_LOCK.is_file():
            raise RuntimeError("Luoke immutable archive marker missing - refuse new-company startup")
    elif active == "LUOKE" and selected == LANJING_DB:
        raise RuntimeError("Luoke sender/brand cannot run against Lanjing business data")


def cutover_safe_mode() -> bool:
    if active_company() != "LANJING":
        return False
    # Default locked: cannot become permissive if env is missing.
    return str(os.environ.get("CRM_LANJING_PRODUCTION_READY") or "").strip() != "1"


def outbound_transport_ready() -> bool:
    """Necessary, not sufficient: the transport itself verifies sender identity."""
    from database_engine_config import selected_engine
    try:
        engine = selected_engine()
    except RuntimeError:
        return False
    if active_company() != "LANJING" or cutover_safe_mode():
        return False
    if engine == "postgresql":
        try:
            from postgres_config import postgres_config
            if postgres_config(require=False) is None:
                return False
            from database_access import read_snapshot
            from database_runtime_factory import open_pg_connection
            conn = open_pg_connection()
            try:
                with read_snapshot(conn):
                    item = conn.execute(
                        "SELECT sender_email,email_authenticated,outbound_enabled "
                        "FROM lanjing_company_configuration WHERE company_id='LANJING'"
                    ).fetchone()
                return bool(item and item[0] == "alex@lanjingchemical.com"
                            and item[1] == 1 and item[2] == 1)
            finally:
                conn.close()
        except Exception:
            return False
    from database_engine_config import require_legacy_sqlite
    try:require_legacy_sqlite()
    except RuntimeError:return False
    try:
        conn = SQLITE.read_only(LANJING_DB, timeout=5)
        try:
            item=conn.execute(
                "SELECT sender_email,email_authenticated,outbound_enabled "
                "FROM lanjing_company_configuration WHERE company_id='LANJING'"
            ).fetchone()
        finally:conn.close()
        return bool(item and item[0]=="alex@lanjingchemical.com"
                    and item[1]==1 and item[2]==1)
    except (sqlite3.Error, OSError):
        return False


def whatsapp_transport_ready() -> bool:
    """WhatsApp commissioning is independent of Email authentication."""
    from database_engine_config import selected_engine
    try:
        engine = selected_engine()
    except RuntimeError:
        return False
    if engine == "postgresql":
        try:
            from postgres_config import postgres_config
            if postgres_config(require=False) is None:
                return False
        except Exception:
            return False
    else:
        from database_engine_config import require_legacy_sqlite
        try:require_legacy_sqlite()
        except RuntimeError:return False
    from urllib.parse import urlparse
    endpoint = urlparse(str(os.environ.get("WA_SCHEDULER_URL") or ""))
    return bool(
        active_company() == "LANJING" and not cutover_safe_mode()
        and os.environ.get("CRM_LANJING_WA_READY") == "1"
        and endpoint.scheme == "http" and endpoint.hostname in {"127.0.0.1", "localhost", "::1"}
        and endpoint.port not in {None, 41739}
        and str(os.environ.get("WA_SCHEDULER_TOKEN") or "").strip()
        and str(os.environ.get("WA_SCHEDULER_ACCOUNT_PHONE") or "").strip()
        and os.environ.get("WA_SCHEDULER_QUEUE_ID") == "LANJING"
    )


def block_request(method: str, url_path: str) -> str | None:
    if active_company() != "LANJING":
        return None
    method=method.upper()
    if cutover_safe_mode() and method in {"POST","PUT","PATCH","DELETE"}:
        if url_path.rstrip("/") == "/api/runtime-control":
            return "lanjing_safe_mode_auto_recovery_disabled"
    if method == "POST" and _OUTBOUND_RE.fullmatch(url_path):
        if url_path.startswith("/api/whatsapp-"):
            return None if whatsapp_transport_ready() else "lanjing_whatsapp_not_activated"
        if not outbound_transport_ready():
            return "lanjing_outbound_not_activated"
    return None


def workspace_status() -> dict[str, Any]:
    return {
        "active_company": active_company(),
        "operational_db_is_lanjing": selected_db() == LANJING_DB,
        "legacy_luoke_frozen": _ARCHIVE_LOCK.exists(),
        "safe_mode": cutover_safe_mode(),
        "outbound_enabled": outbound_transport_ready(),
        "whatsapp_outbound_enabled": whatsapp_transport_ready(),
        "default_ui": "original_crm",
        "historical_knowledge": "readonly_archive",
    }
