import os
import json
import tempfile
import unittest

import db


class ProspectDiscoverySchemaTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="prospect-schema-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def _cols(self, table):
        return {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}

    def test_mvp_tables_columns_indexes_and_idempotent_init(self):
        db.init_db(self.conn)
        # Idempotency is part of the MVP migration contract.
        db.init_db(self.conn)

        expected = {
            "discovery_products": {
                "product_code", "category", "exact_keywords_json", "generic_keywords_json",
                "application_keywords_json", "buyer_type_keywords_json",
                "negative_keywords_json", "is_active",
            },
            "prospect_candidates": {
                "id", "company_name", "normalized_name", "country", "website", "domain",
                "company_type", "description", "discovery_status", "total_score",
                "crm_customer_id", "created_at", "updated_at",
            },
            "prospect_evidence": {
                "id", "candidate_id", "product_code", "evidence_type", "source_url",
                "source_title", "raw_text", "confidence", "created_at",
            },
            "prospect_product_matches": {
                "id", "candidate_id", "product_code", "match_type", "match_score",
                "reason", "evidence_count", "created_at", "updated_at",
            },
            "discovery_runs": {
                "id", "product_scope", "country_scope", "status", "started_at",
                "completed_at", "found_companies", "new_candidates",
                "qualified_candidates", "error",
            },
        }
        for table, cols in expected.items():
            self.assertTrue(cols.issubset(self._cols(table)), table)

        index_names = {r["name"] for r in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'"
        )}
        for name in (
            "idx_discovery_products_category",
            "idx_prospect_candidates_domain",
            "idx_prospect_candidates_name",
            "idx_prospect_candidates_status",
            "idx_prospect_evidence_candidate",
            "idx_prospect_matches_candidate",
            "idx_discovery_runs_status",
        ):
            self.assertIn(name, index_names)

    def test_foreign_keys_and_unique_candidate_product_match(self):
        db.init_db(self.conn)
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO discovery_products
               (product_code,category,created_at,updated_at) VALUES(?,?,?,?)""",
            ("TEST-PROD", "Test", now, now),
        )
        self.conn.execute(
            """INSERT INTO prospect_candidates
               (id,company_name,normalized_name,discovery_status,created_at,updated_at)
               VALUES(?,?,?,?,?,?)""",
            ("PRO-0001", "Example Polymer", "example polymer", "discovered", now, now),
        )
        self.conn.execute(
            """INSERT INTO prospect_product_matches
               (id,candidate_id,product_code,match_type,match_score,reason,evidence_count,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            ("PMT-0001", "PRO-0001", "TEST-PROD", "strong", 40, "exact product", 1, now, now),
        )
        with self.assertRaises(Exception):
            self.conn.execute(
                """INSERT INTO prospect_product_matches
                   (id,candidate_id,product_code,match_type,match_score,reason,evidence_count,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                ("PMT-0002", "PRO-0001", "TEST-PROD", "medium", 25, "duplicate", 1, now, now),
            )
        self.conn.rollback()

        with self.assertRaises(Exception):
            self.conn.execute(
                """INSERT INTO prospect_evidence
                   (id,candidate_id,evidence_type,source_url,created_at)
                   VALUES(?,?,?,?,?)""",
                ("PEV-0001", "PRO-NOT-FOUND", "website_product", "https://example.com", now),
            )

    def test_status_checks_fail_closed(self):
        db.init_db(self.conn)
        now = db.now_str()
        with self.assertRaises(Exception):
            self.conn.execute(
                """INSERT INTO prospect_candidates
                   (id,company_name,discovery_status,created_at,updated_at)
                   VALUES(?,?,?,?,?)""",
                ("PRO-0002", "Bad Status", "sent", now, now),
            )
        with self.assertRaises(Exception):
            self.conn.execute(
                "INSERT INTO discovery_runs(id,status) VALUES(?,?)",
                ("DRN-0001", "sending"),
            )

    def test_mvp_product_seed_is_complete_and_does_not_overwrite_manual_changes(self):
        db.init_db(self.conn)
        rows = {
            r["product_code"]: dict(r)
            for r in self.conn.execute(
                "SELECT * FROM discovery_products ORDER BY product_code"
            )
        }
        self.assertEqual(len(rows), 20)
        self.assertTrue({"AO-1010","AO-1076","AO-168","AO-1330","AO-626","UV-531","UV-328","UV-329","UV-P","UV-234","HALS-770","HALS-944","HALS-622","HALS-123","DBDPE","BDP","ADP","BDDP","FR-245","BPS"}.issubset(set(rows)))
        self.assertIn("antioxidant 1010", json.loads(rows["AO-1010"]["exact_keywords_json"]))
        self.assertIn("hindered phenolic antioxidant", json.loads(rows["AO-1010"]["generic_keywords_json"]))
        self.assertIn("polypropylene", json.loads(rows["AO-1010"]["application_keywords_json"]))
        self.assertIn("food antioxidant", json.loads(rows["AO-1010"]["negative_keywords_json"]))
        self.assertIn("phosphite antioxidant", json.loads(rows["AO-168"]["generic_keywords_json"]))
        self.assertIn("light stabilizer 944", json.loads(rows["HALS-944"]["exact_keywords_json"]))
        self.assertIn("outdoor plastics", json.loads(rows["HALS-944"]["application_keywords_json"]))
        self.assertIn("decabromodiphenyl ethane", json.loads(rows["DBDPE"]["exact_keywords_json"]))
        self.assertIn("wire and cable", json.loads(rows["DBDPE"]["application_keywords_json"]))
        self.assertIn("benzophenone UV absorber", json.loads(rows["UV-531"]["generic_keywords_json"]))
        self.assertIn("aluminum diethylphosphinate", json.loads(rows["ADP"]["exact_keywords_json"]))

        self.conn.execute(
            "UPDATE discovery_products SET category='Manual Override' WHERE product_code='AO-1010'"
        )
        self.conn.commit()
        db.init_db(self.conn)
        category = self.conn.execute(
            "SELECT category FROM discovery_products WHERE product_code='AO-1010'"
        ).fetchone()["category"]
        self.assertEqual(category, "Manual Override")

    def test_provenance_backfill_and_performance_indexes(self):
        db.init_db(self.conn)
        now = db.now_str()
        self.conn.execute(
            "INSERT INTO discovery_runs(id,product_scope,country_scope,status,created_by,acquisition_run_id) VALUES(?,?,?,?,?,?)",
            ("DRN-BF-1", "[]", "[]", "completed", "legacy", None),
        )
        self.conn.execute(
            "INSERT INTO discovery_runs(id,product_scope,country_scope,status,created_by,acquisition_run_id) VALUES(?,?,?,?,?,?)",
            ("DRN-MAN-1", "[]", "[]", "completed", "manual_api", None),
        )
        self.conn.execute(
            "INSERT INTO agent_work_runs(id,actor,status,started_at) VALUES(?,?,?,?)",
            ("AWR-BF-1", "other", "completed", now),
        )
        self.conn.execute(
            "INSERT INTO worker_orchestrator_runs(id,mode,status,started_at,created_at,updated_at) VALUES(?,?,?,?,?,?)",
            ("WOR-1", "execute", "completed", now, now, now),
        )
        self.conn.execute(
            """INSERT INTO worker_orchestrator_steps
               (id,run_id,step_index,step_name,status,result_json,started_at,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                "WOS-1",
                "WOR-1",
                1,
                "daily_acquisition",
                "completed",
                json.dumps({
                    "daily_run": {"id": "DAR-99"},
                    "discovery_run_id": "DRN-BF-1",
                    "result": {"run_id": "AWR-BF-1"},
                }),
                now,
                now,
                now,
            ),
        )
        self.conn.commit()
        db.init_db(self.conn)
        disc_bf = self.conn.execute("SELECT created_by,acquisition_run_id FROM discovery_runs WHERE id='DRN-BF-1'").fetchone()
        self.assertEqual(disc_bf["created_by"], "daily_acquisition")
        self.assertEqual(disc_bf["acquisition_run_id"], "DAR-99")
        disc_man = self.conn.execute("SELECT created_by,acquisition_run_id FROM discovery_runs WHERE id='DRN-MAN-1'").fetchone()
        self.assertEqual(disc_man["created_by"], "manual_api")
        self.assertIsNone(disc_man["acquisition_run_id"])
        work_bf = self.conn.execute("SELECT actor,acquisition_run_id FROM agent_work_runs WHERE id='AWR-BF-1'").fetchone()
        self.assertEqual(work_bf["actor"], "daily_acquisition")
        self.assertEqual(work_bf["acquisition_run_id"], "DAR-99")

        index_names = {r["name"] for r in self.conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        for name in (
            "idx_wos_step_status_time",
            "idx_wos_step_started",
            "idx_wos_step_finished",
            "idx_wos_daily_acq_inv",
            "idx_discovery_runs_pilot_stats",
            "idx_prospect_candidates_created_at",
            "idx_prospect_candidates_last_contact_res",
            "idx_prospect_candidates_updated_status",
            "idx_customers_source_primary",
            "idx_agent_work_runs_actor_status_started",
        ):
            self.assertIn(name, index_names)


if __name__ == "__main__":
    unittest.main()
