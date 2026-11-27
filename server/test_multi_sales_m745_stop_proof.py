"""M745 two-writer stop proof verification, synthetic only."""
import os
import tempfile
import unittest
from datetime import datetime,timedelta,timezone
from pathlib import Path
from unittest.mock import patch
from copy import deepcopy
import multi_sales_m745_stop_proof as M

class StopProofTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="m745_mock_")
        self.addCleanup(self.tmp.cleanup)
        self.env=patch.dict(os.environ,{"CRM_TEST_MODE":"1"})
        self.env.start();self.addCleanup(self.env.stop)
        self.now=datetime(2026,11,5,10,0,tzinfo=timezone.utc)
        self.keys={"old-alex":b"A"*32,"old-iris":b"I"*32}
        self.boot={"old-alex":"boot-alex-00000001",
                   "old-iris":"boot-iris-00000001"}
        self.queues={k:{"pending":0,"in_flight":0,"delivery_unknown":0}
                     for k in self.keys}
        self.challenge="synthetic-challenge-unique-0001"
        self.proofs=[]
        for name,mail in M.WRITERS.items():
            body={"version":1,"writer_id":name,"mailbox":mail,
                  "epoch":8,"challenge":self.challenge,
                  "issued_at_utc":self.now.isoformat(),
                  "pid":1001 if name=="old-alex" else 1002,
                  "process_boot_id":self.boot[name],
                  "phase":"quiescing","active_smtp":0,"pending":0,
                  "delivery_unknown":0,"lock_generation":8,
                  "synthetic_only":True}
            self.proofs.append(M.sign_fixture(body,self.keys[name]))
    def check(self,**kw):
        args=dict(root=Path(self.tmp.name),proofs=self.proofs,keys=self.keys,
                  challenge=self.challenge,epoch=8,now=self.now,
                  expected_boot_ids=self.boot,observed_pending=self.queues,
                  lock_generation=8)
        args.update(kw)
        return M.verify_stop_proofs(**args)
    def test_two_signed_fake_writers_still_do_not_authorize_real_send(self):
        result=self.check()
        self.assertEqual(result["verified_writer_count"],2)
        self.assertFalse(result["can_send"])
        self.assertFalse(result["can_stop_4192"])
    def test_missing_or_duplicate_proof_denied(self):
        for proofs in ([self.proofs[0]], [self.proofs[0]]*2):
            with self.assertRaises(M.StopProofRejected):
                self.check(proofs=proofs)
    def test_tampering_rejected(self):
        p=deepcopy(self.proofs)
        p[0]["body"]["active_smtp"]=1
        with self.assertRaises(M.StopProofRejected):
            self.check(proofs=p)
    def test_correctly_signed_nonzero_pending_denied(self):
        p=deepcopy(self.proofs)
        p[0]["body"]["pending"]=1
        p[0]=M.sign_fixture(p[0]["body"],self.keys["old-alex"])
        with self.assertRaises(M.StopProofRejected):
            self.check(proofs=p)
    def test_independent_pending_or_uncertain_blocks(self):
        for field in ("pending","in_flight","delivery_unknown"):
            q=deepcopy(self.queues)
            q["old-iris"][field]=1
            with self.assertRaises(M.StopProofRejected):
                self.check(observed_pending=q)
    def test_stale_epoch_or_wrong_boot_id_denied(self):
        with self.assertRaises(M.StopProofRejected):
            self.check(epoch=9,lock_generation=9)
        with self.assertRaises(M.StopProofRejected):
            self.check(expected_boot_ids={**self.boot,"old-alex":"restarted-process-1"})
    def test_expired_or_future_timestamp_denied(self):
        for now in (self.now+timedelta(seconds=31),
                    self.now-timedelta(seconds=1)):
            with self.assertRaises(M.StopProofRejected):
                self.check(now=now)
    def test_replay_challenge_denied(self):
        seen=set()
        self.check(seen_challenges=seen)
        with self.assertRaises(M.StopProofRejected):
            self.check(seen_challenges=seen)
    def test_invalid_schema_even_when_signed_denied(self):
        p=deepcopy(self.proofs)
        p[1]["body"]["extra"]="new field"
        with self.assertRaises(M.StopProofRejected):
            self.check(proofs=p)
    def test_production_mode_denied(self):
        with patch.dict(os.environ,{"CRM_TEST_MODE":"0"}):
            with self.assertRaises(M.StopProofRejected):
                self.check()
    def test_invalid_key_denied(self):
        with self.assertRaises(M.StopProofRejected):
            self.check(keys={**self.keys,"old-iris":b"bad"})
    def test_replay_with_changed_challenge_denied(self):
        with self.assertRaises(M.StopProofRejected):
            self.check(challenge="synthetic-challenge-unique-0002")

if __name__=="__main__":
    unittest.main()
