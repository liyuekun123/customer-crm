"""Step 4 account CRM workflow; synthetic-only, no network or real SMTP."""
from __future__ import annotations

import os
import unittest
from unittest.mock import patch

import httpx
from fastapi import HTTPException

import multi_sales_step4_business as BUSINESS
import multi_sales_step4_transport as UNIFIED
import multi_sales_employee_queue_v2 as QUEUE
from test_multi_sales_inbound_pipeline import AccountInboundPipelineTests
from test_multi_sales_step3_outbound_e2e import Step3AccountSMTPTests,TEST_KEY


class Step4CRMClosureTests(unittest.TestCase):
    def setUp(self):
        fx=AccountInboundPipelineTests('test_exact_thread_applied_only_to_correct_account')
        fx.setUp();self.addCleanup(fx.tearDown);self.fx=fx

    def test_inbound_matching_contacts_timeline_task_closure_are_account_scoped(self):
        before=BUSINESS.worklist(self.fx.c,'usr_b','mail_b')
        self.assertEqual(before['inbound'],[])
        result=self.fx.process('b','replies',{'b':[self.fx.reply()]})
        self.assertEqual(result['applied'],1,result)
        after=BUSINESS.worklist(self.fx.c,'usr_b','mail_b')
        self.assertEqual(len(after['inbound']),1)
        self.assertEqual(after['inbound'][0]['customer_id'],'C-b')
        self.assertEqual(after['inbound'][0]['contact_id'],'CT-b')
        self.assertTrue(after['inbound'][0]['event_id'])
        self.assertEqual(after['counts']['outbox'],1)
        peer=BUSINESS.worklist(self.fx.c,'usr_c','mail_c')
        self.assertEqual(peer['inbound'],[])
        self.assertEqual(peer['outbox'][0]['customer_id'],'C-c')
        with self.assertRaises(HTTPException) as denied:
            BUSINESS.worklist(self.fx.c,'usr_b','mail_c')
        self.assertEqual(denied.exception.status_code,403)
        again=self.fx.process('b','replies',{'b':[self.fx.reply()]})
        self.assertEqual(again['applied'],0)
        self.assertEqual(len(BUSINESS.worklist(
            self.fx.c,'usr_b','mail_b')['inbound']),1)

    def test_excluded_customer_removed_from_account_workflow(self):
        self.fx.process('b','replies',{'b':[self.fx.reply()]})
        self.fx.c.execute("UPDATE customers SET excluded=1 WHERE id='C-b'")
        self.assertEqual(BUSINESS.worklist(self.fx.c,'usr_b','mail_b')['inbound'],[])
        self.assertEqual(BUSINESS.worklist(self.fx.c,'usr_b','mail_b')['outbox'],[])

    def test_background_ai_source_is_marked_background_and_respects_backoff(self):
        import sqlite3
        import tempfile
        from pathlib import Path
        result=self.fx.process('b','replies',{'b':[self.fx.reply()]})
        self.assertEqual(result['applied'],1)
        with tempfile.TemporaryDirectory(prefix='step4-anonymous-ai-') as tmp:
            location=Path(tmp)/'fictional.sqlite'
            backup=sqlite3.connect(location)
            self.fx.c.backup(backup)
            backup.close()
            def factory():
                conn=sqlite3.connect(location);conn.row_factory=sqlite3.Row
                return conn
            with (patch.dict(os.environ,{BUSINESS.AI_ENV:'1'}),
                  patch.object(BUSINESS.REVIEW,'_ai_inbound',return_value=({}, {}, {})),
                  patch.object(BUSINESS.REVIEW,'analyze_personal_inbound',
                               return_value={'analysis':{'created_draft':True}}) as ai):
                work=BUSINESS.analyze_account_pending(
                    factory,'usr_b','mail_b',limit=3)
                self.assertEqual(work['analyzed'],1,work)
                self.assertEqual(work['drafts_created'],1)
                self.assertTrue(ai.call_args.kwargs['background'])
            with factory() as conn:
                inbound=conn.execute("SELECT id FROM email_inbound").fetchone()[0]
                conn.execute("""INSERT INTO email_reply_analysis
                    (id,inbound_id,customer_id,provider,prompt_version,
                     input_hash,status,next_retry_at,created_at,updated_at)
                    VALUES('AI-BOUNDED',?,'C-b','mock','v1',
                     'synthetic-input-hash','failed',
                     '2099-01-01 00:00:00','now','now')""",(inbound,))
            with (patch.dict(os.environ,{BUSINESS.AI_ENV:'1'}),
                  patch.object(BUSINESS.REVIEW,'analyze_personal_inbound',
                               side_effect=AssertionError('AI backoff bypass'))):
                skipped=BUSINESS.analyze_account_pending(
                    factory,'usr_b','mail_b',limit=3)
                self.assertEqual(skipped['checked'],0)

    def test_analysis_never_enabled_by_default_and_requires_file_database(self):
        with patch.dict(os.environ,{BUSINESS.AI_ENV:'0'}):
            state=BUSINESS.analyze_account_pending(
                lambda:self.fx.c,'usr_b','mail_b')
        self.assertEqual(state['status'],'analysis_not_commissioned')
        with patch.dict(os.environ,{BUSINESS.AI_ENV:'1'}):
            with self.assertRaises(ValueError):
                BUSINESS.analyze_account_pending(
                    lambda:self._borrowed(),'usr_b','mail_b')

    def _borrowed(self):
        # A fresh memory-only schema can never be used for actual AI drafts.
        import sqlite3
        conn=sqlite3.connect(':memory:');conn.row_factory=sqlite3.Row
        self.fx.c.backup(conn)
        return conn


class Step4UnifiedQueueClientTests(unittest.TestCase):
    def setUp(self):
        fx=Step3AccountSMTPTests(
            'test_account_approved_scheduler_original_engine_single_delivery')
        fx.setUp();self.addCleanup(fx.doCleanups)
        self.fx=fx
        env=patch.dict(os.environ,{'CRM_TEST_MODE':'1',UNIFIED.ENABLED:'1'})
        env.start();self.addCleanup(env.stop)
        self.network=[]

        def mocked(request):
            self.network.append((request.method,request.url.path))
            r=fx.http.request(request.method,request.url.path,
                              content=request.content,headers=dict(request.headers))
            return httpx.Response(r.status_code,content=r.content)
        self.transport=httpx.MockTransport(mocked)

    def test_signed_enqueue_read_receipt_and_original_engine_delivery(self):
        fx=self.fx
        pre=UNIFIED.receipt(fx.c,fx.owner,fx.id,
                            transport=self.transport,key=TEST_KEY)
        self.assertFalse(pre['found'])
        ack=UNIFIED.enqueue(fx.c,fx.owner,fx.id,fx.payload,
                             transport=self.transport,key=TEST_KEY)
        self.assertEqual(ack['status'],'ack_only',ack)
        original=UNIFIED.receipt(fx.c,fx.owner,fx.id,
                                 transport=self.transport,key=TEST_KEY)
        self.assertEqual(original['job']['status'],'scheduled')
        self.assertEqual(original['job']['request_hash'],fx.payload['request_hash'])
        repeated=UNIFIED.enqueue(fx.c,fx.owner,fx.id,fx.payload,
                                  transport=self.transport,key=TEST_KEY)
        self.assertEqual(repeated['msgid'],ack['msgid'])
        self.assertEqual(len([x for x in self.network if x[0]=='POST']),2)
        fx.OUT=__import__('multi_sales_step3_outbound')
        result=fx.OUT.dispatch_due(fx.db,fx.root,fx.pool,fx.owner,fx.account,
                                   now='2035-11-15 09:02:00',synthetic=True)
        self.assertTrue(result['smtp_accepted'],result)
        delivered=UNIFIED.receipt(fx.c,fx.owner,fx.id,
                                  transport=self.transport,key=TEST_KEY)
        # In a synthetic SMTP run no independently proven physical Sent copy
        # exists. An SMTP acceptance claim is NOT a CRM-confirmed Sent event.
        self.assertEqual(delivered['job']['status'],'delivery_unconfirmed')
        self.assertEqual(delivered['job']['archive_status'],'unverified')
        self.assertFalse(delivered['safe_to_auto_retry'])

    def test_beijing_schedule_second_precision_is_only_format_not_new_time(self):
        # Real 4193 persists seconds, whereas human-approved 4180 dates
        # may contain minutes only. Do not reject otherwise exact signed
        # schedule evidence; NEVER accept a changed second, offset or date.
        same=UNIFIED.same_beijing_instant
        self.assertTrue(same('2026-11-09 22:00:00','2026-11-09 22:00'))
        self.assertTrue(same('2026-11-09T22:00:00','2026-11-09 22:00'))
        self.assertTrue(same('2026-11-09 22:00','2026-11-09 22:00:00'))
        self.assertFalse(same('2026-11-09 22:00:01','2026-11-09 22:00'))
        self.assertFalse(same('2026-11-09 21:00:00','2026-11-09 22:00'))
        self.assertFalse(same('2026-11-10 22:00:00','2026-11-09 22:00'))
        self.assertFalse(same('2026-11-09 22:00+08:00','2026-11-09 22:00'))
        self.assertFalse(same('2026-11-09 22:00:00Z','2026-11-09 22:00'))
        self.assertFalse(same('2026-11-09 22:00:00.123','2026-11-09 22:00'))
        self.assertFalse(same('not-a-clock','2026-11-09 22:00'))
        self.assertFalse(same(None,'2026-11-09 22:00'))
        self.assertTrue(same(None,''))

    def test_actual_signed_enqueue_and_receipt_accept_equivalent_precision(self):
        import json
        original=self.transport
        expected=self.fx.payload['send_at_beijing']
        self.assertTrue(expected.endswith(':00'),expected)
        shifted=expected[:-3]  # Pretend 4193 serialized minutes only.
        def second_precision_wire(request):
            resp=original.handle_request(request)
            if resp.status_code==200 and (
                '/receipt/' in request.url.path or '/enqueue/' in request.url.path):
                data=resp.json()
                if data.get('status')=='scheduled':
                    data['send_at_beijing']=shifted
                    return httpx.Response(200,json=data)
            return resp
        wire=httpx.MockTransport(second_precision_wire)
        ack=UNIFIED.enqueue(self.fx.c,self.fx.owner,self.fx.id,self.fx.payload,
                           transport=wire,key=TEST_KEY)
        self.assertEqual(ack['status'],'ack_only',ack)
        receipt=UNIFIED.receipt(self.fx.c,self.fx.owner,self.fx.id,
                              transport=wire,key=TEST_KEY)
        self.assertTrue(receipt['found'])
        self.assertEqual(receipt['job']['send_at_beijing'],expected)
        self.assertEqual(receipt['job']['msgid'],ack['msgid'])

    def test_signed_receipt_does_not_normalize_changed_time_to_approved(self):
        original=self.transport
        def wrong_time(request):
            resp=original.handle_request(request)
            if '/receipt/' in request.url.path and resp.status_code==200:
                data=resp.json()
                data['send_at_beijing']='2035-11-15 09:00:01'
                return httpx.Response(200,json=data)
            return resp
        wire=httpx.MockTransport(wrong_time)
        ack=UNIFIED.enqueue(self.fx.c,self.fx.owner,self.fx.id,self.fx.payload,
                            transport=self.transport,key=TEST_KEY)
        self.assertEqual(ack['status'],'ack_only')
        with self.assertRaises(UNIFIED.Step4TransportDenied):
            UNIFIED.receipt(self.fx.c,self.fx.owner,self.fx.id,
                            transport=wire,key=TEST_KEY)

    def test_old_iris_4193_port_alone_never_authorizes_unified_production_client(self):
        # The compatibility Iris service can still be listening on 4193.
        # Without explicit Stage5 unique-writer release, an ordinary CRM
        # profile pointing at that port must not select the new protocol.
        with patch.dict(os.environ,{
                'CRM_TEST_MODE':'0',
                UNIFIED.ENABLED:'1',
                'LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED':'0'}):
            self.assertFalse(UNIFIED.selected(self.fx.c,self.fx.owner,self.fx.id))
            with self.assertRaises(UNIFIED.Step4TransportDenied):
                UNIFIED.receipt(self.fx.c,self.fx.owner,self.fx.id,
                                transport=self.transport,key=TEST_KEY)
        self.assertEqual(self.network,[])

    def test_delivery_unknown_revocation_and_cross_owner_fail_closed(self):
        fx=self.fx
        self.assertEqual(UNIFIED.enqueue(fx.c,fx.owner,fx.id,fx.payload,
                         transport=self.transport,key=TEST_KEY)['status'],'ack_only')
        QUEUE.claim_due(fx.identity,fx.queue,now='2035-11-15 09:03:00')
        QUEUE.quarantine_interrupted(fx.identity,fx.queue)
        unknown=UNIFIED.receipt(fx.c,fx.owner,fx.id,
                                transport=self.transport,key=TEST_KEY)
        self.assertEqual(unknown['job']['status'],'delivery_unconfirmed')
        self.assertFalse(unknown['safe_to_auto_retry'])
        with self.assertRaises(UNIFIED.Step4TransportDenied):
            UNIFIED.receipt(fx.c,'usr_other',fx.id,
                            transport=self.transport,key=TEST_KEY)
        fx.c.execute('UPDATE email_outbox SET approved_content_hash=NULL WHERE id=?',
                     (fx.id,));fx.c.commit()
        with self.assertRaises(UNIFIED.Step4TransportDenied):
            UNIFIED.receipt(fx.c,fx.owner,fx.id,
                            transport=self.transport,key=TEST_KEY)

    def test_transferred_customer_cannot_use_previous_personal_mail(self):
        fx=self.fx
        fx.c.execute("""INSERT INTO crm_users
            (id,username,display_name,role,status)
            VALUES('usr_reassigned','reassigned@lanjingchemical.com',
                   'Fictional Owner','sales','active')""")
        fx.c.execute("""UPDATE customers SET owner_user_id='usr_reassigned'
                        WHERE id='CUS-SECOND'""")
        fx.c.commit()
        with self.assertRaisesRegex(UNIFIED.Step4TransportDenied,
                                    'Customer is no longer assigned'):
            UNIFIED.receipt(fx.c,fx.owner,fx.id,
                            transport=self.transport,key=TEST_KEY)
        self.assertEqual(self.network,[])

    def test_cannot_rewrite_approved_payload_or_send_without_flag(self):
        fx=self.fx
        with self.assertRaises(UNIFIED.Step4TransportDenied):
            UNIFIED.enqueue(fx.c,fx.owner,fx.id,
                {**fx.payload,'subject':'evil changed subject'},
                transport=self.transport,key=TEST_KEY)
        with patch.dict(os.environ,{UNIFIED.ENABLED:'0'}):
            self.assertFalse(UNIFIED.selected(fx.c,fx.owner,fx.id))
            with self.assertRaises(UNIFIED.Step4TransportDenied):
                UNIFIED.receipt(fx.c,fx.owner,fx.id,
                                transport=self.transport,key=TEST_KEY)
        self.assertEqual(len(self.network),0)

    def test_original_reply_human_approval_immediate_claim_once_no_false_sent(self):
        """Real original CRM thread builder -> one signed 4193 POST -> GET."""
        import json
        import email_reply_builder as THREAD
        import email_outbox_service as EOS
        import multi_sales_personal_immediate_m700 as NOW
        fx=self.fx
        fx.c.execute('DELETE FROM personal_email_handoff_intents WHERE email_id=?',
                     (fx.id,))
        fx.c.execute('''INSERT INTO email_inbound(
            id,message_id,from_addr,from_name,subject,body_text,
            to_json,cc_json,customer_id,mailbox_account_id,
            received_at_bj,imap_folder,imap_uid,kind,match_status)
            VALUES('INB-STEP4','<parent-step4@example.test>',
              'buyer2@example.test','Synthetic buyer','Sample inquiry',
              'Please send a fake quote.','["sales2@lanjingchemical.com"]',
              '[]','CUS-SECOND','mail_second_fake',
              '2035-11-13 09:00:00','INBOX','120','inquiry','matched')''')
        parent=dict(fx.c.execute(
            "SELECT * FROM email_inbound WHERE id='INB-STEP4'").fetchone())
        reply=THREAD.build_reply_body('Mock quote, not for transmission.',
            parent,signature_text='Second Staff Signature')
        fx.c.execute('''UPDATE email_outbox SET
           reply_to_inbound_id='INB-STEP4',send_at_beijing=NULL,
           in_reply_to='<parent-step4@example.test>',
           references_json=?,body_text=? WHERE id=?''',
           (json.dumps(['<parent-step4@example.test>']),reply,fx.id))
        row=dict(fx.c.execute('SELECT * FROM email_outbox WHERE id=?',
                              (fx.id,)).fetchone())
        digest=EOS.compute_content_hash(row)
        fx.c.execute('''UPDATE email_outbox SET content_hash=?,
            approved_content_hash=? WHERE id=?''',(digest,digest,fx.id))
        fx.c.commit()
        switches={'CRM_ACTIVE_COMPANY':'LANJING',
          'CRM_EMPLOYEE_SCOPED_WRITES_ENABLED':'1',
          'CRM_PERSONAL_APPROVAL_RELEASE_ENABLED':'1',
          'CRM_PERSONAL_IMMEDIATE_RELEASE_ENABLED':'1',
          'CRM_PERSONAL_DELIVERY_WRITER_RELEASE_ENABLED':'1'}
        with patch.dict(os.environ,switches), \
             patch.object(NOW.EOS,'pre_send_errors',return_value=[]), \
             patch.object(NOW.HOURS,'plan_errors',return_value=[]):
            first=NOW.send_once(fx.db,fx.owner,fx.id,digest,
                transport=self.transport,receipt_key=TEST_KEY,
                immediate_key=TEST_KEY)
            self.assertEqual(first['state'],'needs_reconcile',first)
            self.assertFalse(first['safe_to_auto_retry'])
            second=NOW.send_once(fx.db,fx.owner,fx.id,digest,
                transport=self.transport,receipt_key=TEST_KEY,
                immediate_key=TEST_KEY)
            self.assertEqual(second['state'],'needs_reconcile',second)
        posts=[r for r in self.network if r[0]=='POST']
        self.assertEqual(len(posts),1,self.network)
        self.assertEqual(fx.c.execute('SELECT status FROM email_outbox WHERE id=?',
                                     (fx.id,)).fetchone()[0],'approved')
        self.assertIsNone(fx.c.execute(
            'SELECT crm_event_id FROM email_outbox WHERE id=?',
            (fx.id,)).fetchone()[0])

    def _accept_schedule_locally(self):
        fx=self.fx
        ack=UNIFIED.enqueue(fx.c,fx.owner,fx.id,fx.payload,
                            transport=self.transport,key=TEST_KEY)
        self.assertTrue(ack['ok'],ack)
        fx.c.execute('''UPDATE email_outbox SET status='scheduled',
            email_mcp_msgid=?,transport_job_account_id=?,
            scheduled_at='2035-11-14 09:00:00' WHERE id=?''',
            (ack['msgid'],fx.account,fx.id))
        fx.c.execute('''UPDATE personal_email_handoff_intents
            SET state='accepted',remote_msgid=? WHERE email_id=?''',
            (ack['msgid'],fx.id))
        fx.c.commit()
        return ack

    def test_scheduled_delivery_receipt_does_not_create_false_crm_timeline(self):
        import multi_sales_personal_delivery_writer_m653 as WRITER
        fx=self.fx
        self._accept_schedule_locally()
        import multi_sales_step3_outbound as SMTP
        synthetic=SMTP.dispatch_due(fx.db,fx.root,fx.pool,fx.owner,fx.account,
                                    now='2035-11-15 09:02:00',synthetic=True)
        self.assertTrue(synthetic['smtp_accepted'])
        flags={'CRM_ACTIVE_COMPANY':'LANJING',
               'CRM_EMPLOYEE_SCOPED_WRITES_ENABLED':'1',
               'CRM_PERSONAL_DELIVERY_WRITER_RELEASE_ENABLED':'1',
               'CRM_PERSONAL_RESULT_WRITE_ENABLED':'1'}
        with patch.dict(os.environ,flags):
            result=WRITER.reconcile(fx.db,fx.owner,fx.id,
                transport=self.transport,receipt_key=TEST_KEY)
        self.assertEqual(result['state'],'delivery_unknown',result)
        self.assertFalse(result['safe_to_auto_retry'])
        actual=fx.c.execute('''SELECT status,crm_event_id
            FROM email_outbox WHERE id=?''',(fx.id,)).fetchone()
        self.assertEqual(actual['status'],'scheduled')
        self.assertIsNone(actual['crm_event_id'])

    def test_independent_sent_evidence_projects_one_original_crm_event(self):
        """A signed queue receipt alone cannot make an outbound event."""
        import sqlite3
        import multi_sales_personal_result_apply as APPLY
        import multi_sales_step3_outbound as SMTP
        fx=self.fx
        self._accept_schedule_locally()
        SMTP.dispatch_due(fx.db,fx.root,fx.pool,fx.owner,fx.account,
                          now='2035-11-15 09:02:00',synthetic=True)
        before=UNIFIED.receipt(fx.c,fx.owner,fx.id,
                               transport=self.transport,key=TEST_KEY)
        self.assertEqual(before['job']['status'],'delivery_unconfirmed')
        with sqlite3.connect(fx.queue) as queue:
            # Only a fictional worker test can mark its fake archive copy
            # confirmed. Production must use independent signed Sent proof.
            queue.execute('UPDATE outbox SET error=NULL WHERE external_id=?',
                          (fx.id,))
        remote=UNIFIED.receipt(fx.c,fx.owner,fx.id,
                               transport=self.transport,key=TEST_KEY)
        self.assertEqual(remote['job']['status'],'sent')
        self.assertEqual(remote['job']['smtp_status'],'sent')
        without=APPLY.apply(fx.c,fx.id,remote,
            owner_user_id=fx.owner,mailbox_account_id=fx.account,
            require_enabled=False,sent_verifier=None)
        self.assertFalse(without['changed'])
        self.assertIsNone(fx.c.execute(
            'SELECT crm_event_id FROM email_outbox WHERE id=?',
            (fx.id,)).fetchone()[0])
        def fictional_sent_proof(conn,row,job):
            return {'matches':1,'folder':'Sent','uid':'42',
                    'message_id':job['smtp_message_id'],
                    'mailbox_account_id':fx.account}
        applied=APPLY.apply(fx.c,fx.id,remote,
            owner_user_id=fx.owner,mailbox_account_id=fx.account,
            require_enabled=False,sent_verifier=fictional_sent_proof)
        self.assertEqual(applied['status'],'sent')
        fx.c.commit()
        result=fx.c.execute('''SELECT status,crm_event_id
            FROM email_outbox WHERE id=?''',(fx.id,)).fetchone()
        self.assertEqual(result['status'],'sent')
        self.assertTrue(result['crm_event_id'])
        events=fx.c.execute('''SELECT COUNT(*) FROM events
            WHERE id=? AND customer_id='CUS-SECOND' AND direction='out' ''',
            (result['crm_event_id'],)).fetchone()[0]
        self.assertEqual(events,1)
        again=APPLY.apply(fx.c,fx.id,remote,
            owner_user_id=fx.owner,mailbox_account_id=fx.account,
            require_enabled=False,sent_verifier=fictional_sent_proof)
        self.assertFalse(again['changed'])
        self.assertEqual(fx.c.execute('''SELECT COUNT(*) FROM events
            WHERE id=?''',(result['crm_event_id'],)).fetchone()[0],1)

    def test_smtp_claim_races_first_schedule_receipt_without_losing_intent(self):
        import multi_sales_personal_handoff_live_m652 as HANDOFF
        import multi_sales_step3_outbound as SMTP
        fx=self.fx
        ack=UNIFIED.enqueue(fx.c,fx.owner,fx.id,fx.payload,
                            transport=self.transport,key=TEST_KEY)
        self.assertEqual(ack['status'],'ack_only')
        # The scheduler claims the queue before CRM receives its first GET.
        SMTP.dispatch_due(fx.db,fx.root,fx.pool,fx.owner,fx.account,
                          now='2035-11-15 09:02:00',synthetic=True)
        receipt=UNIFIED.receipt(fx.c,fx.owner,fx.id,
                                transport=self.transport,key=TEST_KEY)
        self.assertEqual(receipt['job']['status'],'delivery_unconfirmed')
        accepted=HANDOFF._settle(fx.db,fx.owner,fx.id,receipt,posted=ack)
        self.assertEqual(accepted['state'],'accepted',accepted)
        self.assertTrue(accepted['requires_delivery_reconciliation'])
        out=fx.c.execute('''SELECT status,crm_event_id,email_mcp_msgid
              FROM email_outbox WHERE id=?''',(fx.id,)).fetchone()
        self.assertEqual(out['status'],'scheduled')
        self.assertIsNone(out['crm_event_id'])
        self.assertEqual(out['email_mcp_msgid'],ack['msgid'])

    def test_scheduled_cancellation_uses_single_signed_4193_writer(self):
        import multi_sales_personal_delivery_writer_m653 as WRITER
        fx=self.fx
        self._accept_schedule_locally()
        flags={'CRM_ACTIVE_COMPANY':'LANJING',
               'CRM_EMPLOYEE_SCOPED_WRITES_ENABLED':'1',
               'CRM_PERSONAL_DELIVERY_WRITER_RELEASE_ENABLED':'1'}
        with patch.dict(os.environ,flags):
            result=WRITER.cancel_once(fx.db,fx.owner,fx.id,
                transport=self.transport,receipt_key=TEST_KEY,cancel_key=TEST_KEY)
        self.assertTrue(result['ok'],result)
        self.assertEqual(result['status'],'cancelled')
        self.assertEqual(fx.c.execute('SELECT status FROM email_outbox WHERE id=?',
                                     (fx.id,)).fetchone()[0],'cancelled')
        self.assertEqual(len([r for r in self.network if r[0]=='POST' and
           '/cancel/' in r[1]]),1)
