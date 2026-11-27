"""M6-50 real-format, EMPTY-ONLY SQLite DDL rehearsal in isolated fake DB."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import multi_sales_personal_schema_release_m650 as RELEASE
import multi_sales_personal_schema_m648 as SCHEMA
from test_multi_sales_iris_mail_bridge import IrisEmailIsolationTests


class EmptyPersonalSchemaReleaseTests(unittest.TestCase):
    def setUp(self):
        fixture=IrisEmailIsolationTests("test_bridge_never_uses_alex_and_needs_exact_current_owner_grant")
        fixture.setUp()
        self.fixture=fixture
        self.addCleanup(fixture.doCleanups)
        self.tmp=Path(fixture.dir.name)
        self.queue=self.tmp/"fake_4193_queue.db"
        with sqlite3.connect(self.queue) as q:q.execute("CREATE TABLE outbox(msgid TEXT PRIMARY KEY)")
        self.patchers=(patch.object(RELEASE,"FORMAL",fixture.path),
                       patch.object(RELEASE,"IRIS_QUEUE",self.queue),
                       patch.object(RELEASE,"ROOT",self.tmp))
        for p in self.patchers:
            p.start();self.addCleanup(p.stop)
        (self.tmp/"backups").mkdir()
        self.env=patch.dict(os.environ,{"CRM_M650_EMPTY_DDL_RELEASE":RELEASE.RELEASE_TOKEN})
        self.env.start();self.addCleanup(self.env.stop)
        self.bridge=patch.object(RELEASE,"_bridge_closed",return_value=None)
        self.bridge.start();self.addCleanup(self.bridge.stop)

    def apply(self):
        return RELEASE.release_empty_tables(token=RELEASE.RELEASE_TOKEN,
             backup_root=self.tmp/"backups")

    def test_two_additive_empty_tables_are_usable_and_idempotent(self):
        pre=RELEASE.readonly_preflight()
        self.assertFalse(pre["personal_schema"]["all_present_and_valid"])
        first=self.apply()
        self.assertTrue(first["ok"])
        self.assertFalse(first["outbound_enabled"])
        self.assertEqual(first["emails_dispatched"],0)
        with sqlite3.connect(self.fixture.path) as c:
            self.assertTrue(SCHEMA.inspect(c)["all_present_and_valid"])
            for table in RELEASE.NEW_TABLES:
                self.assertEqual(c.execute("SELECT count(*) FROM "+table).fetchone()[0],0)
        self.assertEqual(RELEASE.readonly_preflight()["iris_4193_queue_count"],0)
        for n in ("crm_before_empty_schema.db","iris_queue_before_empty_schema.db","report.json"):
            self.assertTrue((Path(first["backup_dir"])/n).is_file())
        second=self.apply()
        self.assertTrue(second["ok"])
        self.assertEqual(second["before"]["existing_business_counts"],
                         first["before"]["existing_business_counts"])

    def test_requires_distinct_release_credential_and_backup_location(self):
        with patch.dict(os.environ,{"CRM_M650_EMPTY_DDL_RELEASE":"0"}):
            with self.assertRaises(RELEASE.SchemaReleaseBlocked):self.apply()
        with self.assertRaises(RELEASE.SchemaReleaseBlocked):
            RELEASE.release_empty_tables(token="incorrect")
        with self.assertRaises(RELEASE.SchemaReleaseBlocked):
            RELEASE.release_empty_tables(token=RELEASE.RELEASE_TOKEN,
                                         backup_root=self.tmp)
        with sqlite3.connect(self.fixture.path) as c:
            self.assertFalse(SCHEMA.inspect(c)["all_present_and_valid"])

    def test_nonempty_Iris_queue_blocks_schema_release(self):
        with sqlite3.connect(self.queue) as q:
            q.execute("INSERT INTO outbox VALUES('fictional-job')")
        with self.assertRaises(RELEASE.SchemaReleaseBlocked):self.apply()

    def test_enabled_Iris_account_blocks_schema_release(self):
        with sqlite3.connect(self.fixture.path) as c:
            c.execute("UPDATE channel_accounts SET enabled=1 WHERE id='mail_iris_fake'")
        with self.assertRaises(RELEASE.SchemaReleaseBlocked):self.apply()

    def test_existing_personal_draft_blocks_schema_release(self):
        with sqlite3.connect(self.fixture.path) as c:
            c.execute("INSERT INTO customers(id,name,owner_user_id) VALUES('CUS-F','Fake',?)",
                      (self.fixture.uid,))
            c.execute("INSERT INTO email_outbox(id,customer_id,mailbox_account_id,sales_owner_user_id) VALUES('EML-F','CUS-F','mail_iris_fake',?)",
                      (self.fixture.uid,))
        with self.assertRaises(RELEASE.SchemaReleaseBlocked):self.apply()

    def test_wrong_partial_schema_fails_not_auto_overwritten(self):
        with sqlite3.connect(self.fixture.path) as c:
            c.execute("CREATE TABLE personal_email_handoff_intents(email_id TEXT PRIMARY KEY)")
        with self.assertRaises(RELEASE.SchemaReleaseBlocked):self.apply()
        with sqlite3.connect(self.fixture.path) as c:
            self.assertEqual(len(c.execute("PRAGMA table_info(personal_email_handoff_intents)").fetchall()),1)
            self.assertFalse(c.execute("SELECT 1 FROM sqlite_master WHERE name='personal_email_attachment_receipts'").fetchone())

    def test_existing_personal_receipt_must_be_empty(self):
        with sqlite3.connect(self.fixture.path) as c:
            c.execute(RELEASE.NEW_TABLES["personal_email_attachment_receipts"])
            c.execute("""INSERT INTO personal_email_attachment_receipts VALUES
                  ('E','M','U','U','x','a','[]','x')""")
        with self.assertRaises(RELEASE.SchemaReleaseBlocked):self.apply()

    def test_bad_target_path_is_rejected(self):
        with self.assertRaises(RELEASE.SchemaReleaseBlocked):
            RELEASE.readonly_preflight(db=self.queue)

    def test_bridge_not_confirmed_disabled_blocks_release(self):
        with patch.object(RELEASE,"_bridge_closed",side_effect=RELEASE.SchemaReleaseBlocked("outbound on")):
            with self.assertRaises(RELEASE.SchemaReleaseBlocked):self.apply()
        with sqlite3.connect(self.fixture.path) as c:
            self.assertFalse(SCHEMA.inspect(c)["all_present_and_valid"])

