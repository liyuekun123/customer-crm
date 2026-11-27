import os,sqlite3,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
from multi_sales_account_queue_consumer import consume_one,ConsumerError
class Tests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
  self.p=Path(self.tmp.name)/"queue.sqlite"
  with sqlite3.connect(self.p) as c:
   c.execute("""CREATE TABLE m664_offline_handoffs
   (slot TEXT,email_id TEXT UNIQUE,account_id TEXT,owner_user_id TEXT,
   sender TEXT,approved_hash TEXT,send_at_beijing TEXT,state TEXT,revision INTEGER)""")
   c.execute("INSERT INTO m664_offline_handoffs VALUES(?,?,?,?,?,?,?,?,?)",
    ("alex","EML-FICT-1","alex-account","alex","alex@example.test","a"*64,
     "2026-11-06 09:00:00","queued",1))
  self.env=patch.dict(os.environ,{"CRM_TEST_MODE":"1"});self.env.start();self.addCleanup(self.env.stop)
  self.calls=[]
 def runit(self,**overrides):
  opts=dict(account_id="alex-account",owner_user_id="alex",sender="alex@example.test",
    email_id="EML-FICT-1",approval_check=lambda *a:True,
    now_due_check=lambda t:True,
    transport=lambda *a:self.calls.append(a) or {"fake":"accepted"})
  opts.update(overrides)
  return consume_one(self.p,**opts)
 def test_approved_due_claims_and_fake_sends(self):
  r=self.runit();self.assertTrue(r["submitted"]);self.assertEqual(len(self.calls),1)
 def test_replay_never_sends(self):
  self.runit();self.assertFalse(self.runit()["submitted"]);self.assertEqual(len(self.calls),1)
 def test_wrong_account_blocked(self):
  with self.assertRaises(ConsumerError):self.runit(account_id="iris-account")
 def test_revoked_approval_blocked(self):
  with self.assertRaises(ConsumerError):self.runit(approval_check=lambda *a:False)
  self.assertFalse(self.calls)
 def test_not_due(self):
  self.assertFalse(self.runit(now_due_check=lambda t:False)["submitted"])
 def test_transport_exception_uncertain(self):
  r=self.runit(transport=lambda *a:(_ for _ in ()).throw(RuntimeError("lost ACK")))
  self.assertEqual(r["state"],"delivery_unknown")
  self.assertFalse(self.runit()["submitted"])
 def test_live_mode_denied(self):
  with patch.dict(os.environ,{"CRM_TEST_MODE":"0"}):
   with self.assertRaises(ConsumerError):self.runit()
 def test_real_sender_denied(self):
  with self.assertRaises(ConsumerError):self.runit(sender="alex@lanjingchemical.com")
if __name__=="__main__":unittest.main()
