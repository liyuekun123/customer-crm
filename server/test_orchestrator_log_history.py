import gzip
import json
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import orchestrator_log_codec as codec
import orchestrator_log_history as history


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.executescript("""
          CREATE TABLE worker_orchestrator_runs(id TEXT PRIMARY KEY,status TEXT,finished_at TEXT,result_json TEXT);
          CREATE TABLE worker_orchestrator_steps(run_id TEXT,step_index INTEGER,step_name TEXT,result_json TEXT);
        """)
        self.payload = {"steps": [{"index": 1, "name": "synthetic",
                                   "result": {"data": "synthetic" * 5000}}]}
        self.raw = json.dumps(self.payload)
        self.conn.execute("INSERT INTO worker_orchestrator_runs VALUES(?,?,?,?)",
                          ("ORC-SYN", "completed", "2026-01-01", self.raw))
        self.conn.execute("INSERT INTO worker_orchestrator_runs VALUES(?,?,?,?)",
                          ("ORC-RUNNING", "running", None, self.raw))
        self.conn.execute("INSERT INTO worker_orchestrator_steps VALUES(?,?,?,?)",
                          ("ORC-SYN", 1, "synthetic", json.dumps(self.payload["steps"][0]["result"])))
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def test_preview_never_writes(self):
        report, changes = history.plan(self.conn)
        self.assertEqual(report["eligible"], 1)
        self.assertEqual(report["scanned"], 1)
        self.assertLess(report["after_bytes"], report["before_bytes"])
        self.assertEqual(self.conn.execute("SELECT result_json FROM worker_orchestrator_runs WHERE id='ORC-SYN'").fetchone()[0], self.raw)
        self.assertFalse(self.conn.in_transaction)

    def test_archive_exact_roundtrip_and_idempotent(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {"CRM_TEST_MODE":"1"}):
            result = history.compact_test_batch(self.conn, d)
            self.assertEqual(result["updated"], 1)
            with gzip.open(result["archive"], "rt") as f:
                archive = json.load(f)
            self.assertEqual(archive[0]["raw"], self.raw)
            raw = self.conn.execute("SELECT result_json FROM worker_orchestrator_runs WHERE id='ORC-SYN'").fetchone()[0]
            self.assertEqual(codec.decode(self.conn, "ORC-SYN", raw), self.payload)
            self.assertEqual(history.compact_test_batch(self.conn, d)["updated"], 0)
            self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM worker_orchestrator_steps").fetchone()[0], 1)

    def test_failure_before_archive_does_not_write(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {"CRM_TEST_MODE":"1"}), patch.object(history, "_archive", side_effect=OSError("synthetic failure")):
            with self.assertRaises(OSError):
                history.compact_test_batch(self.conn, d)
        self.assertEqual(self.conn.execute("SELECT result_json FROM worker_orchestrator_runs WHERE id='ORC-SYN'").fetchone()[0], self.raw)

    def test_production_apply_blocked(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {"CRM_TEST_MODE":"0"}):
            with self.assertRaises(PermissionError):
                history.compact_test_batch(self.conn, d)

    def test_write_conflict_rolls_back_entire_batch(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {"CRM_TEST_MODE":"1"}):
            self.conn.execute("CREATE TRIGGER reject_compaction BEFORE UPDATE ON worker_orchestrator_runs BEGIN SELECT RAISE(ABORT,'synthetic conflict'); END")
            self.conn.commit()
            with self.assertRaises(sqlite3.IntegrityError):
                history.compact_test_batch(self.conn, d)
            self.assertFalse(self.conn.in_transaction)
            self.assertEqual(self.conn.execute("SELECT result_json FROM worker_orchestrator_runs WHERE id='ORC-SYN'").fetchone()[0], self.raw)
            self.assertEqual(len(os.listdir(d)), 1)

    def test_physical_reclaim_on_temporary_database(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {"CRM_TEST_MODE":"1"}):
            path = os.path.join(d, "synthetic.db")
            target = sqlite3.connect(path)
            try:
                self.conn.backup(target)
                target.execute("PRAGMA foreign_keys=ON")
                before = os.path.getsize(path)
                result = history.compact_test_batch(target, os.path.join(d, "archive"))
                self.assertEqual(result["updated"], 1)
                target.execute("VACUUM")
                self.assertLess(os.path.getsize(path), before)
                self.assertEqual(target.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertEqual(target.execute("PRAGMA foreign_key_check").fetchall(), [])
                self.assertEqual(target.execute("SELECT COUNT(*) FROM worker_orchestrator_runs").fetchone()[0], 2)
                raw = target.execute("SELECT result_json FROM worker_orchestrator_runs WHERE id='ORC-SYN'").fetchone()[0]
                self.assertEqual(codec.decode(target, "ORC-SYN", raw), self.payload)
            finally:
                target.close()
