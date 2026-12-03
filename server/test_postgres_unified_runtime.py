"""Tests for Stage 2 unified dual-engine PostgreSQL runtime & schema installer."""
from __future__ import annotations

from contextlib import closing
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import db
import database_access as DB_ACCESS
from database_runtime_factory import close_pg_pools, open_pg_connection, open_runtime
from postgres_compat import PGCompatRow, scan_and_adapt_sql
from postgres_config import postgres_config


class DualEngineSqlLexTests(unittest.TestCase):
    def test_lexical_qmark_conversion_preserves_quotes_comments_and_like_percents(self):
        sql = (
            "SELECT * FROM customers -- ? in comment\n"
            "/* ? in /* nested */ comment */ "
            "WHERE domain='example.com?a=1' AND name LIKE '%poly%' "
            "AND country=? AND status=?"
        )
        adapted, uses_qmark, uses_pyformat = scan_and_adapt_sql(sql)
        self.assertTrue(uses_qmark)
        self.assertFalse(uses_pyformat)
        self.assertIn("-- ? in comment", adapted)
        self.assertIn("/* ? in /* nested */ comment */", adapted)
        self.assertIn("'example.com?a=1'", adapted)
        self.assertIn("'%%poly%%'", adapted)
        self.assertIn("AND country=%s AND status=%s", adapted)

    def test_pyformat_query_is_not_rewritten(self):
        sql = "SELECT * FROM tasks WHERE note LIKE '%%hold%%' AND status=%s"
        adapted, uses_qmark, uses_pyformat = scan_and_adapt_sql(sql)
        self.assertEqual(adapted, sql)
        self.assertFalse(uses_qmark)
        self.assertTrue(uses_pyformat)

    def test_mixed_placeholders_rejected(self):
        with self.assertRaises(ValueError):
            scan_and_adapt_sql("SELECT * FROM customers WHERE id=? AND name=%s")

    def test_pg_compat_row_matches_sqlite_row_contract(self):
        row = PGCompatRow(("id", "Name", "score"), ("CUS-1", "Acme", 85))
        self.assertEqual(row[0], "CUS-1")
        self.assertEqual(row["id"], "CUS-1")
        self.assertEqual(row["name"], "Acme")
        self.assertEqual(row["Name"], "Acme")
        self.assertEqual(dict(row), {"id": "CUS-1", "Name": "Acme", "score": 85})
        self.assertEqual(list(row), ["CUS-1", "Acme", 85])
        self.assertEqual(row, PGCompatRow(("id", "Name", "score"), ("CUS-1", "Acme", 85)))

    def test_postgres_config_blocks_unisolated_test_target(self):
        with patch.dict(
            os.environ,
            {
                "CRM_PG_HOST": "prod-db.internal",
                "CRM_PG_DATABASE": "lanjing_prod",
                "CRM_PG_USER": "crm_app",
                "CRM_PG_PASSWORD": "secret",
            },
            clear=False,
        ):
            os.environ.pop("CRM_PG_ALLOW_TEST", None)
            os.environ.pop("CRM_PG_SCHEMA", None)
            with self.assertRaisesRegex(RuntimeError, "测试进程禁止连接未隔离的 PostgreSQL 数据库"):
                postgres_config(require=True)


def _find_pg_bin() -> Path | None:
    env_bin = os.environ.get("CRM_PG_BIN")
    if env_bin:
        candidate = Path(env_bin)
        if (candidate / "initdb").is_file() and (candidate / "postgres").is_file():
            return candidate
    for parent in Path(__file__).resolve().parents:
        for rel in (
            Path("pg_rehearsal") / "pg17" / "install" / "bin",
            Path("runtime") / "pg_rehearsal" / "pg17" / "install" / "bin",
        ):
            candidate = parent / rel
            if (candidate / "initdb").is_file() and (candidate / "postgres").is_file():
                return candidate
    return None


def _psycopg_available() -> bool:
    try:
        import psycopg  # noqa: F401
        import psycopg_pool  # noqa: F401
        return True
    except ImportError:
        return False


@unittest.skipUnless(_psycopg_available() and _find_pg_bin() is not None, "PG 17 toolchain + psycopg required")
class DualEnginePostgresIntegrationTests(unittest.TestCase):
    def test_install_roles_runtime_pool_transactions_and_display_ids(self):
        scripts_dir = str(Path(__file__).resolve().parent.parent / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import postgres_isolated_rehearsal as PG_CLUSTER
        from postgres_schema_installer import (
            install_schema,
            provision_three_roles,
            verify_installed_schema,
        )

        pg_bin = _find_pg_bin()
        assert pg_bin is not None
        with PG_CLUSTER.cluster(pg_bin) as root:
            with closing(PG_CLUSTER.PG.connect(root)) as admin:
                with admin.transaction():
                    admin.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
                    passwords = provision_three_roles(admin)
                    admin.execute("GRANT CREATE ON DATABASE postgres TO crm_migrator")

            # Install full schema as crm_migrator without touching live lanjing_crm.db.
            with patch.dict(
                os.environ,
                {
                    "CRM_DB_ENGINE": "postgresql",
                    "CRM_PG_HOST": str(root / "socket"),
                    "CRM_PG_PORT": str(PG_CLUSTER.PG.PORT),
                    "CRM_PG_DATABASE": "postgres",
                    "CRM_PG_USER": "crm_migrator",
                    "CRM_PG_PASSWORD": passwords["crm_migrator"],
                    "CRM_PG_SCHEMA": "crm_test",
                },
            ):
                migrator_conn = open_pg_connection()
                try:
                    with DB_ACCESS.begin_write(migrator_conn):
                        installed = install_schema(
                            migrator_conn,
                            schema="crm_test",
                            owner_role="crm_migrator",
                            app_role="crm_app",
                            readonly_role="crm_readonly",
                            apply_three_roles=True,
                        )
                    self.assertGreaterEqual(installed["ordinary_tables"], 150)
                    self.assertGreaterEqual(installed["nonpk_indexes"], 220)
                    self.assertEqual(installed["display_entities"], 25)
                finally:
                    migrator_conn.close()
                    close_pg_pools()

            # Connect as converged crm_app via db.get_conn() / open_runtime().
            app_env = {
                "CRM_DB_ENGINE": "postgresql",
                "CRM_PG_HOST": str(root / "socket"),
                "CRM_PG_PORT": str(PG_CLUSTER.PG.PORT),
                "CRM_PG_DATABASE": "postgres",
                "CRM_PG_USER": "crm_app",
                "CRM_PG_PASSWORD": passwords["crm_app"],
                "CRM_PG_SCHEMA": "crm_test",
                "CRM_PG_POOL_MIN": "1",
                "CRM_PG_POOL_MAX": "4",
            }
            with patch.dict(os.environ, app_env):
                try:
                    conn = db.get_conn()
                    try:
                        self.assertEqual(DB_ACCESS.db_dialect(conn), "postgresql")
                        self.assertTrue(DB_ACCESS.table_exists(conn, "customers"))
                        self.assertIn("receipt_id", DB_ACCESS.table_columns(conn, "provider_call_audit"))

                        # init_db validates schema and seeds discovery defaults via ON CONFLICT.
                        db.init_db(conn)
                        cnt = conn.execute("SELECT count(*) FROM discovery_products").fetchone()[0]
                        self.assertGreaterEqual(cnt, 20)

                        # Bare SELECT followed by begin_write must commit cleanly!
                        _ = conn.execute("SELECT 1 FROM customers").fetchone()
                        self.assertTrue(DB_ACCESS.conn_in_transaction(conn))
                        with DB_ACCESS.begin_write(conn):
                            cid = db.IdGen(conn, "customers", "CUS").next()
                            self.assertEqual(cid, "CUS-0001")
                            conn.execute(
                                "INSERT INTO customers(id, name, domain, country, excluded) VALUES(?, ?, ?, ?, 0)",
                                (cid, "PolyChem Test GmbH", "polychem-test.de", "Germany"),
                            )
                            tid = db.IdGen(conn, "tasks", "TSK").next()
                            eid = db.IdGen(conn, "email_outbox", "EML").next()
                            self.assertEqual(tid, "TSK-0001")
                            self.assertEqual(eid, "EML-0001")

                        # Verify committed across a fresh pooled connection & read_snapshot!
                        with open_runtime() as conn2:
                            with DB_ACCESS.read_snapshot(conn2):
                                row = conn2.execute(
                                    "SELECT id, name FROM customers WHERE domain LIKE '%polychem%' AND country=?",
                                    ("Germany",),
                                ).fetchone()
                                self.assertIsNotNone(row)
                                self.assertEqual(row["name"], "PolyChem Test GmbH")
                                # Next IdGen allocates CUS-0002 atomically across sessions.
                            with DB_ACCESS.begin_write(conn2):
                                cid2 = db.IdGen(conn2, "customers", "CUS").next()
                                self.assertEqual(cid2, "CUS-0002")

                        # Verify SQLITE.read_only routes active CRM_DB to PG while keeping
                        # local mail queue files (isolated_outbox.sqlite3) on SQLite.
                        import sqlite3 as _sqlite3
                        import sqlite_connection_policy as SQLITE
                        fake_crm = root / "active_crm.db"
                        fake_queue = root / "isolated_outbox.sqlite3"
                        with _sqlite3.connect(fake_queue) as qcon:
                            qcon.execute("CREATE TABLE q(x INT)")
                            qcon.execute("INSERT INTO q VALUES (7)")
                            qcon.commit()
                        with patch.dict(os.environ, {"CRM_DB": str(fake_crm)}):
                            pg_ro = SQLITE.read_only(fake_crm, timeout=5)
                            try:
                                self.assertEqual(DB_ACCESS.db_dialect(pg_ro), "postgresql")
                                self.assertEqual(pg_ro.execute("SELECT count(*) FROM customers").fetchone()[0], 1)
                            finally:
                                pg_ro.close()
                            q_ro = SQLITE.read_only(fake_queue, timeout=5)
                            try:
                                self.assertEqual(DB_ACCESS.db_dialect(q_ro), "sqlite")
                                self.assertEqual(q_ro.execute("SELECT x FROM q").fetchone()[0], 7)
                            finally:
                                q_ro.close()

                        # crm_app cannot alter display_id_counters directly or truncate tables.
                        import psycopg
                        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                            conn.execute("UPDATE display_id_counters SET n=0 WHERE entity='customers'")
                        conn.rollback()
                        counts = verify_installed_schema(conn, schema="crm_test")
                        self.assertEqual(counts["ordinary_tables"], 159)
                        self.assertEqual(counts["triggers"], 5)
                        # display_id_counters is hidden from direct crm_app access.
                        self.assertEqual(counts["display_entities"], 0)
                    finally:
                        conn.close()
                finally:
                    close_pg_pools()

            # Verify crm_readonly role can read and cannot write or allocate IDs.
            ro_env = {
                "CRM_DB_ENGINE": "postgresql",
                "CRM_PG_HOST": str(root / "socket"),
                "CRM_PG_PORT": str(PG_CLUSTER.PG.PORT),
                "CRM_PG_DATABASE": "postgres",
                "CRM_PG_USER": "crm_readonly",
                "CRM_PG_PASSWORD": passwords["crm_readonly"],
                "CRM_PG_SCHEMA": "crm_test",
            }
            with patch.dict(os.environ, ro_env):
                try:
                    ro_conn = db.get_conn()
                    try:
                        import psycopg
                        ro_counts = verify_installed_schema(ro_conn, schema="crm_test")
                        self.assertEqual(ro_counts["ordinary_tables"], 160)
                        self.assertEqual(ro_counts["display_entities"], 25)
                        row = ro_conn.execute("SELECT count(*) FROM customers").fetchone()
                        self.assertEqual(row[0], 1)
                        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                            ro_conn.execute("DELETE FROM customers")
                        ro_conn.rollback()
                        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                            ro_conn.execute("SELECT allocate_display_id('customers')")
                        ro_conn.rollback()
                    finally:
                        ro_conn.close()
                finally:
                    close_pg_pools()

    def test_pg_env_file_loader_enforces_0600_and_precedence(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / "pg.env"
            env_file.write_text(
                "export CRM_PG_HOST='127.0.0.1'\n"
                "export CRM_PG_PORT='5432'\n"
                "export CRM_PG_DATABASE='test_db'\n"
                "export CRM_PG_USER='crm_app'\n"
                "export CRM_PG_SCHEMA='p3_env_test'\n",
                encoding="utf-8",
            )
            os.chmod(env_file, 0o644)
            with patch.dict(os.environ, {"CRM_PG_ENV_FILE": str(env_file)}, clear=True):
                with self.assertRaisesRegex(RuntimeError, "0600"):
                    postgres_config(require=True)
            os.chmod(env_file, 0o600)
            with patch.dict(
                os.environ,
                {"CRM_PG_ENV_FILE": str(env_file), "CRM_PG_SCHEMA": "p3_override"},
                clear=True,
            ):
                cfg = postgres_config(require=True)
                self.assertEqual(cfg["host"], "127.0.0.1")
                self.assertEqual(cfg["database"], "test_db")
                self.assertEqual(cfg["user"], "crm_app")
                self.assertEqual(cfg["schema"], "p3_override")
