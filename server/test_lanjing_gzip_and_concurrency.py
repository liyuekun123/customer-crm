"""Tests for #1 (GZipMiddleware on 4180 + 4181 gateway) and #2 (website fetch + AI research concurrency)."""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

_SERVER = Path(__file__).resolve().parent
if str(_SERVER) not in sys.path:
    sys.path.insert(0, str(_SERVER))


class TestLanjingGZipAndConcurrency(unittest.TestCase):
    def test_1_gzip_middleware_on_app_and_auth_gateway(self) -> None:
        from fastapi.middleware.gzip import GZipMiddleware
        from fastapi.testclient import TestClient
        import app as crm_app
        import auth_gateway as GATEWAY

        self.assertIn(GZipMiddleware, [m.cls for m in crm_app.app.user_middleware])

        gw_app = GATEWAY.create_app(
            username="testuser",
            password="test-password-1234567890",
            session_secret="s" * 40,
            upstream_base_url="http://127.0.0.1:4180",
        )
        self.assertIn(GZipMiddleware, [m.cls for m in gw_app.user_middleware])

        client = TestClient(crm_app.app)
        r = client.get("/app.js", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers.get("content-encoding"), "gzip")
        self.assertIn("no-store", r.headers.get("cache-control", ""))
        raw_len = len(r.content)
        wire_len = int(r.headers.get("content-length") or 0)
        self.assertGreater(raw_len, 500_000)
        if wire_len:
            self.assertLess(wire_len, raw_len * 0.35)

        r_plain = client.get("/app.js", headers={"Accept-Encoding": "identity"})
        self.assertEqual(r_plain.status_code, 200)
        self.assertNotEqual(r_plain.headers.get("content-encoding"), "gzip")
        self.assertEqual(r_plain.content, r.content)

    def test_2a_website_research_wave_concurrency_parity_and_speedup(self) -> None:
        import prospect_website_research as PWR

        self.assertEqual(PWR._website_fetch_workers(custom_fetcher=False), PWR.DEFAULT_FETCH_WORKERS)
        self.assertEqual(PWR._website_fetch_workers(custom_fetcher=True), 1)

        docs = {
            "https://wave-demo.example/": (
                '<a href="/contact">Contact</a>'
                '<a href="/products">Products</a>'
                '<a href="/about">About Us</a>'
                '<a href="/applications">Applications</a>'
            ),
            "https://wave-demo.example/contact": "Procurement Manager Minho minho@wave-demo.example +82 10 1234 5678",
            "https://wave-demo.example/products": (
                'Polymer masterbatch <a href="/products/uv-stabilizers">UV Stabilizer Masterbatch</a>'
            ),
            "https://wave-demo.example/about": "Engineering plastics compounder in Korea.",
            "https://wave-demo.example/applications": "Automotive PP compounding and cable extrusion.",
            "https://wave-demo.example/products/uv-stabilizers": "UV-328 and AO-1010 additive masterbatch.",
        }

        serial = PWR.research_website(
            "https://wave-demo.example/", [], fetcher=lambda u: docs[u], max_pages=5, fetch_workers=1
        )

        lock = threading.Lock()
        in_flight = 0
        max_in_flight = 0

        def slow_fetch(url: str) -> str:
            nonlocal in_flight, max_in_flight
            with lock:
                in_flight += 1
                if in_flight > max_in_flight:
                    max_in_flight = in_flight
            try:
                time.sleep(0.12)
                return docs[url]
            finally:
                with lock:
                    in_flight -= 1

        t0 = time.perf_counter()
        parallel = PWR.research_website(
            "https://wave-demo.example/", [], fetcher=slow_fetch, max_pages=5, fetch_workers=4
        )
        elapsed = time.perf_counter() - t0

        self.assertGreaterEqual(max_in_flight, 3)
        self.assertLess(elapsed, 0.52)
        self.assertEqual({p["url"] for p in parallel["pages"]}, {p["url"] for p in serial["pages"]})
        self.assertEqual(parallel["pages"][0]["url"], serial["pages"][0]["url"])
        self.assertEqual(parallel["emails"], serial["emails"])
        self.assertEqual(parallel["errors"], serial["errors"])

    def test_2b_ai_research_wave_concurrency_atomic_budget_order_and_audit(self) -> None:
        import agent_work_service as AWS
        import services as SV

        self.assertEqual(AWS._ai_research_workers("postgresql"), AWS.DEFAULT_AI_RESEARCH_WORKERS_PG)
        self.assertEqual(AWS._ai_research_workers("sqlite"), 1)

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "test.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                """CREATE TABLE agent_work_runs (
                    id TEXT PRIMARY KEY,
                    status TEXT,
                    requested_limit INTEGER,
                    actor TEXT,
                    acquisition_run_id TEXT,
                    started_at TEXT,
                    finished_at TEXT,
                    result_json TEXT
                )"""
            )
            conn.commit()
            conn.close()

            def open_db():
                c = sqlite3.connect(str(db_path))
                c.row_factory = sqlite3.Row
                return c

            fake_items = [
                {"source_ref": "P-1", "state": "review_triage", "review_priority": 90, "v2_score": {"total_score": 80}},
                {"source_ref": "P-2", "state": "review_triage", "review_priority": 85, "v2_score": {"total_score": 78}},
                {"source_ref": "P-3", "state": "contacts", "review_priority": 80, "v2_score": {"total_score": 75}},
                {"source_ref": "P-4", "state": "review_triage", "review_priority": 75, "v2_score": {"total_score": 70}},
            ]

            lock = threading.Lock()
            in_flight = 0
            max_in_flight = 0
            reserve_threads: list[int] = []
            observed_audit_runs: dict[str, str | None] = {}
            reserved_count = 0

            def fake_reserve(_conn, _run_id, item, **_kw):
                nonlocal reserved_count
                reserve_threads.append(threading.get_ident())
                reserved_count += 1
                if reserved_count > 3:
                    return None
                return {**item, "research_budget_day": "2026-12-07"}

            def slow_triage(cid: str) -> dict:
                nonlocal in_flight, max_in_flight
                observed_audit_runs[cid] = SV.current_audit_context().get("worker_run_id")
                with lock:
                    in_flight += 1
                    if in_flight > max_in_flight:
                        max_in_flight = in_flight
                try:
                    time.sleep(0.15)
                    return {"state_after": "qualified", "candidate_id": cid}
                finally:
                    with lock:
                        in_flight -= 1

            def slow_research(cid: str) -> dict:
                nonlocal in_flight, max_in_flight
                observed_audit_runs[cid] = SV.current_audit_context().get("worker_run_id")
                with lock:
                    in_flight += 1
                    if in_flight > max_in_flight:
                        max_in_flight = in_flight
                try:
                    time.sleep(0.15)
                    return {"state_after": "recommended", "candidate_id": cid}
                finally:
                    with lock:
                        in_flight -= 1

            main_tid = threading.get_ident()
            with (
                mock.patch.dict(os.environ, {"CRM_AI_RESEARCH_WORKERS": "3"}, clear=False),
                mock.patch.object(AWS, "get_conn", side_effect=open_db),
                mock.patch.object(AWS, "queue_snapshot", return_value={"counts": {"auto": 4, "review_triage": 3}, "auto": fake_items}),
                mock.patch.object(AWS.RESEARCH_CONTINUITY, "eligible_items", return_value=fake_items),
                mock.patch.object(AWS, "_select_research_work", return_value=fake_items),
                mock.patch.object(AWS.RESEARCH_CONTINUITY, "reserve", side_effect=fake_reserve),
                mock.patch.object(AWS.INV, "recheck", return_value=True),
                mock.patch.object(AWS, "_reuse_discovery_verified_gateway", return_value=[]),
                mock.patch.object(AWS, "_review_triage", side_effect=slow_triage),
                mock.patch.object(AWS, "_research", side_effect=slow_research),
            ):
                t0 = time.perf_counter()
                with SV.audit_scope(run_id="ORCH-TEST-LJ", evidence={"test": True}):
                    out = AWS._process_research_only_unlocked(limit=4)
                elapsed = time.perf_counter() - t0

            self.assertEqual(set(reserve_threads), {main_tid})
            self.assertGreaterEqual(max_in_flight, 3)
            self.assertLess(elapsed, 0.38)
            self.assertEqual([r["item"]["source_ref"] for r in out["results"]], ["P-1", "P-2", "P-3", "P-4"])
            self.assertEqual([r["status"] for r in out["results"]], ["researched", "researched", "researched", "waiting"])
            self.assertTrue(out["results"][3]["research_budget_blocked"])
            self.assertEqual(out["summary"]["concurrency_workers"], 3)
            self.assertEqual(observed_audit_runs, {"P-1": "ORCH-TEST-LJ", "P-2": "ORCH-TEST-LJ", "P-3": "ORCH-TEST-LJ"})


if __name__ == "__main__":
    unittest.main()
