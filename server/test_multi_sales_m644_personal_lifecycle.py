"""M6-44 immutable synthetic approval/schedule/cancel under SAME 4180 schema."""
from __future__ import annotations

import hashlib
import os
import sqlite3
import unittest
from pathlib import Path
from unittest.mock import patch

import email_outbox_service as EOS
import multi_sales_attachment_receipt_m643 as RECEIPT
import multi_sales_iris_dispatch_proof as PROOF
import multi_sales_personal_lifecycle_m644 as PERSONAL
from test_multi_sales_m643_attachment_receipt import ApprovedBinaryFixture


class SyntheticIrisLifecycleTests(unittest.TestCase):
    def setUp(self):
        source=ApprovedBinaryFixture("test_approved_receipt_matches_exact_mime_and_queue")
        source.setUp()
        self.source=source
        self.addCleanup(source.doCleanups)
        self.conn=source.fixture.conn
        self.uid=source.fixture.uid
        env=patch.dict(os.environ,{"CRM_TEST_MODE":"1",
                                "CRM_PERSONAL_DISPATCH_ENABLED":"0"})
        env.start();self.addCleanup(env.stop)
        PERSONAL.install_synthetic_tables(self.conn)
        self.conn.execute("""UPDATE email_outbox SET
          status='awaiting_approval',approval_status='pending',
          approved_at=NULL,approved_by_user_id=NULL,approved_by=NULL,
          approved_content_hash=NULL,scheduled_at=NULL,
          send_at_beijing='2035-11-15 09:00:00'
          WHERE id='EML-FICT'""")
        row=self.row()
        self.digest=EOS.compute_content_hash(row)
        self.conn.execute("UPDATE email_outbox SET content_hash=? WHERE id='EML-FICT'",
                          (self.digest,))
        self.conn.commit()

    def row(self):
        return dict(self.conn.execute("SELECT * FROM email_outbox WHERE id='EML-FICT'").fetchone())

    def good_inspector(self,conn,uid,email_id,expected):
        return {"business_checks_passed":True,"content_hash":EOS.compute_content_hash(self.row()),
                "blocking_reasons":[]}

    def approve(self,actor=None,expected=None,inspector=None):
        return PERSONAL.approve_in_synthetic_db(self.conn,actor or self.uid,"EML-FICT",
            expected or self.digest,human_confirmed=True,
            inspector=inspector if inspector is not None else self.good_inspector)

    def schedule(self,actor=None,expected=None):
        return PERSONAL.schedule_in_synthetic_db(self.conn,actor or self.uid,"EML-FICT",
            expected or self.digest,allow_schedule=lambda conn,row:True)

    def test_human_approval_freezes_attachment_in_same_db_transaction(self):
        result=self.approve()
        self.assertEqual(result["approved_by_user_id"],self.uid)
        self.assertEqual(result["content_hash"],self.digest)
        self.assertEqual(result["attachment_receipt"]["attachment_count"],1)
        self.assertEqual(self.row()["approval_status"],"approved")
        self.assertTrue(RECEIPT.verify_at_dispatch(self.conn,self.row()))
        self.assertFalse(result["email_sent"])

    def test_approval_mismatched_hash_rolls_back_without_receipt(self):
        with self.assertRaises(PERSONAL.PersonalLifecycleError):
            self.approve(expected="e"*64)
        self.assertIsNone(self.row()["approved_at"])
        count=self.conn.execute("SELECT COUNT(*) FROM personal_email_attachment_receipts").fetchone()[0]
        self.assertEqual(count,0)
        self.assertEqual(self.row()["status"],"awaiting_approval")

    def test_approval_without_visible_human_confirmation_fails_closed(self):
        with self.assertRaises(PERSONAL.PersonalLifecycleError):
            PERSONAL.approve_in_synthetic_db(self.conn,self.uid,"EML-FICT",self.digest,
                human_confirmed=False,inspector=self.good_inspector)
        self.assertEqual(self.row()["approval_status"],"pending")

    def test_original_business_preflight_failure_aborts_approval(self):
        def failed(*args):
            return {"business_checks_passed":False,"content_hash":self.digest,
                    "blocking_reasons":["Customer local time unverified"]}
        with self.assertRaises(PERSONAL.PersonalLifecycleError):
            self.approve(inspector=failed)
        self.assertIsNone(self.row()["approved_content_hash"])

    def test_other_employee_cannot_approve_schedule_or_cancel(self):
        with self.assertRaises(Exception):
            self.approve(actor="usr_alex")
        self.approve()
        with self.assertRaises(Exception):
            self.schedule(actor="usr_alex")
        self.schedule()
        with self.assertRaises(Exception):
            PERSONAL.cancel_in_synthetic_db(self.conn,"usr_alex","EML-FICT")
        self.assertEqual(self.row()["status"],"scheduled")

    def test_approval_and_schedule_are_once_only_same_hash(self):
        self.approve()
        with self.assertRaises(PERSONAL.PersonalLifecycleError):self.approve()
        scheduled=self.schedule()
        self.assertTrue(scheduled["changed"])
        self.assertFalse(self.schedule()["changed"])
        count=self.conn.execute("SELECT count(*) FROM personal_email_synthetic_queue").fetchone()[0]
        self.assertEqual(count,1)
        marker=dict(self.conn.execute("SELECT * FROM personal_email_synthetic_queue").fetchone())
        self.assertEqual(marker["sales_owner_user_id"],self.uid)
        self.assertEqual(marker["mailbox_account_id"],"mail_iris_fake")

    def test_edit_after_approval_invalidates_schedule_and_send(self):
        self.approve()
        self.conn.execute("UPDATE email_outbox SET body_text='Not approved body' WHERE id='EML-FICT'")
        self.conn.commit()
        with self.assertRaises(PERSONAL.PersonalLifecycleError):self.schedule()
        self.assertEqual(self.conn.execute("SELECT count(*) FROM personal_email_synthetic_queue").fetchone()[0],0)
        with self.assertRaises(PROOF.ApprovalProofError):
            PROOF.verify(self.conn,self.source.request,mode="schedule")

    def test_attachment_replacement_blocks_schedule_and_preserves_approval(self):
        self.approve()
        self.source.path.write_bytes(b"%PDF-1.7\nMOCK DIFFERENT COA\n%%EOF")
        with self.assertRaises(RECEIPT.AttachmentReceiptError):self.schedule()
        self.assertEqual(self.row()["status"],"approved")
        self.assertEqual(self.conn.execute("SELECT count(*) FROM personal_email_synthetic_queue").fetchone()[0],0)

    def test_schedule_then_cancel_revokes_both_queue_and_crm_approval(self):
        self.approve()
        self.schedule()
        result=PERSONAL.cancel_in_synthetic_db(self.conn,self.uid,"EML-FICT")
        self.assertTrue(result["requires_new_review"])
        self.assertEqual(self.row()["approval_status"],"revoked")
        self.assertIsNone(self.row()["approved_content_hash"])
        state=self.conn.execute("SELECT status FROM personal_email_synthetic_queue").fetchone()[0]
        self.assertEqual(state,"cancelled")
        with self.assertRaises(PERSONAL.PersonalLifecycleError):self.schedule()
        with self.assertRaises(PERSONAL.PersonalLifecycleError):
            PERSONAL.cancel_in_synthetic_db(self.conn,self.uid,"EML-FICT")

    def test_scheduler_respects_customer_local_hours_validator(self):
        self.approve()
        with self.assertRaises(PERSONAL.PersonalLifecycleError):
            PERSONAL.schedule_in_synthetic_db(self.conn,self.uid,"EML-FICT",self.digest,
                allow_schedule=lambda conn,row:False)
        self.assertEqual(self.row()["status"],"approved")

    def test_immutable_receipt_never_overwritten_for_same_email(self):
        self.approve()
        self.conn.execute("""UPDATE email_outbox SET approved_at='2035-11-17 08:00:00'
                             WHERE id='EML-FICT'""")
        self.conn.commit()
        with self.assertRaises(RECEIPT.AttachmentReceiptError):
            RECEIPT.freeze_after_human_approval(self.conn,self.row(),self.uid)
        self.conn.rollback()
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM personal_email_attachment_receipts").fetchone()[0],1)

    def test_synthetic_only_service_refuses_even_fake_db_without_test_flag(self):
        with patch.dict(os.environ,{"CRM_TEST_MODE":"0"}):
            with self.assertRaises(PERSONAL.PersonalLifecycleError):
                self.approve()

    def test_cannot_enable_personal_smtp_by_staging_queue(self):
        self.approve()
        self.schedule()
        self.assertEqual(os.environ["CRM_PERSONAL_DISPATCH_ENABLED"],"0")
        self.assertEqual(self.conn.execute("SELECT count(*) FROM email_outbox WHERE sent_at IS NOT NULL").fetchone()[0],0)
        self.assertFalse(any(str(v).startswith("http") for v in (self.schedule(),)))

    def test_due_claim_is_unique_never_early_and_does_not_send(self):
        self.approve()
        self.schedule()
        with self.assertRaises(PERSONAL.PersonalLifecycleError):
            PERSONAL.claim_due_in_synthetic_db(self.conn,self.uid,"EML-FICT",
                                               current_beijing="2035-11-15 08:59:59")
        claim=PERSONAL.claim_due_in_synthetic_db(self.conn,self.uid,"EML-FICT",
                                                current_beijing="2035-11-15 09:00:00")
        self.assertTrue(claim["claimed"])
        self.assertFalse(claim["smtp_attempted"])
        self.assertEqual(self.row()["status"],"sending")
        with self.assertRaises(PERSONAL.PersonalLifecycleError):
            PERSONAL.claim_due_in_synthetic_db(self.conn,self.uid,"EML-FICT",
                                                current_beijing="2035-11-15 09:01:00")

    def test_delivery_unknown_blocks_blind_retry_and_requires_manual_check(self):
        self.approve()
        self.schedule()
        PERSONAL.claim_due_in_synthetic_db(self.conn,self.uid,"EML-FICT",
                                           current_beijing="2035-11-15 09:00:00")
        result=PERSONAL.record_delivery_unknown_in_synthetic_db(self.conn,self.uid,"EML-FICT")
        self.assertTrue(result["requires_human_reconciliation"])
        self.assertFalse(result["automatic_retry_allowed"])
        self.assertEqual(self.row()["status"],"delivery_unconfirmed")
        with self.assertRaises(PERSONAL.PersonalLifecycleError):
            PERSONAL.claim_due_in_synthetic_db(self.conn,self.uid,"EML-FICT",
                                               current_beijing="2035-11-16 09:00:00")
        with self.assertRaises(PERSONAL.PersonalLifecycleError):
            PERSONAL.cancel_in_synthetic_db(self.conn,self.uid,"EML-FICT")

    def test_claim_rechecks_binary_digest_after_scheduling(self):
        self.approve()
        self.schedule()
        self.source.path.write_bytes(b"%PDF-1.7\nCHANGED AFTER QUEUE\n%%EOF")
        with self.assertRaises(RECEIPT.AttachmentReceiptError):
            PERSONAL.claim_due_in_synthetic_db(self.conn,self.uid,"EML-FICT",
                                               current_beijing="2035-11-15 09:00:00")
        status=self.conn.execute("SELECT status FROM personal_email_synthetic_queue").fetchone()[0]
        self.assertEqual(status,"scheduled")

    def test_foreign_employee_cannot_claim_personal_job(self):
        self.approve()
        self.schedule()
        with self.assertRaises(Exception):
            PERSONAL.claim_due_in_synthetic_db(self.conn,"usr_alex","EML-FICT",
                                               current_beijing="2035-11-15 09:00:00")
        self.assertEqual(self.row()["status"],"scheduled")

