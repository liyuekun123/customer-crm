"""Unit tests for Hunter.io + Apollo.io B2B Email Finder + QEV gate."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
import urllib.error
from pathlib import Path

os.environ.setdefault("CRM_TEST_MODE", "1")

import procurement_b2b_email_finder_service as B2B
import procurement_email_pattern_qev_service as PQ
import quickemailverification_service as QEV


def _seed_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE customers (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            domain TEXT,
            country TEXT,
            priority TEXT,
            status TEXT,
            owner_user_id TEXT,
            excluded INTEGER DEFAULT 0
        );
        CREATE TABLE contacts (
            id TEXT PRIMARY KEY,
            customer_id TEXT NOT NULL,
            name TEXT,
            role TEXT,
            role_class TEXT,
            email TEXT,
            email_type TEXT,
            email_mx INTEGER,
            is_do_not_send INTEGER DEFAULT 0,
            source TEXT,
            verified_at TEXT,
            verify_result TEXT,
            verify_note TEXT,
            notes TEXT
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
        CREATE TABLE crm_procurement_research (
            customer_id TEXT PRIMARY KEY,
            status TEXT,
            updated_at TEXT
        );
        """
    )
    QEV.ensure_schema(conn)
    conn.commit()
    conn.close()


def _conn_factory(path: Path):
    def _open():
        c = sqlite3.connect(str(path))
        c.row_factory = sqlite3.Row
        return c
    return _open


class ProcurementB2BEmailFinderTests(unittest.TestCase):
    def test_fail_closed_when_no_api_key_configured(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "test.db"
            _seed_db(db_path)
            old_h = os.environ.pop(B2B.HUNTER_KEY_ENV, None)
            old_a = os.environ.pop(B2B.APOLLO_KEY_ENV, None)
            try:
                res = B2B.run_batch(limit=2, conn_factory=_conn_factory(db_path))
                self.assertTrue(res["ok"])
                self.assertEqual(res.get("skipped"), "no_b2b_finder_api_key_configured")
                self.assertFalse(res["sent"])
            finally:
                if old_h is not None:
                    os.environ[B2B.HUNTER_KEY_ENV] = old_h
                if old_a is not None:
                    os.environ[B2B.APOLLO_KEY_ENV] = old_a

    def test_market_ordering_skips_low_priority_india_by_default_and_verifies_via_qev(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "test.db"
            _seed_db(db_path)
            open_conn = _conn_factory(db_path)
            conn = open_conn()
            # 1. Italy focus customer (Frilvam)
            conn.execute("INSERT INTO customers VALUES ('CUS-IT','Frilvam S.p.A.','frilvam.com','意大利','B','待开发','usr_alex',0)")
            conn.execute("INSERT INTO crm_procurement_research VALUES ('CUS-IT','done_no_buyer','2026-12-01 00:00:00')")
            conn.execute(
                "INSERT INTO contacts VALUES ('CON-IT','CUS-IT','Martina Bianchi','General Manager Purchasing','采购','','',NULL,0,'External Agent API:public_procurement_research:ai',NULL,NULL,'','来源：https://www.frilvam.com/en/')"
            )
            # 2. Korea focus customer (must rank even higher than EU!)
            conn.execute("INSERT INTO customers VALUES ('CUS-KR','Korea Poly','koreapoly.co.kr','韩国','B','待开发','usr_alex',0)")
            conn.execute(
                "INSERT INTO contacts VALUES ('CON-KR','CUS-KR','Minsoo Park','Purchasing Manager','采购','','',NULL,0,'External Agent API:public_procurement_research:ai',NULL,NULL,'','来源：https://koreapoly.co.kr/')"
            )
            # 3. India low-priority customer (must be skipped by default!)
            conn.execute("INSERT INTO customers VALUES ('CUS-IN','India Plast','indiaplast.in','印度','A','待开发','usr_alex',0)")
            conn.execute(
                "INSERT INTO contacts VALUES ('CON-IN','CUS-IN','Rajesh Kumar','Purchase Head','采购','','',NULL,0,'External Agent API:public_procurement_research:ai',NULL,NULL,'','来源：https://indiaplast.in/')"
            )
            conn.commit()
            conn.close()

            hunter_calls = []

            def fake_hunter(first, last, domain, _key):
                hunter_calls.append((first, last, domain))
                if domain == "koreapoly.co.kr":
                    return {"data": {"email": "minsoo.park@koreapoly.co.kr", "score": 92, "verification": {"status": "valid"}}}
                if domain == "frilvam.com":
                    return {"data": {"email": "m.bianchi@frilvam.com", "score": 88, "verification": {"status": "accept_all"}}}
                return {"data": {}}

            def fake_qev(email, _key):
                if email == "minsoo.park@koreapoly.co.kr":
                    return {
                        "success": "true", "email": email, "result": "valid",
                        "reason": "accepted_email", "safe_to_send": "true",
                        "accept_all": "false", "role": "false", "disposable": "false",
                    }
                # Frilvam catch-all -> must be REJECTED by QEV gate!
                return {
                    "success": "true", "email": email, "result": "valid",
                    "reason": "accepted_email", "safe_to_send": "false",
                    "accept_all": "true", "role": "false", "disposable": "false",
                }

            res = B2B.run_batch(
                limit=5,
                conn_factory=open_conn,
                hunter_transport=fake_hunter,
                qev_transport=fake_qev,
                mx_resolver=lambda _e: ("ok", 1),
            )
            self.assertTrue(res["ok"])
            # Korea ran FIRST, Italy ran SECOND, India was skipped!
            self.assertEqual(hunter_calls, [
                ("Minsoo", "Park", "koreapoly.co.kr"),
                ("Martina", "Bianchi", "frilvam.com"),
            ])
            self.assertEqual(res["verified"], 1)
            self.assertEqual(res["verified_contacts"][0]["email"], "minsoo.park@koreapoly.co.kr")
            self.assertEqual(res["rejected"], 1)

            conn = open_conn()
            c_kr = dict(conn.execute("SELECT email, verify_result, verify_note, notes FROM contacts WHERE id='CON-KR'").fetchone())
            c_it = dict(conn.execute("SELECT email, notes FROM contacts WHERE id='CON-IT'").fetchone())
            conn.close()
            self.assertEqual(c_kr["email"], "minsoo.park@koreapoly.co.kr")
            self.assertEqual(c_kr["verify_result"], "通过")
            self.assertIn(PQ.HUMAN_REVIEW_LABEL, c_kr["verify_note"])
            # Catch-all email MUST NOT be written to contacts.email
            self.assertEqual(c_it["email"], "")
            self.assertIn(B2B.B2B_FINDER_MARKER, c_it["notes"])

    def test_apollo_fallback_preserves_linkedin_url_even_when_email_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "test.db"
            _seed_db(db_path)
            open_conn = _conn_factory(db_path)
            conn = open_conn()
            conn.execute("INSERT INTO customers VALUES ('CUS-MY','Poly MY','polymy.com.my','马来西亚','B','待开发','usr_alex',0)")
            conn.execute(
                "INSERT INTO contacts VALUES ('CON-MY','CUS-MY','Wei Lin','Procurement Manager','采购','','',NULL,0,'External Agent API:public_procurement_research:ai',NULL,NULL,'','来源：https://polymy.com.my/')"
            )
            conn.commit()
            conn.close()

            def fake_apollo(_f, _l, _d, _c, _k):
                return {
                    "person": {
                        "email": None,
                        "linkedin_url": "https://www.linkedin.com/in/wei-lin-procurement/",
                    }
                }

            res = B2B.run_batch(
                limit=2,
                conn_factory=open_conn,
                apollo_transport=fake_apollo,
                qev_transport=lambda _e, _k: {},
                mx_resolver=lambda _e: ("ok", 1),
            )
            self.assertEqual(res["verified"], 0)
            self.assertEqual(len(res["linkedin_enriched"]), 1)
            self.assertEqual(
                res["linkedin_enriched"][0]["linkedin_url"],
                "https://www.linkedin.com/in/wei-lin-procurement/",
            )
            conn = open_conn()
            notes = conn.execute("SELECT notes FROM contacts WHERE id='CON-MY'").fetchone()["notes"]
            conn.close()
            self.assertIn("https://www.linkedin.com/in/wei-lin-procurement/", notes)

    def test_http_402_halts_provider_gracefully(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "test.db"
            _seed_db(db_path)
            open_conn = _conn_factory(db_path)
            conn = open_conn()
            conn.execute("INSERT INTO customers VALUES ('CUS-1','VN Poly','vnpoly.vn','越南','B','待开发','usr_alex',0)")
            conn.execute(
                "INSERT INTO contacts VALUES ('CON-1','CUS-1','Minh Nguyen','Buyer','采购','','',NULL,0,'External Agent API:public_procurement_research:ai',NULL,NULL,'','来源：https://vnpoly.vn/')"
            )
            conn.commit()
            conn.close()

            def quota_err(*_args):
                raise urllib.error.HTTPError("https://api.hunter.io", 402, "Quota", {}, None)

            res = B2B.run_batch(
                limit=2,
                conn_factory=open_conn,
                hunter_transport=quota_err,
                qev_transport=lambda _e, _k: {},
            )
            self.assertTrue(res["ok"])
            self.assertIn("hunter", res["halted_providers"])
            self.assertEqual(res["verified"], 0)


if __name__ == "__main__":
    unittest.main()
