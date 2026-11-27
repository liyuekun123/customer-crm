"""No network, no SMTP, no production DB; two actual legacy imports."""
import tempfile
import unittest
from pathlib import Path
from multi_sales_mailbox_engine_registry import MailboxContext
from multi_sales_legacy_engine_worker import probe_original_engine, SAFE_FUNCTIONS
from multi_sales_legacy_engine_context import LegacyContextError

LEGACY=Path(__file__).resolve().parents[2]/'luoke-email-mcp'

class LegacyWorkerTests(unittest.TestCase):
    def test_alex_iris_separate_process_imports(self):
        with tempfile.TemporaryDirectory() as td:
            outcomes=[]
            for who in ('alex','iris'):
                ctx=MailboxContext('mail_'+who,'usr_'+who,
                    who+'@lanjingchemical.com',Path(td)/(who+'.db'),
                    'vault:'+who)
                outcome=probe_original_engine(ctx,'synthetic-secret-'+who,
                    root=LEGACY,timeout=18)
                self.assertEqual(outcome['sender'],ctx.sender)
                self.assertEqual(outcome['queue'],str(ctx.queue_path.resolve()))
                self.assertEqual(set(outcome['functions']),set(SAFE_FUNCTIONS))
                outcomes.append(outcome)
            self.assertNotEqual(outcomes[0]['queue'],outcomes[1]['queue'])
            self.assertFalse(any(Path(td).glob('*.db')))

    def test_no_credentials_and_wrong_engine_refused(self):
        with tempfile.TemporaryDirectory() as td:
            ctx=MailboxContext('mail_alex','usr_alex','alex@lanjingchemical.com',
                               Path(td)/'alex.db','vault:alex')
            with self.assertRaises(LegacyContextError):
                probe_original_engine(ctx,'',root=LEGACY,timeout=18)
            with self.assertRaises(LegacyContextError):
                probe_original_engine(ctx,'synthetic',root=Path(td),timeout=18)

if __name__=='__main__':unittest.main()
