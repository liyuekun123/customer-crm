"""Actual bytes on the synthetic Iris SMTP boundary, no outbound network."""
from __future__ import annotations

import json
import os
import sqlite3
import unittest
import uuid
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import MagicMock,patch

import email_outbox_service as EOS
import multi_sales_attachment_receipt_m643 as RECEIPT
import multi_sales_iris_dispatch_proof as PROOF
import iris_email_bridge as BRIDGE
from test_multi_sales_iris_mail_bridge import IrisEmailIsolationTests


class ApprovedBinaryFixture(unittest.TestCase):
    def setUp(self):
        fixture=IrisEmailIsolationTests(
            "test_bridge_never_uses_alex_and_needs_exact_current_owner_grant")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture=fixture
        gates=patch.dict(os.environ,{
            "IRIS_PRIVATE_ENQUEUE_RELEASE_ENABLED":"1",
            BRIDGE.SMTP_RELEASE_ENV:"1"})
        gates.start()
        self.addCleanup(gates.stop)
        _,self.original=fixture.seed_approved()
        self.root=Path(fixture.dir.name)/"employees"
        self.root.mkdir(parents=True,exist_ok=True)
        patched=patch.object(RECEIPT,"ROOT",self.root)
        patched.start();self.addCleanup(patched.stop)
        sub=self.root/fixture.uid/uuid.uuid4().hex
        sub.mkdir(parents=True)
        # macOS aliases /var -> /private/var. The real email transport
        # resolves absolute paths, so store the canonical approved path in
        # the synthetic outbox too (matching production-owned uploads).
        self.path=(sub/"fictional-coa.pdf").resolve()
        self.original_bytes=b"%PDF-1.7\nThis is a completely synthetic mock COA.\n%%EOF\n"
        self.path.write_bytes(self.original_bytes)
        db=fixture.conn
        db.execute("UPDATE email_outbox SET attachments_json=? WHERE id='EML-FICT'",
                   (json.dumps([str(self.path)]),))
        row=dict(db.execute("SELECT * FROM email_outbox WHERE id='EML-FICT'").fetchone())
        digest=EOS.compute_content_hash(row)
        db.execute("UPDATE email_outbox SET content_hash=?,approved_content_hash=? WHERE id='EML-FICT'",
                   (digest,digest))
        db.commit()
        self.digest=digest
        self.message=EmailMessage()
        for key in ("From","To","Subject","Message-ID"):
            self.message[key]=self.original[key]
        self.message.set_content(row["body_text"])
        self.message.add_alternative(row["body_html"],subtype="html")
        self.message.add_attachment(self.original_bytes,maintype="application",
                                    subtype="pdf",filename=self.path.name)
        self.request={"approved":True,"expected_sender":BRIDGE.EMAIL,
            "external_id":"EML-FICT","request_hash":digest,
            "to":row["to_addr"],"cc":"","subject":row["subject"],
            "body":row["body_text"],"html":row["body_html"],
            "attachments":[str(self.path)],"in_reply_to":"","references":[]}
        with sqlite3.connect(fixture.dir.name+"/iris-only-queue.sqlite") as q:
            q.execute("UPDATE outbox SET attachments=?,request_hash=?",
                      (json.dumps([str(self.path)]),digest))

    def row(self):
        return dict(self.fixture.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-FICT'").fetchone())

    def freeze(self):
        RECEIPT.install_for_synthetic_test(self.fixture.conn)
        result=RECEIPT.freeze_after_human_approval(
            self.fixture.conn,self.row(),self.fixture.uid)
        self.fixture.conn.commit()
        return result

    def test_no_receipt_in_real_schema_must_block(self):
        with self.assertRaises(RECEIPT.AttachmentReceiptError):
            RECEIPT.verify_at_dispatch(self.fixture.conn,self.row())
        with self.assertRaises(PROOF.ApprovalProofError):
            PROOF.verify(self.fixture.conn,self.request,mode="send")

    def test_approved_receipt_matches_exact_mime_and_queue(self):
        frozen=self.freeze()
        self.assertEqual(frozen["attachment_count"],1)
        self.assertTrue(RECEIPT.verify_at_dispatch(self.fixture.conn,self.row()))
        self.assertTrue(PROOF.verify(self.fixture.conn,self.request,mode="send")["ok"])
        transport=MagicMock(return_value="fake_smtp_done")
        boundary=BRIDGE._guarded_smtp(transport)
        with patch.dict(os.environ,{BRIDGE.IMMEDIATE_RELEASE_ENV:"1"}):
            self.assertEqual(boundary(self.message),"fake_smtp_done")
        transport.assert_called_once()

    def test_same_path_modified_bytes_must_block_at_physical_smtp(self):
        self.freeze()
        self.path.write_bytes(b"%PDF-1.7\nNOT THE APPROVED COA\n%%EOF\n")
        with self.assertRaises(RECEIPT.AttachmentReceiptError):
            RECEIPT.verify_at_dispatch(self.fixture.conn,self.row())
        transport=MagicMock()
        with self.assertRaises(RuntimeError):
            BRIDGE._guarded_smtp(transport)(self.message)
        transport.assert_not_called()

    def test_manifest_wrong_actor_deleted_file_and_symlink_rejected(self):
        RECEIPT.install_for_synthetic_test(self.fixture.conn)
        with self.assertRaises(RECEIPT.AttachmentReceiptError):
            RECEIPT.freeze_after_human_approval(self.fixture.conn,self.row(),"usr_alex")
        self.freeze()
        original=self.path.with_name("hidden-original.pdf")
        self.path.rename(original)
        self.path.symlink_to(original)
        with self.assertRaises(RECEIPT.AttachmentReceiptError):
            RECEIPT.verify_at_dispatch(self.fixture.conn,self.row())
        self.path.unlink()
        original.rename(self.path)
        self.assertTrue(RECEIPT.verify_at_dispatch(self.fixture.conn,self.row()))
        self.path.unlink()
        with self.assertRaises(RECEIPT.AttachmentReceiptError):
            RECEIPT.verify_at_dispatch(self.fixture.conn,self.row())

    def test_approval_revocation_or_content_change_invalidates_manifest(self):
        self.freeze()
        self.fixture.conn.execute("UPDATE email_outbox SET approved_content_hash=NULL WHERE id='EML-FICT'")
        self.fixture.conn.commit()
        with self.assertRaises(RECEIPT.AttachmentReceiptError):
            RECEIPT.verify_at_dispatch(self.fixture.conn,self.row())

    def test_unsigned_nonfrozen_attachment_must_not_escape(self):
        self.freeze()
        with sqlite3.connect(self.fixture.dir.name+"/iris-only-queue.sqlite") as queue:
            queue.execute("UPDATE outbox SET attachments=?",(json.dumps([]),))
        with self.assertRaises(PROOF.ApprovalProofError):
            PROOF.verify_physical_send(self.fixture.path,
                Path(self.fixture.dir.name)/"iris-only-queue.sqlite",self.message)
