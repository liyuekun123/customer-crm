"""Step 2 acceptance: third employee, Vault and real isolated engine children.

Disposable CRM + fake mailbox identities only. No live network/mail/queue.
"""
import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from starlette.testclient import TestClient

import iris_email_bridge as BRIDGE
import multi_sales_smtp_settings_m736 as SETTINGS
import multi_sales_vault_bootstrap_http_auth as AUTH
from multi_sales_mailbox_runtime_pool import RuntimePool, RuntimeDenied
from test_multi_sales_m722_unified_imap_shadow import SinglePortShadowTests

KEY=b'synthetic-step-2-owner-hmac-do-not-deploy-key'
LEGACY=Path(__file__).resolve().parents[2]/'luoke-email-mcp'

class ThreeAccountVaultRuntimeTests(unittest.TestCase):
    def setUp(self):
        fixture=SinglePortShadowTests('test_disabled_in_production_never_reads_an_actual_account')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fx=fixture
        self.db=fixture.db
        self.root=self.db.parent/'runtime'
        self.root.mkdir(mode=0o700,exist_ok=True)
        self.fx.conn.execute("""INSERT INTO crm_users(
            id,username,display_name,role,status)
            VALUES('usr_new','new@example.test','New','sales','active')""")
        # Future employee has no physical mail port or Keychain enrollment;
        # saving encrypted credentials must still work.
        self.fx.conn.execute("""INSERT INTO channel_accounts(
            id,company_id,channel,address_normalized,verification_status,enabled)
            VALUES('mail_new','LANJING','email','new@example.test','pending',0)""")
        self.fx.conn.execute("""INSERT INTO user_channel_bindings(
            user_id,account_id,permission,is_default,active)
            VALUES('usr_new','mail_new','owner',1,1)""")
        self.fx.conn.commit()
        self.accounts=(('usr_alex','mail_alex_lanjing'),
                       ('usr_iris','mail_iris'),('usr_new','mail_new'))
        keydir=self.db.parent/'key-outside-runtime'
        p=patch.object(SETTINGS.VAULT,'key_directory',return_value=keydir)
        p.start();self.addCleanup(p.stop)
        self.pool=RuntimePool(self.db,self.root,LEGACY)
        self.addCleanup(self.pool.close_all)

    def _save(self,owner,account,secret):
        spec=SETTINGS.resolve_owner_spec(self.db,self.root,owner,account)
        payload={'smtp_host':'smtp.hostinger.com','smtp_port':465,
                 'security':'ssl_tls','smtp_login':spec.sender,
                 'password':secret,'credential_mode':'create',
                 'expected_revision':None}
        return SETTINGS.save(self.db,self.root,owner,account,payload)

    def _provision(self):
        for owner,account in self.accounts:
            self._save(owner,account,'FAKE-'+account)

    def _verify_new_employee(self):
        self.fx.conn.execute(
            "UPDATE channel_accounts SET verification_status='verified',enabled=1 WHERE id='mail_new'")
        self.fx.conn.execute("""INSERT INTO mailbox_transport_profiles(
            mailbox_account_id,transport_key,status)
            VALUES('mail_new','http://127.0.0.1:4193','ready')""")
        self.fx.conn.commit()

    def test_three_employees_can_configure_without_legacy_port_or_keychain(self):
        self._provision()
        paths=[]
        for owner,account in self.accounts:
            spec=SETTINGS.resolve_owner_spec(self.db,self.root,owner,account)
            state=SETTINGS.view(self.root,spec)
            self.assertEqual(state['credential'],'present')
            self.assertEqual(state['credential_storage'],'crm_encrypted_vault')
            self.assertFalse(state['can_send'])
            paths.append(SETTINGS._location(self.root,spec)[1])
            self.assertNotIn('FAKE-'+account,paths[-1].read_text())
        self.assertEqual(len(set(paths)),3)
        self.assertFalse((self.root/'mail_new'/'outbox.db').exists())
        for owner,account in self.accounts:
            other=next(a for a,_ in self.accounts if a!=owner)
            with self.assertRaises(SETTINGS.SMTPSettingsRefused):
                SETTINGS.resolve_owner_spec(self.db,self.root,other,account)

    def test_all_three_original_engine_processes_run_isolated_and_revoke(self):
        self._provision()
        with self.assertRaises(RuntimeDenied):
            self.pool.activate('usr_new','mail_new',enabled=True)
        self._verify_new_employee()
        snapshots=[self.pool.activate(owner,account,enabled=True)
                   for owner,account in self.accounts]
        self.assertEqual(len(self.pool._running),3)
        self.assertEqual(len({w.proc.pid for w in self.pool._running.values()}),3)
        self.assertEqual(len({w.ctx.queue_path for w in self.pool._running.values()}),3)
        self.assertTrue(all(row['original_engine'] and not row['send_enabled']
                            and not row['imap_enabled'] for row in snapshots))
        self.assertEqual(self.pool.activate('usr_iris','mail_iris',enabled=True)
                         ['account_id'],'mail_iris')
        before=self.pool._running['mail_iris'].proc.pid
        self.assertEqual(self.pool._running['mail_iris'].proc.pid,before)
        with self.assertRaises(RuntimeDenied):
            self.pool.activate('usr_iris','mail_alex_lanjing',enabled=True)
        # Denied foreign access cannot terminate the legitimate Alex worker.
        self.assertIn('mail_alex_lanjing',self.pool._running)
        self.assertIn('mail_iris',self.pool._running)
        self.fx.conn.execute(
            "UPDATE crm_users SET status='suspended' WHERE id='usr_iris'")
        self.fx.conn.commit()
        with self.assertRaises(RuntimeDenied):
            self.pool.activate('usr_iris','mail_iris',enabled=True)
        self.assertNotIn('mail_iris',self.pool._running)
        self.assertIn('mail_new',self.pool._running)
        with self.assertRaises(RuntimeDenied):
            self.pool.activate('usr_new','mail_new',enabled=False)

    def test_password_rotation_restarts_only_its_worker(self):
        self._provision()
        self._verify_new_employee()
        for owner,account in self.accounts:
            self.pool.activate(owner,account,enabled=True)
        before={k:w.proc.pid for k,w in self.pool._running.items()}
        owner,account=self.accounts[2]
        spec=SETTINGS.resolve_owner_spec(self.db,self.root,owner,account)
        revision=SETTINGS.view(self.root,spec)['revision']
        SETTINGS.save(self.db,self.root,owner,account,{
            'smtp_host':'smtp.hostinger.com','smtp_port':465,
            'security':'ssl_tls','smtp_login':spec.sender,
            'password':'ROTATED-FAKE','credential_mode':'replace',
            'expected_revision':revision})
        self.pool.activate(owner,account,enabled=True)
        after={k:w.proc.pid for k,w in self.pool._running.items()}
        self.assertNotEqual(before[account],after[account])
        for _,other in self.accounts[:2]:self.assertEqual(before[other],after[other])

    def test_real_4193_signed_route_three_owner_isolation(self):
        self._provision()
        self._verify_new_employee()
        p1=patch.object(BRIDGE,'CRM_DB',self.db)
        p2=patch.object(BRIDGE,'VAULT_RUNTIME_POOL',self.pool)
        p3=patch.object(AUTH.HUB,'_key',return_value=KEY)
        p4=patch.dict(os.environ,{
            'LANJING_4193_VAULT_WORKER_BOOTSTRAP_ENABLED':'1',
            'LANJING_4193_PERSISTENT_RUNTIME_ENABLED':'1'})
        for p in (p1,p2,p3,p4):p.start();self.addCleanup(p.stop)
        client=TestClient(BRIDGE.app)
        self.addCleanup(client.close)
        for owner,account in self.accounts:
            url=AUTH.target(account)
            headers=AUTH.signed_headers(account,owner,key=KEY)
            response=client.get(url,headers=headers)
            self.assertEqual(response.status_code,200,response.text)
            self.assertTrue(response.json()['running'])
            for other_owner,other_account in self.accounts:
                if other_account==account:continue
                denied=client.get(AUTH.target(other_account),headers=headers)
                self.assertEqual(denied.status_code,401)
        self.assertEqual(client.get(AUTH.target('mail_iris')).status_code,401)
        self.assertEqual(len(self.pool._running),3)

    def test_step3_original_engine_independent_imap_mime_and_duplicate_cursor(self):
        test_mode=patch.dict(os.environ,{'CRM_TEST_MODE':'1'})
        test_mode.start();self.addCleanup(test_mode.stop)
        self._provision()
        self._verify_new_employee()
        for actor,account in self.accounts:
            result=self.pool.scan_inbox(actor,account,stream='replies',
                after_uid=0,limit=10,synthetic=True,enabled=True)
            scan=result['scan']
            self.assertEqual(scan['uidvalidity'],'123456')
            self.assertEqual(scan['records'][0]['uid'],'7')
            self.assertIn(scan['records'][0]['kind'],
                          ('reply','auto_reply','mailbox_only'))
            self.assertFalse(result['smtp_messages_sent'])
            replay=self.pool.scan_inbox(actor,account,stream='replies',
                after_uid=7,limit=10,synthetic=True,enabled=True)
            self.assertEqual(replay['scan']['records'],[])
            bounces=self.pool.scan_inbox(actor,account,stream='bounces',
                after_uid=0,limit=10,synthetic=True,enabled=True)
            self.assertEqual(bounces['scan']['records'][0]['kind'],'ignored')
        with self.assertRaises(RuntimeDenied):
            self.pool.scan_inbox('usr_alex','mail_iris',stream='replies',
                after_uid=0,synthetic=True,enabled=True)
        self.assertEqual(len(self.pool._running),3)

if __name__=='__main__':unittest.main()
