import json
import pathlib
import sqlite3
import unittest

import db
import prospect_source_quality as Q


class SourceQualityDashboardTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript((pathlib.Path(__file__).parent / "schema.sql").read_text())
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def _source(self, source_id="SRC-VN-EXPO-WIRECABLE"):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO discovery_source_registry(
               id,source_name,source_type,provider_type,country,entry_url,access_mode,
               is_enabled,quality_tier,crawl_health,source_only,last_success_at,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,1,'A','healthy',1,?,?,?)""",
            (
                source_id, "Vietnam Wire & Cable Show", "exhibition",
                "exhibition_directory", "Vietnam", "https://expo.example/list",
                "internal_profile", now, now, now,
            ),
        )

    def test_dashboard_explains_funnel_losses_and_is_read_only(self):
        self._source()
        now = db.now_str()
        stats = {
            "SRC-VN-EXPO-WIRECABLE": {
                "source_id": "SRC-VN-EXPO-WIRECABLE",
                "source_name": "Vietnam Wire & Cable Show",
                "source_type": "exhibition",
                "country": "Vietnam",
                "source_pool_scanned": 12,
                "source_pool_selected": 2,
                "resolved_company_domains": 2,
                "prefilter_pass": 2,
                "researched": 2,
                "buyer_icp_pass": 1,
                "candidate_created": 1,
                "qualified": 0,
                "country_reject": 9,
                "supplier_peer_reject": 0,
                "nonbuyer_reject": 0,
                "product_signal_reject": 1,
                "deduped": 0,
                "identity_rejected": 0,
                "funnel_rejected": 10,
                "candidate_ids": ["PRO-Q"],
                "errors": [],
            }
        }
        self.conn.execute(
            """INSERT INTO discovery_runs(
               id,product_scope,country_scope,created_by,status,started_at,completed_at,progress_json
               ) VALUES(?,?,?,?,?,?,?,?)""",
            (
                "DRN-Q", '["AO-1010"]', '["Vietnam"]', "ds04_pilot",
                "completed", now, now, json.dumps({"source_pilot_stats": stats}),
            ),
        )
        self.conn.execute(
            """INSERT INTO prospect_candidates(
               id,discovery_run_id,company_name,country,target_country,
               country_validation_status,website,domain,company_type,buyer_fit,
               discovery_status,total_score,email,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "PRO-Q", "DRN-Q", "Vietnam Compounder", "Vietnam", "Vietnam",
                "likely", "https://compounder.example/", "compounder.example",
                "compounder", "target_buyer", "discovered", 25,
                "buyer@compounder.example", now, now,
            ),
        )
        self.conn.execute(
            """INSERT INTO prospect_evidence(
               id,candidate_id,evidence_type,source_url,source_title,raw_text,confidence,created_at
               ) VALUES(?,?,?,?,?,?,?,?)""",
            (
                "PEV-Q", "PRO-Q", "category_opportunity",
                "https://compounder.example/", "Flame Retardant",
                "PVC cable compound application", 0.6, now,
            ),
        )
        self.conn.commit()

        before = {
            t: self.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            for t in ("prospect_candidates", "customers", "email_outbox", "whatsapp_outbox")
        }
        out = Q.build_dashboard(self.conn)
        source = next(x for x in out["sources"] if x["source_id"] == "SRC-VN-EXPO-WIRECABLE")
        self.assertEqual(out["version"], "ds05-source-quality-v1")
        self.assertEqual(source["funnel"]["scanned"], 12)
        self.assertEqual(source["funnel"]["prefilter_pass"], 2)
        self.assertEqual(source["funnel"]["resolved"], 2)
        self.assertEqual(source["funnel"]["researched"], 2)
        self.assertEqual(source["funnel"]["buyer_icp"], 1)
        self.assertEqual(source["funnel"]["product_evidence"], 1)
        self.assertEqual(source["funnel"]["contactable"], 1)
        self.assertEqual(source["losses"]["country_reject"], 9)
        self.assertEqual(source["losses"]["product_signal_reject"], 1)
        self.assertEqual(source["losses"]["other_reject"], 0)
        self.assertIn("国家不匹配 9", source["explanation"])
        self.assertIn("不会增加 CRM 客户数量", source["explanation"])
        self.assertAlmostEqual(source["rates"]["prefilter_pass_rate"], 2/12, places=3)
        self.assertEqual(source["early_quality"]["status"], "insufficient_data")
        self.assertEqual(source["early_quality"]["grade"], "insufficient_data")
        self.assertEqual(source["early_quality"]["display_grade"], "insufficient data")
        self.assertEqual(source["early_quality"]["advisory"], "ranking_only")
        self.assertTrue(source["early_quality"]["ranking_only"])
        self.assertEqual(source["early_quality"]["rank"], 1)
        self.assertFalse(out["safety"]["auto_enable_disable"])

        after = {
            t: self.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            for t in before
        }
        self.assertEqual(before, after)


    def test_slo04_daily_acquisition_source_run_is_included_in_dashboard(self):
        self._source()
        now=db.now_str()
        stats={
            "SRC-VN-EXPO-WIRECABLE":{
                "source_id":"SRC-VN-EXPO-WIRECABLE",
                "source_name":"Vietnam Wire & Cable Show",
                "source_type":"exhibition",
                "country":"Vietnam",
                "source_pool_scanned":4,
                "source_pool_selected":2,
                "resolved_company_domains":2,
                "prefilter_pass":2,
                "researched":1,
                "buyer_icp_pass":1,
                "candidate_created":1,
                "qualified":0,
                "country_reject":2,
                "supplier_peer_reject":0,
                "nonbuyer_reject":0,
                "product_signal_reject":0,
                "deduped":0,
                "identity_rejected":0,
                "funnel_rejected":2,
                "candidate_ids":[],
                "errors":[],
            }
        }
        self.conn.execute(
            """INSERT INTO discovery_runs(
               id,product_scope,country_scope,created_by,status,started_at,completed_at,progress_json
               ) VALUES(?,?,?,?,?,?,?,?)""",
            (
                "DRN-SLO04",'["AO-1010"]','["Vietnam"]',"daily_acquisition",
                "completed",now,now,json.dumps({
                    "strategy_context":{
                        "supply_recovery":{"version":"slo04-supply-overlay-v1","provider":"pilot_source"}
                    },
                    "source_pilot_stats":stats,
                }),
            ),
        )
        self.conn.commit()
        out=Q.build_dashboard(self.conn)
        source=next(x for x in out["sources"] if x["source_id"]=="SRC-VN-EXPO-WIRECABLE")
        self.assertEqual(source["run_count"],1)
        self.assertEqual(source["funnel"]["scanned"],4)
        self.assertEqual(source["funnel"]["buyer_icp"],0)
        self.assertEqual(source["operational_passes"]["buyer_icp"],1)
        self.assertIn("SLO-04",out["sample_basis"])

    def test_dashboard_includes_any_enabled_registry_source(self):
        self._source("SRC-NEW")
        self.conn.commit()
        out=Q.build_dashboard(self.conn)
        ids=[x["source_id"] for x in out["sources"]]
        self.assertIn("SRC-NEW",ids)
        self.assertEqual(out["totals"]["sources"],1)

    def test_buyer_icp_funnel_counts_candidates_not_raw_passes(self):
        self._source("SRC-NEW")
        now="2026-10-06 09:00:00"
        self.conn.execute(
            """INSERT INTO discovery_runs(
               id,status,started_at,progress_json
               ) VALUES('DR-RAW','completed',?,?)""",
            (now,json.dumps({"source_pilot_stats":{"SRC-NEW":{
                "source_pool_scanned":5,"source_pool_selected":5,
                "resolved_company_domains":5,"researched":5,
                "buyer_icp_pass":5,"candidate_created":1,
                "candidate_ids":["PRO-REAL"],
            }}})),
        )
        self.conn.execute(
            """INSERT INTO prospect_candidates(
               id,company_name,normalized_name,buyer_fit,discovery_status,
               created_at,updated_at
               ) VALUES('PRO-REAL','Real Buyer','real buyer','target_buyer','discovered',?,?)""",
            (now,now),
        )
        self.conn.commit()
        out=Q.build_dashboard(self.conn)
        src=next(x for x in out["sources"] if x["source_id"]=="SRC-NEW")
        self.assertEqual(src["funnel"]["buyer_icp"],1)
        self.assertEqual(src["operational_passes"]["buyer_icp"],5)

    def test_early_quality_grades_are_only_a_b_c_when_sample_is_sufficient(self):
        losses = {"duplicate": 0}
        grade_a = Q._early_quality({
            "scanned": 10, "resolved": 10, "researched": 10,
            "buyer_icp": 10, "product_evidence": 10,
            "candidate_created": 10, "contactable": 10,
        }, losses)
        grade_b = Q._early_quality({
            "scanned": 10, "resolved": 7, "researched": 10,
            "buyer_icp": 7, "product_evidence": 7,
            "candidate_created": 10, "contactable": 7,
        }, losses)
        grade_c = Q._early_quality({
            "scanned": 10, "resolved": 4, "researched": 10,
            "buyer_icp": 4, "product_evidence": 4,
            "candidate_created": 10, "contactable": 4,
        }, losses)
        self.assertEqual(grade_a["grade"], "A")
        self.assertEqual(grade_b["grade"], "B")
        self.assertEqual(grade_c["grade"], "C")
        self.assertEqual({grade_a["advisory"], grade_b["advisory"], grade_c["advisory"]}, {"ranking_only"})
        self.assertTrue(all(x["decision_ready"] is False for x in (grade_a, grade_b, grade_c)))

    def test_legacy_run_keeps_unclassified_loss_visible(self):
        self._source()
        now = db.now_str()
        stats = {
            "SRC-VN-EXPO-WIRECABLE": {
                "fetched": 5,
                "identity_extracted": 5,
                "resolved_company_domains": 5,
                "researched": 4,
                "candidate_created": 0,
                "funnel_rejected": 4,
                "deduped": 1,
                "candidate_ids": [],
            }
        }
        self.conn.execute(
            """INSERT INTO discovery_runs(
               id,created_by,status,started_at,completed_at,progress_json
               ) VALUES('DRN-LEGACY','ds04_pilot','completed',?,?,?)""",
            (now, now, json.dumps({"source_pilot_stats": stats})),
        )
        self.conn.commit()
        source = next(
            x for x in Q.build_dashboard(self.conn)["sources"]
            if x["source_id"] == "SRC-VN-EXPO-WIRECABLE"
        )
        self.assertEqual(source["funnel"]["scanned"], 5)
        self.assertEqual(source["funnel"]["prefilter_pass"], 5)
        self.assertEqual(source["funnel"]["resolved"], 5)
        self.assertEqual(source["losses"]["other_reject"], 4)


if __name__ == "__main__":
    unittest.main()
