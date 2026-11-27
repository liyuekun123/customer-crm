import datetime
import os
import tempfile
import unittest
from unittest.mock import patch

import db
import orchestrator_supervisor as S


class OrchestratorSupervisorTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="orc-supervisor-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        conn = db.get_conn(self.path)
        db.init_db(conn)
        conn.close()
        self.get_conn_patch = patch.object(S, "get_conn", lambda: db.get_conn(self.path))
        self.get_conn_patch.start()

    def tearDown(self):
        self.get_conn_patch.stop()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def _insert_run(self, run_id, status, started_at, *, error=None):
        conn = db.get_conn(self.path)
        conn.execute(
            """INSERT INTO worker_orchestrator_runs(
                 id,mode,status,requested_limit,requested_by,started_at,finished_at,
                 completed_steps,stopped_after,error,result_json,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                run_id, "execute", status, 5, "orchestrator_background",
                started_at,
                started_at if status != "running" else None,
                9 if status == "completed" else 0,
                "inbound_sync" if status == "failed" else None,
                error,
                "{}",
                started_at,
                started_at,
            ),
        )
        conn.commit()
        conn.close()

    def test_dead_thread_is_auto_restarted_and_recovery_notified(self):
        self._insert_run("ORC-S1", "completed", "2026-10-02 14:00:00")
        with patch.object(S.ORC, "status", side_effect=[
            {"background_enabled": True, "background_running": False, "run_lock_busy": False},
            {"background_enabled": True, "background_running": True, "run_lock_busy": False},
        ]), patch.object(S.ORC, "start", return_value={"started": True}) as starter:
            out = S.check_once()
        self.assertTrue(out["ok"])
        self.assertEqual(out["health"], "recovered")
        starter.assert_called_once()
        conn = db.get_conn(self.path)
        row = conn.execute(
            "SELECT * FROM crm_notifications WHERE dedupe_key='orchestrator-supervisor:auto-recovered'"
        ).fetchone()
        conn.close()
        self.assertIsNotNone(row)
        self.assertEqual(row["kind"], "orchestrator_auto_recovered")

    def test_stale_idle_scheduler_is_safely_restarted(self):
        self._insert_run("ORC-S2", "completed", "2026-10-02 10:00:00")
        now = datetime.datetime(2026, 10, 2, 15, 0, 0)
        with patch.object(S, "inspect", return_value={
            "runtime": {"background_enabled": True, "background_running": True},
            "latest": {"id": "ORC-S2", "status": "completed"},
            "latest_age_seconds": 18000.0,
            "stale": True,
            "no_runs": False,
            "consecutive_failures": 0,
            "run_lock_busy": False,
        }), patch.object(S.ORC, "stop") as stopper, patch.object(
            S.ORC, "start", return_value={"started": True}
        ) as starter, patch.object(
            S.ORC, "status", return_value={"background_running": True}
        ):
            out = S.check_once()
        self.assertEqual(out["health"], "recovered_stale")
        stopper.assert_called_once()
        starter.assert_called_once()

    def test_stale_busy_run_alerts_without_starting_duplicate(self):
        self._insert_run("ORC-S3", "running", "2026-10-02 10:00:00")
        with patch.object(S, "inspect", return_value={
            "runtime": {"background_enabled": True, "background_running": True},
            "latest": {"id": "ORC-S3", "status": "running"},
            "latest_age_seconds": 18000.0,
            "stale": True,
            "no_runs": False,
            "consecutive_failures": 0,
            "run_lock_busy": True,
        }), patch.object(S.ORC, "start") as starter:
            out = S.check_once()
        self.assertFalse(out["ok"])
        self.assertEqual(out["health"], "stale")
        starter.assert_not_called()
        conn = db.get_conn(self.path)
        row = conn.execute(
            "SELECT * FROM crm_notifications WHERE dedupe_key='orchestrator-supervisor:stale'"
        ).fetchone()
        conn.close()
        self.assertIsNotNone(row)
        self.assertEqual(row["severity"], "error")

    def test_three_consecutive_failures_raise_error(self):
        for i in range(3):
            self._insert_run(
                f"ORC-F{i}", "failed", f"2099-01-01 14:0{i}:00",
                error="ordinary inbound email sync failed",
            )
        with patch.object(S.ORC, "status", return_value={
            "background_enabled": True,
            "background_running": True,
            "run_lock_busy": False,
        }):
            out = S.check_once()
        self.assertFalse(out["ok"])
        self.assertEqual(out["health"], "consecutive_failures")
        conn = db.get_conn(self.path)
        row = conn.execute(
            "SELECT * FROM crm_notifications WHERE dedupe_key='orchestrator-supervisor:consecutive-failures'"
        ).fetchone()
        conn.close()
        self.assertIsNotNone(row)
        self.assertEqual(row["severity"], "error")


if __name__ == "__main__":
    unittest.main()
