"""Structured customer stop-development reason and note; isolated test DB only."""
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

import db
import router_write as RW
import lanjing_open_customer_guard as GUARD
from taxonomy import STOP_DEVELOPMENT_REASONS, taxonomy


class StopDevelopmentReasonTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="stop_development_reason_")
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / "stop.sqlite")
        conn = db.get_conn(self.path)
        db.init_db(conn)
        GUARD.install(conn)
        conn.execute(
            """INSERT INTO customers(id,name,status,created_at,updated_at)
               VALUES('CUS-STOP-TEST','Synthetic Stop Test','待开发','now','now')"""
        )
        conn.commit()
        conn.close()

    def update(self, fields, *, human_approval=False):
        with patch.object(RW, "get_conn", side_effect=lambda: db.get_conn(self.path)):
            return RW.patch_customer_fields(
                "CUS-STOP-TEST",
                RW.CustomerFieldsIn(
                    fields=fields,
                    reason="Synthetic human review",
                    human_approval=human_approval,
                ),
            )

    def fetch(self):
        conn = db.get_conn(self.path)
        try:
            return dict(conn.execute(
                "SELECT * FROM customers WHERE id='CUS-STOP-TEST'"
            ).fetchone())
        finally:
            conn.close()

    def test_taxonomy_exposes_controlled_stop_reasons(self):
        self.assertIn("行业不匹配", STOP_DEVELOPMENT_REASONS)
        self.assertIn("重复客户", STOP_DEVELOPMENT_REASONS)
        self.assertEqual(taxonomy()["stop_development_reasons"], STOP_DEVELOPMENT_REASONS)

    def test_closure_requires_a_valid_reason_and_preserves_audited_record(self):
        with self.assertRaises(HTTPException) as missing:
            self.update({"status": "不再开发"}, human_approval=True)
        self.assertEqual(missing.exception.status_code, 400)
        self.assertEqual(self.fetch()["status"], "待开发")

        with self.assertRaises(HTTPException) as invalid:
            self.update({"status": "不再开发", "stop_reason": "猜测"}, human_approval=True)
        self.assertEqual(invalid.exception.status_code, 400)
        self.assertEqual(self.fetch()["status"], "待开发")

        result = self.update(
            {
                "status": "不再开发",
                "stop_reason": "行业不匹配",
                "stop_note": "Synthetic evidence: the company's core business is unrelated.",
            },
            human_approval=True,
        )
        self.assertEqual(result["customer"]["status"], "不再开发")
        self.assertEqual(result["customer"]["stop_reason"], "行业不匹配")
        self.assertEqual(
            result["customer"]["stop_note"],
            "Synthetic evidence: the company's core business is unrelated.",
        )
        conn = db.get_conn(self.path)
        try:
            changed = {r["field"] for r in conn.execute(
                "SELECT field FROM change_log WHERE entity='customers' AND entity_id='CUS-STOP-TEST'"
            )}
            self.assertTrue({"status", "stop_reason", "stop_note"}.issubset(changed))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0], 0)
        finally:
            conn.close()

    def test_stopped_customer_can_update_note_without_reopening(self):
        self.update(
            {"status": "不再开发", "stop_reason": "明确拒绝", "stop_note": "Initial synthetic note."},
            human_approval=True,
        )
        result = self.update({"stop_note": "Additional synthetic evidence."})
        self.assertEqual(result["customer"]["status"], "不再开发")
        self.assertEqual(result["customer"]["stop_reason"], "明确拒绝")
        self.assertEqual(result["customer"]["stop_note"], "Additional synthetic evidence.")

    def test_active_customer_cannot_receive_stop_reason_fields(self):
        with self.assertRaises(HTTPException) as ctx:
            self.update({"stop_reason": "行业不匹配", "stop_note": "Synthetic note."})
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(self.fetch()["status"], "待开发")

    def test_legacy_schema_is_upgraded_with_stop_fields(self):
        legacy_path = str(Path(self.tmp.name) / "legacy.sqlite")
        legacy = db.get_conn(legacy_path)
        schema = Path(db.SCHEMA_PATH).read_text(encoding="utf-8")
        schema = re.sub(r"^\s*stop_reason\s+TEXT,.*\n", "", schema, flags=re.M)
        schema = re.sub(r"^\s*stop_note\s+TEXT,.*\n", "", schema, flags=re.M)
        legacy.executescript(schema)
        db.init_db(legacy)
        columns = {r[1] for r in legacy.execute("PRAGMA table_info(customers)")}
        self.assertIn("stop_reason", columns)
        self.assertIn("stop_note", columns)
        legacy.close()


if __name__ == "__main__":
    unittest.main()
