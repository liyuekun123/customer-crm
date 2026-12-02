"""Stage 5 (P3-4) SQLite vs PostgreSQL 17 semantic compatibility parity suite.

Verifies identical results across all 8 required P3-4 semantic categories:
1. ASCII COLLATE NOCASE (including '[' ASCII-91 ordering) & NULLS FIRST/LAST
2. Valid/invalid date strings & Asia/Shanghai business-day / -60s boundaries
3. Valid, empty, scalar, and malformed JSON strings in text JSON columns
4. CJK + ASCII grade boundary search ('292' vs '2925', 'HALS-292', '碳氢树脂') & private scope
5. Deterministic historical ordering without SQLite rowid / PG ctid
6. CHECK constraints, FK integrity, and open-customer exclusion trigger parity
7. Multi-script UTF-8 (CJK/German/Korean) byte length & BIGINT / REAL numeric precision
8. Upsert (ON CONFLICT DO UPDATE) preserving child foreign keys vs destructive replace
"""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import sys
import tempfile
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


def _exercise_semantics(conn) -> dict:
    import daily_acquisition_service as DAS
    import migrate as MIGRATE
    import orchestrator_log_lifecycle as LOG_LIFE
    import p3_work_budget as P3_BUDGET
    import queries as Q
    import search as S

    with DB_ACCESS.begin_write(conn):
        # 1. Customers covering ASCII case, '[' (ASCII 91), CJK, German umlaut, Korean, NULLs
        cust_rows = [
            ("CUS-S1", "alpha additives", "Germany", "B", "2026-12-01 10:00:00"),
            ("CUS-S2", "Alpha Polymer", "germany", "A", "2026-12-02 09:00:00"),
            ("CUS-S3", "[Bracket] GmbH", None, None, None),
            ("CUS-S4", "青岛碳氢树脂株式会社", "Japan", "A", "2026-12-02 11:00:00"),
            ("CUS-S5", "Südchemie 한국", "South Korea", "C", "2026-11-30 08:00:00"),
        ]
        for cid, name, country, prio, upd in cust_rows:
            conn.execute(
                """INSERT INTO customers(id, name, norm_name, country, priority, status, excluded, created_at, updated_at)
                   VALUES(?, ?, ?, ?, ?, '待开发', 0, '2026-11-20 00:00:00', ?)""",
                (cid, name, name.lower(), country, prio, upd),
            )

        # 2. Tasks with valid, date-only, invalid, and NULL due_date + phantom change_log test
        task_rows = [
            ("TSK-S1", "CUS-S1", "2026-12-02 14:30", "2026-12-02 08:00:00"),
            ("TSK-S2", "CUS-S2", "2026-12-05", "2026-12-01 08:00:00"),
            ("TSK-S3", "CUS-S3", "not-a-valid-date", "2026-12-01 08:00:00"),
            ("TSK-S4", "CUS-S4", None, "2026-12-01 08:00:00"),
        ]
        for tid, cid, due, created in task_rows:
            conn.execute(
                """INSERT INTO tasks(id, customer_id, action, status, kind, priority, due_date, created_at, updated_at)
                   VALUES(?, ?, 'Test action', 'open', 'action', 'A', ?, ?, ?)""",
                (tid, cid, due, created, created),
            )

        # Phantom materializer log (>60s after task created_at -> counted as phantom)
        # vs fresh materializer log (within 60s -> counted as productive)
        conn.execute(
            """INSERT INTO change_log(entity, entity_id, field, old_value, new_value, actor, reason, changed_at, worker_run_id)
               VALUES
               ('tasks', 'TSK-S2', 'status', NULL, 'open', 'opportunity_task_worker', 'opportunity-task-materializer-v1', '2026-12-02 09:00:00', 'WOR-S1'),
               ('tasks', 'TSK-S1', 'status', NULL, 'open', 'opportunity_task_worker', 'opportunity-task-materializer-v1', '2026-12-02 08:00:30', 'WOR-S1'),
               ('customers', 'CUS-S4', 'status', '待背调', '待开发', 'daily_acquisition', 'Promoted buyer', '2026-12-02 23:59:59', 'WOR-S1'),
               ('customers', 'CUS-S4', 'status', '待开发', '已发邮件', 'daily_acquisition', 'Next day boundary', '2026-12-03 00:00:00', 'WOR-S2')"""
        )

        # 3. Malformed, empty, scalar, and valid JSON rows in discovery_runs & agent_work_runs & orchestrator_steps
        conn.execute(
            """INSERT INTO discovery_runs(id, status, created_by, country_scope, product_scope, progress_json, new_candidates, qualified_candidates, started_at, completed_at)
               VALUES
               ('DR-BAD1', 'completed', 'daily_acquisition', '{broken-json', '["AO-1010"]', '', 0, 0, '2026-12-02 10:00:00', '2026-12-02 10:05:00'),
               ('DR-BAD2', 'completed', 'daily_acquisition', '123', 'null', '123', 0, 0, '2026-12-02 10:06:00', '2026-12-02 10:07:00'),
               ('DR-GOOD', 'completed', 'daily_acquisition', '["Germany"]', '["AO-1010", "UV-328"]', '{"source_pilot_stats": {"SRC-1": {"mode": "pilot"}}}', 0, 0, '2026-12-02 11:50:00', '2026-12-02 11:55:00')"""
        )
        good_aw_json = json.dumps(
            {
                "results": [
                    {
                        "status": "researched",
                        "item": {"source_ref": "PC-SEM-1"},
                        "research": {"state_after": "recommended", "accepted_contact_ids": ["PCT-1"]},
                    }
                ]
            }
        )
        conn.execute(
            """INSERT INTO agent_work_runs(id, actor, status, result_json, started_at, finished_at)
               VALUES
               ('AWR-BAD', 'daily_acquisition', 'completed', '{invalid', '2026-12-02 09:00:00', '2026-12-02 09:01:00'),
               ('AWR-SCALAR', 'daily_acquisition', 'completed', '42', '2026-12-02 09:02:00', '2026-12-02 09:03:00'),
               ('AWR-GOOD', 'daily_acquisition', 'completed', ?, '2026-12-02 09:10:00', '2026-12-02 09:12:00')""",
            (good_aw_json,),
        )
        big_utf8_json = json.dumps({"note": "青岛澜晶抗氧剂" * 700}, ensure_ascii=False)
        conn.execute(
            """INSERT INTO worker_orchestrator_runs(id, mode, requested_by, requested_limit, status, completed_steps, started_at, finished_at, created_at, updated_at)
               VALUES('WOR-OLD', 'execute', 'bg', 5, 'completed', 1, '2026-10-01 00:00:00', '2026-10-01 00:05:00', '2026-10-01 00:00:00', '2026-10-01 00:05:00')"""
        )
        conn.execute(
            """INSERT INTO worker_orchestrator_steps(id, run_id, step_index, step_name, status, result_json, started_at, finished_at, created_at, updated_at)
               VALUES
               ('WOS-OLD-GOOD', 'WOR-OLD', 1, 'daily_acquisition', 'completed', ?, '2026-10-01 00:00:00', '2026-10-01 00:05:00', '2026-10-01 00:00:00', '2026-10-01 00:05:00'),
               ('WOS-OLD-BADJSON', 'WOR-OLD', 2, 'prospect_worker', 'completed', '{broken', '2026-10-01 00:00:00', '2026-10-01 00:05:00', '2026-10-01 00:00:00', '2026-10-01 00:05:00'),
               ('WOS-OLD-BADTS', 'WOR-OLD', 3, 'daily_acquisition', 'completed', ?, '2026-10-01 00:00:00', '2026-99-99 99:99:99', '2026-10-01 00:00:00', '2026-10-01 00:05:00')""",
            (big_utf8_json, big_utf8_json),
        )

        # 4. Search & Tokenization parity: '292' vs '2925', '测试292样品', '碳氢树脂', '100%', private scope
        ev_rows = [
            ("EVT-M1", "CUS-S1", "Quote HALS-292", "Offered HALS-292 liquid light stabilizer at 100% purity", "quoted", "HALS-292", None, "2026-12-02 10:00:00"),
            ("EVT-M2", "CUS-S2", "Quote 2925 grade", "Offered resin 2925 modifier", "quoted", "R-2925", None, "2026-12-02 10:05:00"),
            ("EVT-M3", "CUS-S4", "样品寄送", "客户测试292样品并用于碳氢树脂体系", "sample", "HALS-292", None, "2026-12-02 10:10:00"),
            ("EVT-PRIV", "CUS-S4", "Private note", "内部讨论 HALS-292 碳氢树脂 底价", "note", "HALS-292", "signed_manual_private:u_alice:rec1", "2026-12-02 10:20:00"),
        ]
        for eid, cid, subj, body, out, prod, src, occ in ev_rows:
            conn.execute(
                """INSERT INTO events(id, customer_id, channel, direction, event_type, subject, body, outcome, related_products, source, occurred_at_bj)
                   VALUES(?, ?, 'email', 'out', '报价', ?, ?, ?, ?, ?, ?)""",
                (eid, cid, subj, body, out, prod, src, occ),
            )
        S.index_events(conn, [r[0] for r in ev_rows])

        # 5. Deterministic latest analysis order (without rowid/ctid reliance)
        conn.execute(
            """INSERT INTO email_outbox(id, customer_id, to_addr, subject, body_text, status, approval_status, created_at, updated_at)
               VALUES('EML-S1', 'CUS-S1', 'buyer@alpha.de', 'Re: Quote', 'Hello', 'awaiting_approval', 'awaiting_approval', '2026-12-02 10:00:00', '2026-12-02 10:00:00')"""
        )
        conn.execute(
            """INSERT INTO email_inbound(id, imap_folder, imap_uid, customer_id, from_addr, subject, body_text, kind, match_status, received_at_bj)
               VALUES
               ('INB-S1', 'INBOX', '101', 'CUS-S1', 'buyer@alpha.de', 'Inquiry 1', 'Quote pls', 'reply', 'applied', '2026-12-02 09:50:00'),
               ('INB-S2', 'INBOX', '102', 'CUS-S1', 'buyer@alpha.de', 'Inquiry 2', 'Followup', 'reply', 'applied', '2026-12-02 09:56:00')"""
        )
        conn.execute(
            """INSERT INTO email_reply_analysis(id, inbound_id, customer_id, provider, prompt_version, input_hash, reply_outbox_id, status, risk_flags_json, created_at, updated_at)
               VALUES
               ('ERA-1', 'INB-S1', 'CUS-S1', 'test', 'v1', 'h1', 'EML-S1', 'stale', '["old_flag"]', '2026-12-02 09:55:00', '2026-12-02 09:55:00'),
               ('ERA-2', 'INB-S2', 'CUS-S1', 'test', 'v1', 'h2', 'EML-S1', 'analyzed', '["latest_flag"]', '2026-12-02 09:58:00', '2026-12-02 09:59:00')"""
        )

        # 7. Numeric precision: REAL decimals in quotes & 64-bit BIGINT epoch in leases
        conn.execute(
            """INSERT INTO quotes(id, customer_id, product_code, price, currency, qty, created_at)
               VALUES('QUO-S1', 'CUS-S1', 'AO-1010', 9.875, 'USD', '12.5 MT', '2026-12-02')"""
        )
        conn.execute(
            """INSERT INTO email_account_sync_leases(account_id, stream, folder, lease_token, worker_id, lease_expires_at)
               VALUES('mail_alex_lanjing', 'replies', 'INBOX', 'tok1', 'w1', 4102444800)"""
        )

        # 8. Upsert FK preservation + migrate +30 days backfill on on_hold candidate
        conn.execute(
            """INSERT INTO discovery_source_registry(id, source_name, source_type, provider_type, country, entry_url, is_public, is_enabled, source_only, created_at, updated_at)
               VALUES('SRC-UPSERT', 'Old Name', 'public_directory', 'public', 'Germany', 'https://example.org/old', 1, 1, 1, '2026-11-01 00:00:00', '2026-11-01 00:00:00')"""
        )
        conn.execute(
            """INSERT INTO prospect_candidates(id, company_name, normalized_name, domain, country, discovery_status, created_at, updated_at)
               VALUES('PC-HOLD-1', 'Hold Co', 'hold co', 'holdco.de', 'Germany', 'on_hold', '2026-11-01 12:00:00', '2026-11-01 12:00:00')"""
        )
        conn.execute(
            """INSERT INTO prospect_product_matches(id, candidate_id, product_code, match_type, match_score, reason, created_at)
               VALUES('PPM-1', 'PC-HOLD-1', 'AO-1010', 'application', 75, 'Initial reason', '2026-11-01 12:00:00')"""
        )
        conn.execute(
            """INSERT INTO prospect_product_matches(id, candidate_id, product_code, match_type, match_score, reason, created_at)
               VALUES('PPM-2', 'PC-HOLD-1', 'AO-1010', 'application', 88, 'Updated reason', '2026-11-02 12:00:00')
               ON CONFLICT(candidate_id, product_code) DO UPDATE SET
                 match_score=excluded.match_score, reason=excluded.reason"""
        )

    # Run migrate data backfills to test +30 days timestamp arithmetic on on_hold candidate
    MIGRATE.run_data_backfills(conn)

    # 6. Constraint & open-customer guard checks
    guard_blocked_without_approval = False
    try:
        with DB_ACCESS.begin_write(conn):
            conn.execute("UPDATE customers SET excluded=1 WHERE id='CUS-S1'")
    except Exception:
        guard_blocked_without_approval = True

    check_blocked_invalid_status = False
    try:
        with DB_ACCESS.begin_write(conn):
            conn.execute(
                """INSERT INTO worker_orchestrator_runs(id, mode, status, started_at, created_at, updated_at)
                   VALUES('WOR-BAD-CHK', 'execute', 'invalid_status', '2026-12-02 00:00:00', '2026-12-02 00:00:00', '2026-12-02 00:00:00')"""
            )
    except Exception:
        check_blocked_invalid_status = True

    with DB_ACCESS.read_snapshot(conn):
        order_results = {}
        for mode in ("priority", "recent", "name", "country"):
            order_sql = DB_ACCESS.customer_order_sql(conn, mode)
            order_results[mode] = [
                r[0]
                for r in conn.execute(
                    f"SELECT c.id FROM customers c WHERE c.id LIKE 'CUS-S%' ORDER BY {order_sql}, c.id ASC"
                ).fetchall()
            ]

        valid_due_ids = [
            r[0]
            for r in conn.execute(
                f"SELECT t.id FROM tasks t WHERE {DB_ACCESS.valid_task_due_date_sql(conn, 't')} ORDER BY t.id"
            ).fetchall()
        ]

        activity_dec02 = Q.agent_daily_activity(conn, date="2026-12-02")
        activity_dec03 = Q.agent_daily_activity(conn, date="2026-12-03")

        with patch.dict(os.environ, {"CRM_P3_DISCOVERY_BACKOFF_ENABLED": "1"}):
            import datetime as dt
            backoff_hit = P3_BUDGET.same_scope_backoff(
                conn,
                country="germany",
                product_codes=["UV-328", "AO-1010"],
                now=dt.datetime(2026, 12, 2, 12, 0, 0),
            )
            backoff_miss = P3_BUDGET.same_scope_backoff(
                conn,
                country="germany",
                product_codes=["AO-1010"],
                now=dt.datetime(2026, 12, 2, 12, 0, 0),
            )

        yield_health = DAS._research_yield_health(conn, "2026-12-02", productive=1)
        import datetime as dt
        from zoneinfo import ZoneInfo
        log_report = LOG_LIFE.report(conn, now=dt.datetime(2026, 12, 2, 12, 0, 0, tzinfo=ZoneInfo("Asia/Shanghai")))

        s_292_anon = [r["event_id"] for r in S.search(conn, "292")]
        s_292_alice = [r["event_id"] for r in S.search(conn, "292", manual_author="u_alice")]
        s_292_bob = [r["event_id"] for r in S.search(conn, "292", manual_author="u_bob")]
        s_cjk_anon = [r["event_id"] for r in S.search(conn, "碳氢树脂")]
        s_mixed = [r["event_id"] for r in S.search(conn, "HALS-292 碳氢树脂", manual_author="u_alice")]
        s_snip = S.search(conn, "碳氢树脂")[0]["snip"]

        latest_era = conn.execute(
            f"SELECT {DB_ACCESS.latest_approval_analysis_sql(conn)} FROM email_outbox e WHERE e.id='EML-S1'"
        ).fetchone()

        quote_row = conn.execute("SELECT price FROM quotes WHERE id='QUO-S1'").fetchone()
        lease_row = conn.execute(
            "SELECT lease_expires_at FROM email_account_sync_leases WHERE account_id='mail_alex_lanjing'"
        ).fetchone()
        utf8_row = conn.execute("SELECT name FROM customers WHERE id='CUS-S5'").fetchone()
        hold_row = conn.execute(
            "SELECT next_contact_review_at, hold_reason FROM prospect_candidates WHERE id='PC-HOLD-1'"
        ).fetchone()
        ppm_row = conn.execute(
            "SELECT id, match_score, reason FROM prospect_product_matches WHERE candidate_id='PC-HOLD-1' AND product_code='AO-1010'"
        ).fetchone()

    return {
        "orders": order_results,
        "valid_due_ids": valid_due_ids,
        "dec02_phantom": activity_dec02["counts"]["phantom_materializer_logs_excluded"],
        "dec02_items": [(x["entity"], x["entity_id"]) for x in activity_dec02["items"]],
        "dec03_items": [(x["entity"], x["entity_id"]) for x in activity_dec03["items"]],
        "backoff_hit_active": backoff_hit["active"],
        "backoff_miss_active": backoff_miss["active"],
        "yield_attempted": yield_health["attempted"],
        "log_eligible": log_report["eligible"],
        "log_bytes": log_report["stored_bytes"],
        "s_292_anon": s_292_anon,
        "s_292_alice": s_292_alice,
        "s_292_bob": s_292_bob,
        "s_cjk_anon": s_cjk_anon,
        "s_mixed": s_mixed,
        "s_snip_highlighted": "「碳氢树脂」" in s_snip,
        "latest_era": (latest_era["ai_risk_flags_json"], latest_era["ai_analysis_status"]),
        "guard_blocked": guard_blocked_without_approval,
        "check_blocked": check_blocked_invalid_status,
        "quote_price": round(float(quote_row[0]), 6),
        "lease_bigint": int(lease_row[0]),
        "utf8_name": utf8_row[0],
        "hold_review_at": hold_row[0],
        "ppm_upserted": (ppm_row["id"], int(ppm_row["match_score"]), ppm_row["reason"]),
    }


@unittest.skipUnless(_psycopg_available() and _find_pg_bin() is not None, "PG 17 toolchain + psycopg required")
class DualEngineP34SemanticsTests(unittest.TestCase):
    def test_all_eight_semantic_categories_match_between_sqlite_and_postgres(self):
        scripts_dir = str(Path(__file__).resolve().parent.parent / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import postgres_isolated_rehearsal as PG_CLUSTER
        from postgres_schema_installer import install_schema, provision_three_roles

        with tempfile.TemporaryDirectory(prefix="crm-p34-sqlite-") as tmp:
            sqlite_path = os.path.join(tmp, "crm.sqlite")
            with patch.dict(os.environ, {"CRM_DB_ENGINE": "sqlite"}):
                s_conn = db.get_conn(sqlite_path)
                try:
                    db.init_db(s_conn)
                    import postgres_extra_ddl
                    postgres_extra_ddl.apply(s_conn)
                    import lanjing_open_customer_guard as GUARD
                    GUARD.install(s_conn)
                    sqlite_out = _exercise_semantics(s_conn)
                finally:
                    s_conn.close()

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
                    "CRM_PG_SCHEMA": "crm_p34_test",
                },
            ):
                m_conn = open_pg_connection()
                try:
                    with DB_ACCESS.begin_write(m_conn):
                        install_schema(
                            m_conn,
                            schema="crm_p34_test",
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
                "CRM_PG_SCHEMA": "crm_p34_test",
            }
            with patch.dict(os.environ, pg_env):
                try:
                    p_conn = db.get_conn()
                    try:
                        db.init_db(p_conn)
                        pg_out = _exercise_semantics(p_conn)
                    finally:
                        p_conn.close()
                finally:
                    close_pg_pools()

        self.maxDiff = None
        self.assertEqual(pg_out, sqlite_out)
        # Verify critical semantic invariants explicitly:
        # '[' (ASCII 91) precedes 'alpha'/'Alpha' (ASCII 97) in NOCASE
        self.assertEqual(pg_out["orders"]["name"][0], "CUS-S3")
        # '292' matches HALS-292 & 测试292样品, NOT 2925!
        self.assertEqual(pg_out["s_292_anon"], ["EVT-M3", "EVT-M1"])
        self.assertEqual(pg_out["s_292_alice"], ["EVT-PRIV", "EVT-M3", "EVT-M1"])
        self.assertEqual(pg_out["s_292_bob"], ["EVT-M3", "EVT-M1"])
        self.assertTrue(pg_out["guard_blocked"])
        self.assertTrue(pg_out["check_blocked"])
        self.assertTrue(pg_out["backoff_hit_active"])
        self.assertFalse(pg_out["backoff_miss_active"])
        self.assertEqual(pg_out["hold_review_at"], "2026-12-01 12:00:00")
        self.assertEqual(pg_out["ppm_upserted"], ("PPM-1", 88, "Updated reason"))


if __name__ == "__main__":
    unittest.main()
