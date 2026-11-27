import gc
import json
import os
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import sqlite_performance_monitor as M


class PerformanceMonitorTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="sqlite-metrics-")
        self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/"secret-filename.db"
        self.mon=M.Monitor()

    def conn(self,timeout=.02,**kwargs):
        c=sqlite3.connect(self.path,timeout=timeout,factory=M.ObservedConnection,**kwargs)
        c.observe(self.mon,"crm",self.path)
        return c

    def test_semantics_and_redaction(self):
        with closing(self.conn()) as c:
            c.row_factory=sqlite3.Row
            c.execute("CREATE TABLE t(id PRIMARY KEY,payload TEXT)")
            with c:
                c.executemany("INSERT INTO t VALUES(?,?)",[(1,"private-mail-body"),(2,"private-contact")])
            self.assertFalse(c.in_transaction)
            self.assertEqual(c.execute("SELECT payload FROM t WHERE id=?",(1,)).fetchone()[0],"private-mail-body")
            self.assertEqual([r[0] for r in c.cursor().execute("SELECT id FROM t").fetchall()],[1,2])
            with self.assertRaises(sqlite3.IntegrityError):
                c.execute("INSERT INTO t VALUES(?,?)",(1,"secret-parameter"))
            c.rollback()
        report=self.mon.collect()
        self.assertEqual(report["scopes"]["crm"]["open_connections"],0)
        self.assertEqual(report["scopes"]["crm"]["operations"]["execute"]["errors"],1)
        self.assertGreaterEqual(report["scopes"]["crm"]["transactions"]["n"],1)
        raw=json.dumps(report)
        for secret in ("private-mail-body","private-contact","secret-parameter","secret-filename","SELECT","INSERT","payload"):
            self.assertNotIn(secret,raw)

    def test_actual_busy_and_active_transaction_age(self):
        with closing(self.conn()) as a, closing(self.conn()) as b:
            a.execute("CREATE TABLE t(x)")
            a.execute("BEGIN IMMEDIATE")
            with self.assertRaises(sqlite3.OperationalError):
                b.execute("BEGIN IMMEDIATE")
            report=self.mon.collect()
            crm=report["scopes"]["crm"]
            self.assertEqual(crm["lock_errors"],1)
            self.assertEqual(crm["active_transactions"],1)
            self.assertIn("crm:lock_error",report["opened_warnings"])
            self.assertIn("crm:lock_error",self.mon.recent_warnings())
            a.rollback()
            self.assertEqual(self.mon.collect()["scopes"]["crm"]["active_transactions"],0)

    def test_finalized_connection_and_no_double_close(self):
        c=self.conn()
        c.close();c.close()
        self.assertEqual(self.mon.collect()["unclosed_finalized"],0)
        c=self.conn()
        del c
        gc.collect()
        self.assertEqual(self.mon.collect()["unclosed_finalized"],1)

    def test_percentile_and_growth_windows(self):
        token=object()
        self.mon.opened(token,"crm",self.path)
        self.path.write_bytes(b"x"*100)
        for ms in [1]*95+[100]*4+[120000]:
            self.mon.record(token,"crm","execute",ms,None,False,time.monotonic())
        a=self.mon.collect()
        self.assertEqual(a["scopes"]["crm"]["operations"]["execute"]["p95_upper_ms"],1)
        self.path.write_bytes(b"x"*140)
        b=self.mon.collect()
        self.assertEqual(b["storage"]["crm"]["growth_bytes"],40)
        self.assertEqual(b["scopes"]["crm"]["operations"],{})

    def test_sustained_slow_and_growth_not_single_sample(self):
        token=object()
        self.mon.opened(token,"crm",self.path)
        self.path.write_bytes(b"start")
        self.mon.collect()
        for i in range(3):
            with self.path.open("r+b") as f:
                f.truncate((i+1)*20*M.MIB)
            self.mon.started=time.monotonic()-60
            for j in range(100):
                self.mon.record(token,"crm","execute",600 if j<6 else 1,
                                None,False,time.monotonic())
            data=self.mon.collect()
            self.assertEqual("crm:slow_burst" in data["warnings"],i==2)
            self.assertEqual("crm:rapid_growth" in data["warnings"],i==2)
        self.mon.started=time.monotonic()-60
        self.assertNotIn("crm:slow_burst",self.mon.collect()["warnings"])

    def test_slow_source_bounded_and_static(self):
        token=object()
        self.mon.opened(token,"crm",self.path)
        for i in range(100):
            self.mon.record(token,"crm","execute",300,None,False,time.monotonic(),
                            "fixture.py:"+str(i))
        data=self.mon.collect()
        self.assertLessEqual(len(data["slow_sources"]),33)
        self.assertEqual(sum(r["n"] for r in data["slow_sources"]),100)

    def test_private_rotating_metrics_files_and_symlink_refusal(self):
        import logging
        handler=M._local_handler(self.path,"hub",max_bytes=100,backups=2)
        try:
            for _ in range(20):
                handler.handle(logging.LogRecord("fixture",logging.INFO,"",0,"x"*45,(),None))
        finally:
            handler.close()
        folder=self.path.parent/"sqlite_performance"
        self.assertEqual(folder.stat().st_mode&0o777,0o700)
        self.assertEqual(len(list(folder.glob("hub.log*"))),3)
        self.assertTrue(all(p.stat().st_size<=100 for p in folder.glob("hub.log*")))
        (folder/"crm.log").symlink_to(self.path)
        with self.assertRaises(PermissionError):
            M._local_handler(self.path,"crm")

    def test_production_reporter_never_starts_for_tests(self):
        with patch.dict(os.environ,{"CRM_TEST_MODE":"1"}):
            self.assertFalse(M.start_reporter(Path(M.__file__).parent/"data"/"lanjing_crm.db"))
        self.assertIs(M.factory_for(self.path),sqlite3.Connection)

    def test_notification_dedupe_stale_and_recovery(self):
        # No live DB or push. Exercise the original notification API on a tiny
        # synthetic table via mocked methods, preserving ownership of commit.
        with closing(sqlite3.connect(":memory:")) as c:
            c.execute("CREATE TABLE crm_notifications(dedupe_key PRIMARY KEY,is_resolved)")
            def put(conn,**kw):
                conn.execute("INSERT OR REPLACE INTO crm_notifications VALUES(?,0)",(kw["dedupe_key"],))
            def resolve(conn,key):
                conn.execute("UPDATE crm_notifications SET is_resolved=1 WHERE dedupe_key=?",(key,))
                return True
            with patch("notification_service.upsert_notification",side_effect=put),patch("notification_service.resolve_notification",side_effect=resolve):
                self.mon.last_sample=time.monotonic()
                self.mon.latest={"scopes":{"crm":{}},"storage":{}}
                self.mon.last_warning={"crm:lock_error":time.monotonic()}
                self.assertEqual(M.reconcile_notifications(c,self.mon)["opened"],1)
                self.assertEqual(M.reconcile_notifications(c,self.mon)["opened"],0)
                self.mon.last_sample-=181
                self.assertFalse(M.reconcile_notifications(c,self.mon)["observed"])
                self.assertEqual(c.execute("SELECT is_resolved FROM crm_notifications").fetchone()[0],0)
                self.mon.last_sample=time.monotonic()
                self.mon.last_warning.clear()
                self.assertEqual(M.reconcile_notifications(c,self.mon)["resolved"],0)
                self.mon.observation_started-=601
                self.assertEqual(M.reconcile_notifications(c,self.mon)["resolved"],1)
