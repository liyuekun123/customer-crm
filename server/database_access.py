"""Explicit database contracts, with SQLite as the only active backend.

No automatic SQL conversion, driver detection, new connection or commit.
PostgreSQL templates below are review candidates for the isolated P2-3
adapter, not a runnable PostgreSQL backend. SQLite transaction and row
semantics are preserved by the active implementation.
"""
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import re
import sqlite3
import threading
import time

import sqlite_connection_policy as SQLITE

SCHEMA_CACHE_TTL_SECONDS = 60.0
_SCHEMA_CACHE_LOCK = threading.Lock()
_TABLE_EXISTS_CACHE: dict[tuple[str, str], float] = {}
_TABLE_COLUMNS_CACHE: dict[tuple[str, str], tuple[frozenset[str], float]] = {}

try:
    import psycopg as _psycopg
    DBError: type[Exception] = _psycopg.Error
except ImportError:
    DBError = sqlite3.Error


@dataclass(frozen=True)
class Statement:
    sqlite: str
    postgres_candidate: str
    parameters: tuple[str,...]

    def bind(self, values, *, dialect="sqlite"):
        if set(values)!=set(self.parameters):
            raise ValueError("Incorrect statement parameter set")
        if dialect=="sqlite":return self.sqlite,dict(values)
        if dialect=="postgresql":return self.postgres_candidate,dict(values)
        raise ValueError("Unsupported dialect")

    def execute(self,conn,**values):
        sql,args=self.bind(values,dialect=db_dialect(conn))
        return conn.execute(sql,args)


# Explicit named driver bindings, never replace question marks in arbitrary
# SQL, strings, comments or PostgreSQL JSON operators.
ENSURE_LEASE=Statement(
    """INSERT OR IGNORE INTO email_account_sync_leases
       (account_id,stream,folder,lease_expires_at) VALUES(:account,:stream,:folder,0)""",
    """INSERT INTO email_account_sync_leases
       (account_id,stream,folder,lease_expires_at) VALUES(%(account)s,%(stream)s,%(folder)s,0)
       ON CONFLICT(account_id,stream,folder) DO NOTHING""",
    ("account","stream","folder"))
CLAIM_LEASE=Statement(
    """UPDATE email_account_sync_leases SET lease_token=:token,worker_id=:worker,
       lease_expires_at=:expires WHERE account_id=:account AND stream=:stream AND folder=:folder
       AND (lease_token IS NULL OR lease_expires_at<=:now)""",
    """UPDATE email_account_sync_leases SET lease_token=%(token)s,worker_id=%(worker)s,
       lease_expires_at=%(expires)s WHERE account_id=%(account)s AND stream=%(stream)s AND folder=%(folder)s
       AND (lease_token IS NULL OR lease_expires_at<=%(now)s)""",
    ("token","worker","expires","account","stream","folder","now"))
QUEUE_DUE=Statement(
    """SELECT * FROM outbox WHERE status='scheduled' AND send_at_cst<=:at AND mode=:mode
       AND (:email_id IS NULL OR external_id=:email_id)
       ORDER BY send_at_cst,external_id LIMIT 1""",
    """SELECT * FROM outbox WHERE status='scheduled' AND send_at_cst<=%(at)s AND mode=%(mode)s
       AND (CAST(%(email_id)s AS text) IS NULL OR external_id=%(email_id)s)
       ORDER BY send_at_cst,external_id LIMIT 1 FOR UPDATE SKIP LOCKED""",
    ("at","mode","email_id"))
QUEUE_CLAIM=Statement(
    """UPDATE outbox SET status='sending',attempt_count=1,smtp_message_id=msgid,
       last_attempt_at=:attempt_at,updated_at=:updated_at WHERE external_id=:email_id
       AND status='scheduled' AND mode=:mode AND attempt_count=0""",
    """UPDATE outbox SET status='sending',attempt_count=1,smtp_message_id=msgid,
       last_attempt_at=%(attempt_at)s,updated_at=%(updated_at)s WHERE external_id=%(email_id)s
       AND status='scheduled' AND mode=%(mode)s AND attempt_count=0""",
    ("attempt_at","updated_at","email_id","mode"))
QUEUE_ROW=Statement("SELECT * FROM outbox WHERE external_id=:email_id",
                    "SELECT * FROM outbox WHERE external_id=%(email_id)s",("email_id",))


def db_dialect(conn) -> str:
    """Return 'postgresql' or 'sqlite' explicitly from the connection object."""
    if conn is None:
        return "sqlite"
    dialect = getattr(conn, "dialect", None)
    if dialect in ("sqlite", "postgresql"):
        return dialect
    mod = type(conn).__module__ or ""
    if mod.startswith("psycopg"):
        return "postgresql"
    return "sqlite"


def conn_in_transaction(conn) -> bool:
    if conn is None:
        return False
    return bool(getattr(conn, "in_transaction", False))


def sql_for(conn, *, sqlite: str, pg: str) -> str:
    return pg if db_dialect(conn) == "postgresql" else sqlite


def _pg_schema_cache_key_scope(conn) -> str | None:
    schema = str(getattr(conn, "schema", "") or "").strip()
    if not schema:
        return None
    info = getattr(conn, "info", None)
    host = str(getattr(info, "host", "") or "")
    port = str(getattr(info, "port", "") or "")
    dbname = str(getattr(info, "dbname", "") or "")
    return f"pg:{host}:{port}:{dbname}:{schema}"


def _pg_schema_cache_scope(conn) -> str | None:
    if db_dialect(conn) != "postgresql":
        return None
    if getattr(conn, "_dirty_writes", False):
        return None
    return _pg_schema_cache_key_scope(conn)


def invalidate_schema_cache(conn=None) -> None:
    with _SCHEMA_CACHE_LOCK:
        if conn is None:
            _TABLE_EXISTS_CACHE.clear()
            _TABLE_COLUMNS_CACHE.clear()
            return
        scope = _pg_schema_cache_key_scope(conn)
        if scope is None:
            _TABLE_EXISTS_CACHE.clear()
            _TABLE_COLUMNS_CACHE.clear()
            return
        for k in [key for key in _TABLE_EXISTS_CACHE if key[0] == scope]:
            _TABLE_EXISTS_CACHE.pop(k, None)
        for k in [key for key in _TABLE_COLUMNS_CACHE if key[0] == scope]:
            _TABLE_COLUMNS_CACHE.pop(k, None)


def table_columns(conn, table: str) -> set[str]:
    ident = identifier(table)
    if db_dialect(conn) == "postgresql":
        scope = _pg_schema_cache_scope(conn)
        cache_key = (scope, table.lower()) if scope else None
        now_mono = time.monotonic()
        if cache_key is not None:
            with _SCHEMA_CACHE_LOCK:
                cached = _TABLE_COLUMNS_CACHE.get(cache_key)
                if cached is not None and (now_mono - cached[1]) <= SCHEMA_CACHE_TTL_SECONDS:
                    return set(cached[0])
        rows = conn.execute(
            """SELECT column_name FROM information_schema.columns
               WHERE table_schema = ANY(current_schemas(false)) AND table_name = %s""",
            (table,),
        ).fetchall()
        cols = {str(r[0]) for r in rows}
        if cache_key is not None and cols:
            with _SCHEMA_CACHE_LOCK:
                _TABLE_COLUMNS_CACHE[cache_key] = (frozenset(cols), now_mono)
        return cols
    return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({ident})").fetchall()}


def is_lock_conflict(exc: BaseException) -> bool:
    if SQLITE.is_lock_conflict(exc):
        return True
    try:
        from postgres_runtime_pool import error_kind
        return error_kind(exc) in ("lock_timeout", "transaction_conflict", "deadlock", "serialization")
    except Exception:
        return False


def table_exists(conn,table):
    if db_dialect(conn)=="postgresql":
        scope = _pg_schema_cache_scope(conn)
        cache_key = (scope, str(table).lower()) if scope else None
        now_mono = time.monotonic()
        if cache_key is not None:
            with _SCHEMA_CACHE_LOCK:
                ts = _TABLE_EXISTS_CACHE.get(cache_key)
                if ts is not None and (now_mono - ts) <= SCHEMA_CACHE_TTL_SECONDS:
                    return True
        exists = conn.execute(
            """SELECT 1 FROM information_schema.tables
               WHERE table_schema = ANY(current_schemas(false)) AND table_name = %s LIMIT 1""",
            (table,)).fetchone() is not None
        if exists and cache_key is not None:
            with _SCHEMA_CACHE_LOCK:
                _TABLE_EXISTS_CACHE[cache_key] = now_mono
        return exists
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                        (table,)).fetchone() is not None


def main_database_path(conn):
    """Physical identity for the SQLite-local config store; no PG fallback."""
    if not isinstance(conn,sqlite3.Connection):return None
    file=next((r[2] for r in conn.execute("PRAGMA database_list").fetchall() if r[1]=="main"),"")
    return Path(file) if file else None


def reserve_approval_write(conn):
    """Same caller-owned transaction boundary as before.

    Serializes approval cap + insert across all owners and company/per-account
    mode changes via transaction-scoped advisory lock on PostgreSQL.
    No automatic transaction retry, no external work under this boundary.
    """
    if db_dialect(conn)=="postgresql":
        if getattr(conn, "_is_pg_compat", False):
            conn.execute("BEGIN IMMEDIATE")
        elif not conn_in_transaction(conn):
            conn.execute("BEGIN")
        conn.execute("SELECT pg_advisory_xact_lock(76431001)")
        return
    if not conn.in_transaction:SQLITE.begin_write(conn)


@contextmanager
def begin_write(conn):
    if db_dialect(conn)=="postgresql":
        if hasattr(conn,"begin_write"):
            with conn.begin_write():
                yield conn
            return
        from postgres_runtime_pool import _transaction_on
        with _transaction_on(conn,read_only=False):
            yield conn
        return
    if conn.in_transaction:
        yield conn
        return
    SQLITE.begin_write(conn)
    try:
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def read_snapshot(conn):
    if db_dialect(conn)=="postgresql":
        if hasattr(conn,"read_snapshot"):
            return conn.read_snapshot()
        from postgres_runtime_pool import _transaction_on
        return _transaction_on(conn,read_only=True)
    return SQLITE.read_snapshot(conn)


def require_write_transaction(conn):
    if db_dialect(conn)=="postgresql":
        from postgres_rehearsal_adapter import require_transaction
        return require_transaction(conn)
    if not conn.in_transaction:raise RuntimeError("Caller must own a write transaction")


def acquire_inbound_lease(conn,*,account,stream,folder,token,worker,now,expires):
    require_write_transaction(conn)
    ENSURE_LEASE.execute(conn,account=account,stream=stream,folder=folder)
    return CLAIM_LEASE.execute(conn,token=token,worker=worker,expires=expires,
        account=account,stream=stream,folder=folder,now=now).rowcount


def due_queue_row(conn,*,at,mode,email_id):
    require_write_transaction(conn)
    return QUEUE_DUE.execute(conn,at=at,mode=mode,email_id=email_id).fetchone()


def claim_queue_row(conn,*,email_id,mode,attempt_at,updated_at):
    require_write_transaction(conn)
    return QUEUE_CLAIM.execute(conn,email_id=email_id,mode=mode,
                              attempt_at=attempt_at,updated_at=updated_at).rowcount


def queue_row(conn,email_id):
    return QUEUE_ROW.execute(conn,email_id=email_id).fetchone()


def identifier(value):
    if not isinstance(value,str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*",value):
        raise ValueError("Invalid SQL identifier")
    return value


def last_display_id(conn,table,prefix):
    # Preserve historical numeric display ID ordering; this is NOT an atomic
    # ID allocator. PG must use a sequence or locked counter for allocation.
    tbl=identifier(table)
    if db_dialect(conn)=="postgresql":
        return conn.execute(f"SELECT id FROM {tbl} WHERE id LIKE %s "
                            "ORDER BY LENGTH(id) DESC, id DESC LIMIT 1",(prefix+"-%",)).fetchone()
    return conn.execute(f"SELECT id FROM {tbl} WHERE id LIKE ? "
                        "ORDER BY LENGTH(id) DESC, id DESC LIMIT 1",(prefix+"-%",)).fetchone()


def display_id_exists(conn,table,candidate):
    tbl=identifier(table)
    if db_dialect(conn)=="postgresql":
        return conn.execute(f"SELECT 1 FROM {tbl} WHERE id=%s",(candidate,)).fetchone() is not None
    return conn.execute(f"SELECT 1 FROM {tbl} WHERE id=?",(candidate,)).fetchone() is not None

_APPROVAL_TABLES={
    "email_outbox":("COALESCE(NULLIF(e.sales_owner_user_id,''),c.owner_user_id)"," AND e.review_held_at IS NULL"),
    "whatsapp_outbox":("c.owner_user_id",""),
}


def pending_approval_count(conn,table,*,owner_user_id=None,dialect=None):
    effective_dialect=dialect or db_dialect(conn)
    owner,held=_APPROVAL_TABLES[table]
    where=" WHERE e.approval_status='awaiting_approval' AND e.status NOT IN ('sent','cancelled')"+held
    if owner_user_id:
        marker={"sqlite":":owner","postgresql":"%(owner)s"}[effective_dialect]
        sql="SELECT COUNT(*) FROM "+table+" e JOIN customers c ON c.id=e.customer_id"+where+" AND "+owner+"="+marker
        return int(conn.execute(sql,{"owner":owner_user_id}).fetchone()[0])
    return int(conn.execute("SELECT COUNT(*) FROM "+table+" e"+where).fetchone()[0])


def pending_approval_groups(conn,channel):
    table={"email":"email_outbox","whatsapp":"whatsapp_outbox"}[channel]
    owner,held=_APPROVAL_TABLES[table]
    return conn.execute(
        "SELECT CASE WHEN c.id IS NULL THEN 0 ELSE 1 END,"+owner+",COUNT(*)"
        " FROM "+table+" e LEFT JOIN customers c ON c.id=e.customer_id"
        " WHERE e.approval_status='awaiting_approval' AND e.status NOT IN ('sent','cancelled')"
        +held+" GROUP BY 1,2")


# SQLite-specific ordering and validation are named contracts, not generic
# lower()/cast(date) substitutes. PG's locale/null ordering and invalid date
# handling match SQLite's ASCII/date contracts below.
_ASCII_NAME_PG = "translate(c.name, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz') COLLATE \"C\" NULLS FIRST"
_ASCII_COUNTRY_PG = "translate(c.country, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz') COLLATE \"C\" NULLS FIRST"

CUSTOMER_ORDERS={
    "priority":"c.priority ASC,c.name COLLATE NOCASE",
    "recent":"c.updated_at DESC,c.name COLLATE NOCASE",
    "name":"c.name COLLATE NOCASE",
    "country":"c.country COLLATE NOCASE,c.name COLLATE NOCASE",
}
CUSTOMER_ORDERS_PG={
    "priority":f"c.priority ASC NULLS FIRST,{_ASCII_NAME_PG}",
    "recent":f"c.updated_at DESC NULLS LAST,{_ASCII_NAME_PG}",
    "name":_ASCII_NAME_PG,
    "country":f"{_ASCII_COUNTRY_PG},{_ASCII_NAME_PG}",
}
VALID_TASK_DUE_DATE_SQL="t.due_date IS NOT NULL AND date(t.due_date) IS NOT NULL"
LATEST_APPROVAL_ANALYSIS_SQL="""(SELECT a.risk_flags_json FROM email_reply_analysis a
           WHERE a.reply_outbox_id=e.id ORDER BY a.rowid DESC LIMIT 1)
           AS ai_risk_flags_json,
         (SELECT a.status FROM email_reply_analysis a
           WHERE a.reply_outbox_id=e.id ORDER BY a.rowid DESC LIMIT 1)
           AS ai_analysis_status,
         (SELECT f.risk_flags_json FROM email_followup_generation f
           WHERE f.outbox_id=e.id ORDER BY f.rowid DESC LIMIT 1)
           AS followup_risk_flags_json"""
LATEST_APPROVAL_ANALYSIS_PG_SQL="""(SELECT a.risk_flags_json FROM email_reply_analysis a
           WHERE a.reply_outbox_id=e.id ORDER BY COALESCE(a.updated_at,a.created_at) DESC NULLS LAST,a.id DESC LIMIT 1)
           AS ai_risk_flags_json,
         (SELECT a.status FROM email_reply_analysis a
           WHERE a.reply_outbox_id=e.id ORDER BY COALESCE(a.updated_at,a.created_at) DESC NULLS LAST,a.id DESC LIMIT 1)
           AS ai_analysis_status,
         (SELECT f.risk_flags_json FROM email_followup_generation f
           WHERE f.outbox_id=e.id ORDER BY COALESCE(f.updated_at,f.created_at) DESC NULLS LAST,f.id DESC LIMIT 1)
           AS followup_risk_flags_json"""


def customer_order_sql(conn, order: str) -> str:
    if db_dialect(conn) == "postgresql":
        return CUSTOMER_ORDERS_PG[order]
    return CUSTOMER_ORDERS[order]


def valid_task_due_date_sql(conn, alias: str = "t") -> str:
    a = identifier(alias)
    if db_dialect(conn) == "postgresql":
        return (
            f"{a}.due_date IS NOT NULL "
            f"AND (pg_input_is_valid(btrim({a}.due_date), 'timestamp') "
            f"OR pg_input_is_valid(btrim({a}.due_date), 'date'))"
        )
    return f"{a}.due_date IS NOT NULL AND date({a}.due_date) IS NOT NULL"


def latest_approval_analysis_sql(conn) -> str:
    if db_dialect(conn) == "postgresql":
        return LATEST_APPROVAL_ANALYSIS_PG_SQL
    return LATEST_APPROVAL_ANALYSIS_SQL


def open_readonly(sqlite_path=None, *, timeout: float = 6, rows: bool = False):
    from database_engine_config import selected_engine
    if selected_engine() == "postgresql":
        from database_runtime_factory import open_pg_connection
        return open_pg_connection(read_only=True)
    if sqlite_path is None:
        from company_runtime_scope import selected_db
        sqlite_path = selected_db()
    return SQLITE.read_only(sqlite_path, timeout=timeout, rows=rows)


def is_readonly(conn) -> bool:
    if db_dialect(conn) == "postgresql":
        return bool(getattr(conn, "_query_only", False)) or (
            conn.execute("SHOW transaction_read_only").fetchone()[0] == "on"
        )
    return bool(conn.execute("PRAGMA query_only").fetchone()[0])
