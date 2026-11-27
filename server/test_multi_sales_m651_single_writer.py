"""M6-51 uses only fictional databases and synthetic private COA bytes."""
from __future__ import annotations

import os
import unittest
from unittest.mock import patch
from fastapi import HTTPException

import email_outbox_service as EOS
import multi_sales_personal_writer_m651 as WRITER
import multi_sales_original_draft_m632 as DRAFT
import multi_sales_attachment_receipt_m643 as FILES
import multi_sales_personal_handoff_m645 as HANDOFF
from test_multi_sales_m643_attachment_receipt import ApprovedBinaryFixture


class SingleFormalWriterFictionalTests(unittest.TestCase):
    def setUp(self):
        source=ApprovedBinaryFixture("test_approved_receipt_matches_exact_mime_and_queue")
        source.setUp()
        self.source=source
        self.addCleanup(source.doCleanups)
        self.conn=source.fixture.conn
        self.database=source.fixture.path
        self.uid=source.fixture.uid
        self.conn.execute(FILES.SCHEMA)
        self.conn.execute(HANDOFF.SCHEMA)
        self.conn.execute("""UPDATE email_outbox SET status='awaiting_approval',
            approval_status='pending',approved_at=NULL,approved_by_user_id=NULL,
            approved_by=NULL,approved_content_hash=NULL,
            send_at_beijing='2035-11-15 09:00:00' WHERE id='EML-FICT'""")
        data=self.row()
        self.hash=EOS.compute_content_hash(data)
        self.conn.execute("UPDATE email_outbox SET content_hash=? WHERE id='EML-FICT'",
                          (self.hash,))
        self.conn.commit()
        env=patch.dict(os.environ,{"CRM_PERSONAL_APPROVAL_RELEASE_ENABLED":"1",
             "CRM_PERSONAL_HANDOFF_PREPARE_ENABLED":"1",
             "CRM_EMPLOYEE_SCOPED_WRITES_ENABLED":"1","CRM_ACTIVE_COMPANY":"LANJING"})
        env.start();self.addCleanup(env.stop)
        policy=patch.object(WRITER.REVIEW,"inspect",return_value={
            "business_checks_passed":True,"blocking_reasons":[]})
        policy.start();self.addCleanup(policy.stop)
        hours=patch.object(WRITER.HOURS,"plan_errors",return_value=[])
        hours.start();self.addCleanup(hours.stop)

    def row(self):
        return dict(self.conn.execute("SELECT * FROM email_outbox WHERE id='EML-FICT'").fetchone())

    def approve(self,actor=None,digest=None):
        return WRITER.approve(self.database,actor or self.uid,"EML-FICT",
            DRAFT.ApprovalIn(expected_content_hash=digest or self.hash))

    def prepare(self,actor=None,digest=None):
        return WRITER.prepare_handoff(self.database,actor or self.uid,
                                      "EML-FICT",digest or self.hash)

    def test_exact_approval_freezes_binary_and_no_network_or_smtp(self):
        approved=self.approve()
        self.assertFalse(approved["email_sent"])
        self.assertFalse(approved["remote_queued"])
        self.assertEqual(approved["attachment_receipt"]["attachment_count"],1)
        self.assertEqual(self.row()["approval_status"],"approved")
        self.assertTrue(FILES.verify_at_dispatch(self.conn,self.row()))
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM personal_email_handoff_intents").fetchone()[0],0)

    def test_edited_approved_draft_can_be_reapproved_without_losing_old_file_proof(self):
        first=self.approve()
        first_hash=first['approved_content_hash']
        first_receipt=dict(self.conn.execute("""SELECT * FROM
            personal_email_attachment_receipts WHERE email_id='EML-FICT'""").fetchone())
        updated=DRAFT.edit(self.database,self.uid,'EML-FICT',
            DRAFT.DraftPatchIn(subject='Updated fictional quotation reply',
                               expected_content_hash=first_hash))
        self.assertTrue(updated['approval_invalidated'])
        self.assertEqual(self.row()['status'],'awaiting_approval')
        self.hash=updated['item']['content_hash']
        second=self.approve()
        self.assertTrue(second['previous_attachment_receipt_archived'])
        self.assertNotEqual(first_hash,second['approved_content_hash'])
        self.assertTrue(FILES.verify_at_dispatch(self.conn,self.row()))
        archived=dict(self.conn.execute("""SELECT * FROM
            personal_email_attachment_receipt_history WHERE email_id='EML-FICT'""").fetchone())
        for field in ('email_id','mailbox_account_id','sales_owner_user_id',
                      'approved_by_user_id','approved_content_hash',
                      'approval_timestamp','manifest_json','manifest_hash'):
            self.assertEqual(archived[field],first_receipt[field])
        current=dict(self.conn.execute("""SELECT * FROM
            personal_email_attachment_receipts WHERE email_id='EML-FICT'""").fetchone())
        self.assertEqual(current['approved_content_hash'],self.hash)
        self.assertFalse(second['remote_queued'])
        self.assertFalse(second['email_sent'])

    def test_failed_reapproval_rolls_back_and_retains_old_immutable_receipt(self):
        first=self.approve()
        changed=DRAFT.edit(self.database,self.uid,'EML-FICT',
            DRAFT.DraftPatchIn(subject='Different fictional subject',
                               expected_content_hash=first['approved_content_hash']))
        self.hash=changed['item']['content_hash']
        self.source.path.write_bytes(b'not a PDF')
        with self.assertRaises(FILES.AttachmentReceiptError):self.approve()
        self.assertEqual(self.row()['status'],'awaiting_approval')
        self.assertIsNone(self.row()['approved_at'])
        previous=self.conn.execute("""SELECT approved_content_hash FROM
            personal_email_attachment_receipts WHERE email_id='EML-FICT'""").fetchone()[0]
        self.assertEqual(previous,first['approved_content_hash'])
        self.assertFalse(self.conn.execute("""SELECT 1 FROM sqlite_master WHERE
            type='table' AND name='personal_email_attachment_receipt_history'""").fetchone())

    def test_idempotent_prepared_intent_never_says_scheduled(self):
        self.approve()
        with patch.object(WRITER.PROOF,"verify",return_value={"ok":True}) as proof:
            first=self.prepare()
            second=self.prepare()
        self.assertEqual((first["created"],second["created"]),(True,False))
        self.assertEqual(proof.call_count,2)
        self.assertFalse(first["remote_queued"])
        self.assertEqual(self.row()["status"],"approved")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM personal_email_handoff_intents").fetchone()[0],1)
        with self.assertRaises(HTTPException):
            self.approve()
        with self.assertRaises(HTTPException):
            DRAFT.edit(self.database,self.uid,"EML-FICT",DRAFT.DraftPatchIn(subject="tamper"))
        with self.assertRaises(HTTPException):
            DRAFT.revoke(self.database,self.uid,"EML-FICT",DRAFT.RevokeIn())

    def test_human_schedule_click_repairs_only_false_auto_closed_source_task(self):
        self.approve()
        cid=self.row()["customer_id"]
        self.conn.execute("""INSERT INTO tasks(
            id,customer_id,action,due_date,task_type,status,processing_state,
            note,kind,is_send,created_at,updated_at)
            VALUES('TSK-FICT-AUTO',?,'Synthetic review',
            '2035-11-15','first_touch','cancelled',
            'superseded_by_existing_outbox',
            '已有真实邮件/触达；旧假待审任务关闭。','waiting',0,
            '2026-11-24','2026-11-24')""",(cid,))
        self.conn.execute("""UPDATE email_outbox SET task_id='TSK-FICT-AUTO'
            WHERE id='EML-FICT'""")
        self.conn.commit()
        def verify_task_is_restored(conn, payload, *, mode, **kwargs):
            task=conn.execute("SELECT status,processing_state FROM tasks WHERE id=?",
                              ("TSK-FICT-AUTO",)).fetchone()
            self.assertEqual(tuple(task),("open","approved_waiting_manual_dispatch"))
            return {"ok":True}
        with patch.object(WRITER.PROOF,"verify",side_effect=verify_task_is_restored):
            response=self.prepare()
        self.assertEqual(response["state"],"prepared")
        self.assertEqual(self.row()["status"],"approved")
        self.assertFalse(response["email_sent"])
        self.assertFalse(response["remote_queued"])
        self.assertEqual(self.conn.execute(
            "SELECT status FROM tasks WHERE id='TSK-FICT-AUTO'"
            ).fetchone()[0],"open")

    def test_failed_schedule_proof_rolls_back_task_repair_and_handoff(self):
        self.approve()
        cid=self.row()["customer_id"]
        self.conn.execute("""INSERT INTO tasks(
            id,customer_id,action,due_date,task_type,status,processing_state,
            note,kind,is_send,created_at,updated_at)
            VALUES('TSK-FICT-AUTO',?,'Synthetic review',
            '2035-11-15','first_touch','cancelled',
            'superseded_by_existing_outbox',
            '已有真实邮件/触达；旧假待审任务关闭。','waiting',0,
            '2026-11-24','2026-11-24')""",(cid,))
        self.conn.execute("""UPDATE email_outbox SET task_id='TSK-FICT-AUTO'
            WHERE id='EML-FICT'""")
        self.conn.commit()
        with patch.object(WRITER.PROOF,"verify",
                          side_effect=WRITER.PROOF.ApprovalProofError(
                              "unrelated DNC check failure")):
            with self.assertRaises(HTTPException):self.prepare()
        self.assertEqual(tuple(self.conn.execute(
            "SELECT status,processing_state FROM tasks WHERE id='TSK-FICT-AUTO'"
            ).fetchone()),("cancelled","superseded_by_existing_outbox"))
        self.assertFalse(self.conn.execute(
            "SELECT 1 FROM personal_email_handoff_intents WHERE email_id='EML-FICT'"
            ).fetchone())

    def test_denied_wrong_employee_or_stale_preview_do_not_write(self):
        for operation in (lambda:self.approve(actor="usr_alex"),
                          lambda:self.approve(digest="a"*64),
                          lambda:self.prepare()):
            with self.assertRaises(Exception):operation()
        self.assertEqual(self.row()["status"],"awaiting_approval")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM personal_email_attachment_receipts").fetchone()[0],0)

    def test_attachment_mutation_rolls_back_handoff(self):
        self.approve()
        self.source.path.write_bytes(b"%PDF-1.7\nTampered fictional bytes\n%%EOF")
        with self.assertRaises(FILES.AttachmentReceiptError):
            self.prepare()
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM personal_email_handoff_intents").fetchone()[0],0)

    def test_release_gate_disabled_even_with_valid_user(self):
        with patch.dict(os.environ,{"CRM_PERSONAL_APPROVAL_RELEASE_ENABLED":"0"}):
            with self.assertRaises(HTTPException):self.approve()
        self.approve()
        with patch.dict(os.environ,{"CRM_PERSONAL_HANDOFF_PREPARE_ENABLED":"0"}):
            with self.assertRaises(HTTPException):self.prepare()
        self.assertEqual(self.row()["status"],"approved")
        self.assertFalse(self.conn.execute(
            "SELECT 1 FROM personal_email_handoff_intents").fetchone())

    def test_approved_hash_change_and_other_employee_cannot_prepare(self):
        self.approve()
        with self.assertRaises(Exception):self.prepare(actor="usr_alex")
        with self.assertRaises(HTTPException):self.prepare(digest="f"*64)
        self.conn.execute("UPDATE email_outbox SET subject='tampered' WHERE id='EML-FICT'")
        self.conn.commit()
        with self.assertRaises(HTTPException):self.prepare()
        self.assertFalse(self.conn.execute(
            "SELECT 1 FROM personal_email_handoff_intents").fetchone())
