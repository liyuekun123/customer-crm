"""Mock-only tests: catalogue completeness, duplicate guards and B2B profiles."""
import importlib.util
import json
import sqlite3
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/add_lanjing_catalog_10_products_20261029.py"
spec = importlib.util.spec_from_file_location("lanjing_catalog_10", SCRIPT)
M = importlib.util.module_from_spec(spec)
spec.loader.exec_module(M)


class CatalogueTenImportTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript("""
            CREATE TABLE products(code TEXT PRIMARY KEY,name TEXT,cas TEXT,category TEXT,
                                  applications TEXT,aliases TEXT,source TEXT);
            CREATE TABLE discovery_products(product_code TEXT PRIMARY KEY,category TEXT NOT NULL,
                exact_keywords_json TEXT NOT NULL DEFAULT '[]',
                generic_keywords_json TEXT NOT NULL DEFAULT '[]',
                application_keywords_json TEXT NOT NULL DEFAULT '[]',
                buyer_type_keywords_json TEXT NOT NULL DEFAULT '[]',
                negative_keywords_json TEXT NOT NULL DEFAULT '[]',
                is_active INTEGER NOT NULL,
                created_at TEXT,updated_at TEXT);
            INSERT INTO products VALUES('AO-1010','AO-1010','6683-19-8','抗氧剂',NULL,NULL,'historical');
            INSERT INTO discovery_products VALUES
                ('AO-1010','Antioxidant','[]','[]','[]','[]','[]',0,'2026-01-01','2026-01-01');
        """)
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def test_all_ten_added_and_existing_untouched(self):
        self.db.execute("BEGIN")
        result = M.apply(self.db)
        self.db.commit()
        self.assertEqual(result["after"], {"products": 11, "discovery_products": 11})
        for code, cas, category, apps, alias, _ in M.PRODUCTS:
            product = self.db.execute("SELECT * FROM products WHERE code=?", (code,)).fetchone()
            self.assertEqual((product["cas"], product["category"], product["applications"]),
                             (cas, category, apps))
            self.assertEqual(product["aliases"], alias)
            discover = self.db.execute("SELECT * FROM discovery_products WHERE product_code=?", (code,)).fetchone()
            self.assertEqual(discover["is_active"], 1)
            if code == "RD":
                self.assertIn("TMQ", json.loads(discover["exact_keywords_json"]))
                self.assertNotIn("RD", json.loads(discover["exact_keywords_json"]))
            else:
                self.assertIn(code, json.loads(discover["exact_keywords_json"]))
        self.assertEqual(self.db.execute("SELECT source FROM products WHERE code='AO-1010'").fetchone()[0], "historical")
        self.assertEqual(self.db.execute("SELECT is_active FROM discovery_products WHERE product_code='AO-1010'").fetchone()[0], 0)
        self.db.execute("BEGIN")
        second = M.apply(self.db)
        self.db.commit()
        self.assertEqual(second["before"], second["after"])
        self.assertEqual(self.db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_rubber_prospects_are_not_generic_plastics(self):
        self.db.execute("BEGIN")
        M.apply(self.db)
        self.db.commit()
        six = self.db.execute("SELECT * FROM discovery_products WHERE product_code='6PPD'").fetchone()
        rd = self.db.execute("SELECT * FROM discovery_products WHERE product_code='RD'").fetchone()
        sbs = self.db.execute("SELECT * FROM discovery_products WHERE product_code='BR-SBS'").fetchone()
        self.assertEqual(six["category"], "Rubber Antidegradant")
        self.assertIn("tire retreading compound manufacturer", json.loads(six["buyer_type_keywords_json"]))
        self.assertIn("TMQ", json.loads(rd["exact_keywords_json"]))
        self.assertNotIn("RD", json.loads(rd["exact_keywords_json"]))
        self.assertIn("PS foam", json.loads(sbs["application_keywords_json"]))
        self.assertNotIn("rubber additive", json.loads(sbs["generic_keywords_json"]))

    def test_duplicate_cas_detected_before_any_write(self):
        self.db.execute("INSERT INTO products VALUES('DUP','Dup','793-24-8','other',NULL,NULL,'legacy')")
        self.db.commit()
        with self.assertRaisesRegex(RuntimeError, "duplicate CAS/alias for 6PPD"):
            M.preview(self.db)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM products").fetchone()[0], 2)


if __name__ == "__main__":
    unittest.main()
