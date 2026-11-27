import unittest

import lanjing_initial_outreach_service as OUTREACH
from lanjing_country_release_service import VERSION


class OwnerReleaseContactGateTests(unittest.TestCase):
    def setUp(self):
        self.customer={
            "country":"印度","status":"待开发","excluded":0,"merged_into":None,
            "lifecycle_source":VERSION,
        }
        self.history={
            "contact_eligibility":"blocked",
            "historical_only":{"excluded":True},
            "restrictions":[
                {"severity":"manual_review_hold","channel":"all",
                 "category":"legacy_exclusion_needs_review",
                 "evidence_ref":"legacy-yellow-row"},
                {"severity":"hard_block","channel":"email",
                 "address":"oldbounce@example.invalid","evidence_ref":"old-bounce"},
            ],
        }

    def test_company_migration_hold_cleared_after_owner_release(self):
        self.assertEqual(OUTREACH._restriction_errors(self.customer,self.history),[])
        self.assertEqual(OUTREACH._restriction_errors(
            self.customer,self.history,"fresh@example.invalid"),[])

    def test_bounced_address_still_blocked(self):
        errors=OUTREACH._restriction_errors(self.customer,self.history,
                                             "oldbounce@example.invalid")
        self.assertTrue(any("old-bounce" in e for e in errors))

    def test_without_owner_release_generic_luoke_hold_is_advisory(self):
        original={**self.customer,"lifecycle_source":"customer-lifecycle-v1"}
        self.assertEqual(OUTREACH._restriction_errors(
            original,self.history,"fresh@example.invalid"),[])

    def test_recipient_legacy_do_not_send_survives_company_release(self):
        restricted={**self.history,"restrictions":[
            {"severity":"hard_block","channel":"email",
             "category":"legacy_do_not_send","address":"optout@example.invalid",
             "evidence_ref":"recipient-optout"}]}
        self.assertTrue(any("recipient-optout" in e for e in
            OUTREACH._restriction_errors(
                self.customer,restricted,"optout@example.invalid")))
        self.assertEqual(OUTREACH._restriction_errors(
            self.customer,restricted,"fresh@example.invalid"),[])

    def test_legacy_rejection_without_explicit_optout_is_advisory(self):
        restricted={**self.history,"restrictions":[
            {"severity":"manual_review_hold","channel":"all",
             "category":"customer_not_interested","evidence_ref":"customer-declined"}]}
        self.assertEqual(OUTREACH._restriction_errors(
            self.customer,restricted,"fresh@example.invalid"),[])

    def test_explicit_company_optout_remains_a_hard_stop_without_owner_release(self):
        original={**self.customer,"lifecycle_source":"customer-lifecycle-v1"}
        restricted={**self.history,"restrictions":[
            {"severity":"hard_block","channel":"all",
             "category":"explicit_opt_out","evidence_ref":"real-optout"}]}
        errors=OUTREACH._restriction_errors(
            original,restricted,"fresh@example.invalid")
        self.assertTrue(any("real-optout" in e for e in errors))

    def test_russia_iran_and_company_hard_block_remain(self):
        for country in ["俄罗斯","伊朗"]:
            c={**self.customer,"country":country}
            self.assertTrue(OUTREACH._restriction_errors(
                c,self.history,"fresh@example.invalid"))
        history={**self.history,
            "restrictions":[{"severity":"hard_block","channel":"all",
                             "evidence_ref":"company-DNC"}]}
        errors=OUTREACH._restriction_errors(
            self.customer,history,"fresh@example.invalid")
        self.assertTrue(any("company-DNC" in e for e in errors))


if __name__=="__main__":
    unittest.main()
