"""Synthetic vault lifecycle + actual original engine import. No network."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import multi_sales_mailbox_server_vault as VAULT
import multi_sales_smtp_settings_m736 as SETTINGS
from multi_sales_mailbox_engine_registry import MailboxContext
from multi_sales_legacy_engine_worker import probe_owner_vault_engine
from multi_sales_legacy_engine_context import LegacyContextError

LEGACY=Path(__file__).resolve().parents[2]/'luoke-email-mcp'

class VaultLifecycleTests(unittest.TestCase):
    def test_two_owners_revoke_and_rotate(self):
        with tempfile.TemporaryDirectory() as td:
            state={'alex':{'enabled':True,'password':'alex-old'},
                   'iris':{'enabled':True,'password':'iris-old'}}
            contexts={who:MailboxContext('mail_'+who,'usr_'+who,
                who+'@lanjingchemical.com',Path(td)/(who+'.db'),'vault:'+who)
                for who in state}
            def resolve(db,root,actor,account):
                who=actor.removeprefix('usr_')
                ctx=contexts.get(who)
                if not ctx or not state[who]['enabled'] or account!=ctx.account_id:
                    raise SETTINGS.SMTPSettingsRefused('owner revoked')
                return SimpleNamespace(account_id=ctx.account_id,
                    owner_user_id=ctx.owner_user_id,sender=ctx.sender,
                    queue_path=ctx.queue_path,slot=who)
            def sealed(root,spec):return {'account':spec.slot}
            def decrypt(record,aad):return state[record['account']]['password']
            with patch.object(SETTINGS,'resolve_owner_spec',side_effect=resolve),\
                 patch.object(SETTINGS,'_load',side_effect=sealed),\
                 patch.object(SETTINGS,'_aad',return_value=b'synthetic-aad'):
                for who in state:
                    result=probe_owner_vault_engine(contexts[who],database=Path(td)/'fake.db',
                        runtime_root=Path(td),root=LEGACY,enabled=True,
                        vault_reader=decrypt)
                    self.assertEqual(result['sender'],contexts[who].sender)
                    self.assertTrue(result['imap_fake_exercised'])
                state['alex']['enabled']=False
                with self.assertRaises(SETTINGS.SMTPSettingsRefused):
                    probe_owner_vault_engine(contexts['alex'],database=Path(td)/'fake.db',
                        runtime_root=Path(td),root=LEGACY,enabled=True,vault_reader=decrypt)
                # Iris remains functional after Alex revocation.
                result=probe_owner_vault_engine(contexts['iris'],database=Path(td)/'fake.db',
                    runtime_root=Path(td),root=LEGACY,enabled=True,vault_reader=decrypt)
                self.assertEqual(result['sender'],contexts['iris'].sender)
                state['alex']['enabled']=True
                state['alex']['password']='alex-rotated'
                result=probe_owner_vault_engine(contexts['alex'],database=Path(td)/'fake.db',
                    runtime_root=Path(td),root=LEGACY,enabled=True,vault_reader=decrypt)
                self.assertEqual(result['sender'],contexts['alex'].sender)
                with self.assertRaises(VAULT.ServerCredentialDenied):
                    VAULT.load_for_worker(Path(td)/'fake.db',Path(td),'usr_iris',
                        contexts['alex'].account_id,resolve(None,None,'usr_alex','mail_alex'),
                        enabled=True,reader=decrypt)
            self.assertFalse(list(Path(td).glob('*.db')))

if __name__=='__main__':unittest.main()
