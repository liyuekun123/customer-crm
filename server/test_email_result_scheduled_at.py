import sqlite3
import unittest
from pathlib import Path

import email_outbox_service as EOS
import email_result_service as ERS


class EmailResultScheduledAtTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(Path("schema.sql").read_text())
        self.conn.execute(
            "INSERT INTO customers(id,name,status,created_at,updated_at) VALUES(?,?,?,?,?)",
            ("CUS-T1", "Test Customer", "待审批", "2026-09-27 20:00:00", "2026-09-27 20:00:00"),
        )

    def tearDown(self):
        self.conn.close()

    def _insert_outbox(self, *, email_id="EML-T1", scheduled_at=None):
        row = {
            "to_addr": "buyer@example.com",
            "cc": "",
            "subject": "Test",
            "body_text": "Body",
            "body_html": "",
            "attachments_json": "[]",
            "send_at_beijing": "2026-09-28 10:00",
            "reply_to_inbound_id": "",
            "in_reply_to": "",
            "references_json": "[]",
        }
        content_hash = EOS.compute_content_hash(row)
        self.conn.execute(
            """INSERT INTO email_outbox(
                   id,customer_id,to_addr,cc,subject,body_text,body_html,
                   attachments_json,send_at_beijing,status,approval_status,
                   content_hash,approved_content_hash,email_mcp_msgid,
                   scheduled_at,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                email_id, "CUS-T1", row["to_addr"], row["cc"], row["subject"],
                row["body_text"], row["body_html"], row["attachments_json"],
                row["send_at_beijing"], "scheduled", "approved",
                content_hash, content_hash, "job-1", scheduled_at,
                "2026-09-27 20:00:00", "2026-09-27 20:00:00",
            ),
        )
        return content_hash

    def test_sent_email_advances_legacy_pending_status(self):
        self.assertEqual(ERS._email_status_after_send(self.conn, "CUS-T1"), "已发邮件")
        self.conn.execute("UPDATE customers SET status='待开发' WHERE id='CUS-T1'")
        self.assertEqual(ERS._email_status_after_send(self.conn, "CUS-T1"), "已发邮件")

    def test_pending_durable_job_backfills_missing_scheduled_at(self):
        content_hash = self._insert_outbox()
        result = ERS.apply_email_result(
            self.conn,
            "EML-T1",
            {
                "external_id": "EML-T1",
                "msgid": "job-1",
                "request_hash": content_hash,
                "status": "pending",
            },
        )
        row = self.conn.execute(
            "SELECT status,scheduled_at FROM email_outbox WHERE id='EML-T1'"
        ).fetchone()
        self.assertEqual(result["status"], "scheduled")
        self.assertEqual(row["status"], "scheduled")
        self.assertTrue(row["scheduled_at"])
        log = self.conn.execute(
            """SELECT old_value,new_value FROM change_log
               WHERE entity='email_outbox' AND entity_id='EML-T1' AND field='scheduled_at'"""
        ).fetchone()
        self.assertIsNotNone(log)
        self.assertEqual(log["old_value"], None)
        self.assertEqual(log["new_value"], row["scheduled_at"])

    def test_existing_scheduled_at_is_preserved(self):
        content_hash = self._insert_outbox(scheduled_at="2026-09-27 19:30:00")
        ERS.apply_email_result(
            self.conn,
            "EML-T1",
            {
                "external_id": "EML-T1",
                "msgid": "job-1",
                "request_hash": content_hash,
                "status": "scheduled",
            },
        )
        row = self.conn.execute(
            "SELECT scheduled_at FROM email_outbox WHERE id='EML-T1'"
        ).fetchone()
        self.assertEqual(row["scheduled_at"], "2026-09-27 19:30:00")
        count = self.conn.execute(
            """SELECT count(*) n FROM change_log
               WHERE entity='email_outbox' AND entity_id='EML-T1' AND field='scheduled_at'"""
        ).fetchone()["n"]
        self.assertEqual(count, 0)


if __name__ == "__main__":
    unittest.main()
