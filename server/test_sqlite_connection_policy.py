import sqlite3
from contextlib import closing
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import sqlite_connection_policy as policy


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)/"test db #1.db"
        with closing(policy.open_connection(self.path,mode="create",timeout=1)) as c:
            c.execute("CREATE TABLE ledger(id INTEGER PRIMARY KEY)")
            c.execute("PRAGMA journal_mode=WAL")
            c.commit()

    def test_readonly_never_creates_and_refuses_write(self):
        with closing(policy.read_only(self.path,timeout=1,rows=True)) as c:
            self.assertEqual(c.execute("PRAGMA query_only").fetchone()[0],1)
            self.assertEqual(c.execute("PRAGMA busy_timeout").fetchone()[0],1000)
            with self.assertRaises(sqlite3.OperationalError):
                c.execute("INSERT INTO ledger VALUES (1)")
        absent=self.path.parent/"missing.db"
        for mode in ("ro","rw"):
            with self.assertRaises(sqlite3.OperationalError):
                policy.open_connection(absent,mode=mode,timeout=1)
        self.assertFalse(absent.exists())

    def test_queue_isolation_and_no_implicit_replay(self):
        with closing(policy.open_connection(self.path,mode="rw",timeout=0.05,isolation_level=None)) as a, closing(policy.open_connection(self.path,mode="rw",timeout=0.05,isolation_level=None)) as b:
            policy.begin_write(a)
            a.execute("INSERT INTO ledger VALUES (1)")
            with self.assertRaises(RuntimeError):
                policy.begin_write(a)
            with self.assertRaises(sqlite3.OperationalError) as caught:
                policy.begin_write(b)
            self.assertTrue(policy.is_lock_conflict(caught.exception))
            self.assertFalse(b.in_transaction)
            a.commit()
            policy.begin_write(b)
            b.execute("INSERT INTO ledger VALUES (2)")
            b.commit()
            self.assertEqual(b.execute("SELECT count(*) FROM ledger").fetchone()[0],2)
            self.assertFalse(policy.is_lock_conflict(sqlite3.OperationalError("disk I/O error")))

    def test_core_foreign_keys_and_frozen_database(self):
        with closing(policy.open_connection(self.path,mode="rw",timeout=policy.CRM_TIMEOUT,rows=True,foreign_keys=True)) as c:
            self.assertEqual(c.execute("PRAGMA foreign_keys").fetchone()[0],1)
            self.assertEqual(c.execute("PRAGMA busy_timeout").fetchone()[0],20000)
            self.assertEqual(c.execute("PRAGMA journal_mode").fetchone()[0],"wal")
        with patch("legacy_archive_guard.is_frozen",return_value=True):
            with self.assertRaises(PermissionError):
                policy.open_connection(self.path,mode="rw",timeout=1)
            with closing(policy.read_only(self.path)) as c:
                self.assertEqual(c.execute("PRAGMA query_only").fetchone()[0],1)

    def test_explicit_mode_and_timeout_required(self):
        for mode,timeout in (("unknown",1),("rw",-1),("ro",61)):
            with self.assertRaises(ValueError):
                policy.open_connection(self.path,mode=mode,timeout=timeout)

    def test_external_boundary_requires_committed_checkpoint(self):
        with closing(policy.open_connection(self.path,mode="rw",timeout=1)) as c:
            policy.require_no_transaction(c)
            policy.begin_write(c)
            with self.assertRaises(RuntimeError):
                policy.require_no_transaction(c)
            c.rollback()
            policy.require_no_transaction(c)

    def test_test_process_cannot_write_real_database_via_policy(self):
        import db
        for path in (db.PRODUCTION_DB_PATH,db.LANJING_PRODUCTION_DB_PATH):
            with self.assertRaises(RuntimeError):
                policy.open_connection(path,mode="rw",timeout=1)
