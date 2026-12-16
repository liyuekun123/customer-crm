"""Tests for CuI / KBr Heat Stabilizer discovery rules, anti-noise guards, Maps & Hunter presets."""
from __future__ import annotations

import json
import sqlite3
import unittest

import db
import hunter_discover_ai_service as HUNTER
import prospect_discovery_seed as SEED
import prospect_discovery_service as PDS
import prospect_lanjing_maps_provider as MAPS


class HeatStabilizersCuiKbrDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        db.init_db(self.conn)
        self.conn.execute(
            "INSERT OR REPLACE INTO products(code,name,cas,category,applications) VALUES(?,?,?,?,?)",
            ("CuI", "Copper(I) Iodide", "7681-65-4", "热稳定剂", "PA6/PA66 heat stabilizer"),
        )
        self.conn.execute(
            "INSERT OR REPLACE INTO products(code,name,cas,category,applications) VALUES(?,?,?,?,?)",
            ("KBr", "Potassium Bromide", "7758-02-3", "热稳定剂", "PA6/PA66 co-stabilizer"),
        )
        SEED.sync_catalog_products(self.conn, "2026-12-16 12:00:00")
        self.conn.commit()
        self.cui = dict(
            self.conn.execute(
                "SELECT * FROM discovery_products WHERE product_code='CuI'"
            ).fetchone()
        )
        self.kbr = dict(
            self.conn.execute(
                "SELECT * FROM discovery_products WHERE product_code='KBr'"
            ).fetchone()
        )

    def tearDown(self):
        self.conn.close()

    def test_seed_profiles_have_heat_stabilizer_category_and_no_bare_codes(self):
        self.assertEqual(self.cui["category"], "Heat Stabilizer")
        self.assertEqual(self.kbr["category"], "Heat Stabilizer")
        cui_exact = [x.upper() for x in json.loads(self.cui["exact_keywords_json"])]
        kbr_exact = [x.upper() for x in json.loads(self.kbr["exact_keywords_json"])]
        self.assertNotIn("CUI", cui_exact)
        self.assertNotIn("KBR", kbr_exact)
        self.assertIn("7681-65-4", cui_exact)
        self.assertIn("7758-02-3", kbr_exact)

        # Generic heat stabilizer code fallback (non-CuI/KBr)
        gen_ki = SEED._catalog_profile({"code": "KI", "category": "热稳定剂"})
        self.assertEqual(gen_ki["category"], "Heat Stabilizer")
        self.assertIn("KI heat stabilizer", gen_ki["exact"])

    def test_positive_polyamide_compounder_matches_cui_and_kbr(self):
        exact_text = (
            "We manufacture glass fiber reinforced PA66 compounds for automotive "
            "radiator end tanks using copper(I) iodide (CAS 7681-65-4) and potassium "
            "bromide heat stabilizer (CAS 7758-02-3) systems."
        )
        m_cui = PDS.match_product(self.cui, exact_text)
        m_kbr = PDS.match_product(self.kbr, exact_text)
        self.assertIsNotNone(m_cui)
        self.assertEqual(m_cui.match_type, "strong")
        self.assertIsNotNone(m_kbr)
        self.assertEqual(m_kbr.match_type, "strong")

        app_text = "European engineering plastics compounder specializing in PA6 and PA66 nylon compounding."
        a_cui = PDS.match_product(self.cui, app_text)
        a_kbr = PDS.match_product(self.kbr, app_text)
        self.assertIsNotNone(a_cui)
        self.assertEqual(a_cui.match_type, "medium")
        self.assertIsNotNone(a_kbr)
        self.assertEqual(a_kbr.match_type, "medium")

    def test_false_positive_noise_is_blocked_for_kbr_and_cui(self):
        kbr_noise_cases = [
            "We supply FTIR KBr pellet presses and optical windows for infrared spectroscopy.",
            "Kellogg Brown & Root (KBR) delivers global EPC engineering projects.",
            "Veterinary potassium bromide tablets for canine epilepsy and seizure management.",
            "Darkroom photographic chemicals and potassium bromide developer solutions.",
        ]
        for text in kbr_noise_cases:
            m = PDS.match_product(self.kbr, text)
            self.assertIsNotNone(m, text)
            self.assertEqual(m.match_type, "negative", f"Expected negative for: {text}")

        cui_noise_cases = [
            "University research group studying CuI hole transport layers in perovskite solar cells.",
            "Sigma-Aldrich laboratory reagent bottles for analytical reagent chemistry.",
        ]
        for text in cui_noise_cases:
            m = PDS.match_product(self.cui, text)
            self.assertIsNotNone(m, text)
            self.assertEqual(m.match_type, "negative", f"Expected negative for: {text}")

    def test_ambiguous_short_code_guard_requires_polymer_context(self):
        synthetic_kbr = dict(self.kbr, exact_keywords_json='["KBr"]', negative_keywords_json="[]")
        self.assertIsNone(PDS.match_product(synthetic_kbr, "KBR reported Q3 financial results in Houston."))
        hit = PDS.match_product(synthetic_kbr, "PA66 polyamide compound with KBr heat stabilizer.")
        self.assertIsNotNone(hit)
        self.assertEqual(hit.match_type, "strong")

        synthetic_cui = dict(self.cui, exact_keywords_json='["CuI"]', negative_keywords_json="[]")
        self.assertIsNone(PDS.match_product(synthetic_cui, "Cui bono is a Latin legal expression."))
        hit2 = PDS.match_product(synthetic_cui, "PA6 nylon compounding with CuI thermal stabilizer.")
        self.assertIsNotNone(hit2)
        self.assertEqual(hit2.match_type, "strong")

    def test_build_queries_includes_heat_stabilizer_strategy_and_korea_local(self):
        qs_de = PDS.generate_search_queries(self.conn, ["CuI", "KBr"], "Germany", limit=6)
        self.assertTrue(any("polyamide" in q["query"].lower() for q in qs_de))
        qs_kr = PDS.generate_search_queries(self.conn, ["CuI", "KBr"], "South Korea", limit=6)
        self.assertTrue(any("폴리아미드" in q["query"] or "열안정제" in q["query"] for q in qs_kr))

    def test_maps_10_focus_markets_have_polyamide_queries_and_score_compounder(self):
        expected_markets = (
            "Germany", "Italy", "France", "Poland", "Czech Republic",
            "Spain", "United Kingdom", "South Korea", "Malaysia", "Vietnam",
        )
        for market in expected_markets:
            queries = MAPS.COUNTRY_PLACES_CONFIG[market]["queries"]
            self.assertTrue(
                any(
                    tok in q.lower()
                    for q in queries
                    for tok in ("polyamid", "poliammid", "poliamid")
                ),
                f"{market} missing polyamide query: {queries}",
            )
        ok, score, signals, fit, reason = MAPS._score_place(
            {
                "title": "Bavaria Polyamid Compounding GmbH",
                "category": "Plastic products manufacturer",
                "address": "Munich, Germany",
            },
            "bavariapolyamid.de",
        )
        self.assertTrue(ok, reason)
        self.assertIn("maps_polymer_compounder", signals)
        self.assertEqual(fit, "target_buyer")
        self.assertGreaterEqual(score, 45)

    def test_hunter_pa_nylon_preset_and_zh_translation(self):
        q, countries, codes = HUNTER.build_discover_query(
            industry="pa_nylon_compounding",
            country="Germany",
        )
        self.assertIn("Polyamide", q)
        self.assertIn("Germany", q)
        self.assertEqual(countries, ["Germany"])
        self.assertIn("CuI", codes)
        self.assertIn("KBr", codes)
        self.assertIn("AO-1098", codes)

        preset_ids = {p["id"] for p in HUNTER.DISCOVER_PRESETS}
        self.assertIn("eu_pa_nylon", preset_ids)
        self.assertIn("asia_pa_nylon", preset_ids)

        zh = HUNTER._translate_zh_hint("尼龙热稳定剂 碘化亚铜 溴化钾")
        self.assertIn("polyamide", zh.lower())
        self.assertIn("copper(I) iodide", zh)
        self.assertIn("potassium bromide", zh)


if __name__ == "__main__":
    unittest.main()
