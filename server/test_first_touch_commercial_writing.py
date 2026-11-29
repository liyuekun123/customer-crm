"""Natural supplier-first outreach policy on synthetic data only.

The task is commercial copy, not a technical disclaimer or one-question count.
Hard false-claim, contact, and SKU security remain in independent modules.
"""
import unittest

import first_touch_commercial_writing as STYLE
import first_touch_evidence_brief as BRIEF
import first_touch_subject_policy as SUBJECT
import lanjing_initial_outreach_service as FIRST


class NaturalFirstTouchTests(unittest.TestCase):
    def test_awkward_supplier_evaluation_is_flagged_as_voice_only(self):
        subject="AO-1010 for synthetic recycled-polymer masterbatch"
        body=(
            "Dear Purchasing Team,\n\n"
            "Your antioxidant masterbatches for recycling and regrind "
            "processing prompted this introduction. We at Qingdao Lanjing "
            "Chemical supply AO-1010.\n\n"
            "For an AO-1010 supplier evaluation, we can compare manufacturer "
            "specifications against your purchasing requirements and highlight "
            "differences for review. Is AO-1010 a grade your team sources?")
        notes=STYLE.human_voice_advisories(subject,body)
        self.assertIn("premature_supplier_evaluation_opening",notes)
        self.assertIn("bureaucratic_specification_comparison",notes)
        self.assertIn("unnatural_meta_introduction",notes)
        self.assertEqual(STYLE.human_voice_advisories(
            subject,body,stage="ongoing"),[])
        # This is about naturalness, not unauthorized product/send permissions.
        self.assertEqual(FIRST.copy_errors(subject,body),[])

    def test_natural_question_before_conditional_offer_is_not_flagged(self):
        subject="AO-1010 supply for synthetic antioxidant masterbatches"
        body=(
            "Dear Purchasing Team, I noticed your antioxidant masterbatches "
            "for recycled plastics. I'm Alex Li from Qingdao Lanjing Chemical. "
            "We supply AO-1010 as one possible sourcing option. "
            "Does your team source AO-1010 for these masterbatches? "
            "If so, I can check what product information is available.")
        self.assertEqual(STYLE.human_voice_advisories(subject,body),[])

    def test_requested_supplier_comparison_is_not_jargon_ban(self):
        body=("Thanks for asking us to compare manufacturer specifications "
              "against the purchasing requirements you sent. "
              "We can highlight differences for your review.")
        self.assertEqual(STYLE.human_voice_advisories(
            "Re: requested grade comparison",body,stage="reply"),[])
        self.assertEqual(STYLE.human_voice_advisories(
            "Re: requested grade comparison",body,
            confirmed_evaluation_request=True),[])

    def test_sales_export_is_referral_not_formulation_interview(self):
        role=STYLE.brief({"role_class":"销售","role":"HEAD OF SALES / EXPORT"},
            recipient_grade_verified=False,
            category_only_families=["uv_absorber"])
        self.assertEqual(role["recipient_role"],"referral_gateway")
        self.assertIn("forward this email",role["primary_call_to_action"])
        self.assertIn("correct business email",role["primary_call_to_action"])
        self.assertNotIn("PVC/polymer",role["single_commercial_goal"])
        self.assertIn("shortlist",role["grade_policy"])
        self.assertIn("not a compliance reviewer",role["style"])

    def test_gateway_offer_is_not_just_application_or_contact_collection(self):
        guidance=STYLE.brief({"email":"info@synthetic.example"},
                            category_only_families=["antioxidant"])
        self.assertIn("commercially relevant supplier offer",guidance["single_commercial_goal"])
        self.assertIn("not a substitute",guidance["primary_call_to_action"])
        self.assertIn("application alone is not a supply offer",guidance["technical_depth"])
        self.assertIn("authentic",guidance["grade_policy"])

    def test_verified_buyer_and_technical_have_distinct_goals(self):
        buyer=STYLE.brief({"role_class":"采购","role":"BUYER"},
                          recipient_grade_verified=True,
                          allowed_products=[{"code":"AO-1010"}])
        engineer=STYLE.brief({"role_class":"R&D","role":"TECHNICAL"},
                             recipient_grade_verified=True)
        self.assertEqual(buyer["recipient_role"],"purchasing_contact")
        self.assertEqual(engineer["recipient_role"],"technical_contact")
        self.assertIn("sourcing option",buyer["single_commercial_goal"])
        self.assertIn("technical conversation",engineer["single_commercial_goal"])

    def test_user_style_example_is_not_rejected_by_punctuation_or_subject(self):
        subject="Polymer additives — purchasing / PVC formulation contact"
        body=("Dear National Plastic Team,\n\n"
              "I noticed that your website features uPVC electrical conduits and fittings.\n\n"
              "I'm Alex Li from Qingdao Lanjing Chemical, a trading supplier "
              "of polymer additives including UV absorbers. We'd like to explore "
              "whether our products could be relevant to your PVC applications, "
              "particularly those involving sunlight exposure.\n\n"
              "Could you please forward this email to your raw-material purchasing "
              "or PVC formulation colleague? Alternatively, please let me know "
              "the appropriate business email address.")
        self.assertEqual(SUBJECT.supplier_subject(subject),(subject,False))
        self.assertEqual(FIRST.copy_errors(subject,body),[])
        self.assertEqual(BRIEF.quality_errors(
            subject,body,terms=["PVC"],gateway=True),[])
        # Previously valid copy is still valid: style issues are advisory,
        # never a hard rejection or a send/approval restriction.
        self.assertIn("unnecessary_trading_identity_label",
                      STYLE.quality_advisories(subject,body))

    def test_value_led_intro_and_actionable_cta_soft_quality(self):
        subject="HALS supply for UV masterbatches"
        old=("Dear Devang,\n\nI'm Alex from Qingdao Lanjing Chemical, "
             "a polymer-additives trading supplier based in China. "
             "We supply HALS-770, HALS-944 and HALS-622. "
             "Would you be interested in considering an additional HALS source?")
        soft=STYLE.quality_advisories(subject,old,role="named_business_contact")
        self.assertIn("unnecessary_trading_identity_label",soft)
        self.assertIn("vague_discussion_cta_without_next_step_value",soft)
        new=("Dear Devang,\n\nI noticed your UV masterbatches. "
             "I'm Alex Li from Qingdao Lanjing Chemical. "
             "We specialize in sourcing and supplying polymer additives "
             "from China, including HALS-770, HALS-944 and HALS-622. "
             "Are any of these grades relevant to your sourcing plans? "
             "If so, I'd be glad to check available technical documentation "
             "and discuss the specifications needed for a quotation.")
        self.assertEqual(STYLE.quality_advisories(
            subject,new,role="named_business_contact"),[])
        self.assertEqual(FIRST.copy_errors(subject,old),[])
        self.assertEqual(FIRST.copy_errors(subject,new),[])

    def test_no_forced_china_word_or_single_question_mark(self):
        subject="Antioxidant options for polyethylene packaging"
        body=("Hello, I'm with Qingdao Lanjing Chemical. "
              "We supply antioxidants for consideration in relevant "
              "polyethylene processing applications. "
              "Please forward this email to purchasing or the appropriate "
              "materials colleague.")
        self.assertEqual(FIRST.copy_errors(subject,body),[])
        self.assertEqual(BRIEF.quality_errors(
            subject,body,terms=["polyethylene"],gateway=True),[])

    def test_original_0412_style_caveats_are_identified_without_hard_block(self):
        subject="UV absorber supply for PVC conduits and fittings"
        old=("Your company produces uPVC conduits and fittings. "
             "For products exposed to sunlight, UV absorbers may help, "
             "depending on the formulation and service conditions. "
             "Any specific recommendation would require a review of the "
             "material, exposure environment and technical requirements. "
             "Could you please forward this introduction to procurement?")
        notes=STYLE.quality_advisories(subject,old)
        self.assertIn("overexplained_technical_uncertainty_in_referral_email",notes)
        self.assertIn("unnecessary_prequalification_sentence",notes)
        self.assertIn("abstract_referral_ask",notes)
        clean=("Your official website lists uPVC conduits and fittings. "
               "I'm with Qingdao Lanjing Chemical, and we supply polymer "
               "additives including UV absorbers for relevant applications. "
               "Could you please forward this email to purchasing? "
               "Alternatively, the appropriate business address would help.")
        self.assertEqual(STYLE.quality_advisories(subject,clean),[])

    def test_natural_procurement_referral_variations_without_template(self):
        natural=[
            "Could you please share your procurement team's email address?",
            "May I have the appropriate raw-material purchasing contact?",
            "Please let me know who handles PVC formulation at your company.",
            "Would you direct me to the technical colleague responsible?",
            "Please forward this email to the raw-material purchasing team.",
        ]
        for body in natural:
            with self.subTest(body=body):
                self.assertTrue(STYLE.has_referral_request(body),body)
                self.assertEqual(BRIEF.quality_errors(
                    "Additive supplier introduction",body,terms=[],gateway=True),[])
        for body in (
            "We supply polymer additives and can provide specifications.",
            "Procurement is an important function in your company.",
            "Please forward this introduction to colleagues.",
        ):
            self.assertFalse(STYLE.has_referral_request(body),body)

    def test_safety_bans_unverified_first_touch_prior_history(self):
        subject="Antioxidants for plastic packaging"
        body=("I am with Qingdao Lanjing Chemical in China. "
              "As discussed, our previous quotation remains available. "
              "Please forward this email to the appropriate buyer.")
        self.assertEqual(FIRST.copy_errors(subject,body),[])
        self.assertTrue(SUBJECT.needs_supplier_rewrite(
            "Polymer additive sourcing enquiry"))

if __name__=="__main__":
    unittest.main()
