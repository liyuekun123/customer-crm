"""Short final-write fence for the isolated recovery writer.

READ COMMITTED rechecks alone allow another writer to change facts after
validation. The fence covers every declared database dependency, including
phantom inserts, regardless of whether the other writer uses our repository.
It is deliberately conservative; production sizing and lock policy are not
approved by this rehearsal. No external calls belong inside this fence.
"""
import hashlib
import os
from pathlib import Path

FUNCTION="lock_recovery_writer_facts"
EXTRA=("active_task_reservations","display_id_counters","crm_intake_research_jobs","crm_qev_api_audit","crm_qev_api_evidence","crm_card_application_evidence")
OPTIONAL=("personal_email_immediate_intents",)

def relations(conn,schema):
    from postgres_recovery_draft_swap import GRANTS
    names=set(GRANTS)|set(EXTRA)
    for name in OPTIONAL:
        if conn.execute("SELECT pg_catalog.to_regclass(%s)",(schema+"."+name,)).fetchone()[0] is not None:
            names.add(name)
    return tuple(sorted(names))

def fingerprint(names):
    return hashlib.sha256("\n".join(names).encode()).hexdigest()

def install(conn,schema,*,owner,grantee,claim_grantee=None,dependency_grantee=None,intake_grantee=None,intake_research_grantee=None,intake_result_grantee=None):
    """Offline candidate DDL; caller owns the private migration transaction."""
    from psycopg import sql
    from postgres_rehearsal_adapter import require_transaction
    require_transaction(conn)
    if os.environ.get("CRM_TEST_MODE")!="1":raise PermissionError("Isolated fence only")
    data,network=conn.execute("SELECT current_setting('data_directory'),inet_server_addr()").fetchone()
    root=Path(data).resolve().parent
    if (network is not None or root.parent!=Path("/tmp").resolve()
        or not root.name.startswith("crm-pg-rehearsal-")
        or not (root/"REHEARSAL_ONLY").is_file()):
        raise PermissionError("Private rehearsal cluster required")
    ident=sql.Identifier
    names=relations(conn,schema)
    role=conn.execute("""SELECT rolcanlogin,rolsuper,rolcreaterole,rolcreatedb,rolbypassrls
        FROM pg_catalog.pg_roles WHERE rolname=%s""",(owner,)).fetchone()
    if role is None or any(role):raise PermissionError("Restricted NOLOGIN fence owner required")
    conn.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(ident(schema),ident(owner)))
    tables=sql.SQL(",").join(ident(schema,t) for t in names)
    # The definer has lock privilege, not the application login. No
    # caller-controlled SQL, table name or lock mode is accepted.
    conn.execute(sql.SQL("GRANT UPDATE ON TABLE {} TO {}").format(tables,ident(owner)))
    roles=tuple(x for x in (grantee,claim_grantee,dependency_grantee,intake_grantee,intake_research_grantee,intake_result_grantee) if x is not None)
    body="""BEGIN
      IF session_user::text NOT IN ("""+sql.SQL(",").join(map(sql.Literal,roles)).as_string(conn)+""") OR
         current_setting('transaction_read_only') <> 'off' OR
         current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'writer fence role or transaction denied' USING ERRCODE='42501';
      END IF;
      LOCK TABLE """+tables.as_string(conn)+""" IN EXCLUSIVE MODE NOWAIT;
      RETURN """+sql.Literal(fingerprint(names)).as_string(conn)+""";
    END"""
    fn=ident(schema,FUNCTION)
    conn.execute(sql.SQL("CREATE FUNCTION {}() RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path TO pg_catalog,pg_temp AS {}").format(fn,sql.Literal(body)))
    conn.execute(sql.SQL("ALTER FUNCTION {}() OWNER TO {}").format(fn,ident(owner)))
    conn.execute(sql.SQL("REVOKE ALL ON FUNCTION {}() FROM PUBLIC").format(fn))
    for role in roles:
        conn.execute(sql.SQL("GRANT EXECUTE ON FUNCTION {}() TO {}").format(fn,ident(role)))

def acquire(conn):
    from postgres_rehearsal_adapter import require_transaction
    from psycopg import sql
    require_transaction(conn)
    if os.environ.get("CRM_TEST_MODE")!="1":raise PermissionError("Isolated fence only")
    schema="p3_prospect"
    names=relations(conn,schema)
    actual=conn.execute(sql.SQL("SELECT {}()").format(sql.Identifier(schema,FUNCTION))).fetchone()[0]
    if actual!=fingerprint(names):raise RuntimeError("recovery_writer_fence_contract_changed")
