import os,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from multi_sales_mail_hub_runtime_m659 import RuntimeSpec
from multi_sales_mailbox_child_keychain import ChildCredentialScope,read_child_credential,ChildCredentialDenied

class ChildKeychainTests(unittest.TestCase):
 def setUp(self):
  self.spec=RuntimeSpec('acc_alex','usr_alex','alex@example.test','slot_abc',Path('/tmp/control'),Path('/tmp/queue'),'com.lanjing.crm.mailhub.4193.slot_abc','alex@example.test')
  self.scope=ChildCredentialScope('acc_alex','usr_alex','alex@example.test','slot_abc')
 def test_disabled_by_default(self):
  with self.assertRaises(ChildCredentialDenied):read_child_credential(self.spec,self.scope)
 def test_wrong_owner_never_calls_runner(self):
  called=[]
  with patch.dict(os.environ,{'LANJING_4193_CHILD_KEYCHAIN_READ_ENABLED':'1'}):
   with self.assertRaises(ChildCredentialDenied):read_child_credential(self.spec,ChildCredentialScope('acc_alex','usr_iris','alex@example.test','slot_abc'),enabled=True,runner=lambda *a,**k:called.append(1))
  self.assertFalse(called)
 def test_mock_lookup_only(self):
  calls=[]
  def fake(args,**kwargs):
   calls.append((args,kwargs));return SimpleNamespace(returncode=0,stdout='FAKE-SECRET\n')
  with patch.dict(os.environ,{'LANJING_4193_CHILD_KEYCHAIN_READ_ENABLED':'1','CRM_TEST_MODE':'1'}):
   self.assertEqual(read_child_credential(self.spec,self.scope,enabled=True,runner=fake),'FAKE-SECRET')
  self.assertEqual(calls[0][0][3],'com.lanjing.crm.mailhub.4193.slot_abc')
  self.assertNotIn('FAKE-SECRET',str(calls))
 def test_test_mode_blocks_real_runner(self):
  with patch.dict(os.environ,{'LANJING_4193_CHILD_KEYCHAIN_READ_ENABLED':'1','CRM_TEST_MODE':'1'}):
   with self.assertRaises(ChildCredentialDenied):read_child_credential(self.spec,self.scope,enabled=True)
if __name__=='__main__':unittest.main()
