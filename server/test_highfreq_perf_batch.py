"""Regression tests for batched high-frequency read paths (prospects, workbench, customer P1)."""
from __future__ import annotations

import sqlite3
import unittest

import db
import multi_sales_original_detail_m638 as DETAIL
import multi_sales_original_restricted_m637 as RESTRICTED
import prospect_category_production as PRODUCTION
import prospect_discovery_service as DISCOVERY
from prospect_promotion_repository import PromotionRepository


class _CountingConn:
    def __init__(self, inner):
        self._inner = inner
        self.sqls: list[str] = []

    def execute(self, sql, params=None):
        self.sqls.append(" ".join(str(sql).split()))
        return self._inner.execute(sql, params) if params is not None else self._inner.execute(sql)

    def __getattr__(self, name):
        return getattr(self._inner, name)


class HighFreqPerfBatchTests(unittest.TestCase):
    def test_term_in_text_fast_path_matches_word_boundaries(self):
        self.assertTrue(DISCOVERY._term_in_text("AO-168", "We supply ao-168 and AO-1010."))
        self.assertFalse(DISCOVERY._term_in_text("PPO", "customer support portal"))
        self.assertTrue(DISCOVERY._term_in_text("PPO", "modified ppo compound"))
        self.assertTrue(DISCOVERY._term_in_text("抗氧剂", "塑料抗氧剂配方"))
        self.assertFalse(DISCOVERY._term_in_text("UV-328", "UV-3280 stabilized"))

    def test_category_production_substring_guards_preserve_multilingual_matches(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE TABLE prospect_candidates(
                id TEXT PRIMARY KEY, company_name TEXT, domain TEXT, website TEXT,
                buyer_fit TEXT, discovery_status TEXT
            );
            CREATE TABLE prospect_product_matches(
                id TEXT PRIMARY KEY, candidate_id TEXT, product_code TEXT,
                match_type TEXT, match_score REAL
            );
            CREATE TABLE prospect_quality_scores(
                candidate_id TEXT PRIMARY KEY, grade TEXT, reason_json TEXT, signal_json TEXT
            );
            CREATE TABLE prospect_evidence(
                id TEXT PRIMARY KEY, candidate_id TEXT, evidence_type TEXT,
                source_url TEXT, source_title TEXT, raw_text TEXT,
                confidence REAL, provenance TEXT, metadata_json TEXT, created_at TEXT
            );
            """
        )
        conn.execute(
            "INSERT INTO prospect_candidates VALUES('PRO-1','Acme Srl','acme.it','https://acme.it','target_buyer','discovered')"
        )
        conn.execute(
            """INSERT INTO prospect_evidence VALUES(
                'PEV-1','PRO-1','website_page','https://acme.it/prodotti',
                'Prodotti','I nostri prodotti includono antiossidanti e stabilizzanti UV per formulazioni plastiche e masterbatch industriali per uso tecnico.',
                0.9,'official','{}','2026-12-01 00:00:00'
            )"""
        )
        repo = PromotionRepository(conn).preload_promotion_candidates(
            ["PRO-1"], include_shadows=False, include_accepted_contacts=False
        )
        found, hashes = PRODUCTION._evidence(conn, "PRO-1", "acme.it", include_downstream=True, repository=repo)
        cats = {x["category"] for x in found}
        self.assertIn("Antioxidant", cats)
        self.assertIn("UV Stabilization", cats)
        self.assertEqual(len(hashes), 1)
        conn.close()

    def test_p1_history_customer_id_pushdown_filters_in_sql(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE TABLE crm_users(
                id TEXT PRIMARY KEY, username TEXT, display_name TEXT,
                role TEXT, status TEXT, password_hash TEXT
            );
            CREATE TABLE channel_accounts(
                id TEXT PRIMARY KEY, channel TEXT, account_key TEXT, status TEXT, company_id TEXT
            );
            CREATE TABLE user_channel_bindings(
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, account_id TEXT,
                active INTEGER DEFAULT 1, permission TEXT DEFAULT 'owner'
            );
            CREATE TABLE customers(
                id TEXT PRIMARY KEY, name TEXT, country TEXT,
                owner_user_id TEXT, excluded INTEGER DEFAULT 0, merged_into TEXT
            );
            CREATE TABLE tasks(
                id TEXT PRIMARY KEY, customer_id TEXT, action TEXT, status TEXT,
                note TEXT, created_at TEXT, updated_at TEXT, done_at TEXT
            );
            CREATE TABLE p1_retry_verifications(
                id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, conclusion TEXT,
                checked_by TEXT, checked_at TEXT, note TEXT
            );
            CREATE TABLE email_outbox(
                id TEXT PRIMARY KEY, customer_id TEXT, sales_owner_user_id TEXT,
                mailbox_account_id TEXT
            );
            """
        )
        conn.execute(
            "INSERT INTO crm_users VALUES('usr_alex','alex','Alex','sales','active','x')"
        )
        conn.execute(
            "INSERT INTO channel_accounts VALUES('acc_1','email','alex@example.com','active','LANJING')"
        )
        conn.execute(
            "INSERT INTO user_channel_bindings(user_id,account_id,active) VALUES('usr_alex','acc_1',1)"
        )
        conn.execute("INSERT INTO customers(id,name,owner_user_id) VALUES('CUS-0001','Alpha Co','usr_alex')")
        conn.execute("INSERT INTO customers(id,name,owner_user_id) VALUES('CUS-0002','Beta Co','usr_alex')")
        conn.execute(
            """INSERT INTO tasks(id,customer_id,action,status,note,created_at)
               VALUES('TSK-1','CUS-0001','Check P1','open','【系统高风险异常待处理】alpha','2026-12-01 10:00:00')"""
        )
        conn.execute(
            """INSERT INTO tasks(id,customer_id,action,status,note,created_at)
               VALUES('TSK-2','CUS-0002','Check P1','open','【系统高风险异常待处理】beta','2026-12-01 10:00:00')"""
        )
        cc = _CountingConn(conn)
        out = DETAIL.customer_p1(cc, "usr_alex", "CUS-0001")
        self.assertEqual(out["total"], 0)
        task_sqls = [s for s in cc.sqls if "FROM tasks t" in s]
        self.assertEqual(len(task_sqls), 1)
        self.assertIn("t.customer_id=?", task_sqls[0])
        conn.close()


if __name__ == "__main__":
    unittest.main()
