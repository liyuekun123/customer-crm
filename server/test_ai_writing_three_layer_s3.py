"""S3: independent hard factual vs read-only soft English review."""
import unittest
from dataclasses import replace
from test_ai_writing_three_layer_s1 import S1Contracts
import ai_draft_integrity_service as R
import ai_commercial_contracts as C

class S3Review(S1Contracts):
    def draft(self,ctx,subject="MCA supply for engineering compounds",
              body="We supply MCA for relevant engineering-plastics applications.",
              products=None):
        return C.DraftProposalV1(ctx.context_hash,ctx.customer_id,
            ctx.channel,ctx.stage,subject,body,products or ["MCA"])
    def test_genuine_seller_grade_is_reviewable_without_buyer_usage_proof(self):
        ctx=self.context()
        out=R.review(ctx,self.draft(ctx))
        self.assertTrue(out.ready_for_human_review)
        self.assertEqual(out.hard_errors,[])
        self.assertNotIn("approved",out.to_dict())
    def test_nonexistent_grade_rejected(self):
        ctx=self.context()
        out=R.review(ctx,self.draft(ctx,body="We supply AO-9999.",products=["AO-9999"]))
        self.assertIn("unknown_seller_grade:AO-9999",out.hard_errors)
    def test_buyer_use_wording_not_a_regex_hard_block(self):
        ctx=self.context()
        out=R.review(ctx,self.draft(ctx,
           body="Your company currently buys AO-168."))
        self.assertNotIn("unverified_buyer_use:AO-168",out.hard_errors)
        self.assertTrue(out.ready_for_human_review)
    def test_nonnumeric_mca_has_no_buyer_word_pattern_hard_block(self):
        c=self.context()
        claim="Your company currently uses MCA."
        self.assertNotIn("unverified_buyer_use:MCA",
                         R.review(c,self.draft(c,body=claim)).hard_errors)
        self.c.execute("""INSERT INTO email_inbound VALUES
          ('IN-MCA','CUS-X','CON-X','director@synthetic.test',
           'MCA formulation inquiry','We currently use MCA.',
           '2026-11-13','<mid>','matched')""")
        c=self.context()
        self.assertNotIn("unverified_buyer_use:MCA",
                      R.review(c,self.draft(c,body=claim)).hard_errors)

    def test_mention_in_buyer_email_does_not_prove_existing_procurement(self):
        self.c.execute("""INSERT INTO email_inbound VALUES
            ('IN-X','CUS-X','CON-X','director@synthetic.test','Re: Supply',
             'Could you provide AO-168 information?','2026-11-13',
             '<id>','matched')""")
        ctx=self.context(stage='first_touch')
        out=R.review(ctx,self.draft(ctx,body="Your company currently buys AO-168."))
        self.assertNotIn("unverified_buyer_use:AO-168",out.hard_errors)
    def test_false_plant_or_unverified_certification_rejected(self):
        ctx=self.context()
        for body in ("Our factory manufactures MCA.",
                     "AO-168 is REACH registered.",
                     "We guarantee UL94 V-0 performance."):
            with self.subTest(body=body):
                x=R.review(ctx,self.draft(ctx,body=body))
                self.assertTrue(x.hard_errors)
    def test_unverified_partner_directory_claim_is_material_fact_error(self):
        context=self.context()
        d=self.draft(context,body=(
            "With Synthetic Compounding listed in BrandExample's "
            "distributor network, we can discuss MCA supply."))
        result=R.review(context,d)
        self.assertIn("unverified_buyer_partner_affiliation",result.hard_errors)
        self.assertFalse(result.ready_for_human_review)

    def test_model_reported_entity_mismatch_is_visible_to_reviewer(self):
        context=self.context()
        d=C.DraftProposalV1(
            context_hash=context.context_hash,customer_id=context.customer_id,
            channel="email",stage="first_touch",
            subject="MCA supply for compounds",
            body=("With Synthetic Compounding listed in BrandExample's "
                  "distributor network, we can discuss MCA supply."),
            selected_products=["MCA"],
            writing_decision={"actual_risks":[
                "Official directory company legal entity relationship unverified"]})
        result=R.review(context,d)
        self.assertIn("unverified_buyer_partner_affiliation",result.hard_errors)
        self.assertIn("provider_reported_identity_or_affiliation_risk",
                      result.soft_advisories)

    def test_verified_relationship_with_other_brand_does_not_authorize_claim(self):
        context=self.context()
        source=C.Evidence(
            claim_key="verified_partner_relationship",
            claim_value="Synthetic Compounding is BrandOTHER's authorized distributor",
            statement_kind="buyer_fact",
            source_type="independently_verified_partner_directory",
            source_ref="https://brandother.test/network",
            verification_level="independently_verified",
            subject_entity_id="CUS-X")
        context=replace(context,evidence=[*context.evidence,source],
                        context_hash="")
        result=R.review(context,self.draft(context,body=(
            "With Synthetic Compounding listed in BrandExample's "
            "distributor network, we can discuss MCA supply.")))
        self.assertIn("unverified_buyer_partner_affiliation",
                      result.hard_errors)

    def test_wrong_customer_partner_proof_is_not_transferable(self):
        context=self.context()
        proof=C.Evidence(
            claim_key="verified_partner_relationship",
            claim_value="Synthetic Compounding is BrandExample's distributor",
            statement_kind="buyer_fact",
            source_type="independently_verified_partner_directory",
            source_ref="https://brandexample.test/network",
            verification_level="independently_verified",
            subject_entity_id="CUS-SOMEONE-ELSE")
        ctx=replace(context,evidence=[*context.evidence,proof],context_hash="")
        result=R.review(ctx,self.draft(ctx,body=(
            "With Synthetic Compounding listed in BrandExample's "
            "distributor network, we can discuss MCA.")))
        self.assertIn("unverified_buyer_partner_affiliation",result.hard_errors)

    def test_unverified_stock_or_immediate_dispatch_promise_blocked(self):
        ctx=self.context()
        result=R.review(ctx,self.draft(ctx,body=(
            "We have MCA in stock now and can ship immediately.")))
        self.assertIn("unverified_stock_or_delivery_commitment",result.hard_errors)

    def test_generic_supplier_intro_not_blocked_by_partner_fact_check(self):
        context=self.context()
        result=R.review(context,self.draft(context,body=(
            "We see a possible overlap with your industrial materials "
            "offering. We supply MCA and can discuss relevant grades.")))
        self.assertNotIn("unverified_buyer_partner_affiliation",
                         result.hard_errors)

    def test_independently_verified_partner_relationship_is_allowed(self):
        context=self.context()
        source=C.Evidence(
            claim_key="verified_partner_relationship",
            claim_value="Synthetic Compounding appears in BrandExample's "
                        "official distributor list",
            statement_kind="buyer_fact",
            source_type="independently_verified_partner_directory",
            source_ref="https://brandexample.test/directory",
            observed_at="2026-11-13",
            verification_level="independently_verified",
            subject_entity_id="CUS-X")
        context=replace(context,evidence=[*context.evidence,source],
                        context_hash="")
        result=R.review(context,self.draft(context,body=(
            "With Synthetic Compounding listed in BrandExample's "
            "distributor network, we can discuss MCA supply.")))
        self.assertNotIn("unverified_buyer_partner_affiliation",
                         result.hard_errors)

    def test_bland_subject_is_soft_not_hard(self):
        ctx=self.context()
        res=R.review(ctx,self.draft(ctx,subject="Lanjing introduction"))
        self.assertTrue(res.ready_for_human_review)
        self.assertIn("subject_generic_commercial_intro",res.soft_advisories)
    def test_multi_grade_and_questions_no_fixed_quota(self):
        ctx=self.context()
        res=R.review(ctx,self.draft(ctx,
          body="We supply MCA and AO-168. Are you considering engineering "
               "compound stability? Would you like an overview?",
          products=["MCA","AO-168"]))
        self.assertEqual(res.hard_errors,[])
    def test_hard_stop_and_no_delivery_authority(self):
        self.c.execute("UPDATE contacts SET is_do_not_send=1 WHERE id='CON-X'")
        ctx=self.context()
        res=R.review(ctx,self.draft(ctx))
        self.assertIn("recipient_do_not_contact",res.hard_errors)
        self.assertFalse(res.ready_for_human_review)
        self.assertNotIn("smtp",str(res.to_dict()).lower())
    def test_old_context_hash_cannot_be_reused(self):
        c=self.context()
        old=self.draft(c)
        new=replace(c,stage_requirements={**c.stage_requirements,"other":"updated"},
                    context_hash="")
        with self.assertRaises(R.ReviewError):R.review(new,old)
    def test_quote_without_authorized_quote_blocked(self):
        c=self.context(stage="quote")
        out=R.review(c,self.draft(c,subject="Re: AO-168 offer",
           body="We can offer AO-168 FOB Qingdao USD 2000."))
        self.assertIn("unverified_commercial_price",out.hard_errors)
    def test_quote_history_exact_amount_terms_are_references_not_new_approved_price(self):
        self.c.execute("""INSERT INTO quotes VALUES
           ('Q-X','CUS-X','AO-168',120,3.5,'USD','per kg','FOB',
            '2026-11-30','2026-11-13')""")
        c=self.context(stage="quote")
        correct=R.review(c,self.draft(c,subject="Re: AO-168 quote",
            body="Our previous AO-168 offer was FOB Qingdao USD 3.5 per kg."))
        self.assertNotIn("unverified_commercial_price",correct.hard_errors)
        self.assertIn("historical_quote_requires_current_owner_confirmation",
                      correct.soft_advisories)
        wrong=R.review(c,self.draft(c,subject="Re: AO-168 quote",
            body="Our AO-168 offer is FOB Qingdao USD 2.9 per kg."))
        self.assertIn("unverified_commercial_price",wrong.hard_errors)

    def test_old_quote_for_ao168_cannot_authorize_mca_at_same_price(self):
        self.c.execute("""INSERT INTO quotes VALUES
           ('Q-AO','CUS-X','AO-168',120,3.5,'USD','per kg','FOB',
            '2026-11-30','2026-11-13')""")
        c=self.context(stage="quote")
        out=R.review(c,self.draft(c,subject="Re: MCA price",
              body="Our prior MCA offer was FOB Qingdao USD 3.5 per kg."))
        self.assertIn("unverified_commercial_price",out.hard_errors)

    def test_certificate_for_different_sku_does_not_authorize_grade(self):
        c=self.context()
        other=C.Evidence(
            claim_key="verified_supplier_certificate",
            claim_value="AO-168 REACH registered and document validated",
            statement_kind="supplier_capability",
            source_type="verified_supplier_quality_document",
            source_ref="test-cert-ao168",
            verification_level="owner_verified_current",
            subject_entity_id="LANJING")
        c=replace(c,evidence=[*c.evidence,other],context_hash="")
        bad=R.review(c,self.draft(c,body="Our MCA is REACH registered."))
        self.assertIn("unsupported_regulatory_or_technical_performance",
                      bad.hard_errors)
        valid=R.review(c,self.draft(c,body="Our AO-168 is REACH registered."))
        self.assertNotIn("unsupported_regulatory_or_technical_performance",
                         valid.hard_errors)

    def test_other_grade_stock_confirmation_cannot_authorize_mca_stock(self):
        c=self.context()
        proof=C.Evidence(
            claim_key="verified_stock_availability",
            claim_value="AO-168 availability confirmed for shipping",
            statement_kind="supplier_capability",
            source_type="owner_confirmed_supply_commitment",
            source_ref="test-ao168-stock",
            verification_level="owner_verified_current",
            subject_entity_id="LANJING")
        c=replace(c,evidence=[*c.evidence,proof],context_hash="")
        result=R.review(c,self.draft(c,body="We have MCA in stock now."))
        self.assertIn("unverified_stock_or_delivery_commitment",
                      result.hard_errors)

    def test_unverified_ul94_performance_assertion_is_a_material_fact(self):
        c=self.context()
        for body in ("Our MCA meets UL94 V-0.",
                     "Our MCA achieves UL 94 V0.",
                     "We guarantee UL94 V-0 performance."):
            with self.subTest(body=body):
                self.assertIn("unsupported_regulatory_or_technical_performance",
                              R.review(c,self.draft(c,body=body)).hard_errors)

    def test_thread_mismatch_blocked(self):
        c=self.context(stage="reply")
        c=replace(c,stage_requirements={"thread_subject":"Re: Buyer enquiry"},
                  context_hash="")
        out=R.review(c,self.draft(c,subject="New sales subject"))
        self.assertIn("thread_subject_mismatch",out.hard_errors)
if __name__=='__main__':unittest.main()
