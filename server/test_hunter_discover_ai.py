"""Unit tests for hunter_discover_ai_service (Discover AI + live quota tracking)."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("CRM_TEST_MODE", "1")

import hunter_discover_ai_service as HDAI


def _seed_db(path: Path):
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE customers (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            domain TEXT
        );
        CREATE TABLE discovery_runs (
            id TEXT PRIMARY KEY,
            product_scope TEXT NOT NULL DEFAULT '[]',
            country_scope TEXT NOT NULL DEFAULT '[]',
            created_by TEXT NOT NULL DEFAULT 'manual_api',
            acquisition_run_id TEXT,
            queries_json TEXT NOT NULL DEFAULT '[]',
            intent_stats_json TEXT NOT NULL DEFAULT '{}',
            funnel_stats_json TEXT NOT NULL DEFAULT '{}',
            progress_json TEXT NOT NULL DEFAULT '{}',
            settings_snapshot_json TEXT NOT NULL DEFAULT '{}',
            status TEXT NOT NULL DEFAULT 'pending',
            started_at TEXT,
            completed_at TEXT,
            found_companies INTEGER NOT NULL DEFAULT 0,
            new_candidates INTEGER NOT NULL DEFAULT 0,
            qualified_candidates INTEGER NOT NULL DEFAULT 0,
            error TEXT
        );
        CREATE TABLE prospect_candidates (
            id TEXT PRIMARY KEY,
            discovery_run_id TEXT,
            company_name TEXT NOT NULL,
            normalized_name TEXT,
            country TEXT,
            target_country TEXT,
            country_validation_status TEXT NOT NULL DEFAULT 'unknown',
            country_validation_reason TEXT,
            country_validation_signals_json TEXT NOT NULL DEFAULT '[]',
            website TEXT,
            domain TEXT,
            company_type TEXT,
            buyer_fit TEXT,
            buyer_fit_reason TEXT,
            buyer_fit_signals_json TEXT NOT NULL DEFAULT '[]',
            review_priority INTEGER NOT NULL DEFAULT 0,
            review_tier TEXT NOT NULL DEFAULT 'low',
            review_priority_reason TEXT,
            description TEXT,
            email TEXT,
            phone TEXT,
            linkedin_url TEXT,
            contact_research_status TEXT NOT NULL DEFAULT 'not_started',
            contact_research_attempts INTEGER NOT NULL DEFAULT 0,
            last_contact_research_at TEXT,
            contact_research_outcome TEXT,
            next_contact_review_at TEXT,
            hold_reason TEXT,
            discovery_status TEXT NOT NULL DEFAULT 'discovered',
            total_score INTEGER NOT NULL DEFAULT 0,
            crm_customer_id TEXT,
            created_at TEXT,
            updated_at TEXT
        );
        CREATE TABLE prospect_evidence (
            id TEXT PRIMARY KEY,
            candidate_id TEXT NOT NULL,
            product_code TEXT,
            evidence_type TEXT NOT NULL,
            source_url TEXT NOT NULL,
            source_title TEXT,
            raw_text TEXT,
            confidence REAL,
            metadata_json TEXT NOT NULL DEFAULT '{}',
            provenance TEXT,
            observed_at TEXT,
            created_at TEXT
        );
        CREATE TABLE change_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            entity TEXT,
            entity_id TEXT,
            field TEXT,
            old_value TEXT,
            new_value TEXT,
            actor TEXT,
            reason TEXT,
            worker_run_id TEXT,
            evidence_json TEXT,
            changed_at TEXT
        );
        """
    )
    conn.commit()
    return conn


def _fake_account(_key):
    return {
        "data": {
            "plan_name": "Free",
            "reset_date": "2027-01-04",
            "requests": {
                "credits": {"used": 3.0, "available": 50.0, "remaining": 47.0},
                "searches": {"used": 3, "available": 50, "remaining": 47},
                "verifications": {"used": 6, "available": 100, "remaining": 94},
            },
        }
    }


class HunterDiscoverAiTests(unittest.TestCase):
    def test_discover_ai_dedupes_filters_persists_and_tracks_quota(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = _seed_db(Path(tmp) / "test.db")
            conn.execute("INSERT INTO customers VALUES ('CUS-1','Existing Korea Co','existing.co.kr')")
            conn.execute(
                "INSERT INTO prospect_candidates(id, company_name, normalized_name, domain) VALUES ('PRO-1','Already Candidate','already candidate','already.co.kr')"
            )
            conn.commit()

            def fake_discover(_query, _limit, _key):
                return {
                    "data": [
                        {"domain": "existing.co.kr", "organization": "Existing Korea Co", "emails_count": {"personal": 5, "generic": 2, "total": 7}},
                        {"domain": "already.co.kr", "organization": "Already Candidate", "emails_count": {"personal": 2, "generic": 1, "total": 3}},
                        {"domain": "linkedin.com", "organization": "LinkedIn", "emails_count": {"personal": 100, "generic": 10, "total": 110}},
                        {"domain": "badru.ru", "organization": "Russian Polymer", "emails_count": {"personal": 3, "generic": 1, "total": 4}},
                        {"domain": "hanpolymer.co.kr", "organization": "Han Polymer Masterbatch", "emails_count": {"personal": 6, "generic": 2, "total": 8}},
                        {"domain": "seoulcompound.kr", "organization": "Seoul Compounding Co., Ltd.", "emails_count": {"personal": 1, "generic": 1, "total": 2}},
                    ],
                    "meta": {"results": 6, "filters": {"headquarters_location": {"include": [{"country": "KR"}]}}},
                }

            res = HDAI.run_discover_ai(
                conn,
                query="Plastic masterbatch and polymer compounding manufacturers in South Korea",
                country="South Korea",
                limit=25,
                discover_transport=fake_discover,
                account_transport=_fake_account,
            )
            self.assertTrue(res["ok"])
            self.assertFalse(res["sent"])
            self.assertEqual(res["promoted"], 0)
            self.assertEqual(res["found_companies"], 6)
            self.assertEqual(res["new_candidates"], 2)
            self.assertEqual(res["skipped_existing_customer"], 1)
            self.assertEqual(res["skipped_existing_candidate"], 1)
            self.assertEqual(res["skipped_filtered"], 2)

            # Check quota counters accurately reflect 1 used / 29 remaining out of 30
            q = res["quota"]
            self.assertEqual(q["credits"]["remaining"], 47.0)
            self.assertEqual(q["discover_ai"]["used"], 1)
            self.assertEqual(q["discover_ai"]["available"], 30)
            self.assertEqual(q["discover_ai"]["remaining"], 29)
            self.assertEqual(len(q["recent_runs"]), 1)

            # Verify DB persistence
            rows = [dict(r) for r in conn.execute("SELECT * FROM prospect_candidates WHERE discovery_run_id=? ORDER BY id", (res["run_id"],)).fetchall()]
            self.assertEqual([r["domain"] for r in rows], ["hanpolymer.co.kr", "seoulcompound.kr"])
            self.assertEqual(rows[0]["review_tier"], "high")
            self.assertEqual(rows[0]["total_score"], 55)
            self.assertEqual(rows[0]["country"], "South Korea")
            evs = conn.execute("SELECT COUNT(*) FROM prospect_evidence WHERE provenance='hunter_discover_ai'").fetchone()[0]
            self.assertEqual(evs, 2)
            conn.close()

    def test_blocks_russia_and_iran_queries(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = _seed_db(Path(tmp) / "test.db")
            with self.assertRaises(ValueError):
                HDAI.run_discover_ai(
                    conn,
                    query="Plastic masterbatch manufacturers in Russia",
                    country="Russia",
                    discover_transport=lambda *a: {},
                    account_transport=_fake_account,
                )
            with self.assertRaises(ValueError):
                HDAI.run_discover_ai(
                    conn,
                    query="伊朗塑料母粒厂",
                    country="Iran",
                    discover_transport=lambda *a: {},
                    account_transport=_fake_account,
                )
            conn.close()

    def test_multi_country_empty_and_chinese_query_builder_and_quota_unavailable(self):
        q_empty, clist, _ = HDAI.build_discover_query(
            query="",
            industry="masterbatch_compounding",
            countries=["South Korea", "Malaysia", "Vietnam"],
        )
        self.assertIn("masterbatch", q_empty.lower())
        self.assertIn("South Korea, Malaysia, and Vietnam", q_empty)
        self.assertEqual(clist, ["South Korea", "Malaysia", "Vietnam"])

        q_zh, clist_zh, _ = HDAI.build_discover_query(
            query="农膜色母粒和抗紫外线工厂",
            industry="film_packaging_pipe",
            country="region:asia_focus",
        )
        self.assertIn("color masterbatch", q_zh)
        self.assertIn("agricultural greenhouse film", q_zh)
        self.assertIn("South Korea, Malaysia, Vietnam, and Singapore", q_zh)
        self.assertEqual(clist_zh, ["South Korea", "Malaysia", "Vietnam", "Singapore"])

        with tempfile.TemporaryDirectory() as tmp:
            conn = _seed_db(Path(tmp) / "test.db")
            def failing_account(_key):
                raise RuntimeError("network_down")
            snap = HDAI.quota_snapshot(conn, force_refresh=True, account_transport=failing_account)
            self.assertFalse(snap["quota_available"])
            self.assertEqual(snap["account_error"], "RuntimeError")
            conn.close()

        # Multi-country meta must NOT assign the first country (KR) to .com domains
        meta_multi = {
            "filters": {
                "headquarters_location": {
                    "include": [{"country": "KR"}, {"country": "MY"}, {"country": "VN"}, {"country": "SG"}]
                }
            }
        }
        self.assertEqual(HDAI._infer_country_from_meta(meta_multi, None), "")
        self.assertEqual(
            HDAI._infer_country_from_company_signals("belgesmalaysia.com", "Belges Materials Supply Sdn Bhd"),
            "Malaysia",
        )
        self.assertEqual(
            HDAI._infer_country_from_company_signals("vietmasterbatch.com", "Vietmasterbatch| Vietnam Filler Masterbatch"),
            "Vietnam",
        )
        self.assertEqual(
            HDAI._infer_country_from_company_signals("mahachem.com", "Maha Chemicals"),
            "",
        )


if __name__ == "__main__":
    unittest.main()
