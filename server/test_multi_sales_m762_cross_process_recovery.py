"""M762 real OS process contention against fictional temp SQLite."""
import os,tempfile
from pathlib import Path
import unittest
from unittest.mock import patch
from concurrent.futures import ProcessPoolExecutor
from multi_sales_m762_cross_process_recovery import contention,split_order,worker_recover,ID
from multi_sales_m753_durable_intent_ledger import Ledger
class Tests(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory(prefix="m762_fake_");self.addCleanup(t.cleanup)
        self.root=Path(t.name)
        e=patch.dict(os.environ,{"CRM_TEST_MODE":"1"});e.start();self.addCleanup(e.stop)
    def test_two_writers_one_claim(self):
        r=contention(self.root/"ledger.sqlite",2)
        self.assertEqual(r["smtp_claims"],1)
        self.assertEqual(r["attempts"],1)
    def test_four_writers_one_claim(self):
        r=contention(self.root/"ledger.sqlite",4)
        self.assertEqual(r["smtp_claims"],1)
    def test_two_recoverers_concurrent(self):
        p=self.root/"ledger.sqlite"
        contention(p,2)
        with ProcessPoolExecutor(max_workers=2) as pool:
            changed=list(pool.map(worker_recover,[str(p)]*2))
        self.assertEqual(sum(changed),1)
        self.assertEqual(Ledger(p).state(ID)["state"],"uncertain")
    def test_intent_first(self):
        r=split_order(self.root/"a.sqlite",self.root/"b.sqlite","intent_first")
        self.assertEqual(r["state"],"uncertain")
        self.assertFalse(r["may_auto_retry"])
    def test_phase_first(self):
        r=split_order(self.root/"a.sqlite",self.root/"b.sqlite","phase_first")
        self.assertTrue(r["phase_valid"])
        self.assertTrue(r["manual_reconciliation_required"])
    def test_crash_after_smtp_call(self):
        r=split_order(self.root/"a.sqlite",self.root/"b.sqlite","after_smtp_call")
        self.assertEqual(r["last_phase"],"smtp_call_entered")
        self.assertFalse(r["may_auto_retry"])
    def test_tampered_phase_fails_closed(self):
        r=split_order(self.root/"a.sqlite",self.root/"b.sqlite","phase_tampered")
        self.assertFalse(r["phase_valid"])
        self.assertFalse(r["may_auto_retry"])
    def test_invalid_split(self):
        with self.assertRaises(ValueError):
            split_order(self.root/"a.sqlite",self.root/"b.sqlite","invalid")
    def test_prod_mode_denied(self):
        with patch.dict(os.environ,{"CRM_TEST_MODE":"0"}):
            with self.assertRaises(Exception):contention(self.root/"ledger.sqlite",2)
if __name__=="__main__":unittest.main()
