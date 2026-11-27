import sqlite3
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import prospect_discovery_worker as W


class _FakeConn:
    def __init__(self, closed):
        self.closed = closed

    def close(self):
        self.closed.append(True)


class ProspectDiscoveryWorkerTests(unittest.TestCase):
    def test_next_run_prefers_oldest_pending_or_running(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("create table discovery_runs(id text,status text,started_at text)")
        conn.executemany(
            "insert into discovery_runs values(?,?,?)",
            [
                ("DRN-C", "completed", "2026-09-30 10:00:00"),
                ("DRN-B", "pending", "2026-09-30 10:02:00"),
                ("DRN-A", "running", "2026-09-30 10:01:00"),
            ],
        )
        self.assertEqual(W._next_run_id(conn), "DRN-A")
        conn.close()

    def test_process_run_completes_without_any_client_continue_calls(self):
        closed = []
        calls = []

        def factory():
            return _FakeConn(closed)

        def execute(conn, run_id):
            calls.append(run_id)
            if len(calls) < 3:
                return {"id": run_id, "status": "running", "progress": {"processed_queries": len(calls)}}
            return {"id": run_id, "status": "completed", "progress": {"processed_queries": 3}}

        stop = threading.Event()
        result = W.process_run(
            "DRN-SERVER",
            conn_factory=factory,
            execute_batch=execute,
            stop_event=stop,
        )
        self.assertEqual(result["status"], "completed")
        self.assertEqual(calls, ["DRN-SERVER", "DRN-SERVER", "DRN-SERVER"])
        self.assertEqual(len(closed), 3)

    def test_start_immediately_recovers_persisted_active_run(self):
        old_enabled = W._ENABLED
        old_thread = W._thread
        try:
            W._ENABLED = True
            W._thread = None
            W._stop.clear()
            with patch.object(W, "_find_next_run", return_value="DRN-RECOVER") as find_run:
                def finish(run_id):
                    self.assertEqual(run_id, "DRN-RECOVER")
                    W._stop.set()
                    return {"id": run_id, "status": "completed"}

                with patch.object(W, "process_run", side_effect=finish) as process:
                    W.start()
                    W._thread.join(timeout=1.5)
                    self.assertFalse(W._thread.is_alive())
                    find_run.assert_called()
                    process.assert_called_once_with("DRN-RECOVER")
        finally:
            W._stop.set()
            W._wake.set()
            W._ENABLED = old_enabled
            W._thread = old_thread

    def test_frontend_is_read_only_after_run_creation(self):
        app_js = (Path(__file__).parent.parent / "web" / "app.js").read_text(encoding="utf-8")
        self.assertNotIn('post("/api/discovery/runs/" + runId + "/continue"', app_js)
        self.assertIn('api("/api/discovery/runs?limit=100")', app_js)
        self.assertIn("服务器后台运行中", app_js)
        self.assertIn("服务器任务队列", app_js)
        self.assertIn("排队中", app_js)
        self.assertIn("点击任务切换查看", app_js)
        self.assertIn("可刷新或离线", app_js)
        self.assertIn('data-discovery-run-id', app_js)


if __name__ == "__main__":
    unittest.main()
