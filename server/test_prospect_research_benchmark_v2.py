import unittest

import prospect_research_benchmark_v2 as B


def sample_rows():
    ratings = {key: 4 for key in B.RUBRIC}
    return [{"case_id": f"synthetic-{i:02d}",
             "cohort": ("simple", "stalled", "complex")[i // 5],
             "independent_reference": {"source": "human_blind_review", "ratings": ratings},
             "v2_result": {"ratings": dict(ratings), "fabricated_facts": 0,
                           "fabricated_contacts": 0, "uncited_claims": 0,
                           "identity_correct":True,"category_relevant":True,
                           "facts_total":3,"facts_with_verified_citation":3,
                           "provider_calls":1,"research_minutes":1.0,
                           "provider_cost_usd":0.05}}
            for i in range(15)]


class BenchmarkTests(unittest.TestCase):
    def test_reference_parity_acceptance(self):
        out = B.evaluate(sample_rows())
        self.assertTrue(out["passed_80_percent"])
        self.assertEqual(out["at_least_reference"], 15)
        self.assertTrue(B.strict_acceptance(sample_rows())['strict_passed'])

    def test_original_thresholds_and_missing_independent_checks(self):
        rows=sample_rows()
        rows[0]['v2_result']['facts_with_verified_citation']=2
        self.assertFalse(B.strict_acceptance(rows)['strict_passed'])
        rows[0]['v2_result']['facts_with_verified_citation']=3
        for r in rows[:3]: r['v2_result']['identity_correct']=False
        self.assertFalse(B.strict_acceptance(rows)['strict_passed'])
        del rows[0]['v2_result']['identity_correct']
        with self.assertRaises(ValueError): B.strict_acceptance(rows)

    def test_incomplete_cohort_and_fabrication_rejected(self):
        with self.assertRaises(ValueError):
            B.evaluate(sample_rows()[:-1])
        rows = sample_rows()
        rows[0]["v2_result"]["fabricated_contacts"] = 1
        with self.assertRaises(ValueError):
            B.evaluate(rows)

    def test_reference_must_have_independent_provenance(self):
        rows = sample_rows()
        rows[0]["independent_reference"]["source"] = "provider_self_score"
        with self.assertRaises(ValueError):
            B.evaluate(rows)


if __name__ == '__main__':
    unittest.main()
