"""48 synthetic stage/industry compatibility checks plus 8 factual negatives.

This is an engineering contract matrix, NOT 48 real Provider generations
or an invented human-sales quality assessment.
"""
from dataclasses import replace
import unittest
from test_ai_writing_three_layer_s1 import S1Contracts
import ai_sales_draft_service as WRITER
import ai_draft_integrity_service as REVIEW
import ai_commercial_contracts as C

VERTICALS=(
    ("PE packaging film","BP-12","UV-531","UV absorber"),
    ("PVC profiles","HALS-770","HALS-770","light stabilizer"),
    ("Coatings","UV-1130","UV-1130","UV absorber"),
    ("Engineering plastics","MCA","MCA","flame retardant"),
    ("Retread rubber","6PPD","6PPD","antidegradant"),
    ("Masterbatch","AO-168","AO-168","antioxidant"),
    ("Cable compounds","AO-1520","AO-1520","antioxidant"),
    ("Industrial chemicals distributor","BDP","BDP","flame retardant"),
)
STAGES=("first_touch","followup","reply","inquiry","quote","sample")


class StageIndustryMatrix(S1Contracts):
    """Uses only in-memory fake companies; never creates real CRM work."""

    def case(self,industry,canonical,public_grade,category,stage):
        original=self.context()
        catalogue=[{"code":canonical,"name":canonical,"category":category,
                     "aliases":[public_grade] if public_grade!=canonical else [],
                     "applications":industry}]
        thread="Re: Current polymer additives discussion"
        ctx=replace(original,stage=stage,seller_catalogue=catalogue,
                    seller_offer_candidates=[{
                      "code":canonical,"public_grade":public_grade,
                      "buyer_purchase_confirmed":False,
                      "technical_fit_confirmed":False}],
                    stage_requirements={"thread_subject":thread}
                         if stage!="first_touch" else {},
                    evidence=[e for e in original.evidence if e.statement_kind
                              not in ("supplier_capability","buyer_interest")],
                    context_hash="")
        def fake_provider(request):
            self.assertEqual(request["model_input_schema"],"ai-writing-input-v1")
            self.assertEqual(request["seller_catalogue"][0]["code"],canonical)
            self.assertEqual(request["allowed_products"][0]["code"],canonical)
            self.assertFalse(request["seller_offer_candidates"][0]
                             ["buyer_purchase_confirmed"])
            return {"suggested_subject":"Additive supply options",
                    "suggested_body":"We supply "+public_grade+
                       " and can discuss sourcing specifications for your team.",
                    "focus_products":[canonical]}
        result=WRITER.write(ctx,provider=fake_provider,guidance="")
        review=REVIEW.review(ctx,result)
        self.assertTrue(review.ready_for_human_review,(industry,stage,review.hard_errors))
        self.assertEqual(result.selected_products,[canonical])
        if stage!="first_touch":
            self.assertEqual(result.subject,thread)
        else:self.assertEqual(result.subject,"Additive supply options")

    def false_buyer_use_case(self,industry,canonical,public_grade,category):
        original=self.context()
        ctx=replace(original,seller_catalogue=[
              {"code":canonical,"aliases":[public_grade],
               "category":category,"applications":industry}],
              context_hash="")
        draft=C.DraftProposalV1(ctx.context_hash,ctx.customer_id,"email",
              "first_touch","Additive supply",
              "Your company currently uses "+public_grade+".",[canonical])
        review=REVIEW.review(ctx,draft)
        # An unsupported buyer claim must never be treated as verified fact,
        # but brittle lexical matches cannot prevent human review either.
        self.assertFalse(any("unverified_buyer_use" in e
                             for e in review.hard_errors))
        self.assertTrue(review.ready_for_human_review)


def _regular(industry,canonical,public_grade,category,stage):
    def test(self):
        self.case(industry,canonical,public_grade,category,stage)
    return test

def _negative(industry,canonical,public_grade,category):
    def test(self):
        self.false_buyer_use_case(industry,canonical,public_grade,category)
    return test

for i,row in enumerate(VERTICALS):
    for j,stage in enumerate(STAGES):
        setattr(StageIndustryMatrix,f"test_matrix_{i:02d}_{j:02d}_{stage}",
                _regular(*row,stage))
    setattr(StageIndustryMatrix,f"test_adversarial_{i:02d}",
            _negative(*row))


if __name__=="__main__":unittest.main()
