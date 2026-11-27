"""M747 strictly read-only process coverage assessment, fictional inputs."""
import unittest
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import m747_audit_writer_process_coverage_readonly as M

def process(entry,pid):
    return {"pid":pid,"ppid":1,"started":"Thu Nov  5 12:00:00 2026",
            "command":"/test/python "+entry}
def healthy(mailbox,armed=False,active=True):
    return {"known":True,"company_id":"LANJING","mailbox_id":mailbox,
            "outbound_enabled":active,"scheduler_running":active,
            "writer_fence":{"armed":armed,"phase":"quiescing"} if armed else None}
class CoverageTests(unittest.TestCase):
    def setUp(self):
        self.processes=[process("lanjing_read_bridge:app",101),
                        process("start_iris_email_mcp.py",102)]
        self.health={"alex_4192":healthy("alex@lanjingchemical.com"),
                     "iris_4193":healthy("iris@lanjingchemical.com")}
        self.sources={k:1.0 for k in M.SOURCE_FILES}
    def check(self):
        return M.summarize(self.processes,self.health,self.sources)
    def test_live_style_never_grants_send_or_cutover(self):
        r=self.check()
        self.assertFalse(r["can_send"])
        self.assertFalse(r["can_stop_4192"])
        self.assertFalse(r["all_writer_processes_covered"])
        self.assertIn("alex_4192_outbound_still_enabled",r["blockers"])
        self.assertIn("iris_4193_outbound_still_enabled",r["blockers"])
    def test_even_fenced_and_disabled_health_is_not_process_proof(self):
        for name,mail in (("alex_4192","alex@lanjingchemical.com"),
                          ("iris_4193","iris@lanjingchemical.com")):
            self.health[name]=healthy(mail,armed=True,active=False)
        r=self.check()
        self.assertFalse(r["production_switch_ready"])
        self.assertFalse(r["loaded_code_hash_proven"])
        self.assertIn("production_shared_flock_and_stop_ack_unavailable",r["blockers"])
    def test_missing_process_fails_closed(self):
        self.processes.pop()
        self.assertIn("iris_4193_process_identity_ambiguous",self.check()["blockers"])
    def test_duplicate_process_fails_closed(self):
        self.processes.append(process("lanjing_read_bridge:app",103))
        self.assertIn("alex_4192_process_identity_ambiguous",self.check()["blockers"])
    def test_wrong_mailbox_fails_closed(self):
        self.health["alex_4192"]["mailbox_id"]="wrong@example.test"
        self.assertIn("alex_4192_mailbox_unverified",self.check()["blockers"])
    def test_missing_health_fails_closed(self):
        self.health["iris_4193"]={"known":False}
        self.assertIn("iris_4193_health_unavailable",self.check()["blockers"])
    def test_missing_source_fails_closed(self):
        self.sources["scheduler.py"]=None
        self.assertIn("legacy_source_inventory_incomplete",self.check()["blockers"])
    def test_malformed_evidence_denied(self):
        with self.assertRaises(M.CoverageError):
            M.summarize(None,self.health,self.sources)
if __name__=="__main__":unittest.main()
