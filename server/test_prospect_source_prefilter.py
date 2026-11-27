import unittest

import prospect_source_prefilter as F


class SourcePrefilterTests(unittest.TestCase):
    def test_explicit_exhibitor_country_mismatch_rejects(self):
        row = {
            "title": "Website",
            "url": "https://example.cn/",
            "source_company_name": "Example Materials Co., Ltd.",
            "source_country_clue": "China",
            "source_context_text": "LSZH cable compounds functional masterbatch",
        }
        out = F.evaluate(row, target_country="Vietnam", product_codes=["HALS-770"])
        self.assertEqual(out["reason_code"], "country_reject")
        self.assertEqual(out["decision"], "reject")

    def test_korea_based_text_is_country_reject_without_structured_country(self):
        row = {
            "title": "HBTech Co., Ltd.",
            "url": "https://hbtechkorea.com/",
            "source_context_text": "HBTech is a Korea-based developer and manufacturer of specialty cable compounds.",
        }
        out = F.evaluate(row, target_country="Vietnam", product_codes=["AO-1010"])
        self.assertEqual(out["reason_code"], "country_reject")
        self.assertIn("text_country:korea->south korea", out["signals"])

    def test_supplier_peer_rejects_on_low_cost_snippet(self):
        row = {
            "title": "Peer Additives Ltd.",
            "url": "https://peer.example/",
            "source_context_text": "manufacturer of polymer additives and antioxidants",
        }
        out = F.evaluate(row, target_country="India", product_codes=["AO-1010"])
        self.assertEqual(out["reason_code"], "supplier_peer_reject")

    def test_unrelated_equipment_rejects_without_material_signal(self):
        row = {
            "title": "Machine GmbH",
            "url": "https://machine.example/",
            "source_context_text": "butt welding machines cold welding machines for the wire and cable industry",
        }
        out = F.evaluate(row, target_country="Vietnam", product_codes=["AO-1010"])
        self.assertEqual(out["reason_code"], "product_signal_reject")

    def test_vietnamese_plastic_machinery_is_product_reject(self):
        row = {
            "title": "CÔNG TY TNHH TAI CHUNG SEIKI VIỆT NAM",
            "url": "https://taichungseiki.com.vn/",
            "source_country_clue": "Vietnam",
            "source_context_text": "Là công ty chuyên buôn bán các dòng máy ép nhựa và cung cấp máy ép nhựa.",
        }
        out = F.evaluate(row, target_country="Vietnam", product_codes=["AO-1010"])
        self.assertEqual(out["reason_code"], "product_signal_reject")

    def test_packaging_or_plastic_domain_gets_low_cost_product_pass(self):
        row = {
            "title": "บริษัท ตัวอย่าง จำกัด",
            "url": "https://uniqueplastic.com/",
            "source_company_name": "บริษัท ตัวอย่าง จำกัด",
        }
        out = F.evaluate(row, target_country="Thailand", product_codes=["AO-1010"])
        self.assertEqual(out["reason_code"], "product_signal_pass")
        self.assertIn("domain:plastic", out["signals"])

    def test_ethanol_domain_is_product_reject_without_polymer_signal(self):
        row = {
            "title": "Thai Bio Company Ltd.",
            "url": "https://examplebioethanol.com/",
            "source_company_name": "Thai Bio Company Ltd.",
        }
        out = F.evaluate(row, target_country="Thailand", product_codes=["AO-1010"])
        self.assertEqual(out["reason_code"], "product_signal_reject")

    def test_masterbatch_buyer_passes(self):
        row = {
            "title": "Aangee Corporation",
            "url": "https://aangee.com/",
            "description": '{"verification":{"search_description":"manufacturer of colour masterbatches, additive masterbatches, and high-performance compounds"}}',
        }
        out = F.evaluate(row, target_country="India", product_codes=["AO-1010"])
        self.assertEqual(out["decision"], "pass")
        self.assertFalse(out["uncertain"])

    def test_ambiguous_company_is_uncertain_pass(self):
        row = {
            "title": "บริษัท ตัวอย่าง จำกัด",
            "url": "https://example.co.th/",
            "source_company_name": "บริษัท ตัวอย่าง จำกัด",
        }
        out = F.evaluate(row, target_country="Thailand", product_codes=["UV-531"])
        self.assertEqual(out["reason_code"], "uncertain_pass")
        self.assertTrue(out["uncertain"])

    def test_foreign_geo_in_company_name_is_high_confidence_reject(self):
        row = {
            "title": "HANGZHOU JUMEI NEW MATERIAL CO., LTD",
            "url": "https://jumeinewmaterial.com/",
            "description": '{"verification":{"search_description":"engineering plastics production"}}',
        }
        out = F.evaluate(row, target_country="Thailand", product_codes=["AO-1010"])
        self.assertEqual(out["reason_code"], "country_reject")


if __name__ == "__main__":
    unittest.main()
