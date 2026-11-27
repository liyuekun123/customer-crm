"""Fake-only regression: schedule payload/signature and outgoing parent proof.

Never touches official CRM/SMTP; all IDs, addresses and mail text are invented.
"""
from __future__ import annotations

import json
import sqlite3
import unittest
from unittest.mock import patch

from fastapi import HTTPException

import email_outbox_service as OUTBOX
import email_reply_builder as REPLY
import multi_sales_personal_writer_m651 as WRITER
import multi_sales_legacy_approval_restore as RESTORE
import multi_sales_sent_parent_proof as PARENT
import multi_sales_iris_dispatch_proof as PROOF
import multi_sales_original_draft_m632 as DRAFT
from test_step6_legacy_approval_restore import (
    OriginalApprovalRecoveryFictionTests, SIGNATURE, SIG_HTML)

MID='<173000000000.000001@example.lanjingchemical.com>'
# A legacy sender's Message-ID is minted by lanjingchemical.com, not a
# synthetic external domain.
MID='<173000000000.000001@lanjingchemical.com>'
PARENT_BODY=(
    'Hello fictional buyer,\n\n'
    'We provide polymer stabilizers for laboratory comparisons and sample trials.\n\n'
    'Please tell us if your purchasing team works with AO-168.\n\n'
    'Best regards,\n\n'+SIGNATURE)
PARENT_HTML=(
    '<p>Hello fictional buyer,</p>'
    '<p>We provide polymer stabilizers for laboratory comparisons and sample trials.</p>'
    '<p>Please tell us if your purchasing team works with AO-168.</p>'
    '<p>Best regards,</p>'+SIG_HTML)


class ScheduledPersonalAndOutboundParentTests(unittest.TestCase):
    def setUp(self):
        fixture=OriginalApprovalRecoveryFictionTests(
            'test_stale_browser_digest_does_not_migrate_signature_or_approve')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture=fixture
        self.conn=fixture.con

    def approved(self):
        with patch.object(WRITER.REVIEW,'inspect',return_value={
            'business_checks_passed':True,'blocking_reasons':[]}):
            result=self.fixture.approve()
        self.assertEqual(result['email_sent'],False)
        return self.fixture.row()

    def test_prepared_scheduled_mail_binds_live_signature_db_no_500(self):
        row=self.approved()
        with self.assertRaisesRegex(ValueError,'数据库连接'):
            OUTBOX.mcp_payload(row,include_schedule_time=True)
        frozen=OUTBOX.mcp_payload(row,include_schedule_time=True,conn=self.conn)
        self.assertEqual(frozen['external_id'],'EML-FAKE')
        self.assertEqual(frozen['request_hash'],row['approved_content_hash'])
        self.assertEqual(frozen['send_at_beijing'],row['send_at_beijing'])
        with patch.object(WRITER.HOURS,'plan_errors',return_value=[]):
            prepared=WRITER.prepare_handoff(self.fixture.path,'usr_alex',
                             'EML-FAKE',row['approved_content_hash'])
        self.assertTrue(prepared['ok'])
        self.assertEqual(prepared['state'],'prepared')
        self.assertFalse(prepared['remote_queued'])
        self.assertFalse(prepared['email_sent'])
        persisted=self.conn.execute("""SELECT state,remote_msgid FROM
            personal_email_handoff_intents WHERE email_id='EML-FAKE'""").fetchone()
        self.assertEqual(persisted['state'],'prepared')
        self.assertIsNone(persisted['remote_msgid'])
        self.assertEqual(self.fixture.row()['status'],'approved')

    def test_missing_signature_is_business_conflict_not_http_500(self):
        row=self.approved()
        self.conn.execute("""UPDATE email_account_signatures SET
            signature_text='CHANGED' WHERE account_id='mail_alex_lanjing'""")
        self.conn.commit()
        with patch.object(WRITER.HOURS,'plan_errors',return_value=[]):
            with self.assertRaises(HTTPException) as exc:
                WRITER.prepare_handoff(self.fixture.path,'usr_alex',
                                       'EML-FAKE',row['approved_content_hash'])
        self.assertEqual(exc.exception.status_code,409)
        self.assertFalse(self.conn.execute("""SELECT 1 FROM
            personal_email_handoff_intents WHERE email_id='EML-FAKE'""").fetchone())

    def prepare_fake_sent_parent(self):
        self.conn.execute("""INSERT INTO contacts
            (id,customer_id,name,email) VALUES
            ('CON-FAKE','CUS-FAKE','Synthetic Buyer','buyer@example.test')""")
        self.conn.execute("""INSERT INTO email_outbox(
            id,customer_id,contact_id,to_addr,subject,body_text,body_html,
            references_json,attachments_json,status,approval_status,
            smtp_status,archive_status,delivery_status,smtp_message_id,
            sent_at,email_mcp_msgid,created_at)
            VALUES('EML-OLD-FAKE','CUS-FAKE','CON-FAKE',
             'buyer@example.test','Synthetic AO-168 proposal',?,?,
             '[]','[]','sent','approved','sent','archived',
             'smtp_accepted_all',?,'2035-11-01 09:00:00',
             'fake-old-job-id','2035-10-31 09:00:00')""",
            (PARENT_BODY,PARENT_HTML,MID))
        before=self.fixture.row()
        text=(
            'Hello fictional buyer,\n\n'
            'Would you consider an additional supply option?\n\n'
            'Best regards,\n\n'+SIGNATURE+
            '\n\n------------------ Original Message ------------------\n'
            'To: buyer@example.test\n'
            'Subject: Synthetic AO-168 proposal\n\n'+PARENT_BODY)
        html=(
            '<p>Hello fictional buyer,</p>'
            '<p>Would you consider an additional supply option?</p>'
            '<p>Best regards,</p>'+SIG_HTML+
            '<div class="gmail_quote">'
            '<blockquote>'+PARENT_HTML+'</blockquote></div>')
        self.conn.execute("""UPDATE email_outbox SET
            contact_id='CON-FAKE',
            subject='Re: Synthetic AO-168 proposal',
            body_text=?,body_html=?,
            in_reply_to=?,references_json=?,
            created_at='2035-11-03 09:00:00'
            WHERE id='EML-FAKE'""",
            (text,html,MID,json.dumps([MID])))
        migrated=self.fixture.row()
        # Genuine old 4192 preview approved the exact sender-less bytes.
        generic={**migrated,'mailbox_account_id':None,
                 'sales_owner_user_id':None,
                 'sender_identity_hash':None,'signature_snapshot_hash':None}
        meta=json.loads(migrated['ai_metadata_json'])
        meta['step6_migrated_legacy']['approved_content_hash']=(
            OUTBOX.compute_content_hash(generic))
        self.conn.execute("""UPDATE email_outbox SET
            content_hash=?,ai_metadata_json=?
            WHERE id='EML-FAKE'""",
            (OUTBOX.compute_content_hash(migrated),
             json.dumps(meta)))
        self.conn.commit()
        self.fixture.digest=self.fixture.row()['content_hash']
        return self.fixture.row()

    def test_verified_outbound_followup_can_approve_then_prepare_no_send(self):
        draft=self.prepare_fake_sent_parent()
        self.assertEqual(PARENT.exact_parent(self.conn,draft)['id'],'EML-OLD-FAKE')
        self.assertTrue(RESTORE.eligible(self.conn,'usr_alex',draft))
        approved=self.approved()
        request=OUTBOX.mcp_payload(approved,include_schedule_time=True,
                                    conn=self.conn)
        request['expected_sender']='alex@lanjingchemical.com'
        proof=PROOF.verify(self.conn,request,mode='schedule',
                           worker_sender='alex@lanjingchemical.com',
                           worker_endpoint='http://127.0.0.1:4193')
        self.assertEqual(proof['mailbox_account_id'],'mail_alex_lanjing')
        with patch.object(WRITER.HOURS,'plan_errors',return_value=[]):
            result=WRITER.prepare_handoff(
                self.fixture.path,'usr_alex','EML-FAKE',
                approved['approved_content_hash'])
        self.assertEqual(result['state'],'prepared')
        self.assertFalse(result['email_sent'])
        self.assertEqual(self.fixture.row()['status'],'approved')

    def test_outbound_followup_full_form_can_change_only_time_without_inbound(self):
        self.prepare_fake_sent_parent()
        old=self.approved()
        self.assertIsNone(old['reply_to_inbound_id'])
        self.assertEqual(PARENT.exact_parent(self.conn,old)['id'],'EML-OLD-FAKE')
        new_time='2035-11-09 19:00'
        result=DRAFT.edit(self.fixture.path,'usr_alex','EML-FAKE',
            DRAFT.DraftPatchIn(
                expected_content_hash=old['content_hash'],
                contact_id=old['contact_id'],task_id=old['task_id'],
                to_addr=old['to_addr'],subject=old['subject'],
                body_text=REPLY.editable_reply_text(old['body_text']),
                attachments=[],send_at_beijing=new_time))
        self.assertTrue(result['ok'])
        changed=self.fixture.row()
        self.assertEqual(changed['send_at_beijing'],new_time)
        for name in ('body_text','body_html','in_reply_to','references_json',
                     'smtp_message_id','sent_at','email_mcp_msgid'):
            self.assertEqual(changed[name],old[name],name)
        self.assertEqual(PARENT.exact_parent(self.conn,changed)['id'],'EML-OLD-FAKE')
        self.assertEqual(changed['content_hash'],OUTBOX.compute_content_hash(changed))
        self.assertEqual(changed['status'],'awaiting_approval')
        self.assertIsNone(changed['approved_content_hash'])
        self.assertFalse(result['email_sent'])

    def test_outbound_followup_body_edit_keeps_verified_sent_parent(self):
        self.prepare_fake_sent_parent()
        old=self.approved()
        changed=DRAFT.edit(self.fixture.path,'usr_alex','EML-FAKE',
            DRAFT.DraftPatchIn(expected_content_hash=old['content_hash'],
                body_text='Hello fictional buyer,\n\nWe can provide a revised test sheet.'))
        self.assertTrue(changed['ok'])
        latest=self.fixture.row()
        self.assertIn('revised test sheet',latest['body_text'])
        self.assertEqual(PARENT.exact_parent(self.conn,latest)['id'],'EML-OLD-FAKE')
        self.assertEqual(latest['in_reply_to'],MID)
        self.assertEqual(latest['references_json'],old['references_json'])
        self.assertEqual(latest['content_hash'],OUTBOX.compute_content_hash(latest))
        self.assertIsNone(latest['approved_content_hash'])

    def test_wrong_recipient_or_unarchived_parent_denies_thread(self):
        draft=self.prepare_fake_sent_parent()
        for sql,params in (
            ("""UPDATE email_outbox SET to_addr='different@example.test'
                WHERE id='EML-OLD-FAKE'""",()),
            ("""UPDATE email_outbox SET archive_status='unconfirmed'
                WHERE id='EML-OLD-FAKE'""",()),
            ("""UPDATE email_outbox SET smtp_status=NULL
                WHERE id='EML-OLD-FAKE'""",()),
        ):
            old=dict(self.conn.execute("""SELECT * FROM email_outbox
                   WHERE id='EML-OLD-FAKE'""").fetchone())
            self.conn.execute(sql,params)
            self.conn.commit()
            self.assertIsNone(PARENT.exact_parent(self.conn,draft))
            self.assertFalse(RESTORE.eligible(self.conn,'usr_alex',draft))
            keys=('to_addr','archive_status','smtp_status')
            self.conn.execute("""UPDATE email_outbox SET
                 to_addr=?,archive_status=?,smtp_status=?
                 WHERE id='EML-OLD-FAKE'""",tuple(old[k] for k in keys))
            self.conn.commit()
        self.assertIsNotNone(PARENT.exact_parent(self.conn,draft))

    def test_unrelated_reference_or_fake_quoted_body_denies_parent(self):
        self.prepare_fake_sent_parent()
        self.conn.execute("""UPDATE email_outbox
            SET references_json='["<fake@lanjingchemical.com>"]'
            WHERE id='EML-FAKE'""")
        self.conn.commit()
        self.assertIsNone(PARENT.exact_parent(self.conn,self.fixture.row()))


if __name__=='__main__':
    unittest.main()
