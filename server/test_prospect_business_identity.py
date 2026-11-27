"""Synthetic regressions: served industries are not the customer's own output."""
import unittest
import sqlite3

import prospect_business_identity as ID
import prospect_discovery_service as PDS
import prospect_business_identity_audit as AUDIT


class ProspectBusinessIdentityTests(unittest.TestCase):
    def test_equipment_supplier_with_masterbatch_industry_page(self):
        pages = [
            {"url": "https://synthetic-equipment.example/", "page_type": "homepage",
             "text": ("Industrial lift systems and inspection products. "
                      "Vacuum conveying equipment, check weigher, X-ray inspection, "
                      "metal detector and industrial manipulator. "
                      "Industries: plastic and masterbatch.")},
            {"url": "https://synthetic-equipment.example/industries/plastic-masterbatch/",
             "page_type": "applications",
             "text": "Our vacuum conveying and inspection solutions for masterbatch factories."},
        ]
        role = ID.classify_pages(pages)
        self.assertEqual(role["primary_business"], ID.EQUIPMENT_TYPE)
        self.assertIn("masterbatch", role["served_industries"])
        self.assertFalse(role["own_downstream_confirmed"])
        self.assertEqual(PDS.classify_company_type(
            "\n".join(p["text"] for p in pages)), ID.EQUIPMENT_TYPE)
        self.assertEqual(PDS.classify_buyer_fit(
            pages[0]["text"], ID.EQUIPMENT_TYPE, [])["fit"],
            "industry_service_provider")

    def test_industries_page_alone_is_not_manufacturer_evidence(self):
        role = ID.classify_pages([
            {"url": "https://synthetic.test/", "page_type": "homepage",
             "text": "We design systems and solutions. Industries: masterbatch."},
            {"url": "https://synthetic.test/industries/masterbatch/",
             "page_type": "applications", "text": "Masterbatch and polymers."},
        ])
        self.assertIsNone(role["primary_business"])
        self.assertEqual(role["served_industries"], ["masterbatch"])

    def test_real_masterbatch_manufacturer_preserved_without_exact_grade(self):
        pages = [
            {"url": "https://synthetic-masterbatch.example/", "page_type": "homepage",
             "text": "We manufacture color and additive masterbatches for PP and PE."},
            {"url": "https://synthetic-masterbatch.example/products", "page_type": "products",
             "text": "Our range of masterbatch products for films."},
        ]
        role = ID.classify_pages(pages)
        self.assertFalse(role["primary_business"])
        self.assertTrue(role["own_downstream_confirmed"])
        self.assertEqual(PDS.classify_company_type(
            " ".join(x["text"] for x in pages)), "masterbatch")

    def test_real_compounder_remains_buyer_without_exact_grade(self):
        text = "Our company manufactures engineering plastic compounds for converters."
        self.assertFalse(ID.is_equipment_only(text))
        self.assertEqual(PDS.classify_company_type(text), "compounder")
        self.assertEqual(PDS.classify_buyer_fit(
            text, "compounder", [])["fit"], "target_buyer")

    def test_verified_chemical_distributor_is_not_equipment_only(self):
        text = ("We supply polymer additives and antioxidants. "
                "Vacuum conveying equipment, metal detectors and check weighers.")
        self.assertFalse(ID.is_equipment_only(text))
        self.assertTrue(ID.has_chemical_channel(text))

    def test_read_only_audit_finds_only_equipment_misclassification(self):
        conn=sqlite3.connect(":memory:")
        conn.row_factory=sqlite3.Row
        conn.executescript("""
            CREATE TABLE customers(id TEXT,name TEXT,country TEXT,
              customer_type TEXT,status TEXT,notes TEXT,profile_md TEXT,
              merged_into TEXT);
            CREATE TABLE crm_intake_research_jobs(
              customer_id TEXT,status TEXT,updated_at TEXT,id TEXT,result_json TEXT);
            CREATE TABLE prospect_candidates(id TEXT,company_name TEXT,
              company_type TEXT,buyer_fit TEXT,buyer_fit_reason TEXT,
              description TEXT,crm_customer_id TEXT);
            CREATE TABLE email_outbox(id TEXT,customer_id TEXT,status TEXT,
              approval_status TEXT,review_held_at TEXT,subject TEXT,body_text TEXT);
            INSERT INTO customers VALUES(
              'A','Synthetic Machines','Indonesia',NULL,'待开发',
              'Industrial vacuum conveyor, check weigher and X-ray inspection',
              '官网行业分类（机器识别，待核验）：masterbatch',NULL);
            INSERT INTO customers VALUES(
              'B','Synthetic Masterbatch','India','masterbatch','待开发',
              'We manufacture antioxidant masterbatches for PE and PP films.',
              '',NULL);
            INSERT INTO email_outbox VALUES(
              'EML-T','A','awaiting_approval','awaiting_approval',NULL,
              'AO-1010 for masterbatch','We supply AO-1010.');
        """)
        report=AUDIT.audit(conn)
        self.assertEqual(report["coverage"],{
            "customers":2,"prospect_candidates":0,"active_email_drafts":1})
        self.assertEqual([x["id"] for x in report["findings"]],["A"])
        self.assertEqual(report["findings"][0]["old_automatic_type"],"masterbatch")
        self.assertEqual(report["findings"][0]["email_drafts_for_review"][0]["email_id"],"EML-T")
        self.assertEqual(conn.execute(
            "SELECT customer_type FROM customers WHERE id='A'").fetchone()[0],None)
        conn.close()


if __name__ == "__main__":
    unittest.main()
