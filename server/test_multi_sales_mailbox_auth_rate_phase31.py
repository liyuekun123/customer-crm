import unittest
from unittest.mock import patch
import multi_sales_mailbox_auth_supervisor as SUP

class ProductionRateTests(unittest.TestCase):
 def setUp(self):
  SUP._ATTEMPTS.clear()
  SUP._ACTIVE.clear()
 def test_concurrent_owner_denied(self):
  token=SUP._claim('alex','mail')
  with self.assertRaisesRegex(SUP.AuthSupervisorDenied,'already running'):
   SUP._claim('alex','mail')
  SUP._release(token)
 def test_three_attempts_per_ten_minutes(self):
  for i in range(3):
   SUP._release(SUP._claim('iris','mail'))
  with self.assertRaisesRegex(SUP.AuthSupervisorDenied,'rate limited'):
   SUP._claim('iris','mail')
 def test_different_accounts_independent(self):
  first=SUP._claim('alex','mail-a')
  second=SUP._claim('iris','mail-b')
  SUP._release(first);SUP._release(second)
 def test_launch_failure_releases_claim(self):
  with patch.dict(SUP.os.environ,{'CRM_TEST_MODE':'0','CRM_EMPLOYEE_IMAP_AUTH_PROBE_ENABLED':'1','LANJING_4193_IMAP_AUTH_COMMISSIONED':'1'}),patch('multi_sales_mailbox_production_readonly_child.assert_crm_vault_root'),patch.object(SUP.HUB,'inspect_readonly',return_value={}),patch.object(SUP.RUNTIME,'spec_for',return_value=type('Spec',(),{'slot':'slot','sender':'sender'})()),patch.object(SUP.PROCESS_LIMIT,'claim',return_value=99),patch.object(SUP.PROCESS_LIMIT,'release') as release,patch.object(SUP.subprocess,'Popen',side_effect=OSError('private failure')):
   with self.assertRaisesRegex(SUP.AuthSupervisorDenied,'Child launch unavailable'):
    SUP.auth_once('/tmp/db','/tmp/root','alex','mail',production=True)
  release.assert_called_once_with(99)
