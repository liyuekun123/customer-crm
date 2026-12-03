import os
import tempfile
import unittest
from unittest.mock import patch

import db


class DatabaseSafetyTests(unittest.TestCase):
    def test_runtime_factory_sqlite_and_configuration_mismatch(self):
        from database_runtime_factory import open_runtime
        with tempfile.TemporaryDirectory() as root:
            path=os.path.join(root,"factory.sqlite")
            with patch.dict(os.environ,{"CRM_DB_ENGINE":"sqlite"}):
                with open_runtime(sqlite_path=path) as c:
                    c.execute("CREATE TABLE factory_probe(id INTEGER)")
                    c.commit()
                import sqlite3
                with self.assertRaises(sqlite3.ProgrammingError):c.execute("SELECT 1")
                with self.assertRaises(ValueError):
                    with open_runtime(sqlite_path=path,postgres_role="p3_prospect_score"):pass
            with patch("db.get_conn") as sqlite_open:
                for engine,kwargs in (("postgresql",{"sqlite_path":path}),
                        ("postgresql",{}),("invalid",{})):
                    with patch.dict(os.environ,{"CRM_DB_ENGINE":engine}),self.assertRaises((ValueError,RuntimeError)):
                        with open_runtime(**kwargs):pass
                sqlite_open.assert_not_called()

    def test_legacy_direct_business_connections_fail_closed(self):
        import company_runtime_scope as scope
        import lanjing_workspace_service as ws
        import lanjing_draft_service as draft
        import quickemailverification_service as qev
        with tempfile.TemporaryDirectory() as root:
            path=os.path.join(root,"lanjing_crm.db")
            for engine in ("postgresql","invalid"):
                with self.subTest(engine=engine),patch.dict(os.environ,{"CRM_DB_ENGINE":engine}),patch("sqlite3.connect") as opened:
                    with self.assertRaises(RuntimeError):scope.assert_scoped_runtime()
                    self.assertFalse(scope.outbound_transport_ready())
                    self.assertFalse(scope.whatsapp_transport_ready())
                    with self.assertRaises(RuntimeError):ws._open(dbfile=path)
                    with self.assertRaises(RuntimeError):ws._open(writable=True,dbfile=path)
                    with self.assertRaises(RuntimeError):draft._db(path)
                    with patch.object(qev,"required",return_value=True):
                        with self.assertRaisesRegex(qev.VerificationBlocked,"qev_provider_database_unavailable"):
                            qev.require_provider_context("generate_initial_outreach_v1",{"contact":{"email":"buyer@example.invalid"}})
                    opened.assert_not_called()
                    self.assertFalse(os.path.exists(path))

    def test_explicit_engine_rejects_unready_backend_before_open_or_create(self):
        with tempfile.TemporaryDirectory() as root:
            path=os.path.join(root,"missing","crm.db")
            for engine in ("postgresql","mysql","","SQLite"):
                with self.subTest(engine=engine),patch.dict(os.environ,{"CRM_DB_ENGINE":engine}):
                    with patch("sqlite_connection_policy.open_connection") as opened:
                        with self.assertRaises(RuntimeError):
                            db.get_conn(path)
                        opened.assert_not_called()
                    self.assertFalse(os.path.exists(os.path.dirname(path)))

    def test_default_and_explicit_sqlite_engine(self):
        from database_engine_config import selected_engine
        with patch.dict(os.environ,{}):
            os.environ.pop("CRM_DB_ENGINE",None)
            self.assertEqual(selected_engine(),"sqlite")
        with tempfile.TemporaryDirectory() as root,patch.dict(os.environ,{"CRM_DB_ENGINE":"sqlite"}):
            self.assertEqual(selected_engine(),"sqlite")
            c=db.get_conn(os.path.join(root,"crm.db"))
            c.close()

    def test_init_db_rejects_explicit_sqlite_connection_when_pg_selected(self):
        import sqlite3
        c=sqlite3.connect(":memory:")
        try:
            with patch.dict(os.environ,{"CRM_DB_ENGINE":"postgresql"}):
                with self.assertRaisesRegex(RuntimeError,"not yet enabled"):
                    db.init_db(c)
            self.assertEqual(c.execute("SELECT count(*) FROM sqlite_master").fetchone()[0],0)
        finally:
            c.close()

    def test_test_process_cannot_open_production_database(self):
        with self.assertRaisesRegex(RuntimeError, "测试进程禁止连接真实 CRM 数据库"):
            db.get_conn(db.PRODUCTION_DB_PATH)

    def test_test_process_cannot_open_active_lanjing_database(self):
        with self.assertRaisesRegex(RuntimeError, "测试进程禁止连接真实 CRM 数据库"):
            db.get_conn(db.LANJING_PRODUCTION_DB_PATH)

    def test_test_process_can_open_explicit_temp_database(self):
        fd, path = tempfile.mkstemp(prefix="crm-db-safety-", suffix=".db")
        os.close(fd)
        os.unlink(path)
        try:
            conn = db.get_conn(path)
            conn.execute("CREATE TABLE safety_probe(id INTEGER PRIMARY KEY)")
            conn.commit()
            conn.close()
            self.assertTrue(os.path.exists(path))
        finally:
            if os.path.exists(path):
                os.unlink(path)


if __name__ == "__main__":
    unittest.main()
