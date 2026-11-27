"""Actual M663 CRM approval discovery + Beijing scheduler + fake SMTP."""
import os,sqlite3,unittest
from datetime import datetime,timedelta
from zoneinfo import ZoneInfo
from unittest.mock import patch
from test_multi_sales_m663_handoff_receipts import GenericPersonalHandoffTests
import multi_sales_crm_scheduler_adapter as A
class RealCRMDiscoverySchedulerTests(GenericPersonalHandoffTests):
 def setUp(self):
  super().setUp()
  e=patch.dict(os.environ,{"CRM_TEST_MODE":"1"});e.start();self.addCleanup(e.stop)
  self.sent=[]
  for i in range(3):
   with sqlite3.connect(self.fx.spec(i).queue_path) as c:
    c.execute("""CREATE TABLE IF NOT EXISTS m664_offline_handoffs
      (slot TEXT,email_id TEXT PRIMARY KEY,account_id TEXT,owner_user_id TEXT,
       sender TEXT,approved_hash TEXT,send_at_beijing TEXT,state TEXT,revision INTEGER)""")
 def test_three_accounts_discover_real_approvals(self):
  for i in range(3):
   r=A.discover_approved_readonly(self.db,self.fx.spec(i))
   self.assertEqual([x["email_id"] for x in r],[self.eid(i)])
 def test_due_clock_timezone(self):
  when="2026-11-06 10:00:00"
  self.assertFalse(A.due_in_beijing(when,now=datetime(2026,11,6,1,59,tzinfo=ZoneInfo("UTC"))))
  self.assertTrue(A.due_in_beijing(when,now=datetime(2026,11,6,2,0,tzinfo=ZoneInfo("UTC"))))
 def test_future_schedule_stays_queued(self):
  spec=self.fx.spec(0)
  r=A.tick_test_only(self.db,spec,now=datetime(2026,11,6,tzinfo=ZoneInfo("Asia/Shanghai")),
     transport=lambda *args:self.sent.append(args))
  self.assertEqual(len(r["queued"]),1)
  self.assertEqual(r["dispatch"][0]["state"],"not_due")
  self.assertFalse(self.sent)
 def test_due_schedule_fake_transport_and_no_duplicate(self):
  spec=self.fx.spec(1)
  future=datetime.strptime(self.when,"%Y-%m-%d %H:%M:%S").replace(tzinfo=ZoneInfo("Asia/Shanghai"))+timedelta(minutes=1)
  kw=dict(now=future,transport=lambda *args:self.sent.append(args) or True)
  self.assertTrue(A.tick_test_only(self.db,spec,**kw)["dispatch"][0]["submitted"])
  self.assertFalse(A.tick_test_only(self.db,spec,**kw)["dispatch"])
  self.assertEqual(len(self.sent),1)
 def test_revoked_approval_disappears_from_discovery(self):
  self.conn.execute("UPDATE email_outbox SET approval_status='revoked' WHERE id=?",(self.eid(0),))
  self.conn.commit()
  self.assertEqual(A.discover_approved_readonly(self.db,self.fx.spec(0)),[])
 def test_mutated_body_filtered_by_actual_verifier(self):
  self.conn.execute("UPDATE email_outbox SET body_text='tamper' WHERE id=?",(self.eid(1),))
  self.conn.commit()
  self.assertEqual(A.discover_approved_readonly(self.db,self.fx.spec(1)),[])
 def test_invalid_schedule_fails_closed(self):
  for value in ("bad","2026-02-30 10:00:00","2026-11-06T10:00:00",None):
   self.assertFalse(A.due_in_beijing(value))
 def test_production_tick_blocked(self):
  with patch.dict(os.environ,{"CRM_TEST_MODE":"0"}):
   with self.assertRaises(A.SchedulerAdapterError):
    A.tick_test_only(self.db,self.fx.spec(0),transport=lambda *a:None)
if __name__=="__main__":unittest.main()
