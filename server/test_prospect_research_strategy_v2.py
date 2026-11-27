import unittest

import prospect_research_strategy_v2 as STRATEGY


class EvidenceStrategyTests(unittest.TestCase):
    def evidence(self, dimension, url='https://buyer.example/about'):
        return {'dimension': dimension, 'source_url': url,
                'excerpt': 'Original official company text establishing business facts.'}

    def test_dynamically_changes_source_priority_by_gap(self):
        result = STRATEGY.plan([self.evidence('identity')])
        self.assertEqual(result['decision'], 'research_more')
        self.assertEqual(result['next_sources'][0], 'official_products')
        self.assertIn('contact', result['gaps'])

    def test_stop_after_sufficient_business_evidence_even_without_contact(self):
        rows = [self.evidence(x) for x in ('identity', 'business', 'category')]
        result = STRATEGY.plan(rows)
        self.assertTrue(result['stop'])
        self.assertEqual(result['decision'], 'business_assessment_ready')
        self.assertFalse(result['outbound_authorized'])
        self.assertFalse(result['sku_purchase_proven'])

    def test_search_snippet_and_unavailable_sources_are_not_evidence(self):
        rows = [self.evidence('identity'),
                dict(self.evidence('business'), snippet_only=True),
                dict(self.evidence('category'), inaccessible=True)]
        result = STRATEGY.plan(rows)
        self.assertEqual(result['evidence_rejected'], 2)
        self.assertIn('business', result['gaps'])

    def test_complex_research_gets_larger_budget_and_still_terminates(self):
        rows = [dict(self.evidence('identity'), conflict=True)]
        result = STRATEGY.plan(rows)
        self.assertEqual(result['difficulty'], 'complex')
        self.assertEqual(result['budget']['max_search_rounds'], 7)
        final = STRATEGY.plan(rows, searches_used=7)
        self.assertEqual(final['decision'], 'needs_human_review')
        self.assertTrue(final['stop'])

    def test_blocked_source_switches_to_alternative(self):
        result = STRATEGY.plan([], blocked_sources=('official_about',))
        self.assertEqual(result['next_sources'][0], 'official_legal_footer')


if __name__ == '__main__':
    unittest.main()
