import os,unittest
from unittest.mock import patch
from multi_sales_mailbox_imap_readonly import commissioned_tls_factory,ReadonlyIMAPDenied

class TLSFactoryTests(unittest.TestCase):
 def test_default_off(self):
  with self.assertRaises(ReadonlyIMAPDenied):commissioned_tls_factory()
 def test_test_mode_cannot_activate(self):
  with patch.dict(os.environ,{'LANJING_4193_IMAP_SHADOW_ENABLED':'1','CRM_TEST_MODE':'1'}):
   with self.assertRaises(ReadonlyIMAPDenied):commissioned_tls_factory(enabled=True)
 def test_rejects_non_pinned_host_before_socket(self):
  with patch.dict(os.environ,{'LANJING_4193_IMAP_SHADOW_ENABLED':'1'},clear=True):
   connect=commissioned_tls_factory(enabled=True)
   for host in ('127.0.0.1','localhost','imap.evil.example'):
    with self.assertRaises(ReadonlyIMAPDenied):connect(host,993,timeout=10)
   with self.assertRaises(ReadonlyIMAPDenied):connect('imap.hostinger.com',143,timeout=10)
if __name__=='__main__':unittest.main()
