"""Regression tests for third-party business directory and footer-email defenses."""
from __future__ import annotations

import sqlite3
import unittest

import crm_contact_research_service as CR
import prospect_discovery_service as PDS
import prospect_source_identity_resolver as RESOLVER
import third_party_directory_policy as DIR_POLICY


class ThirdPartyDirectoryPolicyTests(unittest.TestCase):
    def test_known_and_pattern_directory_hosts_blocked_while_real_sites_pass(self):
        for bad in (
            "kor.bizdirlib.com",
            "https://kor.bizdirlib.com/node/123456",
            "mingluji.com",
            "4427-my.all.biz",
            "fr.cybo.com",
            "www.europages.co.uk",
            "www.kompass.com",
            "zoominfo.com",
            "bizno.net",
            "nicebizinfo.com",
        ):
            self.assertTrue(DIR_POLICY.is_directory_or_platform_host(bad), bad)

        for good in (
            "hu-innovation.com",
            "starpoly.vn",
            "www.frilvam.com",
            "addiplast-group.com",
            "acpmex.com",
            "polycromax.com",
            "kimmel-kunststoffe.de",
        ):
            self.assertFalse(DIR_POLICY.is_directory_or_platform_host(good), good)

    def test_directory_and_placeholder_emails_blocked(self):
        for bad in (
            "hkg@mingluji.com",
            "contact@kor.bizdirlib.com",
            "support@fr.cybo.com",
            "example@company.com",
            "info@example.com",
            "noreply@wixpress.com",
        ):
            self.assertTrue(DIR_POLICY.is_directory_or_placeholder_email(bad), bad)

    def test_email_domain_relation_keeps_group_aliases_and_rejects_unrelated_footers(self):
        # Legitimate same-domain, multi-TLD, group/parent, and SME webmail
        self.assertTrue(DIR_POLICY.email_domain_related_to_company("angela@starpoly.vn", "starpoly.vn", "StarPoly JSC"))
        self.assertTrue(DIR_POLICY.email_domain_related_to_company("info@yapraksan.com", "yapraksanmasterbatch.com", "Yapraksan"))
        self.assertTrue(DIR_POLICY.email_domain_related_to_company("sales@3rpolymers.in", "3rpolymers.com", "3R Polymers"))
        self.assertTrue(DIR_POLICY.email_domain_related_to_company("info@alzanana.com", "zananagroup.com", "ZANANA"))
        self.assertTrue(DIR_POLICY.email_domain_related_to_company("darpan@scjgroup.net", "kundkundpolymers.com", "Kund Kund Polymers (SCJ Group)"))
        self.assertTrue(DIR_POLICY.email_domain_related_to_company("sales.jamaya@gmail.com", "jamaya.org", "PT Jamaya Plastik"))

        # Unrelated third-party footer / directory operator emails
        self.assertFalse(DIR_POLICY.email_domain_related_to_company("hkg@mingluji.com", "kor.bizdirlib.com", "Huinnovation"))
        self.assertFalse(DIR_POLICY.email_domain_related_to_company("hkg@mingluji.com", "hu-innovation.com", "Huinnovation"))
        self.assertFalse(DIR_POLICY.email_domain_related_to_company("admin@exdawn.com", "respack.com.my", "RESPACK"))
        self.assertFalse(DIR_POLICY.email_domain_related_to_company("info@dwj88.com", "respack.com.my", "RESPACK"))

    def test_unknown_directory_deep_url_cannot_become_official_domain(self):
        # Even if a brand-new directory host is NOT on any hardcoded blocklist,
        # its homepage does not match Huinnovation and its domain does not match
        # Huinnovation; it must NOT be promoted via a /company/ detail page.
        search_fn = lambda q, limit=5: [
            {
                "url": "https://brandnew-korean-listings.org/company/huinnovation-991",
                "title": "Huinnovation - South Korea Company Profile",
                "description": "Huinnovation business address and details in South Korea",
                "provider": "test",
            }
        ]

        def research_fn(url, products):
            if url.rstrip("/") == "https://brandnew-korean-listings.org":
                return {
                    "pages": [{"url": url, "text": "Search millions of global companies in our Business Directory. Add your company today."}],
                    "combined_text": "Search millions of global companies in our Business Directory. Add your company today.",
                    "emails": ["ops@brandnew-korean-listings.org"],
                }
            return {
                "pages": [{"url": url, "text": "Huinnovation Co., Ltd. South Korea. Claim this business. Business Directory."}],
                "combined_text": "Huinnovation Co., Ltd. South Korea. Claim this business. Business Directory.",
                "emails": ["hkg@mingluji.com"],
            }

        res = RESOLVER.resolve_official_site(
            {"company_name": "Huinnovation", "source_url": "", "profile_url": ""},
            country="South Korea",
            search_fn=search_fn,
            research_fn=research_fn,
        )
        self.assertNotEqual(res.get("status"), "verified", res)

    def test_persist_candidates_rejects_directory_and_unrelated_footer_emails(self):
        from pathlib import Path
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript((Path(__file__).with_name("schema.sql")).read_text(encoding="utf-8"))
        conn.execute(
            "INSERT INTO customers(id, name, domain, country, status) VALUES ('CUS-0577', 'Huinnovation', 'hu-innovation.com', '韩国', '待背调')"
        )
        customer = {"id": "CUS-0577", "name": "Huinnovation", "domain": "hu-innovation.com"}
        out = CR.persist_candidates(
            conn,
            customer,
            {
                "contacts": [
                    {
                        "email": "hkg@mingluji.com",
                        "source_url": "https://hu-innovation.com/contact",
                        "source_type": "company_contact_page",
                        "role_type": "general",
                        "verification_status": "accepted",
                    },
                    {
                        "email": "example@company.com",
                        "source_url": "https://hu-innovation.com/contact",
                        "source_type": "company_contact_page",
                        "role_type": "general",
                        "verification_status": "accepted",
                    },
                    {
                        "email": "webdev@randomagency.io",
                        "source_url": "https://hu-innovation.com/contact",
                        "source_type": "company_contact_page",
                        "role_type": "general",
                        "verification_status": "accepted",
                    },
                    {
                        "email": "info@hu-innovation.com",
                        "source_url": "https://hu-innovation.com/contact",
                        "source_type": "company_contact_page",
                        "role_type": "general",
                        "verification_status": "accepted",
                    },
                ]
            },
            allowed_domains={"hu-innovation.com"},
            allow_official_referral=True,
        )
        reasons = {s.get("email"): s.get("reason") for s in out["skipped"]}
        self.assertEqual(reasons.get("hkg@mingluji.com"), "directory_or_placeholder_email")
        self.assertEqual(reasons.get("example@company.com"), "directory_or_placeholder_email")
        self.assertEqual(reasons.get("webdev@randomagency.io"), "unrelated_third_party_footer_email")
        self.assertEqual(len(out["created"]), 1)
        self.assertEqual(out["created"][0]["email"], "info@hu-innovation.com")
        conn.close()


if __name__ == "__main__":
    unittest.main()
