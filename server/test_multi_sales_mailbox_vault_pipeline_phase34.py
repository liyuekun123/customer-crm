"""Real AES-GCM sealed fixture -> real owner Vault loader -> real IMAP auth_only."""
import os,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
import multi_sales_mailbox_server_vault as V
import multi_sales_mailbox_readonly_pipeline as P
import multi_sales_smtp_vault_m737 as CRYPTO
import multi_sales_mail_hub_runtime_m659 as R

class FakeIMAP:
 def __init__(self):self.calls=[]
 def login(self,user,password):
  self.calls.append('login')
  if user!='owner@example.test' or password!='temporary-test-only-secret':raise AssertionError('wrong credential')
  return ('OK',[])
 def logout(self):self.calls.append('logout')
 def select(self,*a,**kw):raise AssertionError('SELECT forbidden')
 def search(self,*a,**kw):raise AssertionError('SEARCH forbidden')
 def fetch(self,*a,**kw):raise AssertionError('FETCH forbidden')
 def store(self,*a,**kw):raise AssertionError('STORE forbidden')

class VaultPipelineE2E(unittest.TestCase):
 def test_real_encryption_real_loader_real_auth_only_fake_imap(self):
  with tempfile.TemporaryDirectory() as tmp:
   root=Path(tmp)
   spec=R.RuntimeSpec('mail','owner','owner@example.test','a'*64,root/'control',root/'queue','test-service','owner@example.test')
   record={'version':1,'account_id':'mail','owner_user_id':'owner','mailbox':spec.sender,'smtp_host':'smtp.example.test','smtp_port':465,'security':'ssl_tls','smtp_login':spec.sender}
   aad=V.SETTINGS._aad(record)
   key=b'T'*32
   record.update(CRYPTO.seal('temporary-test-only-secret',aad,key=key))
   client=FakeIMAP()
   with patch.object(V.SETTINGS,'resolve_owner_spec',return_value=spec),patch.object(V.SETTINGS,'_load',return_value=record),patch.object(CRYPTO,'master_key',return_value=key):
    result=P.execute(root/'db',root,'owner','mail',spec,enabled=True,imap_factory=lambda *a,**kw:client)
   self.assertTrue(result['authenticated'])
   self.assertFalse(result['mail_read'])
   self.assertFalse(result['send_enabled'])
   self.assertEqual(client.calls,['login','logout'])
 def test_wrong_owner_fails_before_decryption(self):
  with tempfile.TemporaryDirectory() as tmp:
   root=Path(tmp)
   spec=R.RuntimeSpec('mail','owner','owner@example.test','a'*64,root/'control',root/'queue','test-service','owner@example.test')
   with patch.object(V.SETTINGS,'resolve_owner_spec',return_value=spec),patch.object(V.SETTINGS,'_load') as read:
    with self.assertRaises(P.ReadonlyPipelineDenied):
     P.execute(root/'db',root,'other','mail',spec,enabled=True,imap_factory=lambda *a,**kw:FakeIMAP())
    read.assert_not_called()
