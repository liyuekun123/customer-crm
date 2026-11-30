"""Two production defects, tested ONLY with fictional SQLite and zero SMTP."""
from __future__ import annotations

import json
import sqlite3
import unittest
from unittest.mock import patch

from fastapi import HTTPException

import email_outbox_service as EOS
import lanjing_initial_outreach_service as FIRST
import multi_sales_iris_dispatch_proof as PROOF
import multi_sales_legacy_approval_restore as RESTORE
import multi_sales_personal_writer_m651 as WRITER
import multi_sales_sent_parent_proof as PARENT
import multi_sales_original_draft_m632 as DRAFT
import multi_sales_original_views_m631 as VIEWS
from server.test_step6_legacy_approval_restore import (
    OriginalApprovalRecoveryFictionTests,SIGNATURE,SIG_HTML)


class Migrated4193ScheduleAndReplyTests(unittest.TestCase):
    def setUp(self):
        f=OriginalApprovalRecoveryFictionTests(
            "test_byte_exact_content_one_click_approval_never_queues")
        f.setUp()
        self.f=f
        self.addCleanup(f.doCleanups)
        self.conn=f.con
        self.addCleanup(lambda:None)

    def approved(self):
        with patch.object(WRITER.REVIEW,'inspect',return_value={
              'business_checks_passed':True,'blocking_reasons':[]}):
            self.f.approve()
        return self.f.row()

    def test_personal_smtp_payload_requires_real_signature_connection(self):
        row=self.approved()
        with patch.object(EOS.LBC,'PUBLIC_BRAND','lanjing'):
            with self.assertRaisesRegex(ValueError,'数据库连接'):
                EOS.mcp_payload(row,include_schedule_time=True)
            payload=EOS.mcp_payload(row,include_schedule_time=True,
                                    conn=self.conn)
        self.assertEqual(payload['external_id'],row['id'])
        self.assertEqual(payload['request_hash'],row['approved_content_hash'])
        self.assertEqual(payload['body'],row['body_text'])
        self.assertEqual(payload['html'],row['body_html'])
        self.assertEqual(payload['send_at_beijing'],row['send_at_beijing'])

    def test_prepare_scheduled_handoff_with_frozen_personal_signature(self):
        row=self.approved()
        with patch.object(EOS.LBC,'PUBLIC_BRAND','lanjing'), \
             patch.object(WRITER.HOURS,'plan_errors',return_value=[]):
            result=WRITER.prepare_handoff(self.f.path,'usr_alex','EML-FAKE',
                                          row['approved_content_hash'])
            repeat=WRITER.prepare_handoff(self.f.path,'usr_alex','EML-FAKE',
                                          row['approved_content_hash'])
        self.assertEqual(result['state'],'prepared')
        self.assertTrue(result['created'])
        self.assertFalse(repeat['created'])
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM personal_email_handoff_intents "
            "WHERE email_id='EML-FAKE' AND state='prepared'"
        ).fetchone()[0],1)
        self.assertEqual(self.f.row()['status'],'approved')
        self.assertIsNone(self.f.row()['email_mcp_msgid'])

    def test_signature_drift_is_http_409_not_500_and_never_enqueues(self):
        row=self.approved()
        self.conn.execute("""UPDATE email_account_signatures
             SET signature_text='Different fictional employee signature',
             version=2 WHERE account_id='mail_alex_lanjing'""")
        self.conn.commit()
        with patch.object(EOS.LBC,'PUBLIC_BRAND','lanjing'), \
             patch.object(WRITER.HOURS,'plan_errors',return_value=[]):
            with self.assertRaises(HTTPException) as raised:
                WRITER.prepare_handoff(self.f.path,'usr_alex','EML-FAKE',
                                       row['approved_content_hash'])
        self.assertEqual(raised.exception.status_code,409)
        self.assertEqual(self.conn.execute(
            'SELECT count(*) FROM personal_email_handoff_intents'
        ).fetchone()[0],0)

    def create_true_outbound_followup(self):
        mid='<synthetic-parent-sent@lanjingchemical.com>'
        parent_text=('Fictional original procurement introduction with '
                     'synthetic additives and a unique paragraph of context.\n'
                     'We can supply the described synthetic chemical goods.')
        self.conn.execute("""INSERT INTO contacts(id,customer_id,name,email)
                VALUES('CON-FAKE','CUS-FAKE','Fictional Buyer','buyer@example.test')""")
        self.conn.execute("""INSERT INTO email_outbox (
              id,customer_id,contact_id,to_addr,subject,body_text,body_html,
              status,approval_status,created_at,updated_at,
              smtp_message_id,email_mcp_msgid,smtp_status,delivery_status,
              archive_status,sent_at,references_json)
           VALUES (
              'EML-FAKE-PARENT','CUS-FAKE','CON-FAKE','buyer@example.test',
              'Synthetic AO-168 proposal',?,?,'sent','approved',
              '2020-11-02 09:00:00','2020-11-02 09:30:00',
              ?,'fictional-durable-old-4192-job','sent','smtp_accepted_all',
              'archived','2020-11-02 09:25:00','[]')""",
              (parent_text,'<p>Fictional original introduction</p>',mid))
        raw=self.f.row()
        meta=json.loads(raw['ai_metadata_json'])
        reply_text=(self.f.text+'\n\n'
            '------------------ Original Message ------------------\n'
            'To: buyer@example.test\n'
            'Subject: Synthetic AO-168 proposal\n'
            +parent_text)
        reply_html=(self.f.html+
            '<div class="gmail_quote">A previous message'
            '<blockquote><p>'+parent_text+'</p>'+SIG_HTML+
            '</blockquote></div>')
        self.conn.execute("""UPDATE email_outbox SET
           contact_id='CON-FAKE',
           subject='Re: Synthetic AO-168 proposal',
           body_text=?,body_html=?,in_reply_to=?,references_json=?
           WHERE id='EML-FAKE'""",
           (reply_text,reply_html,mid,json.dumps([mid])))
        raw=self.f.row()
        generic={**raw,'mailbox_account_id':None,
                 'sales_owner_user_id':None,
                 'sender_identity_hash':None,
                 'signature_snapshot_hash':None}
        meta['step6_migrated_legacy']['approved_content_hash']=(
            EOS.compute_content_hash(generic))
        self.conn.execute("""UPDATE email_outbox SET content_hash=?,
              ai_metadata_json=? WHERE id='EML-FAKE'""",
              (EOS.compute_content_hash(raw),json.dumps(meta)))
        self.conn.execute("""INSERT INTO email_account_signatures
              (account_id,signature_text,signature_html,show_logo,
              version,updated_by_user_id,updated_at)
              VALUES('mail_alex_lanjing',?,?,0,2,'usr_alex',
                    '2035-11-01 10:00:00')""",
              (SIGNATURE,SIG_HTML))
        self.conn.commit()
        self.f.digest=self.f.row()['content_hash']

    def test_valid_sent_original_is_proven_and_frozen_on_human_approval(self):
        self.create_true_outbound_followup()
        before=self.f.row()
        proof=PARENT.exact_parent(self.conn,before)
        self.assertIsNotNone(proof)
        self.assertEqual(proof['id'],'EML-FAKE-PARENT')
        self.assertTrue(RESTORE.eligible(self.conn,'usr_alex',before))
        pending=next(x for x in VIEWS.approvals(
            self.conn,'usr_alex')['items'] if x['id']=='EML-FAKE')
        self.assertTrue(pending['legacy_approval_restorable'])
        self.assertTrue(pending['outbound_parent_verified'])
        approved=self.approved()
        self.assertEqual(self.f.sig_count(),1)
        self.assertEqual(approved['body_html'],before['body_html'])
        self.assertEqual(approved['body_text'],before['body_text'])
        self.assertEqual(approved['in_reply_to'],before['in_reply_to'])
        self.assertEqual(approved['references_json'],before['references_json'])
        self.assertEqual(approved['status'],'approved')
        with patch.object(EOS.LBC,'PUBLIC_BRAND','lanjing'):
            payload=EOS.mcp_payload(approved,
                                    include_schedule_time=True,conn=self.conn)
        payload['expected_sender']='alex@lanjingchemical.com'
        verified=PROOF.verify(self.conn,payload,mode='schedule',
            worker_sender='alex@lanjingchemical.com',
            worker_endpoint='http://127.0.0.1:4193')
        self.assertEqual(verified['email_id'],'EML-FAKE')
        self.assertEqual(self.conn.execute(
            'SELECT count(*) FROM personal_email_handoff_intents'
        ).fetchone()[0],0)

    def test_sent_same_recipient_followup_skips_repeat_mx_only(self):
        """A real, archived same-thread follow-up is not a new cold email."""
        self.create_true_outbound_followup()
        self.conn.execute("""UPDATE email_outbox SET cc=?
            WHERE id='EML-FAKE-PARENT'""",
            ('purchasing@example.test, iris@lanjingchemical.com',))
        customer={'id':'CUS-FAKE','name':'Example Test Buyer',
                  'country':'Singapore','domain':'example.test',
                  'status':'待开发','excluded':0}
        history={'restrictions':[],'historical_only':{},
                 'contact_eligibility':'allowed'}
        with patch.object(FIRST,'_facts',return_value=(customer,history)), \
             patch.object(FIRST.LBC,'PUBLIC_BRAND','lanjing'):
            def errors():
                return FIRST.approval_errors(self.conn,self.f.row())

            self.assertIsNotNone(PARENT.exact_parent(self.conn,self.f.row()))
            self.assertNotIn('联系人尚未完成澜晶邮箱核验',errors())
            # A CC copied on the actual SMTP-accepted original is a verified
            # thread participant even if it was never staged as a CRM contact.
            known_cc=FIRST.approval_errors(self.conn,{
                **self.f.row(),'cc':'purchasing@example.test, iris@lanjingchemical.com'})
            self.assertNotIn('请选择有效的澜晶联系人邮箱',known_cc)
            # An additional unverified CC has no parent evidence of its own.
            cc_errors=FIRST.approval_errors(self.conn,{
                **self.f.row(),'cc':'additional@example.test'})
            self.assertIn('请选择有效的澜晶联系人邮箱',cc_errors)

            # A forged or no-longer-valid SMTP parent cannot waive checks.
            self.conn.execute("""UPDATE email_outbox SET archive_status='failed'
                 WHERE id='EML-FAKE-PARENT'""")
            self.assertIn('联系人尚未完成澜晶邮箱核验',errors())
            self.conn.execute("""UPDATE email_outbox SET archive_status='archived'
                 WHERE id='EML-FAKE-PARENT'""")

            # Known negative mailbox verification and owner suppression win.
            self.conn.execute("""UPDATE contacts SET verify_result='无MX'
                 WHERE id='CON-FAKE'""")
            self.assertIn('联系人邮箱核验明确失败',errors())
            self.conn.execute("""UPDATE contacts SET verify_result=NULL,
                 is_do_not_send=1 WHERE id='CON-FAKE'""")
            self.assertIn('联系人已禁止发送',errors())

    def test_signed_4193_cc_edit_authorizes_exact_envelope_without_sending(self):
        self.create_true_outbound_followup()
        before=self.f.row()
        chosen='new-colleague@example.test, iris@lanjingchemical.com'
        saved=DRAFT.edit(self.f.path,'usr_alex','EML-FAKE',
            DRAFT.DraftPatchIn(cc=chosen,
                expected_content_hash=before['content_hash']))
        after=self.f.row()
        self.assertFalse(saved['email_sent'])
        self.assertEqual(after['status'],'awaiting_approval')
        self.assertEqual(after['in_reply_to'],before['in_reply_to'])
        self.assertEqual(after['references_json'],before['references_json'])
        self.assertNotEqual(after['content_hash'],before['content_hash'])
        authorization=json.loads(after['ai_metadata_json'])[
            'manual_recipient_authorization']
        self.assertEqual(authorization['source'],'crm_user_editor')
        self.assertEqual(authorization['actor'],'usr_alex')
        self.assertEqual(set(authorization['addresses']),
                         set(EOS.recipient_addresses(after)))
        customer={'id':'CUS-FAKE','name':'Example Test Buyer',
                  'country':'Singapore','domain':'example.test',
                  'status':'待开发','excluded':0}
        history={'restrictions':[],'historical_only':{},
                 'contact_eligibility':'allowed'}
        with patch.object(FIRST,'_facts',return_value=(customer,history)), \
             patch.object(FIRST.LBC,'PUBLIC_BRAND','lanjing'):
            allowed=FIRST.approval_errors(self.conn,after)
            self.assertNotIn('请选择有效的澜晶联系人邮箱',allowed)
            unchosen=FIRST.approval_errors(self.conn,{
                **after,'cc':'unknown@example.test'})
            self.assertIn('请选择有效的澜晶联系人邮箱',unchosen)

    def test_verified_legacy_outbound_parent_clears_only_stale_display_attention(self):
        # Real EML-0366 migrated with needs_attention=1, later passed the
        # exact parent and owner approval tests; user-facing warnings must
        # reflect CURRENT verified provenance, not a historical migration
        # gate. The original DB flag stays untouched for audit.
        self.create_true_outbound_followup()
        self.approved()
        self.conn.execute('''UPDATE email_outbox SET needs_attention=1
             WHERE id='EML-FAKE' ''')
        self.conn.commit()
        def item():
            return next(x for x in VIEWS.approvals(self.conn,'usr_alex')['items']
                        if x['id']=='EML-FAKE')
        valid=item()
        self.assertTrue(valid['approval_valid'])
        self.assertTrue(valid['outbound_parent_verified'])
        self.assertTrue(valid['needs_attention'])
        self.assertTrue(valid['legacy_parent_attention_resolved'])
        self.assertFalse(valid['needs_attention_display'])
        # Losing the source SENT/archived proof immediately restores the
        # warning. No loophole for fabricated, modified or foreign threads.
        self.conn.execute('''UPDATE email_outbox SET archive_status='failed'
             WHERE id='EML-FAKE-PARENT' ''')
        self.conn.commit()
        invalid=item()
        self.assertFalse(invalid['outbound_parent_verified'])
        self.assertFalse(invalid['legacy_parent_attention_resolved'])
        self.assertTrue(invalid['needs_attention_display'])
        self.conn.execute('''UPDATE email_outbox SET archive_status='archived'
             WHERE id='EML-FAKE-PARENT' ''')
        self.conn.execute('''UPDATE email_outbox SET review_held_at='2035-11-01'
             WHERE id='EML-FAKE' ''')
        self.conn.commit()
        held=item()
        self.assertTrue(held['outbound_parent_verified'])
        self.assertTrue(held['needs_attention_display'])

    def test_reconciled_provider_delivery_is_real_parent_without_fake_smtp_ack(self):
        import services as AUDIT
        from multi_sales_original_approval_m634 import thread_errors
        self.create_true_outbound_followup()
        eid='EML-FAKE-PARENT'
        original=dict(self.conn.execute("SELECT * FROM email_outbox WHERE id=?",(eid,)).fetchone())
        mid=original["smtp_message_id"]
        proof={"version":"hostinger-owner-delivery-reconcile-v1","provider":"Hostinger",
               "provider_result":"delivered","owner_attested_same_message":True,
               "smtp_final_250_observed":False,"sent_copy_in_imap_verified":True,
               "delivered_at_beijing":original["sent_at"],"screenshot_sha256":"a"*64}
        archive={"message_id":mid,"folder":"INBOX.Sent","uid":"42","verified_mime_sha256":"b"*64,
                 "smtp_reinvoked":False,"verified_at":"2020-11-03T00:00:00+00:00"}
        self.conn.execute("""INSERT INTO events(id,customer_id,contact_id,channel,direction,message_id,occurred_at_bj)
             VALUES('EVT-SYN-PARENT','CUS-FAKE','CON-FAKE','email','out',?,'2020-11-02 09:25:00')""",(mid,))
        self.conn.execute("""UPDATE email_outbox SET sales_owner_user_id='usr_alex',
             mailbox_account_id='mail_alex_lanjing',transport_job_account_id='mail_alex_lanjing',
             smtp_status='delivery_unknown',delivery_status='provider_delivered_correlated',
             email_mcp_msgid=?,crm_event_id='EVT-SYN-PARENT',ai_metadata_json=? WHERE id=?""",
             (mid,json.dumps({"provider_delivery_reconciliation":proof,"sent_archive_recovery":archive}),eid))
        current=dict(self.conn.execute("SELECT * FROM email_outbox WHERE id=?",(eid,)).fetchone())
        digest=EOS.compute_content_hash(current)
        self.conn.execute("UPDATE email_outbox SET content_hash=?,approved_content_hash=? WHERE id=?",(digest,digest,eid))
        AUDIT.log_change(self.conn,"email_outbox",eid,"provider_delivery_reconciliation",None,"provider_delivered_correlated",
                         actor="hostinger_owner_log_reconciler",evidence=proof)
        # No archive audit yet: metadata alone does not establish proof.
        self.assertIsNone(PARENT.exact_parent(self.conn,self.f.row()))
        AUDIT.log_change(self.conn,"email_outbox",eid,"archive_status","unverified","archived",
                         actor="sent_archive_recovery",evidence=archive)
        self.assertEqual(PARENT.exact_parent(self.conn,self.f.row())["id"],eid)
        self.assertEqual(thread_errors(self.conn,self.f.row()),[])
        self.assertTrue(next(x for x in VIEWS.approvals(self.conn,'usr_alex')['items'] if x['id']=='EML-FAKE')['outbound_parent_verified'])
        for sql in (
            "UPDATE email_outbox SET archive_status='failed' WHERE id='EML-FAKE-PARENT'",
            "UPDATE email_outbox SET body_text='tampered' WHERE id='EML-FAKE-PARENT'",
            "UPDATE events SET message_id='<other@example.test>' WHERE id='EVT-SYN-PARENT'",
            "DELETE FROM change_log WHERE entity_id='EML-FAKE-PARENT' AND field='provider_delivery_reconciliation'",
            "DELETE FROM change_log WHERE entity_id='EML-FAKE-PARENT' AND field='archive_status'",
            "UPDATE email_outbox SET transport_job_account_id=NULL WHERE id='EML-FAKE-PARENT'"):
            self.conn.execute("SAVEPOINT reject_reconciliation")
            self.conn.execute(sql)
            self.assertIsNone(PARENT.exact_parent(self.conn,self.f.row()),sql)
            self.conn.execute("ROLLBACK TO SAVEPOINT reject_reconciliation")
            self.conn.execute("RELEASE SAVEPOINT reject_reconciliation")
        self.assertEqual(self.conn.execute("SELECT smtp_status FROM email_outbox WHERE id=?",(eid,)).fetchone()[0],"delivery_unknown")

    def test_wrong_parent_recipient_sender_or_missing_smtp_proof_rejected(self):
        self.create_true_outbound_followup()
        self.conn.execute("""INSERT INTO crm_users
             (id,username,display_name,role,status)
             VALUES('usr_other_fake','other@lanjingchemical.com',
                    'Fictional Other','sales','active')""")
        self.conn.commit()
        for sql in (
            """UPDATE email_outbox SET to_addr='other@example.test'
               WHERE id='EML-FAKE-PARENT'""",
            """UPDATE email_outbox SET archive_status='failed'
               WHERE id='EML-FAKE-PARENT'""",
            """UPDATE email_outbox SET delivery_status='delivery_unconfirmed'
               WHERE id='EML-FAKE-PARENT'""",
            """UPDATE email_outbox SET contact_id=NULL
               WHERE id='EML-FAKE-PARENT'""",
            """UPDATE email_outbox SET sales_owner_user_id='usr_other_fake'
               WHERE id='EML-FAKE-PARENT'""",
            """UPDATE email_outbox SET smtp_message_id='<other@lanjingchemical.com>'
               WHERE id='EML-FAKE-PARENT'""",
        ):
            with self.conn:
                self.conn.execute('SAVEPOINT reject_parent')
                self.conn.execute(sql)
                self.assertIsNone(PARENT.exact_parent(self.conn,self.f.row()))
                self.assertFalse(RESTORE.eligible(
                    self.conn,'usr_alex',self.f.row()))
                self.conn.execute('ROLLBACK TO SAVEPOINT reject_parent')
                self.conn.execute('RELEASE SAVEPOINT reject_parent')

    def test_missing_actual_quote_provenance_rejected(self):
        self.create_true_outbound_followup()
        row=self.f.row()
        self.conn.execute("UPDATE email_outbox SET body_text=? WHERE id='EML-FAKE'",
                          (self.f.text+'\n\n'
                           '------------------ Original Message ------------------\n'
                           'This is a fabricated, unrelated quoted message.',))
        self.conn.commit()
        self.assertIsNone(PARENT.exact_parent(self.conn,self.f.row()))


if __name__=='__main__':unittest.main()
