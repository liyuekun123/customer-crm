import unittest
from multi_sales_personal_result_gate import verified_personal_result,PersonalResultError
class Tests(unittest.TestCase):
 def setUp(self):
  self.row={"id":"EML-T1","mailbox_account_id":"iris","sales_owner_user_id":"usr_iris",
            "content_hash":"abc","approved_content_hash":"abc","transport_job_account_id":"iris"}
  self.job={"ok":True,"external_id":"EML-T1","request_hash":"abc","status":"sent",
            "smtp_status":"sent","archive_status":"archived",
            "smtp_message_id":"<test@example.test>","sent_at":"2026-11-06 10:00:00"}
  self.receipt={"ok":True,"found":True,"email_id":"EML-T1","job":self.job}
 def check(self):
  return verified_personal_result(self.row,self.receipt)
 def test_strong_sent(self):self.assertEqual(self.check()["status"],"sent")
 def test_archive_failed(self):
  self.job.update(status="sent_archive_failed",archive_status="failed")
  self.assertEqual(self.check()["status"],"sent_archive_failed")
 def test_missing_smtp_id(self):
  self.job["smtp_message_id"]=None
  with self.assertRaises(PersonalResultError):self.check()
 def test_unarchived_not_sent(self):
  self.job["archive_status"]="pending"
  with self.assertRaises(PersonalResultError):self.check()
 def test_foreign_job(self):
  self.job["external_id"]="EML-OTHER"
  with self.assertRaises(PersonalResultError):self.check()
 def test_hash_changed(self):
  self.job["request_hash"]="wrong"
  with self.assertRaises(PersonalResultError):self.check()
 def test_wrong_account(self):
  self.row["transport_job_account_id"]="alex"
  with self.assertRaises(PersonalResultError):self.check()
 def test_not_found(self):
  self.receipt["found"]=False
  with self.assertRaises(PersonalResultError):self.check()
 def test_uncertain_preserved(self):
  self.job["status"]="delivery_unconfirmed"
  self.assertEqual(self.check()["status"],"delivery_unconfirmed")
 def test_contradictory_failure(self):
  self.job["status"]="failed"
  with self.assertRaises(PersonalResultError):self.check()
if __name__=="__main__":unittest.main()
