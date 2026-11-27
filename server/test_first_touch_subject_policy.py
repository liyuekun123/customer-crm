"""Supplier-side subjects: synthetic fixtures only; no AI request, no CRM writes."""
import unittest
from unittest.mock import patch

import first_touch_subject_policy as SUBJECT
import category_first_touch_service as CATEGORY
import lanjing_verified_research_outreach_service as COPY


class SupplierSubjectTests(unittest.TestCase):
    OFFICIAL=[{"type":"official_website_research",
               "source":"official first-party CRM research",
               "summary":"https://fixture.example/products: colour masterbatch "
                         "solutions for PVC and cable applications"}]

    def test_actual_problematic_subject_is_normalized_using_official_context(self):
        value,changed=SUBJECT.supplier_subject(
            "Polymer additive sourcing enquiry",evidence=self.OFFICIAL)
        self.assertTrue(changed)
        self.assertEqual(value,"Polymer additive supply for masterbatch applications")
        self.assertNotIn("sourcing enquiry",value.lower())

    def test_no_evidence_retains_original_subject_topic_not_company_template(self):
        value,changed=SUBJECT.supplier_subject(
            "Polymer additive sourcing enquiry",
            evidence=[{"type":"crm_industry_guess",
                       "summary":"masterbatch and UV absorbers"}])
        self.assertTrue(changed)
        self.assertEqual(value,"Polymer additive supply")
        self.assertNotIn(" | Qingdao",value)

    def test_existing_clear_supply_subject_is_not_rewritten(self):
        subject="Antioxidant & UV absorber supply for additive masterbatches"
        self.assertEqual(SUBJECT.supplier_subject(
            subject,evidence=self.OFFICIAL),(subject,False))

    def test_only_actual_buyer_voice_is_force_corrected(self):
        for text in ("Polymer additive sourcing inquiry",
                     "Procurement enquiry for additives",
                     "Purchase inquiry for light stabilizers",
                     "Request for quotation for antioxidants"):
            with self.subTest(text=text):
                title,changed=SUBJECT.supplier_subject(text)
                self.assertTrue(changed)
                self.assertIn("supply",title.lower())
                self.assertFalse(SUBJECT.needs_supplier_rewrite(title))
        for weak in ("Lanjing introduction",
                     "Polymer additive supply | Qingdao Lanjing Chemical",
                     "Business cooperation"):
            with self.subTest(weak=weak):
                self.assertEqual(SUBJECT.supplier_subject(weak),(weak,False))
                self.assertIn("subject_generic_commercial_intro",
                              SUBJECT.subject_quality_advisories(weak))
                self.assertFalse(SUBJECT.needs_supplier_rewrite(weak))

    def test_specific_model_subject_survives_and_misleading_correction_preserves_grade(self):
        first="AO-1010 supply for masterbatch production"
        self.assertEqual(SUBJECT.supplier_subject(first),(first,False))
        corrected,forced=SUBJECT.supplier_subject("AO-1010 sourcing enquiry")
        self.assertTrue(forced)
        self.assertEqual(corrected,"AO-1010 supply")
        self.assertNotIn("Qingdao Lanjing",corrected)

    def test_verified_category_can_select_application_not_purchase(self):
        evidence=[{"type":"human_approved_official_business_category",
                   "categories":["Masterbatch Production"]}]
        title,_=SUBJECT.supplier_subject("Polymer additive sourcing enquiry",
                                        evidence=evidence)
        self.assertIn("masterbatch applications",title)
        self.assertNotIn("your current use",title)
        fixed,_=CATEGORY._message({"name":"Synthetic Product Co"},["Masterbatch Production"])
        self.assertEqual(fixed,title)

    def test_provider_sourcing_title_keeps_real_provider_body_and_origin(self):
        fake={
            "suggested_subject":"Polymer additive sourcing enquiry",
            "suggested_body":(
                "Dear Synthetic Buyer Team,\n\nI'm Alex from Qingdao "
                "Lanjing Chemical, a China-based trading supplier. "
                "Your official site lists masterbatch products. "
                "Would you be open to discussing polymer additive supplies "
                "or connecting me with the relevant purchasing colleague?\n\n"
                "Best regards,"),
            "confidence":0.91,"focus_products":[],"risk_flags":[]}
        company={"id":"CUS-FAKE","name":"Synthetic Buyer Ltd",
                 "domain":"fixture.example","customer_type":"masterbatch"}
        contact={"email":"hello@fixture.example","name":None,
                 "source":"Agent官网研究:https://fixture.example/contact"}
        info={}
        with patch.object(COPY.AIP,"provider_status",
                          return_value={"callable":True,"mode":"codex"}),\
             patch.object(COPY.AIP,"generate_initial_outreach",return_value=fake),\
             patch.object(COPY.LBC,"provider_context",return_value={}):
            title,body,origin=COPY._ai_first_touch_copy(
                None,company,contact,
                warm_context={
                    "evidence":self.OFFICIAL,
                    "full_historical_relationship":{
                        "historical_company":"LUOKE",
                        "explicit_customer_referral":{"known":False}}},
                rejection_info=info,trial_inquiry_mode=True)
        self.assertEqual(origin,"ai_provider")
        self.assertEqual(title,"Polymer additive supply for masterbatch applications")
        self.assertEqual(body,fake["suggested_body"])
        self.assertEqual(info.get("subject_review"),"misleading_buyer_voice_corrected")
        self.assertEqual(info.get("provider_subject_original"),
                         "Polymer additive sourcing enquiry")


if __name__=="__main__":
    unittest.main()
