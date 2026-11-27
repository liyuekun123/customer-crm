"""M761 synthetic crash/restart matrix."""
import os,tempfile
from pathlib import Path
import unittest
from unittest.mock import patch
from multi_sales_m761_fake_smtp_crash_matrix import Simulation,FakeSMTP,SCENARIOS
class Tests(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory(prefix="m761_fake_");self.addCleanup(t.cleanup)
        self.root=Path(t.name)
        e=patch.dict(os.environ,{"CRM_TEST_MODE":"1"});e.start();self.addCleanup(e.stop)
    def simulation(self,mode,smtp=None):
        return Simulation(self.root/"ledger.sqlite",self.root/"phase.sqlite",mode,smtp)
    def test_all_scenarios_no_retry(self):
        for mode in SCENARIOS:
            with self.subTest(mode=mode):
                with tempfile.TemporaryDirectory(prefix="m761_case_") as t:
                    s=Simulation(Path(t)/"ledger.sqlite",Path(t)/"phase.sqlite",mode)
                    result=s.run()
                    self.assertFalse(result["may_auto_retry"])
                    self.assertEqual(result["fake_smtp_calls"],0 if mode=="pre_smtp_crash" else 1)
    def test_ack_lost_after_acceptance(self):
        s=self.simulation("smtp_accepted_ack_lost")
        r=s.run()
        self.assertEqual(r["fake_smtp_accepted"],1)
        self.assertEqual(r["intent_state"],"uncertain")
        self.assertTrue(r["requires_manual_reconciliation"])
    def test_db_commit_failure_after_acceptance(self):
        s=self.simulation("db_commit_failed")
        r=s.run()
        self.assertEqual(r["fake_smtp_accepted"],1)
        self.assertEqual(r["intent_state"],"uncertain")
    def test_archive_failure_no_resend(self):
        s=self.simulation("archive_failed")
        r=s.run()
        self.assertEqual(r["intent_state"],"accepted")
        self.assertEqual(r["fake_smtp_accepted"],1)
    def test_crash_before_smtp_conservative(self):
        s=self.simulation("pre_smtp_crash")
        r=s.run()
        self.assertEqual(r["fake_smtp_calls"],0)
        self.assertEqual(r["intent_state"],"uncertain")
    def test_restarted_runner_does_not_resend(self):
        fake=FakeSMTP()
        self.simulation("smtp_accepted_ack_lost",fake).run()
        restarted=self.simulation("success",fake)
        result=restarted.run()
        self.assertEqual(result["fake_smtp_calls"],1)
        self.assertEqual(result["attempt"],1)
    def test_success_restarted_no_resend(self):
        fake=FakeSMTP()
        self.simulation("success",fake).run()
        self.simulation("success",fake).run()
        self.assertEqual(fake.calls,1)
    def test_smtp_exception_unknown(self):
        r=self.simulation("smtp_exception").run()
        self.assertEqual(r["intent_state"],"uncertain")
        self.assertFalse(r["smtp_acceptance_independently_proven"])
    def test_prod_mode_rejected(self):
        with patch.dict(os.environ,{"CRM_TEST_MODE":"0"}):
            with self.assertRaises(Exception):self.simulation("success")
if __name__=="__main__":unittest.main()
