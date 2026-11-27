"""Regression: API/worker connections tolerate short SQLite writer contention."""
import os
import sqlite3
import tempfile
import threading
import time
import unittest

import db


class DatabaseBusyTimeoutTest(unittest.TestCase):
    def test_shared_connection_waits_for_transient_writer(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "crm.db")
            writer = sqlite3.connect(path, timeout=1)
            writer.execute("CREATE TABLE ledger (id INTEGER PRIMARY KEY)")
            writer.execute("PRAGMA journal_mode=WAL")
            writer.commit()
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("INSERT INTO ledger VALUES (1)")
            released = threading.Event()

            # sqlite3 connections are thread-affine; signal the owner thread
            # to release its lock while a separate worker tries to write.
            result = {}

            def contender():
                conn = db.get_conn(path)
                try:
                    result["busy_ms"] = conn.execute("PRAGMA busy_timeout").fetchone()[0]
                    conn.execute("INSERT INTO ledger VALUES (2)")
                    conn.commit()
                    result["ok"] = True
                except Exception as exc:
                    result["error"] = exc
                finally:
                    conn.close()
                    released.set()

            thread = threading.Thread(target=contender)
            thread.start()
            try:
                time.sleep(0.2)
                writer.commit()
                self.assertTrue(released.wait(4))
            finally:
                writer.rollback()
                writer.close()
                thread.join(5)
            self.assertNotIn("error", result)
            self.assertTrue(result.get("ok"))
            self.assertEqual(result["busy_ms"], db.SQLITE_BUSY_TIMEOUT_SECONDS * 1000)


if __name__ == "__main__":
    unittest.main()
