"""P0-1/P0-2 synthetic tests. No live search, Provider, CRM, or send."""
from __future__ import annotations

import datetime as dt
import os
import sqlite3
import unittest
from unittest import mock

import p3_work_budget as P3
import daily_acquisition_controller as DAC
import worker_orchestrator_service as O
import agent_execution_audit as AUDIT
import acquisition_supply_alert_service as ALERTS
import acquisition_idle_recovery as IDLE


class P3DiscoveryBackoffTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("""CREATE TABLE discovery_runs(
            id TEXT,created_by TEXT,status TEXT,completed_at TEXT,
            new_candidates INTEGER,qualified_candidates INTEGER,
            country_scope TEXT,product_scope TEXT)""")
        self.now = dt.datetime(2026, 11, 21, 12, 0, 0)
        self.flags = mock.patch.dict(os.environ, {
            "CRM_P3_DISCOVERY_BACKOFF_ENABLED": "1",
        })
        self.flags.start()
        self.addCleanup(self.flags.stop)
        self.addCleanup(self.conn.close)

    def add(self, n, minute, *, new=0, qualified=0,
            owner="daily_acquisition", country="India", product="AO-168"):
        import json
        self.conn.execute(
            """INSERT INTO discovery_runs VALUES(?,?,?,?,?,?,?,?)""",
            (
                f"DRN-{n}", owner, "completed",
                f"2026-11-21 11:{minute:02}:00",
                new, qualified,
                json.dumps([country]), json.dumps([product]),
            ),
        )

    def test_zero_yield_30_60_120_minutes_then_resume(self):
        for n in range(1, 4):
            self.add(n, 38 + n)
        result = P3.discovery_backoff(self.conn, now=self.now)
        self.assertTrue(result["active"])
        self.assertEqual(result["cooldown_minutes"], 30)
        self.assertEqual(result["consecutive_zero_yield"], 3)
        for n in range(4, 7):
            self.add(n, 38 + n)
        self.assertEqual(P3.discovery_backoff(
            self.conn, now=self.now)["cooldown_minutes"], 60)
        for n in range(7, 10):
            self.add(n, 38 + n)
        result = P3.discovery_backoff(self.conn, now=self.now)
        self.assertEqual(result["cooldown_minutes"], 120)
        self.assertTrue(result["active"])
        expired = P3.discovery_backoff(
            self.conn, now=dt.datetime(2026, 11, 21, 15, 0))
        self.assertFalse(expired["active"])
        self.assertEqual(expired["reason"], "cooldown_elapsed")

    def test_productive_run_resets_and_manual_runs_do_not_count(self):
        self.add(1, 48)
        self.add(2, 49)
        self.add(3, 50, owner="manual_api")
        self.add(4, 51, new=1)
        self.assertEqual(
            P3.discovery_backoff(self.conn, now=self.now)
            ["consecutive_zero_yield"], 0)
        self.assertFalse(P3.discovery_backoff(
            self.conn, now=self.now)["active"])
        self.add(5, 52)
        self.add(6, 53)
        self.assertEqual(
            P3.discovery_backoff(self.conn, now=self.now)
            ["consecutive_zero_yield"], 2)

    def test_scope_cooldown_only_matching_zero_yield(self):
        self.add(1, 50, country="India", product="AO-168")
        match = P3.same_scope_backoff(
            self.conn, country="India", product_codes=["AO-168"],
            now=self.now)
        self.assertTrue(match["active"])
        self.assertEqual(match["last_run_id"], "DRN-1")
        self.assertFalse(P3.same_scope_backoff(
            self.conn, country="Brazil", product_codes=["AO-168"],
            now=self.now)["active"])
        self.assertFalse(P3.same_scope_backoff(
            self.conn, country="India", product_codes=["AO-1010"],
            now=self.now)["active"])
        self.add(2, 54, new=1)
        self.assertFalse(P3.same_scope_backoff(
            self.conn, country="India", product_codes=["AO-168"],
            now=self.now)["active"])

    def test_disabled_flag_never_blocks(self):
        for n in range(1, 5):
            self.add(n, 40 + n)
        with mock.patch.dict(os.environ, {
            "CRM_P3_DISCOVERY_BACKOFF_ENABLED": "0",
        }):
            self.assertFalse(P3.discovery_backoff(
                self.conn, now=self.now)["active"])
            self.assertFalse(P3.same_scope_backoff(
                self.conn, country="India", product_codes=["AO-168"],
                now=self.now)["active"])

    def test_busy_read_degrades_safely_without_failing_other_lanes(self):
        busy = mock.Mock()
        busy.execute.side_effect = sqlite3.OperationalError("database is locked")
        one = P3.discovery_backoff(busy, now=self.now)
        two = P3.same_scope_backoff(
            busy, country="India", product_codes=["AO-168"], now=self.now)
        self.assertFalse(one["active"])
        self.assertTrue(one["degraded"])
        self.assertFalse(two["active"])
        self.assertTrue(two["degraded"])

    def test_controller_cooldown_skips_discovery_without_writes(self):
        snap = {"decision": {"mode": "running"}, "deficits": {}, "inventory": {}}
        fake_conn = mock.MagicMock()
        with (
            mock.patch.object(DAC, "_refresh_daily_run",
                              return_value={"preview": snap, "run": {"id": "ACQ-TEST"}}) as refresh,
            mock.patch.object(DAC, "_supply_recovery_overlay",
                              return_value=(None, {"recommended_lane": "discovery"})),
            mock.patch.object(DAC, "_effective_supply_lane",
                              return_value={"selected_lane": "discovery", "applied": True}),
            mock.patch.object(DAC, "get_conn", return_value=fake_conn),
            mock.patch.object(DAC, "_finish",
                              return_value=({"version": "fake"}, {"id": "ACQ-TEST"})) as slow_finish,
            mock.patch.object(DAC.P3_BUDGET, "discovery_backoff",
                              return_value={"active": True, "reason": "zero_yield_cooldown"}),
            mock.patch.object(DAC, "select_discovery_scope",
                              side_effect=AssertionError("search scope must not run")),
            mock.patch.object(DAC.DISCOVERY_RUN, "create_run",
                              side_effect=AssertionError("no discovery run may be created")),
        ):
            result = DAC.run_once(limit=5, runtime={})
        self.assertTrue(result["ok"])
        self.assertEqual(result["action"], "discovery_cooldown")
        self.assertEqual(result["selected"], 0)
        self.assertFalse(result["creates_outbound_drafts"])
        self.assertEqual(self.conn.total_changes, 0)
        refresh.assert_called_once()
        slow_finish.assert_not_called()
        self.assertEqual(fake_conn.execute.call_count, 1)
        self.assertEqual(result["daily_run"]["last_action"], "discovery_cooldown")


class P3OptionalWorkBudgetTests(unittest.TestCase):
    def setUp(self):
        self.old_rotation = P3._rotation_offset
        P3._rotation_offset = 0
        self.addCleanup(setattr, P3, "_rotation_offset", self.old_rotation)
        self.flags = mock.patch.dict(os.environ, {
            "CRM_P3_SOFT_BUDGET_ENABLED": "1",
            "CRM_P3_SOFT_BUDGET_SECONDS": "15",
            "CRM_P3_OPTIONAL_MODULES_PER_CYCLE": "2",
        })
        self.flags.start()
        self.addCleanup(self.flags.stop)

    def test_time_checkpoint_rotates_and_records_overrun(self):
        ticks = [100.0]
        now = lambda: ticks[0]
        called = []
        budget = P3.OptionalWorkBudget(
            ("a", "b", "c", "d"), clock=now, seconds=5, per_cycle=2)
        budget.run("a", lambda: (called.append("a"), ticks.__setitem__(0, 108)))
        budget.run("b", lambda: called.append("b"))
        budget.run("c", lambda: called.append("c"))
        result = budget.summary()
        self.assertEqual(called, ["a"])
        self.assertEqual(result["overrun_seconds"], 3.0)
        self.assertEqual(
            {x["reason"] for x in result["deferred"]},
            {"soft_time_budget", "fair_rotation"})
        next_budget = P3.OptionalWorkBudget(
            ("a", "b", "c", "d"), clock=now, seconds=5, per_cycle=2)
        self.assertEqual(next_budget.selected, {"b", "c"})

    def test_mandatory_phase_does_not_consume_optional_budget(self):
        ticks=[100.0];calls=[]
        b=P3.OptionalWorkBudget(("a","b","c"),clock=lambda:ticks[0],seconds=5,per_cycle=2)
        ticks[0]=220
        b.run("a",lambda:calls.append("a"))
        self.assertEqual(calls,["a"])
        self.assertEqual(b.summary()["pre_optional_seconds"],120)
        self.assertEqual(b.summary()["elapsed_seconds"],0)
    def test_rotation_tail_not_starved_by_static_call_order(self):
        calls=[]
        for _ in range(3):
            ticks=[0.]
            b=P3.OptionalWorkBudget(("a","b","c"),clock=lambda:ticks[0],seconds=5,per_cycle=2)
            for n in ("a","b","c"):
                b.run(n,lambda n=n:(calls.append(n),ticks.__setitem__(0,10)))
        self.assertEqual(calls,["a","b","c"])

    def test_rollback_flag_executes_all_optional_modules(self):
        with mock.patch.dict(os.environ, {"CRM_P3_SOFT_BUDGET_ENABLED": "0"}):
            budget = P3.OptionalWorkBudget(
                ("a", "b", "c"), clock=lambda: 25.0, seconds=5,
                per_cycle=1)
            called = []
            for name in ("a", "b", "c"):
                budget.run(name, lambda n=name: called.append(n))
            self.assertEqual(called, ["a", "b", "c"])
            self.assertEqual(budget.deferred, [])

    def test_invalid_environment_values_do_not_crash_worker(self):
        with mock.patch.dict(os.environ, {
            "CRM_P3_SOFT_BUDGET_SECONDS": "invalid",
            "CRM_P3_OPTIONAL_MODULES_PER_CYCLE": "NaN",
        }):
            budget = P3.OptionalWorkBudget(("a", "b", "c"))
            self.assertEqual(budget.seconds, 15)
            self.assertEqual(budget.per_cycle, 3)

    def test_admin_audit_explains_cooldown_and_deferred_tasks(self):
        summary = AUDIT._summary("daily_acquisition", {
            "action": "discovery_cooldown",
            "cooldown": {"next_discovery_after": "2026-11-21 22:40:00"},
            "p3_budget": {
                "enabled": True, "executed": [{"module": "qg07"}],
                "deferred": [{"module": "qg09", "reason": "fair_rotation"}],
            },
        }, "completed", None)
        self.assertIn("本轮没有发起新搜索", summary)
        self.assertIn("2026-11-21 22:40:00", summary)
        self.assertIn("执行 1 项、延期 1 项", summary)

    def test_orchestrator_rotates_optional_work_but_keeps_commercial_gate(self):
        self.assertEqual(P3._rotation_offset, 0)
        fake_conn = mock.MagicMock()
        original_budget = P3.OptionalWorkBudget
        with (
            mock.patch.object(O, "status", return_value={"background_enabled": True}),
            mock.patch.object(O, "_provider_isolated",
                              side_effect=lambda name, fn: fn()),
            mock.patch.object(O, "_require_ok",
                              side_effect=lambda name, result, message: result),
            mock.patch.object(O.DAILY_ACQ, "run_once",
                              return_value={"ok": True, "action": "discovery_cooldown"}),
            mock.patch.object(O, "get_conn", return_value=fake_conn),
            mock.patch.object(O.SUPPLY_ALERTS, "reconcile",
                              return_value={"history": {"ok": True}}),
            mock.patch.object(O.IDLE_RECOVERY, "reconcile",
                              return_value={"ok": True}),
            mock.patch.object(O.QG07_AI, "run_once",
                              return_value={"ok": True}) as commercial,
            mock.patch.object(O.QG09, "run_once",
                              side_effect=AssertionError("rotated QG09 must wait")),
            mock.patch.object(O.QG10, "run_once",
                              side_effect=AssertionError("rotated QG10 must wait")),
            mock.patch.object(O.CATEGORY_FIRST_TOUCH, "run_once",
                              return_value={"ok": True}) as first_touch,
            mock.patch.object(O.HELD_GAP, "report",
                              return_value={"status": "ok"}),
            mock.patch.object(O.P3_BUDGET, "OptionalWorkBudget",
                side_effect=lambda modules: original_budget(
                    modules, seconds=5, per_cycle=1)),
        ):
            result = O._step_daily_acquisition(3)
        self.assertTrue(result["ok"])
        self.assertEqual(result["action"], "discovery_cooldown")
        self.assertEqual(len(result["p3_budget"]["executed"]), 1)
        self.assertEqual(len(result["p3_budget"]["deferred"]), 12)
        commercial.assert_called_once_with(limit=4)
        first_touch.assert_called_once_with(limit=2)
        self.assertFalse(result["category_first_touch"].get("deferred", False))
        self.assertGreaterEqual(fake_conn.commit.call_count, 2)


class P3SnapshotReuseTests(unittest.TestCase):
    def setUp(self):
        self.daily_result = {
            "action": "discovery_cooldown",
            "preview": {
                "business_date": "2026-11-21",
                "timezone": "Asia/Shanghai",
                "inventory": {"discovery_backlog": 50, "research_backlog": 0},
            },
            "supply_recovery": {
                "plan": {"mode": "advisory_only", "recommended_lane": "discovery"},
                "overlay": {"selected_lane": "discovery", "base_lane": "discovery"},
            },
        }
        self.conn = mock.MagicMock()
        self.conn.execute.return_value.fetchone.return_value = None
        self.conn.execute.return_value.fetchall.return_value = []

    def test_supply_alerts_avoid_duplicate_preview_and_planning(self):
        with (
            mock.patch.object(ALERTS.SLO, "snapshot",
                              return_value={"state": "DEFICIT"}) as slo,
            mock.patch.object(ALERTS, "evaluate",
                              return_value={"issues": [], "state": "DEFICIT"}) as evaluation,
            mock.patch.object(ALERTS, "_safe_auto_recovery",
                              return_value={"attempted": False}),
            mock.patch.object(ALERTS.SUPPLY_HISTORY, "capture",
                              return_value={"ok": True}),
        ):
            result = ALERTS.reconcile(
                self.conn, runtime={}, daily_result=self.daily_result)
        self.assertEqual(result["history"], {"ok": True})
        slo.assert_called_once()
        self.assertIs(slo.call_args.kwargs["daily_snapshot"],
                      self.daily_result["preview"])
        self.assertIs(
            evaluation.call_args.kwargs["recovery_plan"],
            self.daily_result["supply_recovery"]["plan"])
        self.assertIs(
            evaluation.call_args.kwargs["execution_overlay"],
            self.daily_result["supply_recovery"]["overlay"])

    def test_idle_recovery_reuses_current_preview_without_extra_query(self):
        with (
            mock.patch.object(IDLE.DAS, "preview",
                              side_effect=AssertionError("duplicate preview")),
            mock.patch.object(IDLE, "inspect",
                              return_value={"stalled": False}) as inspect,
            mock.patch.object(IDLE.NS, "resolve_notification"),
        ):
            result = IDLE.reconcile(
                self.conn, daily_result=self.daily_result,
                current=dt.datetime(2026, 11, 21, 22, 0))
        self.assertFalse(result["stalled"])
        self.assertIs(inspect.call_args.kwargs["daily"],
                      self.daily_result["preview"])


if __name__ == "__main__":
    unittest.main()
