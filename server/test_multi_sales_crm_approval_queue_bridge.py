"""CRM M663 approval bridge integration with isolated M664 queue and fake SMTP."""
import os,sqlite3,tempfile,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import multi_sales_crm_approval_queue_bridge as B
class Tests(unittest.TestCase):
 def setUp(self):
  t=tempfile.TemporaryDirectory();self.addCleanup(t.cleanup)
  self.spec=SimpleNamespace(slot="alex-slot",account_id="alex-account",
     owner_user_id="alex",sender="alex@example.test",
     queue_path=Path(t.name)/"queue.sqlite")
  with sqlite3.connect(self.spec.queue_path) as c:
   c.execute("""CREATE TABLE m664_offline_handoffs
     (slot TEXT,email_id TEXT PRIMARY KEY,account_id TEXT,owner_user_id TEXT,
      sender TEXT,approved_hash TEXT,send_at_beijing TEXT,state TEXT,revision INTEGER)""")
  e=patch.dict(os.environ,{"CRM_TEST_MODE":"1"});e.start();self.addCleanup(e.stop)
  self.calls=[];self.approved=True;self.sent=[]
  def verify(db,spec,email,digest,when):
   self.calls.append((str(db),spec.account_id,email,digest,when))
   return {"ok":self.approved,"account_id":spec.account_id,
      "owner_user_id":spec.owner_user_id,"email_id":email,
      "approved_hash":digest,"send_at_beijing":when}
  v=patch.object(B.HANDOFF,"verify_readonly",side_effect=verify)
  v.start();self.addCleanup(v.stop)
 def enqueue(self):
  return B.enqueue_from_crm(Path("/fictional-crm.sqlite"),self.spec,
    email_id="E1",approved_hash="a"*64,send_at_beijing="2026-11-06 09:00:00")
 def dispatch(self):
  return B.dispatch_account_due(Path("/fictional-crm.sqlite"),self.spec,
    now_due_check=lambda _:True,transport=lambda *a:self.sent.append(a) or True)
 def test_crm_verified_before_enqueue_and_before_send(self):
  self.enqueue();self.dispatch()
  self.assertEqual(len(self.calls),2);self.assertEqual(len(self.sent),1)
 def test_revocation_between_enqueue_and_send(self):
  self.enqueue();self.approved=False
  self.assertEqual(self.dispatch()[0]["state"],"blocked");self.assertEqual(self.sent,[])
 def test_identity_mismatch_blocks(self):
  self.assertFalse(B.current_approval(Path("/fake"),self.spec)(
     "iris-account","alex","E1","a"*64,"2026-11-06 09:00:00"))
 def test_verifier_exception_blocks(self):
  with patch.object(B.HANDOFF,"verify_readonly",side_effect=B.HANDOFF.HandoffProofError("revoked")):
   self.assertFalse(B.current_approval(Path("/fake"),self.spec)(
     "alex-account","alex","E1","a"*64,"2026-11-06 09:00:00"))
 def test_changed_content_hash_rejected(self):
  with patch.object(B.HANDOFF,"verify_readonly",return_value={
   "ok":True,"account_id":"alex-account","owner_user_id":"alex",
   "email_id":"E1","approved_hash":"b"*64,
   "send_at_beijing":"2026-11-06 09:00:00"}):
   self.assertFalse(B.current_approval(Path("/fake"),self.spec)(
    "alex-account","alex","E1","a"*64,"2026-11-06 09:00:00"))
 def test_no_duplicate_fake_smtp(self):
  self.enqueue();self.dispatch();self.assertEqual(self.dispatch(),[])
  self.assertEqual(len(self.sent),1)
 def test_production_disabled(self):
  with patch.dict(os.environ,{"CRM_TEST_MODE":"0"}):
   with self.assertRaises(B.SCHED.WorkflowError):self.enqueue()
if __name__=="__main__":unittest.main()
