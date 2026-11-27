"""Cutover regression: new Alex AI drafts and old unbound approvals never use 4192.

All fixtures are synthetic, in temporary SQLite, with no network or SMTP.
"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
from unittest.mock import patch

from fastapi import HTTPException

import db
import email_outbox_service as EOS
import email_mcp_client as OLD
import multi_sales_email_dispatch as DISPATCH
import multi_sales_email_policy as POLICY
import multi_sales_mailbox as MAIL
import multi_sales_4193_legacy_draft_rebind as REBIND
import luoke_business_context as BRAND
import multi_sales_step5_writer_stop as STOP
import router_email as ORIGINAL_ROUTER


class RetiredLegacyMailTests(unittest.TestCase):
    def setUp(self):
        folder=tempfile.TemporaryDirectory(prefix='lanjing_retired_4192_synthetic_')
        self.addCleanup(folder.cleanup)
        self.db=Path(folder.name)/'crm.sqlite'
        self.conn=sqlite3.connect(self.db)
        self.conn.row_factory=sqlite3.Row
        db.init_db(self.conn)
        # This unit-test fixture must include the immutable attachment
        # receipt tables now owned by the personal approval service.
        import multi_sales_attachment_receipt_m643 as RECEIPTS
        self.conn.execute(RECEIPTS.SCHEMA)
        self.conn.execute(RECEIPTS.HISTORY_SCHEMA)
        self.conn.execute('''CREATE TABLE IF NOT EXISTS personal_email_handoff_intents(
            email_id TEXT PRIMARY KEY)''')
        self.addCleanup(self.conn.close)
        self.conn.execute("""INSERT INTO customers(id,name,status,owner_user_id)
             VALUES('CUS-FAKE','Fictional polymer buyer','待开发','usr_alex')""")
        self.conn.execute("""INSERT INTO channel_accounts(
            id,company_id,channel,address_normalized,verification_status,enabled)
            VALUES('mail_fake_alex','LANJING','email',
                   'alex-synthetic@example.test','verified',1)""")
        self.conn.execute("""INSERT INTO user_channel_bindings(
            user_id,account_id,permission,is_default,active)
            VALUES('usr_alex','mail_fake_alex','owner',1,1)""")
        self.conn.commit()
        self.mail={'id':'mail_fake_alex','address_normalized':'alex@lanjingchemical.com',
                   'permission':'owner','verification_status':'verified','company_id':'LANJING'}
        self.sig={'signature_text':'Alex Li\nSynthetic Company\nEmail: alex@lanjingchemical.com',
                  'signature_html':'<div>Alex Li — Synthetic Company</div>',
                  'snapshot_hash':'s'*64}
        self.text='Hello fictional buyer,\n\nBest regards,\n\n'+self.sig['signature_text']
        self.html='<div>Hello fictional buyer.</div>'+self.sig['signature_html']
        self.env=patch.dict(os.environ,{'CRM_ACTIVE_COMPANY':'LANJING',
             'CRM_NATIVE_EMPLOYEE_ROUTING':'1','CRM_4192_RETIRED':'1',
             'CRM_MULTI_USER_AUTH':'0','CRM_TEST_MODE':'1'})
        self.env.start();self.addCleanup(self.env.stop)
        self.bound=patch.object(MAIL,'bound_mailbox',return_value=self.mail)
        self.owned=patch.object(MAIL,'bound_employee_identity_mailbox',return_value=self.mail)
        self.signature=patch.object(MAIL,'signature_snapshot',return_value=self.sig)
        for m in (self.bound,self.owned,self.signature):
            m.start();self.addCleanup(m.stop)

    def add(self,eid='EML-FAKE',*,status='approved',signature=True):
        text=self.text if signature else 'Hello unsigned fictional buyer'
        d={'customer_id':'CUS-FAKE','to_addr':'fictional@example.test',
           'subject':'Synthetic additive supply','body_text':text,
           'body_html':self.html if signature else '<div>Unsigned</div>',
           'attachments_json':'[]','references_json':'[]',
           'send_at_beijing':'2099-11-09 22:00'}
        digest=EOS.compute_content_hash(d)
        self.conn.execute("""INSERT INTO email_outbox(
             id,customer_id,to_addr,subject,body_text,body_html,attachments_json,
             references_json,send_at_beijing,status,approval_status,
             content_hash,approved_content_hash,approved_at,approved_by,
             ai_metadata_json,created_at,updated_at) 
             VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",(
             eid,d['customer_id'],d['to_addr'],d['subject'],d['body_text'],d['body_html'],
             '[]','[]',d['send_at_beijing'],status,
             'approved' if status=='approved' else 'awaiting_approval',
             digest,digest if status=='approved' else None,
             '2099-11-08 10:00:00' if status=='approved' else None,
             'user' if status=='approved' else None,'{}',
             '2099-11-08 09:00:00','2099-11-08 10:00:00'))
        self.conn.commit()
        return digest

    def payload(self,digest,confirmed=True):
        return REBIND.RebindIn(expected_content_hash=digest,
                               confirmed_by_owner=confirmed)

    def test_owner_can_rebind_existing_exact_signature_but_must_reapprove(self):
        old=self.add()
        result=REBIND.rebind(self.db,'usr_alex','EML-FAKE',self.payload(old))
        self.assertTrue(result['ok'])
        self.assertEqual(result['status'],'awaiting_approval')
        self.assertTrue(result['old_approval_revoked'])
        self.assertFalse(result['new_queue_created'])
        self.assertFalse(result['smtp_sent'])
        mail=dict(self.conn.execute("SELECT * FROM email_outbox WHERE id='EML-FAKE'").fetchone())
        self.assertEqual(mail['mailbox_account_id'],self.mail['id'])
        self.assertEqual(mail['sales_owner_user_id'],'usr_alex')
        self.assertEqual(mail['body_text'],self.text)
        self.assertEqual(mail['body_html'],self.html)
        self.assertEqual(mail['send_at_beijing'],'2099-11-09 22:00')
        self.assertNotEqual(mail['content_hash'],old)
        self.assertEqual(mail['content_hash'],EOS.compute_content_hash(mail))
        for key in ('approved_content_hash','approved_at','approved_by',
                    'approved_by_user_id','email_mcp_msgid','smtp_message_id',
                    'sent_at','scheduled_at'):
            self.assertIsNone(mail[key],key)
        with self.assertRaises(HTTPException):
            REBIND.rebind(self.db,'usr_alex','EML-FAKE',self.payload(old))

    def test_owner_can_rebind_then_approve_new_hash_without_queue_or_smtp(self):
        # Model the one-click UI workflow using only a disposable fake buyer.
        # Commercial preflight is mocked; this checks identity/version
        # transitions without asserting that a real buyer is send-eligible.
        import multi_sales_personal_writer_m651 as WRITER
        import multi_sales_original_draft_m632 as DRAFT
        original=self.add('EML-ONE-CLICK',status='awaiting_approval')
        rebound=REBIND.rebind(self.db,'usr_alex','EML-ONE-CLICK',self.payload(original))
        self.assertNotEqual(original,rebound['content_hash'])
        with (patch.dict(os.environ,{'CRM_PERSONAL_APPROVAL_RELEASE_ENABLED':'1',
                                    'CRM_EMPLOYEE_SCOPED_WRITES_ENABLED':'1'}),
              patch.object(WRITER.REVIEW,'inspect',return_value={
                  'business_checks_passed':True,'blocking_reasons':[]})):
            approved=WRITER.approve(self.db,'usr_alex','EML-ONE-CLICK',
                DRAFT.ApprovalIn(expected_content_hash=rebound['content_hash'],
                                 approved_by='usr_alex'))
        self.assertEqual(approved['approved_content_hash'],rebound['content_hash'])
        self.assertFalse(approved['remote_queued'])
        self.assertFalse(approved['email_sent'])
        mail=dict(self.conn.execute("SELECT * FROM email_outbox WHERE id='EML-ONE-CLICK'").fetchone())
        self.assertEqual(mail['status'],'approved')
        self.assertEqual(mail['approved_content_hash'],mail['content_hash'])
        self.assertEqual(mail['sales_owner_user_id'],'usr_alex')
        self.assertEqual(mail['body_text'],self.text)
        self.assertEqual(mail['body_html'],self.html)
        self.assertIsNone(mail['email_mcp_msgid'])
        self.assertIsNone(mail['scheduled_at'])
        self.assertIsNone(mail['sent_at'])

    def test_rebinding_requires_owner_explicit_confirmation(self):
        digest=self.add()
        with self.assertRaises(HTTPException) as err:
            REBIND.rebind(self.db,'usr_alex','EML-FAKE',self.payload(digest,False))
        self.assertEqual(err.exception.status_code,409)
        self.assertEqual(self.conn.execute("SELECT status FROM email_outbox WHERE id='EML-FAKE'").fetchone()[0],'approved')

    def test_foreign_owner_stale_hash_and_wrong_signature_fail_closed(self):
        digest=self.add()
        for who,hashval in (('usr_fake_iris',digest),('usr_alex','0'*64)):
            with self.assertRaises(HTTPException):
                REBIND.rebind(self.db,who,'EML-FAKE',self.payload(hashval))
        unsigned=self.add('EML-UNSIGNED',signature=False)
        with self.assertRaises(HTTPException):
            REBIND.rebind(self.db,'usr_alex','EML-UNSIGNED',self.payload(unsigned))

    def test_any_prior_dispatch_evidence_blocks_rebind(self):
        digest=self.add()
        for column,value in (('email_mcp_msgid','<synthetic@example.test>'),
                             ('smtp_message_id','<sent@example.test>'),
                             ('scheduled_at','2099-11-08 10:00:00'),
                             ('sent_at','2099-11-08 10:00:00')):
            self.conn.execute('UPDATE email_outbox SET '+column+'=? WHERE id=?',
                              (value,'EML-FAKE'))
            self.conn.commit()
            with self.assertRaises(HTTPException):
                REBIND.rebind(self.db,'usr_alex','EML-FAKE',self.payload(digest))
            self.conn.execute('UPDATE email_outbox SET '+column+'=NULL WHERE id=?',
                              ('EML-FAKE',))
            self.conn.commit()

    def test_unbound_approval_and_legacy_transport_never_reach_4192(self):
        digest=self.add()
        row=dict(self.conn.execute('SELECT * FROM email_outbox WHERE id=?',
                                    ('EML-FAKE',)).fetchone())
        self.assertFalse(POLICY.approval_identity_errors(self.conn,{
              **row,'mailbox_account_id':'mail_fake_alex',
              'sales_owner_user_id':'usr_alex',
              'sender_identity_hash':MAIL.sender_snapshot_hash(self.mail),
              'signature_snapshot_hash':self.sig['snapshot_hash']}))
        self.assertTrue(POLICY.approval_identity_errors(self.conn,row))
        with self.assertRaises(OLD.EmailMCPError):
            DISPATCH._legacy_allowed(self.conn,row,outbound=True)
        with self.assertRaises(OLD.EmailMCPError):
            OLD._request('GET','/health')

    def test_retired_unbound_schedule_rejected_before_any_mail_transport(self):
        # A stale UI may submit the old global schedule action. The backend
        # must reject before ANY old service/queue lookup.
        digest=self.add('EML-STALE-UI')
        with (
            patch.object(ORIGINAL_ROUTER.SALES_EMAIL_DISPATCH,'health',
                         side_effect=AssertionError('Legacy transport called')) as health,
            patch.object(ORIGINAL_ROUTER.SALES_EMAIL_DISPATCH,'job',
                         side_effect=AssertionError('Legacy queue lookup called')) as job,
        ):
            with self.assertRaises(HTTPException) as caught:
                ORIGINAL_ROUTER._dispatch_preflight(
                    self.conn,'EML-STALE-UI',digest,'schedule')
        self.assertEqual(caught.exception.status_code,409)
        self.assertIn('发件邮箱',str(caught.exception.detail))
        health.assert_not_called()
        job.assert_not_called()
        unchanged=self.conn.execute(
            "SELECT status,mailbox_account_id,email_mcp_msgid,sent_at "
            "FROM email_outbox WHERE id='EML-STALE-UI'").fetchone()
        self.assertEqual(unchanged[0],'approved')
        self.assertTrue(all(value is None for value in unchanged[1:]))

    def test_cutover_marker_blocks_stale_process_env_before_transport(self):
        # 4180 may have the old environment when the STOP marker is written.
        digest = self.add('EML-STALE-ENV')
        with tempfile.TemporaryDirectory(prefix='step5_marker_fake_') as folder:
            marker = Path(folder) / 'step5_transition_hold.active'
            marker.write_text('lanjing-step5-legacy-scanners-held-v1\n')
            with (patch.dict(os.environ, {'CRM_4192_RETIRED': '0'}),
                  patch.object(POLICY, 'STEP5_TRANSITION_HOLD', marker),
                  patch.object(OLD, 'STEP5_TRANSITION_HOLD', marker),
                  patch.object(ORIGINAL_ROUTER.SALES_EMAIL_DISPATCH, 'health',
                               side_effect=AssertionError('legacy bridge called')) as health):
                self.assertTrue(POLICY.legacy_alex_retired())
                row = dict(self.conn.execute('SELECT * FROM email_outbox WHERE id=?',
                                             ('EML-STALE-ENV',)).fetchone())
                self.assertTrue(POLICY.approval_identity_errors(self.conn, row))
                with self.assertRaises(HTTPException) as caught:
                    ORIGINAL_ROUTER._dispatch_preflight(
                        self.conn, 'EML-STALE-ENV', digest, 'schedule')
                self.assertEqual(caught.exception.status_code, 409)
                health.assert_not_called()
                with self.assertRaises(OLD.EmailMCPError):
                    OLD._request('GET', '/health')

    def test_stale_4192_env_does_not_generate_new_unbound_alex_ai_draft(self):
        # Real 4180 may have started when 4193 health was on HOLD. A later
        # cutover marker must still drive sender-aware AI and draft freezing.
        with tempfile.TemporaryDirectory(prefix='step5_draft_marker_fake_') as folder:
            marker=Path(folder)/'step5_transition_hold.active'
            marker.write_text('lanjing-step5-legacy-scanners-held-v1\n')
            with (patch.dict(os.environ, {'CRM_4192_RETIRED':'0'}),
                  patch.object(POLICY,'STEP5_TRANSITION_HOLD',marker)):
                sender=POLICY.ai_sender_context(self.conn,'CUS-FAKE')
                self.assertEqual(sender['mailbox_account_id'],self.mail['id'])
                self.add('EML-NEW-MARKER',status='awaiting_approval')
                meta={'sender_binding':{key:sender[key] for key in
                      ('user_id','mailbox_account_id','signature_hash')}}
                self.conn.execute('''UPDATE email_outbox SET ai_provider='codex',
                     ai_metadata_json=? WHERE id='EML-NEW-MARKER' ''',
                     (json.dumps(meta),))
                frozen=POLICY.freeze_new_draft(self.conn,'EML-NEW-MARKER')
                self.assertEqual(frozen['mailbox_account_id'],self.mail['id'])
                row=dict(self.conn.execute("SELECT * FROM email_outbox WHERE id='EML-NEW-MARKER'").fetchone())
                self.assertEqual(row['status'],'awaiting_approval')
                self.assertIsNone(row['email_mcp_msgid'])
                self.assertIsNone(row['approved_content_hash'])

    def test_stale_global_approve_instructs_refresh_without_mutating_mail(self):
        digest=self.add('EML-OLD-TAB',status='awaiting_approval')
        def connect():
            con=sqlite3.connect(self.db)
            con.row_factory=sqlite3.Row
            return con
        with patch.object(ORIGINAL_ROUTER,'get_conn',side_effect=connect):
            with self.assertRaises(HTTPException) as caught:
                ORIGINAL_ROUTER.approve_email_draft(
                    'EML-OLD-TAB',ORIGINAL_ROUTER.EmailApprovalIn(
                        expected_content_hash=digest,approved_by='user'))
        self.assertEqual(caught.exception.status_code,409)
        self.assertIn('刷新 CRM 页面',str(caught.exception.detail))
        record=self.conn.execute(
            "SELECT status,mailbox_account_id,approved_at,sent_at FROM email_outbox WHERE id='EML-OLD-TAB'").fetchone()
        self.assertEqual(record['status'],'awaiting_approval')
        self.assertIsNone(record['mailbox_account_id'])
        self.assertIsNone(record['approved_at'])
        self.assertIsNone(record['sent_at'])

    def test_ui_approves_unbound_cutover_only_after_personal_rebind(self):
        js=(Path(__file__).resolve().parents[1]/'web'/'app.js').read_text()
        self.assertIn('legacy_unbound_cutover_blocked',js)
        self.assertIn('approveRetiredCutoverDraft(m,b,session)',js)
        self.assertIn('rebind-retired-mailbox',js)
        self.assertIn('old_approval_revoked!==true',js)
        self.assertIn('approved.approved_content_hash!==after.content_hash',js)
        self.assertIn('approved.remote_queued!==false',js)
        self.assertIn('sameVisible',js)
        self.assertNotIn('data-approval-rebind-retired',js)
        self.assertIn('!x.legacy_unbound_cutover_blocked',js)

    def test_alex_new_ai_draft_freezes_real_account_after_retirement(self):
        sender=POLICY.ai_sender_context(self.conn,'CUS-FAKE')
        self.assertEqual(sender['user_id'],'usr_alex')
        self.assertEqual(sender['mailbox_account_id'],self.mail['id'])
        self.assertEqual(sender['signature_hash'],self.sig['snapshot_hash'])
        self.add('EML-NEW',status='awaiting_approval')
        meta={'sender_binding':{k:sender[k] for k in
               ('user_id','mailbox_account_id','signature_hash')}}
        self.conn.execute("""UPDATE email_outbox SET ai_provider='codex',
            ai_metadata_json=? WHERE id='EML-NEW'""",(json.dumps(meta),))
        result=POLICY.freeze_new_draft(self.conn,'EML-NEW')
        self.assertTrue(result['changed'])
        self.assertEqual(result['mailbox_account_id'],self.mail['id'])
        self.assertEqual(result['owner_user_id'],'usr_alex')
        frozen=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-NEW'").fetchone())
        self.assertEqual(result['content_hash'],EOS.compute_content_hash(frozen))
        self.assertIsNone(self.conn.execute(
            "SELECT approved_content_hash FROM email_outbox WHERE id='EML-NEW'").fetchone()[0])
        self.add('EML-NOSNAPSHOT',status='awaiting_approval')
        self.conn.execute("UPDATE email_outbox SET ai_provider='codex' WHERE id='EML-NOSNAPSHOT'")
        with self.assertRaises(MAIL.MailboxIdentityError):
            POLICY.freeze_new_draft(self.conn,'EML-NOSNAPSHOT')

    def test_verified_same_employee_outbound_parent_is_allowed_but_foreign_blocked(self):
        self.add('EML-PARENT',status='awaiting_approval')
        self.conn.execute("""UPDATE email_outbox
            SET status='sent',approval_status='approved',sales_owner_user_id='usr_alex',
                mailbox_account_id='mail_fake_alex',
                smtp_message_id='<fictional-parent@example.test>',
                sent_at='2099-11-08 09:00:00'
            WHERE id='EML-PARENT'""")
        self.add('EML-FOLLOWUP',status='awaiting_approval')
        binding={k:POLICY.ai_sender_context(self.conn,'CUS-FAKE')[k] for k in
                 ('user_id','mailbox_account_id','signature_hash')}
        self.conn.execute("""UPDATE email_outbox
            SET in_reply_to='<fictional-parent@example.test>',ai_provider='codex',
                ai_metadata_json=? WHERE id='EML-FOLLOWUP'""",
            (json.dumps({'sender_binding':binding}),))
        bound=POLICY.freeze_new_draft(self.conn,'EML-FOLLOWUP')
        self.assertEqual(bound['mailbox_account_id'],'mail_fake_alex')
        self.assertFalse(self.conn.execute(
            "SELECT sent_at FROM email_outbox WHERE id='EML-FOLLOWUP'").fetchone()[0])
        self.add('EML-FOREIGN',status='awaiting_approval')
        self.conn.execute("""UPDATE email_outbox
            SET in_reply_to='<fictional-parent@example.test>',ai_provider='codex',
                ai_metadata_json=? WHERE id='EML-FOREIGN'""",
            (json.dumps({'sender_binding':binding}),))
        self.conn.execute("""INSERT INTO channel_accounts(
            id,company_id,channel,address_normalized,verification_status,enabled)
            VALUES('mail_foreign','LANJING','email',
                   'foreign-synthetic@example.test','verified',0)""")
        self.conn.execute("""UPDATE email_outbox
            SET mailbox_account_id='mail_foreign' WHERE id='EML-PARENT'""")
        with self.assertRaisesRegex(MAIL.MailboxIdentityError,
                                    'outbound parent sender/recipient mismatch'):
            POLICY.freeze_new_draft(self.conn,'EML-FOREIGN')
        self.assertIsNone(self.conn.execute(
            "SELECT mailbox_account_id FROM email_outbox WHERE id='EML-FOREIGN'").fetchone()[0])

    def test_legacy_followup_provider_preserves_alex_same_thread(self):
        import lanjing_development_followup_service as FOLLOWUP
        import lanjing_historical_referral_intelligence as REFERRAL
        import email_ai_provider as AIP
        seen=[]
        def provider(ctx):
            seen.append(ctx)
            return {'suggested_subject':'Re: Synthetic antioxidant sourcing follow-up',
                    'suggested_body':('Following my previous message, I am checking '
                                      'whether sourcing polymer stabilizers is relevant '
                                      'for your team. We can share specifications '
                                      'if useful. Please let us know.'),
                    'confidence':0.95,'focus_products':[],'risk_flags':[]}
        customer={'id':'CUS-FAKE','name':'Fictional polymer buyer',
                  'country':'India','domain':'fictional.example'}
        contact={'id':'CON-F','email':'buyer@fictional.example','role_class':'采购'}
        previous={'sales_owner_user_id':None,'mailbox_account_id':None,
                  'subject':'Synthetic antioxidant sourcing','body_text':'Prior message',
                  'sent_at':'2099-11-01 12:00:00',
                  'smtp_message_id':'<old4192@example.test>',
                  'to_addr':'buyer@fictional.example'}
        task={'id':'TSK-F','action':'D7 followup','due_date':'2099-11-08'}
        details={}
        with (patch.object(AIP,'provider_status',return_value={'callable':True,'mode':'codex'}),
              patch.object(AIP,'generate_followup',side_effect=provider),
              patch.object(FOLLOWUP.FIRST,'_products',return_value=([],[])),
              patch.object(FOLLOWUP.LBC,'provider_context',return_value={}),
              patch.object(REFERRAL,'provider_history_pack',return_value={}),
              patch.object(REFERRAL,'provider_incremental_evidence',return_value=[]),
              patch.object(REFERRAL,'redundant_contact_request',return_value={'blocked':False}),
              patch("multi_sales_sent_parent_proof.verified_legacy_alex_source",
                    return_value=True),
              patch.object(FOLLOWUP.THREAD,'_normalize',
                           return_value={'subject':'Re: Synthetic sourcing',
                                         'body':provider({})['suggested_body'],
                                         'risk_flags':[]})):
            authored=FOLLOWUP._generate_ai_followup(
                self.conn,customer,contact,previous,task,{},rejection_info=details)
        self.assertIsNotNone(authored)
        self.assertTrue(details['verified_legacy_alex_thread'])
        self.assertFalse(seen[-1]['fresh_thread_after_legacy'])
        self.assertEqual(details['sender_binding']['user_id'],'usr_alex')
        self.assertEqual(details['sender_binding']['mailbox_account_id'],'mail_fake_alex')
        self.assertIn(self.sig['signature_text'],authored[1])
        self.assertIn('alex@lanjingchemical.com',seen[-1]['company_identity']['sender_email'])

    def test_unbound_4192_history_requires_proof_and_cannot_cross_owner(self):
        import lanjing_development_followup_service as FOLLOWUP
        customer={'id':'CUS-FAKE','name':'Fictional polymer buyer',
                  'country':'India','domain':'fictional.example'}
        contact={'id':'CON-F','email':'buyer@fictional.example','role_class':'采购'}
        previous={'sales_owner_user_id':None,'mailbox_account_id':None,
                  'subject':'Synthetic supplier message','body_text':'Prior message',
                  'sent_at':'2099-11-01 12:00:00',
                  'smtp_message_id':'<old4192@example.test>',
                  'to_addr':'buyer@fictional.example'}
        task={'id':'TSK-F','action':'D7 followup','due_date':'2099-11-08'}
        with (patch('email_ai_provider.provider_status',
                    return_value={'callable':True,'mode':'codex'}),
              patch('multi_sales_sent_parent_proof.verified_legacy_alex_source',
                    return_value=False) as proof,
              patch('ai_writing_correspondence_adapter.generate',
                    side_effect=AssertionError('unverified history reached Provider'))):
            rejection={}
            self.assertIsNone(FOLLOWUP._generate_ai_followup(
                self.conn,customer,contact,previous,task,{},
                rejection_info=rejection))
            self.assertEqual(rejection['reasons'],
                             ['legacy_alex_parent_smtp_unverified'])
            proof.assert_called_once()
        # Even a spoofed positive proof cannot give Iris's old mail to Alex.
        previous['sales_owner_user_id']='usr_iris'
        with (patch('email_ai_provider.provider_status',
                    return_value={'callable':True,'mode':'codex'}),
              patch('multi_sales_sent_parent_proof.verified_legacy_alex_source',
                    return_value=True) as proof,
              patch('ai_writing_correspondence_adapter.generate',
                    side_effect=AssertionError('foreign history reached Provider'))):
            rejection={}
            self.assertIsNone(FOLLOWUP._generate_ai_followup(
                self.conn,customer,contact,previous,task,{},
                rejection_info=rejection))
            self.assertEqual(rejection['reasons'],
                             ['previous_sender_not_verified_for_employee'])
            proof.assert_not_called()

    def test_old_4192_alex_send_continues_same_4193_reply_thread(self):
        import lanjing_development_followup_service as FOLLOWUP
        import lanjing_historical_referral_intelligence as REFERRAL
        import email_ai_provider as AIP
        self.conn.execute("""UPDATE customers SET country='India',tz='Asia/Kolkata'
            WHERE id='CUS-FAKE'""")
        self.conn.execute("""INSERT INTO contacts(id,customer_id,email,
            verify_result,email_mx,verified_at,is_do_not_send)
            VALUES('CON-FAKE','CUS-FAKE','fictional@example.test',
                   '通过',1,'2099-10-01 09:00:00',0)""")
        # Use the fixture's canonical Alex mailbox instead of fabricating
        # a second account with the SAME address.
        self.mail['id']='mail_alex_lanjing'
        self.conn.execute("""UPDATE channel_accounts
            SET verification_status='verified',enabled=1
            WHERE id='mail_alex_lanjing'""")
        self.add('EML-REAL-PRIOR',status='awaiting_approval')
        self.conn.execute("""UPDATE email_outbox SET
            status='sent',approval_status='approved',
            sales_owner_user_id='usr_alex',mailbox_account_id=NULL,
            contact_id='CON-FAKE',sent_at='2026-10-20 11:00:00',
            smtp_status='sent',delivery_status='smtp_accepted_all',
            archive_status='archived',email_mcp_msgid='4192-synthetic-accepted',
            smtp_message_id='<legacy-confirmed@lanjingchemical.com>',
            subject='Polymer additive sourcing enquiry for FICTIONAL BUYER',
            body_text='This fictional original correspondence discusses polymer additive supply for a synthetic laboratory buyer.'
            WHERE id='EML-REAL-PRIOR'""")
        self.conn.execute("""INSERT INTO tasks(id,customer_id,task_type,status,
            processing_state,action,due_date,kind,is_send,created_at)
            VALUES('TSK-REAL-FAKE','CUS-FAKE','lanjing_development_followup','open',
                   'awaiting_sent_followup_review','D7 followup',
                   '2026-11-08 12:00:00','waiting',0,'2026-10-22 12:00:00')""")
        self.conn.commit()
        sender=POLICY.ai_sender_context(self.conn,'CUS-FAKE')
        def fake_generation(*args,**kwargs):
            details=kwargs['rejection_info']
            details['sender_binding']={k:sender[k] for k in
                ('user_id','mailbox_account_id','signature_hash')}
            details['personal_sender']=sender
            details['verified_legacy_alex_thread']=True
            return ('Re: Polymer additive sourcing enquiry for FICTIONAL BUYER',
                    BRAND.ensure_email_signature(
                        'Dear Buyer, a synthetic follow-up from our company.',
                        self.sig['signature_text']))
        facts={'id':'CUS-FAKE','name':'Fictional polymer buyer',
               'country':'India','tz':'Asia/Kolkata'}
        with (patch.object(BRAND,'PUBLIC_BRAND','lanjing'),
              patch.object(FOLLOWUP.FIRST,'_scope'),
              patch.object(FOLLOWUP,'stage_validation_errors',return_value=[]),
              patch.object(FOLLOWUP,'_stopped',return_value=False),
              patch.object(FOLLOWUP.FIRST,'_active_draft',return_value=None),
              patch.object(FOLLOWUP.FIRST,'_facts',return_value=(facts,{})),
              patch.object(FOLLOWUP.FIRST,'_restriction_errors',return_value=[]),
              patch.object(FOLLOWUP.FIRST,'_contact_errors',return_value=[]),
              patch.object(REFERRAL,'preferred_replied_contact',
                           return_value={'changed':False,'reason':'none'}),
              patch.object(FOLLOWUP.CADENCE_OWNER,'decision',return_value={'owner':'lanjing'}),
              patch.object(FOLLOWUP.SV,'send_plan',
                           return_value={'email_bj':'2026-11-12 14:00:00'}),
              patch.object(FOLLOWUP,'_generate_ai_followup',side_effect=fake_generation),
              patch.object(FOLLOWUP.FIRST,'approval_errors',return_value=[]),
              patch.object(AIP,'provider_status',return_value={'mode':'codex'})):
            result=FOLLOWUP.prepare_due_approval(
                self.conn,limit=1,today='2026-11-09 18:00:00')
        self.assertEqual(result['prepared'].__len__(),1,result)
        out=dict(self.conn.execute(
            'SELECT * FROM email_outbox WHERE id=?',
            (result['prepared'][0]['outbox_id'],)).fetchone())
        self.assertEqual(out['subject'],
                         'Re: Polymer additive sourcing enquiry for FICTIONAL BUYER')
        md=json.loads(out['ai_metadata_json'])
        self.assertTrue(md['verified_legacy_alex_thread'])
        self.assertFalse(md['fresh_thread_after_legacy'])
        self.assertIsNone(md['subject_before_review'])
        self.assertEqual(out['mailbox_account_id'],'mail_alex_lanjing')
        self.assertEqual(out['sales_owner_user_id'],'usr_alex')
        self.assertEqual(out['in_reply_to'],
                         '<legacy-confirmed@lanjingchemical.com>')
        self.assertEqual(json.loads(out['references_json']),
                         ['<legacy-confirmed@lanjingchemical.com>'])
        import multi_sales_sent_parent_proof as PARENT
        self.assertIsNotNone(PARENT.exact_parent(self.conn,out))
        self.assertIn('Original Message',out['body_text'])
        self.assertIn('<blockquote',out['body_html'])
        self.assertIn(self.sig['signature_text'],out['body_text'])
        self.assertIn(self.sig['signature_html'],out['body_html'])
        self.assertEqual(out['content_hash'],EOS.compute_content_hash(out))
        self.assertEqual(out['approval_status'],'awaiting_approval')
        self.assertEqual(out['status'],'awaiting_approval')
        self.assertIsNone(out['sent_at'])
        self.assertIsNone(out['approved_at'])

    def test_broken_legacy_followup_without_original_thread_is_blocked(self):
        self.add('EML-OLD-TITLE',status='awaiting_approval')
        self.conn.execute("""UPDATE email_outbox SET
            sales_owner_user_id='usr_alex',mailbox_account_id='mail_fake_alex',
            subject='Polymer additive sourcing enquiry for FICTIONAL BUYER',
            ai_metadata_json=? WHERE id='EML-OLD-TITLE'""",
            (json.dumps({'workflow':'lanjing-four-touch-policy-v1',
                         'is_followup':True,'original_sent_id':'EML-OLD-4192',
                         'fresh_thread_after_legacy':True}),))
        old=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-OLD-TITLE'").fetchone())
        with patch.object(MAIL,'validate_outbox_account',return_value=None):
            errors=POLICY.approval_identity_errors(self.conn,old)
            self.assertTrue(any('缺少原邮件 Message-ID' in x for x in errors),errors)
            self.assertIsNone(old['approved_at'])
            self.assertIsNone(old['sent_at'])
            corrected={**old,'subject':'Polymer additive supply | Qingdao Lanjing Chemical'}
            self.assertTrue(POLICY.approval_identity_errors(self.conn,corrected))
            # An actual same-thread reply retains its verified historical
            # title. The native parent-matching guard remains separate.
            existing_thread={**old,'in_reply_to':'<real-parent@fixture.example>'}
            self.assertFalse(POLICY.approval_identity_errors(self.conn,existing_thread))

    def test_pristine_wrong_first_touch_followup_reconciles_only_with_real_parent(self):
        import lanjing_development_followup_service as F
        import email_ai_provider as AIP
        # Fictional two real sends, each SMTP accepted and archived.
        self.conn.execute("""INSERT INTO contacts(
            id,customer_id,email,verify_result,email_mx,verified_at)
            VALUES('CON-REC','CUS-FAKE','fictional@example.test',
                   '通过',1,'2026-10-01')""")
        self.mail['id']='mail_alex_lanjing'
        self.conn.execute("""UPDATE channel_accounts SET verification_status='verified',
            enabled=1 WHERE id='mail_alex_lanjing'""")
        for id,day,subj in [
                ('EML-FIRST','2026-10-23 10:00:00','Synthetic antioxidant offer'),
                ('EML-SECOND','2026-10-28 10:00:00',
                 'Re: Synthetic antioxidant offer')]:
            self.add(id,status='awaiting_approval')
            self.conn.execute("""UPDATE email_outbox SET
                contact_id='CON-REC',status='sent',approval_status='approved',
                sales_owner_user_id='usr_alex',mailbox_account_id=NULL,
                subject=?,smtp_message_id=?,email_mcp_msgid=?,
                smtp_status='sent',delivery_status='smtp_accepted_all',
                archive_status='archived',sent_at=?,created_at=?,
                body_text='Previous fictional seller email with verifiable explanatory paragraphs about synthetic antioxidants.'
                WHERE id=?""",
                (subj,'<'+id.lower()+'@lanjingchemical.com>',id+'-job',
                 day,day,id))
        self.conn.execute("""INSERT INTO tasks(
            id,customer_id,task_type,status,processing_state,note,due_date,
            created_at,updated_at)
            VALUES('TSK-CADENCE','CUS-FAKE','lanjing_development_followup',
                   'open','awaiting_followup_approval',
                   '[first_touch=EML-FIRST;step=3]','2026-11-09 12:00',
                   '2026-11-09','2026-11-09')""")
        self.add('EML-WRONG',status='awaiting_approval')
        binding={k:POLICY.ai_sender_context(self.conn,'CUS-FAKE')[k] for k in
                 ('user_id','mailbox_account_id','signature_hash')}
        metadata={'workflow':F.VERSION,'is_followup':True,
                  'original_sent_id':'EML-SECOND',
                  'historical_referral_recipient_switch':False,
                  'sender_binding':binding}
        self.conn.execute("""UPDATE email_outbox SET
            contact_id='CON-REC',task_id='TSK-CADENCE',
            mailbox_account_id='mail_alex_lanjing',
            sales_owner_user_id='usr_alex',ai_provider='codex',
            ai_metadata_json=?,subject='First-looking synthetic title',
            created_at='2026-11-09 14:00:00'
            WHERE id='EML-WRONG'""",(json.dumps(metadata),))
        row=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-WRONG'").fetchone())
        self.conn.execute("UPDATE email_outbox SET content_hash=? WHERE id='EML-WRONG'",
                          (EOS.compute_content_hash(row),))
        self.conn.commit()
        with (patch.object(F,'stage_validation_errors',return_value=[]),
              patch.object(F,'_stopped',return_value=False)):
            res=F.reconcile_pristine_new_thread_cadence_drafts(self.conn)
            again=F.reconcile_pristine_new_thread_cadence_drafts(self.conn)
        self.assertEqual([x['draft_id'] for x in res['revoked']],['EML-WRONG'])
        self.assertEqual(again['revoked'],[])
        out=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-WRONG'").fetchone())
        self.assertEqual(out['status'],'cancelled')
        self.assertEqual(out['approval_status'],'revoked')
        self.assertIsNone(out['approved_at'])
        self.assertIsNone(out['sent_at'])
        state=self.conn.execute(
            "SELECT processing_state FROM tasks WHERE id='TSK-CADENCE'").fetchone()[0]
        self.assertEqual(state,'awaiting_sent_followup_review')
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM email_outbox WHERE status='sent'").fetchone()[0],2)

    def test_same_recipient_provider_copy_cannot_reintroduce_seller(self):
        import lanjing_development_followup_service as F
        for value in (
            "I'm Alex Li from Qingdao Lanjing Chemical. We supply additives.",
            "Hello. Qingdao Lanjing Chemical is a China-based trading supplier.",
        ):
            self.assertEqual(F.same_contact_followup_copy_errors(value),[],value)
        self.assertEqual(
            F.same_contact_followup_copy_errors(
                "Following up on my previous email: I can share a short TDS "
                "for the polymer stabilizers mentioned, if useful."),[])
        # Absence of a fixed English phrase is soft style advice, not a reason
        # to throw away a correctly threaded, otherwise safe sales email.
        natural="Would it be useful if I shared the AO-1010 specifications?"
        self.assertEqual(F.same_contact_followup_copy_errors(natural),[])
        self.assertIn("consider_natural_previous_message_reference",
                      F.same_contact_followup_copy_advisories(natural))

    def test_native_followup_accepts_only_verified_same_alex_4192_history(self):
        import email_followup_service as EFS
        # Synthetic accepted 4192 SMTP evidence: the sender ID was blank,
        # but the actual Alex external address did not change in 4193.
        self.mail['id']='mail_alex_lanjing'
        self.conn.execute("""UPDATE channel_accounts SET verification_status='verified',
            enabled=1 WHERE id='mail_alex_lanjing'""")
        self.conn.execute("""INSERT INTO contacts(id,customer_id,email)
            VALUES('CON-LEGACY','CUS-FAKE','fictional@example.test')""")
        self.conn.execute("""INSERT INTO tasks(id,customer_id,task_type,status,
            action,due_date,created_at) VALUES(
            'TSK-LEGACY-FOLLOWUP','CUS-FAKE','no_reply_followup',
            'open','No reply followup','2099-11-09','2099-11-01')""")
        self.add('EML-LEGACY-SOURCE',status='awaiting_approval')
        self.conn.execute("""UPDATE email_outbox SET status='sent',
            approval_status='approved',contact_id='CON-LEGACY',
            sales_owner_user_id=NULL,mailbox_account_id=NULL,
            sent_at='2099-11-01 09:00:00',
            smtp_status='sent',delivery_status='smtp_accepted_all',
            archive_status='archived',email_mcp_msgid='synthetic-4192-job',
            smtp_message_id='<confirmed-legacy@lanjingchemical.com>'
            WHERE id='EML-LEGACY-SOURCE'""")
        self.conn.commit()
        sender={'user_id':'usr_alex','mailbox_account_id':'mail_alex_lanjing'}
        class ReachedAfterIdentityValidation(Exception):
            pass
        with (patch.object(POLICY,'multi_mode_enabled',return_value=False),
              patch.object(POLICY,'native_employee_drafts_enabled',return_value=True),
              patch.object(POLICY,'ai_sender_context',return_value=sender),
              patch.object(EFS,'_block_reason',
                           side_effect=ReachedAfterIdentityValidation)):
            with self.assertRaises(ReachedAfterIdentityValidation):
                EFS.generate_for_task(self.conn,'TSK-LEGACY-FOLLOWUP',
                                      create_draft=False)
            for field,value in (
                ('archive_status','not_archived'),
                ('smtp_message_id','<other-domain@not-lanjing.test>'),
                ('delivery_status','delivery_unknown'),
                ('mailbox_account_id','mail_fake_alex'),
                ('status','delivery_unconfirmed'),
                ('contact_id',None),
            ):
                with self.subTest(field=field):
                    self.conn.execute('UPDATE email_outbox SET '+field+'=? WHERE id=?',
                                      (value,'EML-LEGACY-SOURCE'))
                    self.conn.commit()
                    with self.assertRaises(EFS.EmailFollowupError) as blocked:
                        EFS.generate_for_task(self.conn,'TSK-LEGACY-FOLLOWUP',
                                              create_draft=False)
                    self.assertEqual(str(blocked.exception),
                                     'personal_draft_foreign_thread_requires_handoff')
                    original=dict(archive_status='archived',
                                  smtp_message_id='<confirmed-legacy@lanjingchemical.com>',
                                  delivery_status='smtp_accepted_all',
                                  mailbox_account_id=None,
                                  status='sent',
                                  contact_id='CON-LEGACY')[field]
                    self.conn.execute('UPDATE email_outbox SET '+field+'=? WHERE id=?',
                                      (original,'EML-LEGACY-SOURCE'))
                    self.conn.commit()

    def test_identity_gate_not_misreported_as_provider_failure(self):
        import task_work_service as TWS
        import email_followup_service as EFS
        for code in ('personal_draft_foreign_thread_requires_handoff',
                     'personal_draft_task_owner_mismatch',
                     'personal_draft_preflight_blocked:synthetic',
                     'employee_followup_task_scope_mismatch'):
            with self.subTest(code=code), patch.object(
                    EFS,'generate_for_task',
                    side_effect=EFS.EmailFollowupError(code)):
                result=TWS._generate_followup_draft(self.conn,'TSK-SYNTHETIC')
                self.assertEqual(result['failure_kind'],'identity_thread_policy')
                self.assertTrue(result['requires_human'])
                self.assertFalse(result['provider_failure_persisted'])
                self.assertIsNone(result['outbox_id'])
        with patch.object(EFS,'generate_for_task',
                          side_effect=EFS.EmailFollowupError(
                              'temporary provider timeout')):
            result=TWS._generate_followup_draft(self.conn,'TSK-SYNTHETIC')
            self.assertEqual(result['failure_kind'],'provider_error')
            self.assertFalse(result['requires_human'])

    def test_wrong_generated_followup_subject_repairs_without_user_or_smtp(self):
        import email_followup_service as F
        import email_reply_builder as B
        import multi_sales_sent_parent_proof as PROOF
        # Full synthetic 4192 Alex SMTP receipt, actual unchanged 4193 sender.
        self.conn.execute("""UPDATE channel_accounts SET verification_status='verified',
            enabled=1 WHERE id='mail_alex_lanjing'""")
        self.conn.execute("""INSERT INTO contacts(id,customer_id,email)
            VALUES('CON-THREAD','CUS-FAKE','fictional@example.test')""")
        self.conn.execute("""INSERT INTO tasks(id,customer_id,task_type,status,
            action,kind,created_at)
            VALUES('TSK-THREAD','CUS-FAKE','no_reply_followup','open',
                   'D7 followup','follow_up','2099-11-08')""")
        self.add('EML-PARENT-THREAD',status='awaiting_approval')
        self.conn.execute("""UPDATE email_outbox SET
            status='sent',approval_status='approved',
            contact_id='CON-THREAD',sales_owner_user_id='usr_alex',
            mailbox_account_id=NULL,
            subject='Antioxidant supply for synthetic processing',
            sent_at='2099-11-01 11:00',smtp_status='sent',
            delivery_status='smtp_accepted_all',archive_status='archived',
            email_mcp_msgid='synthetic-4192-accepted',
            smtp_message_id='<synthetic-repair-parent@lanjingchemical.com>',
            body_text='This fictional original correspondence discusses a synthetic antioxidant additive offer for quality testing.'
            WHERE id='EML-PARENT-THREAD'""")
        prior=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-PARENT-THREAD'").fetchone())
        parent={'message_id':prior['smtp_message_id'],
                'references_json':'[]',
                'from_name':'Alex Li','from_addr':'alex@lanjingchemical.com',
                'to_json':json.dumps(['fictional@example.test']),
                'received_at_bj':prior['sent_at'],
                'subject':prior['subject'],'body_text':prior['body_text']}
        self.add('EML-BAD-THREAD',status='awaiting_approval')
        authored='Following up on my previous email about a synthetic antioxidant offer.'
        text=B.build_reply_body(authored,parent,signature_text=self.sig['signature_text'])
        html=B.build_reply_html(authored,parent,
                                signature_text=self.sig['signature_text'],
                                signature_html=self.sig['signature_html'])
        self.conn.execute("""UPDATE email_outbox SET
            status='awaiting_approval',approval_status='awaiting_approval',
            contact_id='CON-THREAD',task_id='TSK-THREAD',
            sales_owner_user_id='usr_alex',
            mailbox_account_id='mail_alex_lanjing',
            subject='Follow-up from Qingdao Lanjing Chemical',
            in_reply_to='<synthetic-repair-parent@lanjingchemical.com>',
            references_json=?,
            body_text=?,body_html=?,
            approved_at=NULL,approved_content_hash=NULL,
            created_at='2099-11-09 09:00',updated_at='2099-11-09 09:00'
            WHERE id='EML-BAD-THREAD'""",
            (json.dumps([prior['smtp_message_id']]),text,html))
        self.conn.execute("""INSERT INTO email_followup_generation(
            id,task_id,customer_id,contact_id,status,outbox_id,
            suggested_subject,provider,prompt_version,input_hash,
            created_at,updated_at)
            VALUES('FUP-SYN-THREAD','TSK-THREAD','CUS-FAKE','CON-THREAD',
                   'generated','EML-BAD-THREAD',
                   'Follow-up from Qingdao Lanjing Chemical',
                   'codex','synthetic-followup-v1','synthetic-input-hash',
                   '2099-11-09','2099-11-09')""")
        raw=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-BAD-THREAD'").fetchone())
        self.conn.execute("UPDATE email_outbox SET content_hash=? WHERE id=?",
                          (EOS.compute_content_hash(raw),'EML-BAD-THREAD'))
        self.conn.commit()
        self.assertFalse(PROOF.exact_parent(self.conn,raw))
        # Unapproved/untouched draft can be safely corrected in the normal
        # autonomous lifecycle. We do not approve or enqueue anything.
        result=F.reconcile_untouched_followup_subjects(self.conn)
        self.assertEqual(result['items'],['EML-BAD-THREAD'])
        fixed=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-BAD-THREAD'").fetchone())
        self.assertEqual(fixed['subject'],
                         'Re: Antioxidant supply for synthetic processing')
        self.assertTrue(PROOF.exact_parent(self.conn,fixed))
        self.assertEqual(fixed['content_hash'],EOS.compute_content_hash(fixed))
        self.assertEqual(fixed['body_text'],text)
        self.assertEqual(fixed['body_html'],html)
        self.assertEqual(fixed['status'],'awaiting_approval')
        self.assertIsNone(fixed['approved_at'])
        self.assertIsNone(fixed['sent_at'])
        self.assertIsNone(fixed['scheduled_at'])
        self.assertEqual(F.reconcile_untouched_followup_subjects(self.conn)['repaired'],0)
        self.assertEqual(F._verified_outbound_reply_subject(
            {'subject':'Re: Antioxidant supply for synthetic processing'}),
            'Re: Antioxidant supply for synthetic processing')
        self.assertEqual(self.conn.execute(
            "SELECT suggested_subject FROM email_followup_generation "
            "WHERE id='FUP-SYN-THREAD'").fetchone()[0],fixed['subject'])

    def test_orphan_generated_followup_still_restores_verified_rfc_subject(self):
        # The original generator wrote the draft, but a concurrent Provider
        # attempt failed before linking email_followup_generation. An
        # unapproved AI-authored draft remains a valid restoration candidate,
        # not a reason to make another model call or send anything.
        self.test_wrong_generated_followup_subject_repairs_without_user_or_smtp()
        import email_followup_service as F
        import multi_sales_sent_parent_proof as PROOF
        self.conn.execute("DELETE FROM email_followup_generation WHERE id='FUP-SYN-THREAD'")
        self.conn.execute("""UPDATE email_outbox
            SET subject='Follow-up from Qingdao Lanjing Chemical',
                ai_provider='codex',ai_prompt_version=?,
                ai_context_hash='synthetic-hash',
                updated_at=created_at
            WHERE id='EML-BAD-THREAD'""",(F.AIP.FOLLOWUP_PROMPT_VERSION,))
        mail=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-BAD-THREAD'").fetchone())
        self.conn.execute("UPDATE email_outbox SET content_hash=? WHERE id=?",
                          (EOS.compute_content_hash(mail),'EML-BAD-THREAD'))
        self.conn.commit()
        result=F.reconcile_untouched_followup_subjects(self.conn)
        self.assertEqual(result['items'],['EML-BAD-THREAD'])
        fixed=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-BAD-THREAD'").fetchone())
        self.assertTrue(PROOF.exact_parent(self.conn,fixed))
        self.assertEqual(fixed['subject'],
                         'Re: Antioxidant supply for synthetic processing')
        self.assertIsNone(fixed['approved_at'])
        self.assertIsNone(fixed['sent_at'])

    def test_real_generator_company_signature_is_replaced_before_approval(self):
        # AI intake's canonical renderer first uses the standard global
        # signature. On freezing, the sender and HTML must become the exact
        # personally commissioned mailbox/signature, not merely a new ID.
        self.add('EML-GENERATED',status='awaiting_approval')
        original=BRAND.ensure_email_signature('Hello synthetic buyer')
        rendered=BRAND.ensure_email_html_signature(original)
        self.conn.execute("""UPDATE email_outbox SET
            body_text=?,body_html=? WHERE id='EML-GENERATED'""",
            (original,rendered))
        self.conn.commit()
        result=POLICY.freeze_new_draft(self.conn,'EML-GENERATED')
        self.assertEqual(result['mailbox_account_id'],self.mail['id'])
        mail=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-GENERATED'").fetchone())
        self.assertIn(self.sig['signature_text'],mail['body_text'])
        self.assertIn(self.sig['signature_html'],mail['body_html'])
        self.assertEqual(mail['content_hash'],EOS.compute_content_hash(mail))
        self.assertEqual(mail['approval_status'],'awaiting_approval')
        self.assertIsNone(mail['email_mcp_msgid'])
        self.assertIsNone(mail['approved_content_hash'])


class CutoverReadinessQuarantineTests(unittest.TestCase):
    def test_new_unbound_approval_is_quarantined_but_old_or_queued_never_ignored(self):
        with tempfile.TemporaryDirectory(prefix='lanjing_cutover_readiness_fake_') as temp:
            root=Path(temp)
            project=root/'customer-crm'
            old=root/'luoke-email-mcp'
            runtime=project/'runtime'
            old.mkdir();runtime.mkdir(parents=True)
            crm_dir=project/'server'/'data'
            crm_dir.mkdir(parents=True)
            for file in (old/'lanjing_outbox.db',
                         runtime/'iris_email_outbox.db'):
                with sqlite3.connect(file) as c:
                    c.execute('CREATE TABLE outbox(status TEXT)')
            crm=crm_dir/'lanjing_crm.db'
            with sqlite3.connect(crm) as c:
                c.execute('''CREATE TABLE email_outbox(
                    id TEXT PRIMARY KEY,mailbox_account_id TEXT,
                    status TEXT,approval_status TEXT,created_at TEXT,
                    approved_at TEXT,scheduled_at TEXT,sent_at TEXT,
                    email_mcp_msgid TEXT,smtp_message_id TEXT,
                    transport_job_account_id TEXT)''')
                c.execute("""INSERT INTO email_outbox
                    (id,status,approval_status,created_at,approved_at)
                    VALUES('EML-FAKE','approved','approved',
                           '2026-11-08 13:00','2026-11-08 13:10')""")
            def drained(cutoff=None):
                return STOP._legacy_drained(runtime,allow_active_leases=True,
                    post_cutover_approved_since=cutoff)
            cutoff='2026-11-07 21:56:00'
            self.assertFalse(drained())
            self.assertTrue(drained(cutoff))
            marker=runtime/'step5_transition_hold.active'
            self.assertFalse(STOP.post_cutover_drained(runtime))
            marker.write_bytes(b'lanjing-step5-legacy-scanners-held-v1\n')
            stamp=datetime(2026,11,7,21,56,tzinfo=ZoneInfo('Asia/Shanghai')).timestamp()
            os.utime(marker,(stamp,stamp))
            self.assertTrue(STOP.post_cutover_drained(runtime))
            with sqlite3.connect(crm) as c:
                c.execute("UPDATE email_outbox SET scheduled_at='2026-11-08' WHERE id='EML-FAKE'")
            self.assertFalse(drained(cutoff))
            self.assertFalse(STOP.post_cutover_drained(runtime))
            with sqlite3.connect(crm) as c:
                c.execute("UPDATE email_outbox SET scheduled_at=NULL, email_mcp_msgid='<synthetic@test>' WHERE id='EML-FAKE'")
            self.assertFalse(drained(cutoff))
            with sqlite3.connect(crm) as c:
                c.execute("UPDATE email_outbox SET email_mcp_msgid=NULL,created_at='2026-11-07 12:00' WHERE id='EML-FAKE'")
            self.assertFalse(drained(cutoff))
            with sqlite3.connect(crm) as c:
                c.execute("UPDATE email_outbox SET created_at='2026-11-08 13:00' WHERE id='EML-FAKE'")
            with sqlite3.connect(old/'lanjing_outbox.db') as c:
                c.execute("INSERT INTO outbox VALUES('pending')")
            self.assertFalse(drained(cutoff))
            with sqlite3.connect(old/'lanjing_outbox.db') as c:
                c.execute('DELETE FROM outbox')
            self.assertTrue(drained(cutoff))


class UnifiedCRMRouteRegistrationTests(unittest.TestCase):
    def test_canonical_alex_crm_and_employee_have_owner_rebind_post(self):
        path='/api/email-outbox/{email_id}/rebind-retired-mailbox'
        matches=[r for r in ORIGINAL_ROUTER.router.routes
                 if getattr(r,'path',None)==path]
        self.assertEqual(len(matches),1)
        self.assertEqual(matches[0].methods,{'POST'})
        root=Path(__file__).resolve().parents[0]
        native=(root/'multi_sales_live_readonly_app.py').read_text()
        self.assertIn('@app.post("'+path+'")',native)


if __name__=='__main__':
    unittest.main()
