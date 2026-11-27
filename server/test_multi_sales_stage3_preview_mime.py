"""Synthetic stage-3 preview / independent SMTP MIME equivalence.

No customer database, SMTP server, or live attachments are opened here.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException

import email_signature_service as SIGNATURE
import multi_sales_employee_smtp_worker as SMTP
import multi_sales_personal_attachments_m633 as FILES


class EmployeePreviewMimeParityTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(prefix="lanjing_stage3_synthetic_")
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)

    def _file(self, owner, name, content):
        path=self.root/owner/"1234567890abcdef"/name
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_bytes(content)
        return path

    def test_safe_media_inline_exact_bytes_office_remains_download(self):
        media={
            "sample.pdf":(b"%PDF-1.4\n%synthetic-demo", "application/pdf"),
            "sample.png":(b"\x89PNG\r\n\x1a\n"+b"synthetic-graphic-data", "image/png"),
            "sample.jpg":(b"\xff\xd8\xff"+b"synthetic-photo-data", "image/jpeg"),
        }
        with patch.object(FILES,"ROOT",self.root):
            for owner in ("usr_synthetic_iris","usr_synthetic_alex"):
                for filename,(body,mime) in media.items():
                    file=self._file(owner,filename,body)
                    result=FILES.preview(owner,str(file))
                    self.assertEqual(Path(result.path).resolve(),file.resolve())
                    self.assertEqual(file.read_bytes(),body)
                    self.assertEqual(result.media_type,mime)
                    self.assertTrue(result.headers["content-disposition"].startswith("inline;"))
                    self.assertEqual(result.headers["x-content-type-options"],"nosniff")
                    self.assertIn("sandbox",result.headers["content-security-policy"])
                office=self._file(owner,"sample.docx",b"PK\x03\x04synthetic-docx")
                attachment=FILES.preview(owner,str(office))
                self.assertEqual(attachment.media_type,"application/octet-stream")
                self.assertTrue(attachment.headers["content-disposition"].startswith("attachment;"))
            other=self._file("usr_synthetic_alex","private.pdf",b"%PDF-1.4\nAlex")
            with self.assertRaises(HTTPException) as caught:
                FILES.preview("usr_synthetic_iris",str(other))
            self.assertEqual(caught.exception.status_code,403)

    def test_personal_mime_uses_exact_frozen_plain_html_logo_and_files(self):
        for owner,name in (
            ("usr_synthetic_iris","Iris Synthetic"),
            ("usr_synthetic_alex","Alex Synthetic"),
        ):
            sender=("iris" if "iris" in owner else "alex")+"@example.test"
            account="mail_"+name.split()[0].lower()+"_synthetic"
            identity=SimpleNamespace(
                owner_user_id=owner,mailbox_account_id=account,sender=sender)
            signature=SIGNATURE.render_signature_html(
                name+"\nQingdao Lanjing Chemical",True,
                logo_url=SIGNATURE.LANJING_LOGO_URL)
            html="<div>Hello synthetic buyer,<p>Best regards,</p></div>"+signature
            plain="Hello synthetic buyer,\n\nBest regards,\n\n"+name
            path=self._file(owner,"synthetic-spec.pdf",b"%PDF-1.4\nsynthetic-attachment")
            job={
                "owner_user_id":owner,"mailbox_account_id":account,
                "sender":sender,"status":"sending",
                "attachments":json.dumps([str(path)]),
                "references_json":json.dumps(["<synthetic-parent@example.test>"]),
                "msgid":"<synthetic-send@example.test>",
                "to_addr":"buyer@example.test","cc":"copy@example.test",
                "subject":"Polymer antioxidant supply for synthetic application",
                "in_reply_to":"<synthetic-parent@example.test>",
                "body":plain,"html":html,
            }
            msg=SMTP._mime(identity,job)  # builds only; never calls SMTP
            self.assertIsInstance(msg,EmailMessage)
            self.assertEqual(str(msg["From"]),sender)
            self.assertEqual(str(msg["To"]),"buyer@example.test")
            self.assertEqual(str(msg["Cc"]),"copy@example.test")
            self.assertEqual(str(msg["In-Reply-To"]),job["in_reply_to"])
            self.assertEqual(str(msg["References"]),"<synthetic-parent@example.test>")
            plain_part=[part for part in msg.walk()
                        if part.get_content_type()=="text/plain"]
            html_part=[part for part in msg.walk()
                       if part.get_content_type()=="text/html"]
            self.assertEqual(len(plain_part),1)
            self.assertEqual(len(html_part),1)
            expected_plain=EmailMessage();expected_plain.set_content(plain)
            expected_html=EmailMessage();expected_html.set_content(html,subtype="html")
            self.assertEqual(plain_part[0].get_content(),expected_plain.get_content())
            self.assertEqual(html_part[0].get_content(),expected_html.get_content())
            self.assertIn(SIGNATURE.LANJING_LOGO_URL,html_part[0].get_content())
            attachment_parts=[part for part in msg.walk()
                              if part.get_content_disposition()=="attachment"]
            self.assertEqual(len(attachment_parts),1)
            self.assertEqual(attachment_parts[0].get_filename(),path.name)
            self.assertEqual(attachment_parts[0].get_payload(decode=True),path.read_bytes())
            # There is no unapproved inline logo/CID part or rewritten HTML.
            self.assertEqual(len([part for part in msg.walk()
                                  if part.get_content_disposition()=="inline"]),0)
            foreign={**job,"owner_user_id":"usr_wrong_sender"}
            with self.assertRaises(SMTP.SMTPWorkerRefused):
                SMTP._mime(identity,foreign)


if __name__=="__main__":
    unittest.main()
