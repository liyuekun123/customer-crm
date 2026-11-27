"""M753 durable fictional send-intent ledger. No real SMTP integration."""
from __future__ import annotations
import os
from pathlib import Path
import sqlite3
import tempfile
import time

class LedgerDenied(RuntimeError):pass
def check(path):
    p=Path(path).resolve()
    tmp=Path(tempfile.gettempdir()).resolve()
    if (os.environ.get("CRM_TEST_MODE")!="1" or tmp not in p.parents
        or p.suffix!=".sqlite" or p.is_symlink()):
        raise LedgerDenied("Temporary fictional SQLite only")
    return p
class Ledger:
    def __init__(self,path):
        self.path=check(path)
        with self._db() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS intent(
                identity TEXT PRIMARY KEY, payload_sha256 TEXT NOT NULL,
                state TEXT NOT NULL CHECK(state IN
                ('reserved','smtp_started','accepted','uncertain','reconciled_not_sent')),
                attempt INTEGER NOT NULL DEFAULT 0,
                updated_at INTEGER NOT NULL)""")
    def _db(self):
        c=sqlite3.connect(str(self.path),timeout=5,isolation_level=None)
        c.execute("PRAGMA busy_timeout=5000")
        return c
    def reserve(self,identity,payload_sha256):
        if (not isinstance(identity,str) or not identity.endswith("@example.test")
            or not isinstance(payload_sha256,str) or len(payload_sha256)!=64
            or any(ch not in "0123456789abcdef" for ch in payload_sha256)):
            raise LedgerDenied("Invalid fictional identity/payload")
        with self._db() as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                c.execute("INSERT OR IGNORE INTO intent VALUES(?,?,'reserved',0,?)",
                          (identity,payload_sha256,time.time_ns()))
                row=c.execute("SELECT payload_sha256,state,attempt FROM intent WHERE identity=?",
                              (identity,)).fetchone()
                if row[0]!=payload_sha256:raise LedgerDenied("Idempotency payload mismatch")
                c.execute("COMMIT")
                return {"state":row[1],"attempt":row[2],"may_start":row[1]=="reserved"}
            except BaseException:
                c.execute("ROLLBACK")
                raise
    def begin_smtp(self,identity):
        with self._db() as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                cur=c.execute("""UPDATE intent SET state='smtp_started',
                    attempt=attempt+1,updated_at=? WHERE identity=? AND state='reserved'""",
                    (time.time_ns(),identity))
                c.execute("COMMIT")
                return cur.rowcount==1
            except BaseException:
                c.execute("ROLLBACK");raise
    def settle(self,identity,*,accepted):
        with self._db() as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                target="accepted" if accepted is True else "uncertain"
                cur=c.execute("""UPDATE intent SET state=?,updated_at=?
                    WHERE identity=? AND state='smtp_started'""",
                    (target,time.time_ns(),identity))
                c.execute("COMMIT")
                return cur.rowcount==1
            except BaseException:
                c.execute("ROLLBACK");raise
    def state(self,identity):
        with self._db() as c:
            row=c.execute("SELECT state,attempt FROM intent WHERE identity=?",
                          (identity,)).fetchone()
            return {"state":row[0],"attempt":row[1]} if row else None
    def recover(self):
        # Any crash after begin_smtp is potentially accepted by remote SMTP.
        with self._db() as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                n=c.execute("""UPDATE intent SET state='uncertain',updated_at=?
                     WHERE state='smtp_started'""",(time.time_ns(),)).rowcount
                c.execute("COMMIT")
                return n
            except BaseException:
                c.execute("ROLLBACK");raise
