from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import acquisition_report_snapshots as SNAP
import db
import prospect_score_repository as PSR
import qg03_development_readiness as QG03


class _CountingConn:
    def __init__(self, inner):
        self._inner = inner
        self.queries: list[str] = []

    def execute(self, sql, *args, **kwargs):
        self.queries.append(str(sql))
        return self._inner.execute(sql, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._inner, name)


class CpuHotspotFixesTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        db.init_db(self.conn)
        self.conn.commit()
        PSR.invalidate_discovery_products_cache()

    def tearDown(self):
        self.conn.close()
        PSR.invalidate_discovery_products_cache()

    def test_discovery_products_cached_and_preload_candidates_batches_queries(self):
        for i in range(5):
            cid = f"PRO-CPU-{i}"
            self.conn.execute(
                """INSERT INTO prospect_candidates(id, company_name, country, domain, website, buyer_fit, country_validation_status, discovery_status)
                   VALUES(?, ?, 'Germany', ?, ?, 'target_buyer', 'confirmed', 'qualified')""",
                (cid, f"PolyCo {i}", f"poly{i}.example", f"https://poly{i}.example"),
            )
            self.conn.execute(
                """INSERT INTO prospect_product_matches(id, candidate_id, product_code, match_type, match_score, reason)
                   VALUES(?, ?, 'AO-1010', 'strong', 85, 'official product page')""",
                (f"PPM-CPU-{i}", cid),
            )
            self.conn.execute(
                """INSERT INTO prospect_evidence(id, candidate_id, evidence_type, source_url, raw_text, created_at)
                   VALUES(?, ?, 'website_page', ?, 'We manufacture polymer masterbatch with AO-1010.', '2026-12-07 10:00:00')""",
                (f"PEV-CPU-{i}", cid, f"https://poly{i}.example/products"),
            )
        self.conn.commit()

        counting = _CountingConn(self.conn)
        repo = PSR.ProspectScoreRepository(counting).preload_candidates([f"PRO-CPU-{i}" for i in range(5)])
        for _ in range(25):
            repo.row("active_code", "AO-1010")
            repo.active_products()
            repo.rows("application_products")
        for i in range(5):
            self.assertEqual(len(repo.matches(f"PRO-CPU-{i}")), 1)
            self.assertEqual(len(repo.rows("original_pages", f"PRO-CPU-{i}")), 1)

        dp_queries = [q for q in counting.queries if "discovery_products" in q]
        ev_queries = [q for q in counting.queries if "prospect_evidence" in q]
        pm_queries = [q for q in counting.queries if "prospect_product_matches" in q]
        self.assertEqual(len(dp_queries), 1, f"expected 1 cached discovery_products query, got {len(dp_queries)}")
        self.assertEqual(len(ev_queries), 1, f"expected 1 batched prospect_evidence query, got {len(ev_queries)}")
        self.assertEqual(len(pm_queries), 1, f"expected 1 batched prospect_product_matches query, got {len(pm_queries)}")

    def test_qg03_batch_candidates_exact_parity_with_single_candidate(self):
        rows = []
        for i in range(3):
            cid = f"PRO-PAR-{i}"
            self.conn.execute(
                """INSERT INTO prospect_candidates(id, company_name, country, domain, website, buyer_fit, country_validation_status, discovery_status)
                   VALUES(?, ?, 'Italy', ?, ?, 'target_buyer', 'confirmed', 'qualified')""",
                (cid, f"Masterbatch {i}", f"mb{i}.example", f"https://mb{i}.example"),
            )
            self.conn.execute(
                """INSERT INTO prospect_contacts(id, candidate_id, email, verification_status, is_gateway, source_type, source_url, confidence)
                   VALUES(?, ?, ?, 'accepted', 1, 'company_contact_page', ?, 0.9)""",
                (f"PCO-PAR-{i}", cid, f"info@mb{i}.example", f"https://mb{i}.example/contact"),
            )
        self.conn.commit()
        rows = [dict(r) for r in self.conn.execute("SELECT * FROM prospect_candidates WHERE id LIKE 'PRO-PAR-%' ORDER BY id")]
        single = {r["id"]: QG03.candidate(self.conn, r) for r in rows}
        batched = QG03.batch_candidates(self.conn, rows)
        self.assertEqual(batched, single)

    def test_snapshot_root_redirects_readonly_instance_engine_path_to_writable_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            inst = Path(tmp) / "ouyuan"
            eng_db = inst / "engine" / "server" / "data" / "luoke_crm.db"
            eng_db.parent.mkdir(parents=True, exist_ok=True)
            with patch.dict(os.environ, {"CRM_INSTANCE_ROOT": str(inst)}):
                resolved = SNAP.root_for(eng_db)
                self.assertEqual(resolved, inst.resolve() / "data" / "luoke_crm.db.acquisition_reports_v1")
                other = Path(tmp) / "other" / "custom.db"
                self.assertEqual(SNAP.root_for(other), other.resolve().parent / "custom.db.acquisition_reports_v1")


if __name__ == "__main__":
    unittest.main()
