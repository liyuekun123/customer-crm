"""Cross-employee opening claim is an objective sender identity invariant."""
import unittest
import multi_sales_sender_claim_guard as CLAIM


class SenderClaimTests(unittest.TestCase):
    def test_cross_employee_claim_blocked(self):
        self.assertTrue(CLAIM.wrong_employee_claim(
            "Hi there,\n\nI am Iris from Qingdao Lanjing Chemical.",
            "Alex Li"))
        self.assertTrue(CLAIM.wrong_employee_claim(
            "Dear Buyer,\n\nI'm Alex from Qingdao Lanjing Chemical.",
            "Iris"))

    def test_correct_claim_and_colleague_reference_are_allowed(self):
        self.assertFalse(CLAIM.wrong_employee_claim(
            "Hello,\n\nI am Iris from Qingdao Lanjing Chemical.",
            "iris"))
        self.assertFalse(CLAIM.wrong_employee_claim(
            "Hello,\n\nI am Alex Li from Qingdao Lanjing Chemical.",
            "Alex Li"))
        self.assertFalse(CLAIM.wrong_employee_claim(
            "Hi,\n\nIris in our sales team can share the TDS.",
            "Alex Li"))

    def test_historical_quote_not_mistaken_for_current_claim(self):
        self.assertFalse(CLAIM.wrong_employee_claim(
            "Dear Buyer,\n\nFollowing up on the quote.\n\nBest regards,\n"
            "Alex Li\n------------------ Original Message ------------------\n"
            "I am Iris from Qingdao Lanjing Chemical.","Alex Li"))


if __name__ == "__main__":
    unittest.main()
