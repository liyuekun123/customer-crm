import unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
import multi_sales_mailbox_server_vault as VAULT

class ServerVaultTests(unittest.TestCase):
 def setUp(self):
  self.spec=SimpleNamespace(account_id='a',owner_user_id='u',sender='a@example.test',slot='s')
  self.db=Path('/tmp/fake.db');self.root=Path('/tmp/fake-root')
 def test_default_denied(self):
  with self.assertRaises(VAULT.ServerCredentialDenied):
   VAULT.load_for_worker(self.db,self.root,'u','a',self.spec)
 def test_mock_encrypted_record(self):
  record={'fake':'sealed'}
  with patch.object(VAULT.SETTINGS,'resolve_owner_spec',return_value=self.spec),patch.object(VAULT.SETTINGS,'_load',return_value=record),patch.object(VAULT.SETTINGS,'_aad',return_value=b'bound'):
   result=VAULT.load_for_worker(self.db,self.root,'u','a',self.spec,enabled=True,reader=lambda r,a:'synthetic-secret')
  self.assertEqual(result,'synthetic-secret')
 def test_cross_owner_denied(self):
  with patch.object(VAULT.SETTINGS,'resolve_owner_spec',return_value=self.spec):
   with self.assertRaises(VAULT.ServerCredentialDenied):
    VAULT.load_for_worker(self.db,self.root,'other','a',self.spec,enabled=True,reader=lambda *a:'synthetic-secret')
if __name__=='__main__':unittest.main()
