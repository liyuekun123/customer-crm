"""Production and test PostgreSQL configuration loader with fail-closed safety guards."""
from __future__ import annotations

import os
import re
import sys

VALID_PG_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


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
    dsn = str(os.environ.get("CRM_PG_DSN") or "").strip()
    host = str(os.environ.get("CRM_PG_HOST") or "").strip()
    port = _parse_int("CRM_PG_PORT", 5432, minimum=1)
    database = str(os.environ.get("CRM_PG_DATABASE") or os.environ.get("CRM_PG_DB") or "").strip()
    user = str(os.environ.get("CRM_PG_USER") or "").strip()
    password = os.environ.get("CRM_PG_PASSWORD")
    target_schema = validate_pg_ident(
        schema if schema is not None else (os.environ.get("CRM_PG_SCHEMA") or "public"),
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

    pool_min = _parse_int("CRM_PG_POOL_MIN", 1, minimum=1)
    pool_max = _parse_int("CRM_PG_POOL_MAX", max(10, pool_min), minimum=pool_min)
    connect_timeout = _parse_int("CRM_PG_CONNECT_TIMEOUT", 5, minimum=1)
    lock_timeout_ms = _parse_int("CRM_PG_LOCK_TIMEOUT_MS", 5000, minimum=0)
    statement_timeout_ms = _parse_int("CRM_PG_STATEMENT_TIMEOUT_MS", 30000, minimum=0)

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
    }
