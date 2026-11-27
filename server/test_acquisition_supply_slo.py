import datetime
import json
import os
import tempfile
import unittest

import db
import acquisition_supply_slo as SLO
import acquisition_quality_transition as AQT


class AcquisitionSupplySLOTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="supply-slo-", suffix=".db")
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

    def _candidate(
        self, cid, *, updated="2026-10-06 09:00:00", buyer_fit="target_buyer",
        country_status="likely", website="https://example.com", email="info@example.com"
    ):
        self.conn.execute(
            """INSERT INTO prospect_candidates(
               id,company_name,normalized_name,country,target_country,
               country_validation_status,website,domain,company_type,buyer_fit,
               description,email,discovery_status,total_score,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                cid,cid,cid.lower(),"Vietnam","Vietnam",country_status,website,
                "example.com","compounder",buyer_fit,"PVC compound",email,
                "discovered",25,"2026-10-06 08:30:00",updated,
            ),
        )

    def _app(self, cid, strength="strong", created="2026-10-06 09:10:00"):
        self.conn.execute(
            """INSERT INTO prospect_evidence(
               id,candidate_id,evidence_type,source_url,source_title,raw_text,
               confidence,metadata_json,provenance,observed_at,created_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "APP-"+cid,cid,"application_signal","https://example.com/products",
                "HQ-03 Application Evidence","PVC cable",.9,
                json.dumps({"strength":strength,"resins":["PVC"],"applications":["wire and cable"]}),
                "hq03:application:v1",created,created,
            ),
        )

    def test_policy_defaults_and_persisted_override_are_read_only(self):
        before=self.conn.total_changes
        policy=SLO.get_policy(self.conn)
        self.assertEqual(policy["daily_buyer_icp_target"],3)
        self.assertEqual(policy["discovery_buffer_target"],25)
        self.assertEqual(policy["checkpoints"][-1],{"time":"20:00","ratio":1.0})
        self.assertEqual(self.conn.total_changes,before)
        self.conn.execute(
            "INSERT INTO discovery_settings(setting_key,value_json,updated_at) VALUES(?,?,?)",
            (SLO.SETTING_KEY,json.dumps({"daily_buyer_icp_target":4,"research_buffer_floor":7}),"2026-10-06 09:00:00"),
        )
        self.conn.commit()
        policy=SLO.get_policy(self.conn)
        self.assertEqual(policy["daily_buyer_icp_target"],4)
        self.assertEqual(policy["research_buffer_floor"],7)
        self.assertGreaterEqual(policy["research_buffer_target"],7)

    def test_quality_metrics_and_development_ready(self):
        self._candidate("PRO-A")
        self._app("PRO-A")
        self.conn.execute(
            """INSERT INTO prospect_contacts(
               id,candidate_id,name,role_type,email,confidence,verification_status,
               created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?)""",
            ("PC-A","PRO-A","Buyer","procurement","buyer@example.com",.9,"accepted",
             "2026-10-06 09:15:00","2026-10-06 09:15:00"),
        )
        self.conn.commit()
        metrics=SLO.quality_metrics(self.conn,day="2026-10-06")
        self.assertEqual(metrics["buyer_icp"],1)
        self.assertEqual(metrics["application_ready"],1)
        self.assertEqual(metrics["development_ready"],1)
        self.assertEqual(metrics["purchase_verified"],0)
        inv=SLO.inventory(self.conn,daily_inventory={"promotable_backlog":2})
        self.assertEqual(inv["discovery_backlog"],1)
        self.assertEqual(inv["development_ready"],1)
        self.assertEqual(inv["promotable_backlog"],2)

    def test_slo09_baseline_does_not_fake_today_and_later_transition_counts(self):
        self._candidate("PRO-OLD",buyer_fit="target_buyer")
        self.conn.commit()
        first=AQT.capture(self.conn,"2026-10-06 10:00:00",baseline_existing=True)
        self.assertEqual(first["baseline"],1);self.assertEqual(first["inserted"],0)
        self.assertEqual(AQT.daily_counts(self.conn,"2026-10-06 00:00:00","2026-10-07 00:00:00")["buyer_icp"],0)
        self._candidate("PRO-NEW",buyer_fit="target_buyer")
        self.conn.commit()
        second=AQT.capture(self.conn,"2026-10-06 11:00:00")
        self.assertEqual(second["inserted"],1)
        third=AQT.capture(self.conn,"2026-10-06 11:05:00")
        self.assertEqual(third["inserted"],0)
        metrics=SLO.quality_metrics(self.conn,day="2026-10-06")
        self.assertEqual(metrics["buyer_icp"],1)
        rows=self.conn.execute("SELECT candidate_id,event_kind FROM prospect_quality_transitions WHERE stage='buyer_icp' ORDER BY candidate_id").fetchall()
        self.assertEqual([(r["candidate_id"],r["event_kind"]) for r in rows],[("PRO-NEW","entered"),("PRO-OLD","baseline")])

    def test_snapshot_forecast_marks_at_risk_without_mutation(self):
        self._candidate("PRO-A")
        self.conn.commit()
        daily={
            "business_date":"2026-10-06",
            "policy":{
                "daily_discovered_target":20,"daily_researched_target":10,
                "daily_qualified_target":5,"daily_promoted_target":3,
                "daily_first_touch_draft_target":3,
            },
            "metrics":{
                "discovered":2,"researched":1,"qualified":0,"promoted":0,
                "first_touch_drafts":0,"email_drafts_created":0,
                "whatsapp_drafts_created":0,"replies_received":0,
                "opportunities_created":0,
            },
            "deficits":{
                "discovered":18,"researched":9,"qualified":5,"promoted":3,
                "first_touch_drafts":3,
            },
            "inventory":{"promotable_backlog":0},
            "system_health":{"healthy":True,"reasons":[]},
        }
        before=self.conn.total_changes
        snap=SLO.snapshot(
            self.conn,
            as_of=datetime.datetime(2026,10,6,14,30,0),
            daily_snapshot=daily,
        )
        self.assertIn(snap["state"],{"AT_RISK","DEFICIT"})
        self.assertEqual(snap["checkpoint"]["reached"]["ratio"],0.60)
        self.assertIn("discovered",snap["forecast"]["lagging"])
        self.assertTrue(snap["read_only"])
        self.assertFalse(snap["safety"]["starts_discovery"])
        self.assertFalse(snap["diagnostics"]["recovery_planner_enabled"])
        self.assertEqual(self.conn.total_changes,before)

    def test_research_cap_with_zero_commercial_conversion_is_deficit(self):
        daily={
            "business_date":"2026-10-06",
            "policy":{
                "daily_discovered_target":20,"daily_researched_target":10,
                "daily_research_hard_cap":30,"daily_qualified_target":5,
                "daily_promoted_target":3,"daily_first_touch_draft_target":3,
            },
            "metrics":{
                "discovered":28,"researched":30,"qualified":0,"promoted":0,
                "first_touch_drafts":0,"email_drafts_created":0,
                "whatsapp_drafts_created":0,"replies_received":0,
                "opportunities_created":0,
            },
            "deficits":{
                "discovered":0,"researched":0,"qualified":5,"promoted":3,
                "first_touch_drafts":3,
            },
            "inventory":{"promotable_backlog":0},
            "system_health":{"healthy":True,"reasons":[]},
        }
        before=self.conn.total_changes
        snap=SLO.snapshot(
            self.conn,
            as_of=datetime.datetime(2026,10,6,18,30,0),
            daily_snapshot=daily,
        )
        self.assertEqual(snap["state"],"DEFICIT")
        self.assertEqual(snap["state_reason"],"quality_conversion_stalled")
        self.assertTrue(snap["quality_conversion"]["stalled"])
        self.assertEqual(snap["quality_conversion"]["commercial_conversion"],{
            "qualified":0,"promoted":0,"first_touch_drafts":0,
        })
        self.assertEqual(self.conn.total_changes,before)

    def test_final_checkpoint_target_miss_is_deficit(self):
        daily={
            "business_date":"2026-10-06",
            "policy":{
                "daily_discovered_target":20,"daily_researched_target":10,
                "daily_qualified_target":5,"daily_promoted_target":3,
                "daily_first_touch_draft_target":3,
            },
            "metrics":{
                "discovered":5,"researched":3,"qualified":0,"promoted":0,
                "first_touch_drafts":0,
            },
            "deficits":{
                "discovered":15,"researched":7,"qualified":5,"promoted":3,
                "first_touch_drafts":3,
            },
            "inventory":{"promotable_backlog":0},
            "system_health":{"healthy":True,"reasons":[]},
        }
        snap=SLO.snapshot(
            self.conn,
            as_of=datetime.datetime(2026,10,6,20,5,0),
            daily_snapshot=daily,
        )
        self.assertEqual(snap["state"],"DEFICIT")
        self.assertTrue(snap["checkpoint"]["final_checkpoint_reached"])


if __name__=="__main__":
    unittest.main()
