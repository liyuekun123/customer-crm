"""Complete, repeatable PostgreSQL schema & 3-role installer for Lanjing CRM.

Reuses the validated P3 DDL translator (postgres_catalog_shape + postgres_schema_p3
+ postgres_display_ids) against either an ephemeral in-memory/temp SQLite schema built
strictly from repo DDL (schema.sql + postgres_extra_ddl) or an explicit read-only
SQLite schema source. Zero customer data rows are ever read or copied here.
"""
from __future__ import annotations

from contextlib import contextmanager
import importlib.util
from pathlib import Path
import sqlite3
import tempfile

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"


def _load_script_module(name: str):
    path = _SCRIPTS_DIR / f"{name}.py"
    if not path.is_file():
        raise FileNotFoundError(f"Required schema script not found: {path}")
    spec = importlib.util.spec_from_file_location(f"_crm_scripts_{name}", str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load script module: {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def build_reference_sqlite(path: str | Path) -> str:
    """Create a schema-only empty SQLite database from repo schema.sql + extra DDL."""
    import db
    import postgres_extra_ddl

    target = str(path)
    conn = sqlite3.connect(target)
    try:
        db.init_db(conn, _force_sqlite_reference=True)
        postgres_extra_ddl.apply(conn)
        conn.commit()
    finally:
        conn.close()
    return target


@contextmanager
def _resolved_schema_source(schema_source: str | Path | None = None):
    if schema_source is not None:
        yield str(schema_source)
        return
    with tempfile.TemporaryDirectory(prefix="crm-pg-ref-schema-") as tmpdir:
        yield build_reference_sqlite(Path(tmpdir) / "reference_schema.db")


def provision_three_roles(
    admin_conn,
    *,
    migrator: str = "crm_migrator",
    app: str = "crm_app",
    readonly: str = "crm_readonly",
    passwords: dict[str, str] | None = None,
) -> dict[str, str]:
    """Create converged 3-role PG roles idempotently with scram-sha-256 passwords."""
    import secrets
    from psycopg import sql
    from postgres_config import validate_pg_ident

    raw = getattr(admin_conn, "raw", admin_conn)
    roles = {
        "migrator": validate_pg_ident(migrator, "migrator role"),
        "app": validate_pg_ident(app, "app role"),
        "readonly": validate_pg_ident(readonly, "readonly role"),
    }
    issued = {
        role: (passwords or {}).get(role) or secrets.token_urlsafe(32)
        for role in roles.values()
    }
    raw.execute("SET LOCAL password_encryption = 'scram-sha-256'")
    for role in roles.values():
        exists = raw.execute(
            "SELECT 1 FROM pg_roles WHERE rolname = %s",
            (role,),
        ).fetchone()
        if exists:
            raw.execute(
                sql.SQL("ALTER ROLE {} WITH PASSWORD {}").format(
                    sql.Identifier(role), sql.Literal(issued[role])
                )
            )
        else:
            raw.execute(
                sql.SQL(
                    "CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                    "NOINHERIT NOREPLICATION NOBYPASSRLS PASSWORD {}"
                ).format(sql.Identifier(role), sql.Literal(issued[role]))
            )
    return issued


def grant_converged_roles(
    conn,
    schema: str,
    *,
    migrator: str = "crm_migrator",
    app: str = "crm_app",
    readonly: str = "crm_readonly",
    tables: list[str] | tuple[str, ...] | None = None,
) -> None:
    """Apply converged 3-role privileges on an already-installed schema."""
    from psycopg import sql
    from postgres_config import validate_pg_ident

    raw = getattr(conn, "raw", conn)
    schema_ident = sql.Identifier(validate_pg_ident(schema, "schema"))
    migrator_ident = sql.Identifier(validate_pg_ident(migrator, "migrator role"))
    app_ident = sql.Identifier(validate_pg_ident(app, "app role"))
    readonly_ident = sql.Identifier(validate_pg_ident(readonly, "readonly role"))

    raw.execute(sql.SQL("REVOKE ALL ON SCHEMA {} FROM PUBLIC").format(schema_ident))
    raw.execute(
        sql.SQL("GRANT ALL ON SCHEMA {} TO {}").format(schema_ident, migrator_ident)
    )
    raw.execute(
        sql.SQL("GRANT USAGE ON SCHEMA {} TO {}, {}").format(
            schema_ident, app_ident, readonly_ident
        )
    )
    if tables is None:
        rows = raw.execute(
            """SELECT table_name FROM information_schema.tables
               WHERE table_schema = %s AND table_type = 'BASE TABLE'
               ORDER BY table_name""",
            (schema,),
        ).fetchall()
        table_names = [r[0] for r in rows]
    else:
        table_names = list(tables)

    for tbl in table_names:
        rel = sql.Identifier(schema, tbl)
        if tbl == "display_id_counters":
            raw.execute(sql.SQL("REVOKE ALL ON {} FROM PUBLIC").format(rel))
            raw.execute(
                sql.SQL("GRANT SELECT, UPDATE ON {} TO {}").format(rel, migrator_ident)
            )
            raw.execute(sql.SQL("GRANT SELECT ON {} TO {}").format(rel, readonly_ident))
            continue
        if tbl == "aq04b_feedback_reviews":
            raw.execute(
                sql.SQL("GRANT SELECT, INSERT ON {} TO {}").format(
                    rel, app_ident
                )
            )
        elif tbl == "provider_call_audit":
            raw.execute(
                sql.SQL("GRANT SELECT, INSERT, UPDATE ON {} TO {}").format(
                    rel, app_ident
                )
            )
        else:
            raw.execute(
                sql.SQL("GRANT SELECT, INSERT, UPDATE, DELETE ON {} TO {}").format(
                    rel, app_ident
                )
            )
        raw.execute(sql.SQL("GRANT SELECT ON {} TO {}").format(rel, readonly_ident))
        raw.execute(sql.SQL("GRANT ALL ON {} TO {}").format(rel, migrator_ident))

    raw.execute(
        sql.SQL("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA {} TO {}").format(
            schema_ident, app_ident
        )
    )
    raw.execute(
        sql.SQL("GRANT ALL ON ALL SEQUENCES IN SCHEMA {} TO {}").format(
            schema_ident, migrator_ident
        )
    )
    raw.execute(
        sql.SQL("GRANT SELECT ON ALL SEQUENCES IN SCHEMA {} TO {}").format(
            schema_ident, readonly_ident
        )
    )
    has_alloc_fn = raw.execute(
        """SELECT 1
           FROM pg_proc p
           JOIN pg_namespace n ON n.oid = p.pronamespace
           WHERE n.nspname = %s AND p.proname = 'allocate_display_id'""",
        (schema,),
    ).fetchone()
    if has_alloc_fn:
        fn = sql.Identifier(schema, "allocate_display_id")
        raw.execute(sql.SQL("ALTER FUNCTION {}(text) OWNER TO {}").format(fn, migrator_ident))
        raw.execute(sql.SQL("REVOKE ALL ON FUNCTION {}(text) FROM PUBLIC").format(fn))
        raw.execute(
            sql.SQL("GRANT EXECUTE ON FUNCTION {}(text) TO {}, {}").format(
                fn, migrator_ident, app_ident
            )
        )


def install_schema(
    conn,
    schema: str = "public",
    *,
    owner_role: str | None = None,
    app_role: str | None = None,
    readonly_role: str | None = None,
    schema_source: str | Path | None = None,
    install_display_ids: bool = True,
    apply_three_roles: bool = False,
) -> dict[str, int]:
    """Install the complete versioned Lanjing CRM PostgreSQL schema inside caller tx."""
    from psycopg import sql
    from postgres_config import validate_pg_ident
    import postgres_display_ids as DISPLAY

    raw = getattr(conn, "raw", conn)
    target_schema = validate_pg_ident(schema, "schema")
    catalog_mod = _load_script_module("postgres_catalog_shape")

    if owner_role is None:
        owner_role = raw.execute("SELECT current_user").fetchone()[0]
    else:
        owner_role = validate_pg_ident(owner_role, "owner role")

    with _resolved_schema_source(schema_source) as resolved_source:
        shape_info = catalog_mod.verify_shape(
            raw,
            extended=True,
            schema=target_schema,
            keep=True,
            source_path=resolved_source,
            allow_existing=(target_schema == "public"),
        )
        raw.execute(
            sql.SQL("SET LOCAL search_path TO {}, pg_catalog").format(
                sql.Identifier(target_schema)
            )
        )

        effective_app = app_role or ("crm_app" if apply_three_roles else None)
        if install_display_ids:
            grantees = {owner_role: set(DISPLAY.ALL_PREFIXES)}
            if effective_app:
                app_valid = validate_pg_ident(effective_app, "app role")
                grantees[app_valid] = set(DISPLAY.ALL_PREFIXES)
            DISPLAY.install(
                raw,
                target_schema,
                owner=owner_role,
                grantees=grantees,
                prefixes=DISPLAY.ALL_PREFIXES,
            )

        if apply_three_roles:
            grant_converged_roles(
                raw,
                target_schema,
                migrator=owner_role,
                app=effective_app,
                readonly=readonly_role or "crm_readonly",
            )

        verified = verify_installed_schema(raw, schema=target_schema)
        verified["shape_summary"] = shape_info
        return verified


def verify_installed_schema(conn, schema: str = "public") -> dict[str, int]:
    """Read-only structural verification of an installed PostgreSQL CRM schema."""
    from postgres_config import validate_pg_ident

    raw = getattr(conn, "raw", conn)
    target_schema = validate_pg_ident(schema, "schema")
    ordinary = raw.execute(
        """SELECT count(*) FROM information_schema.tables
           WHERE table_schema = %s AND table_type = 'BASE TABLE'""",
        (target_schema,),
    ).fetchone()[0]
    nonpk_indexes = raw.execute(
        """SELECT count(*) FROM pg_index ix
           JOIN pg_class tbl ON tbl.oid = ix.indrelid
           JOIN pg_namespace ns ON ns.oid = tbl.relnamespace
           WHERE ns.nspname = %s AND NOT ix.indisprimary""",
        (target_schema,),
    ).fetchone()[0]
    triggers = raw.execute(
        """SELECT count(DISTINCT trigger_name) FROM information_schema.triggers
           WHERE trigger_schema = %s""",
        (target_schema,),
    ).fetchone()[0]
    display_counters = 0
    has_counters = raw.execute(
        """SELECT 1 FROM information_schema.tables
           WHERE table_schema = %s AND table_name = 'display_id_counters'""",
        (target_schema,),
    ).fetchone()
    if has_counters:
        display_counters = raw.execute(
            f'SELECT count(*) FROM "{target_schema}".display_id_counters'
        ).fetchone()[0]
    return {
        "ordinary_tables": int(ordinary),
        "nonpk_indexes": int(nonpk_indexes),
        "triggers": int(triggers),
        "display_entities": int(display_counters),
    }
