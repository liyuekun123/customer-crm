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

    def test_kshow_filters_country_nonbuyers_and_advances_cursor(self):
        pages = {
            "https://finder.messe-duesseldorf.de/vis-api/vis/v1/en/directory/a": json.dumps([
                {"exh": "k2025.1", "exhSeoId": "seo1", "name": "AF-COLOR GmbH", "country": "Germany", "city": "Niederzissen"},
                {"exh": "k2025.2", "exhSeoId": "seo2", "name": "BASF SE", "country": "Germany", "city": "Ludwigshafen"},
                {"exh": "k2025.3", "exhSeoId": "seo3", "name": "Italian Compounder Srl", "country": "Italy", "city": "Milan"},
            ]),
            "https://finder.messe-duesseldorf.de/vis-api/vis/v1/en/exhibitors/k2025.1/slices/profile": json.dumps({
                "name": "AF-COLOR GmbH",
                "profileAddress": {"city": "Niederzissen", "country": "Germany"},
                "links": [{"link": "https://www.af-color.com"}],
                "profileText": "Masterbatch and plastic additives compounding",
            }),
        }
        rep = PLCURATED.recover_source(
            {"id": "SRC-DE-EXPO-KSHOW", **PLCURATED.CURATED_SOURCE_SPECS["SRC-DE-EXPO-KSHOW"]},
            identity_limit=1,
            fetcher=lambda u: pages.get(u, "[]"),
        )
        self.assertEqual(rep["status"], "recovery_compatible")
        self.assertEqual([r["resolution"]["domain"] for r in rep["resolutions"]], ["af-color.com"])
        self.assertEqual(rep["scan_cursor"], {"letter_idx": 1, "item_offset": 0})

    def test_fakuma_filters_country_mega_and_mold_makers(self):
        html = """
        <div class="nfcompany-contact">
          <div>3A Composites GmbH<br>Alusingenplatz 1<br>78224 Singen<br>Germany</div>
          <div><a href="https://3acindustry.com/">3acindustry.com/</a></div>
        </div></div>
        <div class="nfcompany-contact">
          <div>BASF SE<br>67056 Ludwigshafen<br>Germany</div>
          <div><a href="https://basf.com/">basf.com/</a></div>
        </div></div>
        <div class="nfcompany-contact">
          <div>BAZIGOS S.A Manufacturing of Injection Molds<br>Athens<br>Greece</div>
          <div><a href="https://bazigos.gr/">bazigos.gr/</a></div>
        </div></div>
        """
        rep = PLCURATED.recover_source(
            {"id": "SRC-DE-EXPO-FAKUMA", **PLCURATED.CURATED_SOURCE_SPECS["SRC-DE-EXPO-FAKUMA"]},
            identity_limit=10,
            fetcher=lambda u: html if "?pg=" not in u else "",
        )
        self.assertEqual(rep["status"], "recovery_compatible")
        self.assertEqual([r["resolution"]["domain"] for r in rep["resolutions"]], ["3acindustry.com"])

    def test_plast_milan_equiplast_and_koplas_adapters(self):
        plast_payload = json.dumps({
            "success": True,
            "data": {
                "list": {
                    "total": 2,
                    "items": [
                        {"id": 1, "nome": "3DZ", "sito_web": "www.3dz.it", "indirizzo_nazione_id": 1},
                        {"id": 2, "nome": "GOTER COMPOUNDS SPA", "sito_web": "www.gotertc.it", "indirizzo_nazione_id": 1, "indirizzo_comune": "Milan"},
                    ],
                }
            },
        })
        rep_it = PLCURATED.recover_source(
            {"id": "SRC-IT-EXPO-PLAST", **PLCURATED.CURATED_SOURCE_SPECS["SRC-IT-EXPO-PLAST"]},
            identity_limit=5,
            fetcher=lambda _u: plast_payload,
        )
        self.assertEqual([r["resolution"]["domain"] for r in rep_it["resolutions"]], ["gotertc.it"])

        eq_pages = {
            "https://ecatalogue-api.firabarcelona.com/v1/catalogues/168/countriesInUse": json.dumps({
                "_embedded": {"countries": [{"id": 209, "name": "SPAIN"}, {"id": 84, "name": "GERMANY"}]}
            }),
            "https://ecatalogue-api.firabarcelona.com/v1/catalogues/168/exhibitors": json.dumps({
                "_embedded": {
                    "exhibitors": [
                        {"id": 1, "name": "RECOFEM MACHINERY S.L.U", "countryId": 209, "webSite": "https://recofem.com"},
                        {"id": 2, "name": "RADICI PLASTICS IBERICA S.L.", "countryId": 209, "webSite": "https://www.radicigroup.com"},
                        {"id": 3, "name": "KRAIBURG TPE GMBH", "countryId": 84, "webSite": "https://www.kraiburg-tpe.com"},
                    ]
                }
            }),
        }
        rep_es = PLCURATED.recover_source(
            {"id": "SRC-ES-EXPO-EQUIPLAST", **PLCURATED.CURATED_SOURCE_SPECS["SRC-ES-EXPO-EQUIPLAST"]},
            identity_limit=5,
            fetcher=lambda u: eq_pages[u],
        )
        self.assertEqual([r["resolution"]["domain"] for r in rep_es["resolutions"]], ["radicigroup.com"])

        koplas_payload = json.dumps({
            "paging": {"totalPage": 2},
            "list": [
                {"sn": "k1", "introduceInfo": {"companyNameEng": "Hube Polymer Co., Ltd.", "descEng": "Masterbatch"}, "onlineInfo": {"homepage": "www.hube.co.kr"}},
                {"sn": "k2", "introduceInfo": {"companyNameEng": "LG Chem", "descEng": "Petrochemical"}, "onlineInfo": {"homepage": "www.lgchem.com"}},
            ],
        })
        rep_kr = PLCURATED.recover_source(
            {"id": "SRC-KR-EXPO-KOPLAS", **PLCURATED.CURATED_SOURCE_SPECS["SRC-KR-EXPO-KOPLAS"]},
            identity_limit=5,
            fetcher=lambda _u: koplas_payload,
        )
        self.assertEqual([r["resolution"]["domain"] for r in rep_kr["resolutions"]], ["hube.co.kr"])

    def test_scale_rank_orders_exhibitions_by_clout(self):
        ordered = sorted(
            [
                "SRC-DE-DIR-KUNSTSTOFFWEB",
                "SRC-DE-EXPO-FAKUMA",
                "SRC-DE-EXPO-KSHOW",
                "SRC-IT-EXPO-PLAST",
                "SRC-FR-EXPO-FIP",
                "SRC-ES-EXPO-EQUIPLAST",
                "SRC-KR-EXPO-KOPLAS",
                "SRC-VN-EXPO-WIRECABLE",
            ],
            key=PLCURATED.source_scale_rank,
        )
        self.assertEqual(
            ordered,
            [
                "SRC-DE-EXPO-KSHOW",
                "SRC-DE-EXPO-FAKUMA",
                "SRC-IT-EXPO-PLAST",
                "SRC-FR-EXPO-FIP",
                "SRC-ES-EXPO-EQUIPLAST",
                "SRC-KR-EXPO-KOPLAS",
                "SRC-VN-EXPO-WIRECABLE",
                "SRC-DE-DIR-KUNSTSTOFFWEB",
            ],
        )

    def test_ensure_lanjing_curated_sources_and_pilot_readiness(self):
        conn = _make_conn()
        try:
            res = PLCURATED.ensure_lanjing_curated_sources(conn)
            conn.commit()
            self.assertTrue(res["ok"])
            self.assertEqual(len(res["seeded"]), len(PLCURATED.CURATED_SOURCE_SPECS))
            # Re-run is idempotent
            res2 = PLCURATED.ensure_lanjing_curated_sources(conn)
            self.assertEqual(len(res2["seeded"]), 0)
            # Every curated source reports ready=True in prospect_source_pilot with scale metadata
            for sid in PLCURATED.CURATED_SOURCE_SPECS:
                row = dict(conn.execute("SELECT * FROM discovery_source_registry WHERE id=?", (sid,)).fetchone())
                rd = PSP.source_readiness(row)
                self.assertTrue(rd["ready"], f"{sid} should be ready: {rd}")
                self.assertEqual(rd["reason"], "specialized_provider")
                notes = json.loads(row["notes"])
                self.assertIn("scale_rank", notes)
                self.assertIn("scale_tier", notes)
        finally:
            conn.close()

    def test_curated_channel_priority_bonus_ranks_exhibitions_and_maps_first(self):
        import prospect_research_continuity as RC
        base = {
            "state": "deep_research",
            "country_validation_status": "confirmed",
            "buyer_fit": "target_buyer",
            "contact_research_attempts": 0,
        }
        web_score = RC.quality_priority({**base, "evidence_types": ["web_search_result"]})
        assoc_score = RC.quality_priority({**base, "evidence_types": ["association_directory"]})
        maps_score = RC.quality_priority({**base, "evidence_types": ["google_maps_places"]})
        expo_score = RC.quality_priority({**base, "evidence_types": ["exhibition_directory"]})
        self.assertGreater(expo_score, maps_score)
        self.assertGreater(maps_score, assoc_score)
        self.assertGreater(assoc_score, web_score)


if __name__ == "__main__":
    unittest.main()
