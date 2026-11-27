"""Regression: a paused 4193 hub must not strand never-sent Alex drafts.

Only a synthetic SQLite identity fixture is used; no live CRM, queue or SMTP.
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from multi_sales_native_asgi_m640 import _admin_personal_route


ACTOR = {"id": "usr_alex", "username": "alexli", "role": "admin", "status": "active"}
EMAIL = "/api/email-outbox/EML-FICTIONAL/refresh-local-send-time"


class PersonalTimeRefreshDuringHubHoldTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="synthetic-owner-time-hold-")
        self.addCleanup(temp.cleanup)
        self.database = Path(temp.name) / "fake.db"
        with sqlite3.connect(self.database) as c:
            c.executescript("""
                CREATE TABLE email_outbox (
                    id TEXT PRIMARY KEY, mailbox_account_id TEXT,
                    status TEXT, approval_status TEXT,
                    scheduled_at TEXT, sent_at TEXT, email_mcp_msgid TEXT,
                    smtp_message_id TEXT, crm_event_id TEXT
                );
                CREATE TABLE channel_accounts (
                    id TEXT PRIMARY KEY, company_id TEXT, channel TEXT,
                    enabled INTEGER, verification_status TEXT
                );
                CREATE TABLE user_channel_bindings (
                    account_id TEXT, user_id TEXT, active INTEGER, permission TEXT
                );
                CREATE TABLE mailbox_transport_profiles (
                    mailbox_account_id TEXT, status TEXT, transport_key TEXT
                );
                INSERT INTO email_outbox VALUES (
                    'EML-FICTIONAL','mail-fictional','awaiting_approval',
                    'awaiting_approval',NULL,NULL,NULL,NULL,NULL
                );
                INSERT INTO channel_accounts VALUES (
                    'mail-fictional','LANJING','email',1,'verified'
                );
                INSERT INTO user_channel_bindings VALUES (
                    'mail-fictional','usr_alex',1,'owner'
                );
                INSERT INTO mailbox_transport_profiles VALUES (
                    'mail-fictional','ready','http://127.0.0.1:4193'
                );
            """)

    def choice(self, path=EMAIL, method="POST", actor=ACTOR, *, ready=False):
        flags = {
            "LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED": "1" if ready else "0",
            "LANJING_4193_STEP4_UNIFIED_CLIENT_ENABLED": "1" if ready else "0",
        }
        with patch.dict(os.environ, flags):
            return _admin_personal_route(
                str(self.database), actor, {"path": path, "method": method})

    def change(self, **values):
        with sqlite3.connect(self.database) as c:
            for key, value in values.items():
                if key not in {"status", "approval_status", "sent_at", "scheduled_at",
                               "email_mcp_msgid", "smtp_message_id", "crm_event_id"}:
                    raise AssertionError("Unsupported fixture field")
                c.execute(f"UPDATE email_outbox SET {key}=?", (value,))

    def test_never_approved_draft_can_refresh_during_mail_hub_hold(self):
        self.assertEqual(self.choice(), "scoped")
        self.assertEqual(self.choice(ready=True), "scoped")
        self.change(status="draft")
        self.assertEqual(self.choice(), "scoped")

    def test_hold_does_not_open_any_other_outbound_action(self):
        self.assertEqual(self.choice(EMAIL.replace("refresh-local-send-time", "approve")),
                         "legacy")
        self.assertEqual(self.choice(EMAIL.replace("refresh-local-send-time", "schedule")),
                         "legacy")
        self.assertEqual(self.choice(method="GET"), "legacy")
        self.assertEqual(self.choice("/api/email-outbox/EML-FICTIONAL"), "legacy")

    def test_old_approved_or_ever_submitted_mail_is_not_refreshable_on_hold(self):
        for values in (
            {"status": "approved"}, {"approval_status": "approved"},
            {"scheduled_at": "2026-11-19 11:00"},
            {"sent_at": "2026-11-19 11:00"},
            {"email_mcp_msgid": "remote-job"},
            {"smtp_message_id": "smtp-msg"},
            {"crm_event_id": "CRM-EVT"},
        ):
            with self.subTest(values=values):
                with sqlite3.connect(self.database) as c:
                    c.execute("""UPDATE email_outbox SET status='awaiting_approval',
                        approval_status='awaiting_approval', scheduled_at=NULL,
                        sent_at=NULL, email_mcp_msgid=NULL, smtp_message_id=NULL,
                        crm_event_id=NULL""")
                self.change(**values)
                self.assertEqual(self.choice(), "deny")

    def test_missing_owner_or_unverified_account_does_not_bypass_hold(self):
        with sqlite3.connect(self.database) as c:
            c.execute("UPDATE user_channel_bindings SET user_id='usr_someone_else'")
        self.assertEqual(self.choice(), "deny")
        with sqlite3.connect(self.database) as c:
            c.execute("UPDATE user_channel_bindings SET user_id='usr_alex'")
            c.execute("UPDATE mailbox_transport_profiles SET status='disabled'")
        self.assertEqual(self.choice(), "deny")

    def test_unbound_draft_never_acquires_personal_owner_route(self):
        with sqlite3.connect(self.database) as c:
            c.execute("UPDATE email_outbox SET mailbox_account_id=NULL")
        self.assertEqual(self.choice(), "legacy")

    def test_untrusted_actor_never_acquires_scoped_admin_route(self):
        actor = dict(ACTOR, id="usr_other")
        self.assertEqual(self.choice(actor=actor), "legacy")
        self.assertEqual(self.choice(actor=actor, ready=True), "legacy")


if __name__ == "__main__":
    unittest.main()
