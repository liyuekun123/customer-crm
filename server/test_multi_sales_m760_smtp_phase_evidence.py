"""M760 isolated phase evidence and static boundary tests."""
import os,sys,tempfile,sqlite3
from pathlib import Path
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
from multi_sales_m760_synthetic_phase_evidence import PhaseJournal,PhaseDenied
import m760_audit_smtp_boundaries_readonly as A
KEY=b"k"*32;ID="fake-message@example.test";ACC="alex@example.test";MID="<fake@example.test>";HASH="a"*64
class Tests(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory(prefix="m760_fake_");self.addCleanup(t.cleanup)
        env=patch.dict(os.environ,{"CRM_TEST_MODE":"1"});env.start();self.addCleanup(env.stop)
        self.path=Path(t.name)/"phases.sqlite";self.j=PhaseJournal(self.path,KEY)
    def append(self,phase,**kw):
        x=dict(identity=ID,account=ACC,message_id=MID,payload_hash=HASH,phase=phase)
        x.update(kw);return self.j.append(**x)
    def test_restart_and_monotonic(self):
        self.append("reserved");self.append("smtp_call_entered")
        j=PhaseJournal(self.path,KEY)
        self.assertEqual(j.verify(ID)["last_phase"],"smtp_call_entered")
    def test_smtp_return_not_external_receipt(self):
        for phase in ("reserved","smtp_call_entered","smtp_returned","archive_confirmed"):
            r=self.append(phase)
        self.assertFalse(r["smtp_acceptance_proven"])
        self.assertFalse(self.j.verify(ID)["may_retry"])
    def test_exception_after_call_is_unknown(self):
        for phase in ("reserved","smtp_call_entered","smtp_exception"):self.append(phase)
        self.assertFalse(self.j.verify(ID)["smtp_acceptance_proven"])
    def test_cannot_skip_call(self):
        self.append("reserved")
        with self.assertRaises(PhaseDenied):self.append("smtp_returned")
    def test_cannot_replay(self):
        self.append("reserved")
        with self.assertRaises(PhaseDenied):self.append("reserved")
    def test_account_change_denied(self):
        self.append("reserved")
        with self.assertRaises(PhaseDenied):self.append("smtp_call_entered",account="iris@example.test")
    def test_signature_tamper_detected(self):
        self.append("reserved")
        with sqlite3.connect(self.path) as c:
            c.execute("UPDATE phase_events SET signature='tampered'")
        with self.assertRaises(PhaseDenied):self.j.verify(ID)
    def test_production_mode_denied(self):
        with patch.dict(os.environ,{"CRM_TEST_MODE":"0"}):
            with self.assertRaises(PhaseDenied):PhaseJournal(self.path,KEY)
    def test_static_boundary_fail_closed(self):
        r=A.inspect()
        self.assertTrue(r["smtp_sendmail_call_present"])
        self.assertTrue(r["scheduler_send_message_call_present"])
        self.assertFalse(r["production_switch_ready"])
if __name__=="__main__":unittest.main()
