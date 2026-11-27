"""M743 synthetic-only cooperative writer cutover protocol.

The ACTUAL 4192 APScheduler is not integrated with this gate. This protocol
cannot freeze, stop, resume, or authorize any real SMTP service. Every API
is limited to M742 fictional @example.test workers and disposable SQLite.

A real release will require old 4192/4193 writers to check the SAME durable
gate before enqueue and immediately before sending, wait for all in-progress
SMTP attempts, then attest a writer stop under a mutually exclusive runtime
control. A read-only queue snapshot or dead PID does NOT constitute an ACK.

State machine:
 legacy -> quiescing -> shadow -> rollback_hold -> legacy
                 |                     ^
                 +--> rollback_hold ---+
A shadow claim is one-way delivery_unknown. A rollback after any shadow
claim stays on HOLD and must never automatically restart the old sender.
"""
from __future__ import annotations

from contextlib import closing,contextmanager
from pathlib import Path
import os
import sqlite3
import stat

import multi_sales_dual_smtp_shadow_worker_m742 as M742

DDL=(
 """CREATE TABLE IF NOT EXISTS m743_fence (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    phase TEXT NOT NULL CHECK(phase IN
      ('legacy','quiescing','shadow','rollback_hold')),
    epoch INTEGER NOT NULL CHECK(epoch>0)
 )""",
 """CREATE TABLE IF NOT EXISTS m743_legacy_claims (
    email_id TEXT PRIMARY KEY, account_id TEXT NOT NULL,
    epoch INTEGER NOT NULL, state TEXT NOT NULL
    CHECK(state IN ('active','completed'))
 )""",
 """CREATE TABLE IF NOT EXISTS m743_writer_acks (
    account_id TEXT PRIMARY KEY, epoch INTEGER NOT NULL,
    intent TEXT NOT NULL CHECK(intent IN ('stopped','resume'))
 )""",
 """CREATE TABLE IF NOT EXISTS m743_new_claims (
    email_id TEXT PRIMARY KEY, account_id TEXT NOT NULL,
    epoch INTEGER NOT NULL, state TEXT NOT NULL
    CHECK(state='delivery_unknown')
 )""",
)


class WriterFenceRefused(ValueError):
    pass


class SyntheticWriterFence:
    def __init__(self,worker:M742.DualShadowWorker):
        if not isinstance(worker,M742.DualShadowWorker):
            raise WriterFenceRefused("M742 fictional worker required")
        if os.environ.get("CRM_TEST_MODE")!="1":
            raise WriterFenceRefused("Synthetic mode disabled")
        self.worker=worker
        # M742 already checks temp paths, owner+sender, example.test, and
        # separately provisioned inactive account-specific queue controls.
        if any(not spec.sender.endswith("@example.test")
               for spec in worker.specs):
            raise WriterFenceRefused("Real 4192 writer never admitted")
        self.path=M742._temp_file(worker.db.parent/"m743_fake_writer_fence.sqlite")
        self.account_ids={spec.account_id for spec in worker.specs}
        if (len(self.account_ids)!=2 or
            self.path==worker.global_ledger or
            self.path in worker.legacy):
            raise WriterFenceRefused("Writer identity or ledger collision")
        # Owner-private creation, never overwrite/replace an existing DB.
        if not self.path.exists():
            try:
                fd=os.open(self.path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
                os.close(fd)
            except FileExistsError:
                pass
        st=self.path.lstat()
        if (not stat.S_ISREG(st.st_mode) or
            stat.S_IMODE(st.st_mode)&0o077 or st.st_uid!=os.getuid()):
            raise WriterFenceRefused("Unsafe writer fence file")
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for ddl in DDL:db.execute(ddl)
            db.execute(
                "INSERT OR IGNORE INTO m743_fence VALUES(1,'legacy',1)")
            db.commit()

    @contextmanager
    def _connect(self):
        if self.path.is_symlink():
            raise WriterFenceRefused("Writer fence file unsafe")
        conn=sqlite3.connect(self.path,timeout=8,isolation_level=None)
        try:
            conn.execute("PRAGMA synchronous=FULL")
            yield conn
        finally:
            conn.close()

    @staticmethod
    def _state(db):
        row=db.execute("SELECT phase,epoch FROM m743_fence WHERE singleton=1").fetchone()
        if not row or row[0] not in ("legacy","quiescing","shadow","rollback_hold"):
            raise WriterFenceRefused("Writer control damaged")
        return row

    def _queue_counts(self):
        # No production writer obeys our simulated SQLite control.
        # These are only cross-checked against the fake legacy writers.
        counts={"nonterminal":0,"uncertain":0}
        for path in self.worker.legacy:
            if path.is_symlink() or not path.is_file():
                raise WriterFenceRefused("Legacy queue inaccessible")
            try:
                with closing(sqlite3.connect(
                    path.resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as q:
                    q.execute("PRAGMA query_only=ON")
                    states=q.execute(
                        "SELECT status,COUNT(*) FROM outbox GROUP BY status").fetchall()
                    for state,num in states:
                        if state not in ("sent","failed","cancelled"):
                            counts["nonterminal"]+=num
                            if state not in ("pending","scheduled","queued"):
                                counts["uncertain"]+=num
            except sqlite3.Error:
                raise WriterFenceRefused("Legacy queue snapshot invalid") from None
        return counts

    def _legacy_id_exists(self,email_id):
        for path in self.worker.legacy:
            try:
                with closing(sqlite3.connect(
                    path.resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as q:
                    q.execute("PRAGMA query_only=ON")
                    if q.execute(
                        "SELECT COUNT(*) FROM outbox WHERE external_id=?",
                        (email_id,)).fetchone()[0]>0:return True
            except sqlite3.Error:
                raise WriterFenceRefused("Legacy history unknown") from None
        return False

    @staticmethod
    def _valid_email(email_id):
        if not isinstance(email_id,str) or not email_id.startswith("EML-FICT-"):
            raise WriterFenceRefused("Fictional email ID required")

    def legacy_admit(self,email_id:str,account_id:str,*,epoch:int):
        """Cooperating FAKE old writer records active before any mock enqueue.

        This is not yet called from original 4192's scheduler.fire or enqueue.
        """
        self._valid_email(email_id)
        if account_id not in self.account_ids:
            raise WriterFenceRefused("Old account identity not registered")
        try:
            with self._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                phase,now=self._state(db)
                if phase!="legacy" or now!=epoch:
                    raise WriterFenceRefused("Old writer quiescing or generation stale")
                if db.execute(
                    "SELECT COUNT(*) FROM m743_new_claims WHERE email_id=?",
                    (email_id,)).fetchone()[0] or self._legacy_id_exists(email_id):
                    raise WriterFenceRefused("ID already owned by a queue")
                db.execute(
                    "INSERT INTO m743_legacy_claims VALUES(?,?,?,'active')",
                    (email_id,account_id,epoch))
                db.commit()
        except sqlite3.IntegrityError:
            raise WriterFenceRefused("Duplicate legacy admission") from None
        return {"ok":True,"can_send":False,"active_legacy_mock_claim":True}

    def legacy_complete(self,email_id:str,account_id:str):
        """FAKE old worker can close a claim only after terminal queue proof."""
        self._valid_email(email_id)
        if account_id not in self.account_ids:
            raise WriterFenceRefused("Wrong legacy owner")
        if not self._legacy_id_exists(email_id):
            raise WriterFenceRefused("Terminal queue record not found")
        terminal_count=0
        other_count=0
        for path in self.worker.legacy:
            with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",
                                        uri=True,timeout=5)) as q:
                q.execute("PRAGMA query_only=ON")
                for state,num in q.execute(
                    "SELECT status,COUNT(*) FROM outbox WHERE external_id=? GROUP BY status",
                    (email_id,)):
                    terminal_count+=num if state in ("sent","cancelled","failed") else 0
                    other_count+=num if state not in ("sent","cancelled","failed") else 0
        if terminal_count!=1 or other_count:
            raise WriterFenceRefused("Old delivery still active or ambiguous")
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            n=db.execute(
                """UPDATE m743_legacy_claims SET state='completed'
                   WHERE email_id=? AND account_id=? AND state='active'""",
                (email_id,account_id)).rowcount
            if n!=1:
                raise WriterFenceRefused("Legacy claim not active for this owner")
            db.commit()
        return {"ok":True,"can_send":False,"old_claim_closed":True}

    def request_quiesce(self,*,epoch:int)->int:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            phase,now=self._state(db)
            if phase!="legacy" or now!=epoch:
                raise WriterFenceRefused("Legacy generation changed")
            newer=now+1
            db.execute("UPDATE m743_fence SET phase='quiescing',epoch=? WHERE singleton=1",
                       (newer,))
            db.execute("DELETE FROM m743_writer_acks")
            db.commit()
            return newer

    def writer_stopped_ack(self,account_id:str,*,epoch:int):
        """Signed/verified real 4192 daemon ACK is NOT implemented here."""
        if account_id not in self.account_ids:
            raise WriterFenceRefused("Unknown legacy writer")
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            phase,now=self._state(db)
            if phase!="quiescing" or now!=epoch:
                raise WriterFenceRefused("Stale or premature writer ACK")
            active=db.execute(
                "SELECT COUNT(*) FROM m743_legacy_claims WHERE state='active'").fetchone()[0]
            if active or self._queue_counts()["nonterminal"]:
                raise WriterFenceRefused("Legacy active or pending jobs remain")
            db.execute(
                "INSERT OR REPLACE INTO m743_writer_acks VALUES(? ,?,'stopped')",
                (account_id,now))
            db.commit()

    def activate_shadow(self,*,epoch:int):
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            phase,now=self._state(db)
            if phase!="quiescing" or now!=epoch:
                raise WriterFenceRefused("Quiescence generation invalid")
            acks=db.execute(
                """SELECT account_id FROM m743_writer_acks
                   WHERE epoch=? AND intent='stopped'""",(now,)).fetchall()
            if {row[0] for row in acks}!=self.account_ids:
                raise WriterFenceRefused("Both mock old writers must acknowledge")
            if (self._queue_counts()["nonterminal"] or db.execute(
                "SELECT COUNT(*) FROM m743_legacy_claims WHERE state='active'"
                ).fetchone()[0]):
                raise WriterFenceRefused("Legacy writer not drained")
            # Still only shadow. No real SMTP permission and no production lock.
            db.execute("UPDATE m743_fence SET phase='shadow' WHERE singleton=1")
            db.commit()

    def reserve_new_shadow(self,job:M742.ShadowJob,*,epoch:int,now_beijing,
                           after_gate_commit=None):
        """M743 cooperative gate + M742 global and per-mailbox CAS rehearsal."""
        try:
            spec=self.worker._spec(job)
            self.worker.preflight(job,now_beijing=now_beijing)
            parsed=M742.BOUNDARY.parse_fictional_mime(job.encoded_mime)[1]
            claim=M742.BOUNDARY.verify_signed_mime(spec,job.assertion,parsed)
        except (M742.ShadowWorkerRefused,
                M742.BOUNDARY.BoundaryIsolationError) as exc:
            raise WriterFenceRefused("Synthetic presend proof refused") from exc
        email_id=claim["email_id"]
        self._valid_email(email_id)
        try:
            with self._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                phase,now=self._state(db)
                if phase!="shadow" or now!=epoch:
                    raise WriterFenceRefused("Writer generation not exclusively shadow")
                if (self._queue_counts()["nonterminal"] or
                    db.execute("SELECT COUNT(*) FROM m743_legacy_claims WHERE state='active'"
                               ).fetchone()[0] or
                    self._legacy_id_exists(email_id)):
                    raise WriterFenceRefused("Legacy writer/queue overlaps proposed send")
                if db.execute(
                    "SELECT COUNT(*) FROM m743_legacy_claims WHERE email_id=?",
                    (email_id,)).fetchone()[0]:
                    raise WriterFenceRefused("Old writer already claimed ID")
                db.execute(
                    "INSERT INTO m743_new_claims VALUES(?,?,?,'delivery_unknown')",
                    (email_id,spec.account_id,now))
                db.commit()
        except sqlite3.IntegrityError:
            raise WriterFenceRefused("Global writer fence ID already claimed") from None
        # A failure or crash after gate commit leaves unknown; do not reopen.
        if after_gate_commit is not None:after_gate_commit()
        try:
            result=self.worker.simulate_one_shot(
                job,now_beijing=now_beijing)
        except M742.ShadowWorkerRefused:
            raise WriterFenceRefused(
                "Gate claimed uncertain; no automatic replay") from None
        if result.get("can_send") is not False:
            raise WriterFenceRefused("Real SMTP accidentally enabled")
        return {"ok":True,"state":"delivery_unknown",
                "writer_generation":epoch,
                "gate_and_shadow_claims_recorded":True,
                "cooperating_legacy_mock_writers":True,
                "real_4192_cooperation_installed":False,
                "new_real_smtp_authorized":False,
                "smtp_messages_sent":0,"retry_allowed":False,"can_send":False}

    def request_rollback(self,*,epoch:int)->int:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            phase,now=self._state(db)
            if phase not in ("quiescing","shadow") or now!=epoch:
                raise WriterFenceRefused("Stale rollback generation")
            new_epoch=now+1
            db.execute(
                "UPDATE m743_fence SET phase='rollback_hold',epoch=? WHERE singleton=1",
                (new_epoch,))
            db.execute("DELETE FROM m743_writer_acks")
            db.commit()
            return new_epoch

    def old_writer_resume_ack(self,account_id:str,*,epoch:int):
        if account_id not in self.account_ids:
            raise WriterFenceRefused("Unknown old writer")
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            phase,now=self._state(db)
            if phase!="rollback_hold" or now!=epoch:
                raise WriterFenceRefused("Rollback not in isolated hold")
            db.execute("INSERT OR REPLACE INTO m743_writer_acks VALUES(?,?,'resume')",
                       (account_id,now))
            db.commit()

    def complete_rollback(self,*,epoch:int)->int:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            phase,now=self._state(db)
            if phase!="rollback_hold" or now!=epoch:
                raise WriterFenceRefused("Rollback state mismatch")
            if db.execute(
                "SELECT COUNT(*) FROM m743_new_claims").fetchone()[0]:
                raise WriterFenceRefused("New unknown delivery blocks old writer restart")
            if self.worker.global_ledger.exists():
                # A M742 claim outside the gate still blocks any rollback
                # even if new claims table happens to be empty.
                raise WriterFenceRefused("M742 global attempt exists or unreadable")
            acks=db.execute(
                "SELECT account_id FROM m743_writer_acks WHERE epoch=? AND intent='resume'",
                (now,)).fetchall()
            if {x[0] for x in acks}!=self.account_ids:
                raise WriterFenceRefused("Both mock writers must acknowledge resume")
            newer=now+1
            db.execute("UPDATE m743_fence SET phase='legacy',epoch=? WHERE singleton=1",
                       (newer,))
            db.execute("DELETE FROM m743_writer_acks")
            db.commit()
            return newer

    def status(self)->dict:
        with self._connect() as db:
            phase,epoch=self._state(db)
            active=db.execute(
                "SELECT COUNT(*) FROM m743_legacy_claims WHERE state='active'"
                ).fetchone()[0]
            claimed=db.execute("SELECT COUNT(*) FROM m743_new_claims").fetchone()[0]
            acknowledgements=db.execute(
                "SELECT COUNT(*) FROM m743_writer_acks WHERE epoch=?",
                (epoch,)).fetchone()[0]
        return {"ok":True,"phase":phase,"epoch":epoch,
                "old_active":active,"mock_writer_ack_count":acknowledgements,
                "unknown_new_claim_count":claimed,
                "legacy_queue_counts":self._queue_counts(),
                "real_4192_cooperation_installed":False,
                "cross_database_transaction_proven":False,
                "real_sender_ever_admitted":False,
                "can_stop_4192":False,"can_send":False,"smtp_messages_sent":0}

    @staticmethod
    def forbid_live_cutover(*_a,**_kw):
        raise WriterFenceRefused("M743 is synthetic-only; real 4192 writer unmodified")
