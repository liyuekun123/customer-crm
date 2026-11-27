"""Real binary attachment approval receipt through raw RFC822/4193/CRM."""
import json,uuid
from pathlib import Path
from unittest.mock import patch
from email.message import EmailMessage
from email import policy
import email_outbox_service as EOS
import multi_sales_attachment_receipt_m643 as ATTACH
from test_multi_sales_raw_rfc822_sent_e2e import RawRFC822ToCRME2E

class RealAttachmentSentE2E(RawRFC822ToCRME2E):
 def setUp(self):
  super().setUp()
  self.attachment=b"%PDF-1.7\nSynthetic approved COA\n%%EOF\n"
  self.sent_attachment=self.attachment
  self.attachment_path=(Path(self.f.dir.name)/"employees"/self.f.uid/
    uuid.uuid4().hex/"approved-coa.pdf").resolve()
  self.attachment_path.parent.mkdir(parents=True)
  self.attachment_path.write_bytes(self.attachment)
  self.root_patch=patch.object(ATTACH,"ROOT",Path(self.f.dir.name)/"employees")
  self.root_patch.start();self.addCleanup(self.root_patch.stop)
  c=self.f.conn
  c.execute("UPDATE email_outbox SET status='approved',attachments_json=? WHERE id='EML-FICT'",
    (json.dumps([str(self.attachment_path)]),))
  row=dict(c.execute("SELECT * FROM email_outbox WHERE id='EML-FICT'").fetchone())
  digest=EOS.compute_content_hash(row)
  c.execute("UPDATE email_outbox SET content_hash=?,approved_content_hash=? WHERE id='EML-FICT'",
    (digest,digest))
  c.commit()
  ATTACH.install_for_synthetic_test(c)
  ATTACH.freeze_after_human_approval(c,dict(c.execute(
    "SELECT * FROM email_outbox WHERE id='EML-FICT'").fetchone()),self.f.uid)
  c.execute("UPDATE email_outbox SET status='sending' WHERE id='EML-FICT'")
  c.commit()
  self.job["request_hash"]=digest
 def raw(self):
  if self.raw_override is not None:return self.raw_override
  row=self.outbox()
  msg=EmailMessage()
  msg["From"]=("alex@lanjingchemical.com" if self.changed_sender else "iris@lanjingchemical.com")
  msg["To"]=row["to_addr"]
  msg["Subject"]=row["subject"]
  msg["Message-ID"]=("<different@example.test>" if self.changed_message_id else self.job["smtp_message_id"])
  msg.set_content("Tampered" if self.change_body else row["body_text"])
  if row["body_html"]:msg.add_alternative(row["body_html"],subtype="html")
  msg.add_attachment(self.sent_attachment,maintype="application",subtype="pdf",
    filename=self.attachment_path.name)
  if self.change_attachment:
   msg.add_attachment(b"extra",maintype="application",subtype="pdf",filename="extra.pdf")
  return msg.as_bytes(policy=policy.SMTP)
 def test_approved_binary_sent_success(self):
  result=self.sync()
  self.assertTrue(result["ok"],result)
  self.assertEqual(self.outbox()["status"],"sent")
  self.assertTrue(self.outbox()["crm_event_id"])
 def test_same_name_same_size_changed_binary_rejected(self):
  self.sent_attachment=self.attachment.replace(b"approved",b"tampered")
  self.assertEqual(len(self.sent_attachment),len(self.attachment))
  result=self.sync()
  self.assertEqual(result["sent_verification"],"rejected")
  self.assertEqual(self.outbox()["status"],"sending")
 def test_changed_disk_file_after_approval_rejected(self):
  self.attachment_path.write_bytes(self.attachment.replace(b"approved",b"tampered"))
  result=self.sync()
  self.assertEqual(result["sent_verification"],"rejected")
 def test_unicode_body_and_html(self):
  c=self.f.conn
  c.execute("UPDATE email_outbox SET body_text=?,body_html=? WHERE id='EML-FICT'",
   ("中文报价：抗氧剂 1010，€50\n敬上", "<p>报价：抗氧剂 1010，€50</p>"))
  row=dict(c.execute("SELECT * FROM email_outbox WHERE id='EML-FICT'").fetchone())
  new_hash=EOS.compute_content_hash(row)
  c.execute("UPDATE email_outbox SET content_hash=?,approved_content_hash=? WHERE id='EML-FICT'",
    (new_hash,new_hash))
  c.execute("UPDATE personal_email_attachment_receipts SET approved_content_hash=? WHERE email_id='EML-FICT'",(new_hash,))
  c.commit()
  self.job["request_hash"]=new_hash
  result=self.sync()
  self.assertEqual(self.outbox()["status"],"sent",result)
