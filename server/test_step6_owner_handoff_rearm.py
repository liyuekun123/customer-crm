"""Owner-confirmed recovery from a proven absent 4193 queue; FAKE ONLY."""
from __future__ import annotations

import os
import json
import unittest
import httpx
from datetime import datetime,timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from unittest.mock import patch

from fastapi import HTTPException

import multi_sales_personal_handoff_live_m652 as LIVE
import multi_sales_original_views_m631 as VIEWS
import multi_sales_personal_writer_m651 as WRITER
import multi_sales_step4_transport as UNIFIED
from test_multi_sales_step4_business_e2e import Step4UnifiedQueueClientTests,TEST_KEY


class OwnerSignedEmptyQueueRecovery(unittest.TestCase):
    def setUp(self):
        fixture=Step4UnifiedQueueClientTests(
            'test_signed_enqueue_read_receipt_and_original_engine_delivery')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture=fixture
        self.fx=fixture.fx
        self.hash=self.fx.payload['request_hash']
        self.fx.c.execute("""UPDATE personal_email_handoff_intents
             SET state='needs_reconcile',remote_msgid=NULL,
             created_at=?,changed_at=? WHERE email_id=?""",(
             (datetime.now(ZoneInfo('Asia/Shanghai'))+timedelta(seconds=15))
                 .strftime('%Y-%m-%d %H:%M:%S'),
             (datetime.now(ZoneInfo('Asia/Shanghai'))-timedelta(minutes=6))
                 .strftime('%Y-%m-%d %H:%M:%S'),self.fx.id))
        self.fx.c.commit()
        env=patch.dict(os.environ,{
            'CRM_ACTIVE_COMPANY':'LANJING',
            'CRM_EMPLOYEE_SCOPED_WRITES_ENABLED':'1',
            'CRM_PERSONAL_APPROVAL_RELEASE_ENABLED':'1',
            'CRM_PERSONAL_HANDOFF_PREPARE_ENABLED':'1',
            'CRM_PERSONAL_ENQUEUE_RELEASE_ENABLED':'1'})
        env.start();self.addCleanup(env.stop)

    def state(self):
        return self.fx.c.execute("""SELECT state FROM
            personal_email_handoff_intents WHERE email_id=?""",
            (self.fx.id,)).fetchone()[0]

    def recover(self,actor=None,confirmed=True):
        with patch.object(LIVE.HOURS,'plan_errors',return_value=[]):
            return LIVE.rearm_after_verified_absence(
                self.fx.db,actor or self.fx.owner,self.fx.id,self.hash,
                confirmed_by_owner=confirmed,
                transport=self.fixture.transport,receipt_key=TEST_KEY,
                runtime_root=self.fx.root)

    def test_signed_not_found_and_preexisting_append_only_queue_rearm_once(self):
        result=self.recover()
        self.assertTrue(result['ok'])
        self.assertEqual(result['state'],'prepared')
        self.assertTrue(result['manual_second_confirmation_required'])
        self.assertFalse(result['new_dispatch'])
        self.assertFalse(result['email_sent'])
        self.assertEqual(self.state(),'prepared')
        self.assertEqual(self.fx.c.execute(
            'SELECT count(*) FROM change_log WHERE entity=? AND entity_id=?',
            ('personal_email_handoff_intents',self.fx.id)).fetchone()[0],1)
        self.assertEqual(self.fx.c.execute(
            'SELECT count(*) FROM personal_email_handoff_intents WHERE remote_msgid IS NOT NULL'
        ).fetchone()[0],0)
        self.assertTrue(self.fixture.network)
        self.assertTrue(all(x[0]=='GET' for x in self.fixture.network))
        self.assertEqual(self.fx.c.execute(
            'SELECT status FROM email_outbox WHERE id=?',
            (self.fx.id,)).fetchone()[0],'approved')
        with self.assertRaises(HTTPException):
            self.recover()

    def test_owner_confirmation_required_even_if_queue_empty(self):
        # The normal approval list must offer the standard schedule action
        # on an approved pending-reconcile email. The signed queue proof
        # still runs on the owner's subsequent schedule click.
        ready={'approval_available':True,'schedule_available':True,
               'cancel_reconcile_available':True,'immediate_send_available':True,
               'approval_block_reason':'','schedule_block_reason':''}
        with patch.object(VIEWS.PERSONAL_RELEASE,'inspect',return_value=ready):
            projected=VIEWS.approvals(self.fx.c,self.fx.owner)
        mail=next(x for x in projected['items'] if x['id']==self.fx.id)
        self.assertEqual(mail['status'],'approved')
        self.assertEqual(mail['personal_handoff_state'],'needs_reconcile')
        self.assertTrue(mail['schedule_available'])
        self.assertFalse(mail['cancel_available'])
        with self.assertRaises(HTTPException) as ctx:
            self.recover(confirmed=False)
        self.assertEqual(ctx.exception.status_code,409)
        self.assertEqual(self.state(),'needs_reconcile')
        self.assertEqual(self.fixture.network,[])

    def test_one_standard_schedule_confirmation_recovers_and_queues_once(self):
        # Exactly one human schedule click: signed absence recovery, original
        # immutable prepare, one signed 4193 queue POST, one signed receipt.
        # All SMTP is synthetic and no original customer is touched.
        restored=self.recover()
        self.assertTrue(restored['remote_not_found_verified'])
        with patch.object(WRITER.HOURS,'plan_errors',return_value=[]), patch.object(
                LIVE.HOURS,'plan_errors',return_value=[]):
            prepared=WRITER.prepare_handoff(self.fx.db,self.fx.owner,
                                            self.fx.id,self.hash)
            result=LIVE.dispatch_once(self.fx.db,self.fx.owner,self.fx.id,
                                      transport=self.fixture.transport,
                                      receipt_key=TEST_KEY,enqueue_key=TEST_KEY)
            again=LIVE.dispatch_once(self.fx.db,self.fx.owner,self.fx.id,
                                     transport=self.fixture.transport,
                                     receipt_key=TEST_KEY,enqueue_key=TEST_KEY)
        self.assertTrue(prepared['ok'])
        self.assertEqual(result['state'],'accepted')
        self.assertTrue(result['remote_msgid'])
        self.assertEqual(again['state'],'accepted')
        self.assertEqual([m for m,_ in self.fixture.network if m=='POST'],
                         ['POST'])
        self.assertEqual(self.fx.c.execute(
            'SELECT status FROM email_outbox WHERE id=?',
            (self.fx.id,)).fetchone()[0],'scheduled')
        self.assertIsNone(self.fx.c.execute(
            'SELECT smtp_message_id FROM email_outbox WHERE id=?',
            (self.fx.id,)).fetchone()[0])

    def test_existing_remote_schedule_reconciles_without_new_queue_post(self):
        # EML-0366 production regression: 4193 accepted while the CRM did
        # not recognize the minute/second equivalent time in its receipt.
        # The next normal schedule click must *adopt* the existing job.
        self.fx.c.execute('''UPDATE personal_email_handoff_intents
            SET state='in_flight' WHERE email_id=?''',(self.fx.id,))
        self.fx.c.commit()
        ack=UNIFIED.enqueue(self.fx.c,self.fx.owner,self.fx.id,self.fx.payload,
                             transport=self.fixture.transport,key=TEST_KEY)
        self.assertTrue(ack['ok'])
        self.fx.c.execute('''UPDATE personal_email_handoff_intents
            SET state='needs_reconcile' WHERE email_id=?''',(self.fx.id,))
        self.fx.c.commit()
        prior_post_count=sum(m=='POST' for m,_ in self.fixture.network)
        self.assertEqual(self.state(),'needs_reconcile')
        # Deliberately make the signed loopback response MINUTE precision
        # against this fixture's SECOND-precision approved time. The real
        # failure was the inverse, and the strict instant comparison must
        # work in either direction without changing the approved clock.
        original=self.fixture.transport
        def alternate_precision(request):
            resp=original.handle_request(request)
            if ('/receipt/' in request.url.path and resp.status_code==200
                    and resp.json().get('status')=='scheduled'):
                data=resp.json()
                data['send_at_beijing']=data['send_at_beijing'][:-3]
                return httpx.Response(200,json=data)
            return resp
        wire=httpx.MockTransport(alternate_precision)
        settlement=LIVE.reconcile(self.fx.db,self.fx.owner,self.fx.id,
                                  transport=wire,
                                  receipt_key=TEST_KEY)
        self.assertEqual(settlement['state'],'accepted',settlement)
        self.assertTrue(settlement['ok'])
        self.assertEqual(settlement['remote_msgid'],ack['msgid'])
        self.assertEqual(self.state(),'accepted')
        self.assertEqual(self.fx.c.execute(
            'SELECT status FROM email_outbox WHERE id=?',
            (self.fx.id,)).fetchone()[0],'scheduled')
        self.assertEqual(self.fx.c.execute(
            'SELECT email_mcp_msgid FROM email_outbox WHERE id=?',
            (self.fx.id,)).fetchone()[0],ack['msgid'])
        ready={'approval_available':True,'schedule_available':True,
               'cancel_reconcile_available':True,'immediate_send_available':True,
               'approval_block_reason':'','schedule_block_reason':''}
        with patch.object(VIEWS.PERSONAL_RELEASE,'inspect',return_value=ready):
            projected=VIEWS.approvals(self.fx.c,self.fx.owner)
        scheduled=next(x for x in projected['items'] if x['id']==self.fx.id)
        self.assertEqual(scheduled['status'],'scheduled')
        self.assertEqual(scheduled['personal_handoff_state'],'accepted')
        self.assertTrue(scheduled['cancel_available'])
        self.assertEqual(scheduled['email_mcp_msgid'],ack['msgid'])
        self.assertEqual(sum(m=='POST' for m,_ in self.fixture.network),
                         prior_post_count)
        repeat=LIVE.reconcile(self.fx.db,self.fx.owner,self.fx.id,
                              transport=wire,
                              receipt_key=TEST_KEY)
        self.assertEqual(repeat['state'],'accepted')
        self.assertEqual(sum(m=='POST' for m,_ in self.fixture.network),
                         prior_post_count)
        self.assertIsNone(self.fx.c.execute(
            'SELECT smtp_message_id FROM email_outbox WHERE id=?',
            (self.fx.id,)).fetchone()[0])

    def test_migrated_first_touch_accepted_queue_clears_only_historical_attention(self):
        # Reproduces Kenpoly-style EML-0367: a signed scheduled 4193 job
        # exists, but the old 4192 migration left needs_attention=1.
        self.recover()
        with (patch.object(WRITER.HOURS,'plan_errors',return_value=[]),
              patch.object(LIVE.HOURS,'plan_errors',return_value=[])):
            WRITER.prepare_handoff(self.fx.db,self.fx.owner,self.fx.id,self.hash)
            sent=LIVE.dispatch_once(self.fx.db,self.fx.owner,self.fx.id,
                                    transport=self.fixture.transport,
                                    receipt_key=TEST_KEY,enqueue_key=TEST_KEY)
        self.assertEqual(sent['state'],'accepted')
        self.fx.c.execute('''UPDATE email_outbox
            SET needs_attention=1,
                ai_metadata_json=?
            WHERE id=?''',(json.dumps({'step6_migrated_legacy':
                       {'old_queue_status':'cancelled'}}),self.fx.id))
        self.fx.c.commit()
        release={'approval_available':True,'schedule_available':True,
                 'cancel_reconcile_available':True,'immediate_send_available':True,
                 'approval_block_reason':'','schedule_block_reason':''}
        def projected():
            with patch.object(VIEWS.PERSONAL_RELEASE,'inspect',
                              return_value=release):
                return next(x for x in VIEWS.approvals(
                    self.fx.c,self.fx.owner)['items'] if x['id']==self.fx.id)
        good=projected()
        self.assertEqual(good['status'],'scheduled')
        self.assertTrue(good['needs_attention'])  # preserve audit
        self.assertTrue(good['legacy_scheduled_attention_resolved'])
        self.assertFalse(good['needs_attention_display'])
        self.assertFalse(good['legacy_parent_attention_resolved'])
        self.assertTrue(good['cancel_available'])
        # No unverified or mismatched remote receipt can erase a warning.
        for sql in (
            "UPDATE personal_email_handoff_intents SET remote_msgid='<wrong@test>' WHERE email_id=?",
            "UPDATE personal_email_handoff_intents SET state='needs_reconcile' WHERE email_id=?",
            "UPDATE personal_email_handoff_intents SET approved_content_hash='wrong' WHERE email_id=?"
        ):
            self.fx.c.execute('SAVEPOINT tampered')
            self.fx.c.execute(sql,(self.fx.id,))
            self.assertTrue(projected()['needs_attention_display'])
            self.fx.c.execute('ROLLBACK TO SAVEPOINT tampered')
            self.fx.c.execute('RELEASE SAVEPOINT tampered')
        for sql,params in (
            ('UPDATE email_outbox SET error=? WHERE id=?',
             ('Synthetic transport failure',self.fx.id)),
            ('UPDATE email_outbox SET delivery_status=? WHERE id=?',
             ('smtp_presend_retry_pending',self.fx.id)),
        ):
            self.fx.c.execute('SAVEPOINT independent_risk')
            self.fx.c.execute(sql,params)
            self.assertTrue(projected()['needs_attention_display'])
            self.fx.c.execute('ROLLBACK TO SAVEPOINT independent_risk')
            self.fx.c.execute('RELEASE SAVEPOINT independent_risk')
        self.assertFalse(projected()['needs_attention_display'])
        self.assertEqual(sum(method=='POST' for method,_ in self.fixture.network),1)

    def test_repeated_signed_absent_reconciliation_preserves_quiet_guard(self):
        # Previously a no-effect GET reset changed_at every time and
        # rearm always raised 'wait for handoff' even after an hour.
        initial=self.fx.c.execute(
            'SELECT changed_at FROM personal_email_handoff_intents WHERE email_id=?',
            (self.fx.id,)).fetchone()[0]
        for _ in range(5):
            result=LIVE.reconcile(self.fx.db,self.fx.owner,self.fx.id,
                                  transport=self.fixture.transport,
                                  receipt_key=TEST_KEY)
            self.assertEqual(result['state'],'needs_reconcile')
            self.assertFalse(result['ok'])
        unchanged=self.fx.c.execute(
            'SELECT changed_at FROM personal_email_handoff_intents WHERE email_id=?',
            (self.fx.id,)).fetchone()[0]
        self.assertEqual(unchanged,initial)
        self.assertEqual(sum(m=='POST' for m,_ in self.fixture.network),0)
        ready=self.recover()
        self.assertEqual(ready['state'],'prepared')

    def test_real_recent_uncertain_enqueue_still_requires_quiet_window(self):
        self.fx.c.execute(
            'UPDATE personal_email_handoff_intents SET changed_at=? WHERE email_id=?',
            (datetime.now(ZoneInfo('Asia/Shanghai')).strftime(
                '%Y-%m-%d %H:%M:%S'),self.fx.id))
        self.fx.c.commit()
        with self.assertRaises(HTTPException) as error:
            self.recover()
        self.assertEqual(error.exception.status_code,409)
        self.assertEqual(self.state(),'needs_reconcile')
        self.assertEqual(sum(m=='POST' for m,_ in self.fixture.network),0)

    def test_other_employee_cannot_rearm(self):
        with self.assertRaises(HTTPException):
            self.recover(actor='usr_alex')
        self.assertEqual(self.state(),'needs_reconcile')

    def test_remote_job_cannot_rearm_even_if_approval_preserved(self):
        # The test-only queue uses an existing frozen approved envelope.
        # The fixture already froze the original fake mail approval.
        from multi_sales_employee_transport_protocol import envelope
        from multi_sales_employee_queue_v2 import enqueue
        current=envelope(self.fx.identity,'enqueue',self.fx.id,self.fx.payload)
        from multi_sales_employee_transport_protocol import signed_headers,canonical,verify,target
        raw=canonical(current,self.fx.identity)
        url=target(self.fx.identity,'enqueue',self.fx.id)
        headers=signed_headers(self.fx.identity,'POST',url,
                               self.fx.owner,raw,TEST_KEY)
        verified=verify(self.fx.identity,'POST',url,headers,raw,TEST_KEY)
        enqueue(self.fx.identity,self.fx.queue,verified)
        with self.assertRaises(HTTPException) as ctx:
            self.recover()
        self.assertEqual(ctx.exception.status_code,409)
        self.assertEqual(self.state(),'needs_reconcile')

    def test_broken_signed_remote_receipt_denies_and_does_not_post(self):
        with patch.object(LIVE,'_read',side_effect=LIVE.UNIFIED.Step4TransportDenied(
                    'signed-only read denied')):
            with self.assertRaises(HTTPException) as ctx:
                self.recover()
        self.assertEqual(ctx.exception.status_code,409)
        self.assertEqual(self.state(),'needs_reconcile')
        self.assertEqual(self.fixture.network,[])

    def test_recent_unknown_result_requires_settlement_time(self):
        self.fx.c.execute("""UPDATE personal_email_handoff_intents
            SET changed_at=? WHERE email_id=?""",(
            datetime.now(ZoneInfo('Asia/Shanghai')).strftime(
                '%Y-%m-%d %H:%M:%S'),self.fx.id))
        self.fx.c.commit()
        with self.assertRaises(HTTPException):
            self.recover()
        self.assertEqual(self.state(),'needs_reconcile')


class StandardScheduleButtonContract(unittest.TestCase):
    def test_scheduled_mail_never_appears_in_failure_bucket(self):
        source=(Path(__file__).resolve().parents[1]/'web'/'app.js').read_text()
        start=source.index('const failed = approvalItems.filter')
        end=source.index('const uncertain = approvalItems.filter',start)
        failed_bucket=source[start:end]
        self.assertIn('!["scheduled","sending"].includes(x.status)',
                      failed_bucket)
        self.assertIn('x.status === "failed"',failed_bucket)

    def test_one_click_checks_durable_receipt_before_any_enqueue(self):
        source=(Path(__file__).resolve().parents[1]/'web'/'app.js').read_text()
        begin=source.index('"#approvalsBody [data-approval-schedule]"')
        end=source.index('"#approvalsBody [data-approval-cancel]"',begin)
        flow=source[begin:end]
        calls=('reconcile-personal-handoff','rearm-personal-handoff',
               'prepare-personal-handoff','dispatch-personal-handoff')
        positions=[flow.index(value) for value in calls]
        self.assertEqual(positions,sorted(positions))
        self.assertIn('if (settled?.state === "accepted")',flow)
        self.assertIn('await refreshApprovalsAfterAction(m.id)',flow)
        self.assertIn('confirmed_by_owner:true',flow)
        self.assertNotIn('data-approval-rearm',flow)


if __name__=='__main__':unittest.main()
