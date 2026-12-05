"""Closeout verification suite on REAL isolated PostgreSQL 17 (P0-01, P1-02..P1-06)."""
from __future__ import annotations

from contextlib import closing
import datetime
import json
import os
from pathlib import Path
import random
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

SERVER_DIR = Path(__file__).resolve().parent
ROOT_DIR = SERVER_DIR.parent
for p in (str(SERVER_DIR), str(ROOT_DIR), str(ROOT_DIR / "scripts")):
    if p not in sys.path:
        sys.path.insert(0, p)

import aq04g_send_time_refresh as AQ04G  # noqa: E402
import backup as BACKUP  # noqa: E402
import database_access as DB_ACCESS  # noqa: E402
import email_draft_review_archive as REVIEW_ARCHIVE  # noqa: E402
import email_outbox_service as EOS  # noqa: E402
import orchestrator_cold_store as COLD  # noqa: E402
import orchestrator_log_codec as CODEC  # noqa: E402
import pg_advisory_locks as PG_LOCKS  # noqa: E402
import prospect_research_continuity as RC  # noqa: E402
import router_email as ROUTER_EMAIL  # noqa: E402
import services as SV  # noqa: E402

_PG17_CANDIDATES = (
    ROOT_DIR / "runtime" / "pg_rehearsal" / "pg17" / "install" / "bin",
    Path("/Users/liyuekun/chem_research/customer-crm/runtime/pg_rehearsal/pg17/install/bin"),
    Path("/Users/liyuekun/chem_research/customer-crm/runtime/pg17_prod/pg17/install/bin"),
)
PG17_BIN = next((p for p in _PG17_CANDIDATES if (p / "initdb").exists()), None)


class CloseoutVerificationTests(unittest.TestCase):
    def test_p1_06_authoritative_ttl_cache_and_conservative_failure(self):
        """P1-06: Stale batch snapshot refreshes authoritative queue_snapshot; failure fails closed to 0."""
        RC.clear_stock_snapshot_cache()
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("CREATE TABLE customers(id TEXT PRIMARY KEY)")
            conn.execute("CREATE TABLE tasks(id TEXT PRIMARY KEY)")
            conn.execute(
                """CREATE TABLE prospect_candidates(
                    id TEXT PRIMARY KEY, crm_customer_id TEXT,
                    discovery_status TEXT, contact_research_status TEXT, created_at TEXT
                )"""
            )
            # Seed 200 raw SQL rows that would over-estimate if approximate SQL were used!
            for i in range(200):
                conn.execute(
                    "INSERT INTO prospect_candidates VALUES(?, NULL, 'discovered', 'not_started', '2026-12-04 10:00:00')",
                    (f"PRO-RAW-{i}",),
                )
            conn.commit()

            # 1) Fresh caller snapshot (age < 30s) is reused directly
            now = time.monotonic()
            cnt, src, failed = RC.resolve_authoritative_stock_backlog(
                conn, "2026-12-05", caller_stock=40, caller_captured_at=now
            )
            self.assertEqual((cnt, src, failed), (40, "caller_snapshot", False))

            # 2) Expired caller snapshot (> 30s) refreshes authoritative queue_snapshot, NOT approximate SQL!
            with mock.patch("agent_work_service.queue_snapshot", return_value={"counts": {"review_triage": 28}}):
                cnt2, src2, failed2 = RC.resolve_authoritative_stock_backlog(
                    conn,
                    "2026-12-05",
                    caller_stock=40,
                    caller_captured_at=now - 60.0,
                    max_age_seconds=30.0,
                )
            self.assertEqual((cnt2, src2, failed2), (28, "queue_snapshot_live", False))

            # 3) Subsequent call within 30s hits cache without rescanning
            cnt3, src3, failed3 = RC.resolve_authoritative_stock_backlog(
                conn, "2026-12-05", max_age_seconds=30.0
            )
            self.assertEqual((cnt3, src3, failed3), (28, "queue_snapshot_cache", False))

            # 4) If live queue_snapshot fails on a full CRM DB, fail conservatively to 0 (never approximate SQL!)
            RC.clear_stock_snapshot_cache()
            with mock.patch("agent_work_service.queue_snapshot", side_effect=RuntimeError("queue scan timeout")):
                cnt4, src4, failed4 = RC.resolve_authoritative_stock_backlog(
                    conn, "2026-12-05", max_age_seconds=30.0
                )
            self.assertEqual((cnt4, src4, failed4), (0, "queue_snapshot_failed", True))
            self.assertEqual(RC.triage_daily_cap(300, stock_backlog=cnt4, stats_failed=failed4), 0)
        finally:
            RC.clear_stock_snapshot_cache()
            conn.close()

    @unittest.skipUnless(PG17_BIN is not None, "Local PG17 binaries not found")
    def test_real_pg17_p0_01_p1_02_p1_03_p1_04_p1_05(self):
        """End-to-end real isolated PG17 verification for P0-01, P1-02, P1-03, P1-04, and P1-05."""
        from database_runtime_factory import close_pg_pools, open_pg_connection
        from fastapi import HTTPException
        import postgres_isolated_rehearsal as PG_CLUSTER
        from postgres_schema_installer import install_schema, provision_three_roles

        with PG_CLUSTER.cluster(PG17_BIN) as root:
            with closing(PG_CLUSTER.PG.connect(root)) as admin:
                with admin.transaction():
                    admin.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
                    passwords = provision_three_roles(admin)
                    admin.execute("GRANT CREATE ON DATABASE postgres TO crm_migrator")

            schema_name = "crm_closeout_test"
            base_env = {
                "CRM_DB_ENGINE": "postgresql",
                "CRM_PG_HOST": str(root / "socket"),
                "CRM_PG_PORT": str(PG_CLUSTER.PG.PORT),
                "CRM_PG_DATABASE": "postgres",
                "CRM_PG_SCHEMA": schema_name,
            }
            migrator_env = {
                **base_env,
                "CRM_PG_USER": "crm_migrator",
                "CRM_PG_PASSWORD": passwords["crm_migrator"],
            }
            with mock.patch.dict(os.environ, migrator_env):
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

            with tempfile.TemporaryDirectory() as tmpdir:
                fake_db_file = Path(tmpdir) / "lanjing_crm.db"
                fake_db_file.write_text("", encoding="utf-8")
                app_env = {
                    **base_env,
                    "CRM_DB": str(fake_db_file),
                    "CRM_PG_USER": "crm_app",
                    "CRM_PG_PASSWORD": passwords["crm_app"],
                    "CRM_PG_POOL_MIN": "2",
                    "CRM_PG_POOL_MAX": "12",
                }
                with mock.patch.dict(os.environ, app_env):
                    import db as DB_MOD
                    old_db_path = DB_MOD.DB_PATH
                    DB_MOD.DB_PATH = str(fake_db_file)
                    try:
                        # Seed customer, contact, and Alex identity
                        seed = open_pg_connection()
                        try:
                            import multi_sales_identity as MSI
                            MSI.seed_bootstrap(seed)
                            seed.execute(
                                "INSERT INTO customers(id,name,country,tz,owner_user_id) VALUES('C-CL1','Berlin Chem GmbH','DE','Europe/Berlin','usr_alex')"
                            )
                            seed.execute(
                                "INSERT INTO contacts(id,customer_id,name,email) VALUES('CNT-CL1','C-CL1','Max','max@berlinchem.de')"
                            )
                            seed.commit()
                        finally:
                            seed.close()

                        # ==========================================================
                        # 1) P0-01: Real PG17 lock_timeout inside SAVEPOINT -> outer
                        #    transaction MUST stay healthy & draft INSERT + COMMIT succeeds!
                        # ==========================================================
                        blocker = open_pg_connection()
                        writer = open_pg_connection()
                        try:
                            blocker.execute("BEGIN")
                            PG_LOCKS.acquire_xact_lock(
                                blocker,
                                PG_LOCKS.MAILBOX_SCHEDULE_LOCK_NS,
                                subkey="mb:mail_alex_lanjing",
                                timeout_ms=2000,
                            )

                            writer.execute("BEGIN IMMEDIATE")
                            slot = SV.finalize_outbox_schedule_slot(
                                writer,
                                country="DE",
                                tz="Europe/Berlin",
                                send_at_beijing="2026-12-07 16:35",
                                mailbox_account_id="mail_alex_lanjing",
                                timeout_ms=150,
                            )
                            self.assertTrue(slot["collision_retry_needed"])
                            self.assertIsNone(slot["send_at_beijing"])

                            # Outer PG transaction MUST NOT be aborted -> INSERT + COMMIT must succeed!
                            meta = {
                                "schedule_collision_retry_needed": True,
                                "schedule_collision_error": slot["collision_error"],
                                "local_send_reason": "collision_check_retry_needed",
                            }
                            draft_row = {
                                "to_addr": "max@berlinchem.de",
                                "cc": "",
                                "subject": "Preserved After Lock Timeout",
                                "body_text": "Full draft body preserved safely.",
                                "body_html": "<p>Full draft body preserved safely.</p>",
                                "attachments_json": "[]",
                                "send_at_beijing": None,
                            }
                            chash = EOS.compute_content_hash(draft_row)
                            writer.execute(
                                """INSERT INTO email_outbox(
                                    id,customer_id,contact_id,to_addr,cc,subject,body_text,body_html,
                                    attachments_json,send_at_beijing,status,approval_status,content_hash,
                                    mailbox_account_id,sales_owner_user_id,ai_metadata_json,created_at,updated_at
                                ) VALUES(?,?,?,?,?,?,?,?,?,NULL,'awaiting_approval','awaiting_approval',?,?,?,?,?,?)""",
                                (
                                    "EML-P001-DEFER",
                                    "C-CL1",
                                    "CNT-CL1",
                                    draft_row["to_addr"],
                                    "",
                                    draft_row["subject"],
                                    draft_row["body_text"],
                                    draft_row["body_html"],
                                    "[]",
                                    chash,
                                    "mail_alex_lanjing",
                                    "usr_alex",
                                    json.dumps(meta, ensure_ascii=False),
                                    "2026-12-05 12:00:00",
                                    "2026-12-05 12:00:00",
                                ),
                            )
                            writer.commit()
                        finally:
                            blocker.rollback()
                            blocker.close()
                            writer.close()

                        # Verify draft persisted intact on PG17
                        chk = open_pg_connection()
                        try:
                            saved = dict(chk.execute("SELECT * FROM email_outbox WHERE id='EML-P001-DEFER'").fetchone())
                            self.assertEqual(saved["body_text"], "Full draft body preserved safely.")
                            self.assertIsNone(saved["send_at_beijing"])
                            self.assertTrue(json.loads(saved["ai_metadata_json"])["schedule_collision_retry_needed"])
                        finally:
                            chk.close()

                        # ==========================================================
                        # 2) P1-02 + Final P0-01: Automatic recovery loop commits its
                        #    OWN transaction under PG autocommit=False; verify by
                        #    CLOSING the recovery connection WITHOUT manual commit and
                        #    reading from a BRAND NEW connection!
                        # ==========================================================
                        rec_conn = open_pg_connection()
                        try:
                            rec = AQ04G.recover_collision_retry_drafts(
                                rec_conn,
                                limit=10,
                                ref=datetime.datetime(2026, 12, 7, 15, 0, tzinfo=AQ04G.ZONE_BJ),
                            )
                            self.assertTrue(rec["ok"])
                            self.assertEqual(rec["recovered"], 1)
                        finally:
                            # Intentionally DO NOT call rec_conn.commit() — closing must NOT roll back!
                            rec_conn.close()

                        # Brand new connection MUST see persisted send_at_beijing & cleared flag!
                        chk = open_pg_connection()
                        try:
                            recovered = dict(chk.execute("SELECT * FROM email_outbox WHERE id='EML-P001-DEFER'").fetchone())
                            self.assertTrue(recovered["send_at_beijing"], "Recovered send_at_beijing was rolled back on close!")
                            self.assertEqual(recovered["status"], "awaiting_approval")
                            self.assertIsNone(recovered["approved_at"])
                            rmeta = json.loads(recovered["ai_metadata_json"])
                            self.assertNotIn("schedule_collision_retry_needed", rmeta)
                            self.assertEqual(rmeta["local_send_reason"], "collision_retry_recovered")
                            self.assertEqual(recovered["content_hash"], EOS.compute_content_hash(recovered))

                            # Also verify real _step_resolve_stale_drafts worker (multi-user branch) persists!
                            chk.execute(
                                """INSERT INTO email_outbox(
                                    id,customer_id,contact_id,to_addr,cc,subject,body_text,body_html,
                                    attachments_json,send_at_beijing,status,approval_status,content_hash,
                                    mailbox_account_id,sales_owner_user_id,ai_metadata_json,created_at,updated_at
                                ) VALUES('EML-P001-WKR','C-CL1','CNT-CL1','max@berlinchem.de','','Wkr',
                                         'Worker body','<p>Worker body</p>','[]',NULL,'awaiting_approval',
                                         'awaiting_approval','h-wkr','mail_alex_lanjing','usr_alex',?,
                                         '2026-12-05 12:00:00','2026-12-05 12:00:00')""",
                                (json.dumps({"schedule_collision_retry_needed": True}),),
                            )
                            chk.commit()
                        finally:
                            chk.close()

                        import worker_orchestrator_service as WOS
                        with mock.patch.dict(os.environ, {"CRM_MULTI_USER_AUTH": "1"}):
                            wkr_res = WOS._step_resolve_stale_drafts(limit=5)
                        self.assertEqual(wkr_res["collision_retry_recovery"]["recovered"], 1)

                        chk = open_pg_connection()
                        try:
                            wkr_row = dict(chk.execute("SELECT * FROM email_outbox WHERE id='EML-P001-WKR'").fetchone())
                            self.assertTrue(wkr_row["send_at_beijing"], "Worker recovery did not persist across close!")
                            self.assertNotIn("schedule_collision_retry_needed", json.loads(wkr_row["ai_metadata_json"]))

                            # ==========================================================
                            # 3) P1-03: Mixed legacy identity rows (owner-only & mailbox-only)
                            #    MUST both be seen regardless of which identifier caller passes!
                            # ==========================================================
                            chk.execute(
                                """INSERT INTO email_outbox(
                                    id,customer_id,contact_id,to_addr,subject,body_text,send_at_beijing,
                                    status,approval_status,mailbox_account_id,sales_owner_user_id,
                                    content_hash,created_at,updated_at
                                ) VALUES(
                                    'EML-LEG-OWNER-ONLY','C-CL1','CNT-CL1','a@berlinchem.de','S1','B1',
                                    '2026-12-08 16:35','awaiting_approval','awaiting_approval',
                                    NULL,'usr_alex','h-lo','2026-12-05 12:00:00','2026-12-05 12:00:00'
                                )"""
                            )
                            chk.execute(
                                """INSERT INTO email_outbox(
                                    id,customer_id,contact_id,to_addr,subject,body_text,send_at_beijing,
                                    status,approval_status,mailbox_account_id,sales_owner_user_id,
                                    content_hash,created_at,updated_at
                                ) VALUES(
                                    'EML-LEG-MB-ONLY','C-CL1','CNT-CL1','b@berlinchem.de','S2','B2',
                                    '2026-12-08 16:40','awaiting_approval','awaiting_approval',
                                    'mail_alex_lanjing',NULL,'h-lm','2026-12-05 12:00:00','2026-12-05 12:00:00'
                                )"""
                            )
                            chk.commit()

                            # Caller passes ONLY mailbox_account_id at 16:35 -> must dodge BOTH 16:35 (owner-only) & 16:40 (mb-only)
                            chk.execute("BEGIN IMMEDIATE")
                            s_mb = SV.finalize_outbox_schedule_slot(
                                chk,
                                country="DE",
                                tz="Europe/Berlin",
                                send_at_beijing="2026-12-08 16:35",
                                mailbox_account_id="mail_alex_lanjing",
                                rng=random.Random(1),
                            )
                            chk.rollback()
                            dt_mb = datetime.datetime.strptime(s_mb["send_at_beijing"], "%Y-%m-%d %H:%M")
                            for occupied in ("2026-12-08 16:35", "2026-12-08 16:40"):
                                occ_dt = datetime.datetime.strptime(occupied, "%Y-%m-%d %H:%M")
                                self.assertGreaterEqual(abs((dt_mb - occ_dt).total_seconds()), 180)

                            # Caller passes ONLY owner_user_id at 16:40 -> must dodge BOTH 16:35 & 16:40
                            chk.execute("BEGIN IMMEDIATE")
                            s_ow = SV.finalize_outbox_schedule_slot(
                                chk,
                                country="DE",
                                tz="Europe/Berlin",
                                send_at_beijing="2026-12-08 16:40",
                                owner_user_id="usr_alex",
                                rng=random.Random(2),
                            )
                            chk.rollback()
                            dt_ow = datetime.datetime.strptime(s_ow["send_at_beijing"], "%Y-%m-%d %H:%M")
                            for occupied in ("2026-12-08 16:35", "2026-12-08 16:40"):
                                occ_dt = datetime.datetime.strptime(occupied, "%Y-%m-%d %H:%M")
                                self.assertGreaterEqual(abs((dt_ow - occ_dt).total_seconds()), 180)

                            # ==========================================================
                            # 4) P1-04: Concurrent approve vs delete_email_draft under PG17
                            #    -> delete MUST block on FOR UPDATE, see approved, raise 409,
                            #    and leave 0 rows in deleted_email_review_archives!
                            # ==========================================================
                            chk.execute(
                                """INSERT INTO email_outbox(
                                    id,customer_id,contact_id,to_addr,subject,body_text,send_at_beijing,
                                    status,approval_status,mailbox_account_id,sales_owner_user_id,
                                    content_hash,created_at,updated_at
                                ) VALUES(
                                    'EML-RACE-DEL','C-CL1','CNT-CL1','race@berlinchem.de','Race','Body',
                                    '2026-12-09 16:35','awaiting_approval','awaiting_approval',
                                    'mail_alex_lanjing','usr_alex','h-race','2026-12-05 12:00:00','2026-12-05 12:00:00'
                                )"""
                            )
                            chk.execute(
                                """INSERT INTO lanjing_generic_draft_reviews(
                                    email_id,customer_id,started_at,deadline_date,reason,updated_at
                                ) VALUES('EML-RACE-DEL','C-CL1','2026-12-05 12:00:00','2026-12-10','race-note','2026-12-05 12:00:00')"""
                            )
                            chk.commit()

                            approver = open_pg_connection()
                            delete_result: dict = {}
                            started_del = threading.Event()

                            def run_delete():
                                started_del.set()
                                try:
                                    ROUTER_EMAIL.delete_email_draft("EML-RACE-DEL")
                                    delete_result["ok"] = True
                                except HTTPException as exc:
                                    delete_result["status_code"] = exc.status_code
                                except Exception as exc:
                                    delete_result["error"] = repr(exc)

                            try:
                                approver.execute("BEGIN")
                                approver.execute("SELECT id FROM email_outbox WHERE id=? FOR UPDATE", ("EML-RACE-DEL",)).fetchone()
                                t_del = threading.Thread(target=run_delete)
                                t_del.start()
                                started_del.wait(timeout=5)
                                time.sleep(0.15)  # let delete thread hit SELECT ... FOR UPDATE
                                approver.execute(
                                    """UPDATE email_outbox
                                       SET status='approved', approval_status='approved',
                                           approved_at='2026-12-05 12:05:00', approved_by='web'
                                       WHERE id='EML-RACE-DEL'"""
                                )
                                approver.commit()
                                t_del.join(timeout=10)
                            finally:
                                approver.close()

                            self.assertEqual(delete_result.get("status_code"), 409, f"Expected 409 conflict, got {delete_result}")
                            still_there = chk.execute("SELECT status FROM email_outbox WHERE id='EML-RACE-DEL'").fetchone()
                            self.assertEqual(still_there["status"], "approved")
                            self.assertEqual(
                                chk.execute("SELECT COUNT(*) FROM deleted_email_review_archives WHERE email_id='EML-RACE-DEL'").fetchone()[0],
                                0,
                            )
                            self.assertEqual(
                                chk.execute("SELECT COUNT(*) FROM lanjing_generic_draft_reviews WHERE email_id='EML-RACE-DEL'").fetchone()[0],
                                1,
                            )

                            # ==========================================================
                            # 5) P1-05: Real PG17 + Cold Archive Joint Backup & Restore Drill
                            # ==========================================================
                            step_payload = {
                                "ok": True,
                                "result": {
                                    "run_id": "AWR-DRILL-1",
                                    "results": [
                                        {"item": {"source_ref": f"PRO-D-{i}"}, "status": "researched"}
                                        for i in range(1, 6)
                                    ] + [{
                                        "item": {"source_ref": "PRO-D-6-ERR"},
                                        "status": "error",
                                        "reason": "provider_timeout",
                                        "error": "ReadTimeout: PG17 backup drill error evidence",
                                    }],
                                },
                            }
                            prepared = CODEC.prepare_step_result_for_storage("daily_acquisition", step_payload, conn=chk)
                            encoded = CODEC.encode_step("daily_acquisition", json.dumps(prepared, ensure_ascii=False))
                            chk.execute(
                                """INSERT INTO worker_orchestrator_runs(id, mode, status, started_at, created_at, updated_at)
                                   VALUES('ORC-DRILL-1', 'execute', 'completed', '2026-12-05 12:00:00', '2026-12-05 12:00:00', '2026-12-05 12:01:00')"""
                            )
                            chk.execute(
                                """INSERT INTO worker_orchestrator_steps(
                                    id, run_id, step_index, step_name, status, result_json, started_at, finished_at, created_at, updated_at
                                ) VALUES('ORC-DRILL-1:01', 'ORC-DRILL-1', 1, 'daily_acquisition', 'completed', ?, '2026-12-05 12:00:00', '2026-12-05 12:01:00', '2026-12-05 12:00:00', '2026-12-05 12:01:00')""",
                                (encoded,),
                            )
                            chk.commit()
                        finally:
                            chk.close()

                        # Joint backup through UNIFIED make_backup(keep=2) using least-privilege
                        # CRM_PG_BACKUP_ENV_FILE (crm_readonly) while runtime conn is crm_app (Item 2 & 3)!
                        backup_root = Path(tmpdir) / "pg_joint_backups"
                        status_file = Path(tmpdir) / "backup_status.json"
                        alerts_file = Path(tmpdir) / "backup_alerts.jsonl"
                        readonly_env_file = Path(tmpdir) / "test_readonly.env"
                        readonly_env_file.write_text(
                            "\n".join([
                                f"CRM_PG_HOST={root / 'socket'}",
                                f"CRM_PG_PORT={PG_CLUSTER.PG.PORT}",
                                "CRM_PG_DATABASE=postgres",
                                f"CRM_PG_SCHEMA={schema_name}",
                                "CRM_PG_USER=crm_readonly",
                                f"CRM_PG_PASSWORD={passwords['crm_readonly']}",
                            ]) + "\n",
                            encoding="utf-8",
                        )
                        os.chmod(readonly_env_file, 0o600)

                        old_pg_bkp_dir = BACKUP.PG_BACKUP_DIR
                        old_status_file = BACKUP.BACKUP_STATUS_FILE
                        old_alerts_file = BACKUP.BACKUP_ALERTS_FILE
                        BACKUP.PG_BACKUP_DIR = str(backup_root)
                        BACKUP.BACKUP_STATUS_FILE = str(status_file)
                        BACKUP.BACKUP_ALERTS_FILE = str(alerts_file)
                        try:
                            # Item 3: Verify formal CRM_PG_DSN parsing & target mismatch fail-closed
                            dsn_str = (
                                f"host={root / 'socket'} port={PG_CLUSTER.PG.PORT} "
                                f"dbname=postgres user=crm_readonly password={passwords['crm_readonly']}"
                            )
                            dsn_check_conn = open_pg_connection()
                            try:
                                with mock.patch.dict(
                                    os.environ,
                                    {
                                        "CRM_PG_DSN": dsn_str,
                                        "CRM_PG_SCHEMA": schema_name,
                                        "CRM_PG_HOST": "",
                                        "CRM_PG_DATABASE": "",
                                        "CRM_PG_USER": "",
                                        "CRM_PG_PASSWORD": "",
                                    },
                                ):
                                    p_dsn = BACKUP._resolve_pg_params(dsn_check_conn)
                                    self.assertEqual(p_dsn["user"], "crm_readonly")
                                    self.assertEqual(p_dsn["database"], "postgres")
                                    self.assertEqual(p_dsn["schema"], schema_name)
                                with self.assertRaises(RuntimeError) as mm:
                                    BACKUP._resolve_pg_params(dsn_check_conn, database="wrong_db")
                                self.assertIn("database mismatch", str(mm.exception))
                            finally:
                                dsn_check_conn.close()

                            # Item 2: Verify backup failure writes structured alert & increments consecutive_failures
                            with mock.patch.dict(
                                os.environ,
                                {**app_env, "CRM_DB": str(fake_db_file), "CRM_PG_BACKUP_ENV_FILE": str(Path(tmpdir) / "missing.env")},
                            ):
                                with self.assertRaises(RuntimeError):
                                    BACKUP.make_backup(keep=2)
                                close_pg_pools()
                            fail_state = json.loads(status_file.read_text(encoding="utf-8"))
                            self.assertFalse(fail_state["ok"])
                            self.assertEqual(fail_state["consecutive_failures"], 1)
                            self.assertTrue(alerts_file.is_file())
                            self.assertIn("crm_backup_failed", alerts_file.read_text(encoding="utf-8"))

                            # Item 2: Web/API runtime uses crm_app + CRM_PG_BACKUP_ENV_FILE=crm_readonly (least privilege!)
                            with mock.patch.dict(
                                os.environ,
                                {**app_env, "CRM_DB": str(fake_db_file), "CRM_PG_BACKUP_ENV_FILE": str(readonly_env_file)},
                            ):
                                with mock.patch.object(BACKUP, "_find_pg_tool", side_effect=lambda name, pb=None: str(PG17_BIN / name)):
                                    bkp1 = BACKUP.make_backup(keep=2)
                                    bkp2 = BACKUP.make_backup(keep=2)
                                    bkp = BACKUP.make_backup(keep=2)
                                    listed = BACKUP.list_backups()
                                close_pg_pools()
                            self.assertEqual(bkp["engine"], "postgresql")
                            self.assertEqual(bkp["backup_role"], "crm_readonly")
                            self.assertEqual(bkp["kept"], 2)
                            self.assertEqual(len(bkp["removed"]), 1)
                            self.assertEqual(bkp["removed"][0], bkp1["file"])
                            self.assertEqual(len(listed), 2)
                            self.assertEqual(bkp["manifest"]["backup_role"], "crm_readonly")
                            self.assertEqual(bkp["manifest"]["cold_verify_before_backup"]["failed_count"], 0)
                            self.assertGreaterEqual(bkp["manifest"]["cold_verify_before_backup"]["verified_refs"], 1)
                            ok_state = json.loads(status_file.read_text(encoding="utf-8"))
                            self.assertTrue(ok_state["ok"])
                            self.assertEqual(ok_state["consecutive_failures"], 0)
                            self.assertEqual(ok_state["backup_role"], "crm_readonly")

                            # P1-03 Guard 1: Refuses to restore into non-empty target schema!
                            with mock.patch.dict(os.environ, {**migrator_env, "CRM_DB": str(fake_db_file)}):
                                m_nonempty = open_pg_connection()
                                try:
                                    with self.assertRaises(RuntimeError) as ctx:
                                        BACKUP.restore_pg_joint_backup(
                                            bkp["bundle_dir"],
                                            m_nonempty,
                                            pg_bin=PG17_BIN,
                                        )
                                    self.assertIn("non-empty target schema", str(ctx.exception))
                                finally:
                                    m_nonempty.close()
                                    close_pg_pools()

                            # Simulate total disaster: DROP SCHEMA CASCADE + destroy .worker_archive
                            orig_archive = Path(str(fake_db_file.resolve()) + ".worker_archive")
                            self.assertTrue(orig_archive.is_dir())
                            shutil.rmtree(orig_archive)
                            with closing(PG_CLUSTER.PG.connect(root)) as admin:
                                with admin.transaction():
                                    admin.execute(f"DROP SCHEMA {schema_name} CASCADE")

                            # Restore with --single-transaction + official grant_converged_roles()
                            restored_db_marker = Path(tmpdir) / "restored_lanjing_crm.db"
                            restored_db_marker.write_text("", encoding="utf-8")
                            DB_MOD.DB_PATH = str(restored_db_marker)
                            with mock.patch.dict(os.environ, {**migrator_env, "CRM_DB": str(restored_db_marker)}):
                                m_rst = open_pg_connection()
                                try:
                                    rst = BACKUP.restore_pg_joint_backup(
                                        bkp["bundle_dir"],
                                        m_rst,
                                        host=str(root / "socket"),
                                        port=PG_CLUSTER.PG.PORT,
                                        database="postgres",
                                        user="crm_migrator",
                                        password=passwords["crm_migrator"],
                                        pg_bin=PG17_BIN,
                                        owner_role="crm_migrator",
                                        app_role="crm_app",
                                        readonly_role="crm_readonly",
                                    )
                                    self.assertTrue(rst["ok"])
                                    self.assertIn("app:crm_app", rst["grants_applied"])
                                    self.assertIn("readonly:crm_readonly", rst["grants_applied"])
                                    self.assertTrue(rst["cold_verify_after_restore"]["ok"])
                                    self.assertEqual(rst["cold_verify_after_restore"]["failed_count"], 0)
                                finally:
                                    m_rst.close()
                                    close_pg_pools()

                            # Item 1: POSITIVE + NEGATIVE (reverse) privilege verification using crm_app!
                            import psycopg
                            with mock.patch.dict(os.environ, {**app_env, "CRM_DB": str(restored_db_marker)}):
                                app_rst = open_pg_connection()
                                try:
                                    # Positive: business table read, archive DML, allocate_display_id, cold archive decode
                                    self.assertEqual(
                                        app_rst.execute("SELECT name FROM customers WHERE id='C-CL1'").fetchone()["name"],
                                        "Berlin Chem GmbH",
                                    )
                                    alloc_val = app_rst._pg_conn.execute(
                                        f"SELECT {schema_name}.allocate_display_id('email_outbox')"
                                    ).fetchone()[0]
                                    self.assertGreaterEqual(int(alloc_val), 1)
                                    app_rst._pg_conn.commit()

                                    app_rst.execute(
                                        """INSERT INTO deleted_email_review_archives(
                                            id, email_id, customer_id, source_table, row_count,
                                            snapshot_json, deleted_by, deleted_at, reason
                                        ) VALUES('DRA-APP-CHK', 'EML-CHK', 'C-CL1', 'test', 1, '[]', 'app', '2026-12-05', 'chk')"""
                                    )
                                    app_rst.commit()
                                    app_rst.execute("DELETE FROM deleted_email_review_archives WHERE id='DRA-APP-CHK'")
                                    app_rst.commit()

                                    # Negative 1: display_id_counters MUST be denied directly to crm_app!
                                    with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                                        app_rst._pg_conn.execute(f"SELECT * FROM {schema_name}.display_id_counters")
                                    app_rst._pg_conn.rollback()

                                    # Negative 2: aq04b_feedback_reviews allows INSERT/SELECT, MUST deny UPDATE & DELETE!
                                    with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                                        app_rst._pg_conn.execute(f"UPDATE {schema_name}.aq04b_feedback_reviews SET note='x'")
                                    app_rst._pg_conn.rollback()
                                    with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                                        app_rst._pg_conn.execute(f"DELETE FROM {schema_name}.aq04b_feedback_reviews")
                                    app_rst._pg_conn.rollback()

                                    # Negative 3: provider_call_audit MUST deny DELETE!
                                    with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                                        app_rst._pg_conn.execute(f"DELETE FROM {schema_name}.provider_call_audit")
                                    app_rst._pg_conn.rollback()

                                    # Negative 4: sequences MUST NOT grant UPDATE to crm_app (only USAGE, SELECT)!
                                    seq_row = app_rst._pg_conn.execute(
                                        """SELECT c.relname FROM pg_class c
                                           JOIN pg_namespace n ON n.oid = c.relnamespace
                                           WHERE n.nspname = %s AND c.relkind = 'S'
                                           ORDER BY c.relname LIMIT 1""",
                                        (schema_name,),
                                    ).fetchone()
                                    self.assertIsNotNone(seq_row)
                                    seq_name = seq_row[0]
                                    has_seq_usage = app_rst._pg_conn.execute(
                                        "SELECT has_sequence_privilege('crm_app', %s, 'USAGE')",
                                        (f"{schema_name}.{seq_name}",),
                                    ).fetchone()[0]
                                    has_seq_update = app_rst._pg_conn.execute(
                                        "SELECT has_sequence_privilege('crm_app', %s, 'UPDATE')",
                                        (f"{schema_name}.{seq_name}",),
                                    ).fetchone()[0]
                                    self.assertTrue(has_seq_usage)
                                    self.assertFalse(has_seq_update, f"crm_app must NOT have UPDATE on sequence {seq_name}")
                                    app_rst._pg_conn.rollback()

                                    # Negative 5: crm_app MUST still be denied DDL
                                    with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                                        app_rst._pg_conn.execute(f"CREATE TABLE {schema_name}.forbidden_ddl_test(x INT)")
                                    app_rst._pg_conn.rollback()

                                    # Positive: cold archive integrity & lossless timeout error decode
                                    app_cold = COLD.verify_integrity(app_rst)
                                    self.assertTrue(app_cold["ok"])
                                    self.assertEqual(app_cold["failed_count"], 0)
                                    raw_step = app_rst.execute(
                                        "SELECT result_json FROM worker_orchestrator_steps WHERE id='ORC-DRILL-1:01'"
                                    ).fetchone()["result_json"]
                                    full = json.loads(
                                        CODEC.decode_step("daily_acquisition", raw_step, conn=app_rst, restore_cold=True)
                                    )
                                    self.assertEqual(len(full["result"]["results"]), 6)
                                    self.assertEqual(full["result"]["results"][5]["item"]["source_ref"], "PRO-D-6-ERR")
                                    self.assertIn("PG17 backup drill error evidence", full["result"]["results"][5]["error"])
                                finally:
                                    app_rst.close()
                                    close_pg_pools()

                            # Item 1: Verify crm_readonly can SELECT display_id_counters & is denied DML!
                            ro_env = {
                                **base_env,
                                "CRM_DB": str(restored_db_marker),
                                "CRM_PG_USER": "crm_readonly",
                                "CRM_PG_PASSWORD": passwords["crm_readonly"],
                            }
                            with mock.patch.dict(os.environ, ro_env):
                                ro_rst = open_pg_connection()
                                try:
                                    cnt_rows = ro_rst._pg_conn.execute(
                                        f"SELECT COUNT(*) FROM {schema_name}.display_id_counters"
                                    ).fetchone()[0]
                                    self.assertGreaterEqual(int(cnt_rows), 1)
                                    with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                                        ro_rst._pg_conn.execute(f"DELETE FROM {schema_name}.customers")
                                    ro_rst._pg_conn.rollback()
                                finally:
                                    ro_rst.close()
                                    close_pg_pools()
                        finally:
                            BACKUP.PG_BACKUP_DIR = old_pg_bkp_dir
                            BACKUP.BACKUP_STATUS_FILE = old_status_file
                            BACKUP.BACKUP_ALERTS_FILE = old_alerts_file
                    finally:
                        DB_MOD.DB_PATH = old_db_path
                        close_pg_pools()


if __name__ == "__main__":
    unittest.main()
