import os,unittest
from unittest.mock import patch
from test_multi_sales_m660_process_workers import PerAccountProcessTests
import multi_sales_mailbox_auth_supervisor as SUP

class AuthSupervisorSafety(PerAccountProcessTests):
 def test_invalid_timeout_before_process_launch(self):
  for value in (0,-1,16,True,'10'):
   with patch.object(SUP.subprocess,'Popen') as launch:
    with self.assertRaises(SUP.AuthSupervisorDenied):
     SUP.auth_once(self.db,self.root,'usr_iris','mail_iris',synthetic=True,timeout=value)
    launch.assert_not_called()
 def test_forged_receipt_not_accepted(self):
  with patch.object(SUP.IPC,'verify',return_value={'request_nonce':'fake','result':{'ok':True}}):
   with self.assertRaises(SUP.AuthSupervisorDenied):
    SUP.auth_once(self.db,self.root,'usr_iris','mail_iris',synthetic=True)
 def test_real_sender_denied(self):
  self.conn.execute("UPDATE channel_accounts SET address_normalized='iris@real.example' WHERE id='mail_iris'")
  self.conn.commit()
  with patch.object(SUP.subprocess,'Popen') as launch:
   with self.assertRaises(SUP.AuthSupervisorDenied):
    SUP.auth_once(self.db,self.root,'usr_iris','mail_iris',synthetic=True)
   launch.assert_not_called()
