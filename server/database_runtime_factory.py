"""Unified dual-engine runtime factory (SQLite default + fail-closed PostgreSQL).

When CRM_DB_ENGINE=sqlite (default), returns sqlite3 connections as before.
When CRM_DB_ENGINE=postgresql, supports both:
  1. Isolated P3 rehearsal RuntimePool (explicit postgres_root/role/password/contract).
  2. Configured unified PostgreSQL runtime (CRM_PG_DSN or CRM_PG_HOST/DB/USER).
Missing/invalid PG config always fails closed without falling back to SQLite.
"""
import atexit
from contextlib import contextmanager
import threading

from database_engine_config import selected_engine

_POOL_LOCK = threading.Lock()
_PG_POOLS: dict[tuple, tuple] = {}


def _pg_pool_key(cfg: dict) -> tuple:
    return (
        cfg["conninfo"],
        cfg["schema"],
        cfg["pool_min"],
        cfg["pool_max"],
        cfg["connect_timeout"],
        cfg["lock_timeout_ms"],
        cfg["statement_timeout_ms"],
    )


def _create_pg_pool(cfg: dict):
    try:
        from psycopg import pq, sql
        from psycopg_pool import ConnectionPool
    except ImportError as exc:
        raise RuntimeError(
            "PostgreSQL engine requires psycopg and psycopg_pool packages"
        ) from exc

    schema = cfg["schema"]
    lock_ms = int(cfg["lock_timeout_ms"])
    stmt_ms = int(cfg["statement_timeout_ms"])
    idle_tx_s = int(cfg.get("idle_tx_timeout_s", 300))

    def configure(conn):
        conn.execute(
            sql.SQL("SET search_path TO {}, pg_catalog").format(sql.Identifier(schema))
        )
        conn.execute("SET TIME ZONE 'UTC'")
        conn.execute(f"SET idle_in_transaction_session_timeout = '{idle_tx_s}s'")
        conn.execute(f"SET lock_timeout = {lock_ms}")
        conn.execute(f"SET statement_timeout = {stmt_ms}")
        if conn.info.transaction_status != pq.TransactionStatus.IDLE:
            conn.commit()

    def reset(conn):
        if conn.info.transaction_status != pq.TransactionStatus.IDLE:
            conn.rollback()
        conn.execute(
            sql.SQL("SET search_path TO {}, pg_catalog").format(sql.Identifier(schema))
        )
        if conn.info.transaction_status != pq.TransactionStatus.IDLE:
            conn.commit()

    return ConnectionPool(
        conninfo=cfg["conninfo"],
        min_size=cfg["pool_min"],
        max_size=cfg["pool_max"],
        open=True,
        configure=configure,
        reset=reset,
        check=ConnectionPool.check_connection,
        kwargs={
            "connect_timeout": cfg["connect_timeout"],
            "autocommit": False,
        },
    )


def open_pg_connection(*, schema: str | None = None, read_only: bool = False):
    """Obtain a pooled PGCompatConnection from CRM_PG_* / CRM_PG_DSN settings."""
    from postgres_compat import PGCompatConnection
    from postgres_config import postgres_config

    cfg = postgres_config(schema=schema, require=True)
    key = _pg_pool_key(cfg)
    with _POOL_LOCK:
        entry = _PG_POOLS.get(key)
        if entry is None or entry[0].closed:
            pool = _create_pg_pool(cfg)
            _PG_POOLS[key] = (pool, cfg["schema"])
        else:
            pool = entry[0]
    raw_conn = pool.getconn(timeout=max(0.2, float(cfg["connect_timeout"])))
    try:
        return PGCompatConnection(raw_conn, schema=cfg["schema"], pool=pool, read_only=read_only)
    except BaseException:
        pool.putconn(raw_conn)
        raise


def close_pg_pools() -> None:
    """Close all cached PostgreSQL pools cleanly (used on shutdown and in tests)."""
    with _POOL_LOCK:
        pools = list(_PG_POOLS.values())
        _PG_POOLS.clear()
    for pool, _ in pools:
        if not pool.closed:
            pool.close()


atexit.register(close_pg_pools)


@contextmanager
def open_runtime(*,sqlite_path=None,postgres_root=None,postgres_role=None,
                 postgres_password=None,postgres_schema_contract=None,**pool_options):
    """Select exactly one backend at startup; close it on all exit paths."""
    engine=selected_engine()
    if engine=="sqlite":
        if any(v is not None for v in (postgres_root,postgres_role,postgres_password,postgres_schema_contract)) or pool_options:
            raise ValueError("PostgreSQL configuration supplied for SQLite runtime")
        from db import get_conn
        conn=get_conn(sqlite_path)
        try:
            yield conn
        finally:
            conn.close()
        return
    if sqlite_path is not None:
        raise ValueError("SQLite path supplied for PostgreSQL runtime")
    if postgres_root is None and postgres_role is None and postgres_password is None and postgres_schema_contract is None and not pool_options:
        conn = open_pg_connection()
        try:
            yield conn
        finally:
            conn.close()
        return
    if postgres_root is None or not postgres_role or not postgres_password:
        raise ValueError("Explicit PostgreSQL endpoint and role configuration required")
    if not isinstance(postgres_schema_contract,dict) or not postgres_schema_contract:
        raise ValueError("Explicit PostgreSQL schema contract required")
    from postgres_runtime_pool import RuntimePool
    from postgres_schema_preflight import verify_schema_shape
    with RuntimePool(postgres_root,postgres_role,postgres_password,**pool_options) as pool:
        with pool.transaction(read_only=True) as conn:
            verify_schema_shape(conn,schema=pool.schema,role=pool.role,expected=postgres_schema_contract)
        yield pool
