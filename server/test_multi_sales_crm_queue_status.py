import sqlite3,tempfile,unittest
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
from multi_sales_crm_queue_status import inspect_account_queue_readonly
class Tests(unittest.TestCase):
 def setUp(self):
  t=tempfile.TemporaryDirectory();self.addCleanup(t.cleanup);self.p=Path(t.name)/"q.sqlite"
  with sqlite3.connect(self.p) as c:
   c.execute("""CREATE TABLE m664_offline_handoffs
      (slot TEXT,email_id TEXT PRIMARY KEY,account_id TEXT,owner_user_id TEXT,
       sender TEXT,approved_hash TEXT,send_at_beijing TEXT,state TEXT,revision INTEGER)""")
   for idx,(owner,state,when) in enumerate([
      ("alex","queued","2026-11-06 08:00:00"),
      ("alex","queued","2026-11-08 08:00:00"),
      ("alex","delivery_unknown","2026-11-06 08:00:00"),
      ("iris","queued","2026-11-06 08:00:00")]):
    c.execute("INSERT INTO m664_offline_handoffs VALUES(?,?,?,?,?,?,?,?,?)",
      (owner,str(idx),owner+"-account",owner,owner+"@example.test","a"*64,when,state,1))
 def inspect(self,who="alex"):
  return inspect_account_queue_readonly(self.p,account_id=who+"-account",
   owner_user_id=who,sender=who+"@example.test",
   now=datetime(2026,11,6,12,tzinfo=ZoneInfo("Asia/Shanghai")))
 def test_account_scoped_counts(self):
  r=self.inspect();self.assertEqual(r["total"],3)
  self.assertEqual((r["queued_due"],r["queued_future"],r["uncertain"]),(1,1,1))
 def test_other_account_isolated(self):
  r=self.inspect("iris");self.assertEqual(r["total"],1);self.assertFalse(r["needs_manual_reconciliation"])
 def test_missing_queue_is_not_enrolled(self):
  self.p.unlink();self.assertEqual(self.inspect()["state"],"not_enrolled")
if __name__=="__main__":unittest.main()
