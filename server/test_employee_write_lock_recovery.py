import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from fastapi import HTTPException
import multi_sales_formal_business as B

class EmployeeWriteLockTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix='employee_lock_synthetic_')
        self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/'synthetic.sqlite'
        with sqlite3.connect(self.path) as c:
            c.execute('CREATE TABLE t(x INTEGER)')
        self.lock=sqlite3.connect(self.path,check_same_thread=False)
        self.addCleanup(self.lock.close)

    def test_reservation_recovers_after_real_contention_without_replaying_body(self):
        self.lock.execute('BEGIN IMMEDIATE')
        count=[]
        def release():
            time.sleep(2.3)
            self.lock.rollback()
        thread=threading.Thread(target=release)
        thread.start()
        try:
            def body(c):
                count.append(1)
                c.execute('INSERT INTO t VALUES(1)')
                return 7
            self.assertEqual(B._tx(self.path,body,lock_wait=5),7)
            self.assertEqual(count,[1])
        finally:thread.join()
        self.assertEqual(self.lock.execute('SELECT count(*) FROM t').fetchone()[0],1)

    def test_exhausted_lock_returns_503_never_calls_body(self):
        self.lock.execute('BEGIN IMMEDIATE')
        try:
            with self.assertRaises(HTTPException) as exc:
                B._tx(self.path,lambda c:self.fail('body invoked'),lock_wait=0.2)
            self.assertEqual(exc.exception.status_code,503)
        finally:self.lock.rollback()

    def test_body_exception_not_replayed(self):
        calls=[]
        def body(c):
            calls.append(1)
            c.execute('INSERT INTO t VALUES(1)')
            raise ValueError('fail')
        with self.assertRaises(ValueError):B._tx(self.path,body)
        self.assertEqual(calls,[1])
        self.assertEqual(self.lock.execute('SELECT count(*) FROM t').fetchone()[0],0)
