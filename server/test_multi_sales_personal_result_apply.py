import os,sqlite3,unittest
from unittest.mock import patch
from multi_sales_personal_result_apply import apply,PersonalApplyError
class Tests(unittest.TestCase):
 def setUp(self):
  self.c=sqlite3.connect(":memory:");self.c.row_factory=sqlite3.Row
  self.addCleanup(self.c.close)
  self.c.execute("""CREATE TABLE email_outbox(
    id TEXT PRIMARY KEY,sales_owner_user_id TEXT,mailbox_account_id TEXT,
    content_hash TEXT,approved_content_hash TEXT,status TEXT,transport_job_account_id TEXT)""")
  self.c.execute("INSERT INTO email_outbox VALUES('EML-1','usr_iris','iris','hash','hash','sending','iris')")
  self.job={"ok":True,"external_id":"EML-1","request_hash":"hash",
    "status":"sent","smtp_status":"sent","archive_status":"archived",
    "smtp_message_id":"<fictional@example.test>","sent_at":"2026-11-06 10:00:00"}
  self.receipt={"ok":True,"found":True,"email_id":"EML-1","job":self.job}
 def run_apply(self,**kwargs):
  return apply(self.c,"EML-1",self.receipt,owner_user_id="usr_iris",
    mailbox_account_id="iris",sent_verifier=lambda c,r,j:{"matches":1,"folder":"Sent","uid":"1","message_id":j["smtp_message_id"],"mailbox_account_id":"iris"},**kwargs)
 def test_disabled_by_default(self):
  with patch.dict(os.environ,{"CRM_PERSONAL_RESULT_WRITE_ENABLED":"0"}):
   with self.assertRaises(PersonalApplyError):self.run_apply()
 def test_wrong_account(self):
  with self.assertRaises(PersonalApplyError):
   apply(self.c,"EML-1",self.receipt,owner_user_id="usr_alex",
         mailbox_account_id="iris",require_enabled=False)
 def test_verified_result_reuses_existing_business_projector(self):
  with patch("multi_sales_personal_result_apply.RESULTS.apply_email_result",
             return_value={"changed":True,"status":"sent","event_id":"EVT-1"}) as projector:
   r=self.run_apply(require_enabled=False)
   self.assertEqual(r["event_id"],"EVT-1")
   projector.assert_called_once()
 def test_repeated_status_not_auto_retry(self):
  with patch("multi_sales_personal_result_apply.RESULTS.apply_email_result",
             return_value={"changed":False,"already_applied":True,"status":"sent"}):
   self.assertFalse(self.run_apply(require_enabled=False)["safe_to_auto_retry"])
 def test_unknown_never_mutates(self):
  self.job["status"]="delivery_unconfirmed"
  with patch("multi_sales_personal_result_apply.RESULTS.apply_email_result") as projector:
   r=self.run_apply(require_enabled=False)
   self.assertTrue(r["requires_manual_reconciliation"])
   projector.assert_not_called()
 def test_cancelled_conflict(self):
  self.c.execute("UPDATE email_outbox SET status='cancelled'")
  self.assertTrue(self.run_apply(require_enabled=False)["requires_manual_reconciliation"])
 def test_sent_without_independent_verifier_is_blocked(self):
  r=apply(self.c,"EML-1",self.receipt,owner_user_id="usr_iris",
    mailbox_account_id="iris",require_enabled=False)
  self.assertEqual(r["sent_verification"],"unavailable")
  self.assertFalse(r["safe_to_auto_retry"])
  self.assertEqual(self.c.execute("SELECT status FROM email_outbox").fetchone()[0],"sending")
 def test_duplicate_sent_match_is_blocked(self):
  r=apply(self.c,"EML-1",self.receipt,owner_user_id="usr_iris",
    mailbox_account_id="iris",require_enabled=False,
    sent_verifier=lambda c,row,job:{"matches":2,"folder":"Sent","uid":"1",
      "message_id":job["smtp_message_id"],"mailbox_account_id":"iris"})
  self.assertEqual(r["sent_verification"],"rejected")
 def test_other_mailbox_sent_match_is_blocked(self):
  r=apply(self.c,"EML-1",self.receipt,owner_user_id="usr_iris",
    mailbox_account_id="iris",require_enabled=False,
    sent_verifier=lambda c,row,job:{"matches":1,"folder":"Sent","uid":"1",
      "message_id":job["smtp_message_id"],"mailbox_account_id":"alex"})
  self.assertEqual(r["sent_verification"],"rejected")
 def test_sent_verifier_failure_is_not_a_retry(self):
  def broken(c,row,job):raise OSError("IMAP unavailable")
  r=apply(self.c,"EML-1",self.receipt,owner_user_id="usr_iris",
    mailbox_account_id="iris",require_enabled=False,sent_verifier=broken)
  self.assertEqual(r["sent_verification"],"rejected")
  self.assertFalse(r["safe_to_auto_retry"])
 def test_savepoint_rolls_back(self):
  def bad(c,e,j):
   c.execute("UPDATE email_outbox SET status='sent' WHERE id=?",(e,))
   raise RuntimeError("projection failed")
  with patch("multi_sales_personal_result_apply.RESULTS.apply_email_result",side_effect=bad):
   with self.assertRaises(RuntimeError):self.run_apply(require_enabled=False)
  self.assertEqual(self.c.execute("SELECT status FROM email_outbox").fetchone()[0],"sending")
if __name__=="__main__":unittest.main()
