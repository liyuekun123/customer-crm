"""4193 signed owner control -> v2 exactly-once queue -> ORIGINAL 4192 SMTP.

No live network, all CRM/queue/Vault paths are disposable temp fixtures.
"""
import json
import gc
import os
import unittest
from pathlib import Path
from unittest.mock import patch
from datetime import datetime

from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

import multi_sales_step3_outbound as OUT
import multi_sales_smtp_settings_m736 as SETTINGS
import multi_sales_employee_transport_protocol as CONTROL
import multi_sales_employee_queue_v2 as QUEUE
from multi_sales_mailbox_runtime_pool import RuntimePool
from test_multi_sales_employee_queue_v2 import EmployeePrivateQueueV2Tests

LEGACY=Path(__file__).resolve().parents[2]/'luoke-email-mcp'
TEST_KEY=b'isolated-step-three-http-signing-transport-root-123456'


class Step3AccountSMTPTests(unittest.TestCase):
    def setUp(self):
        fx=EmployeePrivateQueueV2Tests(
            'test_once_enqueued_durable_schedule_and_exact_idempotency')
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        self.fx=fx
        self.db=fx.fx.fx.path
        self.c=fx.c
        self.owner=fx.identity.owner_user_id
        self.account=fx.identity.mailbox_account_id
        self.sender=fx.identity.sender
        self.id=fx.id
        self.payload=fx.payload
        self.root=fx.queue.parent.parent.parent
        self.queue=fx.queue
        self.fx.approved()
        # Stage5 has NOT switched production; this is only a disposable
        # formal CRM fixture changing to unified 4193 in a test database.
        self.c.execute('''UPDATE mailbox_transport_profiles
            SET transport_key='http://127.0.0.1:4193'
            WHERE mailbox_account_id=?''',(self.account,))
        self.c.execute("UPDATE customers SET country='中国' WHERE id='CUS-SECOND'")
        self.c.commit()
        self.identity=CONTROL.Identity(
            self.owner,self.account,self.sender,'http://127.0.0.1:4193').validate()
        p=patch.object(SETTINGS.VAULT,'key_directory',
                       return_value=self.root/'private-test-vault')
        p.start();self.addCleanup(p.stop)
        SETTINGS.save(self.db,self.root,self.owner,self.account,{
            'smtp_host':'smtp.hostinger.com','smtp_port':465,
            'security':'ssl_tls','smtp_login':self.sender,
            'password':'fake-only-not-live','credential_mode':'create',
            'expected_revision':None})
        self.pool=RuntimePool(self.db,self.root,LEGACY)
        self.addCleanup(self.pool.close_all)
        env=patch.dict(os.environ,{
            'CRM_TEST_MODE':'1',OUT.SYNTHETIC:'1',
            'LANJING_4193_STEP3_SMTP_RELEASE_ENABLED':'0',
            'LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED':'0'})
        env.start();self.addCleanup(env.stop)
        async def receiver(request):
            return await OUT.handle(
                request,database=self.db,root=self.root,pool=self.pool,
                synthetic=True,test_key=TEST_KEY)
        self.app=Starlette(routes=[Route(
            CONTROL.PREFIX+'{account_id}/{operation}/{email_id}',
            receiver,methods=['GET','POST'])])
        self.http=TestClient(self.app)
        self.addCleanup(self.http.close)

    def call(self,op,payload=None,*,actor=None,identity=None):
        identity=identity or self.identity
        actor=actor or self.owner
        eid=self.id
        route=CONTROL.target(identity,op,eid)
        method='GET' if op=='receipt' else 'POST'
        if op=='receipt':raw=b''
        else:
            data=CONTROL.envelope(identity,op,eid,
                self.payload if payload is None else payload)
            raw=CONTROL.canonical(data,identity)
        headers=CONTROL.signed_headers(identity,method,route,actor,raw,TEST_KEY)
        return self.http.request(method,route,content=raw,headers=headers)

    def test_scheduler_tick_does_not_leak_database_file_descriptors(self):
        # No SMTP job is due. Recreate repeated real 4193 scheduler ticks
        # while disabling GC to expose unclosed sqlite connections.
        import multi_sales_employee_smtp_worker as SMTP
        import multi_sales_mail_hub_m658 as HUB
        if not Path('/dev/fd').exists():self.skipTest('No FD inventory')
        was_enabled=gc.isenabled()
        gc.disable()
        try:
            before=len(os.listdir('/dev/fd'))
            for _ in range(85):
                HUB.inspect_readonly(self.db,self.owner,self.account)
                self.assertTrue(SMTP._owner_active(self.db,self.identity))
                # A real 4193 signed receipt passes this additional
                # owner authorization on EVERY GET. Leaving its sqlite
                # connection open caused 401 Vault/EMFILE after ~200 GETs.
                checked=CONTROL.authorize_live(self.db,self.identity,{
                    'identity':self.identity,'actor':self.owner,
                    'email_id':self.id,'operation':'receipt'})
                self.assertFalse(checked['allowed_to_send'])
            after=len(os.listdir('/dev/fd'))
        finally:
            if was_enabled:gc.enable()
        self.assertLessEqual(after-before,5,(before,after))

    def test_imap_runtime_owner_checks_do_not_leak_database_descriptors(self):
        # Every IMAP scan / original-engine activation revalidates the owner
        # using RuntimePool._owner. sqlite3's context manager commits but does
        # NOT close: this used to leak three CRM/WAL FDs per activation.
        if not Path('/dev/fd').exists():self.skipTest('No FD inventory')
        gc.collect()
        enabled=gc.isenabled()
        gc.disable()
        try:
            before=len(os.listdir('/dev/fd'))
            for _ in range(55):
                spec,ctx,revision,profile=self.pool._owner(self.owner,self.account)
                self.assertEqual(ctx.owner_user_id,self.owner)
            after=len(os.listdir('/dev/fd'))
        finally:
            if enabled:gc.enable()
            gc.collect()
        self.assertLessEqual(after-before,5,(before,after))

    def test_unhealthy_smtp_keeps_due_job_unclaimed(self):
        self.assertEqual(self.call('enqueue').status_code,200)
        with patch.object(OUT,'_eligible',return_value=True),patch.object(
                self.pool,'smtp_ready',return_value=False) as gate:
            outcome=OUT.dispatch_due(self.db,self.root,self.pool,self.owner,self.account,
                now='2035-11-15 09:02:00',synthetic=False)
            self.assertEqual(outcome['status'],'smtp_channel_wait')
            gate.assert_called_once()
        job=self.call('receipt').json()
        self.assertEqual(job['status'],'scheduled')
        self.assertIsNone(job['last_attempt_at'])
        result=OUT.dispatch_due(self.db,self.root,self.pool,self.owner,self.account,
            now='2035-11-15 09:02:00',synthetic=True)
        self.assertTrue(result['smtp_accepted'])

    def test_account_approved_scheduler_original_engine_single_delivery(self):
        first=self.call('enqueue')
        self.assertEqual(first.status_code,200,first.text)
        self.assertEqual(first.json()['status'],'scheduled')
        again=self.call('enqueue')
        self.assertEqual(again.status_code,200,again.text)
        self.assertTrue(again.json()['durable_replay'])
        self.assertEqual(self.call('receipt').json()['status'],'scheduled')
        sent=OUT.dispatch_due(self.db,self.root,self.pool,self.owner,self.account,
            now='2035-11-15 09:02:00',synthetic=True)
        self.assertTrue(sent['smtp_accepted'],sent)
        receipt=self.call('receipt')
        self.assertEqual(receipt.status_code,200,receipt.text)
        self.assertEqual(receipt.json()['status'],'sent')
        self.assertFalse(receipt.json()['safe_to_auto_retry'])
        self.assertIsNotNone(receipt.json()['smtp_message_id'])
        duplicate=OUT.dispatch_due(self.db,self.root,self.pool,self.owner,self.account,
            now='2035-11-18 09:02:00',synthetic=True)
        self.assertEqual(duplicate['status'],'no_due_job')
        self.assertEqual(len(self.pool._running),1)
        self.assertFalse(self.queue.is_symlink())

    def test_realistic_minute_clock_survives_full_4193_physical_send(self):
        # Regression for EML-0372: user selected 13:20 and formal CRM
        # retained minute precision while v2 persisted :00 seconds.
        # Use entirely fictional identities and a fake original SMTP.
        import email_outbox_service as EOS
        old=dict(self.c.execute("SELECT * FROM email_outbox WHERE id=?",
                                (self.id,)).fetchone())
        old["send_at_beijing"]="2035-11-15 09:00"
        digest=EOS.compute_content_hash(old)
        self.c.execute("""UPDATE email_outbox
             SET send_at_beijing=?,content_hash=?,approved_content_hash=?
             WHERE id=?""",("2035-11-15 09:00",digest,digest,self.id))
        self.c.execute("""UPDATE personal_email_handoff_intents
             SET send_at_beijing=?,approved_content_hash=? WHERE email_id=?""",
             ("2035-11-15 09:00",digest,self.id))
        self.c.commit()
        self.payload=EOS.mcp_payload(
            dict(self.c.execute("SELECT * FROM email_outbox WHERE id=?",
                                (self.id,)).fetchone()),
            include_schedule_time=True,conn=self.c)
        self.payload['expected_sender']=self.sender
        self.assertEqual(self.payload["send_at_beijing"],"2035-11-15 09:00")
        queued=self.call("enqueue")
        self.assertEqual(queued.status_code,200,queued.text)
        self.assertEqual(self.call("receipt").json()["send_at_beijing"],
                         "2035-11-15 09:00:00")
        outcome=OUT.dispatch_due(self.db,self.root,self.pool,
            self.owner,self.account,now="2035-11-15 09:02:00",
            synthetic=True)
        self.assertTrue(outcome.get("smtp_accepted"),outcome)
        receipt=self.call("receipt").json()
        self.assertEqual(receipt["status"],"sent")
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(self.queue)) as local_queue:
            self.assertEqual(local_queue.execute(
                "SELECT attempt_count FROM outbox WHERE external_id=?",
                (self.id,)).fetchone()[0],1)
        self.assertEqual(OUT.dispatch_due(
            self.db,self.root,self.pool,self.owner,self.account,
            now="2035-11-15 09:03:00",synthetic=True)["status"],
            "no_due_job")

    def test_crash_after_smtp_claim_prevents_second_delivery(self):
        self.assertEqual(self.call('enqueue').status_code,200)
        claim=QUEUE.claim_due(self.identity,self.queue,now='2035-11-15 09:05:00')
        self.assertEqual(claim['status'],'sending')
        self.assertEqual(QUEUE.quarantine_interrupted(self.identity,self.queue)
                         ['quarantined'],1)
        self.assertEqual(self.call('receipt').json()['status'],'delivery_unknown')
        self.assertEqual(OUT.dispatch_due(
            self.db,self.root,self.pool,self.owner,self.account,
            now='2035-11-17 09:00:00',synthetic=True)['status'],'no_due_job')
        self.assertEqual(len(self.pool._running),0)

    def test_timeout_unknown_no_auto_retry(self):
        self.assertEqual(self.call('enqueue').status_code,200)
        with patch.object(self.pool,'submit_original_mime',
                          side_effect=TimeoutError('fake after SMTP DATA')) as send:
            result=OUT.dispatch_due(
                self.db,self.root,self.pool,self.owner,self.account,
                now='2035-11-15 09:05:00',synthetic=True)
            self.assertEqual(result['status'],'delivery_unknown')
            self.assertFalse(result['safe_to_auto_retry'])
            self.assertEqual(send.call_count,1)
            self.assertEqual(self.call('receipt').json()['smtp_status'],'delivery_unknown')
            result=OUT.dispatch_due(
                self.db,self.root,self.pool,self.owner,self.account,
                now='2035-11-16 09:05:00',synthetic=True)
            self.assertEqual(result['status'],'no_due_job')
            self.assertEqual(send.call_count,1)

    def test_confirmed_original_smtp_connection_failure_never_marked_unknown(self):
        from multi_sales_mailbox_runtime_pool import RuntimePreSMTPDenied
        self.assertEqual(self.call('enqueue').status_code,200)
        with patch.object(self.pool,'submit_original_mime',
                side_effect=RuntimePreSMTPDenied('synthetic TLS login refused')) as sender:
            result=OUT.dispatch_due(
                self.db,self.root,self.pool,self.owner,self.account,
                now='2035-11-15 09:05:00',synthetic=True)
            self.assertEqual(result['status'],'delivery_unknown')
            self.assertEqual(result['error_stage'],'smtp_connect')
            physical=self.call('receipt').json()
            self.assertEqual(physical['smtp_status'],'preflight_refused')
            self.assertEqual(physical['error'],'presend:smtp_connect')
            self.assertFalse(physical['safe_to_auto_retry'])
            self.assertEqual(sender.call_count,1)
            later=OUT.dispatch_due(self.db,self.root,self.pool,self.owner,
                self.account,now='2035-11-16 09:00:00',synthetic=True)
            self.assertEqual(later['status'],'no_due_job')
            self.assertEqual(sender.call_count,1)

    def test_revoke_before_send_and_cross_owner_denial(self):
        wrong=CONTROL.Identity('usr_other',self.account,self.sender,
                               'http://127.0.0.1:4193')
        response=self.call('enqueue',actor='usr_other',identity=wrong)
        self.assertEqual(response.status_code,401)
        self.assertEqual(self.call('enqueue').status_code,200)
        with patch.dict(os.environ,{OUT.SYNTHETIC:'0'}):
            with self.assertRaises(OUT.Stage3OutboundDenied):
                OUT.dispatch_due(self.db,self.root,self.pool,self.owner,
                                 self.account,now='2035-11-15 09:02:00',
                                 synthetic=True)
        self.c.execute('''UPDATE email_outbox
            SET approved_content_hash=NULL WHERE id=?''',(self.id,))
        self.c.commit()
        # Queue state unchanged; no worker can claim a revoked approved MIME.
        blocked=OUT.dispatch_due(self.db,self.root,self.pool,self.owner,
            self.account,now='2035-11-15 09:02:00',synthetic=True)
        self.assertEqual(blocked['status'],'delivery_unknown')
        self.assertEqual(len(self.pool._running),0)
        receipt=self.call('receipt').json()
        self.assertEqual(receipt['smtp_status'],'preflight_refused')
        self.assertEqual(receipt['error'],'presend:approval_changed')
        self.assertFalse(receipt['safe_to_auto_retry'])

    def test_threaded_reply_via_original_smtp_once(self):
        import email_reply_builder as THREAD
        import email_outbox_service as EOS
        import multi_sales_personal_immediate_m700 as IMMEDIATE
        self.c.execute("""INSERT INTO email_inbound(
            id,message_id,from_addr,from_name,subject,body_text,
            to_json,cc_json,customer_id,mailbox_account_id,
            received_at_bj,imap_folder,imap_uid,kind,match_status)
            VALUES('INB-STEP3','<parent-step3@example.test>',
              'buyer2@example.test','Synthetic buyer','Sample inquiry',
              'Please send a fictional quote.',
              '["sales2@lanjingchemical.com"]','[]','CUS-SECOND',
              'mail_second_fake','2035-11-13 09:00:00','INBOX',
              '100','inquiry','matched')""")
        source=dict(self.c.execute(
            "SELECT * FROM email_inbound WHERE id='INB-STEP3'").fetchone())
        body=THREAD.build_reply_body('Mock quotation only.',source,
            signature_text='Second Staff Signature')
        self.c.execute("""UPDATE email_outbox SET
            reply_to_inbound_id='INB-STEP3',send_at_beijing=NULL,
            in_reply_to='<parent-step3@example.test>',
            references_json=?,body_text=? WHERE id=?""",
            (json.dumps(['<parent-step3@example.test>']),body,self.id))
        current=dict(self.c.execute(
            'SELECT * FROM email_outbox WHERE id=?',(self.id,)).fetchone())
        digest=EOS.compute_content_hash(current)
        self.c.execute("""UPDATE email_outbox SET
            content_hash=?,approved_content_hash=? WHERE id=?""",
            (digest,digest,self.id))
        self.c.execute(IMMEDIATE.SCHEMA)
        self.c.execute("""INSERT INTO personal_email_immediate_intents(
            email_id,sales_owner_user_id,mailbox_account_id,
            approved_content_hash,state,created_at,changed_at)
            VALUES(?,?,?,?,'in_flight',
            '2035-11-14 09:00:00','2035-11-14 09:00:00')""",
            (self.id,self.owner,self.account,digest))
        self.c.commit()
        latest=dict(self.c.execute(
            'SELECT * FROM email_outbox WHERE id=?',(self.id,)).fetchone())
        data=EOS.mcp_payload(latest,include_schedule_time=False,conn=self.c)
        data['expected_sender']=self.sender
        data['send_at_beijing']=''
        first=self.call('immediate',data)
        self.assertEqual(first.status_code,200,first.text)
        self.assertEqual(first.json()['status'],'sent')
        second=self.call('immediate',data)
        self.assertEqual(second.status_code,200,second.text)
        self.assertTrue(second.json()['durable_replay'])
        self.assertEqual(self.call('receipt').json()['status'],'sent')

    def _freeze_pdf(self):
        import email_outbox_service as EOS
        import multi_sales_attachment_receipt_m643 as RECEIPT
        store=self.root/'employees'
        source=store/self.owner/'fictional-folder'/'fictional-coa.pdf'
        source.parent.mkdir(parents=True,exist_ok=True)
        source.write_bytes(b'%PDF-1.7\nFictional approved attachment\n%%EOF\n')
        patch_root=patch.object(RECEIPT,'ROOT',store)
        patch_root.start();self.addCleanup(patch_root.stop)
        self.c.execute('UPDATE email_outbox SET attachments_json=? WHERE id=?',
                       (json.dumps([str(source.resolve())]),self.id))
        row=dict(self.c.execute('SELECT * FROM email_outbox WHERE id=?',
                                (self.id,)).fetchone())
        digest=EOS.compute_content_hash(row)
        self.c.execute('UPDATE email_outbox SET content_hash=?,approved_content_hash=? WHERE id=?',
                       (digest,digest,self.id))
        self.c.execute('UPDATE personal_email_handoff_intents SET approved_content_hash=? WHERE email_id=?',
                       (digest,self.id))
        self.c.commit()
        RECEIPT.install_for_synthetic_test(self.c)
        row=dict(self.c.execute('SELECT * FROM email_outbox WHERE id=?',
                                (self.id,)).fetchone())
        RECEIPT.freeze_after_human_approval(self.c,row,self.owner)
        self.c.commit()
        data=EOS.mcp_payload(row,include_schedule_time=True,conn=self.c)
        data['expected_sender']=self.sender
        return source,data

    def test_approved_attachment_bytes_original_smtp_once(self):
        source,data=self._freeze_pdf()
        result=self.call('enqueue',data)
        self.assertEqual(result.status_code,200,result.text)
        sent=OUT.dispatch_due(self.db,self.root,self.pool,self.owner,
                self.account,now='2035-11-15 09:05:00',synthetic=True)
        self.assertEqual(sent['status'],'sent',sent)
        self.assertEqual(self.call('receipt').json()['status'],'sent')

    def test_changed_attachment_never_crosses_original_smtp_boundary(self):
        source,data=self._freeze_pdf()
        self.assertEqual(self.call('enqueue',data).status_code,200)
        source.write_bytes(b'%PDF-1.7\nTampered approved attachment\n%%EOF\n')
        blocked=OUT.dispatch_due(self.db,self.root,self.pool,self.owner,
                self.account,now='2035-11-15 09:05:00',synthetic=True)
        self.assertEqual(blocked['status'],'delivery_unknown')
        self.assertFalse(blocked['smtp_called'])
        self.assertEqual(len(self.pool._running),0)

    def test_second_owner_distinct_worker_identity_with_same_port(self):
        import multi_sales_mail_hub_m658 as HUB
        import multi_sales_mail_hub_runtime_m659 as RUNTIME
        owner=self.fx.fx.fx.uid
        account='mail_iris_fake'
        sender='iris@lanjingchemical.com'
        other=CONTROL.Identity(owner,account,sender,
                               'http://127.0.0.1:4193')
        folder=self.root/RUNTIME.ROOT_NAME/HUB._slot(account,sender)
        folder.mkdir(parents=True,mode=0o700)
        QUEUE.initialize_empty_v2(other,folder/RUNTIME.QUEUE_FILE,synthetic=True)
        SETTINGS.save(self.db,self.root,owner,account,{
            'smtp_host':'smtp.hostinger.com','smtp_port':465,
            'security':'ssl_tls','smtp_login':sender,
            'password':'synthetic-only','credential_mode':'create',
            'expected_revision':None})
        self.pool.activate(owner,account,enabled=True)
        self.pool.activate(self.owner,self.account,enabled=True)
        self.assertEqual(len(self.pool._running),2)
        self.assertNotEqual(self.pool._running[account].proc.pid,
                            self.pool._running[self.account].proc.pid)
        self.assertNotEqual(QUEUE._message_id(other,'EML-FICT'),
                            QUEUE._message_id(self.identity,self.id))
        self.assertEqual(OUT._identity(self.db,self.root,account,owner)[0],
                         other)
        with self.assertRaises(Exception):
            OUT._identity(self.db,self.root,account,self.owner)

    def test_smtp_accepted_sent_archive_failure_never_resends(self):
        self.assertEqual(self.call('enqueue').status_code,200)
        with patch.object(self.pool,'submit_original_mime',
                          return_value={'accepted':True,'archive_failed':True,
                                        'archive_confirmed':False}) as sender:
            accepted=OUT.dispatch_due(
                self.db,self.root,self.pool,self.owner,self.account,
                now='2035-11-15 09:02:00',synthetic=True)
            self.assertTrue(accepted['smtp_accepted'])
            self.assertEqual(accepted['archive_status'],'failed')
            receipt=self.call('receipt').json()
            self.assertEqual(receipt['status'],'sent')
            self.assertEqual(receipt['archive_status'],'failed')
            self.assertFalse(receipt['safe_to_auto_retry'])
            self.assertEqual(OUT.dispatch_due(
                self.db,self.root,self.pool,self.owner,self.account,
                now='2035-11-16 09:02:00',synthetic=True)['status'],
                'no_due_job')
            sender.assert_called_once()

if __name__=='__main__':unittest.main()
