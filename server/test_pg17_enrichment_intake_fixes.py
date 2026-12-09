"""Regression tests for PG17 enrichment ID allocator, _PgDirectRecoveryRepo, and NULL geo SQL."""
from __future__ import annotations

import sqlite3
import unittest

import lanjing_intake_research_service as INTAKE_RES
import lanjing_intake_trial_service as INTAKE_TRIAL
import prospect_purchase_application_evidence as HPE


class _NoNullParamConn:
    """Wrapper that fails like PostgreSQL psycopg IndeterminateDatatype if `? IS NOT NULL` gets None."""

    def __init__(self, inner):
        self._inner = inner
        self.executed: list[tuple[str, tuple]] = []

    def execute(self, sql, params=()):
        s = str(sql)
        p = tuple(params) if params is not None else ()
        if "IS NOT NULL" in s.upper() and any(v is None for v in p):
            raise RuntimeError("Simulated PG IndeterminateDatatype: NULL parameter in IS NOT NULL")
        self.executed.append((s, p))
        return self._inner.execute(sql, p)

    def __getattr__(self, name):
        return getattr(self._inner, name)


class _PgCompatLikeConn:
    """Simulates PGCompatConnection (dialect='postgresql' + begin_write) backed by SQLite."""

    dialect = "postgresql"

    def __init__(self, inner):
        self._inner = inner
        self.commits = 0

    def begin_write(self):
        return None

    def execute(self, sql, params=None):
        adapted = (
            str(sql)
            .replace("%s", "?")
            .replace('COLLATE "C"', "")
            .replace("NULLS LAST", "")
            .replace("NULLS FIRST", "")
        )
        return self._inner.execute(adapted, params) if params is not None else self._inner.execute(adapted)

    def commit(self):
        self.commits += 1
        return self._inner.commit()

    def __getattr__(self, name):
        return getattr(self._inner, name)


class Pg17EnrichmentIntakeFixesTests(unittest.TestCase):
    def test_pg_direct_recovery_repo_has_card_and_domain_methods(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE TABLE contacts(id TEXT PRIMARY KEY, customer_id TEXT, email TEXT, source TEXT, notes TEXT);
            CREATE TABLE change_log(id INTEGER PRIMARY KEY AUTOINCREMENT, entity TEXT, entity_id TEXT, field TEXT, actor TEXT, reason TEXT);
            CREATE TABLE crm_intake_research_jobs(customer_id TEXT PRIMARY KEY, result_json TEXT);
            """
        )
        conn.execute(
            "INSERT INTO contacts VALUES('CON-1','CUS-1','buyer@acme.co.kr','Customer Intake business card:exhibition','')"
        )
        conn.execute(
            "INSERT INTO change_log(entity,entity_id,field,actor,reason) VALUES('contacts','CON-1','email','web','历史展会名片联系人逐条导入 #1')"
        )
        conn.execute(
            "INSERT INTO crm_intake_research_jobs VALUES('CUS-1','{\"status\":\"done\"}')"
        )
        pg_conn = _PgCompatLikeConn(conn)
        repo = INTAKE_RES._recovery_repo(pg_conn, None)
        self.assertIsInstance(repo, INTAKE_RES._PgDirectRecoveryRepo)
        rows = repo.card_rows("CUS-1", 30)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["email"], "buyer@acme.co.kr")
        self.assertIsNotNone(repo.card_import_audit("CON-1"))
        hist = repo.domain_history("CUS-1")
        self.assertIsNotNone(hist)
        self.assertIn("done", hist["result_json"])
        conn.close()

    def test_maybe_persist_inferred_geo_avoids_null_param_indeterminate_datatype(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE TABLE customers(id TEXT PRIMARY KEY, name TEXT, country TEXT, tz TEXT, domain TEXT, notes TEXT, profile_md TEXT, updated_at TEXT);
            CREATE TABLE change_log(id INTEGER PRIMARY KEY AUTOINCREMENT, entity TEXT, entity_id TEXT, field TEXT, old_value TEXT, new_value TEXT, actor TEXT, reason TEXT, worker_run_id TEXT, evidence_json TEXT, changed_at TEXT);
            """
        )
        conn.execute(
            "INSERT INTO customers(id,name,country,tz,updated_at) VALUES('CUS-9','Test Co',NULL,NULL,'2026-12-09 00:00:00')"
        )
        guarded = _NoNullParamConn(conn)
        # Provide provider_research with a timezone clue but no country so found_country is None
        updated, blocked = INTAKE_TRIAL._maybe_persist_inferred_customer_geo(
            guarded,
            "CUS-9",
            {"id": "CUS-9", "name": "Test Co", "country": None, "tz": None},
            {"email": "sales@testco.example", "phone": "+92 21 1234567"},
            None,
        )
        self.assertFalse(blocked)
        self.assertEqual(updated.get("tz"), "Asia/Karachi")
        row = conn.execute("SELECT country, tz FROM customers WHERE id='CUS-9'").fetchone()
        self.assertEqual(row["tz"], "Asia/Karachi")
        conn.close()

    def test_research_candidate_and_trade_only_auto_allocate_id_on_pg_compat_conn(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE TABLE discovery_products(product_code TEXT PRIMARY KEY, category TEXT, is_active INTEGER, application_keywords_json TEXT, buyer_type_keywords_json TEXT);
            CREATE TABLE prospect_candidates(
                id TEXT PRIMARY KEY, company_name TEXT, domain TEXT, website TEXT, country TEXT,
                buyer_fit TEXT, country_validation_status TEXT, company_type TEXT, email TEXT, phone TEXT,
                discovery_status TEXT, total_score INTEGER, crm_customer_id TEXT
            );
            CREATE TABLE prospect_evidence(
                id TEXT PRIMARY KEY, candidate_id TEXT, product_code TEXT, evidence_type TEXT,
                source_url TEXT, source_title TEXT, raw_text TEXT, confidence REAL,
                metadata_json TEXT, provenance TEXT, observed_at TEXT, created_at TEXT
            );
            CREATE TABLE prospect_contacts(
                id TEXT PRIMARY KEY, candidate_id TEXT, name TEXT, role_type TEXT, email TEXT,
                phone TEXT, whatsapp TEXT, linkedin TEXT, is_gateway INTEGER, verification_status TEXT
            );
            CREATE TABLE prospect_product_matches(
                id TEXT PRIMARY KEY, candidate_id TEXT, product_code TEXT, match_type TEXT, match_score REAL
            );
            CREATE TABLE prospect_quality_scores(
                candidate_id TEXT PRIMARY KEY, score_version TEXT, icp_score INTEGER, purchase_score INTEGER,
                product_application_score INTEGER, contactability_score INTEGER, company_quality_score INTEGER,
                timing_score INTEGER, total_score INTEGER, grade TEXT, hard_cap INTEGER,
                reason_json TEXT, signal_json TEXT, calculated_at TEXT
            );
            """
        )
        conn.execute(
            """INSERT INTO prospect_candidates VALUES(
                'PRO-PG1','PolyChem BV','polychem.nl','https://polychem.nl','Netherlands',
                'target_buyer','confirmed','compounder','info@polychem.nl',NULL,'discovered',70,NULL
            )"""
        )
        pg_conn = _PgCompatLikeConn(conn)
        seq = iter(["PEV-9001", "PEV-9002", "PEV-9003"])
        from unittest import mock
        with mock.patch("postgres_display_ids.allocate_id", side_effect=lambda *_a, **_k: next(seq)):
            out = HPE.research_candidate(
                pg_conn,
                "PRO-PG1",
                researcher=lambda *_a, **_k: {
                    "pages": [
                        {
                            "url": "https://polychem.nl/products",
                            "title": "Products",
                            "text": "PolyChem BV manufactures polyolefin masterbatch and PP compounds with antioxidants and UV stabilizers.",
                        }
                    ],
                    "errors": [],
                },
                searcher=lambda *_a, **_k: [],
            )
            self.assertTrue(out["ok"])
            self.assertGreaterEqual(pg_conn.commits, 1)
            out_trade = HPE.research_trade_only(pg_conn, "PRO-PG1", searcher=lambda *_a, **_k: [])
            self.assertTrue(out_trade["ok"])
        conn.close()


if __name__ == "__main__":
    unittest.main()
