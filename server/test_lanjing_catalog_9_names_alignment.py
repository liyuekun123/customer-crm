"""Isolated schema/alias/FK regression for the Lanjing catalogue correction."""
import importlib.util
import sqlite3
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/align_lanjing_catalog_9_names_20261029.py"
spec = importlib.util.spec_from_file_location("catalog_9_alignment", SCRIPT)
M = importlib.util.module_from_spec(spec)
spec.loader.exec_module(M)


class LanjingNineNameAlignmentTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript("""
            CREATE TABLE products(code TEXT PRIMARY KEY,name TEXT,cas TEXT,category TEXT,
                                  applications TEXT,aliases TEXT,source TEXT);
            CREATE TABLE discovery_products(product_code TEXT PRIMARY KEY,category TEXT NOT NULL,
                exact_keywords_json TEXT NOT NULL DEFAULT '[]',generic_keywords_json TEXT NOT NULL DEFAULT '[]',
                application_keywords_json TEXT NOT NULL DEFAULT '[]',buyer_type_keywords_json TEXT NOT NULL DEFAULT '[]',
                negative_keywords_json TEXT NOT NULL DEFAULT '[]',is_active INTEGER NOT NULL,
                created_at TEXT,updated_at TEXT);
            CREATE TABLE prospect_product_matches(id TEXT PRIMARY KEY,product_code TEXT NOT NULL
                REFERENCES discovery_products(product_code) ON DELETE CASCADE);
            CREATE TABLE prospect_evidence(id TEXT PRIMARY KEY,product_code TEXT
                REFERENCES discovery_products(product_code) ON DELETE SET NULL);
            CREATE TABLE discovery_market_references(id TEXT PRIMARY KEY,product_code TEXT
                REFERENCES discovery_products(product_code) ON DELETE SET NULL);
            CREATE TABLE opportunity_samples(id TEXT PRIMARY KEY,product_code TEXT
                REFERENCES products(code) ON DELETE SET NULL);
            CREATE TABLE quotes(id TEXT PRIMARY KEY,product_code TEXT);
            CREATE TABLE lanjing_retained_product_evidence(id TEXT PRIMARY KEY,product_code TEXT);
        """)
        for old, new, label, category, cas in M.SPEC:
            oldcat = "紫外线吸收剂" if old in ("UV-2020", "UV-4050", "LS-1198") else category
            self.db.execute("INSERT INTO products VALUES(?,?,?,?,?,?,?)",
                            (old, old, cas, oldcat, "old applications", None, "old source"))
            dcode = "UV-531" if old == "BP-12" else old
            self.db.execute("""INSERT INTO discovery_products
                (product_code,category,exact_keywords_json,generic_keywords_json,
                 application_keywords_json,buyer_type_keywords_json,negative_keywords_json,
                 is_active,created_at,updated_at) VALUES(?,?,?, ?,?,?,?,1,?,?)""",
                (dcode, "UV Absorber" if oldcat == "紫外线吸收剂" else "HALS" if oldcat == "受阻胺光稳定剂" else
                 "Antioxidant", f'["{dcode} UV absorber"]', '["UV absorber"]',
                 '["coatings"]', '["compounder"]', '["historical negative"]',
                 "2026-10-01", "2026-10-01"))
        self.db.execute("INSERT INTO prospect_product_matches VALUES('m1','UV-2020')")
        self.db.execute("INSERT INTO prospect_evidence VALUES('e1','UV-4050')")
        self.db.execute("INSERT INTO discovery_market_references VALUES('r1','LS-1198')")
        self.db.execute("INSERT INTO opportunity_samples VALUES('s1','AO-900')")
        self.db.execute("INSERT INTO quotes VALUES('q1','UV-3035')")
        self.db.execute("INSERT INTO lanjing_retained_product_evidence VALUES('l1','UV-3346')")
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def test_complete_alignment_and_idempotence(self):
        self.db.execute("BEGIN")
        M.align(self.db)
        self.db.commit()
        for old, new, label, cat, cas in M.SPEC:
            row = self.db.execute("SELECT * FROM products WHERE code=?", (new,)).fetchone()
            self.assertEqual(row["name"], label)
            self.assertEqual(row["category"], cat)
            self.assertEqual(row["cas"], cas)
            for alias in M.DISPLAY_ALIASES[new]:
                self.assertIn(alias, row["aliases"].split(","))
            if old != new:
                self.assertIsNone(self.db.execute("SELECT code FROM products WHERE code=?", (old,)).fetchone())
                self.assertIsNone(self.db.execute("SELECT product_code FROM discovery_products WHERE product_code=?", (old,)).fetchone())
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM products").fetchone()[0], 9)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM discovery_products").fetchone()[0], 9)
        self.assertEqual(self.db.execute("SELECT product_code FROM prospect_product_matches").fetchone()[0], "HALS-2020")
        self.assertEqual(self.db.execute("SELECT product_code FROM prospect_evidence").fetchone()[0], "HALS-4050")
        self.assertEqual(self.db.execute("SELECT product_code FROM discovery_market_references").fetchone()[0], "INHIBITOR-701")
        self.assertEqual(self.db.execute("SELECT product_code FROM opportunity_samples").fetchone()[0], "AO-B900")
        self.assertEqual(self.db.execute("SELECT product_code FROM quotes").fetchone()[0], "Etocrylene")
        self.assertEqual(self.db.execute("SELECT product_code FROM lanjing_retained_product_evidence").fetchone()[0], "HALS-3346")
        self.assertEqual(self.db.execute("SELECT product_code FROM discovery_products WHERE product_code='UV-531'").fetchone()[0], "UV-531")
        self.assertEqual(self.db.execute("SELECT category FROM discovery_products WHERE product_code='HALS-2020'").fetchone()[0], "HALS")
        self.assertEqual(self.db.execute("SELECT category FROM discovery_products WHERE product_code='INHIBITOR-701'").fetchone()[0], "Polymerization Inhibitor")
        self.assertNotIn("UV absorber", self.db.execute("SELECT generic_keywords_json FROM discovery_products WHERE product_code='HALS-2020'").fetchone()[0])
        self.assertEqual(self.db.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.db.execute("BEGIN")
        M.align(self.db)
        self.db.commit()
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM products").fetchone()[0], 9)

    def test_cas_mismatch_is_rejected_without_changes(self):
        self.db.execute("UPDATE products SET cas='bad' WHERE code='UV-2020'")
        self.db.commit()
        with self.assertRaisesRegex(RuntimeError, "CAS mismatch"):
            M.plan(self.db)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM products").fetchone()[0], 9)


if __name__ == "__main__":
    unittest.main()
