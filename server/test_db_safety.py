import os
import tempfile
import unittest

import db


class DatabaseSafetyTests(unittest.TestCase):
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
