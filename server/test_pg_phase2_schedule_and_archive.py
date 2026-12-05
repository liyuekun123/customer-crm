"""Phase 2 tests for P1-04, P1-05, and P1-07 on SQLite and real isolated PostgreSQL 17."""
from __future__ import annotations

import datetime
import json
import os
import random
import sqlite3
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

SERVER_DIR = Path(__file__).resolve().parent
ROOT_DIR = SERVER_DIR.parent
for p in (str(SERVER_DIR), str(ROOT_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import db as DB  # noqa: E402
import email_draft_review_archive as REVIEW_ARCHIVE  # noqa: E402
import pg_advisory_locks as PG_LOCKS  # noqa: E402
import services as SV  # noqa: E402

_PG17_CANDIDATES = (
    ROOT_DIR / "runtime" / "pg_rehearsal" / "pg17" / "install" / "bin",
    Path("/Users/liyuekun/chem_research/customer-crm/runtime/pg_rehearsal/pg17/install/bin"),
)
PG17_BIN = next((p for p in _PG17_CANDIDATES if p.exists()), _PG17_CANDIDATES[0])


def _make_sqlite_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    schema_sql = (SERVER_DIR / "schema.sql").read_text(encoding="utf-8")
    conn.executescript(schema_sql)
    import multi_sales_identity as MSI
    MSI.ensure_schema(conn)
    import lanjing_generic_recipient_review as LGR
    LGR.ensure_schema(conn)
    import lanjing_manual_info_followup as LMIF
    LMIF.ensure_schema(conn)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS personal_email_content_reviews(
            email_id TEXT PRIMARY KEY REFERENCES email_outbox(id),
            reviewed_by_user_id TEXT NOT NULL,
            mailbox_account_id TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            sender_identity_hash TEXT NOT NULL,
            signature_snapshot_hash TEXT NOT NULL,
            reviewed_at TEXT NOT NULL
        )"""
    )
    REVIEW_ARCHIVE.ensure_schema(conn)
    conn.commit()
    return conn


class BrokenConn:
    """Connection wrapper whose email_outbox SELECT always fails."""

    def execute(self, sql, params=()):
        text = str(sql)
        if "sqlite_master" in text:
            class _Row:
                def fetchone(self):
                    return (1,)
            return _Row()
        if "email_outbox" in text:
            raise RuntimeError("simulated database connection reset")
        raise RuntimeError("unexpected query")


class Phase2ScheduleAndArchiveTests(unittest.TestCase):
    def test_p1_04_collision_query_failure_raises_and_marks_retry_needed(self):
        """P1-04: DB failure during collision check NEVER silently returns unverified time."""
        bad = BrokenConn()
        tz_de = ZoneInfo("Europe/Berlin")
        target_local = datetime.datetime(2026, 12, 7, 9, 45, tzinfo=tz_de)
        with self.assertLogs("services", level="WARNING") as cm:
            with self.assertRaises(SV.CollisionCheckError):
                SV.avoid_mailbox_collisions(
                    bad,
                    target_local,
                    "DE",
                    "Europe/Berlin",
                    mailbox_account_id="mail_alex_lanjing",
                    rng=random.Random(1),
                )
        self.assertTrue(any("email_collision" in line for line in cm.output))

        # send_plan(..., defer_on_collision_error=True) returns email_bj=None + retry flag
        plan = SV.send_plan(
            "DE",
            "Europe/Berlin",
            ref=datetime.datetime(2026, 12, 7, 8, 0, tzinfo=ZoneInfo("Europe/Berlin")),
            conn=bad,
            mailbox_account_id="mail_alex_lanjing",
            defer_on_collision_error=True,
        )
        self.assertIsNone(plan["email_bj"])
        self.assertTrue(plan["collision_retry_needed"])
        self.assertIn("collision_query_failed", plan["collision_error"])

        # finalize_outbox_schedule_slot also defers cleanly without losing draft creation
        slot = SV.finalize_outbox_schedule_slot(
            bad,
            country="DE",
            tz="Europe/Berlin",
            send_at_beijing="2026-12-07 16:45",
            mailbox_account_id="mail_alex_lanjing",
        )
        self.assertIsNone(slot["send_at_beijing"])
        self.assertTrue(slot["collision_retry_needed"])
        self.assertFalse(slot["exempt"])

    def test_p1_05_exemptions_and_canonical_key_and_saturation(self):
        """P1-05: manual/reply exemptions preserved, canonical key unified, saturation jump verified."""
        conn = _make_sqlite_db()
        try:
            # Verify canonical_mailbox_lock_key resolves owner_user_id -> same mb key
            k_mb = SV.canonical_mailbox_lock_key(conn, mailbox_account_id="mail_alex_lanjing")
            k_owner = SV.canonical_mailbox_lock_key(conn, owner_user_id="usr_alex")
            self.assertEqual(k_mb, "mb:mail_alex_lanjing")
            self.assertEqual(k_owner, "mb:mail_alex_lanjing")

            # Verify exemptions for reply and manual override
            reply_slot = SV.finalize_outbox_schedule_slot(
                conn,
                country="DE",
                tz="Europe/Berlin",
                send_at_beijing="2026-12-07 16:40",
                mailbox_account_id="mail_alex_lanjing",
                is_reply=True,
            )
            self.assertTrue(reply_slot["exempt"])
            self.assertEqual(reply_slot["send_at_beijing"], "2026-12-07 16:40")

            manual_slot = SV.finalize_outbox_schedule_slot(
                conn,
                country="DE",
                tz="Europe/Berlin",
                send_at_beijing="2026-12-07 16:41",
                mailbox_account_id="mail_alex_lanjing",
                is_manual=True,
            )
            self.assertTrue(manual_slot["exempt"])
            self.assertEqual(manual_slot["send_at_beijing"], "2026-12-07 16:41")

            # Seed 250 dense slots (every 2 minutes across Monday & Tuesday) to force saturation jump
            conn.execute(
                "INSERT INTO customers(id,name,country,tz,owner_user_id) VALUES('C1','Test Co','DE','Europe/Berlin','usr_alex')"
            )
            base_local = datetime.datetime(2026, 12, 7, 9, 30, tzinfo=ZoneInfo("Europe/Berlin"))
            bj_tz = ZoneInfo("Asia/Shanghai")
            existing_bj: list[datetime.datetime] = []
            cur = base_local
            for idx in range(250):
                if cur.hour >= 16:
                    cur = (cur + datetime.timedelta(days=1)).replace(hour=9, minute=30)
                    while cur.weekday() >= 5:
                        cur += datetime.timedelta(days=1)
                bj_dt = cur.astimezone(bj_tz).replace(tzinfo=None)
                existing_bj.append(bj_dt)
                conn.execute(
                    """INSERT INTO email_outbox(
                        id,customer_id,to_addr,subject,body_text,send_at_beijing,
                        status,approval_status,mailbox_account_id,sales_owner_user_id,
                        created_at,updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        f"EML-{idx:04d}",
                        "C1",
                        f"buyer{idx}@example.de",
                        "Subj",
                        "Body",
                        bj_dt.strftime("%Y-%m-%d %H:%M"),
                        "awaiting_approval",
                        "awaiting_approval",
                        "mail_alex_lanjing",
                        "usr_alex",
                        "2026-12-05 10:00:00",
                        "2026-12-05 10:00:00",
                    ),
                )
                cur += datetime.timedelta(minutes=2)
            conn.commit()

            spaced = SV.avoid_mailbox_collisions(
                conn,
                base_local,
                "DE",
                "Europe/Berlin",
                mailbox_account_id="mail_alex_lanjing",
                rng=random.Random(7),
            )
            spaced_bj = spaced.astimezone(bj_tz).replace(tzinfo=None)
            min_gap_sec = min(abs((spaced_bj - dt).total_seconds()) for dt in existing_bj)
            self.assertGreaterEqual(
                min_gap_sec,
                (SV.EMAIL_COLLISION_WINDOW_MINUTES + 1) * 60,
                f"Expected >= 3 min gap after saturation jump, got {min_gap_sec}s",
            )
        finally:
            conn.close()

    def test_p1_07_sqlite_archive_and_rollback_atomicity(self):
        """P1-07: Archives all 5 review tables, compresses >4KB snapshots, and preserves rollback atomicity."""
        conn = _make_sqlite_db()
        try:
            conn.execute(
                "INSERT INTO customers(id,name,country,tz,owner_user_id) VALUES('C1','Archive Co','DE','Europe/Berlin','usr_alex')"
            )
            conn.execute(
                "INSERT INTO contacts(id,customer_id,name,email) VALUES('CNT1','C1','Hans','hans@archive.de')"
            )
            conn.execute(
                """INSERT INTO email_outbox(
                    id,customer_id,contact_id,to_addr,subject,body_text,send_at_beijing,
                    status,approval_status,mailbox_account_id,sales_owner_user_id,
                    content_hash,created_at,updated_at
                ) VALUES('EML-DEL-1','C1','CNT1','info@archive.de','S','B','2026-12-07 16:30',
                         'awaiting_approval','awaiting_approval','mail_alex_lanjing','usr_alex',
                         'h1','2026-12-05 10:00:00','2026-12-05 10:00:00')"""
            )
            long_reason = "R" * 6000  # triggers zlib compression (>= 4KB)
            conn.execute(
                """INSERT INTO lanjing_manual_info_followup_requests(
                    email_id,customer_id,requested_by,original_recipient,requested_at,deadline_date,last_reason,updated_at
                ) VALUES('EML-DEL-1','C1','usr_alex','info@archive.de','2026-12-05 10:00:00','2026-12-10',?,'2026-12-05 10:00:00')""",
                (long_reason,),
            )
            conn.execute(
                """INSERT INTO lanjing_manual_info_followup_targets(
                    email_id,contact_id,new_email_id,state,reason,updated_at
                ) VALUES('EML-DEL-1','CNT1',NULL,'queued','target-note','2026-12-05 10:00:00')"""
            )
            conn.execute(
                """INSERT INTO lanjing_generic_draft_reviews(
                    email_id,customer_id,started_at,deadline_date,reason,updated_at
                ) VALUES('EML-DEL-1','C1','2026-12-05 10:00:00','2026-12-10','generic-hold','2026-12-05 10:00:00')"""
            )
            conn.execute(
                """INSERT INTO personal_email_content_reviews(
                    email_id,reviewed_by_user_id,mailbox_account_id,content_hash,
                    sender_identity_hash,signature_snapshot_hash,reviewed_at
                ) VALUES('EML-DEL-1','usr_alex','mail_alex_lanjing','h1','sh1','sig1','2026-12-05 10:05:00')"""
            )
            conn.execute(
                """INSERT INTO email_suspended_outbox_reviews(
                    email_id,owner_user_id,mailbox_account_id,original_status,review_state
                ) VALUES('EML-DEL-1','usr_alex','mail_alex_lanjing','awaiting_approval','needs_review')"""
            )
            conn.commit()

            # 1. Verify transactional rollback restores everything if error occurs mid-transaction
            conn.execute("BEGIN IMMEDIATE")
            REVIEW_ARCHIVE.archive_and_detach_before_delete(
                conn, email_id="EML-DEL-1", customer_id="C1", actor="web", reason="rollback-test"
            )
            conn.rollback()
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM deleted_email_review_archives").fetchone()[0], 0
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM lanjing_manual_info_followup_targets").fetchone()[0], 1
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM email_outbox WHERE id='EML-DEL-1'").fetchone()[0], 1
            )

            # 2. Verify full atomic commit succeeds cleanly with FK ON and lossless decode
            conn.execute("BEGIN IMMEDIATE")
            summary = REVIEW_ARCHIVE.archive_and_detach_before_delete(
                conn, email_id="EML-DEL-1", customer_id="C1", actor="web", reason="operator-delete"
            )
            conn.execute("DELETE FROM email_outbox WHERE id='EML-DEL-1'")
            conn.commit()

            self.assertEqual(summary["archived_rows"], 5)
            self.assertEqual(len(summary["archived_tables"]), 5)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM email_outbox WHERE id='EML-DEL-1'").fetchone()[0], 0
            )
            for tbl, _ in REVIEW_ARCHIVE.REVIEW_TABLES_IN_DETACH_ORDER:
                self.assertEqual(
                    conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0], 0, f"{tbl} not cleared"
                )
            raw_snap = conn.execute(
                "SELECT snapshot_json FROM deleted_email_review_archives WHERE source_table='lanjing_manual_info_followup_requests'"
            ).fetchone()[0]
            self.assertTrue(raw_snap.startswith(REVIEW_ARCHIVE.ZLIB_PREFIX))

            archives = REVIEW_ARCHIVE.list_archives(conn, email_id="EML-DEL-1")
            self.assertEqual(len(archives), 5)
            by_table = {a["source_table"]: a["rows"] for a in archives}
            self.assertEqual(by_table["lanjing_manual_info_followup_requests"][0]["last_reason"], long_reason)
            self.assertEqual(by_table["lanjing_manual_info_followup_targets"][0]["reason"], "target-note")
            self.assertEqual(by_table["lanjing_generic_draft_reviews"][0]["reason"], "generic-hold")
            self.assertEqual(by_table["personal_email_content_reviews"][0]["reviewed_by_user_id"], "usr_alex")
            self.assertEqual(by_table["email_suspended_outbox_reviews"][0]["review_state"], "needs_review")
        finally:
            conn.close()

    @unittest.skipUnless(PG17_BIN.exists(), "Local PG17 binaries not found")
    def test_p1_05_and_p1_07_real_isolated_postgres17(self):
        """Real isolated PG17: 6-thread concurrent same-mailbox scheduling + 5-table FK archive delete."""
        from contextlib import closing
        import database_access as DB_ACCESS
        from database_runtime_factory import close_pg_pools, open_pg_connection
        from postgres_schema_installer import install_schema, provision_three_roles

        scripts_dir = str(ROOT_DIR / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import postgres_isolated_rehearsal as PG_CLUSTER

        with PG_CLUSTER.cluster(PG17_BIN) as root:
            with closing(PG_CLUSTER.PG.connect(root)) as admin:
                with admin.transaction():
                    admin.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
                    passwords = provision_three_roles(admin)
                    admin.execute("GRANT CREATE ON DATABASE postgres TO crm_migrator")

            schema_name = "crm_p2_test"
            base_env = {
                "CRM_DB_ENGINE": "postgresql",
                "CRM_PG_HOST": str(root / "socket"),
                "CRM_PG_PORT": str(PG_CLUSTER.PG.PORT),
                "CRM_PG_DATABASE": "postgres",
                "CRM_PG_SCHEMA": schema_name,
            }
            with mock.patch.dict(
                os.environ,
                {**base_env, "CRM_PG_USER": "crm_migrator", "CRM_PG_PASSWORD": passwords["crm_migrator"]},
            ):
                m_conn = open_pg_connection()
                try:
                    with DB_ACCESS.begin_write(m_conn):
                        install_schema(
                            m_conn,
                            schema=schema_name,
                            owner_role="crm_migrator",
                            app_role="crm_app",
                            readonly_role="crm_readonly",
                            apply_three_roles=True,
                        )
                    m_conn._pg_conn.commit()
                finally:
                    m_conn.close()
                    close_pg_pools()

            app_env = {
                **base_env,
                "CRM_PG_USER": "crm_app",
                "CRM_PG_PASSWORD": passwords["crm_app"],
                "CRM_PG_POOL_MIN": "2",
                "CRM_PG_POOL_MAX": "12",
            }
            with mock.patch.dict(os.environ, app_env):
                try:
                    # Seed customer, contact, and Alex mailbox identity
                    seed = open_pg_connection()
                    try:
                        import multi_sales_identity as MSI
                        MSI.seed_bootstrap(seed)
                        seed.execute(
                            "INSERT INTO customers(id,name,country,tz,owner_user_id) VALUES('C-PG1','PG Test GmbH','DE','Europe/Berlin','usr_alex')"
                        )
                        seed.execute(
                            "INSERT INTO contacts(id,customer_id,name,email) VALUES('CNT-PG1','C-PG1','Klaus','klaus@pgtest.de')"
                        )
                        seed.commit()
                    finally:
                        seed.close()

                    # ---- Part A: 6-thread real PG17 concurrent same-mailbox scheduling (P1-05) ----
                    n_threads = 6
                    barrier = threading.Barrier(n_threads)
                    errors: list[Exception] = []
                    assigned: list[str] = []
                    lock = threading.Lock()
                    base_send_bj = "2026-12-07 16:35"  # Monday 09:35 Berlin

                    def worker(idx: int) -> None:
                        c = open_pg_connection()
                        try:
                            barrier.wait(timeout=10)
                            c.execute("BEGIN IMMEDIATE")
                            # Alternate mailbox_account_id vs owner_user_id to prove canonical lock unification
                            if idx % 2 == 0:
                                slot = SV.finalize_outbox_schedule_slot(
                                    c,
                                    country="DE",
                                    tz="Europe/Berlin",
                                    send_at_beijing=base_send_bj,
                                    mailbox_account_id="mail_alex_lanjing",
                                )
                            else:
                                slot = SV.finalize_outbox_schedule_slot(
                                    c,
                                    country="DE",
                                    tz="Europe/Berlin",
                                    send_at_beijing=base_send_bj,
                                    owner_user_id="usr_alex",
                                )
                            self.assertFalse(slot.get("collision_retry_needed"), f"Unexpected retry: {slot}")
                            bj = slot["send_at_beijing"]
                            self.assertIsNotNone(bj)
                            c.execute(
                                """INSERT INTO email_outbox(
                                    id,customer_id,contact_id,to_addr,subject,body_text,send_at_beijing,
                                    status,approval_status,mailbox_account_id,sales_owner_user_id,
                                    content_hash,created_at,updated_at
                                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                                (
                                    f"EML-PG-CONC-{idx}",
                                    "C-PG1",
                                    "CNT-PG1",
                                    f"buyer{idx}@pgtest.de",
                                    f"Subj {idx}",
                                    f"Body {idx}",
                                    bj,
                                    "awaiting_approval",
                                    "awaiting_approval",
                                    "mail_alex_lanjing",
                                    "usr_alex",
                                    f"hash-{idx}",
                                    "2026-12-05 10:00:00",
                                    "2026-12-05 10:00:00",
                                ),
                            )
                            c.commit()
                            with lock:
                                assigned.append(bj)
                        except Exception as exc:
                            c.rollback()
                            with lock:
                                errors.append(exc)
                        finally:
                            c.close()

                    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_threads)]
                    for t in threads:
                        t.start()
                    for t in threads:
                        t.join(timeout=20)

                    self.assertEqual(errors, [], f"Concurrent PG scheduling errors: {errors}")
                    self.assertEqual(len(assigned), n_threads)
                    parsed = sorted(datetime.datetime.strptime(x, "%Y-%m-%d %H:%M") for x in assigned)
                    for prev_dt, next_dt in zip(parsed, parsed[1:]):
                        gap_min = (next_dt - prev_dt).total_seconds() / 60.0
                        self.assertGreaterEqual(
                            gap_min,
                            SV.EMAIL_COLLISION_WINDOW_MINUTES + 1,
                            f"PG17 concurrent collision detected: {assigned}",
                        )

                    # ---- Part B: Real PG17 5-table FK archive + delete (P1-07) ----
                    c2 = open_pg_connection()
                    try:
                        c2.execute(
                            """INSERT INTO email_outbox(
                                id,customer_id,contact_id,to_addr,subject,body_text,send_at_beijing,
                                status,approval_status,mailbox_account_id,sales_owner_user_id,
                                content_hash,created_at,updated_at
                            ) VALUES('EML-PG-DEL','C-PG1','CNT-PG1','info@pgtest.de','S','B','2026-12-08 16:35',
                                     'awaiting_approval','awaiting_approval','mail_alex_lanjing','usr_alex',
                                     'h-pg','2026-12-05 10:00:00','2026-12-05 10:00:00')"""
                        )
                        c2.execute(
                            """INSERT INTO lanjing_manual_info_followup_requests(
                                email_id,customer_id,requested_by,original_recipient,requested_at,deadline_date,last_reason,updated_at
                            ) VALUES('EML-PG-DEL','C-PG1','usr_alex','info@pgtest.de','2026-12-05 10:00:00','2026-12-10','pg-req-reason','2026-12-05 10:00:00')"""
                        )
                        c2.execute(
                            """INSERT INTO lanjing_manual_info_followup_targets(
                                email_id,contact_id,new_email_id,state,reason,updated_at
                            ) VALUES('EML-PG-DEL','CNT-PG1',NULL,'queued','pg-target-reason','2026-12-05 10:00:00')"""
                        )
                        c2.execute(
                            """INSERT INTO lanjing_generic_draft_reviews(
                                email_id,customer_id,started_at,deadline_date,reason,updated_at
                            ) VALUES('EML-PG-DEL','C-PG1','2026-12-05 10:00:00','2026-12-10','pg-generic','2026-12-05 10:00:00')"""
                        )
                        c2.execute(
                            """INSERT INTO personal_email_content_reviews(
                                email_id,reviewed_by_user_id,mailbox_account_id,content_hash,
                                sender_identity_hash,signature_snapshot_hash,reviewed_at
                            ) VALUES('EML-PG-DEL','usr_alex','mail_alex_lanjing','h-pg','sh-pg','sig-pg','2026-12-05 10:05:00')"""
                        )
                        c2.execute(
                            """INSERT INTO email_suspended_outbox_reviews(
                                email_id,owner_user_id,mailbox_account_id,original_status,review_state
                            ) VALUES('EML-PG-DEL','usr_alex','mail_alex_lanjing','awaiting_approval','needs_review')"""
                        )
                        c2.commit()

                        c2.execute("BEGIN IMMEDIATE")
                        summary = REVIEW_ARCHIVE.archive_and_detach_before_delete(
                            c2, email_id="EML-PG-DEL", customer_id="C-PG1", actor="web", reason="pg-delete-test"
                        )
                        c2.execute("DELETE FROM email_outbox WHERE id='EML-PG-DEL'")
                        c2.commit()

                        self.assertEqual(summary["archived_rows"], 5)
                        archives = REVIEW_ARCHIVE.list_archives(c2, email_id="EML-PG-DEL")
                        self.assertEqual(len(archives), 5)
                        by_table = {a["source_table"]: a["rows"] for a in archives}
                        self.assertEqual(by_table["lanjing_manual_info_followup_targets"][0]["reason"], "pg-target-reason")
                        self.assertEqual(by_table["lanjing_generic_draft_reviews"][0]["reason"], "pg-generic")
                    finally:
                        c2.close()
                finally:
                    close_pg_pools()


if __name__ == "__main__":
    unittest.main()
