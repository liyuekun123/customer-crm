"""Isolated recipient failure policy tests, no production DB or SMTP."""
import sqlite3
import unittest
from unittest.mock import patch
import lanjing_sequential_contact_policy as P
import email_outbox_service as EOS

class SequentialPolicyTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:');self.db.row_factory=sqlite3.Row
        self.addCleanup(self.db.close)
        self.db.executescript('''CREATE TABLE contacts(id TEXT,customer_id TEXT,email TEXT);
          CREATE TABLE email_outbox(id TEXT,customer_id TEXT,to_addr TEXT,status TEXT,
            sent_at TEXT,smtp_message_id TEXT);
          CREATE TABLE email_bounces(outbox_id TEXT,recipient TEXT,status_code TEXT,
            diagnostic TEXT,match_status TEXT,bounced_at TEXT);''')
        self.db.execute("INSERT INTO contacts VALUES('CON-NEW','CUS-A','buyer@example.com')")
        self.db.execute("INSERT INTO email_outbox VALUES('EML-OLD','CUS-A','info@example.com','sent','now','mid')")
    def bounce(self,status='5.1.1',diagnostic='550 user unknown',match='applied'):
        self.db.execute('INSERT INTO email_bounces VALUES(?,?,?,?,?,?)',
                        ('EML-OLD','info@example.com',status,diagnostic,match,'now'))
    def decision(self):return P.decision(self.db,'CUS-A','CON-NEW')
    def test_silence_is_not_failure(self):
        self.assertEqual(self.decision()['reason'],'followup_required_before_rotation')
    def test_followup_then_five_workdays_allows_rotation(self):
        self.db.execute("UPDATE email_outbox SET sent_at='2026-09-01 10:00' WHERE id='EML-OLD'")
        self.db.execute("INSERT INTO email_outbox VALUES('EML-FOLLOW','CUS-A','info@example.com','sent','2026-09-10 10:00','mid2')")
        self.assertEqual(self.decision()['reason'],'no_reply_after_followup')

    def test_recent_followup_does_not_allow_rotation(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        now=datetime.now(ZoneInfo('Asia/Shanghai')).strftime('%Y-%m-%d %H:%M:%S')
        self.db.execute('UPDATE email_outbox SET sent_at=? WHERE id=\'EML-OLD\'',(now,))
        self.db.execute("INSERT INTO email_outbox VALUES('EML-FOLLOW','CUS-A','info@example.com','sent',?,'mid2')",(now,))
        self.assertEqual(self.decision()['reason'],'waiting_after_followup')

    def test_sender_domain_blacklist_never_allows_switch(self):
        self.bounce('5.7.1','Spamhaus DBL: sender domain is listed')
        self.assertFalse(self.decision()['allowed'])
    def test_generic_550_never_allows_switch(self):
        self.bounce('5.7.1','policy denied')
        self.assertFalse(self.decision()['allowed'])
    def test_unmatched_bounce_never_allows_switch(self):
        self.bounce(match='ambiguous')
        self.assertFalse(self.decision()['allowed'])
    def test_verified_mailbox_failure_allows_switch(self):
        self.bounce()
        self.assertTrue(self.decision()['allowed'])
        with patch.object(EOS.LBC,'PUBLIC_BRAND','lanjing'):
            errors=EOS.company_parallel_first_touch_errors(self.db,{
                'id':'EML-NEW','customer_id':'CUS-A','contact_id':'CON-NEW',
                'ai_prompt_version':'lanjing-sequential-contact-v1'})
        self.assertEqual(errors,[])
    def test_pending_other_contact_blocks_switch(self):
        self.bounce()
        self.db.execute("INSERT INTO email_outbox VALUES('EML-PENDING','CUS-A','sales@example.com','scheduled',NULL,NULL)")
        self.assertEqual(self.decision()['reason'],'prior_mail_pending')
    def test_same_recipient_never_switch(self):
        self.bounce()
        self.db.execute("UPDATE contacts SET email='info@example.com' WHERE id='CON-NEW'")
        self.assertFalse(self.decision()['allowed'])

if __name__=='__main__':unittest.main()
