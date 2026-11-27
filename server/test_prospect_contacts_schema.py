import os
import sqlite3
import tempfile
import unittest

import db


EXPECTED_COLUMNS = {
    "id", "candidate_id", "name", "job_title", "department", "role_type",
    "email", "phone", "whatsapp", "linkedin", "source_type", "source_url",
    "source_text", "confidence", "verification_status", "is_primary",
    "is_fallback", "created_at", "updated_at",
}


class ProspectContactsSchemaTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="prospect-contacts-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def _candidate(self):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO prospect_candidates
               (id,company_name,normalized_name,created_at,updated_at)
               VALUES(?,?,?,?,?)""",
            ("PRO-V2-001", "V2 Test Compounder", "v2 test compounder", now, now),
        )
        self.conn.commit()

    def test_schema_contains_v2_contact_fields_and_indexes(self):
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(prospect_contacts)")}
        self.assertTrue(EXPECTED_COLUMNS.issubset(cols))
        indexes = {r["name"] for r in self.conn.execute("PRAGMA index_list(prospect_contacts)")}
        self.assertTrue({
            "idx_prospect_contacts_candidate",
            "idx_prospect_contacts_email",
            "idx_prospect_contacts_phone",
            "idx_prospect_contacts_linkedin",
        }.issubset(indexes))

    def test_candidate_can_have_multiple_contacts_and_source_metadata(self):
        self._candidate()
        now = db.now_str()
        rows = [
            ("PCO-001", "Procurement Team", "Procurement Manager", "Procurement",
             "procurement", "procurement@example.com", None, None, None,
             "company_contact_page", "https://example.com/contact",
             "Contact for suppliers", 1.0, "verified", 1, 0),
            ("PCO-002", "Alice", "Export Sales", "Sales",
             "sales_referral", "alice@example.com", "+84123456789", None,
             "https://linkedin.com/in/alice", "company_team_page",
             "https://example.com/team", "Export sales contact", 0.8,
             "likely", 0, 1),
        ]
        self.conn.executemany(
            """INSERT INTO prospect_contacts
               (id,candidate_id,name,job_title,department,role_type,email,phone,
                whatsapp,linkedin,source_type,source_url,source_text,confidence,
                verification_status,is_primary,is_fallback,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            [r[:1] + ("PRO-V2-001",) + r[1:] + (now, now) for r in rows],
        )
        saved = self.conn.execute(
            "SELECT * FROM prospect_contacts WHERE candidate_id=? ORDER BY id",
            ("PRO-V2-001",),
        ).fetchall()
        self.assertEqual(len(saved), 2)
        self.assertEqual(saved[0]["role_type"], "procurement")
        self.assertEqual(saved[0]["verification_status"], "verified")
        self.assertEqual(saved[0]["source_type"], "company_contact_page")
        self.assertEqual(saved[1]["role_type"], "sales_referral")

    def test_init_db_is_repeatable(self):
        db.init_db(self.conn)
        db.init_db(self.conn)
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(prospect_contacts)")}
        self.assertTrue(EXPECTED_COLUMNS.issubset(cols))

    def test_existing_minimal_table_can_be_upgraded_with_wanted_columns(self):
        # Simulate an old database table and exercise the same ALTER strategy as migrate.py.
        self.conn.execute("DROP TABLE prospect_contacts")
        self.conn.execute(
            """CREATE TABLE prospect_contacts (
                   id TEXT PRIMARY KEY,
                   candidate_id TEXT NOT NULL,
                   email TEXT
               )"""
        )
        self.conn.commit()
        from migrate import WANTED, existing_cols

        have = existing_cols(self.conn, "prospect_contacts")
        for col, ddl in WANTED["prospect_contacts"]:
            if col not in have:
                self.conn.execute(f"ALTER TABLE prospect_contacts ADD COLUMN {col} {ddl}")
        self.conn.commit()
        db.init_db(self.conn)
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(prospect_contacts)")}
        self.assertTrue(EXPECTED_COLUMNS.issubset(cols))


if __name__ == "__main__":
    unittest.main()
