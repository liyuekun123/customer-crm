"""End-to-end tests for Lanjing controlled Google Maps narrow-query supplement provider."""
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
import prospect_discovery_settings as PSET
import prospect_source_pilot as PSPILOT
import prospect_source_prefilter as PSPREF
import acquisition_supply_controller as ASC


def _make_sqlite_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    DB.init_db(conn)
    return conn


class TestProspectLanjingMapsProvider(unittest.TestCase):
    def test_scope_is_strictly_15_priority_markets_without_excluded_geos(self):
        self.assertEqual(len(LM.COUNTRY_PLACES_CONFIG), 15)
        for blocked in ("Russia", "Iran", "India", "Pakistan", "Bangladesh", "China"):
            self.assertNotIn(blocked, LM.COUNTRY_PLACES_CONFIG)
        for required in ("South Korea", "Malaysia", "Singapore", "Vietnam", "Germany", "Italy", "France", "Spain"):
            self.assertIn(required, LM.COUNTRY_PLACES_CONFIG)
            cfg = LM.COUNTRY_PLACES_CONFIG[required]
            self.assertGreaterEqual(len(cfg["queries"]), 3)
            # Ensure no broad "plastic factory" / "chemical supplier" queries sneak in
            for q in cfg["queries"]:
                q_low = q.lower()
                self.assertNotIn("plastic factory", q_low)
                self.assertNotEqual(q_low.strip(), f"plastic manufacturer {required.lower()}")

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
        rep = LM.recover_source(src, identity_limit=5, google_places_fn=fake_google)
        self.assertEqual(rep["status"], "ok")
        self.assertEqual(rep["provider"], "google_places_official")
        self.assertEqual(rep["scanned_count"], 6)
        self.assertEqual(rep["filtered_out"], 4)
        domains = [r["resolution"]["domain"] for r in rep["resolutions"]]
        self.assertEqual(domains, ["alpha-masterbatch.example", "gammacompound.example"])
        # Normalized to origin root URL
        self.assertEqual(rep["resolutions"][1]["resolution"]["website"], "https://gammacompound.example/")
        # Cursor advances to page 2 with next_page_token
        self.assertEqual(rep["scan_cursor"]["query_index"], 0)
        self.assertEqual(rep["scan_cursor"]["page"], 2)
        self.assertEqual(rep["scan_cursor"]["next_page_token"], "tok_page_2")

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
        domains = [r["resolution"]["domain"] for r in rep["resolutions"]]
        self.assertEqual(domains, ["delta-mb.example"])
        # Only 2 places (<8), so cursor rotates to query_index=1
        self.assertEqual(rep["scan_cursor"], {"query_index": 1, "page": 1})

    def test_shared_usage_ledger_respects_lanjing_and_shared_caps_and_preserves_ouyuan_schema(self):
        with tempfile.TemporaryDirectory() as td:
            usage_file = Path(td) / "google_places_monthly_usage.json"
            ym, day = LM._utc_ym_day()
            # Pre-seed as if Ouyuan already consumed 15 today / 20 this month
            usage_file.write_text(
                json.dumps({"month": ym, "used": 20, "day": day, "daily_used": 15, "updated_at": "2026-12-11T08:00:00Z"}),
                encoding="utf-8",
            )
            env = {
                "CRM_GOOGLE_PLACES_USAGE_FILE": str(usage_file),
                "CRM_GOOGLE_PLACES_MONTHLY_CAP": "1000",
                "CRM_GOOGLE_PLACES_SHARED_DAILY_CAP": "27",
                "CRM_LANJING_GOOGLE_PLACES_DAILY_CAP": "2",
            }
            with mock.patch.dict(os.environ, env, clear=False):
                ok1, r1, st1 = LM._reserve_google_places_slot()
                self.assertTrue(ok1, r1)
                self.assertEqual(st1["used"], 21)
                self.assertEqual(st1["daily_used"], 16)
                self.assertEqual(st1["lanjing_daily_used"], 1)

                ok2, r2, st2 = LM._reserve_google_places_slot()
                self.assertTrue(ok2, r2)
                self.assertEqual(st2["lanjing_daily_used"], 2)

                # 3rd call hits Lanjing daily cap (2) without starving Ouyuan's shared daily cap (27)
                ok3, r3, st3 = LM._reserve_google_places_slot()
                self.assertFalse(ok3)
                self.assertEqual(r3, "lanjing_google_places_daily_cap_reached")
                self.assertEqual(st3["used"], 22)

                # Verify Ouyuan's expected JSON keys remain intact
                persisted = json.loads(usage_file.read_text(encoding="utf-8"))
                for key in ("month", "used", "day", "daily_used", "updated_at"):
                    self.assertIn(key, persisted)
                self.assertEqual(persisted["used"], 22)
                self.assertEqual(persisted["daily_used"], 17)

    def test_end_to_end_seed_readiness_pilot_dispatch_prefilter_and_supply_health(self):
        conn = _make_sqlite_conn()
        try:
            PSET.seed_defaults(conn)
            # Idempotent second run inserts 0 duplicates
            second = PSET.seed_lanjing_maps_sources(conn)
            self.assertEqual(second, 0)

            rows = conn.execute(
                "SELECT * FROM discovery_source_registry WHERE id LIKE 'SRC-LANJING-MAPS-%' ORDER BY id"
            ).fetchall()
            self.assertEqual(len(rows), 15)
            for r in rows:
                src = dict(r)
                rd = PSPILOT.source_readiness(src)
                self.assertTrue(rd["ready"], f"{src['id']} not ready: {rd}")
                self.assertEqual(rd["reason"], "specialized_provider")

            # Verify supply recovery controller sees them as eligible_now
            sh = ASC.source_health(conn, {"timezone": "Asia/Shanghai", "policy": {}})
            maps_health = [s for s in sh["sources"] if s["source_id"].startswith("SRC-LANJING-MAPS-")]
            self.assertEqual(len(maps_health), 15)
            self.assertTrue(all(s["eligible_now"] for s in maps_health))

            # Exercise real collect_enabled_source_results dispatch for Italy
            fake_report = {
                "version": LM.VERSION,
                "status": "ok",
                "provider": "google_places_official",
                "identities": [
                    {
                        "company_name": "Kroma Masterbatch Srl",
                        "source_url": "https://maps.google.com/?q=lanjing-maps-IT",
                        "source_context_text": "Google Maps verified masterbatch & polymer compounding plant in Italy. Focus: Masterbatch, polyolefin compounding.",
                        "category": "masterbatch_compounder",
                        "phone": "+39 02 777888",
                    }
                ],
                "resolutions": [
                    {
                        "status": "verified",
                        "identity": {
                            "company_name": "Kroma Masterbatch Srl",
                            "source_url": "https://maps.google.com/?q=lanjing-maps-IT",
                            "source_context_text": "Google Maps verified masterbatch & polymer compounding plant in Italy. Focus: Masterbatch, polyolefin compounding.",
                            "category": "masterbatch_compounder",
                            "phone": "+39 02 777888",
                        },
                        "resolution": {
                            "company_name": "Kroma Masterbatch Srl",
                            "website": "https://kroma-test.example/",
                            "domain": "kroma-test.example",
                            "confidence": 0.86,
                            "evidence": {"source": "google_maps_places", "country": "Italy"},
                        },
                        "site_buyer_role": {
                            "fit": "target_buyer",
                            "reason": "Google Maps 窄词核验本土中小母粒/改性厂（Italy）",
                            "signals": ["maps_masterbatch_manufacturer"],
                        },
                    }
                ],
                "scanned_count": 5,
                "filtered_out": 4,
                "scan_cursor": {"query_index": 1, "page": 1},
            }

            stats = PSPILOT.AutonomousStats()
            with mock.patch.object(LM, "recover_source", return_value=fake_report) as m_rec:
                collected = PSPILOT.collect_enabled_source_results(
                    conn,
                    source_type="public_directory",
                    country="Italy",
                    product_codes=["AO-1010", "UV-326"],
                    stats=stats,
                )
            m_rec.assert_called_once()
            self.assertEqual(len(collected), 1)
            row = collected[0]
            self.assertEqual(row["source_id"], "SRC-LANJING-MAPS-IT")
            self.assertEqual(row["source_type"], "public_directory")
            self.assertEqual(row["url"], "https://kroma-test.example/")
            self.assertEqual(stats["SRC-LANJING-MAPS-IT"]["mode"], "lanjing_google_maps_places")
            self.assertEqual(stats["SRC-LANJING-MAPS-IT"]["scan_cursor"], {"query_index": 1, "page": 1})
            self.assertEqual(stats["SRC-LANJING-MAPS-IT"]["source_pool_selected"], 1)

            # Verify row passes real prospect_source_prefilter cleanly
            pre = PSPREF.evaluate(row, target_country="Italy", product_codes=["AO-1010"])
            self.assertEqual(pre["decision"], "pass")

            # Verify public_stats has no secrets or absolute paths
            pub = LM.public_stats()
            pub_text = json.dumps(pub)
            self.assertEqual(pub["supported_markets"], 15)
            self.assertNotIn("/Users/", pub_text)
            self.assertNotIn("AIza", pub_text)
        finally:
            conn.close()

    def test_all_15_markets_real_recover_output_passes_prefilter(self):
        for country, cfg in LM.COUNTRY_PLACES_CONFIG.items():
            sid = f"SRC-LANJING-MAPS-{cfg['cc']}"
            src = {
                "id": sid,
                "source_name": f"Google Maps Supplement — {country}",
                "source_type": "public_directory",
                "provider_type": "public_directory",
                "country": country,
                "entry_url": f"https://maps.google.com/?q=lanjing-maps-{cfg['cc']}",
            }

            def fake_google(_req, _c=country, _cc=cfg["cc"].lower()):
                return {
                    "places": [
                        {
                            "id": f"id-{_cc}",
                            "displayName": {"text": f"EuroPoly Masterbatch {_cc.upper()}"},
                            "formattedAddress": f"Industrial Park 1, {_c}",
                            "websiteUri": f"https://europoly-{_cc}.example/",
                            "internationalPhoneNumber": "+1 555 0100",
                            "primaryTypeDisplayName": {"text": "Plastic Resin Manufacturer"},
                            "rating": 4.6,
                            "userRatingCount": 14,
                        }
                    ]
                }

            rep = LM.recover_source(src, identity_limit=5, google_places_fn=fake_google)
            self.assertEqual(rep["status"], "ok", f"{country} failed: {rep}")
            self.assertEqual(len(rep["resolutions"]), 1, country)
            row = PSPILOT._row_from_resolution(
                src, rep["resolutions"][0], country=country, product_codes=["AO-1010", "UV-326"]
            )
            pre = PSPREF.evaluate(row, target_country=country, product_codes=["AO-1010", "UV-326"])
            self.assertEqual(pre["decision"], "pass", f"{country} rejected by prefilter: {pre}")

    def test_pg_compat_seed_uses_on_conflict_do_nothing(self):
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
        seeded = PSET.seed_lanjing_maps_sources(pg_conn, now="2026-12-11 16:00:00")
        self.assertEqual(seeded, 15)
        self.assertEqual(len(executed_sqls), 15)
        self.assertTrue(all("ON CONFLICT (id) DO NOTHING" in s for s in executed_sqls))


if __name__ == "__main__":
    unittest.main()
