"""M748 read-only source fingerprint negative tests."""
import os
import tempfile
import unittest
from datetime import datetime,timezone
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import m748_audit_writer_fingerprint_readonly as M

class FingerprintTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="m748_fake_")
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        for name in M.SOURCE_FILES:
            (self.root/name).write_text("# fictional\n")
        self.coverage={"blockers":[],"services":{
            "alex_4192":{"process_start_times":["Thu Nov  5 12:00:00 2026"]},
            "iris_4193":{"process_start_times":["Thu Nov  5 12:00:00 2026"]}}}
    def test_hashes_stable_but_never_prove_loaded_code(self):
        a=M.file_inventory(self.root)
        b=M.file_inventory(self.root)
        self.assertEqual(a,b)
        r=M.assess(self.coverage,a)
        self.assertFalse(r["can_send"])
        self.assertFalse(r["process_code_loaded_proven"])
        self.assertIn("runtime_imported_module_hash_unproven",r["blockers"])
    def test_missing_file_denied(self):
        (self.root/M.SOURCE_FILES[0]).unlink()
        r=M.assess(self.coverage,M.file_inventory(self.root))
        self.assertIn("source_fingerprint_incomplete",r["blockers"])
    def test_symlink_denied(self):
        (self.root/M.SOURCE_FILES[0]).unlink()
        (self.root/M.SOURCE_FILES[0]).symlink_to(self.root/M.SOURCE_FILES[1])
        self.assertFalse(M.file_inventory(self.root)[M.SOURCE_FILES[0]]["known"])
    def test_changed_after_process_start_flagged(self):
        inv=M.file_inventory(self.root)
        r=M.assess(self.coverage,inv,process_start_utc={
            "alex_4192":datetime(2020,1,1,tzinfo=timezone.utc),
            "iris_4193":datetime(2020,1,1,tzinfo=timezone.utc)})
        self.assertIn("alex_4192_source_changed_after_process_start",r["blockers"])
    def test_unknown_timezone_does_not_guess(self):
        r=M.assess(self.coverage,M.file_inventory(self.root))
        self.assertIn("iris_4193_start_timezone_unverified",r["blockers"])
    def test_no_process_is_not_evidence_of_stop(self):
        self.coverage["services"]["alex_4192"]["process_start_times"]=[]
        r=M.assess(self.coverage,M.file_inventory(self.root))
        self.assertIn("alex_4192_start_time_not_unique",r["blockers"])
        self.assertFalse(r["can_stop_4192"])
    def test_invalid_observation(self):
        with self.assertRaises(ValueError):
            M.assess(None,{})
if __name__=="__main__":unittest.main()
