"""Production and test PostgreSQL configuration loader with fail-closed safety guards."""
from __future__ import annotations

import os
from pathlib import Path
import re
import stat
import sys

VALID_PG_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _load_env_file_defaults() -> dict[str, str]:
    raw_path = str(os.environ.get("CRM_PG_ENV_FILE") or "").strip()
    if not raw_path:
        return {}
    path = Path(raw_path)
    if path.is_symlink() or not path.is_file():
        raise RuntimeError(f"CRM_PG_ENV_FILE must be an existing regular file: {raw_path}")
    st = path.stat()
    if stat.S_IMODE(st.st_mode) & 0o077:
        raise RuntimeError(f"CRM_PG_ENV_FILE must have 0600 permissions (no group/other access): {raw_path}")
    loaded: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        if text.startswith("export "):
            text = text[7:].strip()
        if "=" not in text:
            continue
        key, val = text.split("=", 1)
        key = key.strip()
        if not key.startswith("CRM_PG_"):
            continue
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        loaded[key] = val
    return loaded


def is_test_process() -> bool:
    return (
        "unittest" in sys.modules
        or "pytest" in sys.modules
        or bool(os.environ.get("PYTEST_CURRENT_TEST"))
        or os.environ.get("CRM_TEST_MODE") == "1"
    )


def validate_pg_ident(value: str, label: str = "identifier") -> str:
    cleaned = str(value or "").strip()
    if not VALID_PG_IDENT.fullmatch(cleaned):
        raise ValueError(f"Invalid PostgreSQL {label}: {value!r}")
    return cleaned


def _parse_int(name: str, default: int, *, minimum: int = 0) -> int:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        parsed = int(str(raw).strip())
    except ValueError as exc:
        raise RuntimeError(f"Invalid integer environment variable {name}={raw!r}") from exc
    if parsed < minimum:
        raise RuntimeError(f"Environment variable {name}={parsed} must be >= {minimum}")
    return parsed


def _is_isolated_test_target(dsn: str, host: str, database: str, schema: str) -> bool:
    if os.environ.get("CRM_PG_ALLOW_TEST") == "1":
        return True
    host_l = host.lower()
    dsn_l = dsn.lower()
    if host.startswith("/tmp/crm-pg-rehearsal-") or "/tmp/crm-pg-rehearsal-" in dsn:
        return True
    if host.startswith("/var/folders/") and "crm-pg" in host_l:
        return True
    for candidate in (database, schema):
        low = candidate.lower()
        if "test" in low or "rehearsal" in low or low.startswith("p3_"):
            return True
    if "dbname=test" in dsn_l or "rehearsal" in dsn_l:
        return True
    return False


def postgres_config(*, schema: str | None = None, require: bool = False) -> dict | None:
    """Load PostgreSQL runtime configuration from environment variables.

    Returns None when unconfigured and require=False; raises RuntimeError on
    incomplete or unsafe configuration when configured or require=True.
    """
    file_defaults = _load_env_file_defaults()

    def _get(name: str) -> str | None:
        val = os.environ.get(name)
        if val is not None and str(val).strip() != "":
            return val
        return file_defaults.get(name)

    def _get_int(name: str, default: int, *, minimum: int = 0) -> int:
        raw = _get(name)
        if raw is None or not str(raw).strip():
            return default
        try:
            parsed = int(str(raw).strip())
        except ValueError as exc:
            raise RuntimeError(f"Invalid integer environment variable {name}={raw!r}") from exc
        if parsed < minimum:
            raise RuntimeError(f"Environment variable {name}={parsed} must be >= {minimum}")
        return parsed

    dsn = str(_get("CRM_PG_DSN") or "").strip()
    host = str(_get("CRM_PG_HOST") or "").strip()
    port = _get_int("CRM_PG_PORT", 5432, minimum=1)
    database = str(_get("CRM_PG_DATABASE") or _get("CRM_PG_DB") or "").strip()
    user = str(_get("CRM_PG_USER") or "").strip()
    password = _get("CRM_PG_PASSWORD")
    target_schema = validate_pg_ident(
        schema if schema is not None else (_get("CRM_PG_SCHEMA") or "public"),
        "schema",
    )

    if not dsn and not any((host, database, user)):
        if require:
            raise RuntimeError(
                "CRM_DB_ENGINE=postgresql requires CRM_PG_DSN or "
                "CRM_PG_HOST/CRM_PG_DATABASE/CRM_PG_USER configuration"
            )
        return None

    if dsn:
        conninfo = dsn
    else:
        if not host or not database or not user:
            raise RuntimeError(
                "Incomplete PostgreSQL configuration: CRM_PG_HOST, CRM_PG_DATABASE, "
                "and CRM_PG_USER are all required when CRM_PG_DSN is unset"
            )
        parts = [f"host={host}", f"port={port}", f"dbname={database}", f"user={user}"]
        if password is not None and password != "":
            parts.append(f"password={password}")
        conninfo = " ".join(parts)

    pool_min = _get_int("CRM_PG_POOL_MIN", 1, minimum=1)
    pool_max = _get_int("CRM_PG_POOL_MAX", max(24, pool_min), minimum=pool_min)
    connect_timeout = _get_int("CRM_PG_CONNECT_TIMEOUT", 10, minimum=1)
    lock_timeout_ms = _get_int("CRM_PG_LOCK_TIMEOUT_MS", 5000, minimum=0)
    statement_timeout_ms = _get_int("CRM_PG_STATEMENT_TIMEOUT_MS", 60000, minimum=0)
    idle_tx_timeout_s = _get_int("CRM_PG_IDLE_TX_TIMEOUT_S", 300, minimum=0)

    if is_test_process() and not _is_isolated_test_target(dsn, host, database, target_schema):
        raise RuntimeError("测试进程禁止连接未隔离的 PostgreSQL 数据库")

    return {
        "dsn": dsn,
        "host": host,
        "port": port,
        "database": database,
        "user": user,
        "conninfo": conninfo,
        "schema": target_schema,
        "pool_min": pool_min,
        "pool_max": pool_max,
        "connect_timeout": connect_timeout,
        "lock_timeout_ms": lock_timeout_ms,
        "statement_timeout_ms": statement_timeout_ms,
        "idle_tx_timeout_s": idle_tx_timeout_s,
    }
