import json
import pathlib
import sqlite3
import unittest
from unittest import mock

import db
import prospect_source_allocation as SA
import prospect_trade_first_acquisition as TF
import prospect_growth_readiness as GR


class StrategyProgressionTests(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(":memory:")
        self.conn.row_factory=sqlite3.Row
        self.conn.executescript((pathlib.Path(__file__).parent/"schema.sql").read_text())
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def test_ds07_locked_until_mature_and_stable(self):
        now=db.now_str()
        self.conn.execute(
            """INSERT INTO discovery_source_registry(
               id,source_name,source_type,provider_type,country,entry_url,access_mode,
               is_enabled,quality_tier,crawl_health,source_only,created_at,updated_at
               ) VALUES('SRC-X','Source X','association','association_directory','India',
                        'https://x.example/','internal_profile',1,'A','healthy',1,?,?)""",
            (now,now),
        )
        roi={"status":"insufficient_data","decision_ready":False,
             "roi_maturity":{"mature_source_count":0},
             "primary_attribution":[]}
        stability={"version":"x","status":"insufficient_or_unstable","stable_apply_candidates":[]}
        with mock.patch.object(SA.ROI,"calculate",return_value=roi), mock.patch.object(SA.OST,"calculate",return_value=stability):
            out=SA.calculate(self.conn)
        self.assertEqual(out["status"],"locked_insufficient_maturity")
        self.assertEqual(out["runtime_directions"],{})
        self.assertFalse(out["plan"][0]["allocation_advisory_ready"])
        self.assertFalse(out["safety"]["can_disable_source"])

    def test_ds07_ready_plan_is_bounded_and_runtime_off_by_default(self):
        now=db.now_str()
        self.conn.execute(
            """INSERT INTO discovery_source_registry(
               id,source_name,source_type,provider_type,country,entry_url,access_mode,
               is_enabled,quality_tier,crawl_health,source_only,created_at,updated_at
               ) VALUES('SRC-X','Source X','association','association_directory','India',
                        'https://x.example/','internal_profile',1,'A','healthy',1,?,?)""",
            (now,now),
        )
        roi={"status":"sufficient_data","decision_ready":True,
             "roi_maturity":{"mature_source_count":1},
             "primary_attribution":[{"source_key":"SRC-X","discovered":120,"qualified":35,
               "promoted":20,"replied":5,"maturity":{"stage":"mature_roi"}}]}
        stability={"version":"x","status":"stable_candidates_ready","window_count":3,
            "all_global_windows_ready":True,
            "stable_apply_candidates":[{"dimension":"source","value":"SRC-X","target":"source_allocation",
              "direction":"increase","eligible_for_apply_candidate":True,"max_change_fraction":0.20}]}
        portfolio={"version":"p","summary":{"scaled_allocation_eligible":0},"sources":[
            {"source_id":"SRC-X","portfolio_rank":1,
             "portfolio_tier":{"tier":"P1_BOUNDED_PRIORITY"},
             "acceptance":{"state":"bounded_accepted"}}
        ]}
        with mock.patch.object(SA.ROI,"calculate",return_value=roi), mock.patch.object(SA.OST,"calculate",return_value=stability), mock.patch.object(SA,"RUNTIME_ENABLED",False):
            out=SA.calculate(self.conn,portfolio=portfolio)
        self.assertEqual(out["status"],"advisory_ready")
        self.assertEqual(out["plan"][0]["change_fraction"],0.2)
        self.assertEqual(out["plan"][0]["candidate_cap_multiplier"],1.2)
        self.assertEqual(out["runtime_directions"],{})
        self.assertEqual(out["plan"][0]["portfolio_tier"],"P1_BOUNDED_PRIORITY")
        self.assertEqual(out["plan"][0]["bounded_discovery_preference"],"priority")
        self.assertTrue(out["safety"]["portfolio_tier_cannot_bypass_maturity"])

    def test_trade_first_stays_locked_without_lift(self):
        decision={
            "source_roi":{"status":"sufficient_data"},
            "trade_evidence":{"assisted_sample":8,"lift_signal":False},
            "free_source_coverage":{"comparable_primary_sources":3},
        }
        with mock.patch.object(TF.PTD,"calculate",return_value=decision):
            out=TF.calculate(self.conn)
        self.assertFalse(out["pilot_ready"])
        self.assertIsNone(out["query_plan"])
        self.assertFalse(out["safety"]["automatic_acquisition"])

    def test_trade_first_ready_still_requires_manual_start(self):
        decision={
            "source_roi":{"status":"sufficient_data"},
            "trade_evidence":{"assisted_sample":10,"lift_signal":True},
            "free_source_coverage":{"comparable_primary_sources":2},
        }
        with mock.patch.object(TF.PTD,"calculate",return_value=decision):
            out=TF.calculate(self.conn,country="India",product_code="AO-1010")
        self.assertTrue(out["pilot_ready"])
        self.assertTrue(out["query_plan"]["requires_manual_start"])
        self.assertFalse(out["safety"]["creates_candidate"])

    def test_lookalike_and_timing_locked_on_immature_sample(self):
        out=GR.calculate(self.conn)
        self.assertFalse(out["lookalike"]["ready"])
        self.assertFalse(out["timing"]["ready"])
        self.assertFalse(out["lookalike"]["expansion_enabled"])
        self.assertFalse(out["safety"]["timing_changes_hard_gates"])


if __name__=="__main__":
    unittest.main()
