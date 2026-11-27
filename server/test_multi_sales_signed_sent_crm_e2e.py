"""Signed synthetic Sent response through actual sync_one CRM write."""
import json,os,unittest
import multi_sales_sent_mime_digest as MIME
from pathlib import Path
from unittest.mock import patch
import multi_sales_sent_attestation as SIGN
import multi_sales_imap_attestation_m710 as ATTEST
import multi_sales_personal_sent_verifier as VERIFY
from test_multi_sales_signed_receipt_sync_e2e import SignedPersonalSyncE2ETests

class SignedSentToCRME2E(SignedPersonalSyncE2ETests):
 def setUp(self):
  super().setUp()
  self.seed=ATTEST.Ed25519PrivateKey.generate().private_bytes(
   encoding=ATTEST.serialization.Encoding.Raw,
   format=ATTEST.serialization.PrivateFormat.Raw,
   encryption_algorithm=ATTEST.serialization.NoEncryption())
  self.public=ATTEST.public_key_b64(self.seed)
  self.pin=Path(self.f.dir.name)/"pins.json"
  self.pin.write_text(json.dumps({"version":ATTEST.VERSION,
   "required_accounts":["mail_iris_fake"],
   "accounts":{"mail_iris_fake":self.public}}))
  self.sent={"ok":True,"status":"history_search","folder":"Sent",
   "total_matches":1,"returned":1,"truncated":False,
   "criterion":'HEADER Message-ID "'+self.job["smtp_message_id"]+'"',"items":[{
   "folder":"Sent","uid":"17","message_id":self.job["smtp_message_id"],
   "from":"Iris <iris@lanjingchemical.com>","to":"buyer@example.test",
   "cc":"","subject":"Fictional quote","in_reply_to":"","references":"",
   "mime_evidence":MIME.approved_evidence({"body_text":"Hello\nBest regards, Iris","body_html":"<div>Hello</div>"},[])}]}
 def signed_search(self,conn,row,*,folder,criterion,limit,receipt_nonce):
  return SIGN.sign(self.sent,private_seed=self.seed,
   account_id="mail_iris_fake",mailbox_id="iris@lanjingchemical.com",
   nonce=receipt_nonce,criterion=criterion)
 def sync(self):
  with patch.object(VERIFY.DISPATCH,"history_search",side_effect=self.signed_search),\
       patch.dict(os.environ,{"CRM_IMAP_ATTESTATION_PIN_FILE":str(self.pin)}):
   return super().sync()
 def test_signed_http_to_real_crm_event(self):
  self.test_signed_sent_projects_actual_crm_event()
 def test_signed_replay_is_idempotent(self):
  self.test_signed_sent_replay_idempotent()
 def test_signed_sent_projects_actual_crm_event(self):
  r=self.sync()
  self.assertTrue(r["ok"],r)
  self.assertEqual(self.outbox()["status"],"sent")
  self.assertEqual(self.outbox()["archive_status"],"archived")
  self.assertTrue(self.outbox()["crm_event_id"])
  with self.connection() as c:
   self.assertEqual(c.execute("SELECT COUNT(*) FROM events WHERE id=?",
     (self.outbox()["crm_event_id"],)).fetchone()[0],1)
 def test_signed_sent_replay_idempotent(self):
  self.sync();r=self.sync()
  self.assertFalse(r["changed"])
  with self.connection() as c:
   self.assertEqual(c.execute("SELECT COUNT(*) FROM events WHERE id=?",
     (self.outbox()["crm_event_id"],)).fetchone()[0],1)
 def test_duplicate_sent_does_not_project(self):
  self.sent["total_matches"]=2
  r=self.sync()
  self.assertEqual(r["sent_verification"],"rejected")
  self.assertEqual(self.outbox()["status"],"sending")
 def test_other_sender_does_not_project(self):
  self.sent["items"][0]["from"]="alex@lanjingchemical.com"
  r=self.sync()
  self.assertEqual(r["sent_verification"],"rejected")
  self.assertEqual(self.outbox()["status"],"sending")
 def test_wrong_public_key_does_not_project(self):
  self.pin.write_text(json.dumps({"version":ATTEST.VERSION,
   "required_accounts":["mail_iris_fake"],
   "accounts":{"mail_iris_fake":ATTEST.public_key_b64(
    ATTEST.Ed25519PrivateKey.generate().private_bytes(
     encoding=ATTEST.serialization.Encoding.Raw,
     format=ATTEST.serialization.PrivateFormat.Raw,
     encryption_algorithm=ATTEST.serialization.NoEncryption()))}}))
  r=self.sync()
  self.assertEqual(r["sent_verification"],"rejected")
  self.assertEqual(self.outbox()["status"],"sending")
if __name__=="__main__":unittest.main()
