import unittest

import outcome_stability_service as OSS


def recommendation(direction='increase', basis='reply_rate', value='web_alpha'):
    return {
        'dimension': 'source',
        'value': value,
        'target': 'source_allocation',
        'status': 'advisory_ready',
        'direction': direction,
        'max_change_fraction': 0.20,
        'sample': {'prospects': 40, 'contacted': 25, 'replied': 8},
        'evidence': {'basis': basis, 'reply_rate': .32, 'baseline_reply_rate': .20, 'reply_delta': .12},
        'auto_apply': False,
    }


def window(rec, ready=True):
    return {
        'advisory': {
            'global_gate': {'ready': ready},
            'recommendations': [rec],
        }
    }


class OutcomeStabilityServiceTests(unittest.TestCase):
    def test_three_windows_are_non_overlapping_and_leave_maturity_lag(self):
        rows = OSS.cohort_windows(
            as_of='2026-10-04', window_days=30, maturity_lag_days=30, windows=3
        )
        self.assertEqual(
            [(x['date_from'], x['date_to']) for x in rows],
            [
                ('2026-08-05', '2026-09-03'),
                ('2026-07-06', '2026-08-04'),
                ('2026-06-06', '2026-07-05'),
            ],
        )
        self.assertEqual(rows[0]['as_of'], '2026-10-04')
        self.assertEqual(rows[0]['maturity_lag_days'], 30)

    def test_same_reply_rate_direction_across_all_windows_becomes_apply_candidate_but_not_auto_applied(self):
        out = OSS.assess_advisory_windows([
            window(recommendation('increase')),
            window(recommendation('increase')),
            window(recommendation('increase')),
        ])
        self.assertEqual(out['status'], 'stable_candidates_ready')
        self.assertTrue(out['all_global_windows_ready'])
        self.assertEqual(len(out['stable_apply_candidates']), 1)
        item = out['stable_apply_candidates'][0]
        self.assertEqual(item['direction'], 'increase')
        self.assertTrue(item['eligible_for_apply_candidate'])
        self.assertTrue(item['reply_rate_basis_all_windows'])
        self.assertEqual(item['max_change_fraction'], .20)
        self.assertFalse(item['auto_apply'])
        self.assertFalse(out['auto_apply'])

    def test_conflicting_window_direction_fails_stability_gate(self):
        out = OSS.assess_advisory_windows([
            window(recommendation('increase')),
            window(recommendation('decrease')),
            window(recommendation('increase')),
        ])
        self.assertEqual(out['status'], 'insufficient_or_unstable')
        self.assertEqual(out['stable_apply_candidates'], [])
        item = next(x for x in out['unstable_or_insufficient'] if x['value'] == 'web_alpha')
        self.assertEqual(item['reason'], 'direction_not_stable')
        self.assertFalse(item['eligible_for_apply_candidate'])

    def test_non_reply_rate_basis_never_becomes_apply_candidate_even_when_direction_matches(self):
        out = OSS.assess_advisory_windows([
            window(recommendation('increase', 'qualification_plus_downstream')),
            window(recommendation('increase', 'qualification_plus_downstream')),
            window(recommendation('increase', 'qualification_plus_downstream')),
        ])
        self.assertEqual(out['stable_apply_candidates'], [])
        item = next(x for x in out['unstable_or_insufficient'] if x['value'] == 'web_alpha')
        self.assertEqual(item['reason'], 'not_reply_rate_based_in_all_windows')
        self.assertFalse(item['reply_rate_basis_all_windows'])

    def test_one_insufficient_global_window_blocks_every_apply_candidate(self):
        out = OSS.assess_advisory_windows([
            window(recommendation('decrease'), ready=True),
            window(recommendation('decrease'), ready=False),
            window(recommendation('decrease'), ready=True),
        ])
        self.assertFalse(out['all_global_windows_ready'])
        self.assertEqual(out['stable_apply_candidates'], [])
        item = next(x for x in out['unstable_or_insufficient'] if x['value'] == 'web_alpha')
        self.assertEqual(item['reason'], 'one_or_more_global_windows_insufficient')


if __name__ == '__main__':
    unittest.main()
