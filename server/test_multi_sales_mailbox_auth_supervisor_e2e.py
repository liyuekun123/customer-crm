import os,unittest
from unittest.mock import patch
from test_multi_sales_m660_process_workers import PerAccountProcessTests
import multi_sales_mailbox_auth_supervisor as AUTH

class AuthSupervisorE2E(PerAccountProcessTests):
 def test_real_os_child_auth_only_two_accounts(self):
  for uid,aid,sender in self.accounts[:2]:
   result=AUTH.auth_once(self.db,self.root,uid,aid,synthetic=True)
   self.assertEqual(result['sender'],sender)
   self.assertTrue(result['authenticated'])
   self.assertFalse(result['mail_read'])
   self.assertFalse(result['send_enabled'])
   self.assertFalse(result['real_network_used'])
 def test_cross_owner_rejected(self):
  with self.assertRaises(Exception):
   AUTH.auth_once(self.db,self.root,'usr_alex','mail_iris',synthetic=True)
 def test_production_disabled(self):
  with patch.dict(os.environ,{'CRM_TEST_MODE':'0'}):
   with self.assertRaises(AUTH.AuthSupervisorDenied):
    AUTH.auth_once(self.db,self.root,'usr_iris','mail_iris',synthetic=True)
