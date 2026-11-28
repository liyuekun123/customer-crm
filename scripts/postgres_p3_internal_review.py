"""Private evidence fence for the local review lane, not production DDL."""
from postgres_p3_approval_schema import require_private_admin
from postgres_p3_permissions import definer
from postgres_task_context import CONTEXT_TABLES

TABLES=tuple(sorted((*CONTEXT_TABLES,"task_gates")))

def install(c):
    from psycopg import sql
    require_private_admin(c)
    c.execute("SET LOCAL search_path TO p3_task_claim,pg_catalog")
    c.execute("CREATE ROLE p3_review_fence NOLOGIN NOSUPERUSER NOCREATEROLE NOCREATEDB NOINHERIT NOBYPASSRLS")
    c.execute("GRANT USAGE ON SCHEMA p3_task_claim TO p3_review_fence")
    names=sql.SQL(",").join(map(sql.Identifier,TABLES))
    c.execute(sql.SQL("GRANT SELECT ON {} TO p3_task_claim").format(names))
    # PostgreSQL SHARE-mode table locking requires relation-level write grants.
    # These grants are confined to a NOLOGIN, non-member fixed-function owner,
    # never the caller; this intentionally coarse fixture is not a deploy design.
    c.execute(sql.SQL("GRANT UPDATE ON {} TO p3_review_fence").format(names))
    body="""BEGIN
      IF session_user<>'p3_task_claim' THEN RAISE EXCEPTION 'review role required' USING ERRCODE='42501'; END IF;
      LOCK TABLE """+",".join(TABLES)+""" IN SHARE ROW EXCLUSIVE MODE NOWAIT;
      RETURN;
    END"""
    definer(c,"p3_task_claim","lock_internal_review_evidence","","void",body,"p3_review_fence",("p3_task_claim",))
