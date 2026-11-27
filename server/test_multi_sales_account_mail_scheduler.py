"""Two-account approval -> durable queue -> due scheduler -> fake SMTP."""
import os,sqlite3,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
from multi_sales_account_mail_scheduler import enqueue_verified,cancel_unsubmitted,dispatch_due,WorkflowError
class Tests(unittest.TestCase):
 def setUp(self):
  t=tempfile.TemporaryDirectory();self.addCleanup(t.cleanup);self.p=Path(t.name)/"q.sqlite"
  e=patch.dict(os.environ,{"CRM_TEST_MODE":"1"});e.start();self.addCleanup(e.stop)
  with sqlite3.connect(self.p) as c:
   c.execute("""CREATE TABLE m664_offline_handoffs
    (slot TEXT,email_id TEXT PRIMARY KEY,account_id TEXT,owner_user_id TEXT,
    sender TEXT,approved_hash TEXT,send_at_beijing TEXT,state TEXT,revision INTEGER)""")
  self.sent=[]
 def enqueue(self,who="alex",id="A1",when="2026-11-06 09:00:00",approval=lambda *a:True):
  return enqueue_verified(self.p,slot=who,email_id=id,account_id=who+"-account",
   owner_user_id=who,sender=who+"@example.test",approved_hash="a"*64,
   send_at_beijing=when,approval_check=approval)
 def dispatch(self,who="alex",approval=lambda *a:True,due=lambda t:True):
  return dispatch_due(self.p,account_id=who+"-account",owner_user_id=who,
   sender=who+"@example.test",approval_check=approval,now_due_check=due,
   transport=lambda *args:self.sent.append(args) or {"fake":"accepted"})
 def test_both_accounts_separate(self):
  self.enqueue();self.enqueue("iris","I1")
  self.assertEqual(len(self.dispatch("alex")),1)
  self.assertEqual(len(self.dispatch("iris")),1)
  self.assertEqual([x[0] for x in self.sent],["alex@example.test","iris@example.test"])
 def test_approval_revoked_prevents_enqueue(self):
  with self.assertRaises(WorkflowError):self.enqueue(approval=lambda *a:False)
 def test_immutable_replay(self):
  self.enqueue();self.assertFalse(self.enqueue()["new"])
 def test_changed_approved_content_rejected(self):
  self.enqueue()
  with self.assertRaises(WorkflowError):
   enqueue_verified(self.p,slot="alex",email_id="A1",account_id="alex-account",
    owner_user_id="alex",sender="alex@example.test",approved_hash="b"*64,
    send_at_beijing="2026-11-06 09:00:00",approval_check=lambda *a:True)
 def test_cancel_before_claim(self):
  self.enqueue();self.assertEqual(cancel_unsubmitted(self.p,account_id="alex-account",email_id="A1"),"cancelled")
  self.assertEqual(self.dispatch(),[])
 def test_cannot_cancel_claimed(self):
  self.enqueue();self.dispatch()
  with self.assertRaises(WorkflowError):cancel_unsubmitted(self.p,account_id="alex-account",email_id="A1")
 def test_not_due_stays_queued(self):
  self.enqueue();self.assertEqual(self.dispatch(due=lambda t:False)[0]["state"],"not_due")
  self.assertEqual(len(self.sent),0)
 def test_revoked_after_queue_blocks_send(self):
  self.enqueue();self.assertEqual(self.dispatch(approval=lambda *a:False)[0]["state"],"blocked")
  self.assertEqual(len(self.sent),0)
 def test_repeated_dispatch_never_resends(self):
  self.enqueue();self.dispatch();self.assertEqual(self.dispatch(),[]);self.assertEqual(len(self.sent),1)
 def test_cross_account_cancel_rejected(self):
  self.enqueue()
  with self.assertRaises(WorkflowError):cancel_unsubmitted(self.p,account_id="iris-account",email_id="A1")
 def test_production_disabled(self):
  with patch.dict(os.environ,{"CRM_TEST_MODE":"0"}):
   with self.assertRaises(WorkflowError):self.enqueue()
   with self.assertRaises(WorkflowError):self.dispatch()
if __name__=="__main__":unittest.main()
