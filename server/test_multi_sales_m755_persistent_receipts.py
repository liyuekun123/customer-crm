"""M755 persisted receipt nonce, account/version and concurrency tests."""
import multiprocessing as mp
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from multi_sales_m753_durable_intent_ledger import LedgerDenied
from multi_sales_m755_persistent_receipt_journal import Journal,make_receipt

ACCOUNT="alex@example.test";KEY="fake-message@example.test";MID="<fake-001@example.test>"
HASH="c"*64;SECRET=b"s"*32;NONCE="fictional-persistent-nonce-0001"
def race(path,ev,start,out):
    os.environ["CRM_TEST_MODE"]="1"
    j=Journal(path);start.wait(4)
    try:
        j.apply(ev,key=SECRET,identity=KEY,account=ACCOUNT,
                message_id=MID,version=1,payload_hash=HASH)
        out.put(True)
    except LedgerDenied:out.put(False)
class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="m755_fake_")
        self.addCleanup(self.tmp.cleanup)
        self.env=patch.dict(os.environ,{"CRM_TEST_MODE":"1"})
        self.env.start();self.addCleanup(self.env.stop)
        self.path=Path(self.tmp.name)/"journal.sqlite"
        self.j=Journal(self.path)
        self.j.reserve(KEY,HASH);self.j.begin_smtp(KEY);self.j.recover()
    def ev(self,**kw):
        opts=dict(identity=KEY,account=ACCOUNT,message_id=MID,version=1,
                  payload_hash=HASH,nonce=NONCE,verdict="accepted")
        opts.update(kw)
        return make_receipt(SECRET,**opts)
    def apply(self,ev,**kw):
        opts=dict(key=SECRET,identity=KEY,account=ACCOUNT,
                  message_id=MID,version=1,payload_hash=HASH)
        opts.update(kw)
        return self.j.apply(ev,**opts)
    def test_persistent_replay_after_restart(self):
        ev=self.ev();self.apply(ev)
        restarted=Journal(self.path)
        with self.assertRaises(LedgerDenied):
            restarted.apply(ev,key=SECRET,identity=KEY,account=ACCOUNT,
                            message_id=MID,version=1,payload_hash=HASH)
    def test_concurrent_reconciliation_exactly_one(self):
        ev=self.ev();start=mp.Event();out=mp.Queue()
        jobs=[mp.Process(target=race,args=(str(self.path),ev,start,out)) for _ in range(2)]
        for job in jobs:job.start()
        start.set()
        for job in jobs:
            job.join(5)
            if job.is_alive():job.kill();job.join()
            self.assertEqual(job.exitcode,0)
        self.assertEqual(sorted(out.get(timeout=2) for _ in jobs),[False,True])
    def test_account_mismatch(self):
        with self.assertRaises(LedgerDenied):
            self.apply(self.ev(account="iris@example.test"))
    def test_message_id_mismatch(self):
        with self.assertRaises(LedgerDenied):
            self.apply(self.ev(message_id="<wrong@example.test>"))
    def test_version_mismatch(self):
        with self.assertRaises(LedgerDenied):self.apply(self.ev(version=2))
    def test_payload_mismatch(self):
        with self.assertRaises(LedgerDenied):self.apply(self.ev(payload_hash="d"*64))
    def test_signature_mismatch(self):
        ev=self.ev();ev["signature"]="0"*64
        with self.assertRaises(LedgerDenied):self.apply(ev)
    def test_negative_receipt_requires_reapproval(self):
        r=self.apply(self.ev(verdict="not_found"))
        self.assertTrue(r["manual_reapproval_required"])
        self.assertFalse(r["may_retry"])
        self.assertFalse(self.j.begin_smtp(KEY))
    def test_nonce_reused_for_other_identity_rejected(self):
        self.apply(self.ev())
        other="other@example.test"
        self.j.reserve(other,HASH);self.j.begin_smtp(other);self.j.recover()
        with self.assertRaises(LedgerDenied):
            self.j.apply(self.ev(identity=other),key=SECRET,identity=other,
                         account=ACCOUNT,message_id=MID,version=1,payload_hash=HASH)
    def test_untrusted_source_rejected(self):
        with self.assertRaises(LedgerDenied):
            self.apply(self.ev(source="unknown-source"))
    def test_wrong_state_rejected(self):
        other="other@example.test";self.j.reserve(other,HASH)
        with self.assertRaises(LedgerDenied):
            self.j.apply(self.ev(identity=other),key=SECRET,identity=other,
                         account=ACCOUNT,message_id=MID,version=1,payload_hash=HASH)
if __name__=="__main__":unittest.main()
