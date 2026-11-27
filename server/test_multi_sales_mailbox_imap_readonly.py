import unittest
from pathlib import Path
from multi_sales_mail_hub_runtime_m659 import RuntimeSpec
from multi_sales_mailbox_imap_readonly import AccountReadonlyIMAP,ReadonlyIMAPDenied

class FakeIMAP:
 def __init__(self):self.user=None;self.readonly=None
 def login(self,user,password):
  self.user=user
  return ('OK',[])
 def select(self,folder,readonly=False):
  self.readonly=readonly
  if not readonly:raise AssertionError('WRITE SELECT forbidden')
  return ('OK',[b'2'])
 def search(self,*args):return ('OK',[b'1 2'])
 def logout(self):pass

class IMAPReadonlyTests(unittest.TestCase):
 def spec(self,sender):
  return RuntimeSpec('acc','owner',sender,'slot',Path('/tmp/c'),Path('/tmp/q'),'com.lanjing.crm.mailhub.4193.slot',sender)
 def test_disabled(self):
  with self.assertRaises(ReadonlyIMAPDenied):AccountReadonlyIMAP(self.spec('a@example.test'),'fake')
 def test_readonly_and_sender_binding(self):
  fake=FakeIMAP()
  result=AccountReadonlyIMAP(self.spec('a@example.test'),'fake',enabled=True,factory=lambda *a,**k:fake).status()
  self.assertEqual(fake.user,'a@example.test')
  self.assertTrue(fake.readonly)
  self.assertEqual(result['message_count'],2)
  self.assertFalse(result['send_enabled'])
 def test_no_production_factory(self):
  with self.assertRaises(ReadonlyIMAPDenied):AccountReadonlyIMAP(self.spec('a@example.test'),'fake',enabled=True)
if __name__=='__main__':unittest.main()
