import datetime
import json
import os
import tempfile
import unittest

import db
import acquisition_supply_alert_service as A


class AcquisitionSupplyAlertTests(unittest.TestCase):
    def setUp(self):
        fd,self.path=tempfile.mkstemp(prefix="supply-alert-",suffix=".db")
        os.close(fd); os.unlink(self.path)
        self.old=db.DB_PATH
        db.DB_PATH=self.path
        self.conn=db.get_conn(self.path)
        db.init_db(self.conn)

    def tearDown(self):
        self.conn.close()
        db.DB_PATH=self.old
        if os.path.exists(self.path): os.unlink(self.path)

    def _supply(self, *, buyer=1, app=0, buyer_pool=6, checkpoint=.60):
        return {
            "timezone":"Asia/Shanghai",
            "business_date":"2026-10-06",
            "state":"AT_RISK",
            "primary_deficit":"buyer_icp",
            "policy":{"controller_stall_minutes":30},
            "checkpoint":{"current_time":"2026-10-06 14:30:00+0800","reached":{"time":"14:30","ratio":checkpoint}},
            "metrics":{"quality_supply":{"buyer_icp":buyer,"application_ready":app,"development_ready":0,"purchase_verified":0}},
            "targets":{"quality_supply":{"buyer_icp":3,"application_ready":2,"development_ready":1}},
            "inventory":{"discovery_backlog":10,"research_ready":8,"buyer_evidence":buyer_pool,"development_ready":0},
            "buffer_status":{
                "discovery_backlog":{"below_floor":True,"floor":15,"target":25},
                "research_ready":{"below_floor":False,"floor":6,"target":10},
                "buyer_evidence":{"below_floor":False,"floor":3,"target":5},
                "development_ready":{"below_floor":True,"floor":1,"target":3},
            },
        }

    def _plan(self, *, sources=True):
        return {
            "recovery_stage":"R0","recommended_lane":"research","recommended_action":"buyer_icp_research",
            "source_recovery":{
                "eligible_count":1 if sources else 0,
                "web_search_fallback_available":True if sources else False,
                "sources":[],
            },
        }

    def test_evidence_bottleneck_is_p2_and_not_push_when_auto_recoverable(self):
        out=A.evaluate(
            self.conn,
            as_of=datetime.datetime(2026,10,6,14,30),
            supply_snapshot=self._supply(),
            recovery_plan=self._plan(),
            execution_overlay={"selected_lane":"research","reason":"supply_recovery_existing_inventory"},
        )
        issue=next(x for x in out["issues"] if x["code"]=="evidence_bottleneck")
        self.assertEqual(issue["level"],"P2")
        self.assertFalse(issue["requires_human"])
        self.assertFalse(issue["iphone_push"])
        self.assertEqual(issue["auto_recovery"],"slo04_research_active")

    def test_cap_reached_and_zero_commercial_conversion_is_reported(self):
        s=self._supply(buyer_pool=0)
        s["metrics"]["daily_acquisition"]={
            "discovered":20,"researched":30,"qualified":0,"promoted":0,
            "first_touch_drafts":0,
        }
        s["targets"]["daily_acquisition"]={"discovered":20}
        out=A.evaluate(
            self.conn,
            as_of=datetime.datetime(2026,10,6,14,30),
            supply_snapshot=s,
            recovery_plan=self._plan(),
            execution_overlay={
                "selected_lane":None,
                "reason":"research_quality_cap_waiting",
            },
        )
        issue=next(x for x in out["issues"] if x["code"]=="evidence_bottleneck")
        self.assertTrue(issue["details"]["commercial_conversion_stalled"])
        self.assertEqual(issue["auto_recovery"],"deferred_until_capacity_window")
        self.assertFalse(issue["requires_human"])
        self.assertFalse(issue["iphone_push"])

    def test_starvation_is_p1_human_and_push(self):
        s=self._supply(buyer_pool=0)
        s["buffer_status"]["research_ready"]["below_floor"]=True
        s["inventory"]["research_ready"]=1
        out=A.evaluate(
            self.conn,
            as_of=datetime.datetime(2026,10,6,14,30),
            supply_snapshot=s,
            recovery_plan=self._plan(sources=False),
            execution_overlay={"selected_lane":None,"reason":"no_path"},
        )
        issue=next(x for x in out["issues"] if x["code"]=="starvation")
        self.assertEqual(issue["level"],"P1")
        self.assertTrue(issue["requires_human"])
        self.assertTrue(issue["iphone_push"])

    def test_source_degraded_uses_fallback_without_human_push(self):
        plan=self._plan()
        plan["source_recovery"]["sources"]=[{
            "source_id":"SRC-X","source_name":"Source X","status":"degraded",
            "failure_24h":3,"eligible_now":False,
        }]
        out=A.evaluate(
            self.conn,
            as_of=datetime.datetime(2026,10,6,14,30),
            supply_snapshot=self._supply(),
            recovery_plan=plan,
            execution_overlay={"selected_lane":"research","reason":"supply_recovery_existing_inventory"},
        )
        issue=next(x for x in out["issues"] if x["code"]=="source_degraded")
        self.assertFalse(issue["requires_human"])
        self.assertEqual(issue["auto_recovery"],"source_fallback_active")

    def test_quality_starvation_two_productive_days_requires_human(self):
        for day in ("2026-10-04","2026-10-05"):
            self.conn.execute(
                """INSERT INTO acquisition_daily_runs(
                   id,business_date,timezone,status,target_discovered,actual_discovered,
                   policy_json,snapshot_json,started_at,updated_at
                   ) VALUES(?,?,?,'completed',20,20,'{}','{}',?,?)""",
                ("ACQ-"+day,day,"Asia/Shanghai",day+" 08:00:00",day+" 20:00:00"),
            )
        self.conn.commit()
        out=A.evaluate(
            self.conn,
            as_of=datetime.datetime(2026,10,6,14,30),
            supply_snapshot=self._supply(),
            recovery_plan=self._plan(),
            execution_overlay={"selected_lane":"research","reason":"supply_recovery_existing_inventory"},
        )
        issue=next(x for x in out["issues"] if x["code"]=="quality_starvation")
        self.assertEqual(issue["level"],"P2")
        self.assertTrue(issue["requires_human"])
        self.assertTrue(issue["iphone_push"])

    def test_stalled_running_discovery_is_p1_human_push(self):
        self.conn.execute(
            """INSERT INTO discovery_runs(
               id,product_scope,country_scope,created_by,status,started_at,progress_json
               ) VALUES('DRN-STUCK','[]','[]','daily_acquisition','running',
                        '2026-10-06 13:00:00','{}')"""
        )
        self.conn.commit()
        out=A.evaluate(
            self.conn,
            as_of=datetime.datetime(2026,10,6,14,0),
            supply_snapshot=self._supply(),
            recovery_plan=self._plan(),
            execution_overlay={"selected_lane":"research","reason":"supply_recovery_existing_inventory"},
        )
        issue=next(x for x in out["issues"] if x["code"]=="stalled")
        self.assertEqual(issue["level"],"P1")
        self.assertTrue(issue["requires_human"])
        self.assertTrue(issue["iphone_push"])

    def test_auto_recovery_only_wakes_existing_pending_discovery_run(self):
        self.conn.execute(
            """INSERT INTO discovery_runs(
               id,product_scope,country_scope,created_by,status,started_at,progress_json
               ) VALUES('DRN-PENDING','[]','[]','daily_acquisition','pending',
                        '2026-10-06 14:00:00','{}')"""
        )
        self.conn.commit()
        old_status=A.DISCOVERY_WORKER.status
        old_wake=A.DISCOVERY_WORKER.wake
        calls={"wake":0}
        try:
            A.DISCOVERY_WORKER.status=lambda:{"thread_alive":True}
            A.DISCOVERY_WORKER.wake=lambda:calls.__setitem__("wake",calls["wake"]+1)
            out=A._safe_auto_recovery(self.conn,{"issues":[]})
        finally:
            A.DISCOVERY_WORKER.status=old_status
            A.DISCOVERY_WORKER.wake=old_wake
        self.assertEqual(calls["wake"],1)
        self.assertTrue(out["attempted"])
        self.assertFalse(out["new_worker_created"])
        self.assertFalse(out["new_discovery_run_created"])
        self.assertEqual(out["actions"][0]["run_id"],"DRN-PENDING")

    def test_reconcile_is_idempotent_and_resolves_recovered_issue(self):
        old=A.evaluate
        issue=A._issue(
            code="stalled",kind="acquisition_supply_stalled",level="P1",
            title="stalled",body="body",dedupe_key="acquisition-supply:stalled:2026-10-06",
            requires_human=True,auto_recovery="human",
        )
        try:
            A.evaluate=lambda *args,**kwargs:{
                "version":A.VERSION,"phase":"SLO-05","business_date":"2026-10-06","checked_at":"x",
                "issues":[issue],"counts":{"P1":1,"P2":0,"requires_human":1,"iphone_push":1},
                "models":{},"safety":{},
            }
            first=A.reconcile(self.conn,auto_recover=False)
            self.conn.commit()
            second=A.reconcile(self.conn,auto_recover=False)
            self.conn.commit()
            row=self.conn.execute("SELECT occurrence_count,is_resolved FROM crm_notifications WHERE dedupe_key=?",(issue["dedupe_key"],)).fetchone()
            self.assertEqual(row["occurrence_count"],1)
            self.assertEqual(row["is_resolved"],0)
            self.assertEqual(first["notifications"]["created_or_reopened"],1)
            self.assertEqual(second["notifications"]["created_or_reopened"],0)
            A.evaluate=lambda *args,**kwargs:{
                "version":A.VERSION,"phase":"SLO-05","business_date":"2026-10-06","checked_at":"x",
                "issues":[],"counts":{"P1":0,"P2":0,"requires_human":0,"iphone_push":0},
                "models":{},"safety":{},
            }
            third=A.reconcile(self.conn,auto_recover=False)
            self.conn.commit()
            row=self.conn.execute("SELECT is_resolved FROM crm_notifications WHERE dedupe_key=?",(issue["dedupe_key"],)).fetchone()
            self.assertEqual(row["is_resolved"],1)
            self.assertEqual(third["notifications"]["resolved"],1)
        finally:
            A.evaluate=old


if __name__=="__main__":
    unittest.main()
