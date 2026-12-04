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
            domain TEXT,
            country TEXT,
            notes TEXT,
            updated_at TEXT
        );
        CREATE TABLE contacts (
            id TEXT PRIMARY KEY,
            customer_id TEXT NOT NULL,
            name TEXT,
            role TEXT,
            role_class TEXT,
            email TEXT,
            email_type TEXT,
            phone TEXT,
            email_status TEXT,
            is_primary INTEGER DEFAULT 0,
            is_fallback INTEGER DEFAULT 0,
            is_do_not_send INTEGER DEFAULT 0,
            source TEXT,
            verified_at TEXT,
            email_mx INTEGER DEFAULT 0,
            verify_result TEXT,
            verify_note TEXT,
            notes TEXT
        );
        CREATE TABLE email_verification_cache (
            email TEXT PRIMARY KEY,
            domain TEXT,
            status TEXT,
            verdict TEXT,
            reason TEXT,
            did_you_mean TEXT,
            role INTEGER,
            free INTEGER,
            disposable INTEGER,
            accept_all INTEGER,
            safe_to_send INTEGER,
            provider TEXT,
            raw_json TEXT,
            checked_at TEXT,
            expires_at TEXT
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
            conn.execute("INSERT INTO customers(id, name, domain) VALUES ('CUS-1','Existing Korea Co','existing.co.kr')")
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
            self.assertEqual(res["enriched_existing_customers"], 1)
            self.assertEqual(res["enriched_existing_candidates"], 1)
            self.assertEqual(len(res["existing_customer_matches"]), 1)
            self.assertEqual(res["existing_customer_matches"][0]["customer_id"], "CUS-1")
            self.assertTrue(res["existing_customer_matches"][0]["needs_personal_email"])
            self.assertEqual(len(res["existing_candidate_matches"]), 1)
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
            self.assertEqual(evs, 3)  # 2 new candidates + 1 enriched existing candidate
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

    def test_domain_search_enriches_existing_customer_and_dedups_contacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "test.db"
            conn = _seed_db(db_path)
            conn.execute("INSERT INTO customers(id, name, domain, country, notes) VALUES ('CUS-10','Existing Korea Co','existing.co.kr','', '')")
            conn.execute(
                "INSERT INTO contacts(id, customer_id, name, role, role_class, email, email_type, is_primary, notes) "
                "VALUES ('CON-1','CUS-10','Minho Lee','', '未分类', 'minho.lee@existing.co.kr','personal',0,'')"
            )
            conn.execute(
                "INSERT INTO contacts(id, customer_id, name, role, role_class, email, email_type, is_primary, notes) "
                "VALUES ('CON-2','CUS-10','Minji Park','Purchasing Manager','采购','','personal',0,'')"
            )
            conn.execute(
                "INSERT INTO prospect_candidates(id, company_name, normalized_name, domain, description) "
                "VALUES ('PRO-10','Sun Ace Kakoh','sun ace kakoh','sunace.com.sg','Initial')"
            )
            conn.commit()

            def open_conn():
                c = sqlite3.connect(str(db_path))
                c.row_factory = sqlite3.Row
                return c

            def fake_domain_search(dom, _limit, _key):
                if dom == "existing.co.kr":
                    return {
                        "data": {
                            "domain": "existing.co.kr",
                            "organization": "Existing Korea Co",
                            "country": "KR",
                            "industry": "Plastics Manufacturing",
                            "pattern": "{first}.{last}",
                            "emails": [
                                {"value": "minho.lee@existing.co.kr", "type": "personal", "confidence": 95, "first_name": "Minho", "last_name": "Lee", "position": "R&D Director", "phone_number": "+82-10-1111", "linkedin": "https://www.linkedin.com/in/minholee", "verification": {"status": "valid"}},
                                {"value": "minji.park@existing.co.kr", "type": "personal", "confidence": 98, "first_name": "Minji", "last_name": "Park", "position": "Purchasing Manager", "verification": {"status": "valid"}},
                                {"value": "jisoo.kim@existing.co.kr", "type": "personal", "confidence": 92, "first_name": "Jisoo", "last_name": "Kim", "position": "Supply Chain Specialist", "verification": {"status": "valid"}},
                                {"value": "bad@existing.co.kr", "type": "personal", "confidence": 80, "first_name": "Bad", "last_name": "User", "verification": {"status": "invalid"}},
                                {"value": "info@existing.co.kr", "type": "generic", "confidence": 99, "verification": {"status": "valid"}},
                            ],
                        }
                    }
                return {
                    "data": {
                        "domain": "sunace.com.sg",
                        "organization": "Sun Ace Kakoh",
                        "country": "SG",
                        "emails": [
                            {"value": "wei.tan@sunace.com.sg", "type": "personal", "confidence": 96, "first_name": "Wei", "last_name": "Tan", "position": "Procurement Manager", "verification": {"status": "valid"}},
                        ],
                    }
                }

            def fake_qev(email, _key):
                return {
                    "success": "true",
                    "email": email,
                    "result": "valid",
                    "reason": "accepted_email",
                    "accept_all": "false",
                    "disposable": "false",
                    "safe_to_send": "true",
                }

            old_qev_key = os.environ.get("CRM_QEV_API_KEY")
            os.environ["CRM_QEV_API_KEY"] = "test_qev_key"
            try:
                r_cust = HDAI.enrich_domain_contacts(
                    conn,
                    domain="existing.co.kr",
                    customer_id="CUS-10",
                    domain_transport=fake_domain_search,
                    account_transport=_fake_account,
                    qev_transport=fake_qev,
                    mx_resolver=lambda _e: ("ok", 1),
                    conn_factory=open_conn,
                )
            finally:
                if old_qev_key is None:
                    os.environ.pop("CRM_QEV_API_KEY", None)
                else:
                    os.environ["CRM_QEV_API_KEY"] = old_qev_key
            self.assertTrue(r_cust["ok"])
            self.assertEqual(r_cust["target_type"], "customer")
            self.assertEqual(len(r_cust["added_contacts"]), 1)
            self.assertEqual(r_cust["added_contacts"][0]["email"], "jisoo.kim@existing.co.kr")
            self.assertEqual(len(r_cust["updated_contacts"]), 2)
            self.assertEqual(len(r_cust["rejected_invalid_contacts"]), 1)
            self.assertIn("country=South Korea", r_cust["company_backfilled"])
            # Verify Minji Park (existing named buyer without email) got email + promoted!
            con2 = dict(conn.execute("SELECT * FROM contacts WHERE id='CON-2'").fetchone())
            self.assertEqual(con2["email"], "minji.park@existing.co.kr")
            self.assertEqual(con2["is_primary"], 1)
            # Verify Minho Lee got missing role + LinkedIn without duplicate row
            con1 = dict(conn.execute("SELECT * FROM contacts WHERE id='CON-1'").fetchone())
            self.assertEqual(con1["role"], "R&D Director")
            self.assertIn("linkedin.com/in/minholee", con1["notes"])
            total_cons = conn.execute("SELECT COUNT(*) FROM contacts WHERE customer_id='CUS-10'").fetchone()[0]
            self.assertEqual(total_cons, 3)

            # Verify prospect candidate enrichment too
            r_cand = HDAI.enrich_domain_contacts(
                conn,
                domain="sunace.com.sg",
                candidate_id="PRO-10",
                domain_transport=fake_domain_search,
                account_transport=_fake_account,
                qev_transport=fake_qev,
                mx_resolver=lambda _e: ("ok", 1),
                conn_factory=open_conn,
            )
            self.assertTrue(r_cand["ok"])
            self.assertEqual(r_cand["target_type"], "candidate")
            pro10 = dict(conn.execute("SELECT * FROM prospect_candidates WHERE id='PRO-10'").fetchone())
            self.assertEqual(pro10["email"], "wei.tan@sunace.com.sg")
            self.assertEqual(pro10["country"], "Singapore")
            conn.close()


if __name__ == "__main__":
    unittest.main()
