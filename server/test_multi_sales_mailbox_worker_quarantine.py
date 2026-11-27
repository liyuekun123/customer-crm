"""A timed-out or forged IPC response cannot be replayed into another request."""
import unittest
from unittest.mock import Mock,patch
import multi_sales_mail_hub_supervisor_m660 as SUP

class QuarantineTests(unittest.TestCase):
 def setUp(self):
  self.process=Mock()
  self.process.poll.return_value=None
  self.process.stdin=Mock()
  self.process.stdout=Mock()
  self.worker=SUP.OfflineWorker(self.process,'slot','usr_iris','mail_iris',b'x'*32)
 def test_timeout_quarantines_worker(self):
  with patch.object(SUP.select,'select',return_value=([],[],[])):
   with self.assertRaisesRegex(SUP.SupervisorError,'timed out'):
    self.worker.call({'action':'ping'},timeout=0)
  self.assertTrue(self.worker.quarantined)
  with self.assertRaisesRegex(SUP.SupervisorError,'quarantined'):
   self.worker.call({'action':'ping'})
 def test_invalid_receipt_quarantines_worker(self):
  self.process.stdout.readline.return_value='{}'
  with patch.object(SUP.select,'select',return_value=([self.process.stdout],[],[])):
   with self.assertRaises(SUP.SupervisorError):
    self.worker.call({'action':'ping'})
  self.assertTrue(self.worker.quarantined)
 def test_close_quarantined_process_terminates(self):
  self.worker.quarantined=True
  self.process.poll.return_value=None
  self.worker.close()
  self.process.terminate.assert_called_once()
