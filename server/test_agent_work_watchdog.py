from __future__ import annotations

import datetime as dt
import json
import unittest

import agent_work_watchdog as W


def run_row(run_id: str, *, ref: str = "PRO-X", selected: int = 1,
            processed: int = 0, researched: int = 0, approval_delta: int = 0,
            auto_before: int = 1, auto_after: int = 1, finished_at: str = "2026-09-30 12:00:00"):
    payload = {
        "summary": {
            "selected": selected,
            "processed": processed,
            "researched": researched,
            "approval_delta": approval_delta,
            "auto_before": auto_before,
            "auto_after": auto_after,
        },
        "results": [
            {"item": {"source_ref": ref, "company_name": "Example"}, "status": "needs_human"}
        ] if selected else [],
    }
    return {
        "id": run_id,
        "status": "completed",
        "started_at": finished_at,
        "finished_at": finished_at,
        "result_json": json.dumps(payload),
    }


class AgentWorkWatchdogTests(unittest.TestCase):
    def base_worker(self):
        return {
            "enabled": True,
            "running": True,
            "interval_seconds": 600,
            "approval_cap": 8,
            "last_tick": "2026-09-30 12:00:00",
        }

    def test_repeated_zero_progress_same_candidate_is_stalled(self):
        runs = [
            run_row("AWR-3"),
            run_row("AWR-2"),
            run_row("AWR-1"),
        ]
        out = W.assess(
            worker_status=self.base_worker(),
            counts={"auto": 1, "approval": 1, "review_backlog": 10, "agent_gate": 2, "identity_repair": 3},
            recent_runs=runs,
            due_non_send=4,
            now=dt.datetime(2026, 9, 30, 12, 1, 0),
            startup_age_seconds=3600,
        )
        self.assertEqual(out["health"], "stalled")
        self.assertEqual(out["stalled_runs"], 3)
        self.assertEqual(out["stall_refs"], ["PRO-X"])

    def test_approval_cap_is_expected_pause_not_stall(self):
        runs = [run_row("AWR-3"), run_row("AWR-2"), run_row("AWR-1")]
        out = W.assess(
            worker_status=self.base_worker(),
            counts={"auto": 5, "approval": 8, "review_backlog": 0, "agent_gate": 0, "identity_repair": 0},
            recent_runs=runs,
            due_non_send=0,
            now=dt.datetime(2026, 9, 30, 12, 1, 0),
            startup_age_seconds=3600,
        )
        self.assertEqual(out["health"], "paused_for_approval")

    def test_zero_auto_with_backlog_is_coverage_gap(self):
        out = W.assess(
            worker_status=self.base_worker(),
            counts={"auto": 0, "approval": 2, "review_backlog": 31, "agent_gate": 3, "identity_repair": 11},
            recent_runs=[run_row("AWR-4", processed=1, auto_before=1, auto_after=0)],
            due_non_send=29,
            now=dt.datetime(2026, 9, 30, 12, 1, 0),
            startup_age_seconds=3600,
        )
        self.assertEqual(out["health"], "idle_with_backlog")
        self.assertEqual(out["coverage_gap"]["review_backlog"], 31)
        self.assertEqual(out["coverage_gap"]["due_non_send_tasks"], 29)

    def test_true_idle_is_healthy(self):
        out = W.assess(
            worker_status=self.base_worker(),
            counts={"auto": 0, "approval": 1, "review_backlog": 0, "agent_gate": 0, "identity_repair": 0},
            recent_runs=[run_row("AWR-4", processed=1, auto_before=1, auto_after=0)],
            due_non_send=0,
            now=dt.datetime(2026, 9, 30, 12, 1, 0),
            startup_age_seconds=3600,
        )
        self.assertEqual(out["health"], "healthy")

    def test_orchestrator_mode_uses_orchestrator_thread_and_last_run_as_heartbeat(self):
        legacy = self.base_worker()
        legacy["running"] = False
        legacy["last_tick"] = "2026-09-30 10:00:00"
        merged = W.merge_orchestrator_status(legacy, {
            "background_enabled": True,
            "background_running": True,
            "interval_seconds": 600,
            "last_run": {
                "id": "ORC-42", "status": "completed",
                "started_at": "2026-09-30 11:59:00", "finished_at": "2026-09-30 12:00:00",
                "error": None,
            },
        })
        self.assertTrue(merged["running"])
        self.assertFalse(merged["legacy_running"])
        self.assertEqual(merged["execution_mode"], "orchestrator")
        self.assertEqual(merged["last_tick"], "2026-09-30 12:00:00")
        self.assertEqual(merged["last_run_id"], "ORC-42")
        out = W.assess(
            worker_status=merged,
            counts={"auto": 0, "approval": 0, "review_backlog": 1, "agent_gate": 0, "identity_repair": 0},
            recent_runs=[], due_non_send=1,
            now=dt.datetime(2026, 9, 30, 12, 1, 0), startup_age_seconds=3600,
        )
        self.assertEqual(out["health"], "idle_with_backlog")
        self.assertIsNone(out["heartbeat_reason"])

    def test_stopped_thread_is_heartbeat_lost(self):
        worker = self.base_worker()
        worker["running"] = False
        out = W.assess(
            worker_status=worker,
            counts={"auto": 0, "approval": 0, "review_backlog": 0, "agent_gate": 0, "identity_repair": 0},
            recent_runs=[],
            due_non_send=0,
            now=dt.datetime(2026, 9, 30, 12, 1, 0),
            startup_age_seconds=300,
        )
        self.assertEqual(out["health"], "heartbeat_lost")
        self.assertEqual(out["heartbeat_reason"], "worker_thread_not_running")

    def test_old_tick_is_heartbeat_lost(self):
        worker = self.base_worker()
        worker["last_tick"] = "2026-09-30 11:20:00"
        out = W.assess(
            worker_status=worker,
            counts={"auto": 0, "approval": 0, "review_backlog": 0, "agent_gate": 0, "identity_repair": 0},
            recent_runs=[],
            due_non_send=0,
            now=dt.datetime(2026, 9, 30, 12, 0, 0),
            startup_age_seconds=3600,
        )
        self.assertEqual(out["health"], "heartbeat_lost")
        self.assertEqual(out["heartbeat_reason"], "last_tick_too_old")


if __name__ == "__main__":
    unittest.main()
