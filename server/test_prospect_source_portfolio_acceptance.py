import unittest

import prospect_source_portfolio_acceptance as P


class SourcePortfolioAcceptanceTests(unittest.TestCase):
    def test_sparse_real_buyer_output_is_bounded_not_scaled(self):
        out=P._acceptance(
            funnel={"researched":4,"buyer_icp":2,"candidate_created":2,"contactable":2},
            health_status="healthy",run_count=1,roi_stage="insufficient_data",
        )
        self.assertEqual(out["state"],"bounded_accepted")
        self.assertTrue(out["accepted_for_bounded_runtime"])
        self.assertFalse(out["eligible_for_scaled_allocation"])

    def test_zero_buyer_after_research_is_deprioritized(self):
        out=P._acceptance(
            funnel={"researched":8,"buyer_icp":0,"candidate_created":0,"contactable":0},
            health_status="healthy",run_count=3,roi_stage="insufficient_data",
        )
        self.assertEqual(out["state"],"deprioritize")
        self.assertFalse(out["accepted_for_bounded_runtime"])

    def test_mature_roi_is_required_for_scaled_acceptance(self):
        out=P._acceptance(
            funnel={"researched":120,"buyer_icp":50,"candidate_created":40,"contactable":35},
            health_status="healthy",run_count=12,roi_stage="mature_roi",
        )
        self.assertEqual(out["state"],"production_accepted")
        self.assertTrue(out["eligible_for_scaled_allocation"])

    def test_health_hold_overrides_quality(self):
        out=P._acceptance(
            funnel={"researched":20,"buyer_icp":15,"candidate_created":10,"contactable":10},
            health_status="cooldown",run_count=5,roi_stage="mature_roi",
        )
        self.assertEqual(out["state"],"health_hold")
        self.assertFalse(out["accepted_for_bounded_runtime"])

    def test_tier_promotes_multi_candidate_efficient_source_only_to_bounded_p1(self):
        tier=P._portfolio_tier(
            acceptance={"state":"bounded_accepted","reason":"ok"},
            efficiency={"buyer_precision":1.0,"candidate_yield":0.8,"contactable_rate":0.75},
            candidates=4,researched=5,
        )
        self.assertEqual(tier["tier"],"P1_BOUNDED_PRIORITY")

    def test_tier_marks_real_but_inefficient_source_low_efficiency(self):
        tier=P._portfolio_tier(
            acceptance={"state":"bounded_accepted","reason":"ok"},
            efficiency={"buyer_precision":0.1,"candidate_yield":0.1,"contactable_rate":1.0},
            candidates=1,researched=10,
        )
        self.assertEqual(tier["tier"],"P3_LOW_EFFICIENCY")


if __name__=="__main__":
    unittest.main()
