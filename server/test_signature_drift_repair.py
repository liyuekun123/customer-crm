"""Regression coverage for CRM default-signature drift (offline SQLite only)."""
import sqlite3
import unittest
from unittest.mock import patch

import db
import luoke_business_context as LBC
import email_outbox_service as EOS
import email_signature_service as SIG


class SignatureDriftTests(unittest.TestCase):
    def setUp(self):
        self.brand = patch.object(LBC, "PUBLIC_BRAND", "lanjing")
        self.brand.start()
        self.addCleanup(self.brand.stop)
        self.company = patch.object(SIG, "COMPANY_ID", "LANJING")
        self.company.start()
        self.addCleanup(self.company.stop)
        self.logo = patch.object(SIG, "DEFAULT_LOGO_URL", SIG.LANJING_LOGO_URL)
        self.logo.start()
        self.addCleanup(self.logo.stop)
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)
        self.conn.executescript("""
            CREATE TABLE email_signature_settings(
                company_id TEXT PRIMARY KEY, signature_text TEXT, signature_html TEXT,
                show_logo INTEGER, version INTEGER, updated_at TEXT, updated_by TEXT
            );
            CREATE TABLE email_outbox(
                id TEXT PRIMARY KEY, status TEXT, approval_status TEXT,
                reply_to_inbound_id TEXT, smtp_message_id TEXT, email_mcp_msgid TEXT,
                crm_event_id TEXT, sent_at TEXT, body_text TEXT, body_html TEXT,
                content_hash TEXT, approved_content_hash TEXT, approved_at TEXT,
                approved_by TEXT, updated_at TEXT, created_at TEXT,
                to_addr TEXT, cc TEXT, subject TEXT, attachments_json TEXT,
                send_at_beijing TEXT, in_reply_to TEXT, references_json TEXT
            );
            CREATE TABLE change_log(
                entity TEXT, entity_id TEXT, field TEXT, old_value TEXT,
                new_value TEXT, actor TEXT, reason TEXT,
                worker_run_id TEXT, evidence_json TEXT, changed_at TEXT
            );
        """)
        self.custom_text = (
            "Alex Li \nQingdao Lanjing Chemical Co., Ltd.\n"
            "Email: alex@lanjingchemical.com\nWeb: www.lanjingchemical.com"
        )
        self.custom_html = SIG.render_signature_html(self.custom_text)
        self.conn.execute(
            "INSERT INTO email_signature_settings VALUES('LANJING',?,?,1,1,'2035-01-01','test')",
            (self.custom_text, self.custom_html),
        )

    def test_original_color_logo_uses_fixed_white_html_background(self):
        html = SIG.render_signature_html(self.custom_text)
        self.assertIn('bgcolor="#ffffff"', html)
        self.assertIn('background-color:#ffffff !important', html)
        self.assertIn('background-image:linear-gradient(#ffffff,#ffffff)', html)
        self.assertIn('lanjing-email-signature.png', html)
        self.assertNotIn('logo-white', html)
        self.assertIn('bgcolor="#ffffff"', LBC._LANJING_EMAIL_SIGNATURE_HTML)

    def test_html_only_background_refresh_never_rewrites_approved_drafts(self):
        self.add("APPROVED", "approved", sig=self.custom_text)
        old_markup = self.custom_html.replace(
            ' bgcolor="#ffffff"', ''
        ).replace(
            'background-color:#ffffff !important;', ''
        ).replace(
            'background-image:linear-gradient(#ffffff,#ffffff);', ''
        )
        self.conn.execute(
            "UPDATE email_signature_settings SET signature_html=? WHERE company_id='LANJING'",
            (old_markup,),
        )
        before = dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='APPROVED'"
        ).fetchone())
        result = SIG.save_settings(self.conn, self.custom_text, True,
                                   actor="test-dark-mode")
        after = dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='APPROVED'"
        ).fetchone())
        self.assertEqual(before, after)
        self.assertEqual(result["changed"], 1)
        self.assertEqual(result["version"], 2)
        self.assertEqual(result["signature_text"], self.custom_text)
        self.assertEqual(result["signature_html"], self.custom_html)
        self.assertEqual(
            self.conn.execute("SELECT field FROM change_log").fetchone()[0],
            "signature_html",
        )
        again = SIG.save_settings(self.conn, self.custom_text, True,
                                  actor="test-dark-mode")
        self.assertEqual(again["changed"], 0)

    def add(self, id, status, *, edited_html=False, sig=None):
        text_sig = sig or SIG.DEFAULT_SIGNATURE_TEXT
        html_sig = self.custom_html if sig else SIG.DEFAULT_SIGNATURE_HTML
        content = "Dear Team,\n\nCould we discuss additives?"
        plain = LBC.ensure_email_signature(content, text_sig)
        html = LBC.ensure_email_html_signature(plain, text_sig, html_sig)
        if edited_html:
            html = "<p>Custom formatting</p>" + html
        row = {
            "id": id, "to_addr": "buyer@example.com", "subject": "Additives",
            "body_text": plain, "body_html": html, "attachments_json": "[]",
            "references_json": "[]",
        }
        digest = EOS.compute_content_hash(row)
        approved = status == "approved"
        self.conn.execute("""
            INSERT INTO email_outbox(
                id,status,approval_status,body_text,body_html,
                content_hash,approved_content_hash,to_addr,subject,
                attachments_json,references_json
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
        """, (id, status, "approved" if approved else "awaiting_approval",
              plain, html, digest, digest if approved else None,
              "buyer@example.com", "Additives", "[]", "[]"))

    def test_approval_and_dispatch_consult_database_not_stale_runtime(self):
        self.add("A", "approved")
        row = dict(self.conn.execute("SELECT * FROM email_outbox WHERE id='A'").fetchone())
        with patch.object(LBC, "EMAIL_SIGNATURE_TEXT", SIG.DEFAULT_SIGNATURE_TEXT), \
             patch.object(LBC, "EMAIL_SIGNATURE_HTML", SIG.DEFAULT_SIGNATURE_HTML):
            self.assertTrue(EOS.signature_payload_consistent(row))
            self.assertFalse(EOS.signature_payload_consistent(row, self.conn))

    def test_default_signature_save_never_rewrites_threaded_or_approved_drafts(self):
        self.add("THREAD", "approved", sig=self.custom_text)
        self.add("NEW", "awaiting_approval", sig=self.custom_text)
        row = dict(self.conn.execute("SELECT * FROM email_outbox WHERE id='THREAD'").fetchone())
        quoted_text = row["body_text"] + (
            "\n\n------------------ Original Message ------------------\n"
            "To: buyer@example.com\nSubject: Earlier offer\n"
            "> Verified historical body"
        )
        quoted_html = row["body_html"] + (
            '<div class="gmail_quote"><blockquote>Verified historical body</blockquote></div>'
        )
        changed = {**row, "body_text": quoted_text, "body_html": quoted_html,
                   "in_reply_to": "<historical@lanjingchemical.com>",
                   "references_json": '["<historical@lanjingchemical.com>"]'}
        digest = EOS.compute_content_hash(changed)
        self.conn.execute("""UPDATE email_outbox SET body_text=?,body_html=?,
           in_reply_to=?,references_json=?,content_hash=?,approved_content_hash=?,
           created_at='2020-01-01 00:00:00'
           WHERE id='THREAD'""", (quoted_text, quoted_html, changed["in_reply_to"],
                                 changed["references_json"], digest, digest))
        before = [dict(r) for r in self.conn.execute("SELECT * FROM email_outbox ORDER BY id")]
        with patch.object(LBC, "EMAIL_SIGNATURE_TEXT", self.custom_text), \
             patch.object(LBC, "EMAIL_SIGNATURE_HTML", self.custom_html):
            result = SIG.save_settings(
                self.conn, self.custom_text + "\nTel: +86 123", True)
        after = [dict(r) for r in self.conn.execute("SELECT * FROM email_outbox ORDER BY id")]
        self.assertEqual(after, before)
        self.assertEqual(result["changed"], 1)
        self.assertEqual(result["drafts_updated"], 0)
        self.assertEqual(result["approvals_invalidated"], 0)
        self.assertEqual(self.conn.execute("""SELECT COUNT(*) FROM change_log
            WHERE entity='email_outbox'""").fetchone()[0], 0)
        self.assertTrue(EOS.signature_payload_consistent(
            dict(self.conn.execute("SELECT * FROM email_outbox WHERE id='THREAD'").fetchone()),
            self.conn))
        self.conn.execute("""UPDATE email_outbox SET created_at='2999-01-01 00:00:00'
              WHERE id='THREAD'""")
        self.assertFalse(EOS.signature_payload_consistent(
            dict(self.conn.execute("SELECT * FROM email_outbox WHERE id='THREAD'").fetchone()),
            self.conn))

    def test_safe_repair_invalidates_approval_only_for_pristine_old_default(self):
        self.add("A", "approved")
        self.add("B", "awaiting_approval")
        self.add("C", "sent")
        self.add("D", "awaiting_approval", edited_html=True)
        self.add("E", "awaiting_approval", sig=self.custom_text)
        dry = SIG.repair_known_stale_signature_drafts(self.conn)
        self.assertEqual(dry["ids"], ["A", "B"])
        self.assertEqual(dry["updated"], 0)
        changed = SIG.repair_known_stale_signature_drafts(self.conn, apply=True)
        self.assertEqual(changed["updated"], 2)
        for id in ("A", "B"):
            row = dict(self.conn.execute(
                "SELECT * FROM email_outbox WHERE id=?", (id,)
            ).fetchone())
            self.assertEqual(row["status"], "awaiting_approval")
            self.assertIsNone(row["approved_content_hash"])
            self.assertEqual(row["content_hash"], EOS.compute_content_hash(row))
            self.assertTrue(EOS.signature_payload_consistent(row, self.conn))
            self.assertEqual(row["body_text"].count("Best regards,"), 1)
            self.assertEqual(row["body_html"].count("Best regards,"), 1)
        self.assertEqual(
            self.conn.execute("SELECT status FROM email_outbox WHERE id='C'").fetchone()[0],
            "sent",
        )
        self.assertFalse(EOS.signature_payload_consistent(
            dict(self.conn.execute("SELECT * FROM email_outbox WHERE id='D'").fetchone()),
            self.conn,
        ))
        self.assertEqual(SIG.repair_known_stale_signature_drafts(self.conn)["eligible"], 0)

    def test_production_connection_reload_is_read_only(self):
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "fake_lanjing.db")
            disk = sqlite3.connect(path)
            disk.execute("CREATE TABLE email_signature_settings("
                         "company_id TEXT,signature_text TEXT,signature_html TEXT)")
            disk.execute("INSERT INTO email_signature_settings VALUES('LANJING',?,?)",
                         (self.custom_text, self.custom_html))
            disk.commit()
            disk.close()
            with patch.object(db, "LANJING_PRODUCTION_DB_PATH", os.path.realpath(path)), \
                 patch.object(db, "_running_test_process", return_value=False), \
                 patch.object(LBC, "EMAIL_SIGNATURE_TEXT", "stale"), \
                 patch.object(LBC, "EMAIL_SIGNATURE_HTML", "stale"):
                conn = db.get_conn(path)
                self.assertEqual(LBC.EMAIL_SIGNATURE_TEXT, self.custom_text)
                self.assertEqual(LBC.EMAIL_SIGNATURE_HTML, self.custom_html)
                self.assertFalse(conn.in_transaction)
                conn.close()


if __name__ == "__main__":
    unittest.main()
