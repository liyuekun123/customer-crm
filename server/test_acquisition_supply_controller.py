import datetime
import json
import os
import tempfile
import unittest

import db
import acquisition_supply_controller as C


class AcquisitionSupplyControllerTests(unittest.TestCase):
    def setUp(self):
        fd,self.path=tempfile.mkstemp(prefix="supply-controller-",suffix=".db")
        os.close(fd); os.unlink(self.path)
        self.old=db.DB_PATH
        db.DB_PATH=self.path
        self.conn=db.get_conn(self.path)
        db.init_db(self.conn)

    def tearDown(self):
        self.conn.close()
        db.DB_PATH=self.old
        if os.path.exists(self.path): os.unlink(self.path)

    def _snapshot(self, *, state="AT_RISK", buyer_gap=2, app_gap=1, dev_gap=0,
                  discovery=30, research=8, buyer_evidence=5, development=2,
                  discovery_low=False, research_low=False):
        return {
            "timezone":"Asia/Shanghai",
            "state":state,
            "policy":{
                "enabled":True,
                "source_empty_streak_cooldown":2,
                "source_error_streak_cooldown":2,
                "source_cooldown_minutes":120,
            },
            "checkpoint":{"current_time":"2026-10-06 14:30:00+0800"},
            "metrics":{"quality_supply":{"buyer_icp":1,"application_ready":1,"development_ready":1,"purchase_verified":0}},
            "deficits":{
                "daily_acquisition":{"discovered":10,"researched":5},
                "quality_supply":{"buyer_icp":buyer_gap,"application_ready":app_gap,"development_ready":dev_gap},
            },
            "inventory":{
                "discovery_backlog":discovery,
                "research_ready":research,
                "buyer_evidence":buyer_evidence,
                "development_ready":development,
                "promotable_backlog":0,
            },
            "buffer_status":{
                "discovery_backlog":{"current":discovery,"floor":15,"target":25,"below_floor":discovery_low,"target_gap":max(0,25-discovery)},
                "research_ready":{"current":research,"floor":6,"target":10,"below_floor":research_low,"target_gap":max(0,10-research)},
                "buyer_evidence":{"current":buyer_evidence,"floor":3,"target":5,"below_floor":False,"target_gap":max(0,5-buyer_evidence)},
                "development_ready":{"current":development,"floor":1,"target":3,"below_floor":False,"target_gap":max(0,3-development)},
            },
            "source_paths":{"web_search_fallback_available":True},
            "system_health":{"healthy":True,"reasons":[]},
        }

    def _inputs(self, *, source_id="SRC-A", trade_count=0, trade_ready=False, lookalike=False):
        return (
            {"selected_source_id":source_id,"web_search_fallback_available":True,"eligible_count":1 if source_id else 0,"sources":[]},
            {"count":trade_count,"rules":{"max_batch":3}},
            {"status":"pilot_ready" if trade_ready else "locked","pilot_ready":trade_ready,"blocked_by":[] if trade_ready else ["not mature"]},
            {"lookalike":{"status":"ready" if lookalike else "locked_until_mature","ready":lookalike},
             "timing":{"status":"locked_until_mature","ready":False}},
        )

    def test_existing_inventory_prefers_research_not_discovery(self):
        s=self._snapshot()
        src,tq,tf,g=self._inputs()
        out=C._build_plan(s,sources=src,trade_queue=tq,trade_first=tf,growth=g)
        self.assertEqual(out["recovery_stage"],"R0")
        self.assertEqual(out["recommended_lane"],"research")
        self.assertEqual(out["recommended_action"],"buyer_icp_research")
        self.assertFalse(out["safety"]["executes_lane"])

    def test_low_research_buffer_selects_one_pilot_source(self):
        s=self._snapshot(buyer_gap=0,app_gap=0,discovery=10,research=2,
                         discovery_low=True,research_low=True,buyer_evidence=0)
        src,tq,tf,g=self._inputs(source_id="SRC-A")
        out=C._build_plan(s,sources=src,trade_queue=tq,trade_first=tf,growth=g)
        self.assertEqual(out["recovery_stage"],"R1")
        self.assertEqual(out["recommended_lane"],"discovery")
        self.assertEqual(out["source_id"],"SRC-A")
        self.assertTrue(out["one_lane_per_cycle"])

    def test_no_pilot_source_uses_web_search_fallback(self):
        s=self._snapshot(buyer_gap=0,app_gap=0,discovery=10,research=2,
                         discovery_low=True,research_low=True,buyer_evidence=0)
        src,tq,tf,g=self._inputs(source_id=None)
        out=C._build_plan(s,sources=src,trade_queue=tq,trade_first=tf,growth=g)
        self.assertEqual(out["recovery_stage"],"R2")
        self.assertEqual(out["provider"],"web_search")
        self.assertFalse(out["safety"]["changes_source_registry"])

    def test_trade_enrichment_is_research_sidecar(self):
        s=self._snapshot(buyer_gap=0,app_gap=0,dev_gap=0,discovery=30,research=8,buyer_evidence=4)
        src,tq,tf,g=self._inputs(trade_count=2)
        out=C._build_plan(s,sources=src,trade_queue=tq,trade_first=tf,growth=g)
        self.assertEqual(out["recovery_stage"],"R3")
        self.assertEqual(out["recommended_lane"],"research")
        self.assertEqual(out["sidecar"],"trade_enrichment")
        self.assertFalse(out["safety"]["runs_trade_enrichment"])

    def test_trade_first_and_lookalike_never_bypass_gate(self):
        s=self._snapshot(buyer_gap=0,app_gap=0,discovery=5,research=1,
                         discovery_low=True,research_low=True,buyer_evidence=0)
        src={"selected_source_id":None,"web_search_fallback_available":False,"eligible_count":0,"sources":[]}
        tq={"count":0,"rules":{"max_batch":3}}
        tf={"status":"locked","pilot_ready":False,"blocked_by":["not mature"]}
        g={"lookalike":{"status":"locked_until_mature","ready":False},"timing":{"status":"locked_until_mature","ready":False}}
        out=C._build_plan(s,sources=src,trade_queue=tq,trade_first=tf,growth=g)
        self.assertEqual(out["recovery_stage"],"HOLD")
        self.assertEqual(out["recommended_lane"],"none")
        self.assertTrue(out["safety"]["trade_first_gate_respected"])
        self.assertTrue(out["safety"]["lookalike_gate_respected"])

    def test_source_two_empty_runs_enters_ephemeral_cooldown_without_registry_mutation(self):
        self.conn.execute(
            """INSERT INTO discovery_source_registry(
               id,source_name,source_type,provider_type,country,entry_url,is_enabled,
               crawl_health,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
            ("SRC-IN-ASSOC-GSPMA","GSPMA","association","association","India","https://source.example/a",1,
             "healthy","2026-10-01 00:00:00","2026-10-01 00:00:00"),
        )
        for i,stamp in enumerate(("2026-10-06 13:30:00","2026-10-06 14:00:00"),start=1):
            self.conn.execute(
                """INSERT INTO discovery_runs(
                   id,product_scope,country_scope,created_by,progress_json,status,started_at,completed_at
                   ) VALUES(?,?,?,?,?,?,?,?)""",
                (
                    f"DRN-T{i}","[]","[]","ds04_pilot",
                    json.dumps({"source_pilot_stats":{"SRC-IN-ASSOC-GSPMA":{
                        "fetched":0,"identity_extracted":0,"resolved_company_domains":0,
                        "source_pool_scanned":0,"candidate_created":0,"errors":[]
                    }}}),
                    "completed",stamp,stamp,
                ),
            )
        self.conn.commit()
        snapshot=self._snapshot()
        before=dict(self.conn.execute(
            "SELECT is_enabled,crawl_health,updated_at FROM discovery_source_registry WHERE id='SRC-IN-ASSOC-GSPMA'"
        ).fetchone())
        out=C.source_health(
            self.conn,snapshot,as_of=datetime.datetime(2026,10,6,14,30,0)
        )
        after=dict(self.conn.execute(
            "SELECT is_enabled,crawl_health,updated_at FROM discovery_source_registry WHERE id='SRC-IN-ASSOC-GSPMA'"
        ).fetchone())
        item=out["sources"][0]
        self.assertEqual(item["status"],"cooldown")
        self.assertEqual(item["empty_streak"],2)
        self.assertFalse(item["eligible_now"])
        self.assertEqual(before,after)
        self.assertFalse(out["mutates_registry"])

    def test_source_health_includes_new_enabled_registry_sources(self):
        now="2026-10-06 14:00:00"
        self.conn.execute(
            """INSERT INTO discovery_source_registry(
               id,source_name,source_type,provider_type,country,entry_url,is_enabled,
               crawl_health,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
            ("SRC-NEW","New Source","association","association_directory","Italy",
             "https://source.example/new",1,"healthy",now,now),
        )
        self.conn.commit()
        out=C.source_health(
            self.conn,self._snapshot(),as_of=datetime.datetime(2026,10,6,14,30,0)
        )
        ids=[x["source_id"] for x in out["sources"]]
        self.assertIn("SRC-NEW",ids)
        self.assertEqual(out["enabled_count"],1)

    def test_plan_is_read_only_on_business_tables(self):
        before={t:self.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in ("prospect_candidates","customers","tasks","email_outbox","whatsapp_outbox","discovery_runs")}
        out=C.plan(self.conn,supply_snapshot=self._snapshot())
        after={t:self.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in before}
        self.assertEqual(before,after)
        self.assertEqual(out["mode"],"advisory_only")
        self.assertFalse(out["safety"]["starts_discovery"])
        self.assertFalse(out["safety"]["runs_research"])
        self.assertFalse(out["safety"]["auto_send"])


if __name__=="__main__":
    unittest.main()
