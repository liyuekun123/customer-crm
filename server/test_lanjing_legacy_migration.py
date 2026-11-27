"""FZ-00/FZ-01/LJ-02 contract tests - isolated DB, no real customer writes."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import sqlite3

import db
import legacy_archive_guard as ARCH
import legacy_customer_knowledge as HISTORY
import lanjing_first_touch_policy as FIRST


class MigrationSafetyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="crm-lanjing-test-")
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.db_path = root / "legacy_fixture.db"
        with sqlite3.connect(self.db_path) as conn:
            db.init_db(conn)
            conn.execute(
                "INSERT INTO customers(id,name,domain,country,status,notes,excluded)"
                "VALUES('CUS-0001','Example Polymer Limited','examplepolymer.test',"
                "'India','已回复','prefers concise direct quotation',0)"
            )
            conn.execute(
                "INSERT INTO customers(id,name,domain,status,excluded,exclude_reason)"
                "VALUES('CUS-0002','Do Not Contact Plastics','dncplastics.test',"
                "'不再开发',1,'Explicitly requested no future outreach')"
            )
            conn.execute(
                "INSERT INTO contacts(id,customer_id,name,email,role,verified_at)"
                "VALUES('CON-0001','CUS-0001','Purchasing Manager',"
                "'buyer@examplepolymer.test','Purchasing','2026-09-19')"
            )
            conn.execute(
                "INSERT INTO contacts(id,customer_id,name,email,is_do_not_send,verify_result)"
                "VALUES('CON-0002','CUS-0002','Manager','stop@dncplastics.test',"
                "1,'退信')"
            )
            conn.execute(
                "INSERT INTO events(id,customer_id,channel,direction,occurred_at_bj,"
                "summary,related_products) VALUES('EVT-0001','CUS-0001','email',"
                "'in','2026-09-22 11:00:00','Asked for AO-168 quotation','AO-168')"
            )
            conn.commit()
        self.marker = root / "frozen-marker.json"

    def test_find_and_customer_history_are_read_only(self):
        match = HISTORY.search_customer("examplepolymer.test", path=self.db_path)
        self.assertEqual(match["matches"][0]["legacy_customer_id"], "CUS-0001")
        self.assertEqual(match["match_confidence"], "verified_match_candidate")
        context = HISTORY.history_by_id("CUS-0001", path=self.db_path)
        self.assertEqual(context["historical_source"], "LUOKE")
        self.assertEqual(context["lanjing_first_touch_status"], "not_contacted")
        self.assertEqual(context["legacy_business_status_only"]["status"], "已回复")
        self.assertEqual(context["recent_legacy_events"][0]["related_products"], "AO-168")

    def test_first_touch_uses_history_as_preference_not_relationship(self):
        context = FIRST.personalize_from_legacy(
            company_name="Example Polymer Limited", domain="examplepolymer.test",
            contact_email="buyer@examplepolymer.test", archive=str(self.db_path),
        )
        self.assertFalse(context["draft_blockers"])
        self.assertEqual(context["active_company"], "LANJING")
        self.assertEqual(context["active_company_first_touch_status"], "not_contacted")
        self.assertTrue(any(
            "AO-168" in (x.get("related_products") or "")
            for x in context["legacy_preference_evidence"]
        ))
        self.assertNotIn("legacy_business_status", context)
        self.assertIn("events", context["original_history_reference"]["full_history"])

    def test_historical_opt_out_blocks_new_company(self):
        context = FIRST.personalize_from_legacy(
            company_name="Do Not Contact Plastics", domain="dncplastics.test",
            contact_email="stop@dncplastics.test", archive=str(self.db_path),
        )
        self.assertIn("legacy_company_excluded_or_stopped", context["draft_blockers"])
        self.assertIn("historical_contact_address_blocked", context["draft_blockers"])

    def test_archive_status_is_fail_closed_even_with_corrupt_marker(self):
        with patch.object(ARCH, "LOCK_PATH", self.marker):
            with patch.object(ARCH, "PRODUCTION_DB", self.db_path.resolve()):
                self.assertFalse(ARCH.is_frozen(self.db_path))
                self.marker.write_text("corrupt", encoding="utf8")
                self.assertTrue(ARCH.is_frozen(self.db_path))
                self.assertFalse(ARCH.is_frozen(self.db_path.parent / "lanjing_crm.db"))

    def test_db_connection_read_only_for_frozen_legacy(self):
        with patch.object(ARCH, "LOCK_PATH", self.marker):
            with patch.object(ARCH, "PRODUCTION_DB", self.db_path.resolve()):
                self.marker.write_text("frozen", encoding="utf8")
                with db.get_conn(str(self.db_path)) as conn:
                    count_before = conn.execute("select count(*) from customers").fetchone()[0]
                    with self.assertRaises(sqlite3.OperationalError):
                        conn.execute("DELETE FROM customers")
                with sqlite3.connect(self.db_path) as conn:
                    self.assertEqual(
                        conn.execute("select count(*) from customers").fetchone()[0],
                        count_before,
                    )

    def test_live_legacy_path_is_refused_by_history_reader(self):
        with self.assertRaises(HISTORY.LegacyKnowledgeError):
            HISTORY.archive_path(db.PRODUCTION_DB_PATH)


if __name__ == "__main__":
    unittest.main()
