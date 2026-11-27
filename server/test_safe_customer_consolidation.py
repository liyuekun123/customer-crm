import os
import tempfile
import unittest

import db
import lanjing_open_customer_guard as GUARD
import safe_customer_consolidation as SAFE


class SafeCustomerConsolidationTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="safe-merge-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        GUARD.install(self.conn)
        now = db.now_str()
        for cid, name, domain in (
            ("CUS-M", "Example Main", "example.test"),
            ("CUS-A", "Example Alias", "example.test"),
            ("CUS-M2", "Second Main", "second.test"),
            ("CUS-A2", "Second Alias", "second.test"),
        ):
            self.conn.execute(
                """INSERT INTO customers(
                     id,name,domain,country,owner_user_id,status,
                     excluded,created_at,updated_at)
                   VALUES(?,?,?,'意大利','usr_alex','待开发',0,?,?)""",
                (cid, name, domain, now, now),
            )
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,name,email)
               VALUES('CON-ALIAS','CUS-A','Original Research','lead@example.test')"""
        )
        for tid, cid in (("TSK-A","CUS-A"),("TSK-A2","CUS-A2")):
            self.conn.execute(
                """INSERT INTO tasks(
                     id,customer_id,action,due_date,kind,priority,note,
                     status,processing_state,is_send,created_at,updated_at)
                   VALUES(?,?,'研究联系人',?,'action','A','原始任务备注',
                          'open','idle',0,?,?)""",
                (tid,cid,now,now,now),
            )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def test_links_alias_and_preserves_every_original_contact(self):
        result = SAFE.consolidate(
            self.conn, [("CUS-M","CUS-A")],
            confirmed=True, reason="CRM 负责人明确授权去重",
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["contacts_deleted"], 0)
        self.assertEqual(self.conn.execute(
            "SELECT merged_into FROM customers WHERE id='CUS-A'"
        ).fetchone()[0], "CUS-M")
        self.assertEqual(self.conn.execute(
            "SELECT customer_id FROM contacts WHERE id='CON-ALIAS'"
        ).fetchone()[0], "CUS-A")
        self.assertEqual(self.conn.execute(
            "SELECT status FROM tasks WHERE id='TSK-A'"
        ).fetchone()[0], "cancelled")
        self.assertGreaterEqual(self.conn.execute(
            "SELECT COUNT(*) FROM change_log WHERE entity_id='CUS-A' AND actor='owner_manual'"
        ).fetchone()[0], 3)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM lanjing_human_account_decisions "
            "WHERE customer_id='CUS-A' AND consumed_at IS NOT NULL"
        ).fetchone()[0], 1)
        linked = SAFE.linked_sources(self.conn, "CUS-M", "usr_alex")
        self.assertEqual(len(linked), 1)
        self.assertEqual(linked[0]["id"], "CUS-A")
        self.assertEqual(linked[0]["contacts_count"], 1)
        self.assertEqual(SAFE.linked_sources(self.conn, "CUS-M", "usr_iris"), [])

    def test_requires_owner_confirmation_and_exact_domain(self):
        with self.assertRaises(PermissionError):
            SAFE.consolidate(
                self.conn, [("CUS-M","CUS-A")], confirmed=False,
                reason="not authorized",
            )
        self.conn.execute(
            "UPDATE customers SET domain='other.test' WHERE id='CUS-A'"
        )
        self.conn.commit()
        with self.assertRaises(SAFE.UnsafeConsolidation):
            SAFE.consolidate(
                self.conn, [("CUS-M","CUS-A")], confirmed=True,
                reason="human authorization",
            )
        self.assertIsNone(self.conn.execute(
            "SELECT merged_into FROM customers WHERE id='CUS-A'"
        ).fetchone()[0])

    def test_atomic_rollback_on_second_pair_failure(self):
        self.conn.execute(
            "UPDATE customers SET country='墨西哥' WHERE id='CUS-A2'"
        )
        self.conn.commit()
        with self.assertRaises(SAFE.UnsafeConsolidation):
            SAFE.consolidate(
                self.conn, [("CUS-M","CUS-A"),("CUS-M2","CUS-A2")],
                confirmed=True, reason="human authorization",
            )
        self.assertIsNone(self.conn.execute(
            "SELECT merged_into FROM customers WHERE id='CUS-A'"
        ).fetchone()[0])
        self.assertEqual(self.conn.execute(
            "SELECT status FROM tasks WHERE id='TSK-A'"
        ).fetchone()[0], "open")


if __name__ == "__main__":
    unittest.main()
