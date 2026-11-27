import json
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
import orchestrator_log_maintenance as m


class MaintenanceTests(unittest.TestCase):
    def test_cutoff_and_resume(self):
        c = sqlite3.connect(":memory:")
        try:
            c.executescript("""
              CREATE TABLE worker_orchestrator_runs(id TEXT PRIMARY KEY,status TEXT,finished_at TEXT,result_json TEXT);
              CREATE TABLE worker_orchestrator_steps(run_id TEXT,step_index INTEGER,step_name TEXT,result_json TEXT);
            """)
            v = {"data":"synthetic"*500}
            raw = json.dumps({"steps":[{"index":1,"name":"step","result":v}]})
            for rid in ("ORC-000001","ORC-000002"):
                c.execute("INSERT INTO worker_orchestrator_runs VALUES(?,?,?,?)",(rid,"completed","2026-01-01",raw))
                c.execute("INSERT INTO worker_orchestrator_steps VALUES(?,?,?,?)",(rid,1,"step",json.dumps(v)))
            c.commit()
            with tempfile.TemporaryDirectory() as d:
                a=m.execute(c,Path(d)/"archive","ORC-000001",batches=2)
                self.assertTrue(a["done"])
                self.assertEqual(a["updated"],1)
                self.assertEqual(c.execute("SELECT result_json FROM worker_orchestrator_runs WHERE id='ORC-000002'").fetchone()[0],raw)
                b=m.execute(c,Path(d)/"archive","ORC-000001",batches=2)
                self.assertEqual(b["updated"],0)
        finally:
            c.close()

    def test_lock_retry_is_bounded_and_unknown_errors_propagate(self):
        c=sqlite3.connect(":memory:")
        try:
            c.executescript("CREATE TABLE worker_orchestrator_runs(id TEXT,status TEXT,finished_at TEXT); INSERT INTO worker_orchestrator_runs VALUES('ORC-1','completed','x');")
            locked=sqlite3.OperationalError("database is locked")
            locked.sqlite_errorcode=sqlite3.SQLITE_BUSY
            report={"scanned":1,"eligible":1,"updated":1,"invalid":0,"before_bytes":100,"after_bytes":10,"already_compact":0,"next_after_id":"ORC-1"}
            with patch.object(m.history,"_compact_batch",side_effect=[locked,report]) as fn,patch.object(m.time,"sleep"):
                self.assertEqual(m.execute(c,"unused","ORC-1",batches=2)["updated"],1)
                self.assertEqual(fn.call_count,2)
            with patch.object(m.history,"_compact_batch",side_effect=locked) as fn,patch.object(m.time,"sleep"):
                with self.assertRaises(sqlite3.OperationalError):
                    m.execute(c,"unused","ORC-1",batches=1)
                self.assertEqual(fn.call_count,4)
            with patch.object(m.history,"_compact_batch",side_effect=sqlite3.OperationalError("disk I/O error")) as fn:
                with self.assertRaises(sqlite3.OperationalError):
                    m.execute(c,"unused","ORC-1",batches=1)
                self.assertEqual(fn.call_count,1)
        finally:
            c.close()
