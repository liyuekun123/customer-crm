import unittest

import prospect_source_portfolio_advisory as A


class SourcePortfolioAdvisoryTests(unittest.TestCase):
    def _health(self):
        return {
            "version":"source-recovery-health-v1",
            "web_search_fallback_available":True,
            "sources":[
                {"source_id":"SRC-P2","eligible_now":True,"last_attempt_at":"2026-10-01"},
                {"source_id":"SRC-P4","eligible_now":True,"last_attempt_at":"2026-09-01"},
                {"source_id":"SRC-P1","eligible_now":True,"last_attempt_at":"2026-10-06"},
                {"source_id":"SRC-CD","eligible_now":False,"status":"cooldown","last_attempt_at":"2026-10-07"},
            ],
        }

    def _portfolio(self):
        return {
            "version":"portfolio-v1",
            "sources":[
                {"source_id":"SRC-P1","portfolio_rank":1,"portfolio_tier":{"tier":"P1_BOUNDED_PRIORITY"},"acceptance":{"state":"bounded_accepted"}},
                {"source_id":"SRC-P2","portfolio_rank":2,"portfolio_tier":{"tier":"P2_BOUNDED_STANDARD"},"acceptance":{"state":"bounded_accepted"}},
                {"source_id":"SRC-P4","portfolio_rank":4,"portfolio_tier":{"tier":"P4_DEPRIORITIZE"},"acceptance":{"state":"deprioritize"}},
                {"source_id":"SRC-CD","portfolio_rank":3,"portfolio_tier":{"tier":"P1_BOUNDED_PRIORITY"},"acceptance":{"state":"bounded_accepted"}},
            ],
        }

    def test_p1_precedes_p2_and_p4_is_skipped(self):
        out=A.apply(self._health(),self._portfolio())
        self.assertEqual(out["selected_source_id"],"SRC-P1")
        self.assertEqual(out["ordered_source_ids"],["SRC-P1","SRC-P2"])
        self.assertEqual(out["portfolio_skipped_source_ids"],["SRC-P4"])
        self.assertFalse(out["safety"]["mutates_registry"])

    def test_cooldown_still_overrides_high_portfolio_tier(self):
        out=A.apply(self._health(),self._portfolio())
        item=next(x for x in out["sources"] if x["source_id"]=="SRC-CD")
        self.assertFalse(item["portfolio_advisory_eligible"])
        self.assertNotIn("SRC-CD",out["ordered_source_ids"])

    def test_only_p4_sources_yields_no_selected_source_but_preserves_fallback(self):
        health={
            "version":"source-recovery-health-v1",
            "web_search_fallback_available":True,
            "sources":[{"source_id":"SRC-P4","eligible_now":True,"status":"healthy"}],
        }
        portfolio={
            "version":"portfolio-v1",
            "sources":[
                {"source_id":"SRC-P4","portfolio_rank":1,
                 "portfolio_tier":{"tier":"P4_DEPRIORITIZE"},
                 "acceptance":{"state":"deprioritize"}}
            ],
        }
        out=A.apply(health,portfolio)
        self.assertIsNone(out["selected_source_id"])
        self.assertEqual(out["ordered_source_ids"],[])
        self.assertTrue(out["web_search_fallback_available"])


if __name__=="__main__":
    unittest.main()
