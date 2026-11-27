import os,unittest
from pathlib import Path
from unittest.mock import patch
import multi_sales_mailbox_production_readonly_child as CHILD

class ProductionChildTests(unittest.TestCase):
 def test_default_disabled(self):
  with self.assertRaises(CHILD.ProductionReadonlyDenied):
   CHILD.run_auth(Path('/tmp/no.db'),Path('/tmp/no'),'usr_alex','mail_alex_lanjing')
 def test_test_mode_requires_injected_io(self):
  with patch.dict(os.environ,{'LANJING_4193_PRODUCTION_READONLY_CHILD':'1','CRM_TEST_MODE':'1'}):
   with self.assertRaises(CHILD.ProductionReadonlyDenied):
    CHILD.run_auth(Path('/tmp/no.db'),Path('/tmp/no'),'usr_alex','mail_alex_lanjing',enabled=True)
 def test_owner_binding_and_pipeline_dispatch(self):
  from types import SimpleNamespace
  info={'ok':True}
  spec=SimpleNamespace(account_id='mail_iris',owner_user_id='usr_iris')
  with patch.dict(os.environ,{'LANJING_4193_PRODUCTION_READONLY_CHILD':'1','CRM_TEST_MODE':'1'}),patch.object(CHILD.HUB,'inspect_readonly',return_value=info),patch.object(CHILD.RUNTIME,'spec_for',return_value=spec),patch.object(CHILD.PIPE,'execute',return_value={'ok':True,'readonly':True}) as execute:
   result=CHILD.run_auth(Path('/tmp/test.db'),Path('/tmp/root'),'usr_iris','mail_iris',enabled=True,credential_reader=lambda *a:None,imap_factory=lambda *a:None)
   self.assertTrue(result['readonly']);execute.assert_called_once()
 def test_wrong_owner_rejected_before_pipeline(self):
  from types import SimpleNamespace
  with patch.dict(os.environ,{'LANJING_4193_PRODUCTION_READONLY_CHILD':'1','CRM_TEST_MODE':'1'}),patch.object(CHILD.HUB,'inspect_readonly',return_value={'ok':True}),patch.object(CHILD.RUNTIME,'spec_for',return_value=SimpleNamespace(account_id='mail_iris',owner_user_id='usr_alex')),patch.object(CHILD.PIPE,'execute') as execute:
   with self.assertRaises(CHILD.ProductionReadonlyDenied):
    CHILD.run_auth(Path('/tmp/test.db'),Path('/tmp/root'),'usr_iris','mail_iris',enabled=True,credential_reader=lambda *a:None,imap_factory=lambda *a:None)
   execute.assert_not_called()
