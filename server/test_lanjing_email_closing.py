"""Regression: the HTML preview and SMTP body must both retain Best regards."""
import json
import sqlite3
import importlib.util
import sys
import types
import unittest
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import patch

import luoke_business_context as LBC
import email_outbox_service as EOS
import email_reply_builder as ERB
import lanjing_development_activation_service as ACT


class LanjingEmailClosingTests(unittest.TestCase):
    def setUp(self):
        sig = "Alex Li | Qingdao Lanjing Chemical Co., Ltd.\nEmail: alex@lanjingchemical.com"
        html = '<table role="presentation"><tr><td>Alex Li | Qingdao Lanjing Chemical Co., Ltd.</td></tr></table>'
        text_patcher = patch.object(LBC, "EMAIL_SIGNATURE_TEXT", sig)
        html_patcher = patch.object(LBC, "EMAIL_SIGNATURE_HTML", html)
        brand_patcher = patch.object(LBC, "PUBLIC_BRAND", "lanjing")
        text_patcher.start()
        html_patcher.start()
        brand_patcher.start()
        self.addCleanup(text_patcher.stop)
        self.addCleanup(html_patcher.stop)
        self.addCleanup(brand_patcher.stop)

    def test_plain_and_html_keep_exactly_one_closing(self):
        authored = "Dear Buyer,\n\nCould we discuss polymer additives?\n\nBest regards,"
        text = LBC.ensure_email_signature(authored)
        html = LBC.ensure_email_html_signature(text)
        self.assertEqual(text.count("Best regards,"), 1)
        self.assertEqual(html.count("Best regards,"), 1)
        self.assertLess(html.index("Best regards,"), html.index('<table role="presentation">'))

    def test_repeated_render_or_edit_never_adds_duplicate_signoff(self):
        authored = "Dear Buyer,\n\nCould we discuss polymer additives?\n\nBest regards,"
        text = LBC.ensure_email_signature(authored)
        self.assertEqual(text, LBC.ensure_email_signature(text))
        self.assertEqual(LBC.ensure_email_html_signature(text), LBC.ensure_email_html_signature(authored))
        self.assertEqual(LBC.ensure_email_html_signature(text).count("Best regards,"), 1)

    def test_quote_without_original_signoff_now_has_one_in_both_parts(self):
        text = LBC.ensure_email_signature("Dear Buyer,\n\nThank you for your inquiry.")
        html = LBC.ensure_email_html_signature(text)
        self.assertEqual(text.count("Best regards,"), 1)
        self.assertEqual(html.count("Best regards,"), 1)
        self.assertLess(text.index("Best regards,"), text.index("Alex Li |"))
        self.assertEqual(EOS.outbound_closing_errors({"body_text":text,"body_html":html}), [])

    def test_luoke_not_automatically_modified_by_lanjing_rule(self):
        with patch.object(LBC, "PUBLIC_BRAND", "luoke"):
            self.assertNotIn("Best regards,", LBC.ensure_email_signature("Hello customer."))

    def test_quote_reply_must_not_count_customer_signoff(self):
        inbound = {
            "body_text":"Hello Alex, quote requested.\n\nBest regards, Buyer",
            "body_html":"<div>Hello Alex, quote requested.</div><div>Best regards, Buyer</div>",
            "from_addr":"buyer@example.com","from_name":"Buyer",
            "to_json":'["alex@lanjingchemical.com"]',
            "subject":"AO-168 request","received_at_bj":"2026-10-21 09:00:00"
        }
        quoted_text = ERB.build_reply_body("Dear Buyer,\n\nPlease find the quotation attached.", inbound)
        quoted_html = ERB.build_reply_html("Dear Buyer,\n\nPlease find the quotation attached.", inbound)
        self.assertTrue(ERB.has_visible_reply_quote(quoted_text,quoted_html))
        self.assertEqual(EOS.outbound_closing_errors({"body_text":quoted_text,"body_html":quoted_html}), [])
        own_plain = quoted_text.split("------------------ Original Message ------------------")[0]
        own_html = quoted_html.split("<blockquote")[0]
        self.assertEqual(own_plain.count("Best regards,"),1)
        self.assertEqual(own_html.count("Best regards,"),1)
        self.assertEqual(quoted_html.count("Best regards, Buyer"),1)

    def test_customer_quoted_signoff_does_not_satisfy_send_gate(self):
        text = "Dear Buyer,\n\nQuote: USD 3/kg\n\n" + LBC.EMAIL_SIGNATURE_TEXT
        text += "\n\n------------------ Original Message ------------------\n> Best regards, Buyer"
        html = "Dear Buyer,<br><br>Quote: USD 3/kg<br><br>"+LBC.EMAIL_SIGNATURE_HTML
        html += "<blockquote>Best regards, Buyer</blockquote>"
        errors=EOS.outbound_closing_errors({"body_text":text,"body_html":html})
        self.assertEqual(len(errors),2)
        with self.assertRaisesRegex(ValueError, "SMTP payload blocked"):
            EOS.mcp_payload({
                "id":"EML-OLD-QUOTE", "to_addr":"buyer@example.com",
                "subject":"AO-168 offer","body_text":text,"body_html":html,
                "attachments_json":"[]"
            })

    def test_reply_is_idempotent_even_if_saved_full_body_reedited(self):
        parent = {
            "body_text":"Can you quote AO-168?\n\nBest regards, Purchaser",
            "body_html":"<div>Can you quote AO-168?</div><div>Best regards, Purchaser</div>",
            "from_addr":"purchasing@example.com","subject":"AO-168",
            "received_at_bj":"2026-10-21 10:00:00",
        }
        plain=ERB.build_reply_body("Dear team,\n\nUSD 3/kg FOB Qingdao.",parent)
        editable=ERB.editable_reply_text(plain)
        regenerated=ERB.build_reply_body(editable,parent)
        preview=ERB.build_reply_html(editable,parent)
        self.assertEqual(regenerated.count("\nBest regards,\n"),1)
        self.assertEqual(EOS.outbound_closing_errors({"body_text":regenerated,"body_html":preview}),[])

    def test_approved_mcp_payload_matches_actual_mime_parts_offline(self):
        """Use the *production mailer's* real MIME builder without SMTP/network."""
        text = LBC.ensure_email_signature("Dear Buyer,\n\nFOB Qingdao AO-168: USD 3.05/kg")
        html = LBC.ensure_email_html_signature(text)
        row={"id":"EML-QA-LOCAL", "content_hash":"test-approved-hash",
             "to_addr":"alex@lanjingchemical.com","cc":"","subject":"Quote review QA",
             "body_text":text,"body_html":html,"attachments_json":"[]"}
        self.assertEqual(EOS.outbound_closing_errors(row),[])
        payload=EOS.mcp_payload(row)
        self.assertEqual(payload["body"],text)
        self.assertEqual(payload["html"],html)
        path=Path(__file__).resolve().parents[2]/"luoke-email-mcp"/"build.py"
        self.assertTrue(path.is_file(),"real Email MCP MIME builder not found")
        fake_config=types.ModuleType("config")
        fake_config.MAIL_USER="alex@lanjingchemical.com"
        spec=importlib.util.spec_from_file_location("lanjing_production_mime_qa",path)
        builder=importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules,{"config":fake_config}):
            spec.loader.exec_module(builder)
        mime=builder.build_msg(
            payload["to"],payload["subject"],payload["body"],
            html=payload["html"],attachments=payload["attachments"],
        )
        wire=mime.as_bytes()
        parsed=BytesParser(policy=policy.default).parsebytes(wire)
        plain=parsed.get_body(preferencelist=("plain",)).get_content()
        rendered=parsed.get_body(preferencelist=("html",)).get_content()
        self.assertEqual(plain.count("Best regards,"),1)
        self.assertEqual(rendered.count("Best regards,"),1)
        self.assertIn("Alex Li",rendered)
        self.assertLess(rendered.index("Best regards,"),rendered.index("<table"))

    def test_still_removes_old_personal_signature(self):
        body = "Hello.\n\nBest regards,\nOld Person\nOld Company"
        text = LBC.ensure_email_signature(body)
        html = LBC.ensure_email_html_signature(body)
        self.assertNotIn("Old Person", text)
        self.assertNotIn("Old Person", html)
        self.assertEqual(text.count("Alex Li | Qingdao Lanjing"), 1)

    def test_custom_signature_in_settings_is_idempotent(self):
        custom = "Alex Li | Qingdao Lanjing Chemical Co., Ltd.\nTel: +86 13153268158"
        authored = "Hello.\n\nBest regards,"
        text = LBC.ensure_email_signature(authored, custom)
        html = LBC.ensure_email_html_signature(text, custom, "<table>Custom Logo</table>")
        self.assertEqual(text.count("Best regards,"), 1)
        self.assertEqual(html.count("Best regards,"), 1)
        self.assertIn("<table>Custom Logo</table>", html)

    def test_repair_only_unapproved_lanjing_html_and_rebind_hash(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        self.addCleanup(conn.close)
        conn.executescript("""
            CREATE TABLE email_signature_settings(
                company_id TEXT PRIMARY KEY,
                signature_text TEXT,signature_html TEXT
            );
            CREATE TABLE email_outbox(
                id TEXT PRIMARY KEY,status TEXT,approval_status TEXT,
                body_text TEXT,body_html TEXT,content_hash TEXT,
                ai_metadata_json TEXT,approved_content_hash TEXT,
                approved_at TEXT,approved_by TEXT,updated_at TEXT
            );
        """)
        conn.execute(
            "INSERT INTO email_signature_settings VALUES('LANJING',?,?)",
            (LBC.EMAIL_SIGNATURE_TEXT,LBC.EMAIL_SIGNATURE_HTML)
        )
        content = "Dear Buyer,\n\nCan we discuss additives?\n\nBest regards,\n\n" + LBC.EMAIL_SIGNATURE_TEXT
        wrong = "Dear Buyer,<br><br>Can we discuss additives?<br><br>" + LBC.EMAIL_SIGNATURE_HTML
        for id,status,workflow in (
            ("EML-1","awaiting_approval",ACT.VERSION),
            ("EML-2","sent",ACT.VERSION),
            ("EML-3","awaiting_approval","unrelated_workflow"),
        ):
            row={"body_text":content,"body_html":wrong}
            conn.execute("""INSERT INTO email_outbox
                 (id,status,approval_status,body_text,body_html,content_hash,
                  ai_metadata_json,updated_at)
                 VALUES(?,?,?,?,?,?,?,?)""",(
                 id,status,"awaiting_approval",content,wrong,
                 EOS.compute_content_hash(row),json.dumps({"workflow":workflow}),
                 "2026-10-22 09:00:00"
            ))
        conn.commit()
        with (patch.object(ACT.FIRST,"_scope"),
              patch("services.log_change"),
              patch.object(LBC,"PUBLIC_BRAND","lanjing")):
            preview=ACT.repair_pending_development_closings(conn,apply=False)
            self.assertEqual(preview["candidates"],1)
            self.assertEqual(preview["updated"],0)
            completed=ACT.repair_pending_development_closings(conn,apply=True)
            self.assertEqual(completed["updated"],1)
            self.assertEqual(ACT.repair_pending_development_closings(conn,apply=True)["updated"],0)
        for item in conn.execute("SELECT * FROM email_outbox ORDER BY id"):
            row=dict(item)
            self.assertEqual(row["content_hash"],EOS.compute_content_hash(row))
            if row["id"] == "EML-1":
                self.assertEqual(row["body_html"].count("Best regards,"),1)
                self.assertEqual(row["approval_status"],"awaiting_approval")
                self.assertIsNone(row["approved_content_hash"])
            else:
                self.assertNotIn("Best regards,",row["body_html"])


if __name__ == "__main__":
    unittest.main()
