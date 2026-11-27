"""Step5 new hub is independent from old Iris; all tests use fake CRM/Vault."""
from __future__ import annotations

import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from starlette.testclient import TestClient

import multi_sales_step3_http as IMAP
import multi_sales_step3_outbound as OUT
import multi_sales_step5_scheduler as SCHEDULER
import multi_sales_employee_transport_protocol as CONTROL
import multi_sales_step5_unified_app as NEW
import multi_sales_mail_hub_m658 as HUB
from test_multi_sales_step3_http_e2e import Stage3OriginalEngineHTTPTests
from test_multi_sales_step3_outbound_e2e import Step3AccountSMTPTests,TEST_KEY


class UnifiedHubIMAPTests(unittest.TestCase):
    def setUp(self):
        stage=Stage3OriginalEngineHTTPTests(
            'test_two_accounts_independent_real_original_mime_and_signed_receipts')
        stage.setUp();self.addCleanup(stage.doCleanups)
        self.stage=stage
        self.app=NEW.create_app(
            database=stage.db,runtime_root=stage.root/'runtime',
            pool=stage.fx.pool,pin_file=stage.pin)
        self.client=TestClient(self.app)
        self.client.__enter__();self.addCleanup(self.client.__exit__,None,None,None)

    def test_two_owner_signed_imap_on_new_non_iris_app(self):
        h=self.client.get('/health')
        self.assertEqual(h.status_code,200)
        self.assertEqual(h.json()['service'],'lanjing-unified-email-hub')
        self.assertFalse(h.json()['smtp_automatically_enabled'])
        for owner,account in self.stage.accounts:
            payload={'folder':'INBOX','lookback':20}
            raw=json.dumps(payload,separators=(',',':')).encode()
            path=IMAP.target(account,'bootstrap')
            resp=self.client.post(path,content=raw,
                headers=IMAP.signed_headers(account,owner,'bootstrap',raw))
            self.assertEqual(resp.status_code,200,resp.text)
            self.assertEqual(resp.json()['uidvalidity'],'123456')
            other_owner=next(x for x,y in self.stage.accounts if y!=account)
            wrong=self.client.post(path,content=raw,
                headers=IMAP.signed_headers(account,other_owner,'bootstrap',raw))
            self.assertEqual(wrong.status_code,401)
        self.assertEqual(len(self.stage.fx.pool._running),2)

    def test_unavailable_vault_is_unhealthy_not_false_healthy_mail_service(self):
        # Reproduce the observed EMFILE condition without opening real files.
        with patch.object(NEW.VAULT,'master_key',
             side_effect=NEW.VAULT.VaultUnavailable('Synthetic EMFILE')):
            with patch.dict(os.environ,{'LANJING_UNIFIED_HUB_PORT':'4193'}):
                result=self.client.get('/health')
        self.assertEqual(result.status_code,503)
        self.assertFalse(result.json()['ok'])
        self.assertFalse(result.json()['signed_control_ready'])
        self.assertEqual(result.json()['service'],'lanjing-unified-email-hub')

    def test_status_uses_crm_vault_not_old_iris_keychain(self):
        key=NEW.VAULT.master_key(create=False)
        for owner,account in self.stage.accounts:
            target=HUB.target(account)
            r=self.client.get(target,headers=HUB.signed_headers(
                account,owner,key=key))
            self.assertEqual(r.status_code,200,r.text)
            self.assertEqual(r.json()['account_id'],account)
            self.assertFalse(r.json()['send_permitted_by_status'])
        owner,account=self.stage.accounts[0]
        foreign=self.client.get(HUB.target(account),headers=HUB.signed_headers(
            account,self.stage.accounts[1][0],key=key))
        self.assertEqual(foreign.status_code,401)

    def test_unsigned_status_and_unrecognized_legacy_routes_blocked(self):
        self.assertEqual(self.client.get(
            '/_internal/mailboxes/mail_iris/status').status_code,401)
        self.assertEqual(self.client.post('/email/send',json={}).status_code,404)
        self.assertEqual(self.client.get('/health').json()['legacy_iris_scheduler_running_here'],False)

    def test_scheduler_cannot_start_in_test_or_without_unique_writer(self):
        with patch.dict(os.environ,{
                SCHEDULER.ENV:'1',
                'LANJING_4193_STEP3_SMTP_RELEASE_ENABLED':'1',
                'LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED':'1',
                'LANJING_UNIFIED_HUB_PORT':'4193',
                'CRM_TEST_MODE':'1'}):
            self.assertFalse(SCHEDULER.commissioned())
            self.assertEqual(SCHEDULER.one_tick(
                self.stage.db,self.stage.root/'runtime',
                self.stage.fx.pool)['claimed'],0)
        self.assertFalse(self.client.get('/health').json()['unified_scheduler_running'])


class UnifiedHubQueueTests(unittest.TestCase):
    def setUp(self):
        fx=Step3AccountSMTPTests(
          'test_account_approved_scheduler_original_engine_single_delivery')
        fx.setUp();self.addCleanup(fx.doCleanups)
        self.fx=fx
        self.app=NEW.create_app(database=fx.db,runtime_root=fx.root,
            pool=fx.pool,outbound_key=TEST_KEY,synthetic=True)
        self.client=TestClient(self.app)
        self.client.__enter__();self.addCleanup(self.client.__exit__,None,None,None)

    def test_unified_route_signed_queue_only_once_and_no_immediate_legacy(self):
        fx=self.fx
        target=CONTROL.target(fx.identity,'enqueue',fx.id)
        body=CONTROL.canonical(CONTROL.envelope(
            fx.identity,'enqueue',fx.id,fx.payload),fx.identity)
        headers=CONTROL.signed_headers(fx.identity,'POST',target,
                         fx.owner,body,TEST_KEY)
        first=self.client.post(target,content=body,headers=headers)
        self.assertEqual(first.status_code,200,first.text)
        second=self.client.post(target,content=body,headers=headers)
        self.assertTrue(second.json()['durable_replay'])
        self.assertEqual(first.json()['msgid'],second.json()['msgid'])
        self.assertFalse(self.app.state.unified_pool._running)
        self.assertEqual(self.client.post('/email/send',json={}).status_code,404)
        self.assertEqual(self.client.post(target,content=body).status_code,401)

    def test_health_does_not_claim_production_smtp_even_when_testing(self):
        h=self.client.get('/health').json()
        self.assertFalse(h['old_writer_stopped_attested_here'])
        self.assertFalse(h['smtp_automatically_enabled'])
        self.assertEqual(h['company_id'],'LANJING')

    def test_production_smtp_refuses_if_old_4192_still_listening(self):
        fx=self.fx
        with patch.dict(os.environ,{
                'CRM_TEST_MODE':'0',OUT.RELEASE:'1',OUT.CUTOVER:'1'}), \
             patch.object(OUT,'_writer_stopped',return_value=True), \
             patch.object(OUT,'_old_4192_listener_active',return_value=True):
            self.assertFalse(OUT._eligible(fx.db,fx.root,fx.identity,fx.queue))
        self.assertEqual(self.client.get('/health').status_code,200)

    def test_production_smtp_revoked_if_old_launchd_writer_is_reenabled(self):
        fx=self.fx
        with patch.dict(os.environ,{
                'CRM_TEST_MODE':'0',OUT.RELEASE:'1',OUT.CUTOVER:'1'}), \
             patch.object(OUT,'_writer_stopped',return_value=True), \
             patch.object(OUT,'_old_4192_listener_active',return_value=False), \
             patch('multi_sales_step5_writer_stop.old_services_remain_disabled',
                   return_value=False):
            self.assertFalse(OUT._eligible(fx.db,fx.root,fx.identity,fx.queue))


if __name__=='__main__':unittest.main()
