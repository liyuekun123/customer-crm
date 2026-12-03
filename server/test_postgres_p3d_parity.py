"""Dual-engine parity tests for Stage 1 (P3-3D-10 & P3-3D) on SQLite and PG 17."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

import db
import database_access as DB_ACCESS
from database_runtime_factory import close_pg_pools, open_pg_connection


def _find_pg_bin() -> Path | None:
    env_bin = os.environ.get("CRM_PG_BIN")
    if env_bin:
        candidate = Path(env_bin)
        if (candidate / "initdb").is_file() and (candidate / "postgres").is_file():
            return candidate
    for parent in Path(__file__).resolve().parents:
        for rel in (
            Path("pg_rehearsal") / "pg17" / "install" / "bin",
            Path("runtime") / "pg_rehearsal" / "pg17" / "install" / "bin",
        ):
            candidate = parent / rel
            if (candidate / "initdb").is_file() and (candidate / "postgres").is_file():
                return candidate
    return None


def _psycopg_available() -> bool:
    try:
        import psycopg  # noqa: F401
        import psycopg_pool  # noqa: F401
        return True
    except ImportError:
        return False


def _seed_parity_fixture(conn) -> None:
    stamp = "2026-12-01 09:00:00"
    conn.execute(
        "INSERT INTO crm_users(id,username,display_name,role,status,created_at) "
        "VALUES('usr_alex','alex','Alex Li','sales','active',?) ON CONFLICT(id) DO NOTHING",
        (stamp,),
    )
    # 1. Customer Intake + trial + research jobs
    conn.execute(
        """INSERT INTO customers(id,name,domain,country,tz,owner_user_id,source_primary,status,excluded,exclude_reason,profile_md,created_at,updated_at)
           VALUES('CUS-INT-1','Anatolia Polymer Pipe Sanayi','anatolia-pipe.com','Turkey','Europe/Istanbul','usr_alex','Customer Intake','待背调',1,'新接入客户待核验，禁止自动发信；人工确认准入后方可解除','',?,?)""",
        (stamp, stamp),
    )
    conn.execute(
        """INSERT INTO crm_customer_intake(id,owner_user_id,source,request_key,name,domain,country,notes,products_json,evidence_json,status,customer_id,created_at,updated_at)
           VALUES('INT-1','usr_alex','manual_quick','req-1','Anatolia Polymer Pipe Sanayi','anatolia-pipe.com','Turkey','pipe maker','["AO-1010"]','["https://anatolia-pipe.com"]','created_hold','CUS-INT-1',?,?)""",
        ("2030-01-01 01:00:00", stamp),
    )
    conn.execute(
        """INSERT INTO crm_intake_trial_jobs(customer_id,stage,attempts,next_attempt_at,last_error,updated_at)
           VALUES('CUS-INT-1','retry',1,'2030-02-01 09:00:00','temporary_retry',?)""",
        (stamp,),
    )
    # 2. Research job with localized weak candidate JSON for jsonb_array_elements parity
    conn.execute(
        """INSERT INTO customers(id,name,domain,country,tz,owner_user_id,source_primary,status,excluded,exclude_reason,created_at,updated_at)
           VALUES('CUS-INT-2','Viet Nhua JSC','','Vietnam','Asia/Ho_Chi_Minh','usr_alex','Customer Intake','待背调',1,'新接入客户待核验，禁止自动发信；人工确认准入后方可解除',?,?)""",
        (stamp, stamp),
    )
    conn.execute(
        """INSERT INTO crm_customer_intake(id,owner_user_id,source,request_key,name,domain,country,notes,products_json,evidence_json,status,customer_id,created_at,updated_at)
           VALUES('INT-2','usr_alex','manual_quick','req-2','Viet Nhua JSC','','Vietnam','','[]','[]','created_hold','CUS-INT-2',?,?)""",
        (stamp, stamp),
    )
    research_payload = json.dumps({
        "domain_resolution_attempts": [{
            "rejected": [{"reason": "weak_search_identity_match", "url": "https://vietnhua.vn/"}]
        }]
    })
    conn.execute(
        """INSERT INTO crm_intake_research_jobs(id,intake_id,customer_id,status,attempts,due_at,last_error,result_json,created_at,updated_at)
           VALUES('IRJ-INT-2','INT-2','CUS-INT-2','auto_deferred',1,?,'official_company_domain_unverified',?,?,?)""",
        (stamp, research_payload, stamp, stamp),
    )
    # 3. Prospect inventory / source lifecycle / quality runs
    inv_payload = json.dumps({
        "results": [{"candidate_id": "PRO-9001", "inventory_fingerprint": "fp-abc", "item": {"source_ref": "PRO-9001", "state": "research", "inventory_fingerprint": "fp-abc"}}]
    })
    conn.execute(
        """INSERT INTO agent_work_runs(id,started_at,finished_at,status,actor,result_json)
           VALUES('AWR-9001',?,?,'completed','daily_acquisition',?)""",
        (stamp, stamp, inv_payload),
    )
    step_payload = json.dumps({
        "research": {"results": [{"candidate_id": "PRO-9001", "inventory_fingerprint": "fp-abc"}]}
    })
    conn.execute(
        """INSERT INTO worker_orchestrator_runs(id,mode,status,started_at,created_at,updated_at)
           VALUES('ORC-9001','execute','completed',?,?,?)""",
        (stamp, stamp, stamp),
    )
    conn.execute(
        """INSERT INTO worker_orchestrator_steps(id,run_id,step_index,step_name,status,started_at,finished_at,result_json,created_at,updated_at)
           VALUES('WOS-9001','ORC-9001',1,'daily_acquisition','completed',?,?,?,?,?)""",
        (stamp, stamp, step_payload, stamp, stamp),
    )
    conn.execute(
        """INSERT INTO discovery_source_registry(id,source_name,source_type,provider_type,entry_url,country,is_enabled,created_at,updated_at)
           VALUES('src_tr_dir','Turkey Plastics Directory','public_directory','public_directory','https://tr-dir.example.invalid/','Turkey',1,?,?)""",
        (stamp, stamp),
    )
    conn.execute(
        """INSERT INTO discovery_runs(id,country_scope,product_scope,status,started_at,completed_at,progress_json,created_by)
           VALUES('DRN-9001','["Turkey"]','["AO-1010"]','completed',?,?,?, 'daily_acquisition')""",
        (
            "2026-12-01 08:00:00",
            "2026-12-01 08:15:00",
            json.dumps({
                "source_pilot_stats": {
                    "src_tr_dir": {
                        "mode": "pilot",
                        "candidate_created": 1,
                        "resolved_domains": ["anatolia-pipe.com"],
                    }
                }
            }),
        ),
    )
    # 4. QEV verified contact for require_provider_context parity
    conn.execute(
        """INSERT INTO contacts(id,customer_id,name,role,role_class,email,source,verify_result,email_mx,verified_at,is_do_not_send)
           VALUES('CON-QEV-1','CUS-INT-1','Ahmet','Purchasing Manager','采购','ahmet@anatolia-pipe.com','Agent官网研究:https://anatolia-pipe.com/contact','通过',1,?,0)""",
        (stamp,),
    )
    conn.execute(
        """INSERT INTO crm_qev_verifications(email,status,verdict,safe_to_send,accept_all,disposable,checked_at,updated_at,valid_until)
           VALUES('ahmet@anatolia-pipe.com','passed','valid',1,0,0,?,?,'2026-12-30 00:00:00')""",
        (stamp, stamp),
    )


def _exercise_p3d(conn, *, env_patch=None, sqlite_path=None):
    import company_runtime_scope as SCOPE
    import lanjing_intake_research_service as IRS
    import lanjing_intake_trial_service as ITS
    import lanjing_intake_dependency_recovery as IDR
    import lanjing_grade_redraft_recovery as GRR
    import lanjing_preflight_redraft_recovery as PRR
    import prospect_first_touch_qev as FTQ
    import prospect_inventory_v3 as INV
    import prospect_source_lifecycle_v3 as PSL
    import provider_efficiency_guard as EFF
    import quickemailverification_service as QEV

    with DB_ACCESS.begin_write(conn):
        _seed_parity_fixture(conn)

    # Execute core queries and mutations identically on whichever engine conn uses.
    with DB_ACCESS.begin_write(conn):
        attempts = dict(INV.previous_attempts(conn))
        sidecar = sorted(INV.sidecar_history(conn, "research"))
        enqueued = IRS.enqueue(conn, due_at="2026-12-01 09:00:00")
        requeued_weak = IRS.requeue_localized_weak_domain_candidate(conn, limit=4)
        ITS._normalize_trial_deadline(conn)
        norm_next = conn.execute(
            "SELECT next_attempt_at FROM crm_intake_trial_jobs WHERE customer_id='CUS-INT-1'"
        ).fetchone()[0]
        retired = ITS.reconcile_retired_v3_copy_failures(conn, limit=2, apply=False)
        grade_res = GRR.reconcile(conn, dry_run=True)
        preflight_res = PRR.reconcile(conn, dry_run=True)
        qev_dep_res = IDR.business_evidence(conn, "CUS-INT-1")
        ft_qev_tbl = FTQ.table(conn, "crm_qev_verifications")
        src_hist = PSL.source_state(conn, "src_tr_dir", "Turkey")
        EFF.ensure_tables(conn)
        digest = "a" * 64
        allowed_before = EFF.can_attempt(conn, "CUS-INT-1", digest)
        EFF.mark(conn, "CUS-INT-1", digest, "provider_copy_rejected", reason="parity_fixture")
        allowed_after = EFF.can_attempt(conn, "CUS-INT-1", digest)

    from contextlib import ExitStack
    with ExitStack() as stack:
        if env_patch:
            stack.enter_context(patch.dict(os.environ, env_patch))
        if sqlite_path is not None:
            stack.enter_context(patch.object(db, "DB_PATH", sqlite_path))
            stack.enter_context(patch.object(SCOPE, "selected_db", return_value=sqlite_path))
        QEV.require_provider_context(
            "generate_initial_outreach_v1",
            {
                "customer_id": "CUS-INT-1",
                "contact_id": "CON-QEV-1",
                "contact": {"id": "CON-QEV-1", "email": "ahmet@anatolia-pipe.com"},
            },
        )
        trial_summary = ITS.run_once(target_customer_id="__nonexistent__")
        research_summary = IRS.run_once(research_fn=lambda *a, **kw: {"status": "deferred", "reason": "parity_mock"})

    return {
        "attempts": attempts,
        "sidecar": sidecar,
        "enqueued": enqueued,
        "requeued_weak": requeued_weak,
        "norm_next": norm_next,
        "retired": retired,
        "grade_res": grade_res,
        "preflight_ok": bool(preflight_res.get("ok")),
        "qev_dep_ready": bool(qev_dep_res.get("ready")),
        "ft_qev_tbl": ft_qev_tbl,
        "src_hist_count": len(src_hist),
        "allowed_before": allowed_before,
        "allowed_after": allowed_after,
        "trial_ran": trial_summary is not None,
        "research_ok": bool(research_summary.get("ok")) if isinstance(research_summary, dict) else False,
    }


@unittest.skipUnless(_psycopg_available() and _find_pg_bin() is not None, "PG 17 toolchain + psycopg required")
class DualEngineP3DParityTests(unittest.TestCase):
    def test_p3d_sqlite_vs_postgres_behavioral_parity(self):
        scripts_dir = str(Path(__file__).resolve().parent.parent / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import postgres_isolated_rehearsal as PG_CLUSTER
        from postgres_schema_installer import install_schema, provision_three_roles

        # 1. Run on clean SQLite temp DB
        with tempfile.TemporaryDirectory(prefix="crm-p3d-sqlite-") as tmp:
            sqlite_path = os.path.join(tmp, "crm.sqlite")
            with patch.dict(os.environ, {"CRM_DB_ENGINE": "sqlite"}):
                s_conn = db.get_conn(sqlite_path)
                try:
                    db.init_db(s_conn)
                    import postgres_extra_ddl
                    postgres_extra_ddl.apply(s_conn)
                    sqlite_out = _exercise_p3d(
                        s_conn,
                        env_patch={"CRM_DB_ENGINE": "sqlite"},
                        sqlite_path=sqlite_path,
                    )
                finally:
                    s_conn.close()

        # 2. Run on clean ephemeral PostgreSQL 17.12 as converged crm_app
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
                    "CRM_PG_SCHEMA": "crm_p3d_test",
                },
            ):
                m_conn = open_pg_connection()
                try:
                    with DB_ACCESS.begin_write(m_conn):
                        install_schema(
                            m_conn,
                            schema="crm_p3d_test",
                            owner_role="crm_migrator",
                            app_role="crm_app",
                            readonly_role="crm_readonly",
                            apply_three_roles=True,
                        )
                finally:
                    m_conn.close()
                    close_pg_pools()

            pg_env = {
                "CRM_DB_ENGINE": "postgresql",
                "CRM_PG_HOST": str(root / "socket"),
                "CRM_PG_PORT": str(PG_CLUSTER.PG.PORT),
                "CRM_PG_DATABASE": "postgres",
                "CRM_PG_USER": "crm_app",
                "CRM_PG_PASSWORD": passwords["crm_app"],
                "CRM_PG_SCHEMA": "crm_p3d_test",
            }
            with patch.dict(os.environ, pg_env):
                try:
                    p_conn = db.get_conn()
                    try:
                        db.init_db(p_conn)
                        pg_out = _exercise_p3d(p_conn, env_patch=pg_env)
                    finally:
                        p_conn.close()
                finally:
                    close_pg_pools()

        self.assertEqual(pg_out, sqlite_out)
        self.assertEqual(pg_out["requeued_weak"], ["CUS-INT-2"])
        self.assertEqual(pg_out["sidecar"], [("PRO-9001", "fp-abc")])
        self.assertEqual(pg_out["norm_next"], "2030-01-01 01:30:00")
        self.assertTrue(pg_out["allowed_before"])
        self.assertFalse(pg_out["allowed_after"])
        self.assertTrue(pg_out["research_ok"])
