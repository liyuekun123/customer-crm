"""Synthetic original-engine child SMTP phase classification, zero network."""
from __future__ import annotations
from email.message import EmailMessage
from email import policy
import hashlib
import os
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch
from multi_sales_mailbox_engine_registry import MailboxContext
import multi_sales_legacy_engine_worker as CHILD

class BeforeSMTPFake(RuntimeError):pass
class SentArchiveFailureFake(RuntimeError):pass

class OriginalWorkerStageTests(unittest.TestCase):
    def setUp(self):
        self.ctx=MailboxContext('fake_account','usr_fake',
            'fake@lanjingchemical.com',Path('/tmp/nonexistent_fake_4193.db'),
            'fake_vault')
        self.msg=EmailMessage()
        self.msg['From']=self.ctx.sender
        self.msg['To']='fictional-recipient@example.test'
        self.msg['Subject']='Synthetic'
        self.msg['Message-ID']='<fake-stages@example.test>'
        self.msg.set_content('Synthetic')
        self.raw=self.msg.as_bytes(policy=policy.SMTP)
        self.args={'account_id':self.ctx.account_id,
            'owner_user_id':self.ctx.owner_user_id,
            'sender':self.ctx.sender,'email_id':'EML-FAKE',
            'message_id':'<fake-stages@example.test>',
            'mime':self.raw,'mime_sha256':hashlib.sha256(self.raw).hexdigest(),
            'synthetic':False}
        self.engine=types.SimpleNamespace(
            _freeze_rfc822=lambda message:message.as_bytes(policy=policy.SMTP),
            PreSendTransportError=BeforeSMTPFake,
            SentButArchiveFailed=SentArchiveFailureFake)
    def call(self, **kwargs):
        config=types.SimpleNamespace(SMTP_PORT=465)
        with (patch.dict(os.environ,{
                'CRM_TEST_MODE':'0',
                'LANJING_4193_STEP3_SMTP_RELEASE_ENABLED':'1',
                'LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED':'1'}),
            patch.dict(sys.modules,{'config':config}),
            patch('multi_sales_iris_dispatch_proof.verify_physical_send',
                  return_value={'ok':True})):
            return CHILD._smtp_command(self.engine,self.ctx,self.args,
                                      crm_db='/tmp/fictional-crm.db',**kwargs)

    def test_invalid_frozen_mime_never_crosses_transport_boundary(self):
        invoked=[]
        self.args['mime_sha256']='0'*64
        with self.assertRaises(CHILD.LegacyContextError):
            self.call(on_transport_boundary=lambda:invoked.append(True))
        self.assertEqual(invoked,[])

    def test_post_boundary_exception_remains_ambiguous(self):
        invoked=[]
        def timeout(*args,**kwargs):
            raise TimeoutError('synthetic after DATA')
        self.engine.send_message=timeout
        with self.assertRaises(TimeoutError):
            self.call(on_transport_boundary=lambda:invoked.append(True))
        self.assertEqual(invoked,[True])
    def test_connect_login_failure_returns_proven_never_smtp(self):
        def before(*a,**kw):
            raise BeforeSMTPFake('synthetic server login unavailable')
        self.engine.send_message=before
        outcome=self.call()
        self.assertFalse(outcome['accepted'])
        self.assertTrue(outcome['smtp_not_invoked'])
        self.assertEqual(outcome['status'],'smtp_presend_refused')
        self.assertEqual(outcome['reason_code'],'smtp_connection')
        self.assertNotIn('login unavailable',str(outcome))
        self.assertEqual(outcome['smtp_messages_sent'],0)

    def test_transient_presend_connect_failure_recovers_within_same_claim(self):
        calls=[]
        def send(*args,**kwargs):
            calls.append(1)
            if len(calls)<3:
                error=BeforeSMTPFake('synthetic pre-send connect')
                error.reason_code='connect'
                raise error
            return types.SimpleNamespace(refused={})
        self.engine.send_message=send
        with patch('time.sleep',return_value=None):
            outcome=self.call()
        self.assertEqual(len(calls),3)
        self.assertTrue(outcome['accepted'])
        self.assertEqual(outcome['smtp_messages_sent'],1)

    def test_circuit_open_not_retried(self):
        calls=[]
        def send(*args,**kwargs):
            calls.append(1)
            error=BeforeSMTPFake('synthetic circuit open')
            error.reason_code='circuit_open'
            raise error
        self.engine.send_message=send
        with patch('time.sleep',return_value=None):
            outcome=self.call()
        self.assertEqual(len(calls),1)
        self.assertEqual(outcome['failure_class'],'circuit_open')

    def test_timeout_cannot_masquerade_as_pre_smtp(self):
        def ambiguous(*a,**kw):
            raise TimeoutError('synthetic after DATA')
        self.engine.send_message=ambiguous
        with self.assertRaises(TimeoutError):
            self.call()

if __name__=='__main__':unittest.main()
