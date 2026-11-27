"""S2: single cross-system writer with injectable model, no SMTP/CRM."""
import unittest
from dataclasses import replace
import ai_commercial_contracts as C
import ai_sales_draft_service as W
from test_ai_writing_three_layer_s1 import S1Contracts

class S2Writer(S1Contracts):
    def test_first_touch_blank_guidance_uses_full_seller_catalog(self):
        c=self.context();seen=[]
        def provider(req):
            seen.append(req)
            return {"suggested_subject":"Flame retardant supply for compounding",
                "suggested_body":"For your PA/PBT compounding operations, "
                                 "we can offer MCA and other flame-retardant grades. "
                                 "Are you reviewing any FR requirements?",
                "focus_products":["MCA"],
                "research":{"writing_decision":{"objective":"start FR sourcing discussion",
                    "selected_products":["MCA"],"evidence_basis":["CARD-X"],
                    "actual_risks":[]}}}
        d=W.write(c,provider=provider)
        self.assertEqual(d.context_hash,c.context_hash)
        self.assertIn('MCA',[x["code"] for x in seen[0]['seller_catalogue']])
        self.assertEqual(seen[0]["owner_guidance"],"")
        self.assertEqual(d.selected_products,["MCA"])
        self.assertEqual(d.writing_decision["evidence_basis"],["CARD-X"])
        self.assertTrue(seen[0]["human_approval_required"])
    def test_full_seller_catalog_is_the_compatibility_authority_not_shortlist(self):
        c=self.context()
        c=replace(c,seller_offer_candidates=[{"code":"MCA"}],context_hash="")
        seen=[]
        draft=W.write(c,provider=lambda payload:(
            seen.append(payload) or {
                "suggested_subject":"AO-168 supply for polymer processing",
                "suggested_body":"We can supply AO-168 for polymer processing.",
                "focus_products":["AO-168"]}))
        self.assertEqual(len(seen),1)
        self.assertEqual([x["code"] for x in seen[0]["seller_offer_candidates"]],
                         ["MCA"])
        self.assertEqual({x["code"] for x in seen[0]["allowed_products"]},
                         {"AO-168","MCA"})
        self.assertEqual(
            [x["code"] for x in seen[0]["allowed_products"]],
            [x["code"] for x in seen[0]["seller_catalogue"]])
        self.assertTrue(all(set(x)=={"code"} for x in seen[0]["allowed_products"]))
        self.assertTrue(seen[0]["product_selection_policy"]
                        ["recommendations_are_ranked_nonexclusive"])
        self.assertEqual(draft.selected_products,["AO-168"])

    def test_no_candidates_still_allows_genuine_supplier_grade(self):
        c=replace(self.context(),seller_offer_candidates=[],context_hash="")
        payload=W.provider_payload(c)
        self.assertFalse(payload["seller_offer_candidates"])
        self.assertEqual(len(payload["allowed_products"]),2)
        d=W.write(c,provider=lambda req:{
            "suggested_subject":"AO-168 sourcing for polymer processing",
            "suggested_body":"We can offer AO-168 supply from China.",
            "focus_products":["AO-168"]})
        self.assertEqual(d.selected_products,["AO-168"])

    def test_other_system_consumes_json_contract(self):
        d=W.write(self.context().to_dict(),provider=lambda req:{
            "suggested_subject":"Polymer additives",
            "suggested_body":"We offer additive sourcing solutions."})
        self.assertEqual(d.schema_version,C.DRAFT_VERSION)
    def test_followup_preserves_frozen_thread_subject(self):
        c=self.context(stage='followup')
        c=replace(c,stage_requirements={**c.stage_requirements,
                   "thread_subject":"Re: Polymer additives for PA/PBT"},
                   context_hash="")
        d=W.write(c,provider=lambda req:{
              "suggested_subject":"A generic new title",
              "suggested_body":"We can review suitable supply options."})
        self.assertEqual(d.subject,"Re: Polymer additives for PA/PBT")
    def test_reply_has_correct_objective(self):
        d=W.write(self.context(stage="reply"),provider=lambda req:{
          "suggested_subject":"Re: Customer RFQ",
          "suggested_reply":"Thank you for your inquiry. We can discuss specifications."})
        self.assertIn("answer the latest verified buyer request",
                      d.writing_decision["objective"])
    def test_first_touch_false_reply_title_is_rejected(self):
        with self.assertRaises(W.WriterError):
            W.write(self.context(),provider=lambda req:{
                "suggested_subject":"Re: Something never discussed",
                "suggested_body":"We supply MCA."})
    def test_tampered_contract_rejected(self):
        d=self.context().to_dict();d['seller_catalogue']=[]
        with self.assertRaises(W.WriterError):W.provider_payload(d)
    def test_provider_receipt_is_preserved_for_auditable_cross_system_draft(self):
        result=W.write(self.context(),provider=lambda req:{
            "suggested_subject":"MCA supply",
            "suggested_body":"We can supply MCA.",
            "_provider_audit":{"result_receipt_id":"receipt-synthetic-001"},
            "focus_products":["MCA"]})
        self.assertEqual(result.provider_receipt,"receipt-synthetic-001")

    def test_model_payload_does_not_override_authenticated_sender_identity(self):
        payload=W.provider_payload(self.context())
        self.assertEqual(payload["supplier_brand"],"Qingdao Lanjing Chemical")
        self.assertNotIn("sender",payload)
        self.assertTrue(payload["human_approval_required"])

    def test_no_provider_output_or_hidden_retry(self):
        seen=[]
        def provider(req):seen.append(1);return {}
        with self.assertRaises(W.WriterError):W.write(self.context(),provider=provider)
        self.assertEqual(len(seen),1)
    def test_buyer_interest_separate_from_seller_catalog(self):
        req=W.provider_payload(self.context())
        self.assertTrue(req["buyer_interest_signals"])
        self.assertTrue(req["seller_catalogue"])
        self.assertIn("do not claim buyer already purchases",
                      " ".join(req["constraints"]))
    def test_no_send_permission_contract(self):
        d=W.write(self.context(),provider=lambda req:{
           "suggested_subject":"MCA supply","suggested_body":"We supply MCA."})
        self.assertFalse(any(k in d.to_dict()
              for k in ("send_at","approved_at","smtp_message_id")))
if __name__=='__main__':unittest.main()
