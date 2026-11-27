"""Approved Alex legacy attachments are frozen exact bytes, not mutable paths.

Only synthetic local temp files. No production DB, user emails, SMTP or IMAP.
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import email_legacy_attachment_snapshot as SNAP
import email_outbox_service as EOS


class LegacyAttachmentSnapshotTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(prefix="synthetic_approved_files_")
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.patch=patch.object(SNAP,"ROOT",self.root/"frozen")
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.upload=self.root/"uploads"/"Synthetic-AO168-COA.pdf"
        self.upload.parent.mkdir()
        self.original=b"%PDF-1.4\nFictional COA for approval v1\n"
        self.upload.write_bytes(self.original)
        self.row={"id":"EML-FAKE","mailbox_account_id":None,
             "sales_owner_user_id":"usr_alex",
             "to_addr":"synthetic-buyer@example.test",
             "subject":"Synthetic antioxidant sample data",
             "body_text":"Attached fictional document\n\nBest regards,",
             "body_html":"<p>Synthetic draft</p>",
             "attachments_json":json.dumps([str(self.upload)]),
             "references_json":"[]",
             "ai_metadata_json":'{"fictional_metadata":"preserved"}',
             "status":"awaiting_approval","approval_status":"awaiting_approval"}
        self.row["content_hash"]=EOS.compute_content_hash(self.row)

    def approved(self):
        candidate=SNAP.freeze(self.row)
        candidate["approval_status"]="approved"
        candidate["status"]="approved"
        candidate["approved_content_hash"]=candidate["content_hash"]
        return candidate

    def test_legacy_approval_freezes_file_bytes_and_queue_uses_frozen_copy(self):
        previous=self.row["content_hash"]
        frozen=self.approved()
        self.assertNotEqual(frozen["content_hash"],previous)
        self.assertTrue(SNAP.verify(frozen))
        self.assertEqual(EOS.compute_content_hash(frozen),frozen["content_hash"])
        metadata=json.loads(frozen["ai_metadata_json"])
        self.assertEqual(metadata["fictional_metadata"],"preserved")
        manifest=metadata[SNAP.KEY]
        self.assertEqual(manifest["content_hash"],frozen["content_hash"])
        self.assertEqual(manifest["items"][0]["sha256"],
                         hashlib.sha256(self.original).hexdigest())
        fixed=Path(json.loads(frozen["attachments_json"])[0])
        self.assertTrue(fixed.resolve().is_relative_to(SNAP.ROOT.resolve()))
        self.assertEqual(fixed.read_bytes(),self.original)
        self.assertFalse(fixed.stat().st_mode & 0o222)
        with patch.object(EOS,"outbound_closing_errors",return_value=[]):
            payload=EOS.mcp_payload(frozen)
        self.assertEqual(payload["attachments"],[str(fixed)])
        self.assertEqual(Path(payload["attachments"][0]).read_bytes(),self.original)
        self.upload.write_bytes(b"%PDF-1.4\nOriginal upload replaced after approval")
        self.assertTrue(SNAP.verify(frozen))
        self.assertEqual(fixed.read_bytes(),self.original)
        again=SNAP.freeze(self.row)
        self.assertNotEqual(again["content_hash"],frozen["content_hash"])
        self.assertTrue(SNAP.verify({**again,"approved_content_hash":again["content_hash"]}))

    def test_postapproval_change_to_frozen_file_is_rejected(self):
        frozen=self.approved()
        fixed=Path(json.loads(frozen["attachments_json"])[0])
        os.chmod(fixed,0o600)  # simulate a privileged/local tampering event
        fixed.write_bytes(b"%PDF-1.4\nModified approved attachment")
        with self.assertRaises(SNAP.FrozenAttachmentError):
            SNAP.verify(frozen)
        with self.assertRaises(SNAP.FrozenAttachmentError):
            SNAP.freeze(self.row)  # never overwrite a stored copy

    def test_existing_approved_without_binary_manifest_fails_closed(self):
        old={**self.row,"status":"approved","approval_status":"approved",
             "approved_content_hash":self.row["content_hash"]}
        with self.assertRaises(SNAP.FrozenAttachmentError):
            SNAP.verify(old)
        after=self.approved()
        other={**after,"id":"EML-FOREIGN"}
        other["content_hash"]=EOS.compute_content_hash(other)
        other["approved_content_hash"]=other["content_hash"]
        meta=json.loads(other["ai_metadata_json"])
        meta[SNAP.KEY]["content_hash"]=other["content_hash"]
        other["ai_metadata_json"]=json.dumps(meta)
        with self.assertRaises(SNAP.FrozenAttachmentError):
            SNAP.verify(other)

    def test_bad_magic_and_symlink_are_rejected_before_freezing(self):
        self.upload.write_bytes(b"not really a PDF")
        with self.assertRaises(ValueError):
            SNAP.freeze(self.row)
        self.upload.unlink()
        target=self.root/"real.pdf"
        target.write_bytes(self.original)
        self.upload.symlink_to(target)
        with self.assertRaises(ValueError):
            SNAP.freeze(self.row)


if __name__=="__main__":
    unittest.main()
