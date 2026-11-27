import tempfile
import unittest
from pathlib import Path
from multi_sales_mailbox_engine_registry import MailboxContext
from multi_sales_legacy_engine_worker import persistent_restart_probe

LEGACY=Path(__file__).resolve().parents[2]/'luoke-email-mcp'

class RestartTests(unittest.TestCase):
    def test_two_accounts_reboot_and_keep_isolated_identity(self):
        with tempfile.TemporaryDirectory() as td:
            for who in ('alex','iris'):
                ctx=MailboxContext('mail_'+who,'usr_'+who,
                    who+'@lanjingchemical.com',Path(td)/(who+'.db'),'vault:'+who)
                result=persistent_restart_probe(ctx,'synthetic-'+who,root=LEGACY)
                self.assertEqual(result['restarts'],1)
                self.assertEqual(len(result['snapshots']),2)
                self.assertEqual(result['snapshots'][0],result['snapshots'][1])
            self.assertFalse(list(Path(td).glob('*.db')))

if __name__=='__main__':unittest.main()
