"""M716: synthetic maintenance hold prevents new leases before CRM restart."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import multi_sales_inbound_worker as WORK
import test_lanjing_native_employee_inbox as BASE


class InboundReleaseHoldTests(unittest.TestCase):
    def setUp(self):
        fixture=BASE.NativeAccountIngestTests(
            "test_native_only_commissioned_account_is_polled")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture=fixture
        temp=tempfile.TemporaryDirectory(prefix="m716_hold_test_")
        self.addCleanup(temp.cleanup)
        self.marker=Path(temp.name)/"maintenance_marker"
        marker=patch.object(WORK,"_MAINTENANCE_HOLD",self.marker)
        marker.start();self.addCleanup(marker.stop)

    def test_paused_tick_and_direct_worker_cannot_acquire_new_lease(self):
        self.marker.write_text("synthetic-maintenance-hold")
        self.assertTrue(WORK.maintenance_hold_active())
        reply=self.fixture.source.reply("b",uid="11",message="hold-test")
        t=self.fixture.source.transport({"b":[reply]})
        self.assertEqual(WORK.tick(conn_factory=self.fixture.conn,transport=t),[])
        run=WORK.run_one(
            owner_user_id="usr_b",account_id="mail_b",stream="replies",
            conn_factory=self.fixture.conn,transport=t)
        self.assertEqual(run["status"],"inbound_maintenance_hold")
        with self.fixture.conn() as conn:
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM email_account_sync_leases").fetchone()[0],0)
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM email_account_sync_cursors").fetchone()[0],0)
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM email_inbound").fetchone()[0],0)

    def test_guard_rechecks_after_run_one_but_before_lease_commit(self):
        original=WORK.maintenance_hold_active
        calls=[False,True]
        with patch.object(WORK,"maintenance_hold_active",
                          side_effect=lambda: calls.pop(0) if calls else True):
            result=WORK.run_one(
                owner_user_id="usr_b",account_id="mail_b",stream="replies",
                conn_factory=self.fixture.conn)
        self.assertEqual(result["status"],"inbound_maintenance_hold",result)
        with self.fixture.conn() as conn:
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM email_account_sync_leases").fetchone()[0],0)

    def test_removing_hold_resumes_existing_normal_signed_inbound_path(self):
        self.marker.write_text("synthetic-maintenance-hold")
        self.assertEqual(WORK.tick(conn_factory=self.fixture.conn),[])
        self.marker.unlink()
        t=self.fixture.source.transport({
            "b":[self.fixture.source.reply("b",message="post-release")]})
        result=WORK.tick(conn_factory=self.fixture.conn,transport=t)
        self.assertEqual(len(result),1)
        self.assertTrue(result[0]["ok"],result)
        self.assertEqual(result[0]["applied"],1)
        with self.fixture.conn() as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM email_inbound").fetchone()[0],1)

if __name__=="__main__":
    unittest.main()
