"""D15 V3 'research first' is a decision, not a failed Provider call.

Only synthetic provider outputs/SQLite; no live customer, network or send.
"""
import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import patch
import db
import ai_writing_correspondence_adapter as ADAPTER
import ai_sales_draft_service as SALES
import task_work_service as TASKS
import email_followup_service as FOLLOWUP


class D15ProviderDecisionTests(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(':memory:')
        self.conn.row_factory=sqlite3.Row
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        self.conn.execute("INSERT INTO customers(id,name,owner_user_id) "
                          "VALUES('CUS-D15-SYN','Synthetic Company','usr_alex')")
        self.conn.commit()

    def _generate(self,result):
        context=SimpleNamespace(context_hash='synthetic-context',
                                stage_requirements={})
        def fake_writer(c,*,provider,guidance=''):
            payload=provider({'test_payload':True})
            if not payload.get('suggested_body'):
                raise SALES.WriterError('Provider did not return draft body')
            return SimpleNamespace(subject=payload['suggested_subject'],
                                   body=payload['suggested_body'],
                                   selected_products=[],writing_decision={})
        trace={}
        with patch.object(ADAPTER.FLAGS,'mode',return_value='v3'),\
             patch.object(ADAPTER.CONTEXT,'build',return_value=context),\
             patch.object(ADAPTER.SALES,'write',side_effect=fake_writer),\
             patch('ai_writing_input_projection.merge_legacy',
                   side_effect=lambda data,history,lane:data),\
             patch('ai_writing_input_projection.json_bytes',return_value=123),\
             patch('email_engagement_service.ai_context',
                   return_value={'open_signal_count':0,'link_interest':False}):
            output=ADAPTER.generate(self.conn,'CUS-D15-SYN',None,{},
                    lane='followup',legacy_provider=lambda _:dict(result),trace=trace)
        return output,trace

    def test_explicit_research_first_with_no_body_is_valid_non_send_decision(self):
        model={'followup_decision':'research_first',
               'decision_reason':'Multiple unanswered procurement referrals; verify buyer',
               'suggested_subject':'Re: Synthetic supply','suggested_body':'',
               'risk_flags':[]}
        output,trace=self._generate(model)
        self.assertEqual(output['followup_decision'],'research_first')
        self.assertFalse(output['suggested_body'])
        self.assertEqual(trace['three_layer_no_draft_decision'],'research_first')
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM email_outbox').fetchone()[0],0)

    def test_empty_send_candidate_remains_a_shape_error(self):
        with self.assertRaises(SALES.WriterError):
            self._generate({'followup_decision':'send_candidate',
                'decision_reason':'','suggested_subject':'Re: Synthetic',
                'suggested_body':''})

    def test_shape_error_escalates_without_30m_2h_24h_repeat(self):
        with patch.object(FOLLOWUP,'generate_for_task',
             side_effect=FOLLOWUP.EmailFollowupError('Provider did not return draft body')):
            result=TASKS._generate_followup_draft(self.conn,'TSK-D15-SYN')
        self.assertEqual(result['failure_kind'],'provider_shape')
        self.assertTrue(result['requires_human'])
        self.assertTrue(result['provider_failure_persisted'])
        self.assertFalse(result['created_draft'])
        self.assertIsNone(result['outbox_id'])

