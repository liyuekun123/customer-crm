"""End-to-end tests for Lanjing independent Google Maps narrow-query acquisition."""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SERVER_DIR = Path(__file__).resolve().parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import db as DB
import prospect_lanjing_maps_provider as LM
import lanjing_maps_acquisition_worker as LM_WORKER
import prospect_discovery_settings as PSET
import prospect_discovery_worker as DWORK
import acquisition_supply_controller as ASC
import p3_work_budget as P3_BUDGET


def _make_sqlite_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    DB.init_db(conn)
    return conn


class TestProspectLanjingMapsIndependent(unittest.TestCase):
    def test_scope_is_strictly_15_priority_markets_without_excluded_geos(self):
        self.assertEqual(len(LM.COUNTRY_PLACES_CONFIG), 15)
        for blocked in ("Russia", "Iran", "India", "Pakistan", "Bangladesh", "China"):
            self.assertNotIn(blocked, LM.COUNTRY_PLACES_CONFIG)
        for required in ("South Korea", "Malaysia", "Singapore", "Vietnam", "Germany", "Italy", "France", "Spain"):
            self.assertIn(required, LM.COUNTRY_PLACES_CONFIG)
            cfg = LM.COUNTRY_PLACES_CONFIG[required]
            self.assertGreaterEqual(len(cfg["queries"]), 3)
            for q in cfg["queries"]:
                q_low = q.lower()
                self.assertNotIn("plastic factory", q_low)
                self.assertNotEqual(q_low.strip(), f"plastic manufacturer {required.lower()}")

    def test_completely_isolated_from_exhibition_source_registry(self):
        """Google Maps must NOT enter discovery_source_registry or compete with exhibition slots."""
        conn = _make_sqlite_conn()
        try:
            PSET.seed_defaults(conn)
            rows = conn.execute(
                "SELECT id FROM discovery_source_registry WHERE id LIKE 'SRC-LANJING-MAPS-%'"
            ).fetchall()
            self.assertEqual(len(rows), 0)
            sh = ASC.source_health(conn, {"timezone": "Asia/Shanghai", "policy": {}})
            maps_in_health = [s for s in sh["sources"] if s["source_id"].startswith("SRC-LANJING-MAPS-")]
            self.assertEqual(len(maps_in_health), 0)
        finally:
            conn.close()

    def test_google_places_primary_filters_mega_groups_nonbuyers_and_excluded_tlds(self):
        def fake_google(req):
            self.assertEqual(req["gl"], "it")
            self.assertEqual(req["hl"], "it")
            return {
                "places": [
                    {
                        "id": "p1",
                        "displayName": {"text": "Alpha FR Masterbatch Srl"},
                        "formattedAddress": "Via Roma 10, Milano, Italy",
                        "websiteUri": "https://www.alpha-masterbatch.example/",
                        "internationalPhoneNumber": "+39 02 1234567",
                        "primaryTypeDisplayName": {"text": "Plastic Resin Manufacturer"},
                        "rating": 4.7,
                        "userRatingCount": 24,
                    },
                    {
                        "id": "p2",
                        "displayName": {"text": "Avient Colorants Italy Srl"},
                        "formattedAddress": "Milano, Italy",
                        "websiteUri": "https://www.avient.com/italy",
                        "primaryTypeDisplayName": {"text": "Chemical plant"},
                    },
                    {
                        "id": "p3",
                        "displayName": {"text": "Beta Plexiglass Cutting Srl"},
                        "formattedAddress": "Milano, Italy",
                        "websiteUri": "https://betaplexiglass.example/",
                        "primaryTypeDisplayName": {"text": "Acrylic cutting"},
                    },
                    {
                        "id": "p4",
                        "displayName": {"text": "Russian Polymer Compound"},
                        "formattedAddress": "Moscow",
                        "websiteUri": "https://ruspoly.ru/",
                        "primaryTypeDisplayName": {"text": "Manufacturer"},
                    },
                    {
                        "id": "p5",
                        "displayName": {"text": "Social Only Masterbatch"},
                        "formattedAddress": "Turin, Italy",
                        "websiteUri": "https://www.facebook.com/socialmb",
                        "primaryTypeDisplayName": {"text": "Manufacturer"},
                    },
                    {
                        "id": "p6",
                        "displayName": {"text": "Gamma Polyolefin Compounding Srl"},
                        "formattedAddress": "Torino, Italy",
                        "websiteUri": "https://gammacompound.example/about?utm=1",
                        "internationalPhoneNumber": "+39 011 998877",
                        "primaryTypeDisplayName": {"text": "Manufacturer"},
                        "rating": 4.5,
                        "userRatingCount": 12,
                    },
                ],
                "nextPageToken": "tok_page_2",
            }

        src = {"id": "SRC-LANJING-MAPS-IT", "country": "Italy", "entry_url": "https://maps.google.com/?q=lanjing-maps-IT"}
        rep = LM.recover_source(src, google_places_fn=fake_google)
        self.assertEqual(rep["status"], "ok")
        self.assertEqual(rep["provider"], "google_places_official")
        self.assertEqual(rep["scanned_count"], 6)
        self.assertEqual(rep["filtered_out"], 4)
        domains = [r["resolution"]["domain"] for r in rep["resolutions"]]
        self.assertEqual(domains, ["alpha-masterbatch.example", "gammacompound.example"])
        self.assertEqual(rep["resolutions"][1]["resolution"]["website"], "https://gammacompound.example/")
        self.assertEqual(rep["scan_cursor"], {"query_index": 0, "page": 2, "next_page_token": "tok_page_2"})

    def test_google_places_fallback_to_serper_with_goto_redirect_resolution(self):
        def failing_google(_req):
            raise RuntimeError("lanjing_google_places_daily_cap_reached")

        def fake_serper(req):
            self.assertEqual(req["gl"], "de")
            return {
                "places": [
                    {
                        "title": "Delta Masterbatch GmbH",
                        "address": "Industriestr. 5, 90587 Germany",
                        "website": "https://www.google.com/goto?url=CAES_FAKE_TOKEN_1",
                        "phoneNumber": "+49 911 55511",
                        "category": "Kunststoffhersteller",
                        "rating": 4.8,
                        "ratingCount": 19,
                    },
                    {
                        "title": "Spritzguss Jobshop GmbH",
                        "address": "Ballhausen, Germany",
                        "website": "https://www.google.com/goto?url=CAES_FAKE_TOKEN_2",
                        "category": "Spritzguss",
                    },
                ]
            }

        def fake_resolver(url):
            if "TOKEN_1" in url:
                return "https://www.delta-mb.example/start"
            if "TOKEN_2" in url:
                return "https://spritzguss-jobshop.example/"
            return url

        src = {"id": "SRC-LANJING-MAPS-DE", "country": "Germany", "entry_url": "https://maps.google.com/?q=lanjing-maps-DE"}
        rep = LM.recover_source(
            src,
            identity_limit=5,
            google_places_fn=failing_google,
            serper_places_fn=fake_serper,
            resolve_goto_fn=fake_resolver,
        )
        self.assertEqual(rep["status"], "ok")
        self.assertEqual(rep["provider"], "serper_places_fallback")
        self.assertEqual(rep["fallback_reason"], "google_places_RuntimeError")
        self.assertEqual([r["resolution"]["domain"] for r in rep["resolutions"]], ["delta-mb.example"])
        self.assertEqual(rep["scan_cursor"], {"query_index": 1, "page": 1})

    def test_shared_usage_ledger_respects_lanjing_and_shared_caps_and_preserves_ouyuan_schema(self):
        with tempfile.TemporaryDirectory() as td:
            usage_file = Path(td) / "google_places_monthly_usage.json"
            ym, day = LM._utc_ym_day()
            usage_file.write_text(
                json.dumps({"month": ym, "used": 20, "day": day, "daily_used": 15, "updated_at": "2026-12-11T08:00:00Z"}),
                encoding="utf-8",
            )
            env = {
                "CRM_GOOGLE_PLACES_USAGE_FILE": str(usage_file),
                "CRM_GOOGLE_PLACES_MONTHLY_CAP": "1000",
                "CRM_GOOGLE_PLACES_SHARED_DAILY_CAP": "35",
                "CRM_LANJING_GOOGLE_PLACES_DAILY_CAP": "2",
            }
            with mock.patch.dict(os.environ, env, clear=False):
                ok1, _, st1 = LM._reserve_google_places_slot()
                self.assertTrue(ok1)
                self.assertEqual(st1["used"], 21)
                self.assertEqual(st1["lanjing_daily_used"], 1)

                ok2, _, st2 = LM._reserve_google_places_slot()
                self.assertTrue(ok2)
                self.assertEqual(st2["lanjing_daily_used"], 2)

                ok3, r3, st3 = LM._reserve_google_places_slot()
                self.assertFalse(ok3)
                self.assertEqual(r3, "lanjing_google_places_daily_cap_reached")
                self.assertEqual(st3["used"], 22)

                persisted = json.loads(usage_file.read_text(encoding="utf-8"))
                for key in ("month", "used", "day", "daily_used", "updated_at"):
                    self.assertIn(key, persisted)

    def test_independent_worker_run_once_creates_candidates_dedups_and_isolates_daily_acq(self):
        conn = _make_sqlite_conn()
        try:
            PSET.seed_defaults(conn)
            now = DB.now_str()
            conn.execute(
                "INSERT INTO customers(id, name, domain, country, created_at, updated_at) VALUES(?,?,?,?,?,?)",
                ("CUS-EXIST-1", "Existing Masterbatch GmbH", "existing-mb.example", "Germany", now, now),
            )
            conn.commit()

            def fake_recover(src, *, identity_limit=5, scan_cursor=None):
                self.assertEqual(src["country"], "Germany")
                return {
                    "version": LM.VERSION,
                    "status": "ok",
                    "provider": "google_places_official",
                    "query": "Masterbatch Hersteller Deutschland",
                    "country": "Germany",
                    "scanned_count": 4,
                    "filtered_out": 1,
                    "scan_cursor": {"query_index": 1, "page": 1},
                    "identities": [],
                    "resolutions": [
                        {
                            "status": "verified",
                            "identity": {"company_name": "Existing Masterbatch GmbH", "phone": "+49 111"},
                            "resolution": {
                                "company_name": "Existing Masterbatch GmbH",
                                "website": "https://existing-mb.example/",
                                "domain": "existing-mb.example",
                                "evidence": {"category": "Kunststoffhersteller", "address": "Berlin"},
                            },
                            "site_buyer_role": {"fit": "target_buyer", "reason": "ok", "signals": ["maps_masterbatch_manufacturer"]},
                        },
                        {
                            "status": "verified",
                            "identity": {"company_name": "Fresh FR Masterbatch GmbH", "phone": "+49 911 223344"},
                            "resolution": {
                                "company_name": "Fresh FR Masterbatch GmbH",
                                "website": "https://fresh-mb.example/",
                                "domain": "fresh-mb.example",
                                "evidence": {"category": "Kunststoffhersteller", "address": "Nuremberg, Germany"},
                            },
                            "site_buyer_role": {"fit": "target_buyer", "reason": "ok", "signals": ["maps_masterbatch_manufacturer"]},
                        },
                        {
                            "status": "verified",
                            "identity": {"company_name": "Machine Maker GmbH", "phone": "+49 222"},
                            "resolution": {
                                "company_name": "Machine Maker GmbH",
                                "website": "https://machine-maker.example/",
                                "domain": "machine-maker.example",
                                "evidence": {"category": "Manufacturer", "address": "Munich"},
                            },
                            "site_buyer_role": {"fit": "target_buyer", "reason": "ok", "signals": ["google_maps_industrial_factory"]},
                        },
                    ],
                }

            def fake_research(url, products, max_pages=2):
                if "fresh-mb.example" in url:
                    return {
                        "combined_text": "Fresh FR Masterbatch GmbH manufactures color and flame-retardant masterbatch for PP and PE.",
                        "emails": ["info@fresh-mb.example", "sales@fresh-mb.example"],
                        "phones": ["+49 911 223344"],
                        "linkedin_url": "https://www.linkedin.com/company/fresh-mb",
                    }
                if "machine-maker.example" in url:
                    return {
                        "combined_text": "We build injection molding machine and extrusion line manufacturer equipment.",
                        "emails": [],
                        "phones": [],
                    }
                return {}

            res = LM_WORKER.run_once(
                conn,
                max_new=5,
                verify_websites=True,
                recover_fn=fake_recover,
                research_fn=fake_research,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["country"], "Germany")
            self.assertEqual(res["created"], 1)
            self.assertEqual(res["deduped"], 1)
            self.assertEqual(res["filtered"], 2)
            self.assertEqual(res["items"][0]["domain"], "fresh-mb.example")
            self.assertEqual(res["items"][0]["email"], "info@fresh-mb.example")

            cand = dict(conn.execute("SELECT * FROM prospect_candidates WHERE domain='fresh-mb.example'").fetchone())
            self.assertEqual(cand["discovery_status"], "discovered")
            self.assertEqual(cand["country"], "Germany")
            self.assertEqual(cand["country_validation_status"], "confirmed")
            self.assertIn("Google Maps 独立采集", cand["description"])
            ev = dict(conn.execute("SELECT * FROM prospect_evidence WHERE candidate_id=?", (cand["id"],)).fetchone())
            self.assertEqual(ev["evidence_type"], "google_maps_places")
            self.assertEqual(ev["provenance"], "google_maps_independent")
            drn = dict(conn.execute("SELECT * FROM discovery_runs WHERE id=?", (res["run_id"],)).fetchone())
            self.assertEqual(drn["created_by"], "google_maps_independent")
            self.assertEqual(drn["status"], "completed")

            # Verify zero interference with prospect_discovery_worker & daily_acquisition backoff
            self.assertIsNone(DWORK._next_run_id(conn))
            with mock.patch.dict(os.environ, {"CRM_P3_DISCOVERY_BACKOFF_ENABLED": "1"}, clear=False):
                bo = P3_BUDGET.same_scope_backoff(conn, country="Germany", product_codes=["AO-1010"])
                self.assertFalse(bo["active"])

            st = LM_WORKER.load_persisted_state(conn)
            self.assertEqual(st["market_index"], 1)
            self.assertEqual(st["cursors"]["Germany"], {"query_index": 1, "page": 1})
            self.assertEqual(st["total_runs"], 1)
            self.assertEqual(st["total_created"], 1)

            LM_WORKER.set_paused(conn, True)
            skipped = LM_WORKER.run_once(conn, respect_pause=True, recover_fn=fake_recover, research_fn=fake_research)
            self.assertEqual(skipped.get("skipped"), "paused_by_operator")

            hs = LM_WORKER.health_summary()
            hs_text = json.dumps(hs)
            self.assertEqual(hs["mode"], "independent_background_worker")
            self.assertTrue(hs["isolated_from_exhibition_discovery"])
            self.assertNotIn("/Users/", hs_text)
            self.assertNotIn("AIza", hs_text)
        finally:
            conn.close()

    def test_single_search_keeps_all_qualifying_places_up_to_full_page_20(self):
        def fake_google(_req):
            return {
                "places": [
                    {
                        "id": f"p{i}",
                        "displayName": {"text": f"PolyMaster {i} Masterbatch GmbH"},
                        "formattedAddress": f"Industriestr. {i}, Germany",
                        "websiteUri": f"https://polymaster-{i}.example/",
                        "internationalPhoneNumber": f"+49 911 100{i:02d}",
                        "primaryTypeDisplayName": {"text": "Plastic Resin Manufacturer"},
                        "rating": 4.6,
                        "userRatingCount": 10 + i,
                    }
                    for i in range(1, 13)
                ]
            }

        src = {"id": "SRC-LANJING-MAPS-DE", "country": "Germany", "entry_url": "https://maps.google.com/?q=lanjing-maps-DE"}
        rep = LM.recover_source(src, google_places_fn=fake_google)
        self.assertEqual(rep["status"], "ok")
        self.assertEqual(len(rep["resolutions"]), 12)

        conn = _make_sqlite_conn()
        try:
            PSET.seed_defaults(conn)
            res = LM_WORKER.run_once(
                conn,
                country="Germany",
                verify_websites=False,
                recover_fn=lambda s, *, identity_limit=20, scan_cursor=None: LM.recover_source(
                    s, identity_limit=identity_limit, scan_cursor=scan_cursor, google_places_fn=fake_google
                ),
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["created"], 12)
        finally:
            conn.close()

    def test_daily_cap_waits_cleanly_without_advancing_cursor_or_falling_back_to_broken_serper(self):
        def capped_google(_req):
            raise RuntimeError("google_places_shared_daily_cap_reached")

        src = {"id": "SRC-LANJING-MAPS-FR", "country": "France", "entry_url": "https://maps.google.com/?q=lanjing-maps-FR"}
        rep = LM.recover_source(src, scan_cursor={"query_index": 0, "page": 1}, google_places_fn=capped_google)
        self.assertEqual(rep["status"], "quota_waiting")
        self.assertEqual(rep["scan_cursor"], {"query_index": 0, "page": 1})

        conn = _make_sqlite_conn()
        try:
            PSET.seed_defaults(conn)
            before = LM_WORKER.load_persisted_state(conn)
            out = LM_WORKER.run_once(
                conn,
                recover_fn=lambda s, *, identity_limit=20, scan_cursor=None: LM.recover_source(
                    s, identity_limit=identity_limit, scan_cursor=scan_cursor, google_places_fn=capped_google
                ),
            )
            self.assertTrue(out["ok"])
            self.assertEqual(out["skipped"], "quota_waiting")
            after = LM_WORKER.load_persisted_state(conn)
            self.assertEqual(after["market_index"], before["market_index"])
            self.assertEqual(after["cursors"], before["cursors"])
        finally:
            conn.close()

    def test_pg_compat_save_persisted_state_uses_on_conflict_update(self):
        import psycopg
        import postgres_compat as PG

        executed_sqls: list[str] = []

        class _FakeCursor:
            rowcount = 1

            def fetchone(self):
                return None

            def fetchall(self):
                return []

        class _FakeRawPG:
            closed = False

            class _Info:
                transaction_status = psycopg.pq.TransactionStatus.IDLE

            info = _Info()

            def execute(self, sql, params=None):
                executed_sqls.append(str(sql))
                return _FakeCursor()

            def cursor(self):
                return _FakeCursor()

            def commit(self):
                pass

            def rollback(self):
                pass

        pg_conn = PG.PGCompatConnection(_FakeRawPG(), schema="lanjing_crm")
        LM_WORKER.save_persisted_state(pg_conn, LM_WORKER._default_persisted_state())
        self.assertEqual(len(executed_sqls), 1)
        self.assertIn("ON CONFLICT (setting_key) DO UPDATE", executed_sqls[0])

    def test_worker_persists_website_pages_https_upgrade_and_product_matches(self):
        conn = _make_sqlite_conn()
        try:
            PSET.seed_defaults(conn)
            def fake_recover(_source, **kwargs):
                return {
                    "ok": True,
                    "status": "ok",
                    "provider": "google_places_official",
                    "query": "masterbatch manufacturer Germany",
                    "scanned_count": 1,
                    "filtered_out": 0,
                    "scan_cursor": {"query_index": 1, "page": 1},
                    "resolutions": [
                        {
                            "status": "verified",
                            "resolution": {
                                "website": "http://euro-mb.example/",
                                "domain": "euro-mb.example",
                                "company_name": "Euro Masterbatch GmbH",
                                "evidence": {"category": "Masterbatch Manufacturer", "address": "Munich, Germany"},
                            },
                            "identity": {"company_name": "Euro Masterbatch GmbH", "phone": "+49 89 123456"},
                            "site_buyer_role": {
                                "fit": "target_buyer",
                                "reason": "Masterbatch producer",
                                "signals": ["maps_masterbatch_manufacturer"],
                            },
                        }
                    ],
                }

            def fake_research(url, products, max_pages=3):
                return {
                    "website": "https://euro-mb.example/",
                    "combined_text": "We manufacture color and UV stabilizer masterbatch and polyolefin compounds in Germany.",
                    "emails": ["purchasing@euro-mb.example"],
                    "phones": ["+49 89 123456"],
                    "pages": [
                        {
                            "url": "https://euro-mb.example/",
                            "page_type": "homepage",
                            "text": "Euro Masterbatch GmbH manufactures color masterbatch and polymer additive compounds for PE and PP film extrusion.",
                        },
                        {
                            "url": "https://euro-mb.example/products",
                            "page_type": "products",
                            "text": "Our products include UV stabilizer masterbatch, antioxidant compounds, and polyolefin masterbatch solutions.",
                        },
                    ],
                    "matches": [
                        {
                            "product_code": "AO-1010",
                            "match_type": "strong",
                            "match_score": 82,
                            "reason": "Antioxidant polyolefin masterbatch",
                            "evidence": [
                                {
                                    "source_url": "https://euro-mb.example/products",
                                    "page_type": "products",
                                    "reason": "Antioxidant compounds",
                                    "matched_terms": ["antioxidant", "masterbatch"],
                                }
                            ],
                        }
                    ],
                }

            res = LM_WORKER.run_once(
                conn,
                country="Germany",
                recover_fn=fake_recover,
                research_fn=fake_research,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["created"], 1)
            cand = dict(conn.execute("SELECT * FROM prospect_candidates WHERE domain='euro-mb.example'").fetchone())
            self.assertEqual(cand["website"], "https://euro-mb.example/")
            wp_rows = conn.execute(
                "SELECT source_url, source_title FROM prospect_evidence WHERE candidate_id=? AND evidence_type='website_page'",
                (cand["id"],),
            ).fetchall()
            self.assertEqual(len(wp_rows), 2)
            self.assertTrue(all(str(r["source_url"]).startswith("https://") for r in wp_rows))
            pm_rows = conn.execute(
                "SELECT product_code, match_type, match_score FROM prospect_product_matches WHERE candidate_id=?",
                (cand["id"],),
            ).fetchall()
            self.assertEqual(len(pm_rows), 1)
            self.assertEqual(pm_rows[0]["product_code"], "AO-1010")
        finally:
            conn.close()

    def test_backlog_decoupling_maps_self_throttle_and_channel_promotion_interleaving(self):
        import daily_acquisition_controller as DAC
        import daily_acquisition_service as DAS
        conn = _make_sqlite_conn()
        try:
            PSET.seed_defaults(conn)
            now = DB.now_str()
            conn.execute(
                """INSERT INTO discovery_runs(id, product_scope, country_scope, created_by, status, started_at, completed_at)
                   VALUES('DRN-GM-1','[]','["Germany"]','google_maps_independent','completed',?,?)""",
                (now, now),
            )
            conn.execute(
                """INSERT INTO discovery_runs(id, product_scope, country_scope, created_by, status, started_at, completed_at)
                   VALUES('DRN-EX-1','[]','["Belgium"]','daily_acquisition','completed',?,?)""",
                (now, now),
            )
            # Seed 12 unresearched Maps leads + 2 Exhibition leads + 1 Association lead
            for i in range(12):
                conn.execute(
                    """INSERT INTO prospect_candidates
                       (id, discovery_run_id, company_name, country, discovery_status,
                        contact_research_attempts, review_priority, total_score, created_at, updated_at)
                       VALUES(?, 'DRN-GM-1', ?, 'Germany', 'discovered', 0, 72, 74, ?, ?)""",
                    (f"PRO-GM-{i}", f"Maps Co {i}", now, now),
                )
                conn.execute(
                    """INSERT INTO prospect_evidence(id, candidate_id, evidence_type, source_url, raw_text, observed_at, created_at)
                       VALUES(?, ?, 'google_maps_places', 'https://m.example', 'maps', ?, ?)""",
                    (f"PEV-GM-{i}", f"PRO-GM-{i}", now, now),
                )
            for i in range(2):
                conn.execute(
                    """INSERT INTO prospect_candidates
                       (id, discovery_run_id, company_name, country, discovery_status,
                        contact_research_attempts, review_priority, total_score, created_at, updated_at)
                       VALUES(?, 'DRN-EX-1', ?, 'Belgium', 'discovered', 0, 62, 25, ?, ?)""",
                    (f"PRO-EX-{i}", f"Expo Co {i}", now, now),
                )
                conn.execute(
                    """INSERT INTO prospect_evidence(id, candidate_id, evidence_type, source_url, raw_text, observed_at, created_at)
                       VALUES(?, ?, 'exhibition_directory', 'https://e.example', 'expo', ?, ?)""",
                    (f"PEV-EX-{i}", f"PRO-EX-{i}", now, now),
                )
            conn.commit()

            # 1) daily_acquisition _inventory ignores google_maps_independent & review_triage stock
            fake_snap = {
                "inventory_v3_full_coverage": True,
                "inventory_v3_active_executable_ids": [f"PRO-GM-{i}" for i in range(12)] + ["PRO-EX-0", "PRO-EX-1"],
                "inventory_v3_triage_ids": [],
                "auto": [],
                "counts": {"deep_research": 14},
            }
            inv = DAS._inventory(conn, agent_snapshot=fake_snap)
            self.assertEqual(inv["discovery_google_maps_backlog"], 12)
            self.assertEqual(inv["discovery_executable_backlog"], 2)

            # 2) Maps worker self-throttles at pause_threshold (respect_pause=True) without consuming quota
            called = {"recover": 0}
            def fake_recover(*a, **kw):
                called["recover"] += 1
                return {"status": "ok", "resolutions": []}
            with mock.patch.dict(os.environ, {"CRM_MAPS_MAX_UNRESEARCHED_BACKLOG": "10", "CRM_MAPS_RESUME_UNRESEARCHED_BACKLOG": "5"}):
                skipped = LM_WORKER.run_once(conn, respect_pause=True, recover_fn=fake_recover)
            self.assertEqual(skipped.get("skipped"), "maps_backlog_waiting")
            self.assertEqual(skipped.get("maps_unresearched_backlog"), 12)
            self.assertEqual(called["recover"], 0)

            # 3) Promotion interleaving puts Exhibition ahead/interleaved with higher-score Maps inside same country tier
            rows = [
                {"id": "PRO-GM-0", "country": "Germany", "target_country": "Germany", "review_priority": 72, "total_score": 74, "updated_at": now},
                {"id": "PRO-GM-1", "country": "Germany", "target_country": "Germany", "review_priority": 72, "total_score": 74, "updated_at": now},
                {"id": "PRO-EX-0", "country": "Belgium", "target_country": "Belgium", "review_priority": 62, "total_score": 25, "updated_at": now},
                {"id": "PRO-EX-1", "country": "Belgium", "target_country": "Belgium", "review_priority": 61, "total_score": 10, "updated_at": now},
            ]
            ordered = DAC._interleave_by_channel_within_country_tier(
                conn, rows, {"germany": 0, "belgium": 0}, lambda s: s
            )
            self.assertEqual([r["id"] for r in ordered], ["PRO-EX-0", "PRO-GM-0", "PRO-EX-1", "PRO-GM-1"])
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
