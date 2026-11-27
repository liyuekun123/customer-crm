import unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
import multi_sales_mailbox_readonly_pipeline as PIPE

class FakeIMAP:
 def login(self,user,password):
  if password!='fake-secret':raise AssertionError('wrong vault secret')
  return ('OK',[])
 def select(self,folder,readonly=False):
  if folder!='INBOX' or not readonly:raise AssertionError('not read only')
  return ('OK',[b'1'])
 def search(self,*args):return ('OK',[b'1'])
 def logout(self):pass

class PipelineTests(unittest.TestCase):
 def setUp(self):
  self.spec=SimpleNamespace(account_id='a',owner_user_id='u',sender='a@example.test',slot='s',keychain_account='a@example.test')
 def test_disabled(self):
  with self.assertRaises(PIPE.ReadonlyPipelineDenied):
   PIPE.execute(Path('/tmp/db'),Path('/tmp/root'),'u','a',self.spec)
 def test_vault_to_imap(self):
  with patch.object(PIPE.VAULT,'load_for_worker',return_value='fake-secret') as load,patch.object(PIPE.IMAP,'RuntimeSpec',type(self.spec)):
   result=PIPE.execute(Path('/tmp/db'),Path('/tmp/root'),'u','a',self.spec,enabled=True,imap_factory=lambda *a,**k:FakeIMAP())
  self.assertTrue(result['authenticated'])
  self.assertFalse(result['mail_read'])
  self.assertTrue(result['readonly'])
  load.assert_called_once()
 def test_vault_failure_closed(self):
  with patch.object(PIPE.VAULT,'load_for_worker',side_effect=PIPE.VAULT.ServerCredentialDenied('no')):
   with self.assertRaises(PIPE.ReadonlyPipelineDenied):
    PIPE.execute(Path('/tmp/db'),Path('/tmp/root'),'u','a',self.spec,enabled=True,imap_factory=lambda *a,**k:FakeIMAP())
