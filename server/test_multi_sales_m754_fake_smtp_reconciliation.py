"""M754 fake SMTP ACK-loss and receipt reconciliation."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from multi_sales_m753_durable_intent_ledger import Ledger,LedgerDenied
import multi_sales_m754_fake_smtp_reconciliation as M

KEY="fake-alex@example.test"; HASH="b"*64
class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="m754_fake_")
        self.addCleanup(self.tmp.cleanup)
        self.env=patch.dict(os.environ,{"CRM_TEST_MODE":"1"})
        self.env.start();self.addCleanup(self.env.stop)
        self.ledger=Ledger(Path(self.tmp.name)/"intent.sqlite")
        self.key=b"x"*32;self.seen=set();self.smtp=M.FakeSMTP()
        self.ledger.reserve(KEY,HASH);self.ledger.begin_smtp(KEY)
    def ev(self,verdict="accepted",identity=KEY,nonce="fictional-unique-nonce-0001"):
        return M.receipt(key=self.key,identity=identity,payload_hash=HASH,
                         verdict=verdict,issuer="fictional-smtp-auditor",nonce=nonce)
    def rec(self,evidence):
        return M.reconcile(self.ledger,KEY,evidence,key=self.key,
                           expected_payload=HASH,seen_nonces=self.seen)
    def test_ack_lost_after_accept_then_restart_and_receipt(self):
        with self.assertRaises(ConnectionError):self.smtp.deliver(KEY,lose_ack=True)
        self.assertIn(KEY,self.smtp.accepted)
        restarted=Ledger(self.ledger.path)
        self.assertEqual(restarted.recover(),1)
        self.assertFalse(restarted.begin_smtp(KEY))
        self.assertEqual(self.rec(self.ev())["state"],"accepted")
        self.assertFalse(restarted.begin_smtp(KEY))
    def test_negative_receipt_never_retries_old_intent(self):
        self.ledger.recover()
        r=self.rec(self.ev("not_found"))
        self.assertEqual(r["state"],"reconciled_not_sent")
        self.assertTrue(r["manual_reapproval_required"])
        self.assertFalse(r["may_retry"])
        self.assertFalse(self.ledger.begin_smtp(KEY))
    def test_wrong_identity_denied(self):
        self.ledger.recover()
        with self.assertRaises(LedgerDenied):self.rec(self.ev(identity="fake-iris@example.test"))
    def test_wrong_signature_denied(self):
        self.ledger.recover()
        e=self.ev();e["signature"]="0"*64
        with self.assertRaises(LedgerDenied):self.rec(e)
    def test_replay_denied(self):
        self.ledger.recover()
        e=self.ev();self.rec(e)
        with self.assertRaises(LedgerDenied):self.rec(e)
    def test_unsettled_state_denied(self):
        with self.assertRaises(LedgerDenied):self.rec(self.ev())
    def test_wrong_payload_denied(self):
        self.ledger.recover()
        with self.assertRaises(LedgerDenied):
            M.reconcile(self.ledger,KEY,self.ev(),key=self.key,
                        expected_payload="a"*64,seen_nonces=self.seen)
    def test_two_account_isolation(self):
        iris="fake-iris@example.test"
        self.ledger.reserve(iris,HASH);self.ledger.begin_smtp(iris)
        self.ledger.recover()
        self.rec(self.ev())
        self.assertEqual(self.ledger.state(iris)["state"],"uncertain")
        self.assertFalse(self.ledger.begin_smtp(iris))
    def test_missing_evidence_denied(self):
        self.ledger.recover()
        with self.assertRaises(LedgerDenied):self.rec({})
if __name__=="__main__":unittest.main()
