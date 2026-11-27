"""Alex Li's old personal relationship does not transfer Luoke entity rights."""
import unittest
from unittest.mock import patch

import lanjing_personal_continuity as C
import luoke_business_context as LBC


def ev(kind,summary,direction="none",refs=None):
    return {"evidence_kind":kind,"summary":summary,"direction":direction,
            "product_codes":refs or ["AO-168"],"evidence_id":f"LUOKE:test:{kind}"}


class PersonalContinuityTests(unittest.TestCase):
    def test_one_old_quote_is_not_a_deep_personal_relationship(self):
        history={"evidence":[ev("luoke_quote_reference_only","Old quote"),
                  ev("luoke_sales_event","报价邮件已发送", "out"),
                  ev("customer_reply","Dear Alex, can you revise prices?","in")]}
        p=C.classify(history,recipient_email="buyer@example.com")
        self.assertEqual(p["historical_stage"],"quoted")
        self.assertEqual(p["stage"],"first_touch")
        self.assertFalse(p["has_personal_relationship"])
        self.assertTrue(p["historical_sent_quote_verified"])
        copy=C.copy_for_customer(p,"Maurice",["AO-168"])
        self.assertNotIn("Qingdao Luoke Chemical",copy["body"])
        self.assertIn("Qingdao Lanjing Chemical",copy["body"])
        self.assertIn("prepare a quotation",copy["body"])
        self.assertNotIn("USD",copy["body"])
        self.assertFalse(copy["same_factory_claim"])

    def test_sample_request_payment_courier_does_not_equal_shipped(self):
        history={"evidence":[
            ev("customer_reply","Dear Alex, no problem on courier fees. Please send samples.", "in"),
            ev("luoke_sales_event","Sample payment received; checking form", "out")
        ]}
        p=C.classify(history)
        self.assertEqual(p["historical_stage"],"sample_discussed")
        self.assertEqual(p["stage"],"first_touch")
        self.assertFalse(p["historical_sample_shipped_verified"])
        draft=C.copy_for_customer(p,"Maurice",["AO-1520"])
        self.assertNotIn("samples we previously sent",draft["body"])
        self.assertNotIn("same factory product",draft["body"])

    def test_genuine_shipment_uses_conditional_supplier_confirmation(self):
        h={"evidence":[ev("luoke_sales_event","AO-168 samples shipped with tracking number", "out")]}
        p=C.classify(h)
        self.assertEqual(p["historical_stage"],"sample_shipped")
        self.assertEqual(p["stage"],"first_touch")
        self.assertFalse(p["same_factory_verified"])
        copy=C.copy_for_customer({**p,"stage":"sample_shipped",
                                  "has_personal_relationship":True},
                                 "Buyer",["AO-168"])
        self.assertIn("reconfirm the original factory",copy["body"])
        self.assertNotIn("We guarantee",copy["body"])

    def test_auto_reply_or_unsolicited_legacy_email_never_claims_recognition(self):
        h={"evidence":[
           ev("luoke_sales_event","Our first-touch campaign sent successfully","out"),
           ev("customer_reply","Autoresponder: I am traveling","in")
        ]}
        p=C.classify(h)
        self.assertFalse(p["has_personal_relationship"])
        self.assertEqual(p["historical_stage"],"prior_outreach")
        self.assertEqual(p["stage"],"first_touch")
        message=C.copy_for_customer(p,"Office",["HALS-944"])
        self.assertNotIn("Luoke",message["body"])

    def test_multiple_confirmed_exchanges_allow_a_genuine_warm_message(self):
        history={"evidence":[
            ev("luoke_quote_reference_only","Historical quote AO-168"),
            {**ev("customer_reply","Reply | buyer@example.com | Dear Alex, the AO-168 quote looks good","in"),
                "observed_at":"2026-09-10 10:10","legacy_record_type":"inbound_email","legacy_record_id":"IN-1"},
            {**ev("customer_reply","Reply | buyer@example.com | Can you revise the quantity?","in"),
                "observed_at":"2026-09-13 10:10","legacy_record_type":"inbound_email","legacy_record_id":"IN-2"},
            {**ev("luoke_sales_event","报价邮件已发送","out"),"observed_at":"2026-09-09 11:00"},
            {**ev("luoke_sales_event","Email MCP 确认发送成功","out"),"observed_at":"2026-09-12 11:00"},
        ]}
        profile=C.classify(history,recipient_email="buyer@example.com")
        self.assertTrue(profile["has_personal_relationship"])
        self.assertEqual(profile["actual_recipient_reply_count"],2)
        self.assertEqual(profile["stage"],"quoted")
        copy=C.copy_for_customer(profile,"Buyer",["AO-168"])
        self.assertIn("when I was with Qingdao Luoke Chemical",copy["body"])
        self.assertIn("updated quotation",copy["body"])

    def test_only_factual_former_employer_wording_allowed(self):
        good=("This is Alex Li. We were previously in touch when I was with "
              "Qingdao Luoke Chemical. I am now with Qingdao Lanjing Chemical.")
        self.assertTrue(C.permitted_transition_wording(good))
        self.assertTrue(C.permitted_transition_wording(good.replace("when I", "while I")))
        for forbidden in (
            good + " Contact alexli@luokechem.com",
            "We at Luoke sent this message.",
            "I used to represent Qingdao Luoke Chemical, https://luokechem.com",
            good + " My Luoke factories will guarantee pricing.",
        ):
            self.assertFalse(C.permitted_transition_wording(forbidden),forbidden)

    def test_brand_guard_allows_only_explicit_authorized_personal_transition(self):
        text=("This is Alex Li, and we were in touch when I was with "
              "Qingdao Luoke Chemical. I am now with Qingdao Lanjing Chemical.")
        with patch.object(LBC,"PUBLIC_BRAND","lanjing"):
            risks=LBC.validate_customer_facing_text(
                text,task_allowed_products=[],sellable_products=[],
                allow_verified_personal_transition=True
            )
            self.assertNotIn("legacy_luoke_brand_in_lanjing_copy",risks)
            risks=LBC.validate_customer_facing_text(
                text,task_allowed_products=[],sellable_products=[]
            )
            self.assertIn("legacy_luoke_brand_in_lanjing_copy",risks)


if __name__=="__main__":
    unittest.main()
