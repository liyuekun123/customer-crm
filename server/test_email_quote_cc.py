import unittest

import email_outbox_service as EOS


class QuoteCcTest(unittest.TestCase):
    def test_concrete_quote_gets_internal_cc_and_preserves_existing(self):
        cc = EOS.with_default_quote_cc(
            "arporn@oswale.com, Iris Sun <irissun@luokechem.com>",
            "Our offer",
            "AO-1010: USD 2.95/kg FOB Qingdao",
        )
        self.assertEqual(
            cc,
            "arporn@oswale.com, irissun@luokechem.com, judyjiang@luokechem.com",
        )

    def test_first_contact_without_actual_price_is_unchanged(self):
        cc = EOS.with_default_quote_cc(
            None,
            "Antioxidant supply from China",
            "We can provide specifications and pricing for your review.",
        )
        self.assertIsNone(cc)

    def test_money_without_quote_context_is_not_classified_as_quote(self):
        cc = EOS.with_default_quote_cc(
            None,
            "Company introduction",
            "Our office is at USD Tower 2 and was established in 2010.",
        )
        self.assertIsNone(cc)

    def test_unresolved_quote_price_placeholder_is_detected(self):
        self.assertTrue(EOS.has_unresolved_quote_price(
            "UV-P: USD ____/kg\nUV-234: USD 13.00/kg FOB Qingdao"
        ))
        self.assertFalse(EOS.has_unresolved_quote_price(
            "UV-P: USD 12.20/kg FOB Qingdao"
        ))

    def test_luoke_internal_quote_cc_is_recognized_as_internal(self):
        self.assertTrue(EOS.is_internal_address("Iris Sun <irissun@luokechem.com>".split("<")[-1].rstrip(">")))
        self.assertTrue(EOS.is_internal_address("judyjiang@luokechem.com"))
        self.assertFalse(EOS.is_internal_address("buyer@example.com"))


if __name__ == "__main__":
    unittest.main()
