"""Regression & real PG17 tests for PostgreSQL Performance Optimizations #1, #2, #3 (Lanjing CRM)."""
from __future__ import annotations

from contextlib import closing
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_SERVER = Path(__file__).resolve().parent
_ROOT = _SERVER.parent
if str(_SERVER) not in sys.path:
    sys.path.insert(0, str(_SERVER))

SCHEMA_PATH = _SERVER / "schema.sql"
_PG17_CANDIDATES = (
    _ROOT / "runtime" / "pg_rehearsal" / "pg17" / "install" / "bin",
    _ROOT / "runtime" / "pg17_prod" / "pg17" / "install" / "bin",
)
PG17_BIN = next((p for p in _PG17_CANDIDATES if (p / "initdb").exists()), None)


class _CountingConnProxy:
    def __init__(self, conn):
        self._conn = conn
        self.sqls: list[str] = []

    def execute(self, sql, *args, **kwargs):
        self.sqls.append(str(sql))
        return self._conn.execute(sql, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def _seed_rich_prospects(conn, count: int = 30) -> None:
    now = "2026-12-07 08:00:00"
    conn.execute(
        """INSERT INTO discovery_products(product_code, category, is_active, created_at, updated_at)
           VALUES('AO-1010', 'Antioxidant', 1, ?, ?)""",
        (now, now),
    )
    conn.execute(
        """INSERT INTO discovery_products(product_code, category, is_active, created_at, updated_at)
           VALUES('UV-328', 'UV Stabilizer', 1, ?, ?)""",
        (now, now),
    )
    conn.execute(
        """INSERT INTO customers(id, name, norm_name, domain, aliases, country, status, source_primary, created_at, updated_at)
           VALUES('C-DOM', 'Existing Domain Co', 'existing domain', 'existing-crm.com', '[]', 'KR', '待开发', 'manual', ?, ?)""",
        (now, now),
    )
    conn.execute(
        """INSERT INTO customers(id, name, norm_name, domain, aliases, country, status, source_primary, created_at, updated_at)
           VALUES('C-ALIAS', 'Alias Parent Corp', 'alias parent', '', '["Alias Buyer Brand"]', 'KR', '待开发', 'manual', ?, ?)""",
        (now, now),
    )

    for i in range(count):
        pid = f"P-{i:03d}"
        domain = f"buyer{i:03d}.example.com"
        website = f"https://{domain}"
        company = f"Buyer {i:03d} Co., Ltd."
        norm = f"buyer {i:03d}"
        if i == 1:
            domain = ""
            website = "https://existing-crm.com"
            norm = "unindexed dom candidate"
        elif i == 2:
            domain = ""
            website = ""
            company = "Alias Buyer Brand"
            norm = "unindexed alias candidate"
        elif i in (3, 4):
            domain = "dup-pair.example.com"
            website = "https://dup-pair.example.com"
        status = "on_hold" if i % 5 == 0 else "qualified" if i % 2 == 0 else "discovered"
        outcome = "provider_retry" if (status == "on_hold" and i % 10 == 0) else ("no_verified_contact" if status == "on_hold" else None)
        conn.execute(
            """INSERT INTO prospect_candidates(
                   id, company_name, normalized_name, country, target_country,
                   country_validation_status, website, domain, buyer_fit,
                   review_priority, discovery_status, total_score,
                   contact_research_attempts, contact_research_outcome,
                   created_at, updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                pid, company, norm,
                "KR", "KR", "confirmed", website, domain, "target_buyer",
                70 - (i % 20), status, 68, 1 if status == "on_hold" else 0, outcome, now, now,
            ),
        )
        conn.execute(
            """INSERT INTO prospect_scores(
                   candidate_id, trade_score, product_score, industry_score, contact_score,
                   china_source_score, freshness_score, total_score, grade,
                   score_reason_json, score_signals_json, calculated_at, score_version
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (pid, 15, 25, 15, 10, 3, 0, 68, "B", '["product +25"]', '["product_match"]', now, "v2.1"),
        )
        conn.execute(
            """INSERT INTO prospect_quality_scores(
                   candidate_id, score_version, icp_score, purchase_score, product_application_score,
                   contactability_score, company_quality_score, timing_score, total_score, grade,
                   hard_cap, reason_json, signal_json, calculated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (pid, "v3.0", 20, 10, 15, 8, 8, 1, 62, "C", None, '["icp +20"]', '["icp:target_buyer"]', now),
        )
        conn.execute(
            """INSERT INTO prospect_product_matches(
                   id, candidate_id, product_code, match_type, match_score, reason, evidence_count, created_at, updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?)""",
            (f"PM-{i:03d}-A", pid, "AO-1010", "strong", 35, "Antioxidant match", 2, now, now),
        )
        conn.execute(
            """INSERT INTO prospect_product_matches(
                   id, candidate_id, product_code, match_type, match_score, reason, evidence_count, created_at, updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?)""",
            (f"PM-{i:03d}-B", pid, "UV-328", "medium", 25, "UV stabilizer", 1, now, now),
        )
        conn.execute(
            """INSERT INTO prospect_contacts(
                   id, candidate_id, name, job_title, department, role_type, email, phone,
                   is_gateway, confidence, verification_status, is_primary, is_fallback,
                   source_type, source_url, created_at, updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                f"PC-{i:03d}-1", pid, f"Minho Park {i}", "Procurement Manager", "Purchasing",
                "procurement", f"minho@{domain or 'buyer.kr'}", "+8210123456", 0, 0.9,
                "accepted", 1, 0, "company_contact_page", f"https://{domain or 'buyer.kr'}/contact", now, now,
            ),
        )
        conn.execute(
            """INSERT INTO prospect_contacts(
                   id, candidate_id, name, job_title, department, role_type, email, phone,
                   is_gateway, confidence, verification_status, is_primary, is_fallback,
                   source_type, source_url, created_at, updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                f"PC-{i:03d}-2", pid, "Purchasing Desk", "Purchasing", "Purchasing",
                "general", f"info@{domain or 'buyer.kr'}", "", 1, 0.7,
                "accepted", 0, 1, "company_homepage", f"https://{domain or 'buyer.kr'}/", now, now,
            ),
        )
        conn.execute(
            """INSERT INTO prospect_contacts(
                   id, candidate_id, name, job_title, department, role_type, email, phone,
                   is_gateway, confidence, verification_status, is_primary, is_fallback,
                   source_type, source_url, created_at, updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                f"PC-{i:03d}-3", pid, "Likely Lead", "Buyer", "Purchasing",
                "procurement", f"lead@{domain or 'buyer.kr'}", "", 0, 0.5,
                "likely", 0, 0, "company_homepage", f"https://{domain or 'buyer.kr'}/", now, now,
            ),
        )
        conn.execute(
            """INSERT INTO prospect_evidence(
                   id, candidate_id, evidence_type, source_url, source_title, raw_text,
                   confidence, metadata_json, provenance, observed_at, created_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                f"EV-{i:03d}-SRC", pid, "exhibition_directory", f"https://expo.example/{i}",
                "Expo Directory", json.dumps({"source_id": "koplas_kr", "source_name": "KOPLAS KR", "source_company_name": company}),
                0.85, "{}", "expo", now, now,
            ),
        )
        conn.execute(
            """INSERT INTO prospect_evidence(
                   id, candidate_id, evidence_type, source_url, source_title, raw_text,
                   confidence, metadata_json, provenance, observed_at, created_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                f"EV-{i:03d}-ICP", pid, "candidate_signal", f"https://expo.example/{i}",
                "Audited Source Buyer ICP", "Confirmed polymer compounder buyer",
                0.9, "{}", "icp", now, now,
            ),
        )
        conn.execute(
            """INSERT INTO prospect_evidence(
                   id, candidate_id, evidence_type, source_url, source_title, raw_text,
                   confidence, metadata_json, provenance, observed_at, created_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                f"EV-{i:03d}-CAT", pid, "category_opportunity", f"https://{domain or 'buyer.kr'}/products",
                "Antioxidant", "Strong category signal", 0.85,
                json.dumps({"category": "Antioxidant", "opportunity_score": 80, "opportunity_type": "exact_category"}),
                "cat_v1", now, now,
            ),
        )
        conn.execute(
            """INSERT INTO prospect_evidence(
                   id, candidate_id, evidence_type, source_url, source_title, raw_text,
                   confidence, metadata_json, provenance, observed_at, created_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                f"EV-{i:03d}-APP", pid, "application_signal", f"https://{domain or 'buyer.kr'}/about",
                "HQ-03 Application Evidence", "strong", 0.9,
                json.dumps({"strength": "strong", "candidate_products": [{"product_code": "AO-1010"}]}),
                "hq03:application:v1", now, now,
            ),
        )
        conn.execute(
            """INSERT INTO prospect_evidence(
                   id, candidate_id, evidence_type, source_url, source_title, raw_text,
                   confidence, metadata_json, provenance, observed_at, created_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                f"EV-{i:03d}-PUR", pid, "purchase_signal", f"https://trade.example/{i}",
                "HQ-03 Purchase Evidence", "P2", 0.9,
                json.dumps({"level": "P2", "has_confirmed_trade_buyer": True}),
                "hq03:purchase:v1", now, now,
            ),
        )
        conn.execute(
            """INSERT INTO prospect_evidence(
                   id, candidate_id, evidence_type, source_url, source_title, raw_text,
                   confidence, metadata_json, provenance, observed_at, created_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                f"EV-{i:03d}-TRD", pid, "importyeti_trade", f"https://trade.example/ship/{i}",
                "Trade Shipment", "x" * 400, 0.8,
                json.dumps({"shipments": 5, "origin": "CN"}), "trade", now, now,
            ),
        )
        if outcome == "provider_retry":
            conn.execute(
                """INSERT INTO change_log(entity, entity_id, field, old_value, new_value, actor, reason, changed_at)
                   VALUES('prospect_candidates', ?, 'next_contact_review_at', '', '2026-12-08', 'agent_review_triage', 'retry', ?)""",
                (pid, now),
            )
    conn.commit()


class TestLanjingPGPerfOptimizations123(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self._tmp.close()
        self.db_path = self._tmp.name
        conn = sqlite3.connect(self.db_path)
        conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
        _seed_rich_prospects(conn, count=30)
        conn.close()

    def tearDown(self) -> None:
        try:
            os.unlink(self.db_path)
        except OSError:
            pass

    def _open_sqlite(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def test_3_pg_compat_row_factory_shares_index_dicts(self) -> None:
        import postgres_compat as PGC

        class _FakeCol:
            def __init__(self, name):
                self.name = name

        class _FakeCursor:
            description = [_FakeCol("Id"), _FakeCol("Company_Name"), _FakeCol("Total_Score")]

        factory = PGC.pg_compat_row_factory(_FakeCursor())
        rows = [factory((f"P-{i}", f"Co {i}", i * 10)) for i in range(25)]
        for r in rows[1:]:
            self.assertIs(r._index, rows[0]._index)
            self.assertIs(r._lower_index, rows[0]._lower_index)
            self.assertIs(r._names, rows[0]._names)

    def test_1_list_prospects_batched_parity_and_constant_queries_sqlite(self) -> None:
        import router_discovery as RD
        import prospect_purchase_application_evidence as HPE
        import prospect_score_service as PSS
        from prospect_discovery_service import dedup_candidate

        for mode_name, kwargs, max_sql in (
            ("full", {"limit": 100, "compact": 0, "summary_only": 0}, 18),
            ("compact", {"limit": 100, "compact": 1, "summary_only": 0}, 18),
            ("summary", {"limit": 100, "compact": 0, "summary_only": 1}, 12),
        ):
            proxy = _CountingConnProxy(self._open_sqlite())
            with mock.patch.object(RD, "get_conn", return_value=proxy):
                res = RD.list_prospects(**kwargs)
            items = res["items"]
            self.assertEqual(len(items), 30, mode_name)
            self.assertLessEqual(
                len(proxy.sqls),
                max_sql,
                f"Expected O(1) queries (<= {max_sql}) for 30 prospects in {mode_name}, got {len(proxy.sqls)}",
            )

            check_conn = self._open_sqlite()
            try:
                by_id = {x["id"]: x for x in items}
                for pid in ("P-000", "P-001", "P-002", "P-010"):
                    item = by_id[pid]
                    self.assertEqual(item["source_summary"], RD._candidate_source_context(check_conn, pid))
                    self.assertEqual(item["buyer_icp_signal"], RD._prospect_buyer_icp_signal(check_conn, pid))
                    self.assertEqual(item["evidence_profile"], HPE.read_profile(check_conn, pid))
                    self.assertEqual(item["v3_quality_score"], HPE.get_v3(check_conn, pid, recalculate_if_missing=False))
                    self.assertEqual(item["product_match_count"], 2)
                    if mode_name == "full":
                        self.assertEqual(item["category_opportunities"], RD._category_opportunities(check_conn, pid))
                        self.assertEqual(item["v2_score"], PSS.get_score(check_conn, pid, recalculate_if_missing=False))
                        row = dict(check_conn.execute("SELECT * FROM prospect_candidates WHERE id=?", (pid,)).fetchone())
                        expected_dup = dedup_candidate(check_conn, company_name=row["company_name"], website=row.get("website"))
                        if expected_dup.get("prospect_id") == pid:
                            expected_dup = {**expected_dup, "status": "new", "prospect_id": None}
                        self.assertEqual(item["duplicate"], expected_dup)
                if mode_name != "summary":
                    self.assertEqual(by_id["P-001"]["duplicate"]["crm_customer_id"], "C-DOM")
                    self.assertEqual(by_id["P-002"]["duplicate"]["crm_customer_id"], "C-ALIAS")
                    self.assertEqual(by_id["P-004"]["duplicate"]["prospect_id"], "P-003")
            finally:
                check_conn.close()

    def test_1_preloaded_contacts_parity_in_qg03_and_inventory(self) -> None:
        import qg03_development_readiness as QG03
        import prospect_inventory_v3 as INV

        conn = self._open_sqlite()
        try:
            for pid in ("P-000", "P-001", "P-005", "P-010"):
                p = dict(conn.execute("SELECT * FROM prospect_candidates WHERE id=?", (pid,)).fetchone())
                contacts = [dict(r) for r in conn.execute("SELECT * FROM prospect_contacts WHERE candidate_id=?", (pid,))]
                self.assertEqual(
                    QG03.candidate(conn, p),
                    QG03.candidate(conn, p, preloaded_contacts=contacts),
                )
                self.assertEqual(
                    INV.material(conn, p),
                    INV.material(conn, p, preloaded_contacts=contacts),
                )
        finally:
            conn.close()

    @unittest.skipIf(PG17_BIN is None, "Local PG17 binary not installed")
    def test_real_pg17_all_three_optimizations(self) -> None:
        scripts_dir = str(_ROOT / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import postgres_isolated_rehearsal as PG_CLUSTER
        if sys.path[0] != str(_SERVER):
            sys.path.insert(0, str(_SERVER))
        from postgres_schema_installer import install_schema, provision_three_roles
        from database_runtime_factory import close_pg_pools, open_pg_connection
        import database_access as DB_ACCESS
        import acquisition_report_snapshots as SNAP
        import router_discovery as RD

        with PG_CLUSTER.cluster(PG17_BIN) as root:
            with closing(PG_CLUSTER.PG.connect(root)) as admin:
                with admin.transaction():
                    admin.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
                    passwords = provision_three_roles(admin)
                    admin.execute("GRANT CREATE ON DATABASE postgres TO crm_migrator")

            schema_name = "lj_pg_perf_123_test"
            base_env = {
                "CRM_ACTIVE_COMPANY": "LANJING",
                "CRM_OUTBOUND_BRAND": "lanjing",
                "CRM_DB_ENGINE": "postgresql",
                "CRM_PG_HOST": str(root / "socket"),
                "CRM_PG_PORT": str(PG_CLUSTER.PG.PORT),
                "CRM_PG_DATABASE": "postgres",
                "CRM_PG_SCHEMA": schema_name,
            }
            migrator_env = {**base_env, "CRM_PG_USER": "crm_migrator", "CRM_PG_PASSWORD": passwords["crm_migrator"]}
            app_env = {**base_env, "CRM_PG_USER": "crm_app", "CRM_PG_PASSWORD": passwords["crm_app"]}

            with mock.patch.dict(os.environ, migrator_env, clear=False):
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
                    _seed_rich_prospects(m_conn, count=30)

                    # #3: shared index dicts + schema cache + DDL invalidation
                    rows = m_conn.execute("SELECT id, company_name FROM prospect_candidates ORDER BY id LIMIT 10").fetchall()
                    for r in rows[1:]:
                        self.assertIs(r._index, rows[0]._index)
                        self.assertIs(r._lower_index, rows[0]._lower_index)

                    DB_ACCESS.invalidate_schema_cache()
                    m_conn.commit()
                    proxy_schema = _CountingConnProxy(m_conn)
                    self.assertTrue(DB_ACCESS.table_exists(proxy_schema, "prospect_candidates"))
                    self.assertTrue(DB_ACCESS.table_exists(proxy_schema, "prospect_candidates"))
                    self.assertEqual(len(proxy_schema.sqls), 1)
                    cols1 = DB_ACCESS.table_columns(proxy_schema, "prospect_candidates")
                    cols2 = DB_ACCESS.table_columns(proxy_schema, "prospect_candidates")
                    self.assertEqual(cols1, cols2)
                    self.assertEqual(len(proxy_schema.sqls), 2)

                    m_conn.execute("CREATE TABLE perf_tmp_ddl_lj (id TEXT PRIMARY KEY)")
                    m_conn.commit()
                    self.assertTrue(DB_ACCESS.table_exists(m_conn, "perf_tmp_ddl_lj"))
                    m_conn.execute("ALTER TABLE perf_tmp_ddl_lj ADD COLUMN extra_col TEXT")
                    m_conn.commit()
                    self.assertEqual(DB_ACCESS.table_columns(m_conn, "perf_tmp_ddl_lj"), {"id", "extra_col"})
                    m_conn.execute("DROP TABLE perf_tmp_ddl_lj")
                    m_conn.commit()
                    self.assertFalse(DB_ACCESS.table_exists(m_conn, "perf_tmp_ddl_lj"))
                finally:
                    m_conn.close()
                close_pg_pools()

            with mock.patch.dict(os.environ, app_env, clear=False):
                conn = open_pg_connection()
                try:
                    # #2: _signals() zero SELECT * + MVCC detection
                    proxy_sig = _CountingConnProxy(conn)
                    s0 = SNAP._signals(proxy_sig)
                    self.assertEqual([q for q in proxy_sig.sqls if "SELECT *" in q.upper()], [])
                    self.assertEqual(s0, SNAP._signals(conn))

                    conn.execute("UPDATE prospect_candidates SET company_name='Renamed Buyer 000' WHERE id='P-000'")
                    conn.commit()
                    s1 = SNAP._signals(conn)
                    self.assertNotEqual(s1, s0)

                    conn.execute(
                        """INSERT INTO prospect_candidates(id, company_name, normalized_name, country, discovery_status, created_at, updated_at)
                           VALUES('P-NEW', 'New Co', 'new', 'KR', 'discovered', '2026-12-07 08:00:00', '2026-12-07 08:00:00')"""
                    )
                    conn.commit()
                    s2 = SNAP._signals(conn)
                    self.assertNotEqual(s2, s1)

                    conn.execute("DELETE FROM prospect_candidates WHERE id='P-NEW'")
                    conn.commit()
                    s3 = SNAP._signals(conn)
                    self.assertNotEqual(s3, s2)

                    # #1: list_prospects O(1) queries on real PG17
                    proxy_list = _CountingConnProxy(conn)
                    with mock.patch.object(RD, "get_conn", return_value=proxy_list):
                        with mock.patch.object(proxy_list, "close", lambda: None):
                            res = RD.list_prospects(limit=100, compact=1)
                    self.assertEqual(len(res["items"]), 30)
                    self.assertLessEqual(len(proxy_list.sqls), 18)

                    # Regression: Today workbench & owner-work PG17 boolean predicates
                    import queries as Q
                    import multi_sales_original_views_m631 as ORIG
                    conn.execute(
                        """UPDATE customers SET status='已发邮件', tz='Asia/Seoul',
                                  first_touch_at='2026-11-20 09:00:00', last_touch_at='2026-11-20 09:00:00'
                           WHERE id='C-DOM'"""
                    )
                    conn.commit()
                    wb_non_strict = Q.workbench(conn, compact=True)
                    self.assertIn("counts", wb_non_strict)
                    conn.execute(
                        """INSERT INTO crm_users(id,username,display_name,role,status,created_at)
                           VALUES('usr_sales_test','sales@lanjingchemical.com','Sales','sales','active','2026-12-07 09:00:00')"""
                    )
                    conn.commit()
                    self.assertIn("counts", ORIG.original_workbench(conn, "usr_sales_test"))
                    self.assertIn("counts", ORIG.original_task_worker(conn, "usr_sales_test"))
                    self.assertIn("counts", ORIG.original_agent_queue(conn, "usr_sales_test"))
                finally:
                    conn.close()
                close_pg_pools()


if __name__ == "__main__":
    unittest.main()
