"""4193 ASGI HTTP Sent attestation → CRM sync_one with synthetic IMAP response."""
import asyncio,unittest
from types import SimpleNamespace
from unittest.mock import patch
import httpx
from starlette.responses import JSONResponse
import iris_email_bridge as IRIS
import multi_sales_sent_mime_digest as MIME
from test_multi_sales_signed_sent_crm_e2e import SignedSentToCRME2E

class PhysicalRouteSentE2E(SignedSentToCRME2E):
 def signed_search(self,conn,row,*,folder,criterion,limit,receipt_nonce):
  async def source_handler(request):
   body=await request.json()
   assert body["folder"]=="Sent"
   assert body["criterion"]==criterion
   assert body["receipt_nonce"]==receipt_nonce
   result={**self.sent,"criterion":criterion}
   return JSONResponse(result)
  outer=self
  class FakeIMAP:
   max_read_bytes=16*1024*1024
   def __enter__(self):return self
   def __exit__(self,*args):return False
   def search(self,folder,query):
    assert folder=="Sent" and query==criterion
    return ["17","18"] if outer.sent.get("total_matches")!=1 else ["17"]
   def read(self,folder,uid):
    from email.message import EmailMessage
    assert folder=="Sent" and str(uid)=="17"
    item=outer.sent["items"][0]
    msg=EmailMessage()
    for key,header in (("From","from"),("To","to"),("Cc","cc")):
     if item.get(header):msg[key]=", ".join(item[header]) if isinstance(item[header],list) else item[header]
    for key,header in (("Subject","subject"),("Message-ID","message_id"),("In-Reply-To","in_reply_to"),("References","references")):
     if item.get(header):msg[key]=item[header]
    msg.set_content("synthetic")
    return msg.as_bytes()
  source=SimpleNamespace(imap_history_search=source_handler,
                         SVC=SimpleNamespace(imap_scan_session=lambda:FakeIMAP()))
  async def request_route():
   async with httpx.AsyncClient(transport=httpx.ASGITransport(app=IRIS.app),
                                base_url="http://127.0.0.1:4193") as client:
    return await client.post("/imap/history-search",json={
     "folder":folder,"criterion":criterion,"limit":limit,
     "receipt_nonce":receipt_nonce})
  with patch.object(IRIS,"SOURCE",source),\
       patch.object(IRIS,"ATTESTATION_SEED",self.seed),\
       patch.object(IRIS,"_attestation_account_id",return_value="mail_iris_fake"),\
       patch.object(MIME,"evidence",return_value=self.sent["items"][0].get("mime_evidence")):
   response=asyncio.run(request_route())
  self.assertEqual(response.status_code,200,response.text)
  return response.json()
 def test_http_route_signs_and_crm_projects(self):
  self.test_signed_sent_projects_actual_crm_event()
 def test_http_route_rejects_modified_body(self):
  self.sent["items"][0]["mime_evidence"]["body_text_sha256"]="0"*64
  r=self.sync()
  self.assertEqual(r["sent_verification"],"rejected")
  self.assertEqual(self.outbox()["status"],"sending")
 def test_http_route_rejects_extra_attachment(self):
  self.sent["items"][0]["mime_evidence"]["attachments"]=[
    {"name":"unexpected.pdf","size":8,"sha256":"0"*64}]
  r=self.sync()
  self.assertEqual(r["sent_verification"],"rejected")
  self.assertEqual(self.outbox()["status"],"sending")
 def test_http_route_rejects_missing_mime(self):
  self.sent["items"][0].pop("mime_evidence")
  r=self.sync()
  self.assertEqual(r["sent_verification"],"rejected")
  self.assertEqual(self.outbox()["status"],"sending")
 def test_http_route_rejects_duplicate(self):
  self.sent["total_matches"]=2
  r=self.sync()
  self.assertEqual(r["sent_verification"],"rejected")
  self.assertEqual(self.outbox()["status"],"sending")
if __name__=="__main__":unittest.main()
