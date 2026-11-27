"""Time-only tracking hash changes retain frozen HTML and require reapproval."""
import sqlite3
import unittest

import email_engagement_service as ENG
import email_outbox_service as OUTBOX


class EngagementTimeOnlyTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript("""
            CREATE TABLE customers(id TEXT PRIMARY KEY);
            CREATE TABLE contacts(id TEXT PRIMARY KEY);
            CREATE TABLE email_outbox(id TEXT PRIMARY KEY);
            CREATE TABLE change_log(entity TEXT,entity_id TEXT,field TEXT,
               old_value TEXT,new_value TEXT,actor TEXT,reason TEXT,
               worker_run_id TEXT,evidence_json TEXT,changed_at TEXT);
            INSERT INTO customers VALUES('CUS-TEST');
            INSERT INTO contacts VALUES('CON-TEST');
            INSERT INTO email_outbox VALUES('EML-TEST');
        """)
        ENG.migrate_empty_schema(self.conn)
        self.before = {
            "id": "EML-TEST", "customer_id": "CUS-TEST",
            "contact_id": "CON-TEST", "sales_owner_user_id": "usr_alex",
            "to_addr": "owner@example.test", "subject": "Owner-controlled test",
            "body_text": "Hello, test.", "body_html": "<p>Hello, test.</p>",
            "status": "awaiting_approval", "approval_status": "awaiting_approval",
            "send_at_beijing": "2026-11-17 15:20:00",
            "attachments_json": "[]", "references_json": "[]",
            "smtp_message_id": None, "sent_at": None,
        }
        old_hash = OUTBOX.compute_content_hash(self.before)
        self.before["content_hash"] = old_hash
        self.conn.execute(
            """INSERT INTO email_engagement_manifests
               (email_id,customer_id,contact_id,sender_user_id,rendered_hash,
                policy_version,created_at_utc)
               VALUES (?,?,?,?,?,?,?)""",
            ("EML-TEST", "CUS-TEST", "CON-TEST", "usr_alex",
             old_hash, "opt-in-v1", ENG.utc_now()))

    def tearDown(self):
        self.conn.close()

    def _after(self, **changes):
        data = {**self.before, **changes}
        data["content_hash"] = OUTBOX.compute_content_hash(data)
        return data

    def _manifest_hash(self):
        return self.conn.execute(
            "SELECT rendered_hash FROM email_engagement_manifests"
        ).fetchone()[0]

    def test_normal_time_edit_rebinds_only_manifest_and_does_not_approve(self):
        updated = self._after(send_at_beijing="2026-11-17 16:00:00")
        self.assertTrue(ENG.rebind_on_schedule_edit(
            self.conn, self.before, updated, "usr_alex"))
        self.assertEqual(self._manifest_hash(), updated["content_hash"])
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM change_log").fetchone()[0], 1)
        self.assertEqual(self.before["status"], "awaiting_approval")

    def test_content_or_recipient_change_cannot_silently_rebind(self):
        for update in (
            self._after(send_at_beijing="2026-11-17 16:00:00",
                        body_html="<p>Changed!</p>"),
            self._after(send_at_beijing="2026-11-17 16:00:00",
                        to_addr="other@example.test"),
            self._after(subject="Changed!"),
        ):
            with self.subTest(update=update["subject"]):
                self.assertFalse(ENG.rebind_on_schedule_edit(
                    self.conn, self.before, update, "usr_alex"))
                self.assertEqual(self._manifest_hash(),
                                 self.before["content_hash"])

    def test_old_audited_time_edit_repaired_on_human_approval(self):
        current = self._after(send_at_beijing="2026-11-17 14:45:00")
        self.conn.execute(
            """INSERT INTO change_log(entity,entity_id,field,old_value,new_value)
               VALUES('email_outbox','EML-TEST','send_at_beijing',?,?)""",
            (self.before["send_at_beijing"], current["send_at_beijing"]))
        self.assertTrue(ENG.schedule_only_repairable(self.conn, current))
        self.assertTrue(ENG.repair_verified_schedule_edit(
            self.conn, current, "usr_alex"))
        self.assertEqual(self._manifest_hash(), current["content_hash"])
        ENG.require_consistent(self.conn, current)
        self.assertFalse(ENG.schedule_only_repairable(self.conn, current))

    def test_missing_audit_or_changed_html_stays_blocked(self):
        changed = self._after(send_at_beijing="2026-11-17 14:45:00")
        self.assertFalse(ENG.schedule_only_repairable(self.conn, changed))
        self.conn.execute(
            """INSERT INTO change_log(entity,entity_id,field,old_value,new_value)
               VALUES('email_outbox','EML-TEST','send_at_beijing',?,?)""",
            (self.before["send_at_beijing"], changed["send_at_beijing"]))
        changed["body_html"] = "<p>Maliciously changed</p>"
        changed["content_hash"] = OUTBOX.compute_content_hash(changed)
        self.assertFalse(ENG.schedule_only_repairable(self.conn, changed))
        self.assertFalse(ENG.repair_verified_schedule_edit(
            self.conn, changed, "usr_alex"))


if __name__ == "__main__":
    unittest.main()
