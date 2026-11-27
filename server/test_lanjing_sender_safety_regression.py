"""Isolated safety regressions; no production DB or external email."""
import unittest
from unittest.mock import patch
import email_bounce_service as B
import email_outbox_service as O

class SenderSafetyTests(unittest.TestCase):
    def test_sender_reputation_is_not_invalid_recipient(self):
        self.assertTrue(B._sender_reputation_rejection({'diagnostic':'550 Spamhaus DBL: domain is listed'}))
        self.assertTrue(B._sender_reputation_rejection({'diagnostic':'550 sender domain is listed in blacklist'}))
        self.assertTrue(B._sender_reputation_rejection({
            'status_code':'5.7.1',
            'diagnostic':'550 5.7.1 Message rejected: sender domain is    blocklisted'}))
        self.assertFalse(B._sender_reputation_rejection({'diagnostic':'550 5.1.1 user unknown'}))

    def test_parallel_approved_schedule_blocked_before_dispatch(self):
        class FakeConn:
            def execute(self, sql, params):
                assert params[0]=='CUS-TEST'
                return self
            def fetchone(self):
                return {'id':'EML-OLDER'}
        row={'id':'EML-NEW','customer_id':'CUS-TEST',
             'ai_prompt_version':'lanjing-parallel-person-v1'}
        with patch.object(O.LBC,'PUBLIC_BRAND','lanjing'):
            errors=O.company_parallel_first_touch_errors(FakeConn(),row)
        self.assertTrue(errors)
        self.assertIn('EML-OLDER',errors[0])

    def test_followup_not_blocked_by_parallel_first_touch_rule(self):
        row={'id':'EML-FOLLOW','customer_id':'CUS-TEST',
             'ai_prompt_version':'followup-v2'}
        with patch.object(O.LBC,'PUBLIC_BRAND','lanjing'):
            self.assertEqual(O.company_parallel_first_touch_errors(None,row),[])

if __name__=='__main__': unittest.main()
