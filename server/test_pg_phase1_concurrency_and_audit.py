"""Phase 1 audit remediation tests: P0-01 (real PG concurrency), P0-02, P0-03, P1-06."""
from __future__ import annotations

import concurrent.futures
import datetime as dt
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import db
import orchestrator_cold_store as COLD
import orchestrator_log_codec as CODEC
import orchestrator_log_lifecycle as LIFECYCLE
import pg_advisory_locks as PG_LOCKS
import prospect_research_continuity as RC


class Phase1AuditRemediationTests(unittest.TestCase):
    def test_pg_advisory_lock_registry_has_no_duplicates(self):
        vals = list(PG_LOCKS.ALL_REGISTERED_LOCKS.values())
        self.assertEqual(len(vals), len(set(vals)), f"Duplicate lock IDs: {PG_LOCKS.ALL_REGISTERED_LOCKS}")
        self.assertEqual(PG_LOCKS.PROSPECT_BUDGET_RESERVE_LOCK, 76431009)
        self.assertEqual(PG_LOCKS.MAILBOX_SCHEDULE_LOCK_NS, 76431010)

    def test_p0_02_and_p1_06_strict_formula_and_today_exclusion(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.row_factory = sqlite3.Row
        db.init_db(conn)
        # Empty prospect_candidates -> real 0 stock -> triage_daily_cap == 0 (never 75)
        snap0 = RC.budget_snapshot(conn, day="2026-12-05", timezone="Asia/Shanghai", hard_cap=300)
        self.assertEqual(snap0["stock_backlog"], 0)
        self.assertFalse(snap0["stock_stats_failed"])
        self.assertEqual(snap0["triage_daily_cap"], 0)

        # Insert 20 pre-today stock candidates AND 10 today newly discovered candidates
        for i in range(20):
            conn.execute(
                """INSERT INTO prospect_candidates(id, company_name, country, discovery_status, contact_research_status, created_at)
                   VALUES(?, ?, 'Germany', 'discovered', 'not_started', '2026-12-04 10:00:00')""",
                (f"PRO-OLD-{i}", f"Old GmbH {i}"),
            )
        for i in range(10):
            conn.execute(
                """INSERT INTO prospect_candidates(id, company_name, country, discovery_status, contact_research_status, created_at)
                   VALUES(?, ?, 'Germany', 'discovered', 'not_started', '2026-12-05 09:00:00')""",
                (f"PRO-NEW-{i}", f"New GmbH {i}"),
            )
        conn.commit()
        stock, disc, failed = RC._live_pool_counts(conn, "2026-12-05")
        self.assertFalse(failed)
        self.assertEqual(stock, 20)   # Today's 10 new prospects MUST NOT pollute stock count
        self.assertEqual(disc, 10)
        snap20 = RC.budget_snapshot(conn, day="2026-12-05", timezone="Asia/Shanghai", hard_cap=300)
        self.assertEqual(snap20["triage_daily_cap"], 5)  # ceil(20 * 0.25) == 5, NOT 8!

        # Query failure must fail conservatively to 0
        with patch.object(RC, "_live_pool_counts", return_value=(0, 0, True)):
            snap_fail = RC.budget_snapshot(conn, day="2026-12-05", timezone="Asia/Shanghai", hard_cap=300)
            self.assertTrue(snap_fail["stock_stats_failed"])
            self.assertEqual(snap_fail["triage_daily_cap"], 0)

    def test_p0_03_lossless_cold_archive_error_preservation_and_backup_restore(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "test_crm.db"
            conn = sqlite3.connect(str(db_path))
            self.addCleanup(conn.close)
            conn.row_factory = sqlite3.Row
            db.init_db(conn)
            # Construct 6 task results where #6 has a Provider timeout error
            results = [
                {"item": {"source_ref": f"PRO-{i}", "state": "contacts"}, "status": "researched", "research": {"action": "done"}}
                for i in range(1, 6)
            ]
            results.append({
                "item": {"source_ref": "PRO-6-TIMEOUT", "state": "contacts"},
                "status": "error",
                "reason": "provider_timeout",
                "error": "ReadTimeout: Neon timed out after 45s",
            })
            payload = {
                "ok": True,
                "discovery_run_id": "DRN-999",
                "result": {"run_id": "AWR-999", "results": results},
                "preview": {"run": {"id": "ACQ-99", "business_date": "2026-12-05"}, "metrics": {"researched": 5}, "inventory": {"x": 1}, "huge": "x" * 5000},
            }
            stored = CODEC.prepare_step_result_for_storage("daily_acquisition", payload, conn=conn)
            # 1) Hot JSON preserves ALL 6 item_ids AND the full timeout error of item #6!
            res_summary = stored["result"]["results"]
            self.assertEqual(res_summary["count"], 6)
            self.assertIn("PRO-6-TIMEOUT", res_summary["item_ids"])
            self.assertEqual(len(res_summary["item_ids"]), 6)
            self.assertEqual(len(res_summary["non_ok_items"]), 1)
            self.assertEqual(res_summary["non_ok_items"][0]["id"], "PRO-6-TIMEOUT")
            self.assertIn("ReadTimeout", res_summary["non_ok_items"][0]["error"])
            self.assertIn("_cold_archive_ref", stored)

            # 2) Encode -> persist -> decode hot vs decode full lossless cold restore
            encoded = CODEC.encode_step("daily_acquisition", json.dumps(stored, ensure_ascii=False))
            conn.execute(
                """INSERT INTO worker_orchestrator_runs(id, mode, status, started_at, created_at, updated_at)
                   VALUES('WOR-T1', 'execute', 'completed', '2026-12-05 10:00:00', '2026-12-05 10:00:00', '2026-12-05 10:01:00')"""
            )
            conn.execute(
                """INSERT INTO worker_orchestrator_steps(id, run_id, step_index, step_name, status, started_at, finished_at, result_json, created_at, updated_at)
                   VALUES('WOR-T1:01', 'WOR-T1', 1, 'daily_acquisition', 'completed', '2026-12-05 10:00:00', '2026-12-05 10:01:00', ?, '2026-12-05 10:00:00', '2026-12-05 10:01:00')""",
                (encoded,),
            )
            conn.commit()
            hot_decoded = json.loads(CODEC.decode_step("daily_acquisition", encoded, conn=conn, restore_cold=False))
            self.assertIn("_cold_archive_ref", hot_decoded)
            full_restored = json.loads(CODEC.decode_step("daily_acquisition", encoded, conn=conn, restore_cold=True))
            self.assertEqual(full_restored, payload)

            # 3) Cold archive integrity verification, backup, and restore
            integ = COLD.verify_integrity(conn)
            self.assertTrue(integ["ok"])
            self.assertEqual(integ["verified_refs"], 1)
            bak_dir = Path(tmpdir) / "cold_backup"
            bak = COLD.backup_archive(conn, bak_dir)
            self.assertTrue(bak["ok"])
            self.assertEqual(bak["copied"], 1)

            # 4) Cold archive failure MUST fallback to full untrimmed payload (zero loss!)
            with patch.object(COLD, "put", side_effect=OSError("disk full")):
                fallback = CODEC.prepare_step_result_for_storage("daily_acquisition", payload, conn=conn)
                self.assertEqual(fallback, payload)
                self.assertEqual(len(fallback["result"]["results"]), 6)

            # 5) Hydrate backup standalone DB restores nested _cold_archive_ref inline
            snap_db = Path(tmpdir) / "snapshot.db"
            snap_conn = sqlite3.connect(str(snap_db))
            self.addCleanup(snap_conn.close)
            conn.backup(snap_conn)
            hydrated = LIFECYCLE.hydrate_backup(conn, snap_conn)
            self.assertEqual(hydrated, 1)
            row_after = snap_conn.execute("SELECT result_json FROM worker_orchestrator_steps WHERE id='WOR-T1:01'").fetchone()[0]
            self.assertEqual(json.loads(CODEC.decode_step("daily_acquisition", row_after, conn=snap_conn)), payload)

    def test_p0_01_real_postgres_concurrent_budget_reservation_never_oversubscribes(self):
        from contextlib import closing
        import sys
        import database_access as DB_ACCESS
        from database_runtime_factory import close_pg_pools, open_pg_connection

        pg_bin = None
        env_bin = os.environ.get("PG_BIN")
        if env_bin and (Path(env_bin) / "initdb").exists():
            pg_bin = Path(env_bin)
        else:
            for base in [
                Path(__file__).resolve().parent.parent,
                Path("/Users/liyuekun/chem_research/customer-crm"),
            ]:
                for rel in (
                    "runtime/pg_rehearsal/pg17/install/bin",
                    "runtime/pg17_prod/pg17/install/bin",
                ):
                    cand = base / rel
                    if (cand / "initdb").exists():
                        pg_bin = cand
                        break
                if pg_bin is not None:
                    break
        if pg_bin is None:
            self.skipTest("Isolated PG17 toolchain (initdb) not found")

        scripts_dir = str(Path(__file__).resolve().parent.parent / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import postgres_isolated_rehearsal as PG_CLUSTER
        from postgres_schema_installer import install_schema, provision_three_roles

        with PG_CLUSTER.cluster(pg_bin) as root:
            with closing(PG_CLUSTER.PG.connect(root)) as admin:
                with admin.transaction():
                    admin.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
                    passwords = provision_three_roles(admin)
                    admin.execute("GRANT CREATE ON DATABASE postgres TO crm_migrator")

            base_env = {
                "CRM_DB_ENGINE": "postgresql",
                "CRM_PG_HOST": str(root / "socket"),
                "CRM_PG_PORT": str(PG_CLUSTER.PG.PORT),
                "CRM_PG_DATABASE": "postgres",
                "CRM_PG_SCHEMA": "crm_p001_test",
            }
            with patch.dict(os.environ, {**base_env, "CRM_PG_USER": "crm_migrator", "CRM_PG_PASSWORD": passwords["crm_migrator"]}):
                m_conn = open_pg_connection()
                try:
                    with DB_ACCESS.begin_write(m_conn):
                        install_schema(
                            m_conn,
                            schema="crm_p001_test",
                            owner_role="crm_migrator",
                            app_role="crm_app",
                            readonly_role="crm_readonly",
                            apply_three_roles=True,
                        )
                    m_conn._pg_conn.execute("""
                        CREATE TABLE IF NOT EXISTS crm_p001_test.prospect_candidates (
                            id TEXT PRIMARY KEY,
                            company_name TEXT,
                            country TEXT,
                            crm_customer_id TEXT,
                            discovery_status TEXT,
                            contact_research_status TEXT,
                            created_at TEXT
                        )
                    """)
                    m_conn._pg_conn.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA crm_p001_test TO crm_app")
                    m_conn._pg_conn.commit()
                finally:
                    m_conn.close()
                    close_pg_pools()

            with tempfile.TemporaryDirectory() as tmpdir:
                limits_file = Path(tmpdir) / "crm_account_limits.json"
                limits_file.write_text(json.dumps({
                    "version": 5,
                    "mode": "company",
                    "modes": {"email": "per_account", "whatsapp": "per_account", "procurement_daily": "per_account", "prospect_daily": "company"},
                    "defaults": {"email": 25, "whatsapp": 8, "procurement_daily": 100, "prospect_daily": 40},
                    "history": [],
                }), encoding="utf-8")

                app_env = {
                    **base_env,
                    "CRM_PG_USER": "crm_app",
                    "CRM_PG_PASSWORD": passwords["crm_app"],
                    "CRM_PG_POOL_MIN": "2",
                    "CRM_PG_POOL_MAX": "12",
                    "CRM_ACCOUNT_LIMITS_FILE": str(limits_file),
                }
                with patch.dict(os.environ, app_env):
                    try:
                        setup = open_pg_connection()
                        try:
                            setup.execute("BEGIN IMMEDIATE")
                            # Seed 12 pre-today stock prospects -> approved cap = ceil(12 * 0.25) = 3!
                            for i in range(12):
                                setup.execute(
                                    """INSERT INTO prospect_candidates(id, company_name, country, discovery_status, contact_research_status, created_at)
                                       VALUES(?, ?, 'Germany', 'discovered', 'not_started', '2026-12-04 10:00:00')""",
                                    (f"PRO-PG-{i}", f"PG GmbH {i}"),
                                )
                            # 8 separate active runs prove cross-run global advisory lock (76431009)
                            for i in range(8):
                                setup.execute(
                                    """INSERT INTO agent_work_runs(id, status, requested_limit, actor, started_at, result_json)
                                       VALUES(?, 'running', 1, 'daily_acquisition', '2026-10-26 12:00:00', '{"prospect_budget_ledger":1,"results":[]}')""",
                                    (f"AWR-PG-{i}",),
                                )
                            setup.commit()
                        finally:
                            setup.close()

                        barrier = threading.Barrier(8)

                        def worker(idx: int):
                            c = open_pg_connection()
                            try:
                                barrier.wait(timeout=10)
                                item = {"source_ref": f"PRO-PG-{idx}", "state": "review_triage"}
                                return RC.reserve(c, f"AWR-PG-{idx}", item, stock_backlog=12, today_discovered=0)
                            finally:
                                c.close()

                        with patch("daily_acquisition_service.get_policy", return_value={"timezone": "Asia/Shanghai", "daily_research_hard_cap": 40}), \
                             patch("daily_acquisition_service.business_date", return_value="2026-10-26"), \
                             patch("daily_acquisition_service._funnel_metrics", return_value={"researched": 0, "discovered": 0}):
                            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                                outcomes = list(pool.map(worker, range(8)))

                        admitted = [o for o in outcomes if o is not None]
                        rejected = [o for o in outcomes if o is None]
                        # Strictly ceil(12 * 0.25) = 3 admitted, 5 rejected — ZERO over-allocation under 8-way PG concurrency!
                        self.assertEqual(len(admitted), 3, f"Expected exactly 3 admitted under real PG concurrency, got {len(admitted)}")
                        self.assertEqual(len(rejected), 5)
                    finally:
                        close_pg_pools()


if __name__ == "__main__":
    unittest.main()
