"""Offline: recover only real, audited, sent-parent quote; never send or approve."""
from __future__ import annotations

import sqlite3
import unittest

import email_outbox_service as EOS
import email_reply_builder as REPLY
import email_signature_service as SIGNATURE
import multi_sales_mailbox as MAILBOX
import multi_sales_sent_parent_proof as PARENT
import signature_thread_corruption_repair as REPAIR
from test_step6_schedule_sent_parent import ScheduledPersonalAndOutboundParentTests


class SignatureThreadCorruptionRecoveryTests(unittest.TestCase):
    def setUp(self):
        fixture = ScheduledPersonalAndOutboundParentTests(
            "test_prepared_scheduled_mail_binds_live_signature_db_no_500")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture = fixture
        self.conn: sqlite3.Connection = fixture.conn
        self.fixture.prepare_fake_sent_parent()
        original = dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-FAKE'").fetchone())
        body = REPLY.editable_reply_text(original["body_text"])
        html = original["body_html"].split('<div class="gmail_quote">', 1)[0]
        damaged = {**original, "body_text": body, "body_html": html}
        digest = EOS.compute_content_hash(damaged)
        self.conn.execute("""UPDATE email_outbox
            SET body_text=?,body_html=?,content_hash=?,updated_at=?,
                approval_status='awaiting_approval',approved_content_hash=NULL
            WHERE id='EML-FAKE'""", (
                body, html, digest, REPAIR.SIGNATURE_EVENT))
        self.conn.execute("""INSERT INTO change_log(
            entity,entity_id,field,old_value,new_value,actor,reason,changed_at)
            VALUES('email_outbox','EML-FAKE','signature','old','new','web',
                   'global signature damaged quote',?)""",
            (REPAIR.SIGNATURE_EVENT,))
        self.conn.commit()

    def _row(self):
        return dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-FAKE'").fetchone())

    def test_dry_run_proves_parent_without_mutating_anything(self):
        before = self._row()
        plan = REPAIR.recover(self.conn)
        self.assertEqual(plan["audited"], 1)
        self.assertEqual(plan["restorable"], 1)
        self.assertEqual(plan["updated"], 0)
        self.assertEqual(plan["items"][0]["parent_id"], "EML-OLD-FAKE")
        self.assertEqual(before, self._row())

    def test_explicit_repair_keeps_original_signature_headers_and_review_state(self):
        old = self._row()
        self.assertIsNone(PARENT.exact_parent(self.conn, old))
        result = REPAIR.recover(self.conn, apply=True)
        self.assertEqual(result["updated"], 1)
        new = self._row()
        self.assertEqual(PARENT.exact_parent(self.conn, new)["id"], "EML-OLD-FAKE")
        self.assertTrue(new["body_text"].startswith(old["body_text"]))
        self.assertTrue(new["body_html"].startswith(old["body_html"]))
        self.assertIn("To: buyer@example.test", new["body_text"])
        for key in ("subject", "to_addr", "in_reply_to", "references_json",
                    "mailbox_account_id", "status", "approval_status",
                    "approved_content_hash", "sent_at", "smtp_message_id",
                    "email_mcp_msgid", "send_at_beijing"):
            self.assertEqual(new[key], old[key], key)
        self.assertEqual(new["content_hash"], EOS.compute_content_hash(new))
        self.assertEqual(REPAIR.recover(self.conn)["restorable"], 0)
        self.assertFalse(result["sent"])
        self.assertFalse(result["approved"])

    def test_parent_identity_drift_never_qualifies_for_repair(self):
        self.conn.execute("""UPDATE email_outbox
            SET to_addr='other@example.test' WHERE id='EML-FAKE'""")
        drifted = self._row()
        self.conn.execute("UPDATE email_outbox SET content_hash=? WHERE id='EML-FAKE'",
                          (EOS.compute_content_hash(drifted),))
        result = REPAIR.recover(self.conn)
        self.assertEqual(result["restorable"], 0)
        self.assertEqual(result["items"][0]["result"], "original_parent_proof_failed")

    def test_no_exact_audit_event_never_qualifies(self):
        self.conn.execute("""UPDATE change_log SET changed_at='2035-12-01'
             WHERE entity_id='EML-FAKE' AND field='signature'""")
        self.assertEqual(REPAIR.recover(self.conn)["audited"], 0)

    def test_full_event_recovers_personal_signature_and_real_outbound_quote(self):
        # Use a second, completely synthetic mailbox that has passed the
        # normal personal-signature migration and historical parent proof.
        fixture = ScheduledPersonalAndOutboundParentTests(
            "test_verified_outbound_followup_can_approve_then_prepare_no_send")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.prepare_fake_sent_parent()
        approved = fixture.approved()
        conn = fixture.conn
        personal = MAILBOX.signature_snapshot(conn, approved["mailbox_account_id"])
        current = conn.execute("""SELECT * FROM email_signature_settings
            WHERE company_id='LANJING'""").fetchone()
        global_text = current["signature_text"] + "\nNew default only"
        global_html = SIGNATURE.render_signature_html(global_text, bool(current["show_logo"]))
        conn.execute("""UPDATE email_signature_settings
            SET signature_text=?,signature_html=? WHERE company_id='LANJING'""",
            (global_text, global_html))
        conn.execute("""INSERT INTO change_log(
            entity,entity_id,field,old_value,new_value,actor,reason,changed_at)
            VALUES('email_signature_settings','LANJING','signature_text',
                   ?,?,'web','test global change',?)""",
            (current["signature_text"], global_text, REPAIR.SIGNATURE_EVENT))
        text_before = REPLY.editable_reply_text(approved["body_text"])
        html_before = approved["body_html"].split('<div class="gmail_quote">', 1)[0]
        damaged_text = text_before.replace(personal["signature_text"], global_text)
        damaged_html = html_before.replace(personal["signature_html"], global_html)
        bad = {**approved, "body_text": damaged_text, "body_html": damaged_html}
        digest = EOS.compute_content_hash(bad)
        conn.execute("""UPDATE email_outbox SET body_text=?,body_html=?,
            content_hash=?,status='awaiting_approval',
            approval_status='awaiting_approval',approved_content_hash=NULL,
            updated_at=? WHERE id='EML-FAKE'""", (
                damaged_text, damaged_html, digest, REPAIR.SIGNATURE_EVENT))
        conn.execute("""INSERT INTO change_log(
            entity,entity_id,field,old_value,new_value,actor,reason,changed_at)
            VALUES('email_outbox','EML-FAKE','signature',
                   ?,?,'web','test signature rewrite',?)""",
            (current["signature_text"], global_text, REPAIR.SIGNATURE_EVENT))
        conn.commit()
        before = dict(conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-FAKE'").fetchone())
        dry = REPAIR.recover_all(conn)
        self.assertEqual(dry["audited"], 1)
        self.assertEqual(dry["restorable"], 1)
        self.assertEqual(dry["thread_quotes"], 1)
        self.assertEqual(before, dict(conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-FAKE'").fetchone()))
        fixed = REPAIR.recover_all(conn, apply=True)
        self.assertEqual(fixed["updated"], 1)
        after = dict(conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-FAKE'").fetchone())
        self.assertEqual(PARENT.exact_parent(conn, after)["id"], "EML-OLD-FAKE")
        self.assertEqual(after["content_hash"], EOS.compute_content_hash(after))
        self.assertIn(personal["signature_text"], after["body_text"])
        self.assertIn(personal["signature_html"], after["body_html"])
        self.assertNotIn(global_text, after["body_text"])
        for key in ("in_reply_to", "references_json", "mailbox_account_id",
                    "signature_snapshot_hash", "to_addr", "subject", "contact_id",
                    "approval_status", "approved_content_hash", "scheduled_at"):
            self.assertEqual(after[key], before[key], key)
        self.assertFalse(fixed["sent"])
        self.assertFalse(fixed["approved"])


if __name__ == "__main__":
    unittest.main()
