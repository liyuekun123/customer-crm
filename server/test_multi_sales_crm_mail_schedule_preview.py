import sqlite3,unittest
from datetime import datetime
from zoneinfo import ZoneInfo
from multi_sales_crm_mail_schedule_preview import preview
class Tests(unittest.TestCase):
 def setUp(self):
  self.db=sqlite3.connect(":memory:")
  self.addCleanup(self.db.close)
  self.db.executescript("""
   CREATE TABLE crm_users(id TEXT,status TEXT);
   CREATE TABLE channel_accounts(id TEXT,company_id TEXT,channel TEXT);
   CREATE TABLE user_channel_bindings(account_id TEXT,user_id TEXT,active INTEGER,permission TEXT);
   CREATE TABLE email_outbox(id TEXT,mailbox_account_id TEXT,sales_owner_user_id TEXT,
     status TEXT,approval_status TEXT,send_at_beijing TEXT,approved_content_hash TEXT,content_hash TEXT);
   CREATE TABLE personal_email_handoff_intents(email_id TEXT,state TEXT,remote_msgid TEXT,
     approved_content_hash TEXT,send_at_beijing TEXT);
   INSERT INTO crm_users VALUES('alex','active'),('iris','active');
   INSERT INTO channel_accounts VALUES('a','LANJING','email'),('i','LANJING','email');
   INSERT INTO user_channel_bindings VALUES('a','alex',1,'owner'),('i','iris',1,'owner');
   INSERT INTO email_outbox VALUES('E1','a','alex','approved','approved',
    '2026-11-06 09:00:00','hash','hash');
   INSERT INTO personal_email_handoff_intents VALUES('E1','in_flight',NULL,'hash','2026-11-06 09:00:00');
   INSERT INTO email_outbox VALUES('E2','i','iris','approved','approved',
    '2026-11-06 09:00:00','hash','hash');
   INSERT INTO personal_email_handoff_intents VALUES('E2','in_flight',NULL,'hash','2026-11-06 09:00:00');
  """)
 def get(self,actor="alex",account="a"):
  return preview(self.db,actor=actor,account_id=account,
    now=datetime(2026,11,6,12,tzinfo=ZoneInfo("Asia/Shanghai")))
 def test_owner_due_count(self):
  r=self.get();self.assertEqual(r["due_candidates"],1);self.assertFalse(r["ready_to_send"])
 def test_other_mailbox_forbidden(self):
  with self.assertRaises(PermissionError):self.get("alex","i")
 def test_revoked_approval_blocked(self):
  self.db.execute("UPDATE email_outbox SET approval_status='revoked' WHERE id='E1'")
  self.assertEqual(self.get()["blocked_or_unverified"],1)
 def test_future_time(self):
  self.db.execute("UPDATE email_outbox SET send_at_beijing='2026-11-09 09:00:00' WHERE id='E1'")
  self.db.execute("UPDATE personal_email_handoff_intents SET send_at_beijing='2026-11-09 09:00:00' WHERE email_id='E1'")
  self.assertEqual(self.get()["future_candidates"],1)
 def test_uncertain_delivery(self):
  self.db.execute("UPDATE email_outbox SET status='delivery_unconfirmed' WHERE id='E1'")
  self.assertEqual(self.get()["uncertain_delivery"],1)
 def test_no_mutation(self):
  before=self.db.total_changes;self.get();self.assertEqual(self.db.total_changes,before)
if __name__=="__main__":unittest.main()
