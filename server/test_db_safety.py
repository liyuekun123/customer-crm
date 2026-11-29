import os
import tempfile
import unittest
from unittest.mock import patch

import db


class DatabaseSafetyTests(unittest.TestCase):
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
