"""M764 checklist never authorizes production cutover."""
import sys
from pathlib import Path
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import m764_audit_cutover_prerequisites_readonly as M
class Tests(unittest.TestCase):
    def runtime(self):
        return {"services":{n:{"health_known":True,"process_count":1}
            for n in ("alex_4192","iris_4193")}}
    def static(self):return {"static_expected_gate_decorators_present":True}
    def test_empty_proofs_fail_closed(self):
        r=M.evaluate(self.runtime(),self.static())
        self.assertFalse(r["production_switch_ready"])
        self.assertFalse(r["can_send"])
    def test_even_claimed_proofs_not_authorization(self):
        r=M.evaluate(self.runtime(),self.static(),{k:True for k in M.REQUIRED})
        self.assertFalse(r["production_switch_ready"])
        self.assertFalse(r["proof_verification_implemented"])
    def test_static_missing(self):
        r=M.evaluate(self.runtime(),{})
        self.assertIn("static_writer_entrypoints_incomplete",r["blockers"])
    def test_runtime_missing(self):
        r=M.evaluate({},self.static())
        self.assertIn("runtime_service_observation_incomplete",r["blockers"])
    def test_owner_authorization_required(self):
        r=M.evaluate(self.runtime(),self.static())
        self.assertIn("explicit_owner_authorization",r["blockers"])
    def test_shared_fence_required(self):
        r=M.evaluate(self.runtime(),self.static())
        self.assertIn("shared_exclusive_fence_proven",r["blockers"])
    def test_rollback_plan_exists(self):
        r=M.evaluate(self.runtime(),self.static())
        self.assertGreaterEqual(len(r["rollback_plan"]),4)
    def test_no_stop_even_all_claims(self):
        r=M.evaluate(self.runtime(),self.static(),{k:True for k in M.REQUIRED})
        self.assertFalse(r["can_stop_4192"])
    def test_bad_inputs(self):
        with self.assertRaises(ValueError):M.evaluate(None,{})
if __name__=="__main__":unittest.main()
