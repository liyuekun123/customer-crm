"""Synthetic SQLite contention regression: claim precedes any transport call."""
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path

from fastapi import HTTPException

import db
import router_email as EMAIL


class SQLiteEmailClaimTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.file=str(Path(self.tmp.name)/"synthetic-mail.db")
        self.conn=db.get_conn(self.file)
        self.addCleanup(self.conn.close)
        db.init_db(self.conn)
        self.conn.execute(
            """INSERT INTO customers(id,name,status,created_at,updated_at)
               VALUES('CUS-TEST','Synthetic Example','待开发','now','now')""")
        self.conn.execute(
            """INSERT INTO email_outbox(
                   id,customer_id,status,approval_status,
                   content_hash,approved_content_hash,
                   subject,created_at,updated_at)
               VALUES('EML-TEST','CUS-TEST','approved','approved',
                      'synthetic-approved-hash','synthetic-approved-hash',
                      'Synthetic subject','now','now')""")
        self.conn.commit()
        self.row={
            "id":"EML-TEST","customer_id":"CUS-TEST",
            "status":"approved","content_hash":"synthetic-approved-hash"}
        self.conn.execute("PRAGMA busy_timeout=30")
        self.reader=sqlite3.connect(self.file,check_same_thread=False,
                                    isolation_level=None,timeout=0.1)
        self.addCleanup(self.reader.close)
        self.reader.execute("PRAGMA journal_mode=DELETE")

    def begin_long_reader(self):
        self.reader.execute("BEGIN")
        self.reader.execute("SELECT status FROM email_outbox").fetchone()

    def test_commit_retries_reader_lock_and_issues_exactly_one_claim(self):
        self.begin_long_reader()
        def release():
            time.sleep(0.16)
            self.reader.execute("COMMIT")
        worker=threading.Thread(target=release,daemon=True)
        worker.start()
        EMAIL._mark_dispatch_started(self.conn,self.row,None,"定时发送")
        worker.join(timeout=2)
        self.assertEqual(self.conn.execute(
            "SELECT status FROM email_outbox WHERE id='EML-TEST'").fetchone()[0],"sending")
        logs=self.conn.execute(
            "SELECT COUNT(*) FROM change_log WHERE entity='email_outbox'"
            " AND entity_id='EML-TEST' AND field='status'").fetchone()[0]
        self.assertEqual(logs,1)
        with self.assertRaises(HTTPException) as caught:
            EMAIL._mark_dispatch_started(self.conn,self.row,None,"定时发送")
        self.assertEqual(caught.exception.status_code,409)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM change_log WHERE entity_id='EML-TEST'").fetchone()[0],1)

    def test_permanent_read_lock_is_503_and_no_partial_claim(self):
        self.begin_long_reader()
        with self.assertRaises(HTTPException) as caught:
            EMAIL._mark_dispatch_started(self.conn,self.row,None,"定时发送")
        self.assertEqual(caught.exception.status_code,503)
        self.assertIn("没有",str(caught.exception.detail).replace("尚未","没有"))
        self.reader.execute("COMMIT")
        another=db.get_conn(self.file)
        try:
            row=another.execute(
                "SELECT status FROM email_outbox WHERE id='EML-TEST'").fetchone()
            self.assertEqual(row["status"],"approved")
            self.assertEqual(another.execute(
                "SELECT count(*) FROM change_log WHERE entity_id='EML-TEST'").fetchone()[0],0)
        finally:another.close()

    def test_wrong_hash_cannot_change_approved_mail(self):
        row={**self.row,"content_hash":"wrong-approved-content-hash"}
        with self.assertRaises(HTTPException) as caught:
            EMAIL._mark_dispatch_started(self.conn,row,None,"定时发送")
        self.assertEqual(caught.exception.status_code,409)
        self.assertEqual(self.conn.execute(
            "SELECT status FROM email_outbox WHERE id='EML-TEST'").fetchone()[0],"approved")

    def test_wal_allows_claim_during_long_read_transaction(self):
        self.reader.close()
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.reader=sqlite3.connect(self.file,check_same_thread=False,
                                    isolation_level=None,timeout=0.1)
        self.begin_long_reader()
        EMAIL._mark_dispatch_started(self.conn,self.row,None,"定时发送")
        self.assertEqual(self.conn.execute(
            "SELECT status FROM email_outbox WHERE id='EML-TEST'").fetchone()[0],"sending")
        self.reader.execute("COMMIT")


if __name__=="__main__":
    unittest.main()
