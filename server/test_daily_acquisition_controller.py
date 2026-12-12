import json
import os
import tempfile
import unittest
from unittest import mock

import db
import daily_acquisition_controller as DAC
import daily_acquisition_service as DAS
import prospect_score_service as PSS


class DailyAcquisitionControllerTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="daily-acq-controller-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.old_db = db.DB_PATH
        self.old_enabled = DAS.CONTROLLER_ENABLED
        db.DB_PATH = self.path
        DAS.CONTROLLER_ENABLED = True
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)

    def tearDown(self):
        DAS.CONTROLLER_ENABLED = self.old_enabled
        self.conn.close()
        db.DB_PATH = self.old_db
        if os.path.exists(self.path):
            os.unlink(self.path)

    def _counts(self):
        return {
            table: self.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in (
                "customers", "contacts", "tasks", "email_outbox",
                "whatsapp_outbox", "prospect_candidates", "discovery_runs",
            )
        }

    def _seed_research_candidate(self):
        now = "2026-10-02 08:00:00"
        self.conn.execute(
            """INSERT INTO prospect_candidates(
                 id,company_name,normalized_name,country,target_country,
                 country_validation_status,website,domain,company_type,buyer_fit,
                 review_priority,review_tier,contact_research_status,
                 discovery_status,total_score,created_at,updated_at
               ) VALUES(
                 'PRO-R','Research Candidate','research candidate','India','India',
                 'confirmed','https://research.example/','research.example',
                 'manufacturer','target_buyer',60,'medium','not_started',
                 'discovered',50,?,?
               )""",
            (now, now),
        )
        self.conn.commit()

    def _seed_promotable_candidate(self):
        now = "2026-10-02 08:00:00"
        self.conn.execute(
            """INSERT INTO prospect_candidates(
                 id,company_name,normalized_name,country,target_country,
                 country_validation_status,country_validation_reason,
                 website,domain,company_type,buyer_fit,buyer_fit_reason,
                 review_priority,review_tier,contact_research_status,
                 discovery_status,total_score,created_at,updated_at
               ) VALUES(
                 'PRO-P','Promotable Polymer Ltd','promotable polymer ltd',
                 'India','India','confirmed','official India address',
                 'https://promotable.example/','promotable.example',
                 'manufacturer','target_buyer','polymer compound buyer',
                 80,'high','contact_found','qualified',80,?,?
               )""",
            (now, now),
        )
        self.conn.execute(
            """INSERT INTO prospect_evidence(
                 id,candidate_id,product_code,evidence_type,source_url,
                 source_title,raw_text,confidence,provenance,created_at
               ) VALUES(
                 'PEV-P','PRO-P','AO-1010','website_page',
                 'https://promotable.example/products','products',
                 'Antioxidant 1010 for polymer compounds',0.95,'test',?
               )""",
            (now,),
        )
        self.conn.execute(
            """INSERT INTO prospect_product_matches(
                 id,candidate_id,product_code,match_type,match_score,reason,
                 evidence_count,created_at,updated_at
               ) VALUES(
                 'PMT-P','PRO-P','AO-1010','strong',40,'exact AO-1010',1,?,?
               )""",
            (now, now),
        )
        self.conn.execute(
            """INSERT INTO prospect_contacts(
                 id,candidate_id,name,job_title,role_type,email,
                 source_type,source_url,confidence,verification_status,
                 is_primary,created_at,updated_at
               ) VALUES(
                 'PC-P','PRO-P','Buyer','Procurement Manager','procurement',
                 'buyer@promotable.example','company_contact_page',
                 'https://promotable.example/contact',0.95,'accepted',1,?,?
               )""",
            (now, now),
        )
        PSS.recalculate(self.conn, "PRO-P")
        self.conn.commit()

    def test_high_priority_pressure_runs_research_only(self):
        self._seed_research_candidate()
        now = "2026-10-03 07:00:00"
        self.conn.execute(
            """INSERT INTO customers(id,name,status,created_at,updated_at)
               VALUES('CUS-H','High Priority','跟进中',?,?)""",
            (now, now),
        )
        self.conn.execute(
            """INSERT INTO tasks(
                 id,customer_id,action,kind,priority,status,is_send,
                 processing_state,task_type,created_at,updated_at
               ) VALUES(
                 'TSK-H','CUS-H','Important review','action','A','open',0,
                 'needs_human','reply_review',?,?
               )""",
            (now, now),
        )
        self.conn.commit()

        old_research = DAC.AWS.process_research_only_batch
        old_promote = DAC.AWS.promote_only
        old_wake = DAC.DISCOVERY_WORKER.wake
        old_trade = DAC.TRADE_ENRICHMENT.run_batch
        calls = {"research": 0, "kwargs": None, "trade": 0}
        try:
            def research(limit, **kwargs):
                calls["research"] += 1
                calls["kwargs"] = kwargs
                return {
                    "run_id": "AWR-TEST",
                    "summary": {"selected": 1, "research_only": True},
                    "results": [],
                }
            def trade(limit=2, **kwargs):
                calls["trade"] += 1
                return {
                    "version":"ds08-trade-enrichment-v1",
                    "selected":0,"completed":0,"verified":0,"results":[],
                }
            DAC.AWS.process_research_only_batch = research
            DAC.AWS.promote_only = lambda *a, **k: self.fail("promotion must not run")
            DAC.DISCOVERY_WORKER.wake = lambda: self.fail("discovery must not run")
            DAC.TRADE_ENRICHMENT.run_batch = trade
            before = self._counts()
            out = DAC.run_once(limit=3)
            after = self._counts()
        finally:
            DAC.AWS.process_research_only_batch = old_research
            DAC.AWS.promote_only = old_promote
            DAC.DISCOVERY_WORKER.wake = old_wake
            DAC.TRADE_ENRICHMENT.run_batch = old_trade

        self.assertEqual(out["action"], "research")
        self.assertEqual(out["selected"], 1)
        self.assertEqual(calls["research"], 1)
        self.assertEqual(calls["trade"], 1)
        self.assertEqual(out["trade_enrichment"]["version"],"ds08-trade-enrichment-v1")
        self.assertEqual(calls["kwargs"]["actor"], "daily_acquisition")
        self.assertTrue(calls["kwargs"]["acquisition_run_id"].startswith("ACQ-"))
        self.assertFalse(out["creates_outbound_drafts"])
        self.assertTrue(out["safety"]["creates_outbound_drafts"])
        self.assertFalse(out["safety"]["auto_send"])
        for table in ("customers", "tasks", "email_outbox", "whatsapp_outbox", "discovery_runs"):
            self.assertEqual(after[table], before[table])

    def test_v3_fix_guard_clean_discovered_grade_is_selectable(self):
        self._seed_promotable_candidate()
        self.conn.execute("UPDATE prospect_candidates SET discovery_status='discovered' WHERE id='PRO-P'")
        with mock.patch.dict(os.environ,{"CRM_PROSPECT_CATEGORY_RESEARCH_V2":"0"}):
            self.assertEqual(DAC._promotable_ids(self.conn,5),["PRO-P"])
            self.conn.execute("DELETE FROM prospect_evidence WHERE candidate_id='PRO-P'")
            self.assertEqual(DAC._promotable_ids(self.conn,5),[])

    def test_ds04_pilot_candidate_is_not_auto_promoted(self):
        self._seed_promotable_candidate()
        now = "2026-10-05 23:30:00"
        self.conn.execute(
            """INSERT INTO discovery_runs(id,created_by,status,started_at)
               VALUES('DRN-DS04','ds04_pilot','completed',?)""",
            (now,),
        )
        self.conn.execute(
            "UPDATE prospect_candidates SET discovery_run_id='DRN-DS04' WHERE id='PRO-P'"
        )
        self.conn.commit()
        self.assertEqual(DAC._promotable_ids(self.conn, 10), [])

    def test_promotion_creates_research_task_but_no_outbox(self):
        self._seed_promotable_candidate()
        guard = DAC.PROMOTION.promotion_guard(self.conn, "PRO-P")
        self.assertTrue(guard["can_promote"])
        self.assertFalse(guard["requires_mixed_confirmation"])
        self.conn.commit()  # promotion_guard recalculates/persists the V2 score

        before = self._counts()
        out = DAC.run_once(limit=3)
        after = self._counts()

        self.assertEqual(out["action"], "promotion")
        self.assertEqual(out["promoted"], 1)
        self.assertEqual(after["customers"], before["customers"] + 1)
        self.assertEqual(after["contacts"], before["contacts"] + 1)
        self.assertEqual(after["tasks"], before["tasks"] + 1)
        self.assertEqual(after["email_outbox"], before["email_outbox"])
        self.assertEqual(after["whatsapp_outbox"], before["whatsapp_outbox"])
        event = self.conn.execute(
            """SELECT outcome FROM events
               WHERE customer_id=(
                 SELECT crm_customer_id FROM prospect_candidates WHERE id='PRO-P'
               )
               ORDER BY created_at DESC,id DESC LIMIT 1"""
        ).fetchone()
        self.assertEqual(event["outcome"], "自动规则确认加入 CRM")
        candidate = self.conn.execute(
            "SELECT discovery_status,crm_customer_id FROM prospect_candidates WHERE id='PRO-P'"
        ).fetchone()
        self.assertEqual(candidate["discovery_status"], "promoted_to_crm")
        self.assertTrue(candidate["crm_customer_id"])

    def test_da05_promoted_candidate_prepares_email_draft_lane_only(self):
        self._seed_promotable_candidate()
        promoted = DAC.AWS.promote_only("PRO-P", actor="daily_acquisition")
        self.assertTrue(promoted["promoted"])

        original = DAC.AWS.prepare_existing_first_touch_draft
        calls = []
        try:
            def fake_prepare(conn, task_id, *, approval_limits=None, **kwargs):
                calls.append((task_id, dict(approval_limits or {})))
                return {
                    "candidate_id": "PRO-P",
                    "task_id": task_id,
                    "task_created": True,
                    "channel": "email",
                    "outbox_id": "EML-DA05",
                    "created": True,
                    "daily_acquisition": True,
                }
            DAC.AWS.prepare_existing_first_touch_draft = fake_prepare
            out = DAC.run_once(limit=3)
        finally:
            DAC.AWS.prepare_existing_first_touch_draft = original

        self.assertEqual(out["action"], "first_touch_draft")
        self.assertEqual(out["selected"], 1)
        self.assertEqual(out["created"], 1)
        self.assertEqual(out["channel"], "email")
        self.assertTrue(out["creates_outbound_drafts"])
        self.assertEqual(calls[0][0], promoted["promotion"]["task_id"])
        self.assertEqual(calls[0][1], {})
        self.assertFalse(out["safety"]["auto_approve"])
        self.assertFalse(out["safety"]["auto_schedule"])
        self.assertFalse(out["safety"]["auto_send"])
        self.assertFalse(out["safety"]["whatsapp_first_touch_enabled"])

    def test_stable_outcome_learning_boundedly_reorders_scope_without_mutating_settings(self):
        DAC.DISCOVERY_RUN.PSET.seed_defaults(self.conn)
        self.conn.execute("UPDATE discovery_countries SET is_enabled=0")
        for country in ("India", "Vietnam"):
            self.conn.execute(
                """INSERT INTO discovery_countries(country,region,is_enabled,priority,created_at,updated_at)
                   VALUES(?, 'Asia', 1, 'normal', '2026-01-01', '2026-01-01')
                   ON CONFLICT(country) DO UPDATE SET is_enabled=1,priority='normal'""",
                (country,),
            )
        codes = [
            str(r["product_code"]) for r in self.conn.execute(
                "SELECT product_code FROM discovery_products ORDER BY product_code LIMIT 2"
            ).fetchall()
        ]
        self.assertEqual(len(codes), 2)
        self.conn.execute("UPDATE discovery_products SET is_active=0")
        self.conn.executemany(
            "UPDATE discovery_products SET is_active=1 WHERE product_code=?",
            [(code,) for code in codes],
        )
        runs = [
            ("DR-S-V", [codes[0]], ["Vietnam"], "2026-08-01 09:00:00", 10, 3),
            ("DR-S-I1", [codes[0]], ["India"], "2026-09-01 09:00:00", 10, 4),
            ("DR-S-I2", [codes[1]], ["India"], "2026-09-02 09:00:00", 10, 4),
        ]
        for rid, products, countries, started, new_count, qualified in runs:
            self.conn.execute(
                """INSERT INTO discovery_runs(
                     id,product_scope,country_scope,status,started_at,new_candidates,qualified_candidates
                   ) VALUES(?,?,?,'completed',?,?,?)""",
                (rid, json.dumps(products), json.dumps(countries), started, new_count, qualified),
            )
        before_settings = self.conn.execute("SELECT COUNT(*) FROM discovery_settings").fetchone()[0]
        before_changes = self.conn.execute("SELECT COUNT(*) FROM change_log").fetchone()[0]
        self.conn.commit()

        stability = {
            "version": "outcome-stability-gate-v1",
            "status": "stable_candidates_ready",
            "auto_apply": False,
            "stable_apply_candidates": [
                {
                    "dimension": "country", "value": "India",
                    "target": "discovery_scope_priority", "direction": "increase",
                },
                {
                    "dimension": "product", "value": codes[1],
                    "target": "discovery_scope_priority", "direction": "increase",
                },
                {
                    "dimension": "source", "value": "source-b",
                    "target": "source_allocation", "direction": "increase",
                },
            ],
        }
        with mock.patch.object(DAC.OUTCOME_STABILITY, "calculate", return_value=stability):
            scope = DAC.select_discovery_scope(self.conn)

        self.assertEqual(scope["country"], "India")
        self.assertEqual(scope["product_codes"], [codes[1]])
        overlay = scope["learning_overlay"]
        self.assertTrue(overlay["applied"])
        self.assertEqual(overlay["baseline_country"], "Vietnam")
        self.assertEqual(overlay["selected_country"], "India")
        self.assertEqual(overlay["baseline_product_codes"], [codes[0]])
        self.assertEqual(overlay["selected_product_codes"], [codes[1]])
        # DS-07 now requires Source ROI maturity in addition to outcome
        # stability. A stability signal alone cannot move source traffic.
        self.assertEqual(overlay["source_directions"], {})
        self.assertEqual(overlay["source_allocation"]["status"], "locked_insufficient_maturity")
        self.assertFalse(overlay["source_allocation"]["runtime_enabled"])
        self.assertEqual(overlay["max_position_shift"], 1)
        self.assertTrue(overlay["manual_country_priority_authoritative"])
        self.assertFalse(overlay["mutates_settings"])
        self.assertFalse(overlay["stability_auto_apply"])
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM discovery_settings").fetchone()[0],
            before_settings,
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM change_log").fetchone()[0],
            before_changes,
        )

    def test_learning_reorder_never_crosses_manual_country_priority(self):
        rows = [
            {"country": "A", "priority": "high"},
            {"country": "B", "priority": "normal"},
            {"country": "C", "priority": "normal"},
        ]
        directions = {"B": "decrease", "C": "increase"}
        ordered = DAC._bounded_learning_reorder(
            rows,
            key_fn=lambda x: x["country"],
            direction_fn=lambda x: directions.get(x["country"]),
            can_swap=lambda left, right: DAC._priority_rank(left["priority"]) == DAC._priority_rank(right["priority"]),
        )
        self.assertEqual([x["country"] for x in ordered], ["A", "C", "B"])

    def test_zero_yield_cold_start_rotates_to_real_inquiry_product_and_public_source_country(self):
        self.conn.execute(
            """INSERT INTO discovery_runs(
                   id,product_scope,country_scope,status,started_at,
                   new_candidates,qualified_candidates)
               VALUES('DR-COLD','["3988"]','["Argentina"]','completed',
                      '2026-10-20 10:00:00',0,0)"""
        )
        self.conn.execute(
            """INSERT INTO discovery_source_registry(
                   id,source_name,source_type,provider_type,country,entry_url,
                   is_public,is_enabled,crawl_health)
               VALUES('SRC-TEST','Confirmed Public Directory','association',
                      'association_directory','India','https://example.org/industry-members',
                      1,1,'healthy')"""
        )
        self.conn.commit()
        with mock.patch.object(DAC, "_proven_inquiry_product_order", return_value=["AO-168"]):
            result = DAC.select_discovery_scope(self.conn)
        self.assertEqual(result["product_codes"], ["AO-168"])
        self.assertEqual(result["country"], "India")
        self.assertEqual(result["learning_overlay"]["manual_country_priority_authoritative"], True)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM discovery_runs"
        ).fetchone()[0], 1, "scope selection must never execute or modify a run")


    def test_slo04_supply_overlay_prefers_existing_research_over_discovery(self):
        snap = {
            "decision":{"mode":"continue","next_lane":"discovery"},
            "system_health":{"healthy":True},
            "metrics":{"researched":2},
            "policy":{"daily_research_hard_cap":30,"max_discovery_backlog":40},
            "inventory":{"research_backlog":8,"discovery_backlog":5},
        }
        plan = {
            "mode":"advisory_only",
            "recommended_lane":"research",
            "recovery_stage":"R0",
            "recommended_action":"buyer_icp_research",
        }
        out = DAC._effective_supply_lane(snap, plan)
        self.assertTrue(out["applied"])
        self.assertEqual(out["base_lane"],"discovery")
        self.assertEqual(out["selected_lane"],"research")
        self.assertEqual(out["reason"],"supply_recovery_existing_inventory")

    def test_supply_discovery_uses_executable_capacity_not_stale_review_history(self):
        base={
            "decision":{"mode":"continue","next_lane":"discovery"},
            "system_health":{"healthy":True},
            "metrics":{"researched":1},
            "policy":{"daily_research_hard_cap":50,"max_discovery_backlog":40},
            "inventory":{"discovery_backlog":43,"discovery_executable_backlog":0,
                         "research_backlog":0},
        }
        plan={"mode":"advisory_only","recommended_lane":"discovery",
              "recommended_action":"refill_discovery"}
        allowed=DAC._effective_supply_lane(base,plan)
        self.assertTrue(allowed["actionable"])
        self.assertEqual(allowed["selected_lane"],"discovery")
        self.assertNotEqual(allowed["reason"],"discovery_backlog_hard_cap")
        genuinely_full=DAC._effective_supply_lane(
            {**base,"inventory":{**base["inventory"],
                                "discovery_executable_backlog":40}},plan)
        self.assertFalse(genuinely_full["recommendation_executable"])
        self.assertEqual(genuinely_full["reason"],"discovery_backlog_hard_cap")

    def test_slo04_supply_overlay_never_bypasses_research_hard_cap(self):
        snap = {
            "decision":{"mode":"paused","next_lane":None},
            "system_health":{"healthy":True},
            "metrics":{"researched":30},
            "policy":{"daily_research_hard_cap":30,"max_discovery_backlog":40},
            "inventory":{"research_backlog":8,"discovery_backlog":5},
        }
        plan = {
            "mode":"advisory_only",
            "recommended_lane":"research",
            "recovery_stage":"R0",
            "recommended_action":"buyer_icp_research",
        }
        out = DAC._effective_supply_lane(snap, plan)
        self.assertFalse(out["applied"])
        self.assertIsNone(out["selected_lane"])
        self.assertEqual(out["reason"],"research_cap_or_backlog_blocked")
        snap["metrics"]={"researched":0,"research_budget_consumed":30}
        snap["research_budget_continuity"]={"remaining_slots":0}
        out=DAC._effective_supply_lane(snap,plan)
        self.assertIsNone(out["selected_lane"])
        self.assertFalse(out["recommendation_executable"])


    def test_slo04_discovery_recommendation_cannot_bypass_quality_cap(self):
        snap = {
            "decision":{
                "mode":"paused","next_lane":None,
                "stop_reason":"research_quality_cap_reached",
            },
            "system_health":{"healthy":True},
            "metrics":{"researched":30},
            "policy":{"daily_research_hard_cap":30,"max_discovery_backlog":40},
            "inventory":{"research_backlog":4,"discovery_backlog":13},
        }
        plan = {
            "mode":"advisory_only",
            "recommended_lane":"discovery",
            "recovery_stage":"R1",
            "recommended_action":"refill_research_buffer",
        }
        out = DAC._effective_supply_lane(snap, plan)
        self.assertFalse(out["applied"])
        self.assertIsNone(out["selected_lane"])
        self.assertEqual(out["reason"],"research_quality_cap_blocks_discovery")
        self.assertEqual(out["stop_reason"],"research_quality_cap_reached")
        self.assertEqual(out["next_action"],"wait_until_next_capacity_window")
        self.assertFalse(out["actionable"])
        self.assertFalse(out["recommendation_executable"])
        self.assertEqual(out["blocked_recommendation"],"discovery")
        self.assertEqual(out["planner_mode"],"advisory_only")

    def test_quality_cap_wait_is_explicit_when_planner_has_no_lane(self):
        snap = {
            "decision":{
                "mode":"paused","next_lane":None,
                "stop_reason":"research_quality_cap_reached",
            },
            "system_health":{"healthy":True},
            "metrics":{"researched":30},
            "policy":{"daily_research_hard_cap":30,"max_discovery_backlog":40},
            "inventory":{"research_backlog":4,"discovery_backlog":13},
        }
        plan = {
            "mode":"advisory_only",
            "recommended_lane":"none",
            "recommended_action":"maintain",
            "action_label":"维持当前节奏",
        }
        out = DAC._effective_supply_lane(snap, plan)
        self.assertIsNone(out["selected_lane"])
        self.assertEqual(out["reason"],"research_quality_cap_waiting")
        self.assertEqual(out["next_action"],"wait_until_next_capacity_window")
        self.assertFalse(out["actionable"])
        self.assertFalse(out["recommendation_executable"])

    def test_slo04_selected_pilot_source_respects_runtime_country_scope(self):
        DAC.DISCOVERY_RUN.PSET.seed_defaults(self.conn)
        self.conn.execute(
            "UPDATE discovery_countries SET is_enabled=1 WHERE country='India'"
        )
        now = "2026-10-06 09:00:00"
        self.conn.execute(
            """INSERT INTO discovery_source_registry(
               id,source_name,source_type,provider_type,country,entry_url,
               is_enabled,crawl_health,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,1,'healthy',?,?)""",
            (
                "SRC-IN-ASSOC-GSPMA","GSPMA","association","association",
                "India","https://source.example/gspma",now,now,
            ),
        )
        self.conn.commit()
        scope = {
            "country":"India",
            "product_codes":["AO-1010"],
            "learning_overlay":{"version":"daily-acquisition-learning-overlay-v1","mutates_settings":False},
        }
        plan = {
            "recovery_stage":"R1",
            "recommended_action":"refill_research_buffer",
            "provider":"pilot_source",
            "source_id":"SRC-IN-ASSOC-GSPMA",
            "source_recovery":{"sources":[{
                "source_id":"SRC-IN-ASSOC-GSPMA","country":"India","eligible_now":True,
                "portfolio_advisory_eligible":True,"portfolio_tier":"P3_LOW_EFFICIENCY"
            }]},
        }
        out = DAC._apply_supply_discovery_scope(self.conn, scope, plan)
        self.assertEqual(out["country"],"India")
        ctx = out["learning_overlay"]
        self.assertEqual(ctx["source_pilot"]["source_ids"],["SRC-IN-ASSOC-GSPMA"])
        self.assertTrue(ctx["source_pilot"]["source_first"])
        self.assertEqual(ctx["source_pilot"]["source_result_cap"],DAC.SOURCE_PILOT.PILOT_SOURCE_RESULT_CAP)
        self.assertEqual(ctx["source_pilot"]["runtime_mode"],"spa04_bounded_runtime")
        self.assertEqual(ctx["source_pilot"]["portfolio_tier"],"P3_LOW_EFFICIENCY")
        self.assertEqual(ctx["supply_recovery"]["bounded_candidate_cap"],DAC.SPA04_SOURCE_CANDIDATE_CAP)
        self.assertTrue(ctx["supply_recovery"]["manual_country_priority_authoritative"])
        self.assertFalse(ctx["supply_recovery"]["mutates_settings"])
        row = self.conn.execute(
            "SELECT is_enabled FROM discovery_source_registry WHERE id='SRC-IN-ASSOC-GSPMA'"
        ).fetchone()
        self.assertEqual(row["is_enabled"],1)

    def test_same_country_multi_source_rotates_by_least_recently_attempted(self):
        DAC.DISCOVERY_RUN.PSET.seed_defaults(self.conn)
        now = "2026-12-12 10:00:00"
        self.conn.executemany(
            """INSERT INTO discovery_source_registry(
               id,source_name,source_type,provider_type,country,entry_url,
               is_enabled,crawl_health,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,1,'healthy',?,?)""",
            [
                ("SRC-FR-EXPO-FIP","FIP","exhibition","exhibition_directory","France","https://fip.example/1",now,now),
                ("SRC-FR-ASSOC-POLYVIA","Polyvia","association","association_directory","France","https://polyvia.example/1",now,now),
            ],
        )
        self.conn.commit()
        scope = {"country":"France","product_codes":["AO-1010"],"learning_overlay":{}}
        plan = {
            "provider":"pilot_source",
            "source_id":"SRC-FR-EXPO-FIP",
            "source_recovery":{"sources":[
                {"source_id":"SRC-FR-EXPO-FIP","country":"France","eligible_now":True,"portfolio_advisory_eligible":True,"portfolio_tier":"P1_BOUNDED_PRIORITY","last_attempt_at":"2026-12-12 10:34:00"},
                {"source_id":"SRC-FR-ASSOC-POLYVIA","country":"France","eligible_now":True,"portfolio_advisory_eligible":True,"portfolio_tier":"P3_OBSERVE","last_attempt_at":"2026-12-11 09:48:00"},
            ]},
        }
        out = DAC._apply_supply_discovery_scope(self.conn, scope, plan)
        self.assertEqual(out["learning_overlay"]["source_pilot"]["source_ids"], ["SRC-FR-ASSOC-POLYVIA"])

    def test_slo04_source_country_mismatch_falls_back_to_web_search(self):
        DAC.DISCOVERY_RUN.PSET.seed_defaults(self.conn)
        now = "2026-10-06 09:00:00"
        self.conn.execute(
            """INSERT INTO discovery_source_registry(
               id,source_name,source_type,provider_type,country,entry_url,
               is_enabled,crawl_health,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,1,'healthy',?,?)""",
            (
                "SRC-IN-ASSOC-GSPMA","GSPMA","association","association",
                "India","https://source.example/gspma",now,now,
            ),
        )
        self.conn.commit()
        scope = {
            "country":"Vietnam",
            "product_codes":["AO-1010"],
            "learning_overlay":{"version":"daily-acquisition-learning-overlay-v1"},
        }
        plan = {
            "recovery_stage":"R1",
            "recommended_action":"refill_research_buffer",
            "provider":"pilot_source",
            "source_id":"SRC-IN-ASSOC-GSPMA",
            "source_recovery":{"sources":[{
                "source_id":"SRC-IN-ASSOC-GSPMA","country":"India","eligible_now":True
            }]},
        }
        out = DAC._apply_supply_discovery_scope(self.conn, scope, plan)
        self.assertEqual(out["country"],"Vietnam")
        ctx = out["learning_overlay"]
        self.assertTrue(ctx["supply_recovery"]["web_search_only"])
        self.assertEqual(ctx["supply_recovery"]["provider"],"web_search")
        self.assertNotIn("source_pilot",ctx)

    def test_spa04_same_country_p4_source_falls_back_to_web_search(self):
        now = "2026-10-07 09:00:00"
        self.conn.execute(
            """INSERT INTO discovery_source_registry(
               id,source_name,source_type,provider_type,country,entry_url,
               is_enabled,crawl_health,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,1,'healthy',?,?)""",
            (
                "SRC-TH-P4","Thailand P4","association","association_directory",
                "Thailand","https://source.example/p4",now,now,
            ),
        )
        self.conn.commit()
        scope={
            "country":"Thailand",
            "product_codes":["AO-1010"],
            "learning_overlay":{"version":"daily-acquisition-learning-overlay-v1"},
        }
        plan={
            "recovery_stage":"R1",
            "recommended_action":"refill_research_buffer",
            "provider":"pilot_source",
            "source_id":"SRC-BR-P1",
            "source_recovery":{"sources":[
                {
                    "source_id":"SRC-BR-P1","country":"Brazil","eligible_now":True,
                    "portfolio_advisory_eligible":True,"portfolio_tier":"P1_BOUNDED_PRIORITY",
                },
                {
                    "source_id":"SRC-TH-P4","country":"Thailand","eligible_now":True,
                    "portfolio_advisory_eligible":False,"portfolio_tier":"P4_DEPRIORITIZE",
                },
            ]},
        }
        out=DAC._apply_supply_discovery_scope(self.conn,scope,plan)
        ctx=out["learning_overlay"]
        self.assertTrue(ctx["supply_recovery"]["web_search_only"])
        self.assertEqual(ctx["supply_recovery"]["provider"],"web_search")
        self.assertEqual(ctx["supply_recovery"]["source_blocked"],"no_eligible_source_for_selected_country")
        self.assertNotIn("source_pilot",ctx)

    def test_slo04_web_search_fallback_is_explicit_and_source_free(self):
        scope = {
            "country":"India",
            "product_codes":["AO-1010"],
            "learning_overlay":{"version":"daily-acquisition-learning-overlay-v1"},
        }
        plan = {
            "recovery_stage":"R2",
            "recommended_action":"web_search_fallback",
            "provider":"web_search",
            "source_id":None,
        }
        out = DAC._apply_supply_discovery_scope(self.conn, scope, plan)
        ctx = out["learning_overlay"]
        self.assertTrue(ctx["supply_recovery"]["web_search_only"])
        self.assertEqual(ctx["supply_recovery"]["provider"],"web_search")
        self.assertNotIn("source_pilot",ctx)


    def test_slo04_run_once_overlays_research_when_daily_base_wants_discovery(self):
        self._seed_research_candidate()
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO discovery_settings(setting_key,value_json,updated_at)
               VALUES(?,?,?)""",
            (
                DAS.SETTING_KEY,
                json.dumps({
                    "daily_discovered_target":20,
                    "daily_researched_target":0,
                    "daily_research_hard_cap":5,
                    "daily_qualified_target":0,
                    "daily_promoted_target":0,
                    "daily_first_touch_draft_target":0,
                }),
                now,
            ),
        )
        self.conn.commit()
        preview=DAS.preview(self.conn)
        self.assertEqual(preview["decision"]["next_lane"],"discovery")
        old_research=DAC.AWS.process_research_only_batch
        old_trade=DAC.TRADE_ENRICHMENT.run_batch
        calls={"research":0}
        try:
            def research(limit,**kwargs):
                calls["research"]+=1
                return {"summary":{"selected":1,"research_only":True},"results":[]}
            DAC.AWS.process_research_only_batch=research
            DAC.TRADE_ENRICHMENT.run_batch=lambda limit=2,**kwargs: {
                "version":"ds08-trade-enrichment-v1","selected":0,"completed":0,
                "verified":0,"results":[],
            }
            out=DAC.run_once(limit=3)
        finally:
            DAC.AWS.process_research_only_batch=old_research
            DAC.TRADE_ENRICHMENT.run_batch=old_trade
        self.assertEqual(out["action"],"research")
        self.assertEqual(calls["research"],1)
        overlay=out["supply_recovery"]["overlay"]
        self.assertEqual(overlay["base_lane"],"discovery")
        self.assertEqual(overlay["selected_lane"],"research")
        self.assertTrue(overlay["applied"])
        self.assertEqual(out["supply_recovery"]["plan"]["recovery_stage"],"R0")


    def test_slo04_buffer_refill_can_run_after_daily_targets_are_complete(self):
        now=db.now_str()
        self.conn.execute(
            """INSERT INTO discovery_settings(setting_key,value_json,updated_at)
               VALUES(?,?,?)""",
            (
                DAS.SETTING_KEY,
                json.dumps({
                    "daily_discovered_target":0,
                    "daily_researched_target":0,
                    "daily_research_hard_cap":0,
                    "daily_qualified_target":0,
                    "daily_promoted_target":0,
                    "daily_first_touch_draft_target":0,
                    "max_discovery_backlog":40,
                }),
                now,
            ),
        )
        self.conn.commit()
        preview=DAS.preview(self.conn)
        self.assertEqual(preview["decision"]["mode"],"completed")
        old_wake=DAC.DISCOVERY_WORKER.wake
        calls={"wake":0}
        try:
            DAC.DISCOVERY_WORKER.wake=lambda: calls.__setitem__("wake",calls["wake"]+1)
            out=DAC.run_once(limit=2)
        finally:
            DAC.DISCOVERY_WORKER.wake=old_wake
        self.assertEqual(out["action"],"discovery_started")
        self.assertEqual(out["candidate_limit"],2)
        self.assertEqual(calls["wake"],1)
        overlay=out["supply_recovery"]["overlay"]
        self.assertIsNone(overlay["base_lane"])
        self.assertEqual(overlay["selected_lane"],"discovery")
        self.assertTrue(overlay["applied"])
        self.assertEqual(out["supply_recovery"]["plan"]["recovery_stage"],"R2")
        row=self.conn.execute(
            "SELECT progress_json FROM discovery_runs WHERE id=?",
            (out["discovery_run_id"],),
        ).fetchone()
        progress=json.loads(row["progress_json"])
        self.assertTrue(progress["strategy_context"]["supply_recovery"]["web_search_only"])

    def test_spa04_runtime_caps_source_candidate_limit_at_two(self):
        preview={
            "decision":{"mode":"active","next_lane":"discovery"},
            "deficits":{"discovered":20},
            "inventory":{"discovery_backlog":0},
            "policy":{"max_discovery_backlog":40},
        }
        supply_snapshot={
            "state":"AT_RISK",
            "buffer_status":{"discovery_backlog":{"current":0,"target":25,"floor":15}},
        }
        plan={
            "mode":"advisory_only",
            "recommended_lane":"discovery",
            "recovery_stage":"R1",
            "recommended_action":"refill_research_buffer",
            "provider":"pilot_source",
            "source_id":"SRC-BR-P1",
            "source_recovery":{"sources":[{
                "source_id":"SRC-BR-P1","country":"Brazil","eligible_now":True,
                "portfolio_advisory_eligible":True,"portfolio_tier":"P1_BOUNDED_PRIORITY",
            }]},
        }
        scope={
            "country":"Brazil",
            "product_codes":["AO-1010"],
            "learning_overlay":{"version":"daily-acquisition-learning-overlay-v1"},
        }
        now="2026-10-07 09:00:00"
        self.conn.execute(
            """INSERT INTO discovery_source_registry(
               id,source_name,source_type,provider_type,country,entry_url,
               is_enabled,crawl_health,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,1,'healthy',?,?)""",
            (
                "SRC-BR-P1","Brazil P1","association","association_directory",
                "Brazil","https://source.example/p1",now,now,
            ),
        )
        self.conn.commit()
        calls={}
        with mock.patch.object(
            DAC,"_refresh_daily_run",
            return_value={"preview":preview,"run":{"id":"ACQ-TEST"}},
        ), mock.patch.object(
            DAC,"_supply_recovery_overlay",return_value=(supply_snapshot,plan)
        ), mock.patch.object(
            DAC,"_effective_supply_lane",
            return_value={"selected_lane":"discovery","base_lane":"discovery","applied":False},
        ), mock.patch.object(
            DAC,"select_discovery_scope",return_value=scope
        ), mock.patch.object(
            DAC.DISCOVERY_RUN,"create_run",
            side_effect=lambda conn,**kwargs: calls.update(kwargs) or {"id":"DRN-TEST"},
        ), mock.patch.object(
            DAC.DISCOVERY_WORKER,"wake",return_value=None
        ), mock.patch.object(
            DAC,"_finish",return_value=(preview,{"id":"ACQ-TEST"})
        ):
            out=DAC.run_once(limit=20)
        self.assertEqual(out["action"],"discovery_started")
        self.assertEqual(out["candidate_limit"],DAC.SPA04_SOURCE_CANDIDATE_CAP)
        self.assertEqual(calls["candidate_limit"],DAC.SPA04_SOURCE_CANDIDATE_CAP)
        self.assertEqual(calls["strategy_context"]["source_pilot"]["source_result_cap"],DAC.SOURCE_PILOT.PILOT_SOURCE_RESULT_CAP)
        self.assertEqual(calls["strategy_context"]["source_pilot"]["source_ids"],["SRC-BR-P1"])

    def test_discovery_starts_one_bounded_run_and_does_not_stack(self):
        old_wake = DAC.DISCOVERY_WORKER.wake
        calls = {"wake": 0}
        try:
            DAC.DISCOVERY_WORKER.wake = lambda: calls.__setitem__(
                "wake", calls["wake"] + 1
            )
            before = self._counts()
            first = DAC.run_once(limit=2)
            middle = self._counts()
            second = DAC.run_once(limit=2)
            after = self._counts()
        finally:
            DAC.DISCOVERY_WORKER.wake = old_wake

        self.assertEqual(first["action"], "discovery_started")
        self.assertEqual(first["candidate_limit"], 2)
        self.assertEqual(calls["wake"], 1)
        self.assertEqual(middle["discovery_runs"], before["discovery_runs"] + 1)
        row = self.conn.execute(
            """SELECT progress_json,status,created_by,acquisition_run_id
                 FROM discovery_runs WHERE id=?""",
            (first["discovery_run_id"],),
        ).fetchone()
        progress = json.loads(row["progress_json"])
        self.assertEqual(progress["candidate_limit"], 2)
        self.assertEqual(progress["strategy_context"]["version"], "daily-acquisition-learning-overlay-v1")
        self.assertFalse(progress["strategy_context"]["mutates_settings"])
        self.assertEqual(first["version"],"daily-acquisition-controller-v4")
        self.assertEqual(first["supply_recovery"]["plan"]["recovery_stage"],"R2")
        self.assertEqual(first["supply_recovery"]["overlay"]["selected_lane"],"discovery")
        self.assertTrue(progress["strategy_context"]["supply_recovery"]["web_search_only"])
        self.assertEqual(progress["strategy_context"]["supply_recovery"]["provider"],"web_search")
        self.assertTrue(first["safety"]["supply_recovery_enabled"])
        self.assertFalse(first["safety"]["supply_recovery_auto_send"])
        self.assertIn(row["status"], {"pending", "running"})
        self.assertEqual(row["created_by"], "daily_acquisition")
        self.assertTrue(row["acquisition_run_id"].startswith("ACQ-"))
        self.assertEqual(second["action"], "discovery_run_in_progress")
        self.assertEqual(after["discovery_runs"], middle["discovery_runs"])
        for table in ("customers", "tasks", "email_outbox", "whatsapp_outbox", "prospect_candidates"):
            self.assertEqual(after[table], before[table])


if __name__ == "__main__":
    unittest.main()
