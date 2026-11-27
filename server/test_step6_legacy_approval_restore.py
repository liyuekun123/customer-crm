"""Fictional CRM, mock transport, zero SMTP: original one-click approval."""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

import db
import email_outbox_service as EOS
import multi_sales_legacy_approval_restore as RESTORE
import multi_sales_personal_release_m672 as RELEASE
import multi_sales_personal_writer_m651 as WRITER
import multi_sales_original_draft_m632 as DRAFT
import multi_sales_attachment_receipt_m643 as ATTACH_RECEIPT
import multi_sales_personal_handoff_m645 as HANDOFF
import multi_sales_original_views_m631 as VIEWS
import router_email as LEGACY_LIST
from starlette.requests import Request

FLAGS={
 'CRM_ACTIVE_COMPANY':'LANJING',
 'CRM_OUTBOUND_BRAND':'lanjing',
 'CRM_EMPLOYEE_SCOPED_WRITES_ENABLED':'1',
 'CRM_PERSONAL_APPROVAL_RELEASE_ENABLED':'1',
 'CRM_PERSONAL_HANDOFF_PREPARE_ENABLED':'1',
 'CRM_PERSONAL_ENQUEUE_RELEASE_ENABLED':'1',
 'CRM_PERSONAL_DELIVERY_WRITER_RELEASE_ENABLED':'1',
 'LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED':'1',
 'LANJING_4193_STEP4_UNIFIED_CLIENT_ENABLED':'1',
}
HEALTH={
 'ok':True,'company_id':'LANJING','service':'lanjing-unified-email-hub',
 'hub_port':4193,'account_isolated':True,
 'original_4192_business_engine_reused':True,
 'legacy_iris_scheduler_running_here':False,
 'unified_scheduler_running':True,'smtp_release_switch_enabled':True}
SIGNATURE='''Alex Li
Qingdao Lanjing Chemical Co., Ltd.
Email: alex@lanjingchemical.com
Tel: +86 10000000000
Web: www.lanjingchemical.com'''
SIG_HTML='<table><tr><td>Alex Li · alex@lanjingchemical.com</td></tr></table>'


class OriginalApprovalRecoveryFictionTests(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory(prefix='fiction-only-approval-recovery-')
        self.addCleanup(t.cleanup)
        self.path=Path(t.name)/'crm.db'
        self.con=sqlite3.connect(self.path)
        self.con.row_factory=sqlite3.Row
        db.init_db(self.con)
        ATTACH_RECEIPT.install_for_synthetic_test(self.con)
        self.addCleanup(self.con.close)
        env=patch.dict(os.environ,FLAGS)
        env.start();self.addCleanup(env.stop)
        health=patch.object(RELEASE,'_health',return_value=HEALTH)
        health.start();self.addCleanup(health.stop)
        self.con.execute(HANDOFF.SCHEMA)
        self.con.execute("""INSERT INTO customers(id,name,owner_user_id,country,
             status,priority) VALUES('CUS-FAKE','Example Test Buyer','usr_alex',
             'Singapore','待开发','B')""")
        self.con.execute("""UPDATE channel_accounts
             SET verification_status='verified',enabled=1
             WHERE id='mail_alex_lanjing'""")
        self.con.execute("""INSERT INTO mailbox_transport_profiles
             (mailbox_account_id,transport_key,status,provider_type)
             VALUES('mail_alex_lanjing','http://127.0.0.1:4193',
             'ready','email_mcp')""")
        self.con.execute("""INSERT INTO email_signature_settings
             (company_id,signature_text,signature_html,show_logo,version,
              updated_at,updated_by) VALUES('LANJING',?,?,0,2,
              '2026-11-01 10:00','usr_alex')""",(SIGNATURE,SIG_HTML))
        self.text='Hello fake buyer,\n\nBest regards,\n\n'+SIGNATURE
        self.html='<p>Hello fake buyer,</p><p>Best regards,</p>'+SIG_HTML
        self.con.execute("""INSERT INTO email_outbox
            (id,customer_id,to_addr,subject,body_text,body_html,
             references_json,attachments_json,bounced_recipients_json,
             recipient_results_json,ai_metadata_json,send_at_beijing,
             status,approval_status)
            VALUES('EML-FAKE','CUS-FAKE','buyer@example.test',
            'Synthetic AO-168 proposal',?,?, '[]','[]','[]','[]','{}',
            '2035-11-09 14:00','awaiting_approval','awaiting_approval')""",
            (self.text,self.html))
        generic=self.row()
        old_hash=EOS.compute_content_hash(generic)
        metadata={'step6_migrated_legacy':{
            'old_queue_status':'cancelled',
            'original_mail_msgid':'old-fictitious-queue-id',
            'approved_content_hash':old_hash,
            'original_send_at_beijing':'2035-11-09 14:00',
            'release':'requires fresh employee personal approval',
            'transport':'http://127.0.0.1:4193'}}
        self.con.execute("""UPDATE email_outbox SET
             mailbox_account_id='mail_alex_lanjing',
             sales_owner_user_id='usr_alex',ai_metadata_json=?
             WHERE id='EML-FAKE'""",(json.dumps(metadata),))
        digest=EOS.compute_content_hash(self.row())
        self.con.execute("UPDATE email_outbox SET content_hash=? WHERE id='EML-FAKE'",
                         (digest,))
        self.digest=digest
        self.con.commit()

    def row(self):
        return dict(self.con.execute(
            "SELECT * FROM email_outbox WHERE id='EML-FAKE'").fetchone())

    def sig_count(self):
        return self.con.execute("""SELECT count(*) FROM email_account_signatures
            WHERE account_id='mail_alex_lanjing'""").fetchone()[0]

    def approve(self,digest=None):
        return WRITER.approve(self.path,'usr_alex','EML-FAKE',
               DRAFT.ApprovalIn(expected_content_hash=digest or self.digest,
                                approved_by='usr_alex'))

    def test_byte_exact_content_one_click_approval_never_queues(self):
        self.assertTrue(RESTORE.eligible(self.con,'usr_alex',self.row()))
        pending=next(x for x in VIEWS.approvals(
            self.con,'usr_alex')['items'] if x['id']=='EML-FAKE')
        self.assertTrue(pending['legacy_approval_restorable'])
        self.assertTrue(pending['approval_available'])
        self.assertFalse(pending['schedule_available'])
        detail=DRAFT.preview(self.con,'usr_alex','EML-FAKE')
        self.assertTrue(detail['approval_available'])
        check=patch.object(WRITER.REVIEW,'inspect',return_value={
            'business_checks_passed':True,'blocking_reasons':[]})
        with check:
            result=self.approve()
        updated=self.row()
        self.assertEqual(self.sig_count(),1)
        self.assertEqual((updated['body_text'],updated['body_html']),
                         (self.text,self.html))
        self.assertEqual(updated['status'],'approved')
        self.assertEqual(updated['approval_status'],'approved')
        self.assertEqual(updated['approved_by_user_id'],'usr_alex')
        self.assertEqual(updated['approved_content_hash'],
                         updated['content_hash'])
        self.assertEqual(updated['content_hash'],EOS.compute_content_hash(updated))
        self.assertNotEqual(updated['content_hash'],self.digest)
        self.assertTrue(updated['sender_identity_hash'])
        self.assertTrue(updated['signature_snapshot_hash'])
        self.assertIsNone(updated['email_mcp_msgid'])
        self.assertIsNone(updated['scheduled_at'])
        self.assertFalse(result['remote_queued'])
        self.assertFalse(result['email_sent'])
        self.assertEqual(self.con.execute(
            'SELECT count(*) FROM personal_email_handoff_intents'
            ).fetchone()[0],0)
        after=next(x for x in VIEWS.approvals(
            self.con,'usr_alex')['items'] if x['id']=='EML-FAKE')
        self.assertTrue(after['schedule_available'])
        self.assertTrue(after['approval_valid'])
        with self.assertRaises(HTTPException):
            self.approve()

    def test_original_alex_global_approval_page_projects_scoped_4193_button(self):
        request=Request({"type":"http","method":"GET",
                         "path":"/api/email-approvals","headers":[],
                         "state":{"crm_user_id":"usr_alex"}})
        def readonly():
            conn=sqlite3.connect(self.path)
            conn.row_factory=sqlite3.Row
            return conn
        with patch.object(LEGACY_LIST,"get_conn",side_effect=readonly):
            result=LEGACY_LIST.list_email_approvals(
                sent_history_limit=0,request=request)
        item=next(x for x in result["items"] if x["id"]=="EML-FAKE")
        self.assertTrue(item["legacy_approval_restorable"])
        self.assertTrue(item["approval_available"])
        self.assertFalse(item["schedule_available"])
        self.assertEqual(item["personal_release"]["mailbox_address"],
                         "alex@lanjingchemical.com")
        self.assertEqual(self.sig_count(),0)
        self.assertEqual(self.row()["status"],"awaiting_approval")

    def test_all_business_check_failures_roll_back_signature_and_draft(self):
        with patch.object(WRITER.REVIEW,'inspect',return_value={
            'business_checks_passed':False,
            'blocking_reasons':['Synthetic do-not-contact rule'] }):
            with self.assertRaisesRegex(HTTPException,''):
                self.approve()
        self.assertEqual(self.sig_count(),0)
        self.assertEqual(self.row()['content_hash'],self.digest)
        self.assertEqual(self.row()['status'],'awaiting_approval')

    def test_stale_browser_digest_does_not_migrate_signature_or_approve(self):
        with self.assertRaises(HTTPException):
            self.approve('f'*64)
        self.assertEqual(self.sig_count(),0)

    def test_no_restore_if_unverifiable_thread_or_signature_html_tampered(self):
        self.con.execute("""UPDATE email_outbox SET
            in_reply_to='<unverified@example.test>',references_json='[]'
            WHERE id='EML-FAKE'""")
        row=self.row()
        self.con.execute("UPDATE email_outbox SET content_hash=?",
                         (EOS.compute_content_hash(row),))
        self.con.commit()
        self.assertFalse(RESTORE.eligible(self.con,'usr_alex',self.row()))
        self.assertIsNone(RESTORE.bind_in_approval(
            self.con,'usr_alex',self.row(),self.row()['content_hash']))
        self.assertEqual(self.sig_count(),0)

    def test_corporate_signature_revision_drift_blocks_restoration(self):
        self.con.execute("""UPDATE email_signature_settings
             SET signature_html='<div>Changed</div>' WHERE company_id='LANJING'""")
        self.con.commit()
        self.assertFalse(RESTORE.eligible(self.con,'usr_alex',self.row()))
        self.assertEqual(self.sig_count(),0)

    def test_cross_owner_and_no_cutover_cannot_claim_old_sender(self):
        self.assertFalse(RESTORE.eligible(self.con,'usr_iris',self.row()))
        with patch.dict(os.environ,
                        {'LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED':'0'}):
            self.assertFalse(RESTORE.eligible(self.con,'usr_alex',self.row()))
        self.assertEqual(self.sig_count(),0)

    def test_tampered_original_generic_approval_proof_is_rejected(self):
        metadata=json.loads(self.row()['ai_metadata_json'])
        metadata['step6_migrated_legacy']['approved_content_hash']='b'*64
        self.con.execute('UPDATE email_outbox SET ai_metadata_json=?',
                         (json.dumps(metadata),))
        self.con.commit()
        self.assertFalse(RESTORE.eligible(self.con,'usr_alex',self.row()))


if __name__=='__main__':
    unittest.main()
