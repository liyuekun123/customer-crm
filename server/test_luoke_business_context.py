from __future__ import annotations

import unittest
import sqlite3

import luoke_business_context as LBC


class LuokeBusinessContextTests(unittest.TestCase):
    def setUp(self):
        self.sellable = [
            {"code": "AO-1010", "name": "AO-1010", "aliases": [], "source": "PRODUCT LIST-LUOKE CHEM.pdf"},
            {"code": "AO-168", "name": "AO-168", "aliases": [], "source": "PRODUCT LIST-LUOKE CHEM.pdf"},
            {"code": "BP-12", "name": "BP-12（UV-531）", "aliases": ["UV-531"], "source": "PRODUCT LIST-LUOKE CHEM.pdf"},
            {"code": "HALS-783", "name": "HALS-783", "aliases": ["HALS 783"], "source": "用户确认例外"},
        ]

    def test_manufacturer_claim_is_blocked(self):
        risks = LBC.validate_customer_facing_text(
            "We manufacture AO-1010 in our factory in China.",
            task_allowed_products=self.sellable,
            sellable_products=self.sellable,
        )
        self.assertTrue(any("manufacturer_claim" in x for x in risks))

    def test_unknown_catalog_product_is_blocked(self):
        risks = LBC.validate_customer_facing_text(
            "We can offer KCB for your application.",
            task_allowed_products=self.sellable,
            sellable_products=self.sellable,
        )
        self.assertIn("unknown_product_in_customer_copy:KCB", risks)

    def test_genuine_catalog_grade_is_not_blocked_by_empty_or_wrong_shortlist(self):
        risks = LBC.validate_customer_facing_text(
            "We can supply AO-168 for your formulation.",
            task_allowed_products=[{"code": "AO-1010", "name": "AO-1010", "aliases": []}],
            sellable_products=self.sellable,
        )
        self.assertEqual(risks, [])
        self.assertEqual(LBC.validate_customer_facing_text(
            "We supply AO-168 as a sourcing option.",
            task_allowed_products=[], sellable_products=self.sellable),[])

    def test_uv531_alias_maps_to_bp12_and_is_allowed_for_task(self):
        risks = LBC.validate_customer_facing_text(
            "We can discuss UV-531 as a supply option.",
            task_allowed_products=[{"code": "UV-531", "name": "UV-531", "aliases": []}],
            sellable_products=self.sellable,
        )
        self.assertFalse([r for r in risks if "UV-531" in r or "BP-12" in r])

    def test_non_product_polymer_terms_are_not_flagged(self):
        risks = LBC.validate_customer_facing_text(
            "We are a China-based sourcing supplier supporting PVC and PE applications.",
            task_allowed_products=[],
            sellable_products=self.sellable,
        )
        self.assertEqual(risks, [])

    def test_fr_prose_is_not_misclassified_as_product_grade(self):
        sellable = self.sellable + [
            {"code": "DBDPE", "name": "DBDPE", "aliases": [], "source": "PRODUCT LIST-LUOKE CHEM.pdf"},
            {"code": "FR-245", "name": "FR-245", "aliases": [], "source": "PRODUCT LIST-LUOKE CHEM.pdf"},
        ]
        risks = LBC.validate_customer_facing_text(
            "I noticed DBDPE listed in your Specialty FR section and FR portfolio.",
            task_allowed_products=[{"code": "DBDPE", "name": "DBDPE", "aliases": []}],
            sellable_products=sellable,
        )
        self.assertNotIn("unknown_product_in_customer_copy:FR-SECTION", risks)
        self.assertNotIn("unknown_product_in_customer_copy:FR-PORTFOLIO", risks)
        self.assertEqual(risks, [])

    def test_real_fr_grade_still_detected(self):
        sellable = self.sellable + [
            {"code": "FR-245", "name": "FR-245", "aliases": [], "source": "PRODUCT LIST-LUOKE CHEM.pdf"},
        ]
        risks = LBC.validate_customer_facing_text(
            "We can also supply FR-245.",
            task_allowed_products=[{"code": "AO-1010", "name": "AO-1010", "aliases": []}],
            sellable_products=sellable,
        )
        self.assertEqual(risks, [])
        self.assertIn("unknown_product_in_customer_copy:FR-9999",
            LBC.validate_customer_facing_text("We supply FR-9999.",
                task_allowed_products=[],sellable_products=sellable))

    def test_flexible_shorthand_uv770_uv944_and_bare_numbers_match_catalog(self):
        sellable = self.sellable + [
            {"code": "HALS-770", "name": "HALS-770", "aliases": [], "source": "PRODUCT LIST-LUOKE CHEM.pdf"},
            {"code": "HALS-944", "name": "HALS-944", "aliases": [], "source": "PRODUCT LIST-LUOKE CHEM.pdf"},
            {"code": "BP-12", "name": "BP-12/UV-531", "aliases": ["UV-531"], "source": "PRODUCT LIST-LUOKE CHEM.pdf"},
        ]
        idx = LBC._product_index(sellable)
        for token, expected in (
            ("-UV 770", "HALS-770"),
            ("UV 770", "HALS-770"),
            ("UV770", "HALS-770"),
            ("770", "HALS-770"),
            ("UV-944", "HALS-944"),
            ("UV944", "HALS-944"),
            ("944", "HALS-944"),
            ("UV 531", "BP-12"),
            ("UV531", "BP-12"),
            ("531", "BP-12"),
            ("1010", "AO-1010"),
        ):
            self.assertEqual(LBC.resolve_product_code(token, idx), expected, token)
        risks = LBC.validate_customer_facing_text(
            "We can quote HALS-770 (UV 770 / UV770) and HALS-944 (UV 944 / UV944) with UV 531.",
            task_allowed_products=[],
            sellable_products=sellable,
        )
        self.assertEqual(risks, [])

    def test_business_constants_preserve_user_rules(self):
        self.assertEqual(LBC.COMPANY["manufacturer_status"], "not_a_factory_or_manufacturer")
        self.assertEqual(LBC.COMPANY["sender_name"], "Alex Li")
        self.assertEqual(LBC.COMPANY["sender_email"], "alexli@luokechem.com")
        self.assertEqual(LBC.USER_CONFIRMED_EXCEPTIONS["UV-1"]["cas"], "57834-33-0")
        self.assertEqual(LBC.USER_CONFIRMED_EXCEPTIONS["THOP"]["cas"], "80584-85-6")
        self.assertIn("90 minutes", LBC.SEND_POLICY["cross_channel_spacing"])
        self.assertIn("earliest safely executable same-day", LBC.SEND_POLICY["same_day_rule"])
        self.assertIn("separate explicit", LBC.APPROVAL_POLICY["email"])
        self.assertIn("separate explicit", LBC.APPROVAL_POLICY["whatsapp"])
        self.assertTrue(LBC.CUSTOMER_COPY_POLICY["mandatory"])
        self.assertIn("prepare the quotation itself", " ".join(LBC.CUSTOMER_COPY_POLICY["quote_rules"]))
        self.assertIn("leave the price blank", " ".join(LBC.CUSTOMER_COPY_POLICY["quote_rules"]))
        self.assertEqual(
            LBC.EMAIL_SIGNATURE_TEXT,
            "Alex Li | Qingdao Luoke Chemical Co., Ltd.\n"
            "Email: alexli@luokechem.com\n"
            "Tel: +86 13153268158 | Web: www.luokechem.com",
        )
        self.assertIn("Tel: +86 13153268158", LBC.EMAIL_SIGNATURE_TEXT)
        self.assertNotIn("Best regards", LBC.EMAIL_SIGNATURE_TEXT)

    def test_email_signature_replaces_legacy_block_and_html_links_website(self):
        legacy = (
            "Hello buyer\n\nBest regards,\n\n"
            "Alex Li | Qingdao Luoke Chemical Co., Ltd.\n"
            "Email: alexli@luokechem.com\n"
            "WhatsApp: +86 13153268158 | Web: www.luokechem.com"
        )
        rendered = LBC.ensure_email_signature(legacy)
        self.assertEqual(rendered.count("Alex Li | Qingdao Luoke Chemical Co., Ltd."), 1)
        self.assertIn("Tel: +86 13153268158", rendered)
        self.assertNotIn("WhatsApp:", rendered)
        self.assertNotIn("Best regards", rendered)
        self.assertIn('href="https://www.luokechem.com/"', LBC.EMAIL_SIGNATURE_HTML)
        self.assertIn('src="https://luokechem.com/template/default/images/brand/luoke-email-signature.png"', LBC.EMAIL_SIGNATURE_HTML)
        self.assertIn('role="presentation"', LBC.EMAIL_SIGNATURE_HTML)
        self.assertIn("Tel: +86 13153268158", LBC.EMAIL_SIGNATURE_HTML)
        html = LBC.ensure_email_html_signature("Hello buyer")
        self.assertIn("Hello buyer", html)
        self.assertIn(LBC.EMAIL_SIGNATURE_HTML, html)

    def test_provider_context_exposes_mandatory_customer_copy_policy(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            """CREATE TABLE products(
                 code TEXT,name TEXT,cas TEXT,category TEXT,
                 applications TEXT,aliases TEXT,source TEXT
               )"""
        )
        conn.execute(
            """INSERT INTO products(
                 code,name,cas,category,applications,aliases,source
               ) VALUES(
                 'AO-1010','AO-1010','','Antioxidant','','',
                 'PRODUCT LIST-LUOKE CHEM.pdf'
               )"""
        )
        ctx = LBC.provider_context(conn, technical=False)
        conn.close()
        policy = ctx["customer_copy_policy"]
        self.assertTrue(policy["mandatory"])
        self.assertGreaterEqual(len(policy["writing_rules"]), 5)
        self.assertGreaterEqual(len(policy["quote_rules"]), 5)
        self.assertIn(
            "apply mandatory customer_copy_policy",
            " ".join(ctx["expert_routing"]["required_sequence"]),
        )

    def test_required_codex_skills_are_readable(self):
        status = LBC.skill_status()
        self.assertTrue(status["luoke_crm_maintain"]["readable"])
        self.assertTrue(status["foreign_trade_expert"]["readable"])
        self.assertTrue(status["chemical_technical_expert"]["readable"])
        self.assertTrue(status["contact_research"]["readable"])
        self.assertTrue(status["tds_sds_branding"]["readable"])


if __name__ == "__main__":
    unittest.main()
