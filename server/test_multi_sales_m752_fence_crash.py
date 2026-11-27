"""M752 cross-process flock, crash release, uncertainty: fake fixtures only."""
import multiprocessing as mp
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import multi_sales_m752_fence_crash_simulator as M

def hold(root,ready,release,exclusive=False,crash=False):
    os.environ["CRM_TEST_MODE"]="1"
    with M.fence(root,exclusive=exclusive):
        ready.set()
        if crash:os._exit(0)
        release.wait(4)

class FenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="m752_fake_")
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.env=patch.dict(os.environ,{"CRM_TEST_MODE":"1"})
        self.env.start();self.addCleanup(self.env.stop)
    def spawn(self,exclusive=False,crash=False):
        ready=mp.Event();release=mp.Event()
        proc=mp.Process(target=hold,args=(str(self.root),ready,release,exclusive,crash))
        proc.start();self.assertTrue(ready.wait(3))
        return proc,release
    def stop(self,proc,release):
        release.set();proc.join(4)
        if proc.is_alive():proc.kill();proc.join()
        self.assertEqual(proc.exitcode,0)
    def test_shared_sender_blocks_exclusive_cutover(self):
        proc,release=self.spawn()
        try:
            with self.assertRaises(M.FenceDenied):
                with M.fence(self.root,exclusive=True,nonblocking=True):pass
        finally:self.stop(proc,release)
        with M.fence(self.root,exclusive=True,nonblocking=True):pass
    def test_exclusive_blocks_new_sender(self):
        proc,release=self.spawn(exclusive=True)
        try:
            with self.assertRaises(M.FenceDenied):
                with M.fence(self.root,nonblocking=True):pass
        finally:self.stop(proc,release)
    def test_two_shared_senders_can_coexist(self):
        proc,release=self.spawn()
        try:
            with M.fence(self.root,nonblocking=True):pass
        finally:self.stop(proc,release)
    def test_crash_releases_kernel_lock_not_delivery_certainty(self):
        proc,release=self.spawn(crash=True)
        proc.join(4);self.assertEqual(proc.exitcode,0)
        with M.fence(self.root,exclusive=True,nonblocking=True):pass
        r=M.decide_delivery(phase="quiescing",active_smtp=0,pending=0,
                            delivery_unknown=1,all_writers_attested=True)
        self.assertFalse(r["allow_new_writer"])
        self.assertIn("uncertain",r["reason"])
    def test_uncertain_delivery_never_retried_automatically(self):
        for count in (1,2,100):
            r=M.decide_delivery(phase="quiescing",active_smtp=0,pending=0,
                delivery_unknown=count,all_writers_attested=True)
            self.assertFalse(r["allow_new_writer"])
    def test_pending_or_active_blocks(self):
        for active,pending in ((1,0),(0,1)):
            r=M.decide_delivery(phase="quiescing",active_smtp=active,
                pending=pending,delivery_unknown=0,all_writers_attested=True)
            self.assertEqual(r["reason"],"legacy_work_not_drained")
    def test_all_drained_mock_still_cannot_cutover(self):
        r=M.decide_delivery(phase="quiescing",active_smtp=0,pending=0,
                            delivery_unknown=0,all_writers_attested=True)
        self.assertFalse(r["allow_new_writer"])
    def test_unattested_writer_blocks(self):
        r=M.decide_delivery(phase="quiescing",active_smtp=0,pending=0,
                            delivery_unknown=0,all_writers_attested=False)
        self.assertFalse(r["allow_new_writer"])
    def test_production_mode_denied(self):
        with patch.dict(os.environ,{"CRM_TEST_MODE":"0"}):
            with self.assertRaises(M.FenceDenied):
                with M.fence(self.root):pass
if __name__=="__main__":unittest.main()
