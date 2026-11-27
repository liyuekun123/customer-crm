"""Safe historical canonical account merge regression.

All test customers and archived records are fixtures in temporary SQLite DBs.
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

import db
import lanjing_historical_entity_merge as MERGE


class HistoricalCanonicalMergeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="lanjing-merge-fixture-")
        self.addCleanup(self.temp.cleanup)
        self.lanjing = Path(self.temp.name) / "lanjing-fixture.db"
        self.archive = Path(self.temp.name) / "luoke-archive.db"
        self.conn = db.get_conn(str(self.lanjing))
        self.addCleanup(self.conn.close)
        db.init_db(self.conn)
        self.conn.executescript('''
            CREATE TABLE IF NOT EXISTS lanjing_history_links (
                lanjing_customer_id TEXT PRIMARY KEY REFERENCES customers(id),
                legacy_customer_id TEXT NOT NULL UNIQUE,
                shared_identity_id TEXT,verified_at TEXT,verified_by TEXT,linked_at TEXT
            );
        ''')
        now = db.now_str()
        for id, name, excluded, status, ref in [
            ("CUS-9100","Canonical Color System",0,"已发邮件","LUOKE:CUS-1000"),
            ("CUS-9101","Color System S.p.A.",1,"待人工审核","LUOKE:CUS-1001"),
            ("CUS-9102","Vague Historic Alias",1,"待人工审核","LUOKE:CUS-1002"),
        ]:
            self.conn.execute(
                """INSERT INTO customers(id,name,status,excluded,exclude_reason,source_primary,
                         source_ref,created_at,updated_at)
                   VALUES(?,?,?,?,?,'shared_knowledge_luoke',?,?,?)""",
                (id,name,status,excluded,
                 "需审查洛可历史联系限制（不代表澜晶已接触）" if excluded else None,
                 ref,now,now),
            )
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,email,is_primary,is_do_not_send)
               VALUES('CON-KEEP','CUS-9100','buyer@example.invalid',1,1)"""
        )
        self.conn.execute(
            """INSERT INTO lanjing_history_links(lanjing_customer_id,legacy_customer_id,
                                      shared_identity_id,verified_at,verified_by,linked_at)
               VALUES('CUS-9100','CUS-1000','LUK-CUS-1000',?,'fixture',?)""",
            (now,now))
        for x in [('CUS-9101','CUS-1001'),('CUS-9102','CUS-1002')]:
            self.conn.execute(
                """INSERT INTO lanjing_history_links(lanjing_customer_id,legacy_customer_id,
                                      shared_identity_id,verified_at,verified_by,linked_at)
                   VALUES(?,?,?,'2026-01-01','fixture','2026-01-01')""",
                (x[0],x[1],"LUK-"+x[1]))
        self.conn.commit()
        with sqlite3.connect(self.archive) as arc:
            arc.executescript(
                """CREATE TABLE customers (
                     id TEXT PRIMARY KEY,name TEXT,exclude_reason TEXT,excluded INTEGER,profile_md TEXT
                   );
                   INSERT INTO customers(id,name,exclude_reason,excluded) VALUES
                     ('CUS-1000','Canonical Color System',NULL,0),
                     ('CUS-1001','Color System S.p.A.','已合并到 Canonical Color System',1),
                     ('CUS-1002','Vague Historic Alias','已合并到 Uncertain Target',1),
                     ('CUS-1003','Uncertain Target',NULL,0),
                     ('CUS-1004','Uncertain Target',NULL,0);
                """
            )

    def test_dry_run_does_not_write(self):
        before=self.conn.total_changes
        result=MERGE.plan(self.conn,archive=self.archive)
        self.assertEqual(result["counts"]["eligible"],1)
        self.assertEqual(result["counts"]["held"],1)
        self.assertEqual(result["eligible"][0]["keep"],"CUS-9100")
        self.assertEqual(before,self.conn.total_changes)
        self.assertIsNone(self.conn.execute(
            "SELECT merged_into FROM customers WHERE id='CUS-9101'").fetchone()["merged_into"])

    def test_merge_retains_links_audit_and_contact_suppression(self):
        result=MERGE.apply(self.conn,archive=self.archive,actor="test")
        self.assertEqual(result["merged_count"],1)
        self.assertEqual(len(result["held"]),1)
        x=self.conn.execute(
            "SELECT excluded,merged_into,exclude_reason FROM customers WHERE id='CUS-9101'"
        ).fetchone()
        self.assertEqual(x["merged_into"],"CUS-9100")
        self.assertEqual(x["excluded"],1)
        self.assertEqual(x["exclude_reason"],"已合并到 Canonical Color System")
        keep=self.conn.execute(
            "SELECT status,excluded,aliases FROM customers WHERE id='CUS-9100'"
        ).fetchone()
        self.assertEqual((keep["status"],keep["excluded"]),("已发邮件",0))
        self.assertIn("Color System S.p.A.",keep["aliases"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM lanjing_history_links").fetchone()[0],3)
        self.assertEqual(self.conn.execute(
            "SELECT is_do_not_send FROM contacts WHERE id='CON-KEEP'"
        ).fetchone()[0],1)
        audit=self.conn.execute(
            "SELECT * FROM lanjing_historical_merge_audit WHERE drop_customer_id='CUS-9101'"
        ).fetchone()
        self.assertEqual(audit["keep_customer_id"],"CUS-9100")
        self.assertIn("需审查洛可历史联系限制",audit["drop_original_exclude_reason"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        second=MERGE.apply(self.conn,archive=self.archive,actor="test")
        self.assertEqual(second["merged_count"],0)
        self.assertEqual(second["already_merged"][0]["drop"],"CUS-9101")

    def test_source_with_business_record_is_held(self):
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,email,is_do_not_send)
               VALUES('CON-DROP','CUS-9101','do-not-send@example.invalid',1)"""
        )
        self.conn.commit()
        result=MERGE.plan(self.conn,archive=self.archive)
        self.assertEqual(result["counts"]["eligible"],0)
        self.assertTrue(any(x["reason"]=="source_has_business_records" for x in result["held"]))
        final=MERGE.apply(self.conn,archive=self.archive,actor="test")
        self.assertEqual(final["merged_count"],0)
        self.assertIsNone(self.conn.execute(
            "SELECT merged_into FROM customers WHERE id='CUS-9101'").fetchone()["merged_into"])

    def test_changed_review_status_blocks_silent_merge(self):
        self.conn.execute("UPDATE customers SET status='已回复' WHERE id='CUS-9101'")
        self.conn.commit()
        result=MERGE.plan(self.conn,archive=self.archive)
        self.assertEqual(result["counts"]["eligible"],0)
        self.assertTrue(any(x["reason"]=="source_no_longer_held_for_historical_review"
                            for x in result["held"]))


if __name__=="__main__":
    unittest.main()
