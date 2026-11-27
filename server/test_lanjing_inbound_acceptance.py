"""Real isolated SQLite tests for Lanjing mailbox preview and intake boundaries."""
import hashlib
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import db
import email_ingest_preview as PREVIEW
import email_reply_sync as REPLIES
import email_bounce_sync as BOUNCES
import email_mcp_client as EMC
import lanjing_initial_outreach_service as FIRST
import luoke_business_context as LBC


class LanjingInboundAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "lanjing_crm.db"
        with self.open_conn() as conn:
            db.init_db(conn)
            conn.executescript("""
                CREATE TABLE lanjing_company_configuration(company_id TEXT,sender_email TEXT);
                INSERT INTO lanjing_company_configuration VALUES('LANJING','alex@lanjingchemical.com');
                INSERT INTO customers(id,name,domain,country,status) VALUES('CUS-1','Example','example.test','India','待开发');
                INSERT INTO contacts(id,customer_id,name,email,source)
                  VALUES('CON-1','CUS-1','Buyer','buyer@example.test','Official fixture');
            """)
        self.env = patch.dict(os.environ, {"CRM_ACTIVE_COMPANY": "LANJING", "CRM_OUTBOUND_BRAND": "lanjing",
                                           "CRM_LANJING_PRODUCTION_READY": "0"})
        self.env.start(); self.addCleanup(self.env.stop)
        self.patch(LBC, "PUBLIC_BRAND", "lanjing")
        for module in (PREVIEW, REPLIES, BOUNCES):
            self.patch(module, "get_conn", side_effect=self.open_conn)
        self.patch(REPLIES, "_SCOPE", "replies:INBOX:alex@lanjingchemical.com")
        self.patch(BOUNCES, "_SCOPE", "bounces:INBOX:alex@lanjingchemical.com")
        self.bootstrap = self.patch(EMC, "imap_bootstrap", return_value={"uidvalidity": "V1", "after_uid": 0})
        self.reply_scan = self.patch(EMC, "reply_scan", return_value=self.scan([]))
        self.bounce_scan = self.patch(EMC, "bounce_scan", return_value=self.scan([]))
        self.referral = self.patch(REPLIES.RFS, "process_customer_referral")
        self.send = self.patch(EMC, "send_now")
        self.cancel = self.patch(EMC, "cancel")

    def patch(self, target, attr, *args, **kwargs):
        p = patch.object(target, attr, *args, **kwargs)
        result = p.start(); self.addCleanup(p.stop)
        return result

    def open_conn(self):
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @staticmethod
    def scan(records, validity="V1", **extra):
        return {"ok": True, "records": records, "uidvalidity": validity, **extra}

    @staticmethod
    def reply(uid="1", message_id="<new-inquiry@example.test>", **extra):
        return {"uid": uid, "kind": "reply", "message_id": message_id,
                "from_addr": "buyer@example.test", "subject": "A new inquiry",
                "body_text": "Please share AO-168 information.", "to": ["alex@lanjingchemical.com"],
                "received_at_bj": "2026-10-20 10:00:00", **extra}

    def cursor(self, module, uid=0, validity="V1"):
        with self.open_conn() as conn:
            conn.execute("INSERT INTO email_sync_state(scope,folder,uidvalidity,last_uid) VALUES(?,?,?,?)",
                         (module._SCOPE, "INBOX", validity, uid))

    def state(self, module):
        with self.open_conn() as conn:
            row = conn.execute("SELECT * FROM email_sync_state WHERE scope=?", (module._SCOPE,)).fetchone()
            return dict(row) if row else None

    def count(self, table):
        with self.open_conn() as conn:
            return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]

    def test_reply_preview_is_byte_for_byte_readonly(self):
        self.reply_scan.return_value = self.scan([self.reply()])
        before = hashlib.sha256(self.path.read_bytes()).hexdigest()
        with patch.object(PREVIEW.REPLIES, "ingest_reply", side_effect=AssertionError("preview must not ingest")):
            result = PREVIEW.preview("replies")
        self.assertEqual(result["items"][0]["match_status"], "applied")
        self.assertEqual(before, hashlib.sha256(self.path.read_bytes()).hexdigest())
        self.assertFalse(result["data_written"])
        self.assertFalse(result["cursor_advanced"])
        self.assertIsNone(self.state(REPLIES))
        self.assertEqual(self.count("events"), 0)
        self.send.assert_not_called(); self.cancel.assert_not_called(); self.referral.assert_not_called()

    def test_unknown_sender_preview_does_not_become_customer_progress(self):
        self.reply_scan.return_value = self.scan([self.reply(from_addr="welcome@provider.test")])
        result = PREVIEW.preview("replies")
        self.assertEqual(result["counts"], {"unmatched": 1})
        self.assertEqual(self.count("email_inbound"), 0)
        self.assertEqual(self.count("tasks"), 0)

    def test_mailbox_only_never_matches_even_known_contact_or_creates_ai_work(self):
        self.reply_scan.return_value = self.scan([self.reply(kind="mailbox_only", reason="system_sender")])
        result = REPLIES.sync_once()
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['mailbox_only'], 1)
        self.assertEqual(self.count('email_inbound'), 1)
        self.assertEqual(self.count('events'), 0)
        self.assertEqual(self.count('tasks'), 0)
        self.assertEqual(self.count('email_outbox'), 0)
        with self.open_conn() as conn:
            row = conn.execute('SELECT kind,match_status,customer_id FROM email_inbound').fetchone()
            self.assertEqual(tuple(row), ('mailbox_only','mailbox_only',None))
        self.referral.assert_not_called(); self.send.assert_not_called()

    def test_preview_stops_before_later_uid_when_earlier_read_failed(self):
        self.reply_scan.return_value = self.scan([self.reply("2"), {"uid": "1", "kind": "error", "error": "read failed"}])
        result = PREVIEW.preview("replies")
        self.assertFalse(result["ok"])
        self.assertEqual([x["uid"] for x in result["items"]], ["1"])
        self.assertEqual(result["items"][0]["error"], "read failed")
        self.assertEqual(self.count("email_sync_state"), 0)

    def test_real_reply_intake_is_not_an_outbound_first_touch(self):
        self.reply_scan.return_value = self.scan([self.reply()])
        result = REPLIES.sync_once()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["applied"], 1)
        self.assertEqual(result["referrals_deferred"], 1)
        with self.open_conn() as conn:
            customer = conn.execute("SELECT status,first_touch_at FROM customers").fetchone()
            self.assertEqual(customer["status"], "已回复")
            self.assertIsNone(customer["first_touch_at"])
            self.assertFalse(FIRST._has_touch(conn, "CUS-1"))
            self.assertTrue(FIRST._has_customer_inbound(conn, "CUS-1"))
        self.assertEqual(self.count("events"), 1)
        self.assertEqual(self.count("email_outbox"), 0)
        self.send.assert_not_called(); self.referral.assert_not_called()

    def test_message_id_deduplication_advances_only_new_uid(self):
        self.reply_scan.return_value = self.scan([self.reply("1")])
        self.assertTrue(REPLIES.sync_once()["ok"])
        self.reply_scan.return_value = self.scan([self.reply("2")])
        result = REPLIES.sync_once()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["duplicates"], 1)
        self.assertEqual(self.count("events"), 1)
        self.assertEqual(self.count("email_inbound"), 1)
        self.assertEqual(self.state(REPLIES)["last_uid"], 2)

    def test_unsorted_reply_batch_does_not_skip_failed_uid(self):
        self.cursor(REPLIES, uid=3)
        self.reply_scan.return_value = self.scan([self.reply("5"), {"uid": "4", "kind": "error", "error": "read failed"}])
        result = REPLIES.sync_once()
        self.assertFalse(result["ok"])
        self.assertEqual(self.state(REPLIES)["last_uid"], 3)
        self.assertEqual(self.count("email_inbound"), 0)

    def test_unsorted_bounce_batch_does_not_skip_failed_uid(self):
        self.cursor(BOUNCES, uid=3)
        self.bounce_scan.return_value = self.scan([{"uid": "5", "kind": "ignored"}, {"uid": "4", "kind": "error", "error": "read failed"}])
        result = BOUNCES.sync_once()
        self.assertFalse(result["ok"])
        self.assertEqual(self.state(BOUNCES)["last_uid"], 3)
        self.assertEqual(self.count("email_bounces"), 0)

    def test_uidvalidity_changes_twice_never_rebase_cursor_to_wrong_generation(self):
        self.cursor(REPLIES, uid=7)
        self.reply_scan.side_effect = [self.scan([], "V2"), self.scan([], "V3")]
        self.bootstrap.return_value = {"uidvalidity": "V2", "after_uid": 0}
        result = REPLIES.sync_once()
        self.assertFalse(result["ok"], result)
        state = self.state(REPLIES)
        self.assertEqual((state["uidvalidity"], state["last_uid"]), ("V1", 7))

    def test_partial_scan_never_advances_cursor(self):
        self.cursor(REPLIES, uid=7)
        self.reply_scan.return_value = self.scan([self.reply("8")], partial=True)
        self.assertFalse(REPLIES.sync_once()["ok"])
        self.assertEqual(self.state(REPLIES)["last_uid"], 7)
        self.assertEqual(self.count("email_inbound"), 0)

    def test_duplicate_or_backward_uid_never_advances_cursor(self):
        self.cursor(REPLIES, uid=7)
        for records in ([self.reply("8"), self.reply("8")], [self.reply("7")], [{"uid": "invalid", "kind": "reply"}]):
            with self.subTest(records=records):
                self.reply_scan.return_value = self.scan(records)
                self.assertFalse(REPLIES.sync_once()["ok"])
                self.assertEqual(self.state(REPLIES)["last_uid"], 7)
        self.assertEqual(self.count("email_inbound"), 0)

    def test_missing_uidvalidity_is_not_an_empty_success(self):
        self.bootstrap.return_value = {"uidvalidity": "", "after_uid": 0}
        self.reply_scan.return_value = self.scan([], validity="")
        with self.assertRaises(EMC.EmailMCPError):
            PREVIEW.preview("replies")

    def test_empty_bootstrap_preserves_bounded_recent_window_start(self):
        self.bootstrap.return_value = {"uidvalidity": "V1", "after_uid": 500}
        self.reply_scan.return_value = self.scan([])
        result = REPLIES.sync_once()
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.state(REPLIES)["last_uid"], 500)
        self.assertEqual(result["last_uid"], 500)

    def test_permanent_bounce_preview_never_disables_contact(self):
        self.bounce_scan.return_value = self.scan([{"uid": "1", "kind": "bounce", "bounces": [{
            "recipient": "buyer@example.test", "action": "failed", "status_code": "5.1.1", "diagnostic": "unknown user"}]}])
        result = PREVIEW.preview("bounces")
        self.assertTrue(result["items"][0]["permanent"])
        self.assertEqual(result["items"][0]["match_status"], "unmatched")
        with self.open_conn() as conn:
            self.assertEqual(conn.execute("SELECT is_do_not_send FROM contacts").fetchone()[0], 0)
        self.assertEqual(self.count("email_bounces"), 0)

    def test_wrong_company_configuration_stops_before_network(self):
        with self.open_conn() as conn:
            conn.execute("UPDATE lanjing_company_configuration SET sender_email='alexli@luokechem.com'")
        with self.assertRaises(ValueError):
            PREVIEW.preview("replies")
        self.bootstrap.assert_not_called(); self.reply_scan.assert_not_called()


if __name__ == "__main__":
    unittest.main()
