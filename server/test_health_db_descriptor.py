"""End-to-end tests for /api/health database engine & target reporting."""
from __future__ import annotations

import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

SERVER_DIR = Path(__file__).resolve().parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

os.environ["CRM_TEST_MODE"] = "1"

import app as crm_app
import db as crm_db
from postgres_compat import PGCompatConnection, PGCompatRow


class _FakePGCursor:
    def __init__(self, rows):
        self._rows = list(rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _FakeRawPGConn:
    """Minimal raw psycopg-like connection wrapped by real PGCompatConnection."""

    def __init__(self, *, host="127.0.0.1", port: int | None = 5432, dbname="lanjing_crm", user="secret_user", password="secret_password", sql_meta=None):
        from psycopg import pq
        self.info = types.SimpleNamespace(
            host=host,
            port=port,
            dbname=dbname,
            user=user,
            password=password,
            transaction_status=pq.TransactionStatus.IDLE,
        )
        self.closed = False
        self.row_factory = None
        self._sql_meta = sql_meta

    def rollback(self):
        return None

    def commit(self):
        return None

    def execute(self, sql, params=None):
        low = " ".join(str(sql).lower().split())
        if "count(*) from customers" in low:
            return _FakePGCursor([(42,)])
        if "count(*) from events" in low:
            return _FakePGCursor([(99,)])
        if "current_database()" in low:
            if isinstance(self._sql_meta, Exception):
                raise self._sql_meta
            if self._sql_meta is not None:
                return _FakePGCursor([self._sql_meta])
            return _FakePGCursor([("lanjing_crm", "public")])
        if "from worker_orchestrator_runs" in low:
            return _FakePGCursor([
                PGCompatRow(
                    ("id", "status", "started_at", "finished_at", "stopped_after", "error"),
                    ("ORC-1", "completed", "2026-12-10 08:00:00", "2026-12-10 08:05:00", None, None),
                )
            ])
        if "from worker_orchestrator_steps" in low:
            return _FakePGCursor([])
        if "from crm_notifications" in low:
            return _FakePGCursor([])
        return _FakePGCursor([])

    def close(self):
        self.closed = True


class HealthDbDescriptorTests(unittest.TestCase):
    def test_health_reports_actual_sqlite_path_not_stale_import_constant(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "health_isolated.db"
            prev_db_path = crm_db.DB_PATH
            try:
                crm_db.DB_PATH = str(db_path)
                crm_db.init_db()
                with patch.object(crm_app, "DB_PATH", "/stale/wrong/lanjing_crm.db"):
                    client = TestClient(crm_app.app, client=("127.0.0.1", 31201))
                    resp = client.get("/api/health")
                self.assertEqual(resp.status_code, 200)
                body = resp.json()
                self.assertTrue(body["ok"])
                self.assertEqual(body["db_engine"], "sqlite")
                self.assertEqual(Path(body["db"]).resolve(), db_path.resolve())
                self.assertNotIn("/stale/wrong/lanjing_crm.db", body["db"])
            finally:
                crm_db.DB_PATH = prev_db_path

    def test_health_reports_postgresql_uri_via_real_pg_compat_connection(self) -> None:
        raw = _FakeRawPGConn(
            host="127.0.0.1",
            port=5432,
            dbname="lanjing_crm",
            user="crm_app_user",
            password="super_secret_password",
        )
        pg_conn = PGCompatConnection(raw, schema="public", read_only=True)
        with patch.object(crm_app, "get_conn", return_value=pg_conn):
            client = TestClient(crm_app.app, client=("127.0.0.1", 31202))
            resp = client.get("/api/health")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["db_engine"], "postgresql")
        self.assertEqual(body["db"], "postgresql://127.0.0.1:5432/lanjing_crm?schema=public")
        self.assertEqual(body["customers"], 42)
        self.assertEqual(body["events"], 99)
        self.assertNotIn(".db", body["db"])
        self.assertNotIn("crm_app_user", body["db"])
        self.assertNotIn("super_secret_password", body["db"])

    def test_health_postgresql_unix_socket_omits_local_socket_dir(self) -> None:
        raw = _FakeRawPGConn(host="/tmp/pg-socket", port=5432, dbname="lanjing_crm")
        pg_conn = PGCompatConnection(raw, schema="lanjing_v2", read_only=True)
        with patch.object(crm_app, "get_conn", return_value=pg_conn):
            client = TestClient(crm_app.app, client=("127.0.0.1", 31203))
            resp = client.get("/api/health")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["db_engine"], "postgresql")
        self.assertEqual(body["db"], "postgresql:///lanjing_crm?schema=lanjing_v2")
        self.assertNotIn("/tmp/pg-socket", body["db"])

    def test_health_postgresql_sql_fallback_when_info_incomplete(self) -> None:
        raw = _FakeRawPGConn(host="127.0.0.1", port=5432, dbname="", sql_meta=("lanjing_prod", "app_schema"))
        pg_conn = PGCompatConnection(raw, schema="", read_only=True)
        engine, target = crm_app._health_db_descriptor(pg_conn)
        self.assertEqual(engine, "postgresql")
        self.assertEqual(target, "postgresql://127.0.0.1:5432/lanjing_prod?schema=app_schema")

    def test_health_postgresql_fallback_logs_warning_and_stays_safe_on_error(self) -> None:
        raw = _FakeRawPGConn(host="", port=None, dbname="", sql_meta=RuntimeError("metadata boom"))
        pg_conn = PGCompatConnection(raw, schema="", read_only=True)
        with self.assertLogs(crm_app.__name__, level="WARNING") as cm:
            engine, target = crm_app._health_db_descriptor(pg_conn)
        self.assertEqual(engine, "postgresql")
        self.assertEqual(target, "postgresql")
        self.assertTrue(any("metadata boom" in m for m in cm.output))


if __name__ == "__main__":
    unittest.main()
