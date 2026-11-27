"""M748 source hash inventory must not be mistaken for loaded-code proof."""
import tempfile
import unittest
from pathlib import Path
import multi_sales_m748_runtime_source_inventory as M

class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="m748_fake_")
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        for f in M.FILES:(self.root/f).write_text("fictional "+f)

    def audit(self,**kw):
        return M.snapshot(root=self.root,observed_pid=1234,
                          observed_start="synthetic-start",**kw)

    def test_no_report_does_not_grant(self):
        x=self.audit()
        self.assertEqual(len(x["source_files"]),5)
        self.assertFalse(x["can_send"])
        self.assertFalse(x["loaded_bytecode_hash_proven"])

    def test_matching_runtime_claim_is_not_authentication(self):
        x=self.audit()
        claimed={k:v["sha256"] for k,v in x["source_files"].items()}
        y=self.audit(runtime_report={"source_sha256":claimed})
        self.assertTrue(y["runtime_self_report_matches_disk"])
        self.assertFalse(y["runtime_self_report_authenticated"])
        self.assertFalse(y["can_stop_4192"])

    def test_wrong_claim_rejected_as_match(self):
        x=self.audit(runtime_report={"source_sha256":{"scheduler.py":"fake"}})
        self.assertFalse(x["runtime_self_report_matches_disk"])

    def test_changed_disk_file_changes_hash(self):
        first=self.audit()["source_files"]["scheduler.py"]["sha256"]
        (self.root/"scheduler.py").write_text("fictional updated")
        second=self.audit()["source_files"]["scheduler.py"]["sha256"]
        self.assertNotEqual(first,second)

    def test_missing_file_rejected(self):
        (self.root/"scheduler.py").unlink()
        with self.assertRaises(M.InventoryError):self.audit()

    def test_symlink_rejected(self):
        (self.root/"scheduler.py").unlink()
        (self.root/"scheduler.py").symlink_to(self.root/"email_service.py")
        with self.assertRaises(M.InventoryError):self.audit()

    def test_invalid_pid_rejected(self):
        with self.assertRaises(M.InventoryError):
            M.snapshot(root=self.root,observed_pid=0,observed_start="x")

if __name__=="__main__":unittest.main()
