"""M753 temporary durable intent ledger crash/replay tests."""
import multiprocessing as mp
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import multi_sales_m753_durable_intent_ledger as M

KEY="fictional-message@example.test"
HASH="a"*64

def race(path,start,out):
    os.environ["CRM_TEST_MODE"]="1"
    l=M.Ledger(path)
    start.wait(4)
    out.put(l.begin_smtp(KEY))

class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="m753_fake_")
        self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/"ledger.sqlite"
        self.env=patch.dict(os.environ,{"CRM_TEST_MODE":"1"})
        self.env.start();self.addCleanup(self.env.stop)
        self.l=M.Ledger(self.path)
    def test_reserve_is_idempotent(self):
        self.assertTrue(self.l.reserve(KEY,HASH)["may_start"])
        self.assertTrue(self.l.reserve(KEY,HASH)["may_start"])
        self.assertEqual(self.l.state(KEY)["attempt"],0)
    def test_payload_mismatch_denied(self):
        self.l.reserve(KEY,HASH)
        with self.assertRaises(M.LedgerDenied):
            self.l.reserve(KEY,"b"*64)
    def test_two_processes_only_one_can_begin(self):
        self.l.reserve(KEY,HASH)
        start=mp.Event();out=mp.Queue()
        jobs=[mp.Process(target=race,args=(str(self.path),start,out)) for _ in range(2)]
        for j in jobs:j.start()
        start.set()
        for j in jobs:
            j.join(5)
            if j.is_alive():j.kill();j.join()
            self.assertEqual(j.exitcode,0)
        self.assertEqual(sorted([out.get(timeout=2) for _ in jobs]),[False,True])
        self.assertEqual(self.l.state(KEY)["attempt"],1)
    def test_crash_after_smtp_start_blocks_retry(self):
        self.l.reserve(KEY,HASH);self.assertTrue(self.l.begin_smtp(KEY))
        restarted=M.Ledger(self.path)
        self.assertEqual(restarted.recover(),1)
        self.assertEqual(restarted.state(KEY)["state"],"uncertain")
        self.assertFalse(restarted.begin_smtp(KEY))
        self.assertFalse(restarted.reserve(KEY,HASH)["may_start"])
    def test_accepted_cannot_replay(self):
        self.l.reserve(KEY,HASH);self.l.begin_smtp(KEY)
        self.assertTrue(self.l.settle(KEY,accepted=True))
        self.assertFalse(self.l.begin_smtp(KEY))
        self.assertEqual(self.l.recover(),0)
    def test_uncertain_cannot_replay(self):
        self.l.reserve(KEY,HASH);self.l.begin_smtp(KEY)
        self.assertTrue(self.l.settle(KEY,accepted=False))
        self.assertFalse(self.l.begin_smtp(KEY))
    def test_duplicate_settlement_denied(self):
        self.l.reserve(KEY,HASH);self.l.begin_smtp(KEY)
        self.assertTrue(self.l.settle(KEY,accepted=True))
        self.assertFalse(self.l.settle(KEY,accepted=False))
    def test_production_mode_denied(self):
        with patch.dict(os.environ,{"CRM_TEST_MODE":"0"}):
            with self.assertRaises(M.LedgerDenied):M.Ledger(self.path)
    def test_real_identity_denied(self):
        with self.assertRaises(M.LedgerDenied):
            self.l.reserve("alex@lanjingchemical.com",HASH)
    def test_reserved_not_automatically_sent_on_restart(self):
        self.l.reserve(KEY,HASH)
        self.assertEqual(M.Ledger(self.path).recover(),0)
        self.assertEqual(self.l.state(KEY)["state"],"reserved")
if __name__=="__main__":unittest.main()
