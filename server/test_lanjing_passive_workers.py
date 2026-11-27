import unittest
from unittest.mock import patch
import app


class PassiveWorkers(unittest.TestCase):
    def test_passive_worker_not_false_conflict_when_orchestrator_disabled(self):
        import daily_acquisition_service as service
        passive = {'background_enabled':False, 'background_running':False,
                   'legacy_workers':{'conflict_free':False}}
        self.assertTrue(service._system_health(passive)['healthy'])
        concurrent = {**passive, 'background_enabled':True, 'background_running':True}
        self.assertIn('legacy_worker_conflict', service._system_health(concurrent)['reasons'])

    def test_cutover_starts_only_inbound_workers(self):
        with patch.object(app.EMAIL_REPLY_SYNC, 'start') as replies, \
             patch.object(app.EMAIL_BOUNCE_SYNC, 'start') as bounces, \
             patch.object(app.WEBSITE_INQUIRY_SYNC, 'start') as website, \
             patch.object(app.EMAIL_AI_SYNC, 'start') as ai, \
             patch.object(app.EMAIL_AI_SYNC, 'lanjing_inbound_authorized', return_value=False), \
             patch.object(app.ORCHESTRATOR, 'start') as orchestrator, \
             patch.object(app.EMAIL_SYNC, 'start') as outbound:
            app._start_cutover_passive_workers()
        replies.assert_called_once_with(); bounces.assert_called_once_with(); website.assert_called_once_with()
        ai.assert_not_called(); orchestrator.assert_not_called(); outbound.assert_not_called()

    def test_explicit_inbound_ai_does_not_start_outbound_workers(self):
        with patch.object(app.EMAIL_REPLY_SYNC, 'start'), \
             patch.object(app.EMAIL_BOUNCE_SYNC, 'start'), \
             patch.object(app.WEBSITE_INQUIRY_SYNC, 'start'), \
             patch.object(app.EMAIL_AI_SYNC, 'lanjing_inbound_authorized', return_value=True), \
             patch.object(app.EMAIL_AI_SYNC, 'start') as ai, \
             patch.object(app.ORCHESTRATOR, 'start') as orchestrator, \
             patch.object(app.EMAIL_SYNC, 'start') as outbound:
            app._start_cutover_passive_workers()
        ai.assert_called_once_with(); orchestrator.assert_not_called(); outbound.assert_not_called()
