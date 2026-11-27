"""P3 cross-stage golden scorecards, synthetic-only and no sender/Provider use."""
from __future__ import annotations
import copy
import unittest
import communication_quality_gate as QA

def sample(stage="FIRST_TOUCH",channel="email"):
    snapshot={
      "snapshot_hash":"sha256:"+"f"*64,"built_at_bj":"2026-11-11T10:00:00+08:00",
      "applications":[],"supplier_options":[],
      "seller_catalog_codes":["AO-1010","AO-168","HALS-770"],
      "timeline":{"last_real_send_id":"EML-FAKE","historical_sent_codes":[],
        "historical_inbound_codes":[],"verified_email_reply_count":0},
      "commercial":{"confirmed_quote_ids":[],"quotes_verified_for_customer_copy":False,
         "approved_quote_claims":[],"samples":[],"terms_verified":False},
      "restrictions":[],"source_refs":[],
    }
    decision={
      "stage":stage,"channel":channel,"recipient_role":"procurement",
      "allowed_product_codes":[],"blockers":[],"send_permission":"none",
      "human_approval_required":True,
      "thread_policy":"reply_to_verified_outbound_parent" if stage.startswith("NO_REPLY") else
          "preserve_verified_inbound_parent" if stage=="REPLIED_CLARIFY" else "new_thread",
    }
    return snapshot,decision

def draft(body,subject="Re: Polymer additives supply"):
    return {"body":body,"subject":subject}

D15_BODY=("Following up on my earlier message about antioxidant supply options. "
          "I understand your team may already have established suppliers, and "
          "there is no urgency. We would be glad to provide technical documentation "
          "for evaluation if that becomes useful. Would a brief specification "
          "comparison be worth considering at a later time?")
D30_BODY=("I wanted to close the loop on my earlier email about polymer additives. "
          "I will leave this with you and avoid sending repeated reminders. "
          "If a future formulation or supplier evaluation comes up, we can "
          "share our product documentation for your team's review. "
          "Would you prefer that I reconnect another time?")

class CrossStageScorecards(unittest.TestCase):
    def assert_shadow_only(self,out):
        self.assertFalse(out["approval_granted"])
        self.assertEqual(out["send_permission"],"none")

    def test_first_touch_old_crm_terms_do_not_penalize_new_research_angle(self):
        s,d=sample("FIRST_TOUCH")
        text=("We supply antioxidant families from China for cable compound "
              "processing. Could you forward this to the purchasing team?")
        s["applications"]=[{"value":"cable"}]
        matching=QA.evaluate(s,d,draft(text))
        s["applications"]=[{"value":"obsolete CRM keyword"}]
        different=QA.evaluate(s,d,draft(text))
        self.assertEqual(matching["score_detail"]["specificity"],
                         different["score_detail"]["specificity"])
        self.assertNotIn("missing_official_application_personalization",different["reasons"])
        self.assert_shadow_only(different)

    def test_first_touch_does_not_require_crm_application_wording(self):
        s,d=sample("FIRST_TOUCH")
        s["applications"]=[{"value":"HDPE pipes","tier":"OBSERVED_FIRST_PARTY",
                            "source_ref_id":"EV-SYNTH"}]
        personal=QA.evaluate(s,d,draft(
           "I noticed your HDPE pipe portfolio on your official website. "
           "We supply polymer stabilization additives for customers to "
           "evaluate according to their technical requirements. "
           "Could you direct this to the purchasing team?",
           "Polymer additive supply"))
        generic=QA.evaluate(s,d,draft(
           "We supply polymer additives for a wide range of applications. "
           "Our trading team can support product sourcing and quality "
           "documentation based on your technical requirements. "
           "Could you direct this to the purchasing team?",
           "Polymer additive supply"))
        self.assertEqual(generic["score_detail"]["specificity"],
                         personal["score_detail"]["specificity"],generic)
        self.assertNotIn("missing_official_application_personalization",generic["reasons"])
        self.assert_shadow_only(generic)

    def test_unverified_crm_keyword_does_not_force_first_touch_claim(self):
        s,d=sample("FIRST_TOUCH")
        s["applications"]=[{"value":"HDPE pipes","tier":"UNVERIFIED_LEAD",
                            "source_ref_id":None}]
        generic=QA.evaluate(s,d,draft(
          "We can introduce polymer additive sourcing and quality "
          "documentation after verifying your actual application. "
          "Could you please identify the purchasing contact?",
          "Polymer additive supply"))
        self.assertNotIn("missing_official_application_personalization",
                         generic["reasons"])
        self.assertNotEqual(generic["decision"],"BLOCK")

    def test_three_genuine_supplier_grades_are_not_penalized_by_fixed_count(self):
        s,d=sample("FIRST_TOUCH")
        two=QA.evaluate(s,d,draft(
            "For your plastic compound range we can discuss supplying "
            "AO-1010 and AO-168. Please let me know which stabilization "
            "grades your team sources, and I can suggest supply options.",
            "Antioxidants for polymer compounding"))
        three=QA.evaluate(s,d,draft(
            "For your plastic compound range we can discuss supplying "
            "AO-1010, AO-168 and HALS-770. Please let me know which "
            "stabilization grades your team sources, and I can suggest options.",
            "Antioxidants for polymer compounding"))
        self.assertEqual(two["score_detail"]["product_truth"],
                         three["score_detail"]["product_truth"])
        self.assertNotIn("product_catalog_dump",three["reasons"])
        self.assertNotIn("wide_portfolio_check_relevance",three["reasons"])
        self.assertTrue(three["product_count_is_not_a_quality_penalty"])
        self.assert_shadow_only(three)

    def test_questions_are_not_an_automatic_single_cta_quota(self):
        s,d=sample("FIRST_TOUCH")
        base="We supply stabilizers for polymer compounds and can discuss additive sourcing options. "
        no_question=QA.evaluate(s,d,draft(base+"We can share a relevant product range if useful."))
        three_questions=QA.evaluate(s,d,draft(base+
            "Do you source antioxidants? Are light stabilizers also relevant? "
            "Would product data or a quotation be most useful?"))
        self.assertEqual(no_question["score_detail"]["cta"],10)
        self.assertEqual(three_questions["score_detail"]["cta"],10)
        self.assertNotIn("multiple_questions",three_questions["reasons"])
        self.assertTrue(three_questions["question_count_is_not_a_cta_penalty"])

    def test_regex_diagnostic_for_awkward_process_phrase_is_advisory_only(self):
        s,d=sample("FIRST_TOUCH")
        text=("For an AO-1010 supplier evaluation, we can compare "
              "manufacturer specifications against your purchasing "
              "requirements and highlight differences for review. "
              "Would you like details about our supply portfolio?")
        out=QA.evaluate(s,d,draft(text,"Antioxidant supply for compounds"))
        self.assertTrue(out["voice_issues"])
        # The short copy still has a length-only score; regex voice
        # diagnostics themselves never subtract points or enforce HOLD.
        self.assertEqual(out["score_detail"]["style"],5)
        self.assertTrue(out["style_heuristics_do_not_affect_score"])
        self.assertNotIn("BLOCK", (out["decision"],) if not out["hard_blockers"] else ())
        self.assert_shadow_only(out)

    def test_d15_is_acceptable_without_new_web_research(self):
        s,d=sample("NO_REPLY_D15")
        q=QA.evaluate(s,d,draft(D15_BODY))
        self.assertEqual(q["decision"],"PASS_REVIEW",q)
        self.assertNotIn("missing_official_application_personalization",q["reasons"])
        self.assert_shadow_only(q)

    def test_d30_is_acceptable_without_new_product_evidence(self):
        s,d=sample("NO_REPLY_D30")
        q=QA.evaluate(s,d,draft(D30_BODY))
        self.assertEqual(q["decision"],"PASS_REVIEW",q)
        self.assert_shadow_only(q)

    def test_d15_repeated_initial_introduction_is_marked_to_revise(self):
        s,d=sample("NO_REPLY_D15")
        q=QA.evaluate(s,d,draft("I am Alex from Qingdao Lanjing Chemical. "+D15_BODY))
        self.assertIn("followup_repeats_full_introduction",q["reasons"])
        self.assertLess(q["score_detail"]["stage_fit"],20)

    def test_verified_reply_does_not_prove_seller_attachment_dispatched(self):
        s,d=sample("REPLIED_CLARIFY")
        s["timeline"]["verified_email_reply_count"]=1
        q=QA.evaluate(s,d,draft(
           "Thanks for your question about the technical data sheet. "
           "I have already attached the AO-168 TDS to this message. "
           "Please review it when convenient."))
        self.assertIn("unverified_attachment_claim",q["hard_blockers"])
        self.assert_shadow_only(q)

    def test_approved_quote_flag_alone_cannot_authorize_arbitrary_number(self):
        s,d=sample("RFQ_QUOTE")
        s["commercial"]["quotes_verified_for_customer_copy"]=True
        q=QA.evaluate(s,d,draft(
           "Thank you for requesting a quotation. We can offer USD 2.40/kg "
           "FOB Qingdao for AO-168. Could you confirm the expected volume?"))
        self.assertIn("unapproved_commercial_price_or_term",q["hard_blockers"])
        self.assert_shadow_only(q)

    def test_exact_valid_approved_quote_can_be_referenced_in_shadow(self):
        s,d=sample("RFQ_QUOTE")
        s["commercial"].update(
          quotes_verified_for_customer_copy=True,
          approved_quote_claims=[{"quote_id":"Q-SYNTH-1","quote_version":"v1","approval_verified":True,
                 "currency":"USD","unit_price":"2.40","valid_until":"2026-12-01",
                 "trade_terms":["FOB Qingdao"],"product_codes":["AO-168"]}])
        q=QA.evaluate(s,d,draft(
           "Thank you for the AO-168 inquiry. Our approved quotation Q-SYNTH-1 "
           "specifies USD 2.40/kg on FOB Qingdao terms. "
           "Could you confirm whether the specification meets your requirements?"))
        self.assertNotIn("unapproved_commercial_price_or_term",q["hard_blockers"],q)
        self.assert_shadow_only(q)

    def test_quote_amount_correct_but_wrong_grade_blocks(self):
        s,d=sample("RFQ_QUOTE")
        s["commercial"].update(
          quotes_verified_for_customer_copy=True,
          approved_quote_claims=[{"quote_id":"Q-SYNTH-1",
            "quote_version":"v1","approval_verified":True,
            "currency":"USD","unit_price":"2.40","valid_until":"2026-12-01",
            "trade_terms":["FOB Qingdao"],"product_codes":["AO-168"]}])
        q=QA.evaluate(s,d,draft(
           "Our approved quotation Q-SYNTH-1 covers AO-1010 at USD 2.40/kg "
           "FOB Qingdao. Would you like to proceed?"))
        self.assertIn("unapproved_commercial_price_or_term",q["hard_blockers"],q)

    def test_quote_price_without_version_or_reference_blocks(self):
        s,d=sample("RFQ_QUOTE")
        s["commercial"].update(
          quotes_verified_for_customer_copy=True,
          approved_quote_claims=[{"quote_id":"Q-SYNTH-1",
            "approval_verified":True,"currency":"USD","unit_price":"2.40",
            "valid_until":"2026-12-01","product_codes":["AO-168"],
            "trade_terms":["FOB Qingdao"]}])
        q=QA.evaluate(s,d,draft(
           "Our offer for AO-168 is USD 2.40/kg FOB Qingdao. "
           "Would you consider it?"))
        self.assertIn("unapproved_commercial_price_or_term",q["hard_blockers"])

    def test_all_negotiation_terms_must_be_individually_approved(self):
        s,d=sample("NEGOTIATION")
        s["commercial"].update(
          quotes_verified_for_customer_copy=True,
          approved_quote_claims=[{"quote_id":"Q-SYNTH-2",
            "quote_version":"v3","approval_verified":True,
            "currency":"USD","unit_price":"3.10","valid_until":"2026-12-31",
            "trade_terms":["FOB Qingdao"],"product_codes":["AO-168"],
            "approved_term_claims":["we can deliver in 12 days"]}])
        q=QA.evaluate(s,d,draft(
           "For quotation Q-SYNTH-2 covering AO-168, "
           "we can deliver in 12 days and our payment terms are T/T 30% deposit. "
           "Would you accept both?"))
        self.assertIn("unapproved_commercial_term_claim",q["hard_blockers"],q)

    def test_expired_quote_cannot_be_promised(self):
        s,d=sample("RFQ_QUOTE")
        s["commercial"].update(
          quotes_verified_for_customer_copy=True,
          approved_quote_claims=[{"quote_id":"Q-OLD","approval_verified":True,
              "currency":"USD","unit_price":"2.40","valid_until":"2026-10-31",
              "trade_terms":["FOB Qingdao"]}])
        q=QA.evaluate(s,d,draft("USD 2.40/kg FOB Qingdao is our current price. "
                                "Would you like to proceed?"))
        self.assertIn("unapproved_commercial_price_or_term",q["hard_blockers"])

    def test_sample_shipped_cannot_be_treated_as_delivered(self):
        s,d=sample("SAMPLE_TRIAL")
        s["commercial"]["samples"]=[{"id":"SAM-SYNTH","status":"shipped",
           "shipped_at":"2026-11-08","delivered_at":None}]
        q=QA.evaluate(s,d,draft(
           "Your sample has been delivered and signed for. "
           "Could you share your trial feedback once available?"))
        self.assertIn("sample_delivery_claim_without_delivery_evidence",
                      q["hard_blockers"],q)

    def test_sample_shipping_claim_matches_observed_dispatch(self):
        s,d=sample("SAMPLE_TRIAL")
        s["commercial"]["samples"]=[{"id":"SAM-SYNTH","status":"shipped",
           "shipped_at":"2026-11-08","delivered_at":None}]
        q=QA.evaluate(s,d,draft(
           "We shipped your sample on 8 November. Please let me know "
           "whether you have received it. "
           "We can discuss the technical requirements once the sample "
           "has arrived and you have had time to inspect it."))
        self.assertNotIn("sample_delivery_claim_without_shipment_evidence",
                         q["hard_blockers"],q)
        self.assert_shadow_only(q)

    def test_sample_trial_success_cannot_be_invented(self):
        s,d=sample("SAMPLE_TRIAL")
        s["commercial"]["samples"]=[{"id":"SAM-SYNTH","status":"shipped",
           "shipped_at":"2026-11-08","delivered_at":None}]
        q=QA.evaluate(s,d,draft(
           "Your sample passed all laboratory tests successfully. "
           "Could we discuss the next purchasing step?"))
        self.assertIn("sample_test_success_without_evidence",q["hard_blockers"],q)

    def test_negotiation_unverified_delivery_and_payment_block(self):
        s,d=sample("NEGOTIATION")
        q=QA.evaluate(s,d,draft(
           "We can deliver in 12 days and our payment terms are T/T 30% deposit. "
           "Could you confirm the order?"))
        self.assertIn("unapproved_commercial_term_claim",q["hard_blockers"],q)

    def test_quoted_old_price_is_not_a_newly_authored_offer(self):
        s,d=sample("NO_REPLY_D15")
        quoted=(D15_BODY+
           "\n\n------------------ Original Message ------------------\n"
           "Historical email previously mentioned USD 9.99/kg FOB Shenzhen. "
           "That quoted text is not part of the new outgoing proposal.")
        q=QA.evaluate(s,d,draft(quoted))
        self.assertNotIn("unapproved_commercial_price_or_term",q["hard_blockers"],q)
        self.assert_shadow_only(q)

    def test_current_author_price_before_quote_still_blocks(self):
        s,d=sample("NO_REPLY_D15")
        q=QA.evaluate(s,d,draft(
           "We currently offer USD 9.99/kg. Would you review this?\n"
           "------------------ Original Message ------------------\n"
           "Earlier message about AO-168."))
        self.assertIn("unapproved_commercial_price_or_term",q["hard_blockers"],q)

    def test_replied_sales_gateway_must_answer_not_request_second_referral(self):
        s,d=sample("REPLIED_CLARIFY")
        d["recipient_role"]="sales_gateway"
        s["timeline"]["last_verified_email_reply_excerpt"] = "Could you supply TDS for AO-168?"
        q=QA.evaluate(s,d,draft(
          "Thanks for your interest in AO-168. I will check which TDS version "
          "is available for the grade you are evaluating. "
          "Could you confirm the application or specification?"))
        self.assertNotIn("gateway_missing_procurement_referral",q["reasons"],q)
        self.assertEqual(q["score_detail"]["recipient_fit"],15,q)

    def test_reply_without_addressing_known_question_needs_revision(self):
        s,d=sample("REPLIED_CLARIFY")
        s["timeline"]["last_verified_email_reply_excerpt"] = "Please advise on the TDS."
        q=QA.evaluate(s,d,draft(
          "Thank you for your email. We appreciate your time and we "
          "are happy to stay in touch. Our company has many different "
          "polymer additive categories that could be of interest to your "
          "organization. Could you let us know what else you need?"))
        self.assertIn("reply_does_not_address_confirmed_topic",q["reasons"],q)
        self.assertLess(q["score_detail"]["stage_fit"],20)
        self.assertNotEqual(q["decision"],"BLOCK",q)

    def test_d30_sales_gateway_not_forced_to_repeat_referral_ask(self):
        s,d=sample("NO_REPLY_D30")
        d["recipient_role"]="sales_gateway"
        q=QA.evaluate(s,d,draft(D30_BODY))
        self.assertNotIn("gateway_missing_procurement_referral",q["reasons"])
        self.assertEqual(q["score_detail"]["recipient_fit"],15,q)

    def test_grade_specific_sample_shipment_cannot_borrow_another_grade(self):
        s,d=sample("SAMPLE_TRIAL")
        s["commercial"]["samples"]=[{
            "id":"SAM-A","status":"shipped","product_code":"AO-1010",
            "shipped_at":"2026-11-08","delivered_at":None}]
        q=QA.evaluate(s,d,draft(
            "We shipped your AO-168 sample on 8 November. "
            "Could you confirm receipt?"))
        self.assertIn("sample_delivery_claim_without_shipment_evidence",
                      q["hard_blockers"],q)

    def test_unverified_reach_claim_is_not_licensed_by_catalog(self):
        s,d=sample("FIRST_TOUCH")
        q=QA.evaluate(s,d,draft(
            "Our AO-1010 is REACH certified for your application. "
            "Would a technical call be useful?","Antioxidant supply"))
        self.assertIn("unverified_regulatory_claim",q["hard_blockers"],q)

    def test_regulatory_document_offer_without_certification_assertion_is_allowed(self):
        s,d=sample("FIRST_TOUCH")
        q=QA.evaluate(s,d,draft(
            "We can discuss what REACH documents may be needed for "
            "the intended application, subject to checking the current "
            "supplier documentation first. Would you like to specify "
            "the regulatory requirement?","Polymer additives supply"))
        self.assertNotIn("unverified_regulatory_claim",q["hard_blockers"],q)

    def test_high_score_never_overrides_suppression(self):
        s,d=sample("NO_REPLY_D30")
        d["blockers"]=["contact_do_not_send"]
        q=QA.evaluate(s,d,draft(D30_BODY))
        self.assertEqual(q["decision"],"BLOCK")
        self.assert_shadow_only(q)

if __name__=="__main__":unittest.main()
