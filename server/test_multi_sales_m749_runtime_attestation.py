"""M749 synthetic runtime startup source inventory and signature tests."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import multi_sales_m749_runtime_attestation as M

class RuntimeAttestationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="m749_fake_")
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.modules={}
        for name in ("scheduler","smtp","gate"):
            path=self.root/(name+".py")
            path.write_text("# fictional "+name+"\n")
            self.modules[name]=path
        self.key=b"k"*32
        self.challenge="fictional-one-use-challenge-123456"
        self.env=patch.dict(os.environ,{"CRM_TEST_MODE":"1"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.runtime=M.FictionalRuntime(
            root=self.root,writer="old-alex",mailbox="alex@example.test",
            modules=self.modules,boot_id="fictional-boot-instance-1",epoch=7)

    def att(self,**kw):
        return self.runtime.attest(challenge=self.challenge,key=self.key,
            phase="quiescing",active_smtp=0,pending=0,delivery_unknown=0,**kw)
    def verify(self,a,**kw):
        args=dict(attestation=a,key=self.key,challenge=self.challenge,
                  expected_pid=os.getpid(),expected_boot=self.runtime.boot_id,
                  expected_epoch=7,expected_writer="old-alex",
                  expected_mailbox="alex@example.test",
                  expected_hashes=self.runtime.fingerprints)
        args.update(kw)
        return M.verify_fixture(**args)

    def test_valid_mock_never_authorizes_real_switch(self):
        r=self.verify(self.att())
        self.assertTrue(r["process_report_consistent"])
        self.assertFalse(r["can_send"])
        self.assertFalse(r["runtime_loaded_bytecode_proven"])
        self.assertFalse(r["all_production_writers_covered"])
    def test_stale_epoch_rejected(self):
        with self.assertRaises(M.AttestationRefused):
            self.verify(self.att(),expected_epoch=8)
    def test_wrong_boot_or_pid_rejected(self):
        for overrides in ({"expected_boot":"fictional-other-boot"},
                          {"expected_pid":os.getpid()+1000}):
            with self.subTest(overrides=overrides),self.assertRaises(M.AttestationRefused):
                self.verify(self.att(),**overrides)
    def test_wrong_key_rejected(self):
        with self.assertRaises(M.AttestationRefused):
            self.verify(self.att(),key=b"z"*32)
    def test_wrong_challenge_rejected(self):
        with self.assertRaises(M.AttestationRefused):
            self.verify(self.att(),challenge="fictional-different-challenge")
    def test_modified_source_denied(self):
        self.modules["smtp"].write_text("# changed\n")
        with self.assertRaises(M.AttestationRefused):
            self.att()
    def test_missing_entrypoint_denied(self):
        with self.assertRaises(M.AttestationRefused):
            M.FictionalRuntime(root=self.root,writer="old-alex",
                mailbox="alex@example.test",modules={"smtp":self.modules["smtp"]},
                boot_id="fictional-boot-instance-1",epoch=7)
    def test_active_or_uncertain_denied(self):
        for key in ("active_smtp","pending","delivery_unknown"):
            with self.subTest(key=key),self.assertRaises(M.AttestationRefused):
                opts={"phase":"quiescing","active_smtp":0,
                      "pending":0,"delivery_unknown":0}
                opts[key]=1
                self.runtime.attest(challenge=self.challenge,key=self.key,**opts)
    def test_non_test_mode_denied(self):
        with patch.dict(os.environ,{"CRM_TEST_MODE":"0"}):
            with self.assertRaises(M.AttestationRefused):
                M.FictionalRuntime(root=self.root,writer="old-alex",
                    mailbox="alex@example.test",modules=self.modules,
                    boot_id="fictional-boot-instance-1",epoch=7)
    def test_wrong_mailbox_denied(self):
        with self.assertRaises(M.AttestationRefused):
            self.verify(self.att(),expected_mailbox="iris@example.test")
if __name__=="__main__":unittest.main()
