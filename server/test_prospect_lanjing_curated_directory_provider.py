"""Unit & integration tests for Lanjing curated Exhibition / Association / Public Directory adapters."""
from __future__ import annotations

import json
import sqlite3
import unittest
from pathlib import Path

import prospect_lanjing_curated_directory_provider as PLCURATED
import prospect_source_pilot as PSP

SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"


def _make_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    return conn


class TestLanjingCuratedDirectories(unittest.TestCase):
    def test_pt_apip_extracts_direct_urls_and_filters_nonbuyers(self):
        html = """
        <a href="http://www.a-moreira.pt\t">A. Moreira - Espumas, Lda.</a>
        <a href="https://www.adreta-plasticos.pt">Adreta Plásticos, S.A.</a>
        <a href="https://www.basf.com">BASF Portugal</a>
        <a href="https://www.aimplas.net/">AIMPLAS - Plastics Technology Centre</a>
        <a href="https://www.ruplastic.ru">Russian Plastics Co</a>
        """
        rep = PLCURATED.recover_source(
            {"id": "SRC-PT-ASSOC-APIP", **PLCURATED.CURATED_SOURCE_SPECS["SRC-PT-ASSOC-APIP"]},
            identity_limit=10,
            fetcher=lambda _u: html,
        )
        self.assertEqual(rep["status"], "recovery_compatible")
        domains = [r["resolution"]["domain"] for r in rep["resolutions"]]
        self.assertEqual(domains, ["a-moreira.pt", "adreta-plasticos.pt"])

    def test_sg_spia_extracts_explicit_website_and_skips_machinery(self):
        pages = {
            "https://spia.org.sg/member-directory/": """
                <a href="https://spia.org.sg/members/chuan-durn/">Chuan Durn</a>
                <a href="https://spia.org.sg/members/arburg-pte-ltd/">Arburg</a>
            """,
            "https://spia.org.sg/members/chuan-durn/": """
                <h1>Chuan Durn Plastic Industries Pte Ltd</h1>
                <span>Website</span></div><div class="directorist-single-info__value">
                <a href="http://www.chuandurn.com.sg">http://www.chuandurn.com.sg</a></div>
            """,
            "https://spia.org.sg/members/arburg-pte-ltd/": """
                <h1>Arburg Pte Ltd</h1>
                <span>Website</span></div><div class="directorist-single-info__value">
                <a href="https://www.arburg.com">https://www.arburg.com</a></div>
            """,
        }
        rep = PLCURATED.recover_source(
            {"id": "SRC-SG-ASSOC-SPIA", **PLCURATED.CURATED_SOURCE_SPECS["SRC-SG-ASSOC-SPIA"]},
            identity_limit=10,
            fetcher=lambda u: pages[u],
        )
        self.assertEqual(rep["status"], "recovery_compatible")
        self.assertEqual([r["resolution"]["domain"] for r in rep["resolutions"]], ["chuandurn.com.sg"])
        self.assertEqual(rep["scan_cursor"]["page"], 2)

    def test_fr_fip_exhibitors_extracts_direct_website_and_country(self):
        pages = {
            "https://www.f-i-p.com/en/exhibitor-list": """
                <a href="/en/liste-des-exposants/addiplast-sasiw5pppnl">ADDIPLAST SAS</a>
                <a href="/en/liste-des-exposants/696df78b07a1cfb30a043494">ANON BRAND</a>
                <a href="/en/liste-des-exposants/actemium-automation-xyz">ACTEMIUM AUTOMATION</a>
            """,
            "https://www.f-i-p.com/en/liste-des-exposants/addiplast-sasiw5pppnl": """
                <h1>ADDIPLAST SAS</h1><div>Country France</div>
                <a href="https://www.addiplast-group.com/">Visit the website</a>
            """,
            "https://www.f-i-p.com/en/liste-des-exposants/actemium-automation-xyz": """
                <h1>ACTEMIUM MOIRANS AUTOMATION</h1><div>Country France</div>
                <a href="https://actemium-moirans.com/">Visit the website</a>
            """,
        }
        rep = PLCURATED.recover_source(
            {"id": "SRC-FR-EXPO-FIP", **PLCURATED.CURATED_SOURCE_SPECS["SRC-FR-EXPO-FIP"]},
            identity_limit=10,
            fetcher=lambda u: pages[u],
        )
        self.assertEqual(rep["status"], "recovery_compatible")
        self.assertEqual([r["resolution"]["domain"] for r in rep["resolutions"]], ["addiplast-group.com"])
        self.assertEqual(rep["resolutions"][0]["identity"]["country"], "France")

    def test_vn_wirecable_parses_jsonld_and_filters_cn_ru_ir(self):
        html = """
        <script type="application/ld+json">
        {"@type":"ItemList","itemListElement":[
          {"@type":"ListItem","item":{"@type":"Organization","@id":"https://www.wirecableshow.com/x#exhibitor-1","name":"Vinacap Kim Long JSC","address":{"@type":"PostalAddress","addressCountry":"Vietnam"}}},
          {"@type":"ListItem","item":{"@type":"Organization","@id":"https://www.wirecableshow.com/x#exhibitor-2","name":"Shanghai Cable Co","address":{"@type":"PostalAddress","addressCountry":"China"}}},
          {"@type":"ListItem","item":{"@type":"Organization","@id":"https://www.wirecableshow.com/x#exhibitor-3","name":"Moscow Wire LLC","address":{"@type":"PostalAddress","addressCountry":"Russia"}}}
        ]}
        </script>
        <div id="exhibitor-1"><a href="https://vinacap.vn">Brochure</a></div>
        """
        rep = PLCURATED.recover_source(
            {"id": "SRC-VN-EXPO-WIRECABLE", **PLCURATED.CURATED_SOURCE_SPECS["SRC-VN-EXPO-WIRECABLE"]},
            identity_limit=10,
            fetcher=lambda _u: html,
        )
        self.assertEqual(rep["status"], "recovery_compatible")
        self.assertEqual([r["resolution"]["domain"] for r in rep["resolutions"]], ["vinacap.vn"])

    def test_de_kunststoffweb_filters_3d_print_and_keeps_plastics_processor(self):
        pages = {
            "https://www.kunststoffweb.de/firmen/firmen.asp?fid=103836&statusmode=2&page=4": """
                <a href="/firmen/leibe_kunststoff_f106435">1A Leibe</a>
                <a href="/firmen/3d_druck_f106965">3D Druck</a>
            """,
            "https://www.kunststoffweb.de/firmen/firmen.asp?fid=103836&statusmode=2&page=5": "",
            "https://www.kunststoffweb.de/firmen/leibe_kunststoff_f106435": """
                <title>1A Leibe GmbH &amp; Co. KG Kunststofftechnik (DE-Lennestadt) | KunststoffWeb</title>
                <a href="http://www.leibe.eu">Website</a>
                <p>Kunststoffverarbeitung und Spritzguss</p>
            """,
            "https://www.kunststoffweb.de/firmen/3d_druck_f106965": """
                <title>3D Druck GmbH (DE-Munich) | KunststoffWeb</title>
                <a href="http://www.3ddruck.de">Website</a>
                <p>Kunststoff 3D Druck</p>
            """,
        }
        rep = PLCURATED.recover_source(
            {"id": "SRC-DE-DIR-KUNSTSTOFFWEB", **PLCURATED.CURATED_SOURCE_SPECS["SRC-DE-DIR-KUNSTSTOFFWEB"]},
            identity_limit=10,
            fetcher=lambda u: pages[u],
        )
        self.assertEqual(rep["status"], "recovery_compatible")
        self.assertEqual([r["resolution"]["domain"] for r in rep["resolutions"]], ["leibe.eu"])

    def test_ensure_lanjing_curated_sources_and_pilot_readiness(self):
        conn = _make_conn()
        try:
            res = PLCURATED.ensure_lanjing_curated_sources(conn)
            conn.commit()
            self.assertTrue(res["ok"])
            self.assertEqual(len(res["seeded"]), 5)
            # Re-run is idempotent
            res2 = PLCURATED.ensure_lanjing_curated_sources(conn)
            self.assertEqual(len(res2["seeded"]), 0)
            # Every curated source reports ready=True in prospect_source_pilot
            for sid in PLCURATED.CURATED_SOURCE_SPECS:
                row = dict(conn.execute("SELECT * FROM discovery_source_registry WHERE id=?", (sid,)).fetchone())
                rd = PSP.source_readiness(row)
                self.assertTrue(rd["ready"], f"{sid} should be ready: {rd}")
                self.assertEqual(rd["reason"], "specialized_provider")
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
