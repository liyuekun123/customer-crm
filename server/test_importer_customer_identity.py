from __future__ import annotations

import sqlite3
import unittest

from importers import common as C


class CustomerIdentityMergeTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(
            """
            CREATE TABLE customers(
                id TEXT PRIMARY KEY,
                name TEXT,
                norm_name TEXT,
                domain TEXT,
                aliases TEXT
            );
            CREATE TABLE contacts(
                id TEXT PRIMARY KEY,
                customer_id TEXT,
                email TEXT,
                phone TEXT,
                whatsapp TEXT
            );
            """
        )
        self.conn.execute(
            "INSERT INTO customers(id,name,norm_name,domain,aliases) VALUES(?,?,?,?,?)",
            ("CUS-1", "Color Masterbatch Ltd.Sti.", C.norm_name("Color Masterbatch Ltd.Sti."),
             "masterbatch.com.tr", "[]"),
        )
        self.conn.execute(
            "INSERT INTO contacts(id,customer_id,email,phone,whatsapp) VALUES(?,?,?,?,?)",
            ("CON-1", "CUS-1", "sales@masterbatch.com.tr", None, None),
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def test_exact_domain_still_merges(self):
        self.assertEqual(
            C.find_customer(self.conn, name="Anything", domain="masterbatch.com.tr"),
            "CUS-1",
        )

    def test_cross_tld_generic_stem_different_company_does_not_merge(self):
        self.assertIsNone(
            C.find_customer(
                self.conn,
                name="Masterbatch SA",
                domain="masterbatch.co.za",
                email="info@masterbatch.co.za",
            )
        )

    def test_cross_tld_stem_same_exact_normalized_company_can_merge(self):
        self.conn.execute(
            "UPDATE customers SET name=?,norm_name=? WHERE id='CUS-1'",
            ("Masterbatch SA", C.norm_name("Masterbatch SA")),
        )
        self.conn.commit()
        self.assertEqual(
            C.find_customer(
                self.conn,
                name="Masterbatch SA",
                domain="masterbatch.co.za",
            ),
            "CUS-1",
        )

    def test_cross_tld_contact_email_needs_same_identity(self):
        self.assertIsNone(
            C.find_customer(
                self.conn,
                name="Masterbatch SA",
                domain="masterbatch.co.za",
            )
        )

    def test_partial_alias_substring_does_not_merge(self):
        self.conn.execute(
            "UPDATE customers SET aliases=? WHERE id='CUS-1'",
            ('["UV Stabilizer Masterbatches Manufacturer and Supplier"]',),
        )
        self.conn.commit()
        self.assertIsNone(
            C.find_customer(self.conn, name="Masterbatch SA")
        )

    def test_exact_normalized_alias_still_merges(self):
        self.conn.execute(
            "UPDATE customers SET aliases=? WHERE id='CUS-1'",
            ('["Masterbatch SA"]',),
        )
        self.conn.commit()
        self.assertEqual(
            C.find_customer(self.conn, name="Masterbatch SA"),
            "CUS-1",
        )

    def test_exact_phone_still_merges(self):
        self.conn.execute(
            "UPDATE contacts SET phone=? WHERE id='CON-1'",
            (C.norm_phone("+90 212 555 1212"),),
        )
        self.conn.commit()
        self.assertEqual(
            C.find_customer(self.conn, name="Unrelated Name", phone="+90 212 555 1212"),
            "CUS-1",
        )


if __name__ == "__main__":
    unittest.main()
