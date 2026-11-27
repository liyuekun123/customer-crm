"""Full inline Luoke-history view uses a read-only dated snapshot and all rows.

Tests use synthetic sqlite fixtures; never access production contacts or messages.
"""
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import legacy_customer_knowledge as LEGACY


class InlineLuokeHistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="test-luoke-inline-")
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "history.db"
        required = {
            "contacts": "is_primary",
            "events": "",
            "tasks": "",
            "quotes": "term",
            "email_outbox": "smtp_message_id",
            "email_inbound": "",
            "whatsapp_outbox": "",
            "whatsapp_inbound": "",
        }
        extra = {
            "contacts": ["role", "role_class", "email", "phone", "whatsapp", "source",
                         "verified_at", "email_status", "verify_result", "verify_note",
                         "is_do_not_send", "is_primary"],
            "events": ["channel", "direction", "event_type", "occurred_at_bj",
                       "subject", "summary", "outcome", "related_products", "source",
                       "body", "message_id"],
            "email_outbox": ["to_addr", "cc", "subject", "body_text",
                             "send_at_beijing", "sent_at", "status", "smtp_status",
                             "archive_status", "smtp_message_id"],
            "email_inbound": ["from_addr", "from_name", "subject", "body_text",
                              "received_at_bj", "kind", "match_status", "message_id"],
            "quotes": ["product_code", "product_name", "price", "currency", "unit",
                       "qty", "moq", "incoterm", "destination", "valid_until", "created_at"],
        }
        with sqlite3.connect(self.path) as conn:
            conn.execute("CREATE TABLE customers(id TEXT PRIMARY KEY,name TEXT, status TEXT)")
            conn.execute("INSERT INTO customers(id,name,status) VALUES('CUS-9001','Synthetic Co.','暂停')")
            for table, whitelist in LEGACY._FULL_HISTORY_FIELDS.items():
                cols = {"id", "customer_id", *whitelist, *extra.get(table, [])}
                cols = sorted(cols)
                conn.execute("CREATE TABLE " + table + "(" +
                             ",".join(col + " TEXT" for col in cols) + ")")
            conn.execute("INSERT INTO contacts(id,customer_id,name,is_primary) VALUES('CON-1','CUS-9001','Mock Person','1')")
            conn.execute("INSERT INTO tasks(id,customer_id,action,status) VALUES('TASK-1','CUS-9001','Mock follow-up','done')")
            for i in range(22):
                conn.execute(
                    "INSERT INTO events(id,customer_id,channel,direction,event_type,occurred_at_bj,body) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (f'E-{i}', 'CUS-9001', 'whatsapp', 'out', '跟进', f'2026-10-{i+1:02d}', 'X' * 3000),
                )
            for i in range(18):
                conn.execute(
                    "INSERT INTO email_outbox(id,customer_id,status,sent_at,subject,body_text) "
                    "VALUES(?,?,?,?,?,?)",
                    (f'EM-{i}', 'CUS-9001', 'sent', f'2026-10-{i+1:02d}', 'Synthetic', 'BODY' * 650),
                )
            conn.execute(
                "INSERT INTO whatsapp_inbound(id,customer_id,body,direction) "
                "VALUES('WA-1','CUS-9001','Synthetic WhatsApp','in')")

    def test_full_view_is_not_capped_at_fifteen_or_body_excerpt(self):
        before = self.path.stat().st_mtime_ns
        data = LEGACY.full_history_by_id('CUS-9001', path=self.path)
        self.assertEqual(data['historical_source'], 'LUOKE')
        self.assertEqual(len(data['full_history']['events']), 22)
        self.assertEqual(len(data['full_history']['email_outbox']), 18)
        self.assertEqual(len(data['full_history']['whatsapp_inbound']), 1)
        self.assertEqual(len(data['full_history']['events'][0]['body']), 3000)
        self.assertEqual(len(data['full_history']['email_outbox'][0]['body_text']), 2600)
        self.assertTrue(data['historical_database_readonly'])
        self.assertEqual(before, self.path.stat().st_mtime_ns)

    def test_recovery_is_never_mistaken_for_missing_official_archive(self):
        root = Path(self.tmp.name) / "app"
        recovery = root / "server/data/luoke_crm.before_ds04_source_pilot_20261005.db"
        recovery.parent.mkdir(parents=True)
        import shutil
        shutil.copy2(self.path, recovery)
        with patch.object(LEGACY, "CRM_ROOT", root), patch.dict(os.environ, {"CRM_LUOKE_HISTORY_DB": ""}):
            source, source_type = LEGACY.archive_path()
            self.assertEqual(source, recovery.resolve())
            self.assertEqual(source_type, 'recovery_snapshot_20261005_incomplete')
            detail = LEGACY.full_history_by_id('CUS-9001')
            self.assertEqual(detail['history_completeness'], 'partial_snapshot')
            self.assertIn('缺失', detail['history_warning'])
            self.assertEqual(detail['history_snapshot_date'], '2026-10-05')


if __name__ == "__main__":
    unittest.main()
