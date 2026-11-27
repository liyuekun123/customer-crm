import unittest

import outcome_strategy_advisory as OSA


def row(value, prospects, qualified, promoted, contacted, replied, quoted=0, sampled=0, trial=0, won=0, lost=0):
    def rate(n, d):
        return round(n / d, 4) if d else None
    return {
        'value': value,
        'prospects': prospects,
        'qualified': qualified,
        'promoted': promoted,
        'contacted': contacted,
        'replied': replied,
        'quoted': quoted,
        'sampled': sampled,
        'trial': trial,
        'won': won,
        'lost': lost,
        'rates': {
            'qualification_rate': rate(qualified, prospects),
            'promotion_rate': rate(promoted, prospects),
            'contact_rate': rate(contacted, promoted),
            'reply_rate': rate(replied, contacted),
            'quote_rate': rate(quoted, contacted),
            'sample_rate': rate(sampled, contacted),
            'trial_rate': rate(trial, max(quoted, sampled)),
            'win_rate': rate(won, max(quoted, sampled, trial)),
        },
    }


class OutcomeStrategyAdvisoryTests(unittest.TestCase):
    def _snapshot(self):
        totals = row('all', 100, 50, 70, 60, 18, quoted=10, sampled=6, trial=4, won=2)
        return {
            'version': 'outcome-fact-v1',
            'totals': totals,
            'dimensions': {
                'source': [
                    row('web_alpha', 50, 30, 36, 30, 15, quoted=7, sampled=4, trial=3, won=2),
                    row('web_beta', 50, 20, 34, 30, 3, quoted=3, sampled=2, trial=1, won=0),
                ],
                'country': [
                    row('India', 50, 30, 36, 30, 15, quoted=7, sampled=4, trial=3, won=2),
                    row('Vietnam', 50, 20, 34, 30, 3, quoted=3, sampled=2, trial=1, won=0),
                ],
                'product': [row('AO-1010', 100, 50, 70, 60, 18, quoted=10, sampled=6, trial=4, won=2)],
                'application': [],
                'company_type': [],
                'contact_role': [
                    row('采购', 30, 22, 25, 30, 15, quoted=7, sampled=4, trial=2, won=1),
                    row('sales', 30, 12, 25, 30, 3, quoted=2, sampled=1, trial=0, won=0),
                ],
                'outreach_channel': [row('email', 60, 40, 50, 60, 18, quoted=10, sampled=6, trial=4, won=2)],
                'message_intent': [row('first_touch', 60, 40, 50, 60, 18, quoted=10, sampled=6, trial=4, won=2)],
            },
            'fact_count': 100,
            'read_only': True,
            'strategy_mutation_allowed': False,
        }

    def test_ready_advisory_increases_strong_source_and_decreases_weak_source_with_bounded_change(self):
        out = OSA.advise_from_snapshot(self._snapshot())
        self.assertEqual(out['status'], 'advisory_ready')
        self.assertTrue(out['global_gate']['ready'])
        sources = {
            x['value']: x for x in out['recommendations'] if x['dimension'] == 'source'
        }
        self.assertEqual(sources['web_alpha']['direction'], 'increase')
        self.assertEqual(sources['web_beta']['direction'], 'decrease')
        self.assertEqual(sources['web_alpha']['max_change_fraction'], 0.20)
        self.assertFalse(sources['web_alpha']['auto_apply'])
        self.assertGreater(sources['web_alpha']['evidence']['reply_delta'], 0)
        self.assertLess(sources['web_beta']['evidence']['reply_delta'], 0)

    def test_contact_role_can_be_advised_but_channel_and_message_intent_remain_observation_only(self):
        out = OSA.advise_from_snapshot(self._snapshot())
        roles = {
            x['value']: x for x in out['recommendations'] if x['dimension'] == 'contact_role'
        }
        self.assertEqual(roles['采购']['target'], 'contact_role_priority')
        self.assertEqual(roles['采购']['direction'], 'increase')
        self.assertEqual(roles['sales']['direction'], 'decrease')
        observations = {(x['dimension'], x['value']): x for x in out['observations']}
        self.assertEqual(observations[('outreach_channel', 'email')]['status'], 'observation_only')
        self.assertEqual(observations[('outreach_channel', 'email')]['target'], 'channel_observation_only')
        self.assertEqual(observations[('message_intent', 'first_touch')]['status'], 'observation_only')
        self.assertFalse(observations[('message_intent', 'first_touch')]['auto_apply'])

    def test_insufficient_global_or_bucket_sample_never_emits_direction(self):
        snap = self._snapshot()
        snap['totals'] = row('all', 30, 15, 20, 12, 3)
        snap['dimensions']['source'] = [row('tiny', 10, 6, 8, 5, 1)]
        out = OSA.advise_from_snapshot(snap)
        self.assertEqual(out['status'], 'insufficient_data')
        self.assertFalse(out['global_gate']['ready'])
        tiny = next(x for x in out['recommendations'] if x['dimension'] == 'source')
        self.assertEqual(tiny['status'], 'insufficient_data')
        self.assertIsNone(tiny['direction'])
        self.assertTrue(tiny['missing'])

    def test_safety_and_operational_policies_are_explicitly_locked_and_not_auto_applied(self):
        out = OSA.advise_from_snapshot(self._snapshot())
        safety = out['safety']
        self.assertTrue(safety['read_only'])
        self.assertFalse(safety['auto_apply'])
        self.assertFalse(safety['mutates_discovery_settings'])
        self.assertFalse(safety['mutates_daily_acquisition_policy'])
        self.assertFalse(safety['mutates_cadence'])
        self.assertFalse(safety['mutates_outbound_policy'])
        self.assertIn('outbound_requires_human_approval', safety['locked_controls'])
        self.assertIn('whatsapp_identity_verification', safety['locked_controls'])
        self.assertEqual(out['daily_quota_advisory']['status'], 'not_enabled')
        self.assertEqual(out['research_budget_advisory']['status'], 'observation_only')


if __name__ == '__main__':
    unittest.main()
