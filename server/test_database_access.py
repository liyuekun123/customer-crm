"""P2-2 contract tests; only SQLite executes, PG templates are not proof."""
from contextlib import closing
import sqlite3
import unittest

import database_access as A
import search as S


class DatabaseAccessTests(unittest.TestCase):
    def setUp(self):
        self.c=sqlite3.connect(":memory:")
        self.c.row_factory=sqlite3.Row
        self.addCleanup(self.c.close)
        self.c.executescript("""
        CREATE TABLE email_account_sync_leases(account_id TEXT,stream TEXT,folder TEXT,
         lease_token TEXT,worker_id TEXT,lease_expires_at INTEGER,
         PRIMARY KEY(account_id,stream,folder));
        CREATE TABLE outbox(external_id TEXT PRIMARY KEY,status TEXT,mode TEXT,
         send_at_cst TEXT,attempt_count INTEGER,msgid TEXT,smtp_message_id TEXT,
         last_attempt_at TEXT,updated_at TEXT);
        INSERT INTO outbox VALUES('E1','scheduled','scheduled','2026-11-27',0,'msg1',NULL,NULL,NULL);
        INSERT INTO outbox VALUES('E2','scheduled','immediate','2026-11-27',0,'msg2',NULL,NULL,NULL);
        INSERT INTO outbox VALUES('E3','delivery_unknown','scheduled','2026-11-27',1,'msg3',NULL,NULL,NULL);
        CREATE TABLE customers(id TEXT PRIMARY KEY,name TEXT,country TEXT,priority TEXT,status TEXT);
        INSERT INTO customers VALUES('CUS-9999','Fixture','CN','A','ready');
        INSERT INTO customers VALUES('CUS-10000','Fixture','CN','A','ready');
        CREATE TABLE events(id TEXT PRIMARY KEY,customer_id TEXT,subject TEXT,body TEXT,outcome TEXT,
            related_products TEXT,source TEXT,channel TEXT,direction TEXT,event_type TEXT,occurred_at_bj TEXT);
        CREATE VIRTUAL TABLE events_fts USING fts5(event_id UNINDEXED, customer_id UNINDEXED,
              customer_name,subject,body,outcome,products);
        """)
        self.c.commit()

    def test_named_binding_keeps_literal_values_out_of_sql(self):
        vals={"at":"2026-11-27","mode":"scheduled","email_id":"literal ? % :x"}
        for dialect in ("sqlite","postgresql"):
            sql,bound=A.QUEUE_DUE.bind(vals,dialect=dialect)
            self.assertNotIn(vals["email_id"],sql)
            self.assertEqual(bound,vals)
        with self.assertRaises(ValueError):A.QUEUE_DUE.bind({"mode":"scheduled"})
        with self.assertRaises(ValueError):A.QUEUE_DUE.bind(vals,dialect="other")

    def test_catalog_identity_and_id_order(self):
        self.assertTrue(A.table_exists(self.c,"customers"))
        self.assertFalse(A.table_exists(self.c,"customers' OR '1'='1"))
        self.assertIsNone(A.main_database_path(self.c))
        self.assertEqual(A.last_display_id(self.c,"customers","CUS")[0],"CUS-10000")
        self.assertTrue(A.display_id_exists(self.c,"customers","CUS-9999"))
        with self.assertRaises(ValueError):A.last_display_id(self.c,"customers; bad","CUS")

    def test_transaction_boundary_preserves_caller_rollback(self):
        A.reserve_approval_write(self.c)
        A.reserve_approval_write(self.c)
        with A.read_snapshot(self.c):
            self.c.execute("INSERT INTO customers(id) VALUES('CUS-20000')")
        self.assertTrue(self.c.in_transaction)
        self.c.rollback()
        self.assertFalse(A.display_id_exists(self.c,"customers","CUS-20000"))

    def test_lease_requires_transaction_and_expiration(self):
        def take(token,now,expires):
            return A.acquire_inbound_lease(self.c,account="a",stream="replies",folder="INBOX",
                token=token,worker="fixture",now=now,expires=expires)
        with self.assertRaises(RuntimeError):take("t0",0,10)
        A.reserve_approval_write(self.c)
        self.assertEqual(take("t1",0,10),1)
        self.assertEqual(take("t2",9,20),0)
        self.assertEqual(take("t3",10,20),1)
        self.c.rollback()
        self.assertEqual(self.c.execute("SELECT count(*) FROM email_account_sync_leases").fetchone()[0],0)

    def test_queue_due_and_one_use_cas(self):
        A.reserve_approval_write(self.c)
        row=A.due_queue_row(self.c,at="2026-11-28",mode="scheduled",email_id=None)
        self.assertEqual(row["external_id"],"E1")
        self.assertEqual(A.claim_queue_row(self.c,email_id="E1",mode="scheduled",attempt_at="t",updated_at="t"),1)
        self.assertEqual(A.claim_queue_row(self.c,email_id="E1",mode="scheduled",attempt_at="t",updated_at="t"),0)
        self.assertIsNone(A.due_queue_row(self.c,at="2026-11-28",mode="scheduled",email_id=None))
        self.assertEqual(A.due_queue_row(self.c,at="2026-11-28",mode="immediate",email_id="E2")["external_id"],"E2")
        self.assertEqual(A.queue_row(self.c,"E1")["attempt_count"],1)
        self.c.rollback()
        self.assertEqual(A.queue_row(self.c,"E1")["status"],"scheduled")

    def test_fts_repository_preserves_cjk_private_author_and_rebuild(self):
        self.c.executemany("""INSERT INTO events VALUES(?, 'CUS-9999','HALS-292', '碳氢树脂', '', '',
            ?, 'other','in','note','2026-11-27')""",
            [("E1","signed_manual_private:usr_a:fixture"),("E2","signed_manual_private:usr_b:fixture"),
             ("E3",None)])
        self.assertEqual(S.index_events(self.c,["E1","E2","E3"]),3)
        result=S.search(self.c,"碳氢",manual_author="usr_a")
        self.assertEqual({r["event_id"] for r in result},{"E1","E3"})
        self.assertEqual({r["event_id"] for r in S.search(self.c,"292",manual_author="usr_b")},{"E2","E3"})
        self.assertEqual({r["event_id"] for r in S.search(self.c,"碳氢")},{"E3"})
        self.assertEqual(S.reindex(self.c,only_missing=True),3)
        self.assertEqual(S.reindex(self.c),3)
        self.assertEqual({r["event_id"] for r in S.search(self.c,"碳氢",manual_author="usr_a")},{"E1","E3"})
