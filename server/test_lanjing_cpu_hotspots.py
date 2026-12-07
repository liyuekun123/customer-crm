"""Regression tests for Lanjing CRM background CPU hotspot & idle-in-transaction fixes."""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ["CRM_TEST_MODE"] = "1"
os.environ["CRM_ACTIVE_COMPANY"] = "LANJING"

SERVER_DIR = Path(__file__).resolve().parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))


class TestLanjingCpuHotspotFixes(unittest.TestCase):
    def test_web_push_throttles_supply_reconcile_in_background_and_defers_roi(self):
        import web_push_service as WP

        fake_conn = mock.MagicMock()
        reconcile_calls: list[dict] = []
        sources_calls = 0
        send_calls = 0

        def fake_supply_reconcile(conn, **kwargs):
            reconcile_calls.append(kwargs)
            return {"ok": True, "history": {"phase": "SLO-06", "ok": True}}

        def fake_sources(conn, **kwargs):
            nonlocal sources_calls
            sources_calls += 1
            return {"active": 0}

        def fake_send(conn):
            nonlocal send_calls
            send_calls += 1
            return {"sent": 0}

        orig_last = WP._last_supply_reconcile_monotonic
        try:
            WP._last_supply_reconcile_monotonic = 0.0
            with (
                mock.patch.object(WP, "get_conn", return_value=fake_conn),
                mock.patch.object(WP.SUPPLY_ALERTS, "reconcile", side_effect=fake_supply_reconcile),
                mock.patch.object(WP, "reconcile_sources", side_effect=fake_sources),
                mock.patch.object(WP, "send_pending", side_effect=fake_send),
                mock.patch.object(WP.time, "monotonic", side_effect=[1000.0, 1015.0, 1305.0]),
            ):
                r1 = WP.run_once(force_supply_reconcile=False)
                self.assertEqual(len(reconcile_calls), 1)
                self.assertTrue(reconcile_calls[0].get("defer_source_roi"))
                self.assertTrue(reconcile_calls[0].get("auto_recover"))
                self.assertEqual(r1["supply_alerts"].get("ok"), True)

                r2 = WP.run_once(force_supply_reconcile=False)
                self.assertEqual(len(reconcile_calls), 1)
                self.assertEqual(r2["supply_alerts"].get("skipped"), "throttled_interval")
                self.assertEqual(sources_calls, 2)
                self.assertEqual(send_calls, 2)

                WP.run_once(force_supply_reconcile=False)
                self.assertEqual(len(reconcile_calls), 2)

                WP.run_once()
                self.assertEqual(len(reconcile_calls), 3)
        finally:
            WP._last_supply_reconcile_monotonic = orig_last

    def test_watchdog_interval_and_no_db_conn_held_during_queue_snapshot(self):
        import agent_work_watchdog as WD

        self.assertGreaterEqual(WD.WATCH_INTERVAL_SECONDS, 180)
        events: list[str] = []

        class FakeConn:
            def execute(self, *args, **kwargs):
                m = mock.MagicMock()
                m.fetchone.return_value = (0,)
                m.fetchall.return_value = []
                return m

            def commit(self):
                events.append("commit")

            def close(self):
                events.append("close")

        def fake_get_conn():
            events.append("get_conn")
            return FakeConn()

        def fake_queue_snapshot(limit=500):
            events.append("queue_snapshot")
            return {"counts": {"auto": 0, "approval": 0}, "approval_budget": {}}

        with (
            mock.patch.object(WD.RUNTIME_CONTROL, "automation_enabled", return_value=True),
            mock.patch.object(WD, "effective_worker_status", return_value={"enabled": True, "running": True}),
            mock.patch.object(WD.AWS, "queue_snapshot", side_effect=fake_queue_snapshot),
            mock.patch.object(WD, "get_conn", side_effect=fake_get_conn),
            mock.patch.object(WD, "_recent_runs", return_value=[]),
            mock.patch.object(WD, "_resolve"),
        ):
            out = WD.check_once()
            self.assertTrue(out.get("ok"))

        self.assertLess(events.index("queue_snapshot"), events.index("get_conn"))

    def test_prospect_items_uses_compact_list_and_single_qg03_per_candidate(self):
        import agent_work_service as AWS

        list_kwargs: list[dict] = []
        qg03_calls: list[str] = []

        fake_conn = mock.MagicMock()
        fake_conn.execute.return_value.fetchall.return_value = []
        fake_conn.execute.return_value.fetchone.return_value = None
        fake_conn.execute.return_value.__iter__.return_value = iter([])

        sample_prospect = {
            "id": "PRO-9001",
            "company_name": "Polymer Compounding GmbH",
            "domain": "polycompound.de",
            "website": "https://polycompound.de",
            "discovery_status": "discovered",
            "buyer_fit": "target_buyer",
            "country_validation_status": "confirmed",
            "contact_research_attempts": 0,
            "contact_summary": {"accepted_relevant": 0, "accepted_gateway": 0},
            "v2_score": {"total_score": 60, "product_score": 20, "industry_score": 20},
        }

        def fake_list_prospects(**kwargs):
            list_kwargs.append(kwargs)
            return {"items": [dict(sample_prospect)]}

        def fake_qg03_candidate(conn, p, **_kw):
            qg03_calls.append(p["id"])
            return {
                "official_contacts": 0,
                "explicit_grade_codes": [],
                "next_action": "find_official_contact",
                "official_pages": 3,
                "identity_verified": True,
                "buyer_contact_handoff": {},
            }

        with (
            mock.patch.object(AWS, "get_conn", return_value=fake_conn),
            mock.patch.object(AWS.INV, "_rows", return_value=[sample_prospect]),
            mock.patch.object(AWS.INV, "canonical", return_value=([sample_prospect], set())),
            mock.patch.object(AWS.RD, "list_prospects", side_effect=fake_list_prospects),
            mock.patch.object(AWS.QG03, "candidate", side_effect=fake_qg03_candidate),
            mock.patch.object(AWS.INV, "material", return_value={"fingerprint": "fp1", "new_material": False}),
            mock.patch.object(AWS.QG08, "plan", return_value=None),
            mock.patch.object(AWS.INV, "previous_attempts", return_value={}),
            mock.patch.object(AWS.INV, "unchanged_exhausted", return_value=False),
        ):
            items = AWS._prospect_items()

        self.assertEqual(len(items), 1)
        self.assertEqual(list_kwargs[0].get("compact"), 1)
        self.assertEqual(qg03_calls, ["PRO-9001"])

    def test_previous_attempts_cache_hits_and_invalidates_on_new_run(self):
        import prospect_inventory_v3 as INV

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "test.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                """CREATE TABLE agent_work_runs (
                    id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    finished_at TEXT,
                    result_json TEXT
                )"""
            )
            conn.execute(
                "INSERT INTO agent_work_runs VALUES (?, ?, ?, ?)",
                (
                    "AWR-0001",
                    "completed",
                    "2026-12-07 01:00:00",
                    '{"results":[{"item":{"source_ref":"PRO-1","state":"contacts","inventory_fingerprint":"fpA"}}]}',
                ),
            )
            conn.commit()
            try:
                INV._PREV_ATTEMPTS_CACHE.clear()
                c1 = INV.previous_attempts(conn)
                self.assertEqual(c1[("PRO-1", "contacts", "fpA")], 1)
                c1[("PRO-1", "contacts", "fpA")] = 99
                c2 = INV.previous_attempts(conn)
                self.assertEqual(c2[("PRO-1", "contacts", "fpA")], 1)
                conn.execute(
                    "INSERT INTO agent_work_runs VALUES (?, ?, ?, ?)",
                    (
                        "AWR-0002",
                        "completed",
                        "2026-12-07 01:05:00",
                        '{"results":[{"item":{"source_ref":"PRO-1","state":"contacts","inventory_fingerprint":"fpA"}}]}',
                    ),
                )
                conn.commit()
                c3 = INV.previous_attempts(conn)
                self.assertEqual(c3[("PRO-1", "contacts", "fpA")], 2)
            finally:
                conn.close()

    def test_supply_alerts_reuses_snapshot_on_zero_work_daily_result(self):
        import acquisition_supply_alert_service as SA

        fake_conn = mock.MagicMock()
        fake_conn.execute.return_value.fetchall.return_value = []
        fake_conn.execute.return_value.fetchone.return_value = None

        daily_result = {
            "action": "research",
            "selected": 0,
            "created": 0,
            "promoted": 0,
            "application_enrichment": {"selected": 0},
            "trade_enrichment": {"selected": 0},
            "preview": {"business_date": "2026-12-07", "inventory": {"research_backlog": 0}},
            "supply_recovery": {
                "plan": {"recommended_lane": "idle"},
                "overlay": {"selected_lane": "idle"},
            },
        }
        eval_kwargs: list[dict] = []

        def fake_evaluate(conn, **kwargs):
            eval_kwargs.append(kwargs)
            return {"business_date": "2026-12-07", "issues": [], "state": "HEALTHY"}

        with (
            mock.patch.object(SA.SLO, "snapshot", return_value={"state": "HEALTHY"}),
            mock.patch.object(SA, "evaluate", side_effect=fake_evaluate),
            mock.patch.object(SA, "_safe_auto_recovery", return_value={"attempted": False, "actions": []}),
            mock.patch.object(SA.SUPPLY_HISTORY, "capture", return_value={"ok": True}),
            mock.patch.object(SA.QUALITY_TRANSITION, "capture", return_value={"ok": True}),
        ):
            SA.reconcile(fake_conn, auto_recover=False, daily_result=daily_result, defer_source_roi=True)

        self.assertEqual(len(eval_kwargs), 1)
        self.assertIsNotNone(eval_kwargs[0].get("supply_snapshot"))
        self.assertIsNotNone(eval_kwargs[0].get("recovery_plan"))
        self.assertIsNotNone(eval_kwargs[0].get("execution_overlay"))


if __name__ == "__main__":
    unittest.main()
