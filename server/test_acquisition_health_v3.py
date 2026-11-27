import datetime as dt
import json
import sqlite3
import unittest
from unittest.mock import patch
import db
import acquisition_health_v3 as H
import acquisition_idle_recovery as I
import web_push_service as PUSH
import notification_service as NS
import acquisition_supply_alert_service as S

class HealthTests(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(":memory:");self.conn.row_factory=sqlite3.Row
        db.init_db(self.conn);self.addCleanup(self.conn.close)
        self.now=dt.datetime(2026,11,24,18)
        self.runtime={"background_enabled":True,"background_running":True}
        self.daily={"business_date":"2026-11-24","policy":{"enabled":True},"execution_enabled":True,
            "decision":{"next_lane":"research","stop_reason":None},"inventory":{"research_backlog":0,"promotable_backlog":0,"first_touch_backlog":0},
            "metrics":{"qualified":0,"promoted":0,"first_touch_drafts":0},"deficits":{"qualified":3,"promoted":3,"first_touch_drafts":3},
            "research_budget_continuity":{"remaining_slots":5},"acquisition_capacity":{"email_first_touch_allowed":True}}
        self.conn.execute("INSERT INTO acquisition_daily_runs(id,business_date,started_at,updated_at) VALUES('DAY','2026-11-24','2026-11-24 08:00:00','2026-11-24 08:00:00')")
    def inspect(self):return H.inspect(self.conn,daily=self.daily,runtime=self.runtime,current=self.now)
    def reconcile(self):return H.reconcile(self.conn,daily=self.daily,runtime=self.runtime,current=self.now)
    def roots(self):return {x["root"] for x in self.inspect()["issues"]}
    def research(self,i,*,fp="same",state="contacts",status="researched",skip=False):
        result={"item":{"source_ref":"PRO-SYN","state":state,"inventory_fingerprint":fp},"status":status,"inventory_skipped":skip}
        self.conn.execute("INSERT INTO agent_work_runs(id,actor,status,started_at,result_json) VALUES(?, 'daily_acquisition','completed','2026-11-24 16:30:00',?)",(str(i),json.dumps({"results":[result]})))
    def test_healthy_read_only_and_expected_cap(self):
        before=self.conn.total_changes;self.conn.execute("PRAGMA query_only=ON")
        self.assertEqual(self.inspect()["status"],"healthy")
        self.daily["research_budget_continuity"]["remaining_slots"]=0
        self.daily["decision"]["stop_reason"]="research_quality_cap_reached"
        self.daily["inventory"]["research_backlog"]=50
        self.assertEqual(self.inspect()["status"],"waiting")
        self.assertNotIn("unused_research_capacity",self.roots())
        self.assertEqual(self.conn.total_changes,before)
    def test_duplicate_fingerprint_and_waits(self):
        self.research(1);self.research(2);self.research(3,fp="new");self.research(4,status="waiting");self.research(5,skip=True)
        self.assertNotIn("unchanged_research_loop",self.roots())
        self.research(6);self.assertIn("unchanged_research_loop",self.roots())
        with patch.object(NS,"now_str",return_value="2026-11-24 18:00:00"):
            self.assertEqual(self.reconcile()["notifications"]["opened"],1)
            self.assertEqual(self.reconcile()["notifications"]["opened"],0)
        self.assertEqual(self.conn.execute("SELECT occurrence_count FROM crm_notifications").fetchone()[0],1)
        self.conn.execute("DELETE FROM agent_work_runs")
        with patch.object(NS,"now_str",return_value="2026-11-24 18:10:00"):
            self.assertEqual(self.reconcile()["notifications"]["resolved"],1)
        self.research(7);self.research(8);self.research(9)
        self.now+=dt.timedelta(minutes=30)
        self.assertEqual(self.reconcile()["notifications"]["cooldown_suppressed"],1)
        self.now+=dt.timedelta(hours=2)
        self.assertEqual(self.reconcile()["notifications"]["opened"],1)
    def test_idle_backlogs_and_zero_yield(self):
        self.daily["inventory"].update(research_backlog=5,promotable_backlog=3,first_touch_backlog=3)
        self.daily["research_yield_health"]={"alert":True,"attempted":4,"productive":0}
        for day in ("21","22","23"):
            self.conn.execute("INSERT INTO acquisition_daily_runs(id,business_date,target_qualified,started_at,updated_at) VALUES(?,?,3,?,?)",(day,"2026-11-"+day,"2026-11-"+day+" 08:00:00","2026-11-"+day+" 18:00:00"))
        self.assertEqual(self.roots(),{"unused_research_capacity","promotion_backlog","first_touch_backlog","research_without_evidence","consecutive_zero_conversion"})
        self.daily["acquisition_capacity"]["email_first_touch_allowed"]=False
        self.assertNotIn("first_touch_backlog",self.roots())
        self.daily["decision"]["stop_reason"]="research_quality_cap_reached"
        self.assertNotIn("unused_research_capacity",self.roots())
        self.assertNotIn("promotion_backlog",self.roots())
    def test_no_recovery_on_stale_or_paused_snapshot(self):
        self.daily["research_yield_health"]={"alert":True}
        self.reconcile()
        self.daily["business_date"]="2026-11-23"
        self.assertEqual(self.reconcile()["notifications"]["skipped"],"stale_snapshot")
        self.daily["business_date"]="2026-11-24";self.daily["research_yield_health"]={"alert":False}
        self.runtime["background_running"]=False
        self.assertEqual(self.reconcile()["notifications"]["resolved"],0)
    def test_push_activation_transport_evidence_and_resolved_retry(self):
        self.research(1);self.research(2);self.research(3)
        self.conn.execute("""INSERT INTO web_push_subscriptions(id,endpoint,p256dh,auth,enabled,created_at,updated_at)
        VALUES('SUB','https://push.example.test/sub','p','a',1,'2000-01-01','2000-01-01')""")
        self.reconcile()
        with patch.object(PUSH.PUSH_SCOPE,"push_scoped_mode",return_value=False):
            self.assertEqual(PUSH.reconcile_sources(self.conn,queue=True)["queued"],1)
            self.assertEqual(PUSH.reconcile_sources(self.conn,queue=True)["queued"],0)
            with patch.object(PUSH,"ENABLED",True),patch.object(PUSH,"_keychain_private_key",return_value="synthetic"),patch.object(PUSH,"_send_one",return_value=(True,201,None)):
                self.assertEqual(PUSH.send_pending(self.conn)["sent"],1)
            e=H.push_evidence(self.conn);self.assertEqual(e["delivery_status_counts"],{"sent":1})
            self.assertFalse(e["device_display_confirmed"])
            self.conn.execute("UPDATE web_push_deliveries SET status='retry'")
            self.conn.execute("DELETE FROM agent_work_runs")
            self.reconcile();PUSH.reconcile_sources(self.conn,queue=False)
            with patch.object(PUSH,"ENABLED",True),patch.object(PUSH,"_keychain_private_key",return_value="synthetic"),patch.object(PUSH,"_send_one",side_effect=AssertionError("resolved alert must not send")):
                self.assertEqual(PUSH.send_pending(self.conn)["sent"],0)
            self.assertEqual(H.push_evidence(self.conn)["delivery_status_counts"],{"dead":1})
    def test_idle_current_cycle_never_restarts_controller(self):
        daily={**self.daily,"deficits":{"discovered":5},"decision":{"next_lane":"discovery","stop_reason":None}}
        for i in range(2):
            self.conn.execute("""INSERT INTO worker_orchestrator_runs(id,mode,status,requested_by,started_at,created_at,updated_at)
            VALUES(?,'execute','completed','test','2026-11-24 10:00:00','2026-11-24 10:00:00','2026-11-24 10:00:00')""",(str(i),))
        with patch.object(I.DAS,"preview",return_value=daily):
            out=I.reconcile(self.conn,current=self.now,daily_result={"action":"discovery_cooldown"},runtime=self.runtime,
                retry_fn=lambda:self.fail("must not start another lane"))
        self.assertTrue(out["stalled"])
        self.assertEqual(out["action"],"current_cycle_active")
        self.assertIsNone(out["recovery_result"])
        self.assertIn("v3_health",out)


    def test_idle_metadata_update_is_not_progress(self):
        self.conn.execute("""INSERT INTO prospect_candidates(id,company_name,discovery_status,created_at,updated_at)
          VALUES('OLD','Old synthetic','qualified','2026-11-01 08:00:00','2026-11-24 17:00:00')""")
        daily={**self.daily,"deficits":{"qualified":3},"decision":{"next_lane":"research","stop_reason":None}}
        self.assertEqual(I.inspect(self.conn,current=self.now,daily=daily)["commercial_progress"]["qualified_candidates"],0)
        self.conn.execute("""INSERT INTO change_log(entity,entity_id,field,old_value,new_value,actor,changed_at)
          VALUES('prospect_candidates','OLD','discovery_status','discovered','qualified','daily_acquisition','2026-11-24 17:15:00')""")
        self.assertEqual(I.inspect(self.conn,current=self.now,daily=daily)["commercial_progress"]["qualified_candidates"],1)

    def test_scheduler_starvation_detected_even_when_research_cap_full(self):
        self.daily["research_budget_continuity"]["remaining_slots"]=0
        self.daily["decision"]["stop_reason"]="research_quality_cap_reached"
        self.daily["inventory"].update(promotion_guard_ready=5,promotable_backlog=0)
        for i in range(3):
            at=f"2026-11-24 17:0{i}:00"
            self.conn.execute("INSERT INTO worker_orchestrator_runs(id,mode,status,requested_by,started_at,created_at,updated_at) VALUES(?,'execute','completed','orchestrator_background',?,?,?)",(f"O{i}",at,at,at))
            result={"p3_budget":{"enabled":True,"selected":["qg07"],"executed":[],"deferred":[{"reason":"soft_time_budget"}]}}
            self.conn.execute("INSERT INTO worker_orchestrator_steps(id,run_id,step_index,step_name,status,started_at,result_json,created_at,updated_at) VALUES(?,?,1,'daily_acquisition','completed',?,?,?,?)",(f"S{i}",f"O{i}",at,json.dumps(result),at,at))
        self.assertTrue({"optional_module_starvation","promotion_selector_gap"}<=self.roots())
        self.daily["inventory"]["promotable_backlog"]=5
        self.conn.execute("UPDATE worker_orchestrator_steps SET result_json=?",(json.dumps({"p3_budget":{"enabled":True,"selected":["qg07"],"executed":[{"module":"qg07"}]}}),))
        self.assertFalse({"optional_module_starvation","promotion_selector_gap"}&self.roots())
