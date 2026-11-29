"""S1 engine-bound runtime factory for the existing isolated PG backend.

Production PostgreSQL is intentionally not enabled here. The current
RuntimePool enforces its private endpoint and role allowlist. Do not use
this factory to authorize a Worker or to switch a live database.
"""
from contextlib import contextmanager

from database_engine_config import selected_engine


@contextmanager
def open_runtime(*,sqlite_path=None,postgres_root=None,postgres_role=None,
                 postgres_password=None,postgres_schema_contract=None,**pool_options):
    """Select exactly one backend at startup; close it on all exit paths.

    SQLite yields its existing connection, PG yields its existing pool.
    Callers must use the corresponding repository/transaction contract.
    No implicit credentials, connection fallback, commit or retry.
    """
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
