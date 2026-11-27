"""Isolated tests: no production database mutation or outbound mail sends."""
import unittest
import email_ai_service as AI
import email_outbox_service as OUT
import email_reply_builder as REPLY
import luoke_business_context as LBC


class OutboundIdentityTests(unittest.TestCase):
    def test_approved_brand_identity(self):
        brand = LBC.PUBLIC_BRAND
        if brand == "lanjing":
            self.assertEqual(LBC.COMPANY["sender_email"], "alex@lanjingchemical.com")
            self.assertEqual(LBC.COMPANY["legal_name"], "Qingdao Lanjing Chemical Co., Ltd.")
            self.assertEqual(LBC.COMPANY["website"], "www.lanjingchemical.com")
            self.assertEqual(AI._SENDER_EMAIL, LBC.COMPANY["sender_email"])
            self.assertEqual(OUT.DEFAULT_QUOTE_CC, ())
            self.assertIn("lanjing-email-signature.png", LBC.EMAIL_SIGNATURE_HTML)
            self.assertIn(
                'src="https://lanjingchemical.com/template/default/images/brand/lanjing-email-signature.png"',
                LBC.EMAIL_SIGNATURE_HTML,
            )
            self.assertIn('href="https://lanjingchemical.com/"',
                          LBC.EMAIL_SIGNATURE_HTML)
            self.assertNotIn("luokechem.com", LBC.EMAIL_SIGNATURE_HTML.lower())
            self.assertNotIn("luokechem.com", LBC.EMAIL_SIGNATURE_TEXT.lower())
        else:
            self.assertEqual(LBC.COMPANY["sender_email"], "alexli@luokechem.com")
            self.assertIn("luoke-email-signature.png", LBC.EMAIL_SIGNATURE_HTML)
            self.assertEqual(len(OUT.DEFAULT_QUOTE_CC), 2)

    def test_signature_is_canonical_and_idempotent(self):
        msg = "Please find our quotation attached."
        once = LBC.ensure_email_signature(msg)
        twice = LBC.ensure_email_signature(once)
        self.assertEqual(once, twice)
        self.assertEqual(once.count(LBC.COMPANY["legal_name"]), 1)
        self.assertEqual(once.count(LBC.COMPANY["sender_email"]), 1)
        self.assertIn(LBC.COMPANY["website"], once)

    def test_luoke_legacy_signature_is_replaced_when_switching_brand(self):
        prior = ("Thanks\n\nAlex Li | Qingdao Luoke Chemical Co., Ltd.\n"
                 "Email: alexli@luokechem.com")
        result = LBC.ensure_email_signature(prior)
        self.assertIn("Thanks", result)
        self.assertEqual(result.count(LBC.COMPANY["legal_name"]), 1)
        if LBC.PUBLIC_BRAND == "lanjing":
            self.assertNotIn("Qingdao Luoke Chemical Co.", result)
        self.assertIn(LBC.COMPANY["sender_email"], result)

    def test_html_signature_link_points_to_approved_identity(self):
        output = REPLY.build_reply_html("Thank you", {
            "from_name": "Customer", "from_addr": "buyer@example.com",
            "to_json": "[]", "received_at_bj": "2026-10-19 09:00:00",
            "subject": "Re: inquiry", "body_text": "Interested",
            "body_html": "<p>Interested</p>",
        })
        self.assertIn('mailto:' + LBC.COMPANY["sender_email"], output)
        self.assertIn(LBC.COMPANY["website"], output)
        if LBC.PUBLIC_BRAND == "lanjing":
            self.assertIn("lanjing-email-signature.png", output)

    def test_internal_domains_are_recognized_for_safe_migration(self):
        self.assertTrue(OUT.is_internal_address("alex@lanjingchemical.com"))
        self.assertTrue(OUT.is_internal_address("alexli@luokechem.com"))
        self.assertFalse(OUT.is_internal_address("buyer@example.com"))


if __name__ == "__main__":
    unittest.main()
