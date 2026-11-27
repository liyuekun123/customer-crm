import os
import tempfile
import unittest

import db
import router_acquisition_supply as R


class AcquisitionSupplyRouterTests(unittest.TestCase):
    def setUp(self):
        fd,self.path=tempfile.mkstemp(prefix="supply-router-",suffix=".db")
        os.close(fd); os.unlink(self.path)
        self.old=db.DB_PATH
        db.DB_PATH=self.path
        conn=db.get_conn(self.path); db.init_db(conn); conn.close()

    def tearDown(self):
        db.DB_PATH=self.old
        if os.path.exists(self.path): os.unlink(self.path)

    def test_health_v3_read_only(self):
        from unittest.mock import patch
        with patch.object(R.ORC,"status",return_value={"background_enabled":True,"background_running":True}):
            out=R.acquisition_health_v3()
        self.assertEqual(out["version"],"acquisition-health-v3")
        self.assertTrue(out["read_only"])
        self.assertTrue(out["no_outbound"])
        self.assertFalse(out["push"]["device_display_confirmed"])
        conn=db.get_conn(self.path)
        try:self.assertEqual(conn.execute("SELECT COUNT(*) FROM crm_notifications").fetchone()[0],0)
        finally:conn.close()

    def test_read_only_api_contract(self):
        conn=db.get_conn(self.path)
        before={t:conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in ("prospect_candidates","customers","tasks","email_outbox","whatsapp_outbox","discovery_runs")}
        conn.close()
        old=R.ORC.status
        try:
            R.ORC.status=lambda:{
                "schema_ready":True,
                "background_enabled":True,
                "background_running":True,
                "last_run":{"status":"completed"},
                "legacy_workers":{"conflict_free":True},
                "safety":{"auto_approve":False,"auto_schedule":False,"auto_send":False,"linkedin_auto_message":False},
            }
            out=R.acquisition_supply_slo()
        finally:
            R.ORC.status=old
        self.assertEqual(out["version"],"acquisition-supply-slo-v1")
        self.assertEqual(out["phase"],"SLO-01")
        self.assertTrue(out["read_only"])
        self.assertFalse(out["safety"]["creates_outbox"])
        self.assertIn(out["state"],{"HEALTHY","AT_RISK","DEFICIT","DEGRADED","PAUSED"})
        self.assertEqual(out["controller_phase"],"SLO-09")
        self.assertEqual(out["recovery_plan"]["version"],"acquisition-supply-recovery-planner-v1")
        self.assertEqual(out["recovery_plan"]["mode"],"advisory_only")
        self.assertTrue(out["recovery_plan"]["one_lane_per_cycle"])
        self.assertFalse(out["recovery_plan"]["safety"]["executes_lane"])
        self.assertFalse(out["recovery_plan"]["safety"]["changes_quality_gates"])
        self.assertTrue(out["recovery_execution"]["enabled"])
        self.assertEqual(out["recovery_execution"]["executor"],"existing_daily_acquisition_controller")
        self.assertFalse(out["recovery_execution"]["new_worker_created"])
        self.assertTrue(out["recovery_execution"]["existing_caps_preserved"])
        self.assertFalse(out["recovery_execution"]["auto_send"])
        self.assertTrue(out["diagnostics"]["recovery_planner_enabled"])
        self.assertTrue(out["diagnostics"]["recovery_execution_enabled"])
        self.assertEqual(out["diagnostics"]["recovery_execution_phase"],"SLO-04")
        self.assertTrue(out["diagnostics"]["alerts_enabled"])
        self.assertEqual(out["diagnostics"]["alerts_phase"],"SLO-05")
        self.assertEqual(out["alerts"]["version"],"acquisition-supply-alerts-v1")
        self.assertIn("counts",out["alerts"])
        self.assertEqual(out["history"]["phase"],"SLO-06")
        self.assertEqual(out["history"]["observed_days"],0)
        self.assertTrue(out["diagnostics"]["state_history_available"])
        self.assertEqual(out["trend_review"]["phase"],"SLO-07")
        self.assertEqual(out["trend_review"]["trend"],"insufficient_history")
        self.assertFalse(out["trend_review"]["policy_review"]["automatic_change"])
        self.assertTrue(out["diagnostics"]["trend_review_available"])
        self.assertEqual(out["policy_gate"]["phase"],"SLO-08")
        self.assertEqual(out["policy_gate"]["gate"],"locked")
        self.assertTrue(out["policy_gate"]["human_approval_required"])
        self.assertFalse(out["policy_gate"]["automatic_change"])
        self.assertFalse(out["policy_gate"]["safety"]["creates_task"])
        self.assertEqual(out["diagnostics"]["policy_gate_mode"],"human_decision_only")
        self.assertEqual(out["controller_phase"],"SLO-09")
        self.assertEqual(out["quality_transition"]["phase"],"SLO-09")
        self.assertEqual(out["quality_transition"]["mode"],"baseline_or_legacy")
        trend=R.acquisition_supply_trend(through_date="2026-10-06")
        self.assertEqual(trend["phase"],"SLO-07")
        gate=R.acquisition_supply_policy_gate(through_date="2026-10-06")
        self.assertEqual(gate["phase"],"SLO-08")
        self.assertEqual(gate["gate"],"locked")
        history=R.acquisition_supply_history(days=7,through_date="2026-10-06")
        events=R.acquisition_supply_events(date="2026-10-06",days=7,limit=100)
        self.assertEqual(history["phase"],"SLO-06")
        self.assertEqual(history["observed_days"],0)
        self.assertEqual(events["phase"],"SLO-06")
        self.assertEqual(events["count"],0)
        conn=db.get_conn(self.path)
        after={t:conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in before}
        conn.close()
        self.assertEqual(before,after)


    def test_today_ui_contract(self):
        from pathlib import Path
        root=Path(__file__).parent.parent
        web=(root/"web"/"app.js").read_text()
        css=(root/"web"/"styles.css").read_text()
        index=(root/"web"/"index.html").read_text()
        self.assertIn('/api/acquisition/supply-slo',web)
        self.assertIn('function supplySloCardHtml',web)
        self.assertIn('自动获客供给 SLO',web)
        self.assertIn('7-Day SLO',web)
        self.assertIn('下一个 Recovery Lane',web)
        self.assertIn('SLO-09',web)
        self.assertIn('Supply Trend',web)
        self.assertIn('Persistent Deficit',web)
        self.assertIn('Policy Decision Gate',web)
        self.assertIn('Enabled · Guarded / Waiting',web)
        self.assertIn('research_quality_cap_blocks_discovery',web)
        self.assertIn('research_quality_cap_waiting',web)
        self.assertIn('quality_conversion_stalled',web)
        self.assertIn('Supply Alerts',web)
        self.assertIn('iPhone',web)
        self.assertIn('样本积累中',web)
        self.assertIn('Supply Incidents',web)
        self.assertIn('function sourceRoiMaturationHtml',web)
        self.assertIn('Source Portfolio / ROI Maturation',web)
        self.assertIn('Mature ROI',web)
        self.assertIn('P4 · 暂不参与 Runtime 推荐',web)
        self.assertIn('等待第 2 个真实观测日',web)
        self.assertIn('source-roi-section',css)
        self.assertIn('source-roi-funnel',css)
        self.assertIn('source-roi-gates',css)
        self.assertIn('当前不会执行，等待安全边界解除或下一周期重算',web)
        self.assertIn('today-supply-card',css)
        self.assertIn('today-supply-buffer-grid',css)
        self.assertIn('today-supply-history-grid',css)
        self.assertRegex(index,r'/styles\.css\?v=\d+')
        self.assertRegex(index,r'/app\.js\?v=\d+')

if __name__=="__main__":
    unittest.main()
