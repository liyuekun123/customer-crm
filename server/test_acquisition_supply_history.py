import json
import os
import tempfile
import unittest

import db
import acquisition_supply_history as H
import acquisition_supply_trend as T
import acquisition_supply_policy_gate as G


class AcquisitionSupplyHistoryTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="supply-history-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.old = db.DB_PATH
        db.DB_PATH = self.path
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)

    def tearDown(self):
        self.conn.close()
        db.DB_PATH = self.old
        if os.path.exists(self.path):
            os.unlink(self.path)

    def _supply(self, day, *, discovered=20, researched=10, buyer=3, development=1, state="HEALTHY", inventory_satisfied=False):
        return {
            "business_date": day,
            "state": state,
            "state_reason": "test",
            "primary_deficit": None,
            "policy": {"timezone": "Asia/Shanghai"},
            "targets": {
                "daily_acquisition": {"discovered": 20, "researched": 10},
                "quality_supply": {"buyer_icp": 3, "application_ready": 2, "development_ready": 1},
            },
            "metrics": {
                "daily_acquisition": {"discovered": discovered, "researched": researched},
                "quality_supply": {"buyer_icp": buyer, "development_ready": development},
            },
            "inventory": {"discovery_backlog": 30},
            "deficits": {"daily_acquisition": {}, "quality_supply": {}},
            "forecast": {"metrics": {"discovered": {"satisfied_by_inventory": inventory_satisfied}}, "lagging": [], "projected_miss": []},
            "checkpoint": {"final_checkpoint_reached": False},
        }

    def test_capture_is_idempotent_for_alert_and_recovery_action(self):
        supply = self._supply("2026-10-06", state="AT_RISK")
        plan = {"recovery_stage": "R0", "recommended_lane": "research"}
        alerts = {
            "counts": {"P1": 0, "P2": 1},
            "issues": [{
                "level": "P2", "code": "evidence_bottleneck", "kind": "acquisition_evidence_bottleneck",
                "dedupe_key": "acquisition-supply:evidence-bottleneck:2026-10-06",
                "requires_human": False, "iphone_push": False, "auto_recovery": "slo04_research_active",
            }],
            "auto_recovery": {"actions": [{"action": "covered_by_slo04_research"}]},
        }
        H.capture(self.conn, supply_snapshot=supply, recovery_plan=plan, alerts=alerts, daily_result={"action": "research"})
        H.capture(self.conn, supply_snapshot=supply, recovery_plan=plan, alerts=alerts, daily_result={"action": "research"})
        self.conn.commit()
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM acquisition_supply_daily").fetchone()[0], 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM acquisition_supply_events WHERE event_type='alert_p2'").fetchone()[0], 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM acquisition_supply_events WHERE event_type='recovery_action'").fetchone()[0], 1)
        row = self.conn.execute("SELECT recovery_count,last_action FROM acquisition_supply_daily").fetchone()
        self.assertEqual(row["recovery_count"], 1)
        self.assertEqual(row["last_action"], "research")

    def test_seven_day_summary_uses_only_observed_rows(self):
        plan = {"recovery_stage": "R0", "recommended_lane": "research"}
        for idx in range(3):
            day = f"2026-10-0{idx+4}"
            supply = self._supply(day, discovered=0 if idx == 0 else 20, inventory_satisfied=(idx == 0))
            H.capture(self.conn, supply_snapshot=supply, recovery_plan=plan, alerts={"counts": {}, "issues": [], "auto_recovery": {"actions": []}})
        self.conn.commit()
        out = H.seven_day_summary(self.conn, through_date="2026-10-06")
        self.assertEqual(out["observed_days"], 3)
        self.assertFalse(out["coverage_complete"])
        self.assertEqual(out["discovery_slo"]["met_days"], 3)
        self.assertFalse(out["discovery_slo"]["achieved"])
        self.assertEqual(out["buyer_icp_supply"]["actual"], 9)
        self.assertEqual(out["development_ready"]["actual"], 3)

    def test_seven_day_summary_does_not_hide_missing_calendar_days(self):
        plan = {"recovery_stage": "R0", "recommended_lane": "research"}
        for day in ("2026-09-28", "2026-09-29", "2026-09-30", "2026-10-01", "2026-10-02", "2026-10-04", "2026-10-05", "2026-10-06"):
            H.capture(self.conn, supply_snapshot=self._supply(day), recovery_plan=plan, alerts={"counts": {}, "issues": [], "auto_recovery": {"actions": []}})
        self.conn.commit()
        out = H.seven_day_summary(self.conn, through_date="2026-10-06")
        # Window is Sep-30..Oct-06. Oct-03 is genuinely missing and must stay missing.
        self.assertEqual(out["observed_days"], 6)
        self.assertFalse(out["coverage_complete"])
        self.assertEqual(out["history_start_date"], "2026-09-30")
        self.assertEqual(out["history_end_date"], "2026-10-06")

    def test_cross_midnight_recovery_keeps_human_required_signal(self):
        plan = {"recovery_stage": "R0", "recommended_lane": "research"}
        p1 = {
            "counts": {"P1": 1, "P2": 0},
            "issues": [{
                "level": "P1",
                "code": "stalled",
                "kind": "acquisition_supply_stalled",
                "dedupe_key": "acquisition-supply:stalled:2026-10-05",
                "requires_human": True,
                "iphone_push": True,
                "auto_recovery": "orchestrator_supervisor_then_human",
            }],
            "auto_recovery": {"actions": []},
        }
        H.capture(
            self.conn,
            supply_snapshot=self._supply("2026-10-05", state="DEFICIT"),
            recovery_plan=plan,
            alerts=p1,
        )
        H.capture(
            self.conn,
            supply_snapshot=self._supply("2026-10-06", state="HEALTHY"),
            recovery_plan=plan,
            alerts={"counts": {}, "issues": [], "auto_recovery": {"actions": []}},
        )
        self.conn.commit()
        recovered = self.conn.execute(
            """SELECT payload_json FROM acquisition_supply_events
               WHERE event_type='recovered' ORDER BY created_at DESC,id DESC LIMIT 1"""
        ).fetchone()
        self.assertIsNotNone(recovered)
        payload = json.loads(recovered["payload_json"])
        self.assertFalse(payload["without_human_required"])
        out = H.seven_day_summary(self.conn, through_date="2026-10-06")
        self.assertEqual(out["auto_recovery"]["completed"], 1)
        self.assertEqual(out["auto_recovery"]["automatic"], 0)
        self.assertEqual(out["auto_recovery"]["rate"], 0.0)

    def test_recovery_rate_counts_real_recovery_events_only(self):
        plan = {"recovery_stage": "R0", "recommended_lane": "research"}
        H.capture(self.conn, supply_snapshot=self._supply("2026-10-06", state="DEFICIT"), recovery_plan=plan, alerts={"counts": {}, "issues": [], "auto_recovery": {"actions": []}})
        H.capture(self.conn, supply_snapshot=self._supply("2026-10-06", state="HEALTHY"), recovery_plan=plan, alerts={"counts": {}, "issues": [], "auto_recovery": {"actions": []}})
        self.conn.commit()
        out = H.seven_day_summary(self.conn, through_date="2026-10-06")
        self.assertEqual(out["auto_recovery"]["completed"], 1)
        self.assertEqual(out["auto_recovery"]["automatic"], 1)
        self.assertEqual(out["auto_recovery"]["rate"], 1.0)
        self.assertFalse(out["auto_recovery"]["achieved"])

    def test_history_trend_and_event_log_are_persisted_read_models(self):
        plan = {"recovery_stage": "R0", "recommended_lane": "research"}
        supply = self._supply("2026-10-06", state="DEFICIT")
        alerts = {
            "counts": {"P1": 0, "P2": 1},
            "issues": [{
                "level": "P2",
                "code": "evidence_bottleneck",
                "kind": "acquisition_evidence_bottleneck",
                "dedupe_key": "acquisition-supply:evidence-bottleneck:2026-10-06",
                "requires_human": False,
                "iphone_push": False,
                "auto_recovery": "deferred_until_capacity_window",
            }],
            "auto_recovery": {"actions": []},
        }
        H.capture(
            self.conn,
            supply_snapshot=supply,
            recovery_plan=plan,
            alerts=alerts,
        )
        self.conn.commit()
        before = {
            table: self.conn.execute(
                f"SELECT COUNT(*) FROM {table}"
            ).fetchone()[0]
            for table in ("acquisition_supply_daily", "acquisition_supply_events")
        }
        trend = H.history_trend(
            self.conn, days=7, through_date="2026-10-06"
        )
        events = H.event_log(
            self.conn, business_date="2026-10-06"
        )
        after = {
            table: self.conn.execute(
                f"SELECT COUNT(*) FROM {table}"
            ).fetchone()[0]
            for table in before
        }
        self.assertEqual(before, after)
        self.assertEqual(trend["observed_days"], 1)
        self.assertEqual(trend["days"][0]["timezone"], "Asia/Shanghai")
        self.assertEqual(events["count"], 2)
        self.assertEqual(
            {x["event_type"] for x in events["events"]},
            {"entered_deficit", "alert_p2"},
        )

    def test_slo07_requires_real_history_before_trend_or_policy_review(self):
        plan={"recovery_stage":"R0","recommended_lane":"research"}
        H.capture(self.conn,supply_snapshot=self._supply("2026-10-06",buyer=1,development=2,state="AT_RISK"),recovery_plan=plan,alerts={"counts":{},"issues":[],"auto_recovery":{"actions":[]}})
        self.conn.commit();out=T.analyze(self.conn,through_date="2026-10-06")
        self.assertEqual(out["phase"],"SLO-07");self.assertEqual(out["trend"],"insufficient_history")
        self.assertFalse(out["trend_available"]);self.assertFalse(out["policy_review_available"])
        self.assertFalse(out["policy_review"]["automatic_change"])

    def test_slo07_detects_persistent_quality_deficit_without_auto_change(self):
        plan={"recovery_stage":"R0","recommended_lane":"research"}
        for idx in range(7):
            supply=self._supply(f"2026-10-{idx+1:02d}",buyer=1,development=1,state="AT_RISK");supply["primary_deficit"]="buyer_icp"
            H.capture(self.conn,supply_snapshot=supply,recovery_plan=plan,alerts={"counts":{},"issues":[],"auto_recovery":{"actions":[]}})
        self.conn.commit();out=T.analyze(self.conn,through_date="2026-10-07")
        self.assertTrue(out["policy_review_available"]);self.assertEqual(out["persistent_deficit"]["primary"],"buyer_icp")
        self.assertEqual(out["persistent_deficit"]["days"],7);self.assertEqual(out["policy_review"]["status"],"review_recommended")
        self.assertFalse(out["policy_review"]["automatic_change"]);self.assertFalse(out["safety"]["changes_quality_gates"])
        gate=G.evaluate(self.conn,through_date="2026-10-07",trend_review=out)
        self.assertEqual(gate["gate"],"human_review");self.assertEqual(gate["decision"],"review_recommended")
        self.assertTrue(gate["human_approval_required"]);self.assertFalse(gate["automatic_change"])
        self.assertFalse(gate["safety"]["changes_targets"]);self.assertFalse(gate["safety"]["changes_quality_gates"])

    def test_slo08_locks_policy_until_full_real_window(self):
        plan={"recovery_stage":"R0","recommended_lane":"research"}
        H.capture(self.conn,supply_snapshot=self._supply("2026-10-06",buyer=1,development=2,state="AT_RISK"),recovery_plan=plan,alerts={"counts":{},"issues":[],"auto_recovery":{"actions":[]}})
        self.conn.commit();gate=G.evaluate(self.conn,through_date="2026-10-06")
        self.assertEqual(gate["phase"],"SLO-08");self.assertEqual(gate["gate"],"locked")
        self.assertEqual(gate["decision"],"observe");self.assertEqual(gate["allowed_actions"],[])
        self.assertFalse(gate["automatic_change"]);self.assertFalse(gate["safety"]["starts_discovery"])


if __name__ == "__main__":
    unittest.main()
