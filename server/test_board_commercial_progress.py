import os
import tempfile
import unittest

import db
import queries as Q


class BoardCommercialProgressTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="board-commercial-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        now = db.now_str()
        for cid, name, excluded in (
            ("CUS-Q", "Quoted Only", 0),
            ("CUS-E", "Interested", 0),
            ("CUS-B", "Both", 0),
            ("CUS-S", "Sample Stage", 0),
            ("CUS-L", "Lost", 0),
            ("CUS-F", "Legacy Sample Status", 0),
            ("CUS-X", "Excluded", 1),
        ):
            self.conn.execute(
                """INSERT INTO customers(id,name,status,country,priority,excluded,created_at,updated_at)
                   VALUES(?,?,'待背调','Testland','A',?,?,?)""",
                (cid, name, excluded, now, now),
            )
        self.conn.executemany(
            """INSERT INTO quotes(id,customer_id,product_code,price,currency,created_at)
               VALUES(?,?,?,?,?,?)""",
            [
                ("QUO-Q1", "CUS-Q", "AO-1010", 2.8, "USD", "2026-10-01 10:00:00"),
                ("QUO-B1", "CUS-B", "AO-168", 3.0, "USD", "2026-10-02 10:00:00"),
                ("QUO-B2", "CUS-B", "AO-1076", 2.9, "USD", "2026-10-03 10:00:00"),
                ("QUO-X1", "CUS-X", "UV-531", 7.0, "USD", "2026-10-04 10:00:00"),
            ],
        )
        self.conn.execute("UPDATE customers SET status='样品/报价中' WHERE id='CUS-F'")
        self.conn.executemany(
            """INSERT INTO sales_opportunities(
                 id,customer_id,title,stage,priority,product_codes_json,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?)""",
            [
                ("OPP-E", "CUS-E", "General interest", "engaged", "normal", '["UV-531"]', now, "2026-10-01 11:00:00"),
                ("OPP-B", "CUS-B", "Confirmed need", "qualified", "high", '["AO-168"]', now, "2026-10-02 11:00:00"),
                ("OPP-B2", "CUS-B", "Second product quote", "quote_sample", "high", '["AO-1076"]', now, "2026-10-02 12:00:00"),
                ("OPP-S", "CUS-S", "Quote request", "quote_sample", "high", '["AO-1010"]', now, "2026-10-03 11:00:00"),
                ("OPP-L", "CUS-L", "Lost project", "lost", "normal", '[]', now, "2026-10-04 11:00:00"),
                ("OPP-X", "CUS-X", "Excluded project", "negotiating", "high", '[]', now, "2026-10-05 11:00:00"),
            ],
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def test_board_exposes_evidence_based_commercial_categories(self):
        out = Q.board(self.conn, excluded="0", limit_per_col=40)
        commercial = out["commercial_progress"]
        cats = {x["key"]: x for x in commercial["categories"]}

        self.assertEqual(cats["quoted"]["n"], 2)
        self.assertEqual({x["id"] for x in cats["quoted"]["items"]}, {"CUS-Q", "CUS-B"})
        both = next(x for x in cats["quoted"]["items"] if x["id"] == "CUS-B")
        self.assertEqual(both["quote_count"], 2)
        self.assertEqual(set(both["quoted_products"]), {"AO-168", "AO-1076"})

        self.assertEqual(cats["interested"]["n"], 4)
        self.assertEqual({x["id"] for x in cats["interested"]["items"]}, {"CUS-E", "CUS-B", "CUS-S", "CUS-F"})
        self.assertEqual(cats["qualified"]["n"], 1)
        self.assertEqual(cats["quote_sample"]["n"], 3)
        self.assertEqual({x["id"] for x in cats["quote_sample"]["items"]}, {"CUS-B", "CUS-S", "CUS-F"})
        fallback = next(x for x in cats["quote_sample"]["items"] if x["id"] == "CUS-F")
        self.assertEqual(fallback["commercial_type"], "customer_status_fallback")
        self.assertEqual(fallback["quote_count"], 0)
        self.assertEqual(cats["trial"]["n"], 0)
        self.assertEqual(cats["negotiating"]["n"], 0)

        # Lost and excluded customers must not inflate "有兴趣" or "已报价".
        all_ids = {x["id"] for cat in commercial["categories"] for x in cat["items"]}
        self.assertNotIn("CUS-L", all_ids)
        self.assertNotIn("CUS-X", all_ids)
        self.assertNotIn("CUS-F", {x["id"] for x in cats["quoted"]["items"]})

    def test_including_excluded_customers_is_explicit(self):
        commercial = Q.board_commercial_progress(self.conn, excluded="1")
        cats = {x["key"]: x for x in commercial["categories"]}
        self.assertEqual(cats["quoted"]["n"], 3)
        self.assertEqual(cats["negotiating"]["n"], 1)
        self.assertIn("普通回复不计入", commercial["definitions"]["interested"])


if __name__ == "__main__":
    unittest.main()
