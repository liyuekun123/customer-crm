"""HMAC-signed synthetic Iris 4193 receipt through real sync_one and CRM projector."""
import sqlite3,unittest
from unittest.mock import patch
import httpx
import email_result_sync as SYNC
import multi_sales_personal_job_client_m646 as CLIENT
import multi_sales_personal_job_receipt_m646 as SIGNED
from test_multi_sales_iris_mail_bridge import IrisEmailIsolationTests

KEY=b"synthetic-test-receipt-key-32bytes!"
class SignedPersonalSyncE2ETests(unittest.TestCase):
 def setUp(self):
  f=IrisEmailIsolationTests("test_bridge_never_uses_alex_and_needs_exact_current_owner_grant")
  f.setUp();self.addCleanup(f.doCleanups);self.f=f
  data,_=f.seed_approved()
  self.hash=data["content_hash"]
  self.job={"ok":True,"external_id":"EML-FICT","request_hash":self.hash,
    "status":"sent","smtp_status":"sent","archive_status":"archived",
    "smtp_message_id":"<fictional-signed@example.test>","sent_at":"2026-11-06 10:00:00"}
  f.conn.execute("UPDATE email_outbox SET status='sending' WHERE id='EML-FICT'")
  f.conn.commit()
  self.hits=[]
 def connection(self):
  c=sqlite3.connect(self.f.path);c.row_factory=sqlite3.Row;return c
 def fake_http(self,req):
  self.hits.append(req.url.path)
  if req.url.path=="/health":
   return httpx.Response(200,json={"ok":True,"company_id":"LANJING",
     "mailbox_id":SIGNED.IRIS,"account_isolated":True})
  headers={k.lower():v for k,v in req.headers.items()}
  try:
   actor,email=SIGNED.verify_headers(req.method,req.url.path,headers,key=KEY)
  except SIGNED.ReceiptAuthError:
   return httpx.Response(401,json={"ok":False})
  if not SIGNED.approved_owner(self.f.path,actor,email):
   return httpx.Response(401,json={"ok":False})
  return httpx.Response(200,json=SIGNED.clean_receipt(self.job))
 def sync(self):
  original_read=CLIENT.read
  def read(conn,actor,email_id):
   return original_read(conn,actor,email_id,
      transport=httpx.MockTransport(self.fake_http),key=KEY)
  with patch.object(SYNC,"get_conn",side_effect=self.connection),\
       patch.object(SYNC.PERSONAL_RECEIPT,"read",side_effect=read),\
       patch.dict("os.environ",{"CRM_PERSONAL_RESULT_WRITE_ENABLED":"1"}):
   return SYNC.sync_one("EML-FICT")
 def outbox(self):
  with self.connection() as c:
   return dict(c.execute("SELECT * FROM email_outbox WHERE id='EML-FICT'").fetchone())
 def test_signed_http_to_real_crm_event(self):
  result=self.sync()
  self.assertTrue(result["ok"],result)
  self.assertEqual(self.outbox()["status"],"sending")
  self.assertFalse(self.outbox()["crm_event_id"])
  self.assertEqual(result["sent_verification"],"rejected")
  self.assertIn(SIGNED.target("EML-FICT"),self.hits)
 def test_signed_replay_is_idempotent(self):
  self.sync();r=self.sync()
  self.assertFalse(r["changed"])
  self.assertEqual(self.outbox()["status"],"sending")
  with self.connection() as c:
   self.assertEqual(c.execute("SELECT COUNT(*) FROM events").fetchone()[0],0)
 def test_signed_wrong_hash_fails_closed(self):
  self.job["request_hash"]="invalid"
  r=self.sync()
  self.assertEqual(r["personal_evidence_state"],"rejected")
  self.assertEqual(self.outbox()["status"],"sending")
 def test_archive_failed_preserved(self):
  self.job.update(status="sent_archive_failed",archive_status="failed")
  r=self.sync()
  self.assertEqual(self.outbox()["status"],"sent_archive_failed")
  self.assertFalse(r["safe_to_auto_retry"])
 def test_signed_remote_rejection_preserves_state(self):
  with patch.object(SIGNED,"approved_owner",return_value=False):
   r=self.sync()
  self.assertFalse(r["ok"])
  self.assertEqual(self.outbox()["status"],"sending")
if __name__=="__main__":unittest.main()
