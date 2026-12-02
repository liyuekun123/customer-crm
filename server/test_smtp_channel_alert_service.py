"""Isolated SMTP incident tests: no network, real sender or live database."""
import tempfile
from contextlib import closing
import unittest
from pathlib import Path
from unittest.mock import patch
import db
import smtp_channel_alert_service as A
import multi_sales_step5_scheduler as S
import alert_policy as P

class AlertTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="smtp-alert-synthetic-")
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.db=self.root/"synthetic.db"
        with closing(db.get_conn(str(self.db))) as c:
            db.init_db(c);c.commit()
    def record(self,actor,account,result,now):
        A.observe(self.db,self.root,actor,account,result,now=now)
    def notice(self,account):
        with closing(db.get_conn(str(self.db))) as c:
            row=c.execute("SELECT * FROM crm_notifications WHERE dedupe_key=?",(A.PREFIX+account,)).fetchone()
            return dict(row) if row else None
    def test_consecutive_failures_per_account_and_dedupe(self):
        failure={"ok":False,"status":"delivery_unconfirmed","smtp_called":True,"error_stage":"smtp_delivery"}
        self.record("usr_alex","a",failure,100)
        self.record("usr_iris","b",failure,101)
        self.assertIsNone(self.notice("a"));self.assertIsNone(self.notice("b"))
        self.record("usr_alex","a",failure,102)
        self.assertEqual(self.notice("a")["severity"],"error")
        self.assertIn(A.KIND,P.ADMIN_P0_PUSH_KINDS)
        self.record("usr_alex","a",failure,103)
        self.assertEqual(self.notice("a")["occurrence_count"],1)
        self.record("usr_alex","a",{"status":"smtp_channel_recovered"},104)
        self.assertEqual(self.notice("a")["is_resolved"],0)
        self.record("usr_alex","a",{"smtp_accepted":True},105)
        self.assertEqual(self.notice("a")["is_resolved"],1)
        self.record("usr_alex","a",failure,106)
        self.record("usr_alex","a",failure,107)
        self.assertEqual(self.notice("a")["occurrence_count"],2)
    def test_sustained_wait_and_circuit_do_not_count_as_mail_failure(self):
        wait={"status":"smtp_channel_wait","smtp_called":False}
        self.record("usr_alex","a",wait,100)
        self.record("usr_alex","a",wait,130)
        self.assertIsNone(self.notice("a"))
        self.record("usr_alex","a",wait,160)
        self.assertIsNotNone(self.notice("a"))
        self.assertTrue(A.needs_probe(self.root,"a"))
        self.assertEqual(A._read(self.root)["a"].get("failures",0),0)
        self.record("usr_iris","b",{**wait,"circuit_open":True},161)
        self.assertIsNotNone(self.notice("b"))
        self.record("usr_alex","a",{"status":"smtp_channel_recovered"},162)
        self.assertFalse(A.needs_probe(self.root,"a"))
        self.assertEqual(self.notice("a")["is_resolved"],1)
        self.assertEqual(self.notice("b")["is_resolved"],0)
    def test_successful_auth_between_actual_failures_does_not_reset_send_streak(self):
        failure={"ok":False,"smtp_called":True,"error_stage":"smtp_connect"}
        self.record("usr_alex","a",failure,100)
        self.record("usr_alex","a",{"status":"smtp_channel_recovered"},101)
        self.assertIsNone(self.notice("a"))
        self.record("usr_alex","a",failure,102)
        self.assertEqual(self.notice("a")["occurrence_count"],1)
        self.record("usr_alex","a",{"status":"smtp_channel_recovered"},103)
        self.assertEqual(self.notice("a")["is_resolved"],1)

    def test_gate_and_archive_failures_are_not_smtp_failures(self):
        for i in range(5):
            self.record("usr_alex","a",{"ok":False,"smtp_called":False,"error_stage":"approval_changed"},100+i)
        self.assertIsNone(self.notice("a"))
        self.record("usr_alex","a",{"smtp_accepted":True,"archive_status":"failed"},106)
        self.assertIsNone(self.notice("a"))
    def test_projection_retries_after_database_lock(self):
        wait={"status":"smtp_channel_wait","circuit_open":True}
        with patch.object(A.SQL,"begin_write",side_effect=__import__("sqlite3").OperationalError("database is locked")):
            self.record("usr_alex","a",wait,100)
        self.assertIsNone(self.notice("a"))
        self.assertTrue(A._read(self.root)["a"]["active"])
        self.record("usr_alex","a",{"status":"no_due_job"},101)
        self.assertEqual(self.notice("a")["is_resolved"],0)
    def test_no_due_scheduler_keeps_probing_outage(self):
        self.record("usr_alex","a",{"status":"smtp_channel_wait","circuit_open":True},100)
        with patch.object(S,"commissioned",return_value=True),patch.object(S,"runtime_policy_current",return_value=True),patch.object(S,"identities",return_value=[("usr_alex","a")]),patch.object(S.DRAIN,"holding",return_value=False),patch.object(S.OUTBOUND,"dispatch_due",return_value={"status":"no_due_job"}),patch("time.time",return_value=200):
            from unittest.mock import Mock
            pool=Mock();pool.smtp_ready.return_value=True
            result=S.one_tick(self.db,self.root,pool)
            pool.smtp_ready.assert_called_once_with("usr_alex","a",enabled=True)
            self.assertEqual(result["claimed"],0)
        self.assertEqual(self.notice("a")["is_resolved"],1)
