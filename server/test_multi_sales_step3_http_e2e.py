"""Step 3: original IMAP parser -> signed 4193 -> existing CRM cursor pipeline.

All mail is synthetic, all CRM writes confined to disposable fixture SQLite.
No actual IMAP/SMTP, no production queue or customer state.
"""
import json
import os
import unittest
from unittest.mock import patch

import httpx
from starlette.testclient import TestClient

import iris_email_bridge as BRIDGE
import multi_sales_step3_http as GATE
import multi_sales_step3_imap_keys as KEYS
import multi_sales_imap_attestation_m710 as ATTEST
import multi_sales_sent_attestation as SENT
import multi_sales_inbound as INBOX
import multi_sales_inbound_pipeline as PIPELINE
from test_multi_sales_step2_three_account_runtime import ThreeAccountVaultRuntimeTests

class Stage3OriginalEngineHTTPTests(unittest.TestCase):
    def setUp(self):
        fx=ThreeAccountVaultRuntimeTests(
            'test_three_employees_can_configure_without_legacy_port_or_keychain')
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        self.fx=fx
        fx._provision()
        fx._verify_new_employee()
        self.db=fx.db
        self.root=fx.db.parent
        self.accounts=fx.accounts[:2]
        self.pin=self.root/'runtime/imap_attestation_public_keys.json'
        keys={account:KEYS.public_key(account,owner,
                'alex@lanjingchemical.com' if owner=='usr_alex'
                else 'iris@lanjingchemical.com')
              for owner,account in self.accounts}
        self.pin.write_text(json.dumps({
            'version':ATTEST.VERSION,'accounts':keys,
            'required_accounts':list(keys)}))
        for attr,value in (
            ('CRM_DB',self.db),
            ('BASE',self.root),
            ('VAULT_RUNTIME_POOL',fx.pool)):
            p=patch.object(BRIDGE,attr,value)
            p.start();self.addCleanup(p.stop)
        env=patch.dict(os.environ,{
            'CRM_TEST_MODE':'1',
            GATE.LIVE_ENV:'1',GATE.SYNTHETIC_ENV:'1',
            'LANJING_IMAP_TRUSTED_KEYS_FILE':str(self.pin),
            'CRM_MULTI_INBOUND_APPLY_ENABLED':'1',
            'CRM_MULTI_USER_AUTH':'1'})
        env.start();self.addCleanup(env.stop)
        self.client=TestClient(BRIDGE.app)
        self.addCleanup(self.client.close)

    def post(self,owner,account,stream,data=None,headers=None):
        data=data or ({'folder':'INBOX','lookback':20} if stream=='bootstrap'
          else {'folder':'INBOX','after_uid':0,'limit':5,
                'receipt_nonce':ATTEST.nonce()})
        raw=json.dumps(data,separators=(',',':')).encode()
        signed=GATE.signed_headers(account,owner,stream,raw)
        return self.client.post(GATE.target(account,stream),content=raw,
                                headers={**signed,**(headers or {})})

    def test_two_accounts_independent_real_original_mime_and_signed_receipts(self):
        for owner,account in self.accounts:
            bootstrap=self.post(owner,account,'bootstrap')
            self.assertEqual(bootstrap.status_code,200,bootstrap.text)
            self.assertEqual(bootstrap.json()['uidvalidity'],'123456')
            self.assertEqual(bootstrap.json()['after_uid'],6)
            nonce=ATTEST.nonce()
            result=self.post(owner,account,'replies',{
                'folder':'INBOX','after_uid':6,'limit':2,'receipt_nonce':nonce})
            self.assertEqual(result.status_code,200,result.text)
            scan=result.json()
            self.assertEqual(scan['records'][0]['uid'],'7')
            self.assertEqual(scan['records'][0]['message_id'],
                             '<step3-inquiry-001@example.test>')
            self.assertIn('attachments',scan['records'][0])
            ATTEST.verify_scan(
                scan,public_b64=ATTEST.load_pin(self.pin,account),
                expected_account_id=account,
                expected_mailbox_id='alex@lanjingchemical.com'
                  if owner=='usr_alex' else 'iris@lanjingchemical.com',
                endpoint='/imap/replies',request_nonce=nonce,
                folder='INBOX',after_uid=6)
            replay=self.post(owner,account,'replies',{
                'folder':'INBOX','after_uid':7,'limit':2,
                'receipt_nonce':ATTEST.nonce()})
            self.assertEqual(replay.status_code,200,replay.text)
            self.assertEqual(replay.json()['records'],[])
        self.assertEqual(len(self.fx.pool._running),2)
        self.assertEqual(len({x.proc.pid for x in self.fx.pool._running.values()}),2)

    def test_account_signed_sent_header_proof_requires_exact_nonce_and_owner(self):
        for owner,account in self.accounts:
            nonce=ATTEST.nonce()
            claim={'folder':'Sent',
                   'message_id':'<step3-inquiry-001@example.test>',
                   'receipt_nonce':nonce}
            response=self.post(owner,account,'sent',claim)
            self.assertEqual(response.status_code,200,response.text)
            data=response.json()
            sender='alex@lanjingchemical.com' if owner=='usr_alex' else 'iris@lanjingchemical.com'
            verified=SENT.verify(
                data,public_b64=ATTEST.load_pin(self.pin,account),
                account_id=account,mailbox_id=sender,nonce=nonce,
                criterion='HEADER Message-ID "<step3-inquiry-001@example.test>"')
            self.assertEqual(verified['folder'],'Sent')
            self.assertEqual(verified['total_matches'],1)
            evidence=verified['items'][0]['mime_evidence']
            import hashlib
            self.assertEqual(evidence['body_text_sha256'],hashlib.sha256(b'Synthetic example.\n').hexdigest())
            self.assertNotIn('body_text',evidence)
            with self.assertRaises(ATTEST.AttestationError):
                SENT.verify(data,public_b64=ATTEST.load_pin(self.pin,account),
                    account_id=account,mailbox_id=sender,nonce=ATTEST.nonce(),
                    criterion='HEADER Message-ID "<step3-inquiry-001@example.test>"')
            bad=self.post(owner,account,'sent',
                {**claim,'receipt_nonce':'not-a-nonce'})
            self.assertNotEqual(bad.status_code,200)
        alex,iris=self.accounts
        foreign=self.post(alex[0],iris[1],'sent',claim)
        self.assertEqual(foreign.status_code,401)

    def test_step4_client_fetches_both_owners_immutable_sent_evidence(self):
        """The CRM client uses the signed original worker, never global IMAP."""
        import sqlite3
        import multi_sales_step4_sent_client as SENT_CLIENT
        with sqlite3.connect(self.db) as conn:
            conn.row_factory=sqlite3.Row
            for owner,account in self.accounts:
                conn.execute('''UPDATE mailbox_transport_profiles
                    SET transport_key='http://127.0.0.1:4193'
                    WHERE mailbox_account_id=?''',(account,))
            conn.commit()
            def bridge(request):
                response=self.client.request(request.method,request.url.path,
                    content=request.content,headers=dict(request.headers))
                return httpx.Response(response.status_code,content=response.content)
            transport=httpx.MockTransport(bridge)
            for owner,account in self.accounts:
                nonce=ATTEST.nonce()
                criterion='HEADER Message-ID "<step3-inquiry-001@example.test>"'
                claim={'mailbox_account_id':account,'sales_owner_user_id':owner}
                result=SENT_CLIENT.fetch(conn,claim,nonce,criterion,
                                         transport=transport)
                mailbox='alex@lanjingchemical.com' if owner=='usr_alex' else 'iris@lanjingchemical.com'
                verified=SENT.verify(result,
                    public_b64=ATTEST.load_pin(self.pin,account),
                    account_id=account,mailbox_id=mailbox,nonce=nonce,
                    criterion=criterion)
                self.assertEqual(verified['folder'],'Sent')
            alex,iris=self.accounts
            with self.assertRaises(SENT_CLIENT.SentEvidenceDenied):
                SENT_CLIENT.fetch(conn,{'mailbox_account_id':alex[1],
                    'sales_owner_user_id':iris[0]},ATTEST.nonce(),criterion,
                    transport=transport)

    def test_cross_account_and_unsigned_requests_denied(self):
        alex,iris=self.accounts
        wrong=self.post(alex[0],iris[1],'replies')
        self.assertEqual(wrong.status_code,401)
        unsigned=self.client.post(GATE.target(iris[1],'replies'),
                                  json={'folder':'INBOX'})
        self.assertEqual(unsigned.status_code,401)
        self.assertEqual(self.post(*iris,'replies',data={
            'folder':'INBOX','after_uid':0,'limit':5,'receipt_nonce':'bad'}).status_code,401)
        self.assertEqual(self.post(*iris,'replies',data={
            'folder':'INBOX','after_uid':0,'limit':5,'receipt_nonce':ATTEST.nonce(),
            'unapproved':'yes'}).status_code,401)
        self.assertEqual(len(self.fx.pool._running),0)

    def test_disabled_or_wrong_pin_denies_before_imap(self):
        owner,account=self.accounts[0]
        with patch.dict(os.environ,{GATE.LIVE_ENV:'0'}):
            self.assertEqual(self.post(owner,account,'replies').status_code,423)
        bad=json.loads(self.pin.read_text())
        bad['accounts'][account]=bad['accounts'][self.accounts[1][1]]
        self.pin.write_text(json.dumps(bad))
        self.assertEqual(self.post(owner,account,'replies').status_code,423)
        self.assertEqual(len(self.fx.pool._running),0)

    def test_original_scans_apply_once_to_existing_crm_signed_cursor(self):
        def bridge(request):
            response=self.client.request(request.method,request.url.path,
                                         content=request.content,
                                         headers=dict(request.headers))
            return httpx.Response(response.status_code,content=response.content,
                                  headers=dict(response.headers))
        transport=GATE.Step3InboundTransport(
            database=self.db,transport=httpx.MockTransport(bridge))
        for owner,account in self.accounts:
            first=PIPELINE.process_batch(self.fx.fx.conn,owner_user_id=owner,
                                         account_id=account,stream='replies',
                                         transport=transport,limit=10)
            self.assertTrue(first['ok'],first)
            self.assertTrue(first['attestation_verified'])
            self.assertEqual(first['checked'],1)
            self.assertEqual(first['last_uid'],7)
            self.fx.fx.conn.commit()
            cursor=INBOX.current_cursor(self.fx.fx.conn,account,'replies','INBOX')
            self.assertEqual(cursor['uidvalidity'],'123456')
            self.assertEqual(cursor['last_uid'],7)
            again=PIPELINE.process_batch(self.fx.fx.conn,owner_user_id=owner,
                                         account_id=account,stream='replies',
                                         transport=transport,limit=10)
            self.assertTrue(again['ok'],again)
            self.assertEqual(again['checked'],0)
            self.fx.fx.conn.commit()
        rows=self.fx.fx.conn.execute('''SELECT account_id,COUNT(*)
            FROM email_account_message_receipts WHERE stream='replies'
            GROUP BY account_id ORDER BY account_id''').fetchall()
        self.assertEqual(len(rows),2)
        self.assertTrue(all(row[1]==1 for row in rows))

if __name__=='__main__':unittest.main()
