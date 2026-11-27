"""S6 CRM followup/reply bridge: original state, answer and thread preserved."""
import os,json
from unittest.mock import patch
from test_ai_writing_three_layer_s1 import S1Contracts
import ai_writing_correspondence_adapter as CORRESP

class S6Correspondence(S1Contracts):
    def mode(self,lane,mode):
        return patch.dict(os.environ,{
            "AI_WRITING_PIPELINE_MODES":json.dumps({lane:mode}),
            "AI_WRITING_CANARY_OWNERS":"usr_alex",
            "AI_WRITING_CANARY_CUSTOMERS":"CUS-X"},clear=False)
    def followup(self,trace=None,func=None):
        seen=[]
        def provider(data):
            seen.append(data)
            return func(data) if func else {
                "suggested_subject":"A different generic title",
                "suggested_body":(
                    "Following our previous note, we can offer MCA for your "
                    "engineering compound work. Would you like updated details?"),
                "confidence":0.91,"focus_products":["MCA"],"risk_flags":[]}
        out=CORRESP.generate(self.c,"CUS-X","CON-X",
            {"existing_thread":{"message_id":"<test-sent-id>"}},
            lane="followup",legacy_provider=provider,
            thread_subject="Re: MCA supply discussion",trace=trace)
        return out,seen
    def test_default_legacy_one_provider_call(self):
        with self.mode("followup","legacy"):
            trace={};out,seen=self.followup(trace)
        self.assertEqual(trace["three_layer_mode"],"legacy")
        self.assertEqual(len(seen),1)
        self.assertEqual(out["suggested_subject"],"A different generic title")
    def test_v3_research_first_with_empty_body_is_valid_non_draft(self):
        with self.mode('followup','canary'):
            trace={}
            out,seen=self.followup(trace,func=lambda _: {
                'followup_decision':'research_first',
                'decision_reason':'Multiple unanswered referrals; independently verify a buyer',
                'suggested_subject':'Re: MCA supply discussion',
                'suggested_body':'','risk_flags':[]})
        self.assertEqual(len(seen),1)
        self.assertEqual(out['followup_decision'],'research_first')
        self.assertEqual(out['suggested_body'],'')
        self.assertEqual(trace.get('three_layer_no_draft_decision'),'research_first')

    def test_v3_empty_send_candidate_remains_structural_failure(self):
        with self.mode('followup','canary'):
            with self.assertRaisesRegex(ValueError,'Provider did not return draft body'):
                self.followup(func=lambda _: {
                    'followup_decision':'send_candidate',
                    'suggested_subject':'Re: MCA supply discussion',
                    'suggested_body':'','risk_flags':[]})

    def test_shadow_no_extra_provider_or_db_write(self):
        with self.mode("followup","shadow"):
            before=self.c.total_changes
            trace={};out,seen=self.followup(trace)
            self.assertEqual(self.c.total_changes,before)
        self.assertEqual(len(seen),1)
        self.assertEqual(len(trace["three_layer_context_hash"]),64)
    def test_canary_preserves_subject_and_commercial_flags(self):
        with self.mode("followup","canary"):
            trace={};out,seen=self.followup(trace)
        self.assertEqual(out["suggested_subject"],"Re: MCA supply discussion")
        self.assertEqual(out["focus_products"],["MCA"])
        self.assertEqual(out["confidence"],0.91)
        self.assertIn("seller_catalogue",seen[0])
        self.assertIn("commercial_context_hash",seen[0])
    def test_canary_followup_legacy_narrow_list_not_a_grade_blacklist(self):
        with self.mode("followup","canary"):
            request={}
            def provider(payload):
                request.update(payload)
                return {
                    "suggested_subject":"Re: MCA supply discussion",
                    "suggested_body":"We can offer AO-168 for polymer processing.",
                    "focus_products":["AO-168"],"risk_flags":[]}
            out=CORRESP.generate(
                self.c,"CUS-X","CON-X",
                {"allowed_products":[{"code":"MCA"}]},lane="followup",
                legacy_provider=provider,
                thread_subject="Re: MCA supply discussion")
        self.assertEqual({x["code"] for x in request["allowed_products"]},
                         {"MCA","AO-168"})
        self.assertEqual(request["historical_focused_products"],
                         [{"code":"MCA"}])
        self.assertEqual(out["focus_products"],["AO-168"])

    def test_quote_followup_verified_human_sender_not_overwritten(self):
        with self.mode("followup","canary"):
            observed={}
            def provider(payload):
                observed.update(payload)
                return {"suggested_subject":"Re: MCA supply discussion",
                        "suggested_body":"We can discuss MCA supply.",
                        "focus_products":["MCA"],"risk_flags":[]}
            CORRESP.generate(
                self.c,"CUS-X","CON-X",
                {"sender":{"name":"Iris Sun","email":"iris@lanjingchemical.com"},
                 "sender_identity":{"name":"Iris Sun",
                                    "email":"iris@lanjingchemical.com"}},
                lane="followup",legacy_provider=provider,
                thread_subject="Re: MCA supply discussion")
        self.assertEqual(observed["sender"]["email"],"iris@lanjingchemical.com")
        self.assertEqual(observed["sender_identity"]["name"],"Iris Sun")

    def test_canary_reply_preserves_analysis_fields(self):
        with self.mode("reply","canary"):
            captured=[]
            def provider(data):
                captured.append(data)
                return {"intent":"询价","requested_products":[{"code":"MCA"}],
                  "blocking_questions":[],
                  "reply_subject":"Re: Original PBT inquiry",
                  "reply_body":("Thanks for asking about our flame-retardant "
                    "grades. I can discuss a relevant supply option."),
                  "risk_flags":[],"confidence":0.88}
            out=CORRESP.generate(self.c,"CUS-X","CON-X",{},
                lane="reply",analysis=True,legacy_provider=provider,
                thread_subject="Re: Original PBT inquiry")
        self.assertEqual(out["reply_subject"],"Re: Original PBT inquiry")
        self.assertEqual(out["intent"],"询价")
        self.assertEqual(len(captured),1)
        self.assertEqual(len(out["requested_products"]),1)
    def test_reply_pending_clarification_unchanged(self):
        with self.mode("reply","canary"):
            data={"intent":"询价","blocking_questions":[
                    {"question":"What quantity?","why_required":"Pricing"}],
                  "reply_body":"","reply_subject":""}
            out=CORRESP.generate(self.c,"CUS-X","CON-X",{},
                lane="reply",analysis=True,
                legacy_provider=lambda _:data)
        self.assertEqual(out,data)
        self.assertTrue(out["blocking_questions"])
    def test_canary_reply_input_keeps_latest_buyer_message_and_quote(self):
        with self.mode("reply","canary"):
            collected=[]
            def provider(req):
                collected.append(req)
                return {
                    "reply_subject":"Re: Original PBT inquiry",
                    "reply_body":"Thank you for the inquiry. We can discuss MCA.",
                    "requested_products":[{"code":"MCA"}],
                    "risk_flags":[]}
            original={
                "inbound":{"id":"IN-1","body_text":
                    "Please quote MCA 1000 kg for PBT and confirm lead time.",
                    "message_id":"<buyer-original>"},
                "thread_context":{"matched_outbound":{
                    "smtp_message_id":"<seller-original>"}},
                "business_state":{"quotes":[{
                    "product_code":"MCA","price":1.7,
                    "currency":"USD","incoterm":"CIF"}]},
                "luoke_business_context":{
                    "customer_copy_policy":{"mandatory":True}},
            }
            CORRESP.generate(self.c,"CUS-X","CON-X",original,
                lane="reply",analysis=True,legacy_provider=provider,
                thread_subject="Re: Original PBT inquiry")
        self.assertEqual(len(collected),1)
        req=collected[0]
        self.assertEqual(req["model_input_lane"],"reply")
        self.assertEqual(req["inbound"]["message_id"],"<buyer-original>")
        self.assertEqual(req["thread_context"]["matched_outbound"]
                         ["smtp_message_id"],"<seller-original>")
        self.assertEqual(req["business_state"]["quotes"][0]["price"],1.7)

    def test_unverified_manufacturing_claim_denied(self):
        with self.mode("followup","canary"):
            with self.assertRaises(ValueError):
                self.followup(func=lambda _:{
                  "suggested_subject":"Re: MCA supply discussion",
                  "suggested_body":"Our factory manufactures MCA.",
                  "focus_products":["MCA"],"risk_flags":[]})
if __name__=='__main__':
    import unittest;unittest.main()
