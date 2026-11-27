"""M751 static entrypoint fail-closed tests, no SMTP."""
import sys
from pathlib import Path
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import m751_audit_writer_entrypoints_readonly as M

def fixture():
    return {file:"\n".join(
        "@WRITER_GATE."+dec+"('test')\ndef "+name+"():\n    pass"
        for name,dec in expected.items())
        for file,expected in M.EXPECTED.items()}

class AuditTests(unittest.TestCase):
    def test_expected_decorators_present_but_never_cutover(self):
        r=M.inspect_sources(fixture())
        self.assertTrue(r["static_expected_gate_decorators_present"])
        self.assertFalse(r["can_send"])
        self.assertFalse(r["all_writer_paths_covered"])
    def test_missing_gate(self):
        s=fixture()
        s["mailsmtp.py"]=s["mailsmtp.py"].replace("@WRITER_GATE.guarded('test')","")
        r=M.inspect_sources(s)
        self.assertIn("mailsmtp.py:send_message:gate_missing",r["blockers"])
    def test_missing_entrypoint(self):
        s=fixture()
        s["scheduler.py"]=s["scheduler.py"].replace("def fire():","def different():")
        self.assertIn("scheduler.py:fire:missing",M.inspect_sources(s)["blockers"])
    def test_missing_source(self):
        s=fixture();del s["email_service.py"]
        self.assertIn("email_service.py:source_missing",M.inspect_sources(s)["blockers"])
    def test_invalid_syntax(self):
        s=fixture();s["scheduler.py"]="def broken("
        self.assertIn("scheduler.py:invalid_syntax",M.inspect_sources(s)["blockers"])
    def test_detect_raw_smtp_sink(self):
        s=fixture()
        s["mailsmtp.py"]+="\ndef bypass(smtp):\n    smtp.sendmail('x','y','z')\n"
        r=M.inspect_sources(s)
        self.assertTrue(any(x["name"]=="sendmail" for x in r["files"]["mailsmtp.py"]["sink_calls"]))
        self.assertFalse(r["all_writer_paths_covered"])
    def test_invalid_observation(self):
        with self.assertRaises(M.AuditError):M.inspect_sources(None)
if __name__=="__main__":unittest.main()
