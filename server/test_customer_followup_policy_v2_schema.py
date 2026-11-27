import os
import sqlite3
import tempfile
import unittest

os.environ["CRM_TEST_MODE"] = "1"

import customer_followup_policy_v2 as P
import db


class CustomerFollowupPolicyV2SchemaTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "crm.db")
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        db.init_db(self.conn)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_policy_vocabularies_match_design_baseline(self):
        self.assertEqual(P.POLICY_VERSION, "customer-followup-policy-v2-20261006")
        self.assertEqual(P.ACCOUNT_TIERS, {"A", "B", "C", "unclassified"})
        for value in ("active_opportunity", "nurture", "do_not_contact"):
            self.assertIn(value, P.RELATIONSHIP_STATES)
        for value in ("local_source", "incumbent_supplier", "quote_requested"):
            self.assertIn(value, P.DISPOSITION_CODES)
        for value in ("new_import_evidence", "new_reply", "bounce_recovered"):
            self.assertIn(value, P.TRIGGER_TYPES)
        self.assertIn("none", P.VALUE_DELTA_CODES)
        self.assertIn("new_product_match", P.VALUE_DELTA_CODES)

    def test_schema_is_additive_and_empty(self):
        cols = {
            r["name"] for r in self.conn.execute("PRAGMA table_info(customers)")
        }
        for name in (
            "account_tier", "relationship_state", "relationship_reason",
            "relationship_updated_at",
        ):
            self.assertIn(name, cols)

        tables = {
            r["name"] for r in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        for name in ("customer_dispositions", "customer_triggers", "policy_decisions"):
            self.assertIn(name, tables)
            count = self.conn.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
            self.assertEqual(count, 0)

    def test_init_does_not_project_or_change_existing_customer(self):
        self.conn.execute(
            """INSERT INTO customers(id,name,status,lifecycle_state,created_at,updated_at)
               VALUES('CUS-P2-01','P2 Test','已发邮件','waiting_reply','x','x')"""
        )
        self.conn.commit()
        db.init_db(self.conn)
        row = self.conn.execute(
            """SELECT status,lifecycle_state,account_tier,relationship_state,
                      relationship_reason,relationship_updated_at
               FROM customers WHERE id='CUS-P2-01'"""
        ).fetchone()
        self.assertEqual(row["status"], "已发邮件")
        self.assertEqual(row["lifecycle_state"], "waiting_reply")
        self.assertIsNone(row["account_tier"])
        self.assertIsNone(row["relationship_state"])
        self.assertIsNone(row["relationship_reason"])
        self.assertIsNone(row["relationship_updated_at"])


if __name__ == "__main__":
    unittest.main()
