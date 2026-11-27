import os,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
import multi_sales_mailbox_production_readonly_child as CHILD

class VaultRootTests(unittest.TestCase):
 def test_exact_crm_runtime_path(self):
  with tempfile.TemporaryDirectory() as tmp:
   project=Path(tmp)
   (project/'runtime').mkdir()
   self.assertEqual(CHILD.assert_crm_vault_root(project/'runtime',project_root=project),(project/'runtime').resolve())
   with self.assertRaises(CHILD.ProductionReadonlyDenied):
    CHILD.assert_crm_vault_root(project/'runtime'/'mail_hub_4193',project_root=project)
 def test_symlink_rejected(self):
  with tempfile.TemporaryDirectory() as tmp:
   project=Path(tmp);(project/'target').mkdir()
   (project/'runtime').symlink_to(project/'target')
   with self.assertRaises(CHILD.ProductionReadonlyDenied):
    CHILD.assert_crm_vault_root(project/'runtime',project_root=project)
 def test_production_wrong_root_fails_before_vault(self):
  with patch.dict(os.environ,{'CRM_TEST_MODE':'0','LANJING_4193_PRODUCTION_READONLY_CHILD':'1'}),patch.object(CHILD.HUB,'inspect_readonly') as owner:
   with self.assertRaises(CHILD.ProductionReadonlyDenied):
    CHILD.run_auth(Path('/tmp/fixture.db'),Path('/tmp/incorrect-root'),'usr_iris','mail_iris',enabled=True)
   owner.assert_not_called()
