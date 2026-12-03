"""Read-only startup shape verification against an explicit migration contract.

Checks ordinary tables, ordered columns, types, nullability and PK order.
Not a migration approval, privilege grant or complete schema attestation.
The expected contract must come from the reviewed mapping, not the target.
"""
from postgres_rehearsal_adapter import require_transaction


def verify_schema_shape(conn,*,schema,role,expected):
    require_transaction(conn)
    identity=conn.execute("""SELECT session_user::text,current_user::text,
        current_setting('transaction_read_only'),current_setting('transaction_isolation')""").fetchone()
    if tuple(identity)!=(role,role,"on","repeatable read"):
        raise RuntimeError("Schema preflight requires unchanged read-only runtime identity")
    if not isinstance(expected,dict) or not expected:
        raise ValueError("Explicit nonempty schema contract required")
    tables=conn.execute("""SELECT c.relname,c.relkind::text
        FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname=%s AND c.relkind IN ('r','p','v','m','f')
        ORDER BY c.relname COLLATE "C" """,(schema,)).fetchall()
    actual_tables={r[0]:r[1] for r in tables}
    if actual_tables!={t:"r" for t in expected}:
        raise RuntimeError("PostgreSQL table contract mismatch")
    columns=conn.execute("""SELECT c.relname,a.attname,pg_catalog.format_type(a.atttypid,a.atttypmod),a.attnotnull
        FROM pg_catalog.pg_attribute a JOIN pg_catalog.pg_class c ON c.oid=a.attrelid
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname=%s AND c.relkind='r' AND a.attnum>0 AND NOT a.attisdropped
        ORDER BY c.relname COLLATE "C",a.attnum""",(schema,)).fetchall()
    wanted_columns=[(t,x["name"],x["type"],bool(x["notnull"] or x["pk"]))
                    for t in sorted(expected) for x in expected[t]]
    if [tuple(r) for r in columns]!=wanted_columns:
        raise RuntimeError("PostgreSQL column contract mismatch")
    keys=conn.execute("""SELECT c.relname,a.attname,k.ordinality
        FROM pg_catalog.pg_index i JOIN pg_catalog.pg_class c ON c.oid=i.indrelid
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        CROSS JOIN LATERAL pg_catalog.unnest(i.indkey) WITH ORDINALITY AS k(attnum,ordinality)
        JOIN pg_catalog.pg_attribute a ON a.attrelid=c.oid AND a.attnum=k.attnum
        WHERE n.nspname=%s AND i.indisprimary AND i.indisvalid AND i.indisready
          AND k.ordinality<=i.indnkeyatts
        ORDER BY c.relname COLLATE "C",k.ordinality""",(schema,)).fetchall()
    wanted_keys=[(t,x["name"],x["pk"]) for t in sorted(expected)
                 for x in sorted(expected[t],key=lambda x:x["pk"]) if x["pk"]]
    if [tuple(r) for r in keys]!=wanted_keys:
        raise RuntimeError("PostgreSQL primary key contract mismatch")
    return {"tables":len(tables),"columns":len(columns),"primary_key_columns":len(keys)}
