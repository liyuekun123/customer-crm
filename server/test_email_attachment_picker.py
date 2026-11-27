"""Browser attachment chooser tests; no real customer draft or SMTP changes."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

import email_upload_service as UPLOAD
import email_attachment_service as ATTACHMENTS
import router_email


class EmailAttachmentPickerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name)
        self.patches = (
            patch.object(UPLOAD, "UPLOAD_DIR", self.folder),
            patch.object(UPLOAD, "active_company", return_value="LANJING"),
            patch.object(UPLOAD, "selected_db", return_value=UPLOAD.LANJING_DB),
        )
        for item in self.patches:
            item.start()
        app = FastAPI()
        app.include_router(router_email.router)
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def upload(self, filename, body, *, content_type="application/octet-stream"):
        return self.client.post(
            "/api/email-attachments/upload",
            content=body,
            headers={"X-Filename": filename, "Content-Type": content_type},
        )

    def test_valid_pdf_stages_without_approving_or_sending(self):
        result = self.upload("AO-168_COA.pdf", b"%PDF-1.7\n1 0 obj\nendobj").json()
        self.assertTrue(result["ok"])
        self.assertEqual(result["name"], "AO-168_COA.pdf")
        path = Path(result["path"])
        self.assertTrue(path.is_relative_to(self.folder))
        self.assertEqual(path.name, "AO-168_COA.pdf")
        self.assertEqual(path.read_bytes(), b"%PDF-1.7\n1 0 obj\nendobj")
        details = ATTACHMENTS.audit({
            "subject": "Quotation", "body_text": "COA attached",
            "attachments": [str(path)],
        })
        self.assertEqual(details["details"][0]["exists"], True)
        self.assertEqual(details["details"][0]["size_bytes"], len(path.read_bytes()))

    def test_multiple_uploads_are_independent_and_unicode_names_preserved(self):
        from urllib.parse import quote
        a = self.upload(quote("抗氧剂 COA.pdf"), b"%PDF-1.7\n123").json()
        b = self.upload(quote("TDS.pdf"), b"%PDF-1.7\n456").json()
        self.assertNotEqual(a["path"], b["path"])
        self.assertEqual(a["name"], "抗氧剂 COA.pdf")
        self.assertEqual(Path(a["path"]).name, "抗氧剂 COA.pdf")

    def test_disallowed_extensions_invalid_magic_and_empty_are_rejected(self):
        for name, body, status in (
            ("../secret.pdf", b"%PDF-1.7", 400),
            ("bad.exe", b"binary", 400),
            ("bad.pdf", b"not-a-pdf", 400),
            ("empty.pdf", b"", 400),
            ("bad.docx", b"no zip header", 400),
        ):
            with self.subTest(name=name):
                self.assertEqual(self.upload(name, body).status_code, status)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_not_accessible_from_legacy_or_wrong_database(self):
        with patch.object(UPLOAD, "active_company", return_value="LUOKE"):
            self.assertEqual(self.upload("doc.pdf", b"%PDF-1.7").status_code, 403)
        with patch.object(UPLOAD, "selected_db", return_value=UPLOAD.LANJING_DB.parent / "luoke_crm.db"):
            self.assertEqual(self.upload("doc.pdf", b"%PDF-1.7").status_code, 403)

    def test_max_size_and_content_type_are_enforced(self):
        with patch.object(UPLOAD, "MAX_FILE_BYTES", 32):
            self.assertEqual(self.upload("big.pdf", b"%PDF-1.7" + b"x" * 30).status_code, 413)
        self.assertEqual(self.upload("doc.pdf", b"%PDF-1.7", content_type="application/json").status_code, 415)
        self.assertEqual(list(self.folder.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
