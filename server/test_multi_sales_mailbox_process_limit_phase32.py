import os,subprocess,sys,tempfile,unittest
from pathlib import Path
import multi_sales_mailbox_auth_process_limit as LIMIT

class CrossProcessLimitTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory()
  self.addCleanup(self.tmp.cleanup)
  self.root=Path(self.tmp.name)/'limits'
 def test_cross_process_lock_and_crash_recovery(self):
  fd=LIMIT.claim(self.root,'alex','mail')
  code="import sys;sys.path.insert(0,sys.argv[1]);import multi_sales_mailbox_auth_process_limit as l;l.claim(sys.argv[2],'alex','mail')"
  child=subprocess.run([sys.executable,'-c',code,str(Path(__file__).parent),str(self.root)],capture_output=True)
  self.assertNotEqual(child.returncode,0)
  LIMIT.release(fd)
  child=subprocess.run([sys.executable,'-c',code,str(Path(__file__).parent),str(self.root)],capture_output=True)
  self.assertEqual(child.returncode,0,child.stderr.decode()[:500])
  fd=LIMIT.claim(self.root,'alex','mail')
  LIMIT.release(fd)
 def test_persistent_attempt_limit(self):
  for _ in range(3):LIMIT.release(LIMIT.claim(self.root,'iris','mail'))
  with self.assertRaisesRegex(LIMIT.ProcessLimitDenied,'rate limited'):
   LIMIT.claim(self.root,'iris','mail')
 def test_account_isolation(self):
  a=LIMIT.claim(self.root,'alex','a')
  b=LIMIT.claim(self.root,'alex','b')
  LIMIT.release(a);LIMIT.release(b)
 def test_symlink_rejected(self):
  target=Path(self.tmp.name)/'real';target.mkdir()
  self.root.symlink_to(target)
  with self.assertRaises(LIMIT.ProcessLimitDenied):
   LIMIT.claim(self.root,'alex','mail')
