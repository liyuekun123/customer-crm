"""Unit tests for procurement_linkedin_handoff_service."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("CRM_TEST_MODE", "1")

import procurement_linkedin_handoff_service as LH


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
            is_do_not_send INTEGER DEFAULT 0,
            verify_result TEXT,
            notes TEXT
        );
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY,
            customer_id TEXT NOT NULL,
            action TEXT,
            due_date TEXT,
            kind TEXT,
            priority TEXT,
            note TEXT,
            status TEXT,
            created_at TEXT,
            updated_at TEXT,
            task_type TEXT,
            inferred_task_type TEXT,
            inference_source TEXT,
            inference_confidence REAL,
            processing_state TEXT,
            next_worker_at TEXT,
            assigned_user_id TEXT
        );
        CREATE TABLE events (
            id TEXT PRIMARY KEY,
            customer_id TEXT,
            channel TEXT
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
    return conn


class ProcurementLinkedinHandoffTests(unittest.TestCase):
    def test_seeds_verified_linkedin_buyer_skips_direct_email_and_deduplicates(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = _seed_db(Path(tmp) / "test.db")
            # CUS-1: eligible named buyer with LinkedIn /in/ URL and only info@ email
            conn.execute(
                "INSERT INTO customers VALUES ('CUS-1','Plasper','plasper.com','Spain','B','待开发','usr_alex',0)"
            )
            conn.execute(
                "INSERT INTO contacts VALUES ('CON-1','CUS-1','Info','General','通用','info@plasper.com',0,'通过','')"
            )
            conn.execute(
                "INSERT INTO contacts VALUES ('CON-2','CUS-1','Nuria Garriga','Purchasing Manager','采购','',0,NULL,'LinkedIn: https://www.linkedin.com/in/nuria-garriga-967697129/')"
            )
            # CUS-2: already has verified direct buyer email -> must skip
            conn.execute(
                "INSERT INTO customers VALUES ('CUS-2','HasBuyer','hasbuyer.com','Germany','A','待开发','usr_alex',0)"
            )
            conn.execute(
                "INSERT INTO contacts VALUES ('CON-3','CUS-2','Max Weber','Buyer','采购','max.weber@hasbuyer.com',0,'通过','')"
            )
            conn.execute(
                "INSERT INTO contacts VALUES ('CON-4','CUS-2','Anna Klein','Purchasing Lead','采购','',0,NULL,'LinkedIn: https://www.linkedin.com/in/anna-klein/')"
            )
            # CUS-3: already has LinkedIn event -> must skip
            conn.execute(
                "INSERT INTO customers VALUES ('CUS-3','AlreadySent','alreadysent.com','UK','B','跟进中','usr_alex',0)"
            )
            conn.execute(
                "INSERT INTO contacts VALUES ('CON-5','CUS-3','John Doe','Buyer','采购','',0,NULL,'LinkedIn: https://www.linkedin.com/in/john-doe/')"
            )
            conn.execute("INSERT INTO events VALUES ('EVT-1','CUS-3','linkedin')")
            conn.commit()

            res1 = LH.seed_tasks(conn, limit=5)
            conn.commit()
            self.assertEqual(res1["created"], 1)
            self.assertEqual(res1["tasks"][0]["customer_id"], "CUS-1")
            self.assertEqual(res1["tasks"][0]["contact_id"], "CON-2")

            task = dict(conn.execute("SELECT * FROM tasks WHERE customer_id='CUS-1'").fetchone())
            self.assertEqual(task["kind"], "action")
            self.assertEqual(task["task_type"], "linkedin_manual")
            self.assertEqual(task["processing_state"], "idle")
            self.assertEqual(task["assigned_user_id"], "usr_alex")
            self.assertIn("https://www.linkedin.com/in/nuria-garriga-967697129/", task["note"])

            # Second run must deduplicate cleanly
            res2 = LH.seed_tasks(conn, limit=5)
            self.assertEqual(res2["created"], 0)
            conn.close()

    def test_respects_per_owner_open_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = _seed_db(Path(tmp) / "test.db")
            conn.execute(
                "INSERT INTO customers VALUES ('CUS-1','CompA','compa.com','Germany','A','待开发','usr_alex',0)"
            )
            conn.execute(
                "INSERT INTO contacts VALUES ('CON-1','CUS-1','Jane Roe','Buyer','采购','',0,NULL,'https://www.linkedin.com/in/jane-roe/')"
            )
            conn.execute(
                "INSERT INTO customers VALUES ('CUS-2','CompB','compb.com','Spain','B','待开发','usr_alex',0)"
            )
            conn.execute(
                "INSERT INTO contacts VALUES ('CON-2','CUS-2','Mark Lee','Buyer','采购','',0,NULL,'https://www.linkedin.com/in/mark-lee/')"
            )
            conn.commit()

            res = LH.seed_tasks(conn, limit=5, max_open_per_owner=1)
            self.assertEqual(res["created"], 1)
            self.assertEqual(res["skipped_owner_cap"], 1)
            conn.close()


if __name__ == "__main__":
    unittest.main()
