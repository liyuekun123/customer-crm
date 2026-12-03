"""Stage 6 (P3-5) PostgreSQL 17 full business, concurrency, and durability acceptance suite.

Exercises under converged 3-role PostgreSQL runtime (crm_app + psycopg_pool):
1. Multi-thread concurrent IdGen allocations (8 threads x 15 = 120 IDs, zero duplicates/gaps)
2. Concurrent approval cap admission race (reserve_approval_write + approval_budget_service, zero overshoot)
3. Cross-channel active_task_reservations mutual exclusion under race + release on terminal status
4. Concurrent task claiming (CLAIM atomic CAS across 8 worker threads, at-most-once ownership)
5. Lock timeout (55P03), deadlock (40P01), pool saturation (PoolTimeout), & backend kill auto-heal
6. Stale/orphaned orchestrator run startup recovery + full 12-step run_once + FastAPI health check
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
import os
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import database_access as DB_ACCESS
from database_runtime_factory import close_pg_pools, open_pg_connection
import db


def _find_pg_bin() -> Path | None:
    env_bin = os.environ.get("PG_BIN")
    if env_bin and (Path(env_bin) / "initdb").exists():
        return Path(env_bin)
    for base in Path(__file__).resolve().parents:
        cand = base / "runtime" / "pg_rehearsal" / "pg17" / "install" / "bin"
        if (cand / "initdb").exists():
            return cand
    return None


def _psycopg_available() -> bool:
    try:
        import psycopg  # noqa: F401
        import psycopg_pool  # noqa: F401
        return True
    except ImportError:
        return False


@unittest.skipUnless(_psycopg_available() and _find_pg_bin() is not None, "PG 17 toolchain + psycopg required")
class PostgresP35AcceptanceTests(unittest.TestCase):
    def test_concurrency_locking_pool_recovery_and_end_to_end_durability(self):
        import psycopg
        from psycopg_pool import PoolTimeout

        scripts_dir = str(Path(__file__).resolve().parent.parent / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import postgres_isolated_rehearsal as PG_CLUSTER
        from postgres_schema_installer import install_schema, provision_three_roles

        pg_bin = _find_pg_bin()
        assert pg_bin is not None
        with PG_CLUSTER.cluster(pg_bin) as root:
            with closing(PG_CLUSTER.PG.connect(root)) as admin:
                with admin.transaction():
                    admin.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
                    passwords = provision_three_roles(admin)
                    admin.execute("GRANT CREATE ON DATABASE postgres TO crm_migrator")

            with patch.dict(
                os.environ,
                {
                    "CRM_DB_ENGINE": "postgresql",
                    "CRM_PG_HOST": str(root / "socket"),
                    "CRM_PG_PORT": str(PG_CLUSTER.PG.PORT),
                    "CRM_PG_DATABASE": "postgres",
                    "CRM_PG_USER": "crm_migrator",
                    "CRM_PG_PASSWORD": passwords["crm_migrator"],
                    "CRM_PG_SCHEMA": "crm_p35_test",
                },
            ):
                m_conn = open_pg_connection()
                try:
                    with DB_ACCESS.begin_write(m_conn):
                        install_schema(
                            m_conn,
                            schema="crm_p35_test",
                            owner_role="crm_migrator",
                            app_role="crm_app",
                            readonly_role="crm_readonly",
                            apply_three_roles=True,
                        )
                finally:
                    m_conn.close()
                    close_pg_pools()

            app_env = {
                "CRM_DB_ENGINE": "postgresql",
                "CRM_PG_HOST": str(root / "socket"),
                "CRM_PG_PORT": str(PG_CLUSTER.PG.PORT),
                "CRM_PG_DATABASE": "postgres",
                "CRM_PG_USER": "crm_app",
                "CRM_PG_PASSWORD": passwords["crm_app"],
                "CRM_PG_SCHEMA": "crm_p35_test",
                "CRM_PG_POOL_MIN": "2",
                "CRM_PG_POOL_MAX": "10",
                "CRM_PG_LOCK_TIMEOUT_MS": "3000",
                "CRM_PG_STATEMENT_TIMEOUT_MS": "15000",
            }
            with patch.dict(os.environ, app_env):
                try:
                    c0 = db.get_conn()
                    try:
                        db.init_db(c0)
                    finally:
                        c0.close()

                    # ---------------------------------------------------------
                    # 1. Concurrent IdGen allocation (8 threads x 15 = 120 IDs)
                    # ---------------------------------------------------------
                    barrier_id = threading.Barrier(8)

                    def alloc_worker(_idx: int) -> list[str]:
                        barrier_id.wait()
                        out = []
                        for _ in range(15):
                            c = db.get_conn()
                            try:
                                with DB_ACCESS.begin_write(c):
                                    out.append(db.IdGen(c, "customers", "CUS").next())
                            finally:
                                c.close()
                        return out

                    with ThreadPoolExecutor(max_workers=8) as ex:
                        batches = list(ex.map(alloc_worker, range(8)))
                    all_ids = [x for b in batches for x in b]
                    self.assertEqual(len(all_ids), 120)
                    self.assertEqual(len(set(all_ids)), 120)
                    expected_ids = [f"CUS-{i:04d}" for i in range(1, 121)]
                    self.assertEqual(sorted(all_ids), expected_ids)

                    # Seed base customer + contact + tasks for race tests
                    c_seed = db.get_conn()
                    try:
                        with DB_ACCESS.begin_write(c_seed):
                            c_seed.execute(
                                """INSERT INTO customers(id, name, domain, country, owner_user_id, status, excluded, created_at, updated_at)
                                   VALUES('CUS-RACE-1', 'Race Polymer GmbH', 'racepolymer.de', 'Germany', 'usr_alex', '待开发', 0, '2026-12-02 10:00:00', '2026-12-02 10:00:00')"""
                            )
                            c_seed.execute(
                                """INSERT INTO contacts(id, customer_id, name, email, whatsapp, verify_result, email_mx, is_do_not_send)
                                   VALUES('CON-RACE-1', 'CUS-RACE-1', 'Buyer One', 'buyer@racepolymer.de', '+491701234567', '通过', 1, 0)"""
                            )
                            c_seed.execute(
                                """INSERT INTO tasks(id, customer_id, action, status, kind, priority, is_send, requires_approval, created_at, updated_at)
                                   VALUES('TSK-MUTEX-1', 'CUS-RACE-1', 'Send intro', 'open', 'action', 'A', 1, 1, '2026-12-02 10:00:00', '2026-12-02 10:00:00')"""
                            )
                            for i in range(1, 6):
                                c_seed.execute(
                                    """INSERT INTO tasks(id, customer_id, action, status, kind, priority, processing_state, is_send, created_at, updated_at)
                                       VALUES(?, 'CUS-RACE-1', 'Auto work', 'open', 'action', 'A', 'idle', 0, '2026-12-02 10:00:00', '2026-12-02 10:00:00')""",
                                    (f"TSK-CLAIM-{i}",),
                                )
                    finally:
                        c_seed.close()

                    # ---------------------------------------------------------
                    # 2. Concurrent approval cap admission race (10 threads, cap=4)
                    # ---------------------------------------------------------
                    import approval_budget_service as BUDGET

                    with (
                        patch.object(BUDGET, "EMAIL_CAP", 4),
                        patch.object(BUDGET, "TOTAL_CAP", 4),
                    ):
                        barrier_cap = threading.Barrier(10)

                        def cap_worker(idx: int) -> bool:
                            barrier_cap.wait()
                            c = db.get_conn()
                            try:
                                DB_ACCESS.reserve_approval_write(c)
                                chk = BUDGET.check(c, "email", customer_id="CUS-RACE-1")
                                if not chk["allowed"]:
                                    c.rollback()
                                    return False
                                c.execute(
                                    """INSERT INTO email_outbox(id, customer_id, contact_id, to_addr, subject, body_text, status, approval_status, sales_owner_user_id, created_at, updated_at)
                                       VALUES(?, 'CUS-RACE-1', 'CON-RACE-1', 'buyer@racepolymer.de', 'Cap race', 'Body', 'awaiting_approval', 'awaiting_approval', 'usr_alex', '2026-12-02 10:05:00', '2026-12-02 10:05:00')""",
                                    (f"EML-CAP-{idx}",),
                                )
                                c.commit()
                                return True
                            except BaseException:
                                c.rollback()
                                raise
                            finally:
                                c.close()

                        with ThreadPoolExecutor(max_workers=10) as ex:
                            cap_outcomes = list(ex.map(cap_worker, range(10)))

                    self.assertEqual(sum(cap_outcomes), 4)
                    c_verify = db.get_conn()
                    try:
                        pending_cnt = DB_ACCESS.pending_approval_count(c_verify, "email_outbox")
                        self.assertEqual(pending_cnt, 4)
                        with DB_ACCESS.begin_write(c_verify):
                            c_verify.execute("UPDATE email_outbox SET status='cancelled', approval_status='rejected' WHERE id LIKE 'EML-CAP-%'")
                    finally:
                        c_verify.close()

                    # ---------------------------------------------------------
                    # 3. Cross-channel active_task_reservations mutual exclusion race
                    # ---------------------------------------------------------
                    barrier_mx = threading.Barrier(6)

                    def mutex_worker(idx: int) -> str:
                        barrier_mx.wait()
                        c = db.get_conn()
                        try:
                            with DB_ACCESS.begin_write(c):
                                if idx % 2 == 0:
                                    c.execute(
                                        """INSERT INTO email_outbox(id, customer_id, contact_id, task_id, to_addr, subject, body_text, status, approval_status, created_at, updated_at)
                                           VALUES(?, 'CUS-RACE-1', 'CON-RACE-1', 'TSK-MUTEX-1', 'buyer@racepolymer.de', 'Race', 'Body', 'awaiting_approval', 'awaiting_approval', '2026-12-02 10:10:00', '2026-12-02 10:10:00')""",
                                        (f"EML-MX-{idx}",),
                                    )
                                    return f"email:{idx}"
                                else:
                                    c.execute(
                                        """INSERT INTO whatsapp_outbox(id, customer_id, contact_id, task_id, recipient_name, phone_e164, message, send_at_beijing, status, approval_status, content_hash, created_at, updated_at)
                                           VALUES(?, 'CUS-RACE-1', 'CON-RACE-1', 'TSK-MUTEX-1', 'Buyer One', '+491701234567', 'Hi', '2026-12-02 16:00', 'awaiting_approval', 'awaiting_approval', 'h1', '2026-12-02 10:10:00', '2026-12-02 10:10:00')""",
                                        (f"WA-MX-{idx}",),
                                    )
                                    return f"wa:{idx}"
                        except (psycopg.IntegrityError, psycopg.errors.RaiseException):
                            return "blocked"
                        finally:
                            c.close()

                    with ThreadPoolExecutor(max_workers=6) as ex:
                        mx_results = list(ex.map(mutex_worker, range(6)))
                    winners = [r for r in mx_results if r != "blocked"]
                    self.assertEqual(len(winners), 1)
                    self.assertEqual(mx_results.count("blocked"), 5)

                    # Releasing active reservation via terminal status allows new channel draft
                    c_rel = db.get_conn()
                    try:
                        with DB_ACCESS.begin_write(c_rel):
                            c_rel.execute("UPDATE email_outbox SET status='cancelled' WHERE task_id='TSK-MUTEX-1'")
                            c_rel.execute("UPDATE whatsapp_outbox SET status='cancelled' WHERE task_id='TSK-MUTEX-1'")
                            c_rel.execute(
                                """INSERT INTO whatsapp_outbox(id, customer_id, contact_id, task_id, recipient_name, phone_e164, message, send_at_beijing, status, approval_status, content_hash, created_at, updated_at)
                                   VALUES('WA-MX-AFTER', 'CUS-RACE-1', 'CON-RACE-1', 'TSK-MUTEX-1', 'Buyer One', '+491701234567', 'After cancel', '2026-12-02 16:00', 'awaiting_approval', 'awaiting_approval', 'h2', '2026-12-02 10:15:00', '2026-12-02 10:15:00')"""
                            )
                    finally:
                        c_rel.close()

                    # ---------------------------------------------------------
                    # 4. Concurrent task claiming (8 workers x 5 tasks -> exact 5 claims)
                    # ---------------------------------------------------------
                    import task_claim_repository as TCR

                    barrier_claim = threading.Barrier(8)

                    def claim_worker(w_idx: int) -> list[str]:
                        barrier_claim.wait()
                        claimed = []
                        for t_idx in range(1, 6):
                            tid = f"TSK-CLAIM-{t_idx}"
                            c = db.get_conn()
                            try:
                                with DB_ACCESS.begin_write(c):
                                    cur = TCR.CLAIM.execute(
                                        c,
                                        worker=f"worker-{w_idx}",
                                        stamp="2026-12-02 10:20:00",
                                        lease="2026-12-02 10:25:00",
                                        run=f"RUN-{w_idx}",
                                        id=tid,
                                        human=0,
                                    )
                                    if cur.rowcount == 1:
                                        claimed.append(tid)
                            finally:
                                c.close()
                        return claimed

                    with ThreadPoolExecutor(max_workers=8) as ex:
                        claim_lists = list(ex.map(claim_worker, range(8)))
                    flat_claims = [t for sub in claim_lists for t in sub]
                    self.assertEqual(len(flat_claims), 5)
                    self.assertEqual(sorted(flat_claims), [f"TSK-CLAIM-{i}" for i in range(1, 6)])

                    # ---------------------------------------------------------
                    # 5. Lock timeout (55P03), deadlock (40P01), PoolTimeout & kill heal
                    # ---------------------------------------------------------
                    # 5a. Lock timeout
                    c_hold = db.get_conn()
                    c_wait = db.get_conn()
                    try:
                        c_hold.execute("BEGIN IMMEDIATE")
                        c_hold.execute("UPDATE customers SET notes='locked' WHERE id='CUS-RACE-1'")
                        c_wait.execute("BEGIN IMMEDIATE")
                        c_wait.raw.execute("SET LOCAL lock_timeout = '150ms'")
                        with self.assertRaises(psycopg.errors.LockNotAvailable) as ctx_lt:
                            c_wait.execute("UPDATE customers SET notes='blocked' WHERE id='CUS-RACE-1'")
                        self.assertTrue(DB_ACCESS.is_lock_conflict(ctx_lt.exception))
                        c_wait.rollback()
                        c_hold.rollback()
                    finally:
                        c_wait.close()
                        c_hold.close()

                    # 5b. Deadlock detection (40P01)
                    c_dl1 = db.get_conn()
                    c_dl2 = db.get_conn()
                    try:
                        c_dl1.execute("BEGIN IMMEDIATE")
                        c_dl2.execute("BEGIN IMMEDIATE")
                        c_dl1.execute("UPDATE tasks SET note='d1' WHERE id='TSK-CLAIM-1'")
                        c_dl2.execute("UPDATE tasks SET note='d2' WHERE id='TSK-CLAIM-2'")
                        dl_errors: list[BaseException] = []

                        def dl_step1():
                            try:
                                c_dl1.execute("UPDATE tasks SET note='d1b' WHERE id='TSK-CLAIM-2'")
                            except BaseException as exc:
                                dl_errors.append(exc)

                        t_dl = threading.Thread(target=dl_step1)
                        t_dl.start()
                        time.sleep(0.15)
                        try:
                            c_dl2.execute("UPDATE tasks SET note='d2b' WHERE id='TSK-CLAIM-1'")
                        except BaseException as exc:
                            dl_errors.append(exc)
                        t_dl.join(timeout=5)
                        self.assertEqual(len(dl_errors), 1)
                        self.assertTrue(DB_ACCESS.is_lock_conflict(dl_errors[0]))
                        c_dl1.rollback()
                        c_dl2.rollback()
                    finally:
                        c_dl1.close()
                        c_dl2.close()

                    # 5c. Pool saturation & recovery (max_size=2, connect_timeout=1)
                    close_pg_pools()
                    sat_env = {
                        **app_env,
                        "CRM_PG_POOL_MIN": "1",
                        "CRM_PG_POOL_MAX": "2",
                        "CRM_PG_CONNECT_TIMEOUT": "1",
                    }
                    with patch.dict(os.environ, sat_env):
                        p1 = db.get_conn()
                        p2 = db.get_conn()
                        try:
                            with self.assertRaises(PoolTimeout):
                                _ = db.get_conn()
                        finally:
                            p1.close()
                        # Immediately after releasing p1, checkout succeeds again
                        p3 = db.get_conn()
                        try:
                            self.assertEqual(p3.execute("SELECT 1").fetchone()[0], 1)
                        finally:
                            p3.close()
                            p2.close()
                        close_pg_pools()

                    # 5d. Backend termination auto-heal via ConnectionPool.check_connection
                    victim = db.get_conn()
                    victim_pid = victim.execute("SELECT pg_backend_pid()").fetchone()[0]
                    victim.close()  # Returned to idle pool
                    with closing(PG_CLUSTER.PG.connect(root)) as admin:
                        admin.execute("SELECT pg_terminate_backend(%s)", (victim_pid,))
                    time.sleep(0.1)
                    healed = db.get_conn()
                    try:
                        self.assertEqual(healed.execute("SELECT count(*) FROM customers WHERE id='CUS-RACE-1'").fetchone()[0], 1)
                    finally:
                        healed.close()

                    # ---------------------------------------------------------
                    # 6. Stale Orchestrator crash recovery + full 12-step run_once + HTTP
                    # ---------------------------------------------------------
                    import app as APP_MOD
                    from fastapi.testclient import TestClient
                    import worker_orchestrator_service as ORCH

                    c_crash = db.get_conn()
                    try:
                        with DB_ACCESS.begin_write(c_crash):
                            c_crash.execute(
                                """INSERT INTO worker_orchestrator_runs(id, mode, status, requested_limit, requested_by, started_at, completed_steps, created_at, updated_at)
                                   VALUES('WOR-CRASH-1', 'execute', 'running', 5, 'orchestrator_background', '2026-12-02 09:00:00', 3, '2026-12-02 09:00:00', '2026-12-02 09:01:00')"""
                            )
                            c_crash.execute(
                                """INSERT INTO worker_orchestrator_steps(id, run_id, step_index, step_name, status, started_at, created_at, updated_at)
                                   VALUES('WOS-CRASH-1', 'WOR-CRASH-1', 4, 'commercial_progress_projector', 'running', '2026-12-02 09:01:00', '2026-12-02 09:01:00', '2026-12-02 09:01:00')"""
                            )
                    finally:
                        c_crash.close()

                    recovered_ids = ORCH.recover_orphaned_runs_on_startup()
                    self.assertEqual(recovered_ids, ["WOR-CRASH-1"])

                    with ExitStack() as stack:
                        stack.enter_context(
                            patch.object(ORCH.EMAIL_REPLY_SYNC, "sync_once", return_value={"ok": True, "checked": 0, "applied": 0})
                        )
                        stack.enter_context(
                            patch.object(ORCH.EMAIL_BOUNCE_SYNC, "sync_once", return_value={"ok": True, "checked": 0, "applied": 0})
                        )
                        stack.enter_context(
                            patch.object(ORCH.EMAIL_RESULT_SYNC, "sync_all", return_value={"ok": True, "checked": 0})
                        )
                        orch_res = ORCH.run_once(limit=2, requested_by="orchestrator_background")
                    self.assertTrue(orch_res["ok"])
                    self.assertEqual(len(orch_res["steps"]), 12)
                    self.assertTrue(all(s["status"] == "completed" for s in orch_res["steps"]))

                    with TestClient(APP_MOD.app) as client:
                        r_stats = client.get("/api/stats")
                        self.assertEqual(r_stats.status_code, 200)
                        self.assertGreaterEqual(r_stats.json()["customers"], 1)
                finally:
                    close_pg_pools()


if __name__ == "__main__":
    unittest.main()
