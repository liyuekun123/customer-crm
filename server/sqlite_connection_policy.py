"""Explicit SQLite connection/transaction primitives; no business side effects.

Connection context managers in sqlite3 do NOT close the connection. Callers
own it or use contextlib.closing. Preserve caller-specific isolation/timeout;
do not set journal mode, synchronous, or retry any transaction body/commit.
"""
import os
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
import sqlite3
import sqlite_performance_monitor as METRICS

CRM_TIMEOUT = 20
MAIL_QUEUE_TIMEOUT = 8


_report_readonly = ContextVar("crm_report_readonly", default=False)

@contextmanager
def report_read_only():
    """Only the current statistics execution context may open read-only DBs."""
    token = _report_readonly.set(True)
    try:
        yield
    finally:
        _report_readonly.reset(token)

def is_report_read_only():
    return _report_readonly.get()


def _should_route_to_postgres(path) -> bool:
    from database_engine_config import selected_engine
    if selected_engine() != "postgresql":
        return False
    from legacy_archive_guard import is_frozen
    resolved = os.path.realpath(os.fspath(path))
    if is_frozen(resolved):
        return False
    name = os.path.basename(resolved).lower()
    if name in {
        "isolated_outbox.sqlite3",
        "control.sqlite3",
        "lanjing_outbox.db",
        "iris_email_outbox.db",
        "outbox.db",
        "luoke_crm.db",
    }:
        return False
    from db import LANJING_PRODUCTION_DB_PATH
    configured = os.environ.get("CRM_DB")
    targets = {LANJING_PRODUCTION_DB_PATH}
    if configured:
        targets.add(os.path.realpath(configured))
    return resolved in targets


def open_connection(path, *, mode, timeout, rows=False, foreign_keys=False,
                    isolation_level=""):
    if is_report_read_only():
        mode = "ro"
    if mode not in ("ro", "rw", "create"):
        raise ValueError("Explicit SQLite mode required")
    if not 0 <= timeout <= 60:
        raise ValueError("SQLite timeout out of range")
    if _should_route_to_postgres(path):
        from database_runtime_factory import open_pg_connection
        return open_pg_connection(read_only=(mode == "ro"))
    if mode != "ro":
        from db import _assert_safe_db_path
        from legacy_archive_guard import is_frozen
        _assert_safe_db_path(os.fspath(path))
        if is_frozen(path):
            raise PermissionError("Frozen database is read-only")
    target = os.fspath(path) if mode == "create" else Path(path).resolve().as_uri() + "?mode=" + mode
    conn = sqlite3.connect(target, uri=mode != "create", timeout=timeout,
                           isolation_level=isolation_level, factory=METRICS.factory_for(path))
    try:
        if rows:
            conn.row_factory = sqlite3.Row
        if foreign_keys:
            conn.execute("PRAGMA foreign_keys=ON")
        if mode == "ro":
            conn.execute("PRAGMA query_only=ON")
        return conn
    except BaseException:
        conn.close()
        raise


def read_only(path, *, timeout=5, rows=False, foreign_keys=False):
    return open_connection(path, mode="ro", timeout=timeout, rows=rows,
                           foreign_keys=foreign_keys)


def is_lock_conflict(exc):
    return isinstance(exc, sqlite3.OperationalError) and (
        (getattr(exc, "sqlite_errorcode", 0) or 0) & 0xff
    ) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def begin_write(conn):
    """Acquire the write reservation once, before doing any external work.

    SQLite's per-connection busy handler already bounds lock acquisition.
    No callback, automatic replay, COMMIT retry, or SMTP retry is provided.
    """
    if getattr(conn, "_is_pg_compat", False):
        if getattr(conn, "_dirty_writes", False) or getattr(conn, "_tx_depth", 0) > 0:
            raise RuntimeError("Nested write transaction not allowed")
        conn.execute("BEGIN IMMEDIATE")
        return
    if conn.in_transaction:
        raise RuntimeError("Nested write transaction not allowed")
    conn.execute("BEGIN IMMEDIATE")


def require_no_transaction(conn):
    """Fail closed before invoking a network-capable step on this connection."""
    if getattr(conn, "_is_pg_compat", False):
        if getattr(conn, "_dirty_writes", False) or getattr(conn, "_tx_depth", 0) > 0:
            raise RuntimeError("External work forbidden inside open write transaction")
        if conn.in_transaction:
            conn.commit()
        return
    if conn.in_transaction:
        raise RuntimeError("External work forbidden inside open SQLite transaction")


@contextmanager
def read_snapshot(conn):
    """Short coherent read across multiple queries; never commit caller work.

    Only for pure read projections. Reuse the caller's transaction when one
    exists (notably an atomic write admission). Otherwise own a deferred
    read transaction and release it even on exceptions.
    """
    if getattr(conn, "_is_pg_compat", False):
        with conn.read_snapshot():
            yield
        return
    owned=not conn.in_transaction
    if owned:
        conn.execute("BEGIN")
    try:
        yield
    finally:
        if owned:
            conn.rollback()
