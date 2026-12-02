"""Explicit Provider audit runtime, separate from draft transactions.

Only the isolated runtime is enabled. A failed/unknown commit propagates to
the caller; never retry a paid Provider request to recover its audit.
"""
from contextlib import contextmanager
from contextvars import ContextVar
import os
from provider_audit_repository import ProviderAuditRepository,AUDIT_FIELDS
from postgres_rehearsal_adapter import require_transaction

ROLE="p3_provider_audit"
SCHEMA="p3_prospect"
METRICS=("audit_id","input_bytes","skill_bytes","context_bytes","context_metrics_json")
GRANTS={
    "provider_call_audit":{"SELECT":",".join(AUDIT_FIELDS),"INSERT":",".join(AUDIT_FIELDS),"UPDATE":",".join(AUDIT_FIELDS[1:])},
    "provider_prompt_context_audit":{"SELECT":",".join(METRICS),"INSERT":",".join(METRICS),"UPDATE":",".join(METRICS[1:])},
}
_POOL=ContextVar("postgres_provider_audit_pool",default=None)

def _check(conn,*,read_only):
    require_transaction(conn)
    identity=conn.execute("SELECT session_user::text,current_user::text,current_setting('transaction_read_only'),current_setting('transaction_isolation')").fetchone()
    if tuple(identity)!=(ROLE,ROLE,"on" if read_only else "off","repeatable read" if read_only else "read committed"):
        raise PermissionError("Unexpected Provider audit runtime identity")
    for table in GRANTS:
        relation=conn.execute("""SELECT n.nspname,c.relkind FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n
            ON n.oid=c.relnamespace WHERE c.oid=pg_catalog.to_regclass(%s)""",(table,)).fetchone()
        if not relation or tuple(relation)!=(SCHEMA,"r"):raise PermissionError("Unexpected Provider audit relation")

@contextmanager
def audit_scope(pool):
    from database_engine_config import selected_engine
    from postgres_worker_preflight import missing_prerequisites
    if os.environ.get("CRM_TEST_MODE")!="1" or selected_engine()!="postgresql":
        raise PermissionError("Isolated Provider audit scope only")
    with pool.transaction(read_only=True) as c:
        _check(c,read_only=True)
        if missing_prerequisites(c,"provider_audit"):raise PermissionError("Missing Provider audit privileges")
    token=_POOL.set(pool)
    try:yield
    finally:_POOL.reset(token)

def persist(meta,*,status,error=None):
    pool=_POOL.get()
    from email_ai_provider import _write_provider_audit
    if pool is None:
        from postgres_config import postgres_config
        if postgres_config(require=False) is None:
            raise RuntimeError("Explicit PostgreSQL Provider audit scope required")
        import database_access as DB_ACCESS
        from database_runtime_factory import open_pg_connection
        conn=open_pg_connection()
        try:
            with DB_ACCESS.begin_write(conn):
                _write_provider_audit(conn,meta,status=status,error=error,repository=ProviderAuditRepository(conn,dialect="postgresql"))
            return True
        finally:
            conn.close()
    with pool.transaction() as c:
        _check(c,read_only=False)
        _write_provider_audit(c,meta,status=status,error=error,repository=ProviderAuditRepository(c,dialect="postgresql"))
    return True
