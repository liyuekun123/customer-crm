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

    def test_media_dictionaries_chemical_dirs_and_placeholder_names_blocked(self):
        for bad in (
            "economictimes.indiatimes.com",
            "timesinternet.in",
            "dictionary.cambridge.org",
            "tracxn.com",
            "chemicalregister.com",
            "cnchemshop.com",
            "traderknows.com",
            "sourcezon.com",
            "khoysb.newpages.com.my",
            "backoffice.s-group.io",
        ):
            self.assertTrue(DIR_POLICY.is_directory_or_platform_host(bad), bad)

        for placeholder in ("[No company written]", "N/A", "Unknown", "33.0", ""):
            self.assertTrue(DIR_POLICY.is_placeholder_company_name(placeholder), placeholder)
        for real_name in ("BAJAJ SUPERPACK", "COL HUELLAS S. A.", "3R Polymers", "UL Japan, Inc"):
            self.assertFalse(DIR_POLICY.is_placeholder_company_name(real_name), real_name)

        res = RESOLVER.resolve_official_site(
            {"company_name": "[No company written]", "source_url": "", "profile_url": ""},
            country="India",
            search_fn=lambda q, limit=5: (_ for _ in ()).throw(AssertionError("should not search")),
        )
        self.assertEqual(res["status"], "invalid_identity")

    def test_unrelated_org_association_domain_rejected_for_commercial_company(self):
        search_fn = lambda q, limit=5: [
            {
                "url": "https://acicam.org/",
                "title": "ACICAM - COL HUELLAS S. A.",
                "description": "COL HUELLAS S. A. afiliados",
                "provider": "test",
            }
        ]
        research_fn = lambda url, products: {
            "pages": [{"url": url, "text": "Asociación Colombiana de Industriales del Calzado. Directorio de afiliados: COL HUELLAS S. A."}],
            "combined_text": "Asociación Colombiana de Industriales del Calzado. Directorio de afiliados: COL HUELLAS S. A.",
            "emails": ["acicam@acicam.org"],
        }
        res = RESOLVER.resolve_official_site(
            {"company_name": "COL HUELLAS S. A.", "source_url": "", "profile_url": ""},
            country="Colombia",
            search_fn=search_fn,
            research_fn=research_fn,
        )
        self.assertNotEqual(res.get("status"), "verified", res)

    def test_noncommercial_and_malformed_emails_blocked_without_false_positives(self):
        for bad in (
            "notificacionesjudiciales@esenttia.co",
            "investors@kakaprofile.com",
            "etawards@timesinternet.in",
            "awards@example.co",
            "legal@example.co",
            ".jyheo@waps.com",
            "a..b@waps.com",
            "ir@company.co",
            "ir.team@company.co",
            "hr@company.co",
            "press@company.co",
        ):
            self.assertTrue(DIR_POLICY.is_noncommercial_or_malformed_email(bad), bad)

        for good in (
            "iris@lanjingchemical.com",
            "alex@lanjingchemical.com",
            "hrithik@bajajsuperpack.com",
            "mediaplast@mediaplast.co",
            "info@esenttia.co",
            "purchasing@kakaprofile.com",
            "jyheo@waps.com",
        ):
            self.assertFalse(DIR_POLICY.is_noncommercial_or_malformed_email(good), good)

    def test_intake_trial_candidate_blocks_cross_domain_footer_and_noncommercial_emails(self):
        from pathlib import Path
        import lanjing_intake_trial_service as TRIAL
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript((Path(__file__).with_name("schema.sql")).read_text(encoding="utf-8"))
        conn.execute(
            "INSERT INTO customers(id, name, domain, country, status, source_primary) VALUES ('CUS-B1', 'BAJAJ SUPERPACK', 'bajajsuperpack.com', '印度', '待背调', 'Customer Intake')"
        )
        conn.execute(
            """INSERT INTO contacts(id, customer_id, email, email_type, source, verify_result, email_mx, verified_at, is_do_not_send)
               VALUES ('CON-BAD1', 'CUS-B1', 'etawards@timesinternet.in', 'general', 'Agent官网研究:https://bajajsuperpack.com/awards', '通过', 1, '2026-12-04 10:00:00', 0),
                      ('CON-BAD2', 'CUS-B1', 'notificacionesjudiciales@bajajsuperpack.com', 'general', 'Agent官网研究:https://bajajsuperpack.com/', '通过', 1, '2026-12-04 10:00:00', 0),
                      ('CON-BAD3', 'CUS-B1', 'investors@bajajsuperpack.com', 'general', 'Agent官网研究:https://bajajsuperpack.com/', '通过', 1, '2026-12-04 10:00:00', 0),
                      ('CON-BAD4', 'CUS-B1', '.jyheo@bajajsuperpack.com', 'named', 'Agent官网研究:https://bajajsuperpack.com/', '通过', 1, '2026-12-04 10:00:00', 0)"""
        )
        customer = dict(conn.execute("SELECT * FROM customers WHERE id='CUS-B1'").fetchone())
        self.assertIsNone(TRIAL._candidate(conn, customer))
        # Adding a genuine same-company email should be selected
        conn.execute(
            """INSERT INTO contacts(id, customer_id, email, email_type, source, verify_result, email_mx, verified_at, is_do_not_send)
               VALUES ('CON-OK', 'CUS-B1', 'purchase@bajajsuperpack.com', 'general', 'Agent官网研究:https://bajajsuperpack.com/contact', '通过', 1, '2026-12-04 10:00:00', 0)"""
        )
        chosen = TRIAL._candidate(conn, customer)
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen["id"], "CON-OK")
        conn.close()

    def test_ambiguous_non_brand_domain_requires_ai_second_opinion_and_fails_closed(self):
        from pathlib import Path
        import customer_intake as INTAKE
        import lanjing_intake_research_service as RESEARCH

        def make_db(company_name: str, country: str = "India"):
            import db
            conn = sqlite3.connect(":memory:")
            conn.row_factory = sqlite3.Row
            db.init_db(conn)
            conn.execute(
                """INSERT INTO customers(id, name, domain, country, tz, status, excluded, exclude_reason, source_primary)
                   VALUES ('CUS-AI1', ?, NULL, ?, 'Asia/Kolkata', '待背调', 1, ?, 'Customer Intake')""",
                (company_name, country, INTAKE.HOLD),
            )
            conn.commit()
            return conn

        def fake_resolver(domain: str, domain_match: bool):
            return lambda identity, country="", **kw: {
                "status": "verified",
                "resolution": {
                    "domain": domain,
                    "website": f"https://{domain}/",
                    "confidence": "high",
                    "evidence": {
                        "domain_match": domain_match,
                        "homepage_match": True,
                        "website_pages_checked": 1,
                        "search_title": f"{identity['company_name']} - Site",
                        "homepage_excerpt": f"Welcome to {identity['company_name']}",
                        "scraped_emails": [f"info@{domain}"],
                    },
                },
                "diagnostics": {},
            }

        # 1) Brand-matching domain bypasses AI (0 AI calls)
        c1 = make_db("BAJAJ SUPERPACK")
        cust1 = dict(c1.execute("SELECT * FROM customers WHERE id='CUS-AI1'").fetchone())
        ai_calls = []
        r1 = RESEARCH.resolve_missing_domain(
            c1, cust1,
            resolver=fake_resolver("bajajsuperpack.com", True),
            domain_verifier=lambda ctx: ai_calls.append(ctx) or {"is_official_site": False, "site_type": "uncertain", "confidence": 0.0, "reason": "should not run"},
        )
        self.assertTrue(r1["ok"], r1)
        self.assertEqual(r1["domain"], "bajajsuperpack.com")
        self.assertEqual(ai_calls, [])
        c1.close()

        # 2) Ambiguous domain rejected by AI -> fails closed, domain stays NULL
        c2 = make_db("NOBEL EXPO", country="Turkey")
        cust2 = dict(c2.execute("SELECT * FROM customers WHERE id='CUS-AI1'").fetchone())
        r2 = RESEARCH.resolve_missing_domain(
            c2, cust2,
            resolver=fake_resolver("kuexpo.com", False),
            domain_verifier=lambda ctx: {
                "is_official_site": False,
                "site_type": "exhibition",
                "confidence": 0.95,
                "reason": "该域名是另一家展会平台，并非 NOBEL EXPO 官网",
            },
        )
        self.assertFalse(r2["ok"])
        self.assertEqual(r2["reason"], "ai_domain_verification_rejected:exhibition")
        self.assertIsNone(c2.execute("SELECT domain FROM customers WHERE id='CUS-AI1'").fetchone()[0])
        c2.close()

        # 3) Ambiguous domain confirmed by AI (high confidence official_company) -> accepted & audited
        c3 = make_db("Alpha Plastics Ltd")
        cust3 = dict(c3.execute("SELECT * FROM customers WHERE id='CUS-AI1'").fetchone())
        r3 = RESEARCH.resolve_missing_domain(
            c3, cust3,
            resolver=fake_resolver("b-group.com", False),
            domain_verifier=lambda ctx: {
                "is_official_site": True,
                "site_type": "official_company",
                "confidence": 0.92,
                "reason": "官网明确写明 Alpha Plastics Ltd 为 B-Group 旗下正式官网",
            },
        )
        self.assertTrue(r3["ok"], r3)
        self.assertEqual(c3.execute("SELECT domain FROM customers WHERE id='CUS-AI1'").fetchone()[0], "b-group.com")
        reason_log = c3.execute("SELECT reason FROM change_log WHERE entity_id='CUS-AI1' AND field='domain'").fetchone()[0]
        self.assertIn("ai_domain_verified", reason_log)
        c3.close()

        # 4) Ambiguous domain with AI error or low confidence -> fails closed
        c4 = make_db("Alpha Plastics Ltd")
        cust4 = dict(c4.execute("SELECT * FROM customers WHERE id='CUS-AI1'").fetchone())
        r4 = RESEARCH.resolve_missing_domain(
            c4, cust4,
            resolver=fake_resolver("b-group.com", False),
            domain_verifier=lambda ctx: (_ for _ in ()).throw(RuntimeError("provider timeout")),
        )
        self.assertFalse(r4["ok"])
        self.assertIn("ai_domain_verification_error", r4["reason"])
        self.assertIsNone(c4.execute("SELECT domain FROM customers WHERE id='CUS-AI1'").fetchone()[0])
        c4.close()

    def test_unnamed_uncategorized_mailbox_is_treated_as_generic_and_card_secondary_email_preserved(self):
        import db
        import customer_intake as INTAKE
        import lanjing_generic_recipient_review as GENERIC
        import lanjing_intake_trial_service as TRIAL

        # 1) Un-named generic/uncategorized mailbox must trigger generic prewrite review
        self.assertEqual(
            GENERIC.mailbox_kind("pharmapack@sun-plast.com", contact={
                "email": "pharmapack@sun-plast.com", "email_type": "general",
                "name": None, "role": None, "role_class": None,
            }),
            "info",
        )
        # Named person and explicit procurement mailbox remain non-generic ("other")
        self.assertEqual(
            GENERIC.mailbox_kind("dipesh@sunplast.in", contact={
                "email": "dipesh@sunplast.in", "email_type": "named",
                "name": "Dipesh Sheth", "role": None, "role_class": None,
            }),
            "other",
        )
        self.assertEqual(
            GENERIC.mailbox_kind("purchase@sun-plast.com", contact={
                "email": "purchase@sun-plast.com", "email_type": "general",
                "name": None, "role": None, "role_class": "采购",
            }),
            "other",
        )

        # 2) Secondary email buried in card notes is automatically split and prioritized
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        db.init_db(conn)
        conn.execute(
            """INSERT INTO customers(id, name, domain, country, tz, status, excluded, exclude_reason, source_primary)
               VALUES ('CUS-SP', 'Sun Plast', 'sun-plast.com', '印度', 'Asia/Kolkata', '待背调', 1, ?, 'Customer Intake')""",
            (INTAKE.HOLD,),
        )
        conn.execute(
            """INSERT INTO crm_customer_intake(id, owner_user_id, source, request_key, name, country, notes, status, customer_id, created_at, updated_at)
               VALUES ('INT-SP', 'usr_alex', 'manual_quick', 'key:sp', 'Sun Plast', 'India',
                       '历史展会名片\n- 候选联系人：P3；姓名：Dipesh Sheth；邮箱：sales@sunplast.in；电话：91-22-61372400',
                       'created_hold', 'CUS-SP', '2026-11-15 08:00:00', '2026-11-15 08:00:00')"""
        )
        conn.execute(
            """INSERT INTO contacts(id, customer_id, name, email, email_type, source, verify_result, verify_note, is_do_not_send, notes)
               VALUES ('CON-SP1', 'CUS-SP', 'Dipesh Sheth', 'sales@sunplast.in', 'named',
                       'Customer Intake business card:INT-SP', '待核验', ?, 0,
                       '历史展会名片\n原始邮箱全部字符串：sales@sunplast.in / dipesh@sunplast.in\n其他邮箱（未单独核验，未发信）：dipesh@sunplast.in'),
                      ('CON-SP2', 'CUS-SP', NULL, 'pharmapack@sun-plast.com', 'general',
                       'Agent官网研究:https://sun-plast.com/contact.html', '通过', 'MX', 0, '官网通用邮箱')""",
            (TRIAL.CARD_PENDING_NOTE,),
        )
        conn.execute("UPDATE contacts SET email_mx=1, verified_at='2026-11-18 10:00:00' WHERE id='CON-SP2'")
        conn.commit()

        added = TRIAL.normalize_original_contacts(conn, "CUS-SP")
        self.assertEqual(added, 1)
        sec = conn.execute("SELECT * FROM contacts WHERE customer_id='CUS-SP' AND email='dipesh@sunplast.in'").fetchone()
        self.assertIsNotNone(sec)
        self.assertEqual(sec["name"], "Dipesh Sheth")
        self.assertIn("历史展会名片", sec["notes"])

        # OCR typo notes with explicit spelling correction must NOT be split
        self.assertEqual(
            TRIAL._card_secondary_emails_from_notes(
                "原始邮箱全部字符串：typo@co.it\n【邮箱拼写更正 · 2026-11-26】\n更正为 real@co.it",
                "real@co.it",
            ),
            [],
        )
        conn.close()

    def test_yahoo_webmail_recipient_not_misclassified_as_directory_email(self):
        import third_party_directory_policy as P
        # yahoo.com remains blocked as a company website host,
        # but a real buyer's @yahoo.com email address must NOT be blocked as a directory email.
        self.assertTrue(P.is_directory_or_platform_host("https://www.yahoo.com"))
        self.assertFalse(P.is_directory_or_placeholder_email("shreejeecolorsolutions@yahoo.com"))
        self.assertFalse(P.is_directory_or_placeholder_email("buyer@gmail.com"))
        self.assertTrue(P.is_directory_or_placeholder_email("info@indiamart.com"))
        self.assertTrue(P.is_directory_or_placeholder_email("info@example.com"))


if __name__ == "__main__":
    unittest.main()
