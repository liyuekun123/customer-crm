"""M763 read-only legacy runtime gap assessment synthetic tests."""
import sys
from pathlib import Path
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import m763_audit_legacy_runtime_fence_readonly as M
import m747_audit_writer_process_coverage_readonly as M747
class Tests(unittest.TestCase):
    def coverage(self,armed=False,healthy=True,active=True):
        return {"services":{name:{"process_count":1,"health":{
            "known":healthy,"writer_fence":{"armed":armed} if armed else None,
            "outbound_enabled":active,"scheduler_running":active}}
            for name in ("alex_4192","iris_4193")}}
    def inventory(self):
        return {name:{"known":True,"sha256":"a"*64} for name in M747.SOURCE_FILES}
    def test_unarmed_both_block(self):
        r=M.assess(self.coverage(),self.inventory())
        self.assertIn("alex_4192_fence_not_armed",r["blockers"])
        self.assertIn("iris_4193_fence_not_armed",r["blockers"])
    def test_armed_not_cutover_proof(self):
        r=M.assess(self.coverage(armed=True,active=False),self.inventory())
        self.assertFalse(r["production_switch_ready"])
        self.assertFalse(r["loaded_code_authenticated"])
    def test_unknown_health_blocks(self):
        r=M.assess(self.coverage(healthy=False),self.inventory())
        self.assertIn("alex_4192_health_unverified",r["blockers"])
    def test_missing_process_blocks(self):
        c=self.coverage();c["services"]["iris_4193"]["process_count"]=0
        self.assertIn("iris_4193_process_identity_unverified",M.assess(c,self.inventory())["blockers"])
    def test_source_missing_blocks(self):
        r=M.assess(self.coverage(),{})
        self.assertFalse(r["source_inventory_complete"])
    def test_no_runtime_smtp_authorization(self):
        r=M.assess(self.coverage(armed=True),self.inventory())
        self.assertFalse(r["can_send"])
        self.assertFalse(r["can_stop_4192"])
    def test_iris_history_not_inferred(self):
        r=M.assess(self.coverage(),self.inventory())
        self.assertFalse(r["iris_historical_approved_send_user_confirmed"])
    def test_invalid_inputs(self):
        with self.assertRaises(ValueError):M.assess(None,{})
if __name__=="__main__":unittest.main()
