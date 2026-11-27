"""Tests for aggregate-only migration value audit; synthetic SQLite only."""
import sqlite3
import unittest
from scripts.postgres_value_preflight import audit,sequence_audit

class ValuePreflightTests(unittest.TestCase):
    def test_detects_invalid_storage_null_pk_and_nul_without_values(self):
        c=sqlite3.connect(":memory:")
        self.addCleanup(c.close)
        c.execute("CREATE TABLE fixture(id TEXT PRIMARY KEY,n INTEGER,t TEXT,r REAL)")
        c.execute("INSERT INTO fixture VALUES(?,?,?,?)",(None,"wrong-type","private\x00text",float("inf")))
        c.commit()
        result=audit(c)
        self.assertTrue(result["complete"])
        self.assertEqual(result["totals"]["storage_class"],1)
        self.assertEqual(result["totals"]["required_null"],1)
        self.assertEqual(result["totals"]["text_nul"],1)
        self.assertEqual(result["totals"]["real_nonfinite_or_precision"],1)
        self.assertNotIn("private",str(result))
        self.assertFalse(c.in_transaction)
    def test_clean_and_bounded_exit(self):
        c=sqlite3.connect(":memory:")
        self.addCleanup(c.close)
        c.execute("CREATE TABLE fixture(id INTEGER PRIMARY KEY,t TEXT)")
        c.execute("INSERT INTO fixture VALUES(1,'synthetic')")
        c.commit()
        self.assertEqual(audit(c)["issues"],[])
        result=audit(c,seconds=0.000001)
        self.assertFalse(result["complete"])
        self.assertFalse(c.in_transaction)

    def test_deleted_sequence_high_water(self):
        c=sqlite3.connect(":memory:")
        self.addCleanup(c.close)
        c.execute("CREATE TABLE fixture(id INTEGER PRIMARY KEY AUTOINCREMENT)")
        c.execute("INSERT INTO fixture DEFAULT VALUES")
        c.execute("DELETE FROM fixture")
        c.commit()
        result=sequence_audit(c)
        self.assertEqual(result["valid_sequence"],1)
        self.assertEqual(result["requires_preserve_deleted_high_water"],1)
