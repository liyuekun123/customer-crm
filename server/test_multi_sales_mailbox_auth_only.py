import unittest
from types import SimpleNamespace
from unittest.mock import patch
import multi_sales_mailbox_imap_readonly as IMAP
import multi_sales_mailbox_readonly_pipeline as PIPE

class AuthOnlyTests(unittest.TestCase):
 def setUp(self):
  self.spec=SimpleNamespace(account_id='mail_iris',owner_user_id='usr_iris',sender='iris@example.test',slot='fake',keychain_account='iris@example.test')
 def test_no_mailbox_operations(self):
  class Client:
   def login(self,username,password):
    self_user.assertEqual(username,'iris@example.test')
    self_user.assertEqual(password,'synthetic-secret')
    return ('OK',[])
   def logout(self):pass
   def select(self,*args,**kwargs):raise AssertionError('SELECT prohibited')
   def search(self,*args,**kwargs):raise AssertionError('SEARCH prohibited')
   def fetch(self,*args,**kwargs):raise AssertionError('FETCH prohibited')
  self_user=self
  with patch.object(IMAP,'RuntimeSpec',type(self.spec)):
   result=IMAP.AccountReadonlyIMAP(self.spec,'synthetic-secret',factory=lambda *a,**k:Client(),enabled=True).auth_only()
  self.assertTrue(result['authenticated']);self.assertFalse(result['mail_read'])
 def test_pipeline_auth_only(self):
  class Client:
   def login(self,*args):return ('OK',[])
   def logout(self):pass
   def select(self,*args):raise AssertionError('no select')
  with patch.object(PIPE.VAULT,'load_for_worker',return_value='synthetic-secret'),patch.object(PIPE.IMAP,'RuntimeSpec',type(self.spec)):
   result=PIPE.execute('/tmp/fake','/tmp/fake','usr_iris','mail_iris',self.spec,enabled=True,imap_factory=lambda *a,**k:Client())
  self.assertTrue(result['authenticated'])
