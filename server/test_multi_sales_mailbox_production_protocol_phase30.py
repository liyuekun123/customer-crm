import io,json,os,unittest
from pathlib import Path
from unittest.mock import patch
import multi_sales_mailbox_production_readonly_child as CHILD
import multi_sales_mailbox_ipc_auth as IPC
from types import SimpleNamespace

class ProductionProtocolTests(unittest.TestCase):
 def test_disabled_before_vault_or_registry(self):
  with patch.dict(os.environ,{'CRM_TEST_MODE':'1','LANJING_4193_IMAP_AUTH_COMMISSIONED':'1','LANJING_4193_PRODUCTION_READONLY_CHILD':'1'}),patch.object(CHILD.HUB,'inspect_readonly') as registry:
   with self.assertRaises(CHILD.ProductionReadonlyDenied):
    CHILD.production_serve(Path('/tmp/fake.db'),Path('/tmp/fake'),'owner','mail')
   registry.assert_not_called()
 def test_production_signed_ipc_fake_vault_and_fake_tls(self):
  key=b'k'*32
  identity={'account_id':'mail','owner':'owner','slot':'slot'}
  request=IPC.sign(key,identity,{'action':'auth_only'})
  stdin=io.StringIO(json.dumps({'ipc_bootstrap_key':key.hex()})+'\n'+json.dumps(request)+'\n')
  stdout=io.StringIO()
  spec=SimpleNamespace(owner_user_id='owner',account_id='mail',slot='slot',sender='owner@example.test')
  result={'ok':True,'account_id':'mail','slot':'slot','sender':spec.sender,'authenticated':True,'mail_read':False,'readonly':True,'send_enabled':False}
  with patch.dict(os.environ,{'CRM_TEST_MODE':'0','LANJING_4193_IMAP_AUTH_COMMISSIONED':'1','LANJING_4193_PRODUCTION_READONLY_CHILD':'1'}),patch.object(CHILD,'assert_crm_vault_root'),patch.object(CHILD.HUB,'inspect_readonly',return_value={'owner':'owner'}),patch.object(CHILD.RUNTIME,'spec_for',return_value=spec),patch.object(CHILD,'run_auth',return_value=result) as auth,patch.object(CHILD.sys,'stdin',stdin),patch.object(CHILD.sys,'stdout',stdout):
   CHILD.production_serve(Path('/tmp/fake.db'),Path('/tmp/fake'),'owner','mail')
  lines=stdout.getvalue().splitlines()
  self.assertEqual(len(lines),2)
  ready=IPC.verify(key,identity,json.loads(lines[0]),set())
  self.assertEqual(ready['phase'],'ready')
  receipt=IPC.verify(key,identity,json.loads(lines[1]),set())
  self.assertEqual(receipt['request_nonce'],request['nonce'])
  self.assertTrue(receipt['result']['authenticated'])
  self.assertTrue(receipt['result']['real_network_used'])
  self.assertNotIn('password',str(receipt))
  auth.assert_called_once()
 def test_wrong_ipc_action_never_opens_vault(self):
  key=b'k'*32
  identity={'account_id':'mail','owner':'owner','slot':'slot'}
  request=IPC.sign(key,identity,{'action':'send'})
  stdin=io.StringIO(json.dumps({'ipc_bootstrap_key':key.hex()})+'\n'+json.dumps(request)+'\n')
  spec=SimpleNamespace(owner_user_id='owner',account_id='mail',slot='slot',sender='owner@example.test')
  with patch.dict(os.environ,{'CRM_TEST_MODE':'0','LANJING_4193_IMAP_AUTH_COMMISSIONED':'1','LANJING_4193_PRODUCTION_READONLY_CHILD':'1'}),patch.object(CHILD,'assert_crm_vault_root'),patch.object(CHILD.HUB,'inspect_readonly',return_value={}),patch.object(CHILD.RUNTIME,'spec_for',return_value=spec),patch.object(CHILD,'run_auth') as auth,patch.object(CHILD.sys,'stdin',stdin),patch.object(CHILD.sys,'stdout',io.StringIO()):
   with self.assertRaises(CHILD.ProductionReadonlyDenied):
    CHILD.production_serve(Path('/tmp/fake.db'),Path('/tmp/fake'),'owner','mail')
  auth.assert_not_called()
