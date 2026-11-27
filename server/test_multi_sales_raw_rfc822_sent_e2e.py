"""Real RFC822 bytes through fake IMAP, 4193 ASGI, Ed25519 and CRM SQLite."""
import asyncio
from email.message import EmailMessage
from email import policy
from types import SimpleNamespace
from unittest.mock import patch
import httpx
from starlette.responses import JSONResponse
import iris_email_bridge as IRIS
import multi_sales_sent_mime_digest as MIME
from test_multi_sales_signed_sent_crm_e2e import SignedSentToCRME2E

class RawRFC822ToCRME2E(SignedSentToCRME2E):
 def setUp(self):
  super().setUp()
  self.change_body=False
  self.change_attachment=False
  self.raw_override=None
  self.search_uids=["17"]
  self.changed_message_id=False
  self.changed_sender=False
 def raw(self):
  if self.raw_override is not None:return self.raw_override
  row=self.outbox()
  msg=EmailMessage()
  msg["From"]=("alex@lanjingchemical.com" if self.changed_sender else "iris@lanjingchemical.com")
  msg["To"]=row["to_addr"]
  msg["Subject"]=row["subject"]
  msg["Message-ID"]=("<different@example.test>" if self.changed_message_id else self.job["smtp_message_id"])
  msg.set_content(("Tampered" if self.change_body else row["body_text"]))
  if row["body_html"]:msg.add_alternative(row["body_html"],subtype="html")
  if self.change_attachment:
   msg.add_attachment(b"changed",maintype="application",subtype="pdf",filename="extra.pdf")
  return msg.as_bytes(policy=policy.SMTP)
 def signed_search(self,conn,row,*,folder,criterion,limit,receipt_nonce):
  async def handler(request):
   return JSONResponse({**self.sent,"criterion":criterion})
  outer=self
  class FakeIMAP:
   max_read_bytes=MIME.MAX_MIME_BYTES
   def __enter__(self):return self
   def __exit__(self,*args):return False
   def search(self,folder,query):
    assert folder=="Sent" and query==criterion
    return outer.search_uids
   def read(self,folder,uid):
    assert folder=="Sent" and str(uid)=="17"
    return outer.raw()
  source=SimpleNamespace(imap_history_search=handler,
      SVC=SimpleNamespace(imap_scan_session=lambda:FakeIMAP()))
  async def call():
   async with httpx.AsyncClient(transport=httpx.ASGITransport(app=IRIS.app),
       base_url="http://127.0.0.1:4193") as client:
    return await client.post("/imap/history-search",json={
      "folder":folder,"criterion":criterion,"limit":limit,"receipt_nonce":receipt_nonce})
  with patch.object(IRIS,"SOURCE",source),\
       patch.object(IRIS,"ATTESTATION_SEED",self.seed),\
       patch.object(IRIS,"_attestation_account_id",return_value="mail_iris_fake"):
   response=asyncio.run(call())
  if response.status_code!=200:return response.json()
  return response.json()
 def test_duplicate_sent_does_not_project(self):
  self.search_uids=["17","18"]
  r=self.sync()
  self.assertNotEqual(self.outbox()["status"],"sent")
 def test_other_sender_does_not_project(self):
  self.changed_sender=True
  r=self.sync()
  self.assertNotEqual(self.outbox()["status"],"sent")
 def test_uid_reused_after_initial_search_rejected(self):
  self.search_uids=["18"]
  result=self.sync()
  self.assertEqual(result["sent_verification"],"rejected")
  self.assertEqual(self.outbox()["status"],"sending")
 def test_uid_missing_after_initial_search_rejected(self):
  self.search_uids=[]
  result=self.sync()
  self.assertEqual(result["sent_verification"],"rejected")
 def test_duplicate_uid_match_after_initial_search_rejected(self):
  self.search_uids=["17","18"]
  result=self.sync()
  self.assertEqual(result["sent_verification"],"rejected")
 def test_same_uid_different_message_id_rejected(self):
  self.changed_message_id=True
  result=self.sync()
  self.assertEqual(result["sent_verification"],"rejected")
  self.assertEqual(self.outbox()["status"],"sending")
 def test_real_rfc822_success(self):
  self.test_signed_sent_projects_actual_crm_event()
 def test_real_rfc822_modified_body_rejected(self):
  self.change_body=True
  r=self.sync()
  self.assertEqual(r["sent_verification"],"rejected")
  self.assertEqual(self.outbox()["status"],"sending")
 def test_real_rfc822_added_attachment_rejected(self):
  self.change_attachment=True
  r=self.sync()
  self.assertEqual(r["sent_verification"],"rejected")
 def test_real_rfc822_oversized_rejected(self):
  self.raw_override=b"x"*(MIME.MAX_MIME_BYTES+1)
  r=self.sync()
  self.assertEqual(r["sent_verification"],"rejected")
 def test_real_rfc822_missing_rejected(self):
  self.raw_override=b""
  r=self.sync()
  self.assertEqual(r["sent_verification"],"rejected")
