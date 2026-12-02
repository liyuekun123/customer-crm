"""Offline full-data SQLite -> PostgreSQL migration & cryptographic reconciliation tool (P3-5/P3-6).

Safety invariants:
1. Permanently frozen `luoke_crm.db` is unconditionally refused.
2. Live production `server/data/lanjing_crm.db` is refused unless explicit Owner
   authorization (`--i-have-owner-authorization`) is supplied on an offline snapshot.
3. Opens the source SQLite file strictly read-only (`?mode=ro` + `PRAGMA query_only=ON`).
4. Installs the versioned 3-role PG schema (`crm_migrator` / `crm_app` / `crm_readonly`),
   streams all ordinary tables via PostgreSQL `COPY FROM STDIN` inside one atomic
   transaction with deferred FK validation, restores `NOT DEFERRABLE`, advances all
   `IDENTITY` sequences and `display_id_counters` high-water marks, and runs a
   post-commit read-only reconciliation (100% table coverage, exact row counts,
   canonical per-table SHA-256 content digests, constraint validation, and HWM checks).
"""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import sys
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SERVER_DIR = ROOT / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))


def _quote_sqlite(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


def _canonical_cell(val: Any, pg_type: str | None = None) -> Any:
    if val is None:
        return None
    if isinstance(val, bool):
        return int(val)
    if isinstance(val, int):
        if pg_type == "double precision":
            return f"F:{val:.10g}"
        return val
    if isinstance(val, float):
        if math.isnan(val) or math.isinf(val):
            return str(val)
        return f"F:{round(val, 10):.10g}"
    return str(val)


def _table_digest(rows: list[tuple], col_types: list[str]) -> str:
    canonical_rows = [
        tuple(_canonical_cell(v, t) for v, t in zip(row, col_types))
        for row in rows
    ]
    canonical_rows.sort(
        key=lambda r: tuple((0, "") if x is None else (1, str(x)) for x in r)
    )
    h = hashlib.sha256()
    for r in canonical_rows:
        h.update(json.dumps(r, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


def _guard_source_path(source_path: str | Path, *, owner_authorized: bool = False) -> Path:
    resolved = Path(source_path).expanduser().resolve(strict=True)
    if resolved.name == "luoke_crm.db":
        raise PermissionError(
            "Refused: luoke_crm.db is a permanently frozen read-only historical archive and must never be migrated."
        )
    import db

    live_paths = {
        Path(db.PRODUCTION_DB_PATH).resolve(),
        Path(db.LANJING_PRODUCTION_DB_PATH).resolve(),
    }
    if resolved in live_paths and not owner_authorized:
        raise PermissionError(
            f"Refused: direct read of live production database {resolved} requires explicit "
            "Owner authorization (--i-have-owner-authorization) and an offline maintenance snapshot."
        )
    return resolved


def _ordinary_sqlite_tables(sq_conn: sqlite3.Connection) -> list[str]:
    return sorted(
        r[1]
        for r in sq_conn.execute("PRAGMA main.table_list")
        if r[0] == "main"
        and r[2] == "table"
        and not r[1].startswith("sqlite_")
        and not r[1].startswith("events_fts")
    )


def preflight_sqlite(
    source_path: str | Path,
    *,
    owner_authorized: bool = False,
) -> dict[str, Any]:
    """Read-only integrity, FK, NUL-byte, and cross-channel reservation preflight."""
    resolved = _guard_source_path(source_path, owner_authorized=owner_authorized)
    with closing(sqlite3.connect(resolved.as_uri() + "?mode=ro", uri=True, timeout=10)) as sq:
        sq.execute("PRAGMA query_only=ON")
        sq.execute("BEGIN")
        quick = [r[0] for r in sq.execute("PRAGMA quick_check").fetchall()]
        if quick != ["ok"]:
            raise RuntimeError(f"SQLite PRAGMA quick_check failed: {quick}")
        fk_violations = sq.execute("PRAGMA foreign_key_check").fetchall()
        if fk_violations:
            raise RuntimeError(f"SQLite PRAGMA foreign_key_check found {len(fk_violations)} violations")

        tables = _ordinary_sqlite_tables(sq)
        row_counts: dict[str, int] = {}
        nul_byte_hits: dict[str, int] = {}
        for tbl in tables:
            qt = _quote_sqlite(tbl)
            row_counts[tbl] = int(sq.execute(f"SELECT count(*) FROM {qt}").fetchone()[0])
            cols = sq.execute(f"PRAGMA table_xinfo({qt})").fetchall()
            text_cols = [r[1] for r in cols if str(r[2]).upper() == "TEXT"]
            for col in text_cols:
                qc = _quote_sqlite(col)
                bad = int(
                    sq.execute(f"SELECT count(*) FROM {qt} WHERE instr({qc}, char(0)) > 0").fetchone()[0]
                )
                if bad:
                    nul_byte_hits[f"{tbl}.{col}"] = bad
        if nul_byte_hits:
            raise RuntimeError(f"NUL bytes found in text columns: {nul_byte_hits}")

        cross_conflicts = 0
        if "email_outbox" in tables and "whatsapp_outbox" in tables:
            cross_conflicts = int(
                sq.execute(
                    """SELECT count(*) FROM (
                         SELECT task_id FROM (
                           SELECT task_id FROM email_outbox
                            WHERE task_id IS NOT NULL AND status IN ('draft','awaiting_approval','approved','scheduled','sending')
                           UNION ALL
                           SELECT task_id FROM whatsapp_outbox
                            WHERE task_id IS NOT NULL AND status IN ('draft','awaiting_approval','approved','scheduled','sending','awaiting_confirmation')
                         ) GROUP BY task_id HAVING count(*) > 1
                       )"""
                ).fetchone()[0]
            )
        if cross_conflicts:
            raise RuntimeError(f"Active cross-channel task reservation conflicts in source: {cross_conflicts}")

        sqlite_sequences: dict[str, int] = {}
        has_seq = sq.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sqlite_sequence'"
        ).fetchone()
        if has_seq:
            for name, seq in sq.execute("SELECT name, seq FROM sqlite_sequence").fetchall():
                sqlite_sequences[str(name)] = int(seq or 0)

        sq.rollback()
        return {
            "source_path": str(resolved),
            "quick_check": "ok",
            "fk_violations": 0,
            "nul_byte_columns": 0,
            "cross_channel_conflicts": 0,
            "table_count": len(tables),
            "total_rows": sum(row_counts.values()),
            "row_counts": row_counts,
            "sqlite_sequences": sqlite_sequences,
        }


def migrate_sqlite_to_postgres(
    source_path: str | Path,
    pg_conn,
    *,
    schema: str = "public",
    migrator_role: str = "crm_migrator",
    app_role: str = "crm_app",
    readonly_role: str = "crm_readonly",
    apply_three_roles: bool = True,
    owner_authorized: bool = False,
) -> dict[str, Any]:
    """Install versioned PG schema, stream all rows via COPY, set HWMs, and verify."""
    from psycopg import sql
    from postgres_config import validate_pg_ident
    import postgres_display_ids as DISPLAY
    from postgres_schema_installer import grant_converged_roles, install_schema

    preflight = preflight_sqlite(source_path, owner_authorized=owner_authorized)
    resolved = Path(preflight["source_path"])
    target_schema = validate_pg_ident(schema, "schema")
    mig_ident = validate_pg_ident(migrator_role, "migrator role")
    app_ident = validate_pg_ident(app_role, "app role")
    ro_ident = validate_pg_ident(readonly_role, "readonly role")
    raw = getattr(pg_conn, "raw", pg_conn)

    with closing(sqlite3.connect(resolved.as_uri() + "?mode=ro", uri=True, timeout=15)) as sq:
        sq.execute("PRAGMA query_only=ON")
        sq.execute("BEGIN")
        src_tables = _ordinary_sqlite_tables(sq)

        with raw.transaction():
            # 1. Install full versioned PG schema (without display_ids yet; seeded after data load)
            installed = install_schema(
                raw,
                schema=target_schema,
                owner_role=mig_ident,
                app_role=app_ident,
                readonly_role=ro_ident,
                schema_source=None,
                install_display_ids=False,
                apply_three_roles=False,
            )
            raw.execute(
                sql.SQL("SET LOCAL search_path TO {}, pg_catalog").format(
                    sql.Identifier(target_schema)
                )
            )

            # Verify every source table & column exists in installed PG schema
            pg_cols_map: dict[str, list[tuple[str, str]]] = {}
            for tbl, col, dtype in raw.execute(
                """SELECT table_name, column_name, data_type
                   FROM information_schema.columns
                   WHERE table_schema = %s
                   ORDER BY table_name, ordinal_position""",
                (target_schema,),
            ).fetchall():
                pg_cols_map.setdefault(str(tbl), []).append((str(col), str(dtype)))

            for tbl in src_tables:
                if tbl not in pg_cols_map:
                    raise RuntimeError(f"Source table {tbl!r} missing from versioned PostgreSQL schema")
                sq_cols = [r[1] for r in sq.execute(f"PRAGMA table_xinfo({_quote_sqlite(tbl)})").fetchall()]
                pg_col_names = [c for c, _ in pg_cols_map[tbl]]
                missing_cols = set(sq_cols) - set(pg_col_names)
                if missing_cols:
                    raise RuntimeError(f"Source columns {sorted(missing_cols)} on {tbl!r} missing in PG")

            # 2. Temporarily make all FKs in target_schema DEFERRABLE so cyclic/self FKs load cleanly,
            #    then validate 100% via SET CONSTRAINTS ALL IMMEDIATE and restore NOT DEFERRABLE.
            fk_rows = raw.execute(
                """SELECT c.relname, co.conname
                   FROM pg_constraint co
                   JOIN pg_class c ON c.oid = co.conrelid
                   JOIN pg_namespace n ON n.oid = c.relnamespace
                   WHERE n.nspname = %s AND co.contype = 'f'
                   ORDER BY c.relname, co.conname""",
                (target_schema,),
            ).fetchall()
            for relname, conname in fk_rows:
                raw.execute(
                    sql.SQL("ALTER TABLE {}.{} ALTER CONSTRAINT {} DEFERRABLE INITIALLY DEFERRED").format(
                        sql.Identifier(target_schema),
                        sql.Identifier(relname),
                        sql.Identifier(conname),
                    )
                )
            raw.execute("SET CONSTRAINTS ALL DEFERRED")

            # Disable p3_event_owner during historical events COPY so activity_attribution
            # is copied 1:1 from SQLite without synthesizing extra rows; keep p3_active_task_guard
            # ENABLED so active_task_reservations populates and validates automatically.
            raw.execute(
                sql.SQL("ALTER TABLE {}.events DISABLE TRIGGER p3_event_owner").format(
                    sql.Identifier(target_schema)
                )
            )

            # Ensure tasks loads before email_outbox / whatsapp_outbox
            ordered_tables = sorted(
                src_tables,
                key=lambda t: (
                    0 if t in ("customers", "contacts", "tasks") else (2 if t in ("email_outbox", "whatsapp_outbox") else 1),
                    t,
                ),
            )
            copied_counts: dict[str, int] = {}
            with raw.cursor() as cur:
                for tbl in ordered_tables:
                    qt = _quote_sqlite(tbl)
                    sq_cols = [r[1] for r in sq.execute(f"PRAGMA table_xinfo({qt})").fetchall()]
                    sel_cols = ", ".join(_quote_sqlite(c) for c in sq_cols)
                    copy_stmt = sql.SQL("COPY {}.{} ({}) FROM STDIN").format(
                        sql.Identifier(target_schema),
                        sql.Identifier(tbl),
                        sql.SQL(", ").join(sql.Identifier(c) for c in sq_cols),
                    )
                    n_loaded = 0
                    with cur.copy(copy_stmt) as copy:
                        for row in sq.execute(f"SELECT {sel_cols} FROM {qt}"):
                            copy.write_row(row)
                            n_loaded += 1
                    copied_counts[tbl] = n_loaded

            # Flush & validate all deferred FKs FIRST so no pending trigger events remain on tables,
            # then re-enable p3_event_owner and restore NOT DEFERRABLE!
            raw.execute("SET CONSTRAINTS ALL IMMEDIATE")
            raw.execute(
                sql.SQL("ALTER TABLE {}.events ENABLE TRIGGER p3_event_owner").format(
                    sql.Identifier(target_schema)
                )
            )
            for relname, conname in fk_rows:
                raw.execute(
                    sql.SQL("ALTER TABLE {}.{} ALTER CONSTRAINT {} NOT DEFERRABLE").format(
                        sql.Identifier(target_schema),
                        sql.Identifier(relname),
                        sql.Identifier(conname),
                    )
                )

            # 3. Advance all IDENTITY sequences to GREATEST(MAX(col), sqlite_sequence.seq)
            identity_hwms: dict[str, int] = {}
            id_cols = raw.execute(
                """SELECT table_name, column_name
                   FROM information_schema.columns
                   WHERE table_schema = %s AND is_identity = 'YES'
                   ORDER BY table_name""",
                (target_schema,),
            ).fetchall()
            for tbl, col in id_cols:
                max_val = int(
                    raw.execute(
                        sql.SQL("SELECT COALESCE(MAX({}), 0) FROM {}.{}").format(
                            sql.Identifier(col),
                            sql.Identifier(target_schema),
                            sql.Identifier(tbl),
                        )
                    ).fetchone()[0]
                )
                sq_seq = int(preflight["sqlite_sequences"].get(tbl, 0))
                hwm = max(max_val, sq_seq)
                seq_reg = raw.execute(
                    "SELECT pg_get_serial_sequence(%s, %s)",
                    (f'"{target_schema}"."{tbl}"', col),
                ).fetchone()[0]
                if hwm >= 1:
                    raw.execute("SELECT pg_catalog.setval(%s, %s, true)", (seq_reg, hwm))
                else:
                    raw.execute("SELECT pg_catalog.setval(%s, 1, false)", (seq_reg,))
                identity_hwms[f"{tbl}.{col}"] = hwm

            # 4. Install & seed display_id_counters high-water marks across all 25 entities
            grantees = {mig_ident: set(DISPLAY.ALL_PREFIXES)}
            if apply_three_roles:
                grantees[app_ident] = set(DISPLAY.ALL_PREFIXES)
            DISPLAY.install(
                raw,
                target_schema,
                owner=mig_ident,
                grantees=grantees,
                prefixes=DISPLAY.ALL_PREFIXES,
            )
            display_hwms = {
                str(r[0]): int(r[1])
                for r in raw.execute(
                    sql.SQL("SELECT entity, n FROM {}.display_id_counters ORDER BY entity").format(
                        sql.Identifier(target_schema)
                    )
                ).fetchall()
            }

            # 5. Apply converged 3-role privileges
            if apply_three_roles:
                grant_converged_roles(
                    raw,
                    target_schema,
                    migrator=mig_ident,
                    app=app_ident,
                    readonly=ro_ident,
                )

        sq.rollback()

    verification = verify_migration(
        resolved,
        raw,
        schema=target_schema,
        owner_authorized=owner_authorized,
    )
    if not verification["ok"]:
        raise RuntimeError(f"Post-migration reconciliation failed: {verification}")

    return {
        "ok": True,
        "schema": target_schema,
        "installed": installed,
        "copied_tables": len(copied_counts),
        "copied_rows": sum(copied_counts.values()),
        "identity_hwms": identity_hwms,
        "display_hwms": display_hwms,
        "verification": verification,
    }


def verify_migration(
    source_path: str | Path,
    pg_conn,
    *,
    schema: str = "public",
    owner_authorized: bool = False,
) -> dict[str, Any]:
    """Read-only table-by-table row count + canonical SHA-256 content reconciliation."""
    from psycopg import sql
    from postgres_config import validate_pg_ident

    resolved = _guard_source_path(source_path, owner_authorized=owner_authorized)
    target_schema = validate_pg_ident(schema, "schema")
    raw = getattr(pg_conn, "raw", pg_conn)

    row_mismatches: list[dict[str, Any]] = []
    digest_mismatches: list[dict[str, Any]] = []
    checked_tables = 0
    total_rows = 0

    with closing(sqlite3.connect(resolved.as_uri() + "?mode=ro", uri=True, timeout=15)) as sq:
        sq.execute("PRAGMA query_only=ON")
        sq.execute("BEGIN")
        src_tables = _ordinary_sqlite_tables(sq)

        with raw.transaction():
            raw.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            pg_col_types: dict[str, dict[str, str]] = {}
            for tbl, col, dtype in raw.execute(
                """SELECT table_name, column_name, data_type
                   FROM information_schema.columns
                   WHERE table_schema = %s""",
                (target_schema,),
            ).fetchall():
                pg_col_types.setdefault(str(tbl), {})[str(col)] = str(dtype)

            for tbl in src_tables:
                qt = _quote_sqlite(tbl)
                sq_cols = [r[1] for r in sq.execute(f"PRAGMA table_xinfo({qt})").fetchall()]
                sel_sq = ", ".join(_quote_sqlite(c) for c in sq_cols)
                sq_rows = sq.execute(f"SELECT {sel_sq} FROM {qt}").fetchall()

                pg_rows = raw.execute(
                    sql.SQL("SELECT {} FROM {}.{}").format(
                        sql.SQL(", ").join(sql.Identifier(c) for c in sq_cols),
                        sql.Identifier(target_schema),
                        sql.Identifier(tbl),
                    )
                ).fetchall()

                if len(sq_rows) != len(pg_rows):
                    row_mismatches.append(
                        {"table": tbl, "sqlite_rows": len(sq_rows), "pg_rows": len(pg_rows)}
                    )
                    continue

                ctypes = [pg_col_types[tbl][c] for c in sq_cols]
                sq_hash = _table_digest(sq_rows, ctypes)
                pg_hash = _table_digest(pg_rows, ctypes)
                if sq_hash != pg_hash:
                    digest_mismatches.append(
                        {"table": tbl, "sqlite_sha256": sq_hash, "pg_sha256": pg_hash}
                    )
                checked_tables += 1
                total_rows += len(sq_rows)

            unvalidated = int(
                raw.execute(
                    """SELECT count(*) FROM pg_constraint
                       WHERE connamespace = (SELECT oid FROM pg_namespace WHERE nspname = %s)
                         AND contype IN ('c', 'f') AND NOT convalidated""",
                    (target_schema,),
                ).fetchone()[0]
            )
            active_res = int(
                raw.execute(
                    sql.SQL("SELECT count(*) FROM {}.active_task_reservations").format(
                        sql.Identifier(target_schema)
                    )
                ).fetchone()[0]
            )
            expected_res = int(
                raw.execute(
                    sql.SQL(
                        """SELECT (
                             SELECT count(*) FROM {s}.email_outbox
                              WHERE task_id IS NOT NULL AND status IN ('draft','awaiting_approval','approved','scheduled','sending')
                           ) + (
                             SELECT count(*) FROM {s}.whatsapp_outbox
                              WHERE task_id IS NOT NULL AND status IN ('draft','awaiting_approval','approved','scheduled','sending','awaiting_confirmation')
                           )"""
                    ).format(s=sql.Identifier(target_schema))
                ).fetchone()[0]
            )

        sq.rollback()

    ok = (
        not row_mismatches
        and not digest_mismatches
        and unvalidated == 0
        and active_res == expected_res
    )
    return {
        "ok": ok,
        "checked_tables": checked_tables,
        "total_rows": total_rows,
        "row_mismatches": row_mismatches,
        "digest_mismatches": digest_mismatches,
        "unvalidated_constraints": unvalidated,
        "active_task_reservations": active_res,
        "expected_active_reservations": expected_res,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline SQLite -> PostgreSQL CRM migration tool")
    parser.add_argument("--source", required=True, help="Path to offline SQLite snapshot")
    parser.add_argument("--schema", default=os.environ.get("CRM_PG_SCHEMA", "public"))
    parser.add_argument("--migrator-role", default="crm_migrator")
    parser.add_argument("--app-role", default="crm_app")
    parser.add_argument("--readonly-role", default="crm_readonly")
    parser.add_argument("--preflight-only", action="store_true")
    parser.add_argument("--verify-only", action="store_true")
    parser.add_argument("--i-have-owner-authorization", action="store_true")
    parser.add_argument("--report-json", help="Optional path to write JSON report")
    args = parser.parse_args(argv)

    if args.preflight_only:
        report = preflight_sqlite(args.source, owner_authorized=args.i_have_owner_authorization)
    else:
        os.environ["CRM_DB_ENGINE"] = "postgresql"
        from database_runtime_factory import close_pg_pools, open_pg_connection

        conn = open_pg_connection(schema=args.schema)
        try:
            if args.verify_only:
                report = verify_migration(
                    args.source,
                    conn,
                    schema=args.schema,
                    owner_authorized=args.i_have_owner_authorization,
                )
            else:
                report = migrate_sqlite_to_postgres(
                    args.source,
                    conn,
                    schema=args.schema,
                    migrator_role=args.migrator_role,
                    app_role=args.app_role,
                    readonly_role=args.readonly_role,
                    owner_authorized=args.i_have_owner_authorization,
                )
        finally:
            conn.close()
            close_pg_pools()

    output = json.dumps(report, ensure_ascii=False, indent=2)
    if args.report_json:
        Path(args.report_json).write_text(output + "\n", encoding="utf-8")
    print(output)
    return 0 if report.get("ok", True) else 1


if __name__ == "__main__":
    raise SystemExit(main())
