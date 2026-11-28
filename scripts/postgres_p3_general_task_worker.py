"""Private batch admission schema for the local task step."""
from postgres_p3_approval_schema import require_private_admin


def install(c):
    require_private_admin(c)
    c.execute("SET LOCAL search_path TO p3_task_claim,pg_catalog")
    c.execute("""CREATE TABLE local_task_batches(
        run_id text PRIMARY KEY,requested_limit integer NOT NULL CHECK(requested_limit BETWEEN 1 AND 20),
        status text NOT NULL CHECK(status IN ('running','completed')),
        result_json text, CHECK((status='running' AND result_json IS NULL)
            OR (status='completed' AND result_json IS NOT NULL)))""")
    c.execute("GRANT SELECT,INSERT,UPDATE(status,result_json) ON local_task_batches TO p3_task_claim")
    c.execute("CREATE UNIQUE INDEX local_task_batches_single_running ON local_task_batches ((1)) WHERE status='running'")
