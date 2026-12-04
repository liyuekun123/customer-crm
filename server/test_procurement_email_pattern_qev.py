"""Unit tests for controlled corporate email pattern inference + QEV verification."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("CRM_TEST_MODE", "1")

import db
import procurement_email_pattern_qev_service as PQ
import quickemailverification_service as QEV


def _seed_base_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE customers (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            domain TEXT,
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


class ProcurementEmailPatternQevTests(unittest.TestCase):
    def test_parse_person_name_filters_junk_and_keeps_real_names(self):
        self.assertEqual(PQ.parse_person_name("Mateusz Chojnacki"), ("mateusz", "chojnacki"))
        self.assertEqual(PQ.parse_person_name("José Paiva"), ("jose", "paiva"))
        self.assertEqual(PQ.parse_person_name("Dr. Zakir Hussain Ansari"), ("zakir", "ansari"))
        self.assertEqual(PQ.parse_person_name("Muhammet Imamoglu （穆萨）"), ("muhammet", "imamoglu"))
        self.assertEqual(PQ.parse_person_name("Kosti Rämö"), ("kosti", "ramo"))

        for bad in (
            "Other Enquiries For",
            "average savings across",
            "Majumi Chemicals Sp. z o.o.",
            "Distributing Premium",
            "Pharmaceutical Paper Food",
            "Search Engineering",
            "Chinese Version Indirect",
            "Call Us",
            "info@example.com",
            "SingleName",
            "Supplier Collaboration",
        ):
            self.assertIsNone(PQ.parse_person_name(bad), f"Should reject {bad!r}")

    def test_infer_domain_patterns_ignores_generic_and_previously_inferred(self):
        contacts = [
            {"id": "C1", "name": "Sales Desk", "email": "sales@acme.com", "is_do_not_send": 0},
            {"id": "C2", "name": "Grzegorz Kustra", "email": "g.kustra@acme.com", "is_do_not_send": 0},
            {"id": "C3", "name": "Katarzyna Pękalska", "email": "k.pekalska@acme.com", "is_do_not_send": 0},
            {
                "id": "C4",
                "name": "Already Inferred",
                "email": "already.inferred@acme.com",
                "notes": f"{PQ.INFERRED_MARKER} test",
                "is_do_not_send": 0,
            },
        ]
        patterns = PQ.infer_domain_patterns(contacts, "acme.com")
        self.assertEqual(len(patterns), 1)
        self.assertEqual(patterns[0]["template"], "f.last")
        self.assertEqual(patterns[0]["peer_count"], 2)

    def test_run_batch_verifies_valid_non_catchall_and_blocks_catchall_domain(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "test.db"
            _seed_base_db(db_path)
            open_conn = _conn_factory(db_path)
            conn = open_conn()
            # Customer 1: valid non-catch-all domain
            conn.execute(
                "INSERT INTO customers VALUES ('CUS-1','Majumi Chemicals','majumi-chemicals.com','A','待开发','usr_alex',0)"
            )
            conn.execute(
                "INSERT INTO crm_procurement_research VALUES ('CUS-1','done_no_buyer','2026-12-01 00:00:00')"
            )
            conn.execute(
                "INSERT INTO contacts VALUES ('CON-1','CUS-1','Grzegorz Kustra','Sales','商务','g.kustra@majumi-chemicals.com','personal',1,0,'官网','2026-12-01','通过','','')"
            )
            conn.execute(
                "INSERT INTO contacts VALUES ('CON-2','CUS-1','Mateusz Chojnacki','Purchasing Manager','采购','','',NULL,0,'External Agent API:public_procurement_research:ai',NULL,NULL,'','来源：https://majumi-chemicals.com/contact')"
            )
            # Customer 2: catch-all domain (accept_all=1) with 2 targets -> must halt after 1st check
            conn.execute(
                "INSERT INTO customers VALUES ('CUS-2','Catchall Plastics','catchall.com','B','待开发','usr_alex',0)"
            )
            conn.execute(
                "INSERT INTO contacts VALUES ('CON-3','CUS-2','Alice Brown','CEO','管理层','alice.brown@catchall.com','personal',1,0,'官网','2026-12-01','通过','','')"
            )
            conn.execute(
                "INSERT INTO contacts VALUES ('CON-4','CUS-2','Bob Smith','Buyer','采购','','',NULL,0,'External Agent API:public_procurement_research:ai',NULL,NULL,'','来源：https://catchall.com/team')"
            )
            conn.execute(
                "INSERT INTO contacts VALUES ('CON-5','CUS-2','Carol Jones','R&D Lead','技术研发','','',NULL,0,'External Agent API:public_procurement_research:ai',NULL,NULL,'','来源：https://catchall.com/team')"
            )
            conn.commit()
            conn.close()

            calls = []

            def fake_transport(email, _key):
                calls.append(email)
                if email == "m.chojnacki@majumi-chemicals.com":
                    return {
                        "success": "true",
                        "email": email,
                        "result": "valid",
                        "reason": "accepted_email",
                        "safe_to_send": "true",
                        "accept_all": "false",
                        "role": "false",
                        "disposable": "false",
                    }
                return {
                    "success": "true",
                    "email": email,
                    "result": "valid",
                    "reason": "accepted_email",
                    "safe_to_send": "false",
                    "accept_all": "true",
                    "role": "false",
                    "disposable": "false",
                }

            res = PQ.run_batch(
                limit=5,
                conn_factory=open_conn,
                transport=fake_transport,
                mx_resolver=lambda _e: ("ok", 1),
            )
            self.assertTrue(res["ok"])
            self.assertFalse(res["sent"])
            self.assertEqual(res["verified"], 1)
            self.assertEqual(res["verified_contacts"][0]["email"], "m.chojnacki@majumi-chemicals.com")
            # Catch-all domain stopped after 1st target (CON-5 never queried!)
            self.assertEqual(calls, ["m.chojnacki@majumi-chemicals.com", "bob.smith@catchall.com"])

            conn = open_conn()
            c2 = dict(conn.execute("SELECT * FROM contacts WHERE id='CON-2'").fetchone())
            c4 = dict(conn.execute("SELECT * FROM contacts WHERE id='CON-4'").fetchone())
            pr1 = dict(conn.execute("SELECT * FROM crm_procurement_research WHERE customer_id='CUS-1'").fetchone())
            conn.close()

            self.assertEqual(c2["email"], "m.chojnacki@majumi-chemicals.com")
            self.assertEqual(c2["verify_result"], "通过")
            self.assertIn(PQ.HUMAN_REVIEW_LABEL, c2["verify_note"])
            self.assertIn(PQ.INFERRED_MARKER, c2["notes"])
            self.assertEqual(pr1["status"], "done")
            # Catch-all target email MUST remain empty
            self.assertEqual(c4["email"], "")

    def test_run_batch_respects_outbound_qev_reserve_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "test.db"
            _seed_base_db(db_path)
            open_conn = _conn_factory(db_path)
            conn = open_conn()
            conn.execute(
                "INSERT INTO customers VALUES ('CUS-1','Majumi','majumi.com','A','待开发','usr_alex',0)"
            )
            conn.execute(
                "INSERT INTO contacts VALUES ('CON-1','CUS-1','Alice Smith','CEO','管理层','alice.smith@majumi.com','personal',1,0,'官网','2026-12-01','通过','','')"
            )
            conn.execute(
                "INSERT INTO contacts VALUES ('CON-2','CUS-1','Bob Jones','Buyer','采购','','',NULL,0,'External Agent API:public_procurement_research:ai',NULL,NULL,'','来源：https://majumi.com/team')"
            )
            stamp = QEV._now().strftime("%Y-%m-%d %H:%M:%S")
            limit_used = QEV.MAX_CALLS_PER_DAY - PQ.RESERVE_OUTBOUND_QEV_CALLS
            for idx in range(limit_used):
                conn.execute(
                    "INSERT INTO crm_qev_api_audit(email, requested_at, result, charged_candidate) VALUES (?, ?, 'passed', 1)",
                    (f"u{idx}@example.com", stamp),
                )
            conn.commit()
            conn.close()

            calls = []
            res = PQ.run_batch(
                limit=5,
                conn_factory=open_conn,
                transport=lambda e, _k: calls.append(e) or {},
                mx_resolver=lambda _e: ("ok", 1),
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res.get("skipped"), "daily_pattern_qev_budget_reached")
            self.assertEqual(calls, [])

    def test_run_batch_rejects_invalid_without_writing_email(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "test.db"
            _seed_base_db(db_path)
            open_conn = _conn_factory(db_path)
            conn = open_conn()
            conn.execute(
                "INSERT INTO customers VALUES ('CUS-1','Acme','acme.com','A','待开发','usr_alex',0)"
            )
            conn.execute(
                "INSERT INTO contacts VALUES ('CON-1','CUS-1','Alice Smith','CEO','管理层','alice.smith@acme.com','personal',1,0,'官网','2026-12-01','通过','','')"
            )
            conn.execute(
                "INSERT INTO contacts VALUES ('CON-2','CUS-1','Bob Jones','Buyer','采购','','',NULL,0,'External Agent API:public_procurement_research:ai',NULL,NULL,'','来源：https://acme.com/team')"
            )
            conn.commit()
            conn.close()

            res = PQ.run_batch(
                limit=3,
                conn_factory=open_conn,
                transport=lambda e, _k: {
                    "success": "true",
                    "email": e,
                    "result": "invalid",
                    "reason": "rejected_email",
                    "safe_to_send": "false",
                    "accept_all": "false",
                    "role": "false",
                    "disposable": "false",
                },
                mx_resolver=lambda _e: ("ok", 1),
            )
            self.assertEqual(res["verified"], 0)
            self.assertEqual(res["rejected"], 1)
            conn = open_conn()
            c2 = dict(conn.execute("SELECT email, notes FROM contacts WHERE id='CON-2'").fetchone())
            conn.close()
            self.assertEqual(c2["email"], "")
            self.assertIn(PQ.INFERRED_MARKER, c2["notes"])

    def test_stage2_named_email_targets_and_search_budget_five(self):
        import antigravity_crm_route as ROUTE
        import lanjing_procurement_contact_research_service as PROC

        customer = {"id": "CUS-9", "name": "Premix Group", "domain": "premixgroup.com", "country": "芬兰"}
        research_context = {
            "customer_id": "CUS-9",
            "known_contacts": [
                {"name": "Minna Gronholm", "role": "Sales", "role_class": "商务", "email": "minna.gronholm@premixgroup.com"},
                {"name": "Kosti Rämö", "role": "Supply Chain Manager", "role_class": "采购", "email": ""},
                {"name": "Other Enquiries For", "role": "Technical", "role_class": "技术研发", "email": ""},
            ],
        }
        targets = PROC._stage2_named_email_targets(customer, research_context, [])
        self.assertEqual(len(targets), 1)
        self.assertEqual(targets[0]["name"], "Kosti Rämö")
        self.assertIn('"Kosti Rämö" "@premixgroup.com"', targets[0]["suggested_queries"])

        captured = {}

        def fake_provider(payload):
            captured.update(payload)
            return {"contacts": []}

        PROC.investigate(
            customer,
            search_fn=lambda _q, _cap: [],
            fetch_fn=lambda _u: "",
            provider_fn=fake_provider,
            ai_allowed=True,
            research_context=research_context,
        )
        self.assertEqual(captured["research_budget"]["max_search_rounds"], 4)
        self.assertEqual(captured["research_budget"]["max_sources"], 6)
        self.assertEqual(len(captured["stage2_named_email_targets"]), 1)
        scope = ROUTE.build_scope("discover_procurement_contacts_v1", captured)
        self.assertEqual(scope["max_searches"], 4)
        self.assertEqual(scope["max_reads"], 6)


if __name__ == "__main__":
    unittest.main()
