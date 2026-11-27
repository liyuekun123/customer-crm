import unittest
from multi_sales_mailbox_ipc_auth import sign,verify,IPCDenied
class IPCAuthTests(unittest.TestCase):
 def setUp(self):
  self.key=b'fictional-secret-32-bytes-1234567';self.identity={'account_id':'fake_alex','owner':'usr_alex','slot':'slot_alex'}
 def test_signed_roundtrip_and_replay(self):
  env=sign(self.key,self.identity,{'action':'ping'});seen=set()
  self.assertEqual(verify(self.key,self.identity,env,seen),{'action':'ping'})
  with self.assertRaises(IPCDenied):verify(self.key,self.identity,env,seen)
 def test_wrong_account(self):
  env=sign(self.key,self.identity,{'action':'ping'})
  with self.assertRaises(IPCDenied):verify(self.key,dict(self.identity,account_id='fake_iris'),env,set())
 def test_tamper(self):
  env=sign(self.key,self.identity,{'action':'ping'});env['payload']={'action':'smtp_send'}
  with self.assertRaises(IPCDenied):verify(self.key,self.identity,env,set())
 def test_expired(self):
  env=sign(self.key,self.identity,{'action':'ping'},issued_at=100)
  with self.assertRaises(IPCDenied):verify(self.key,self.identity,env,set(),now=200)
if __name__=='__main__':unittest.main()
