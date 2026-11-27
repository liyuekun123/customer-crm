import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from multi_sales_mail_hub_runtime_m659 import RuntimeSpec
from multi_sales_mailbox_child_bootstrap import descriptor,sanitized_parent_environment,synthetic_child_command,real_child_credential,ChildBootstrapDenied

class ChildBootstrapTests(unittest.TestCase):
    def spec(self,sender):
        return RuntimeSpec('acc_alex','usr_alex',sender,'slot',Path('/tmp/slot/control'),Path('/tmp/slot/queue'),
            'com.lanjing.crm.mailhub.4193.slot',sender)
    def test_parent_never_inherits_secrets(self):
        with patch.dict(os.environ,{'MAIL_PASS':'DO_NOT_COPY','MAIL_USER':'other@example.test','LANJING_MAILHUB_M670_SMTP_RELEASE_ENABLED':'1'}):
            env=sanitized_parent_environment()
        self.assertFalse(set(env)&{'MAIL_PASS','MAIL_USER','QUEUE_DB','LANJING_MAILHUB_M670_SMTP_RELEASE_ENABLED'})
    def test_child_argv_contains_no_credentials(self):
        with tempfile.TemporaryDirectory() as root,patch.dict(os.environ,{'CRM_TEST_MODE':'1'}):
            path=Path(root)
            args=synthetic_child_command(self.spec('alex@example.test'),path/'crm.db',path,'python',path/'worker.py')
            self.assertNotIn('MAIL_PASS',' '.join(args))
            self.assertNotIn('keychain',' '.join(args))
            self.assertIn('--account-id',args)
    def test_real_mailbox_never_launches_in_synthetic_mode(self):
        with tempfile.TemporaryDirectory() as root,patch.dict(os.environ,{'CRM_TEST_MODE':'1'}):
            with self.assertRaises(ChildBootstrapDenied):
                synthetic_child_command(self.spec('alex@lanjingchemical.com'),Path(root)/'crm.db',Path(root),'python',Path(root)/'worker.py')
    def test_real_keychain_uncommissioned(self):
        with self.assertRaises(ChildBootstrapDenied):real_child_credential()
    def test_credential_descriptor_not_secret(self):
        identity=descriptor(self.spec('alex@example.test'))
        self.assertEqual(identity.keychain_account,'alex@example.test')
        self.assertFalse(hasattr(identity,'password'))

if __name__=='__main__':unittest.main()
