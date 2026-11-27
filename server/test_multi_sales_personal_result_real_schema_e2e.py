"""Real schema, real CRM result projector, fictional personal-mail receipt."""
import sqlite3,unittest
from pathlib import Path
from unittest.mock import patch
import email_outbox_service as EOS
from multi_sales_personal_result_apply import apply,PersonalApplyError

class RealSchemaPersonalApplyTests(unittest.TestCase):
 def setUp(self):
  self.c=sqlite3.connect(":memory:");self.c.row_factory=sqlite3.Row
  self.addCleanup(self.c.close)
  self.c.executescript((Path(__file__).resolve().parent/"schema.sql").read_text())
  self.c.execute("ALTER TABLE email_outbox ADD COLUMN mailbox_account_id TEXT")
  self.c.execute("ALTER TABLE email_outbox ADD COLUMN sales_owner_user_id TEXT")
  self.c.execute("ALTER TABLE email_outbox ADD COLUMN transport_job_account_id TEXT")
  self.c.execute("""INSERT INTO customers(id,name,status,created_at,updated_at)
   VALUES('CUS-FICT-P','Fictional buyer','待开发','2026-11-01 09:00:00','2026-11-01 09:00:00')""")
  self.data={"to_addr":"fictional-buyer@example.test","cc":"","subject":"Synthetic test",
    "body_text":"Synthetic test body","body_html":"","attachments_json":"[]",
    "send_at_beijing":"2026-11-06 10:00","reply_to_inbound_id":"",
    "in_reply_to":"","references_json":"[]"}
  digest=EOS.compute_content_hash(self.data)
  self.c.execute("""INSERT INTO email_outbox(
    id,customer_id,to_addr,cc,subject,body_text,body_html,attachments_json,
    send_at_beijing,status,approval_status,content_hash,approved_content_hash,
    mailbox_account_id,sales_owner_user_id,created_at,updated_at)
    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
    ("EML-FICT-P","CUS-FICT-P",self.data["to_addr"],"",self.data["subject"],
     self.data["body_text"],"", "[]",self.data["send_at_beijing"],
     "sending","approved",digest,digest,"mail_iris_fake","usr_iris_fake",
     "2026-11-01 09:00:00","2026-11-01 09:00:00"))
  self.job={"ok":True,"external_id":"EML-FICT-P","request_hash":digest,
   "status":"sent","smtp_status":"sent","archive_status":"archived",
   "smtp_message_id":"<fictional-test@example.test>","sent_at":"2026-11-06 10:00:00"}
  self.receipt={"ok":True,"found":True,"email_id":"EML-FICT-P","job":self.job}
 def apply(self):
  return apply(self.c,"EML-FICT-P",self.receipt,
    owner_user_id="usr_iris_fake",mailbox_account_id="mail_iris_fake",
    require_enabled=False,sent_verifier=lambda c,r,j:{"matches":1,"folder":"Sent","uid":"1","message_id":j["smtp_message_id"],"mailbox_account_id":"mail_iris_fake"})
 def outbox(self):
  return dict(self.c.execute("SELECT * FROM email_outbox WHERE id='EML-FICT-P'").fetchone())
 def test_real_sent_projects_outbox_and_customer_event(self):
  result=self.apply()
  self.assertEqual(result["status"],"sent")
  row=self.outbox();self.assertEqual(row["status"],"sent")
  self.assertEqual(row["archive_status"],"archived")
  self.assertEqual(row["smtp_message_id"],self.job["smtp_message_id"])
  self.assertTrue(row["crm_event_id"])
  self.assertEqual(self.c.execute("SELECT COUNT(*) FROM events WHERE id=?",
   (row["crm_event_id"],)).fetchone()[0],1)
 def test_repeat_receipt_keeps_single_event(self):
  first=self.apply();second=self.apply()
  self.assertFalse(second["changed"])
  self.assertEqual(self.c.execute("SELECT COUNT(*) FROM events WHERE id=?",
   (first["event_id"],)).fetchone()[0],1)
 def test_archive_failure_is_not_resend(self):
  self.job.update(status="sent_archive_failed",archive_status="failed")
  r=self.apply()
  self.assertEqual(self.outbox()["status"],"sent_archive_failed")
  self.assertTrue(r["needs_attention"]);self.assertFalse(r["safe_to_auto_retry"])
 def test_invalid_hash_never_projects(self):
  self.job["request_hash"]="tampered"
  with self.assertRaises(PersonalApplyError):self.apply()
  self.assertEqual(self.outbox()["status"],"sending")
 def test_cross_account_rejected(self):
  with self.assertRaises(PersonalApplyError):
   apply(self.c,"EML-FICT-P",self.receipt,
    owner_user_id="usr_alex_fake",mailbox_account_id="mail_iris_fake",
    require_enabled=False)
 def test_savepoint_rollback_real_projection(self):
  with patch("multi_sales_personal_result_apply.RESULTS._ensure_outbound_event",
    side_effect=RuntimeError("fake event failure")):
   with self.assertRaises(RuntimeError):self.apply()
  self.assertEqual(self.outbox()["status"],"sending")
  self.assertEqual(self.c.execute("SELECT COUNT(*) FROM events").fetchone()[0],0)
if __name__=="__main__":unittest.main()
