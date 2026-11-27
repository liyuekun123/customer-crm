import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from multi_sales_mailbox_engine_registry import MailboxContext, EngineRegistry, MailboxEngineError
from multi_sales_legacy_engine_context import (
    bootstrap_environment, assert_legacy_import_safe, assert_engine_identity, LegacyContextError)

ROOT = Path(__file__).resolve().parents[2] / 'luoke-email-mcp'


class LegacyContextTests(unittest.TestCase):
    def test_alex_iris_contexts_do_not_share_queue_or_credentials(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td)/'legacy'
            root.mkdir()
            (root/'email_service.py').write_text('# fixture')
            contexts=[MailboxContext('mail_alex','usr_alex','alex@lanjingchemical.com',
                                     Path(td)/'alex.db','vault:alex'),
                      MailboxContext('mail_iris','usr_iris','iris@lanjingchemical.com',
                                     Path(td)/'iris.db','vault:iris')]
            reg=EngineRegistry(lambda c:c)
            envs=[]
            for ctx,secret in zip(contexts,['alex-private','iris-private']):
                reg.get(ctx)
                env=bootstrap_environment(ctx,secret,root=root,base_env={'MAIL_USER':'wrong',
                    'MAIL_PASS':'old', 'MAIL_ENV_FILE':'/legacy/.env'})
                envs.append(env)
                assert_engine_identity(ctx,SimpleNamespace(MAIL_USER=env['MAIL_USER'],
                    DB_PATH=env['QUEUE_DB']))
            self.assertNotEqual(envs[0]['MAIL_PASS'],envs[1]['MAIL_PASS'])
            self.assertNotEqual(envs[0]['QUEUE_DB'],envs[1]['QUEUE_DB'])
            self.assertNotEqual(envs[0]['MAIL_ENV_FILE'], '/legacy/.env')
            with self.assertRaises(MailboxEngineError):
                reg.get(MailboxContext('mail_iris','usr_iris','iris@lanjingchemical.com',
                                       Path(td)/'alex.db','vault:iris'))
            with self.assertRaises(LegacyContextError):
                assert_engine_identity(contexts[0],SimpleNamespace(
                    MAIL_USER=envs[1]['MAIL_USER'],DB_PATH=envs[1]['QUEUE_DB']))

    def test_refuse_imported_singletons_and_missing_secret(self):
        with self.assertRaises(LegacyContextError):
            assert_legacy_import_safe({'config','sys'})
        assert_legacy_import_safe({'sys','json'})
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);(root/'email_service.py').write_text('# fixture')
            ctx=MailboxContext('mail_alex','usr_alex','alex@lanjingchemical.com',
                               root/'isolated.db','vault:alex')
            with self.assertRaises(LegacyContextError):
                bootstrap_environment(ctx,'',root=root,base_env={})
            with self.assertRaises(LegacyContextError):
                bootstrap_environment(ctx,'pass',root=root,base_env={}) if False else bootstrap_environment(
                    MailboxContext('mail_alex','usr_alex','alex@lanjingchemical.com',
                                   root/'outbox.db','vault:alex'),'pass',root=root,base_env={})


if __name__=='__main__':unittest.main()
