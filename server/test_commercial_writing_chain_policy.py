"""Offline end-to-end-ish sales-role policy tests: no live provider or customers."""
import unittest
import json
from unittest.mock import patch

import email_ai_provider as AIP
import email_ai_service as REPLY
import email_followup_service as FUP
import first_touch_subject_policy as TITLES
import initial_outreach_ai as FIRST
import lanjing_initial_outreach_service as COPY
import lanjing_personal_continuity as HISTORY


class CommercialWritingPolicyTests(unittest.TestCase):
    def test_real_inbound_subject_overrides_new_ai_reply_title(self):
        self.assertEqual(
            REPLY._reply_subject(
                "New polymer additive supply opportunities",
                "Re: RFQ for HALS and UV absorbers",
                verified_thread=True),
            "Re: RFQ for HALS and UV absorbers")
        self.assertEqual(
            REPLY._reply_subject("Different offer",
                                 "Customer quotation inquiry",
                                 verified_thread=True),
            "Re: Customer quotation inquiry")
        self.assertEqual(
            REPLY._reply_subject("New fresh supplier subject",None),
            "Re: New fresh supplier subject")

    def test_http_provider_receives_same_supplier_role_policy(self):
        class FakeResponse:
            def __enter__(self):return self
            def __exit__(self,*args):return False
            def read(self):return b'{"analysis":{"ok":true}}'
        captured=[]
        def fake_http(request):
            captured.append(json.loads(request.data.decode("utf-8")))
            return FakeResponse()
        import provider_context_monitor as CONTEXT
        with patch.object(AIP.LBC,"PUBLIC_BRAND","lanjing"),\
             patch.object(AIP,"MODE","http"),\
             patch.object(AIP,"HTTP_URL","http://127.0.0.1:18181/fake"),\
             patch.object(AIP,"HTTP_TOKEN",""),\
             patch.object(AIP,"require_provider_enabled"),\
             patch.object(AIP,"_require_customer_copy_policy"),\
             patch.object(AIP.PUP,"require_task"),\
             patch.object(AIP,"skill_route",return_value={"skill_display":[]}),\
             patch.object(AIP,"_load_routed_skills",return_value=("",[])),\
             patch.object(AIP,"_provider_audit_meta",return_value={}),\
             patch.object(AIP,"_finish_provider_audit",side_effect=lambda d,*a,**kw:d),\
             patch.object(AIP,"current_model",return_value="synthetic-model"),\
             patch.object(CONTEXT,"measure",return_value={}),\
             patch.object(AIP.urllib.request,"urlopen",side_effect=fake_http):
            result=AIP._http_request(
                "analyze_customer_reply_v1","fake-reply-prompt",{"company_id":"LANJING"})
        self.assertTrue(result["ok"])
        self.assertEqual(len(captured),1)
        self.assertEqual(captured[0]["commercial_writing_rules"],"")
        self.assertIn("SOLE AUTHORITY",
                      captured[0]["writing_decision_instructions"])
        self.assertIn("company actually make or distribute",
                      captured[0]["writing_decision_instructions"])
    def test_all_customer_facing_provider_tasks_receive_commercial_role(self):
        with patch.object(AIP.LBC,"PUBLIC_BRAND","lanjing"):
            for task in sorted(AIP._COMMERCIAL_WRITING_TASKS):
                with self.subTest(task=task):
                    safety=AIP.commercial_posture_guardrail(task).lower()
                    self.assertIn("supplier",safety)
                    self.assertTrue("manufacturer" in safety or "factory" in safety)
                    self.assertTrue("approval" in safety or "approve" in safety)
            self.assertEqual(AIP.commercial_posture_guardrail(
                "classify_prospect_relevance_v1"),"")
        with patch.object(AIP.LBC,"PUBLIC_BRAND","luoke"):
            self.assertEqual(AIP.commercial_posture_guardrail(
                "analyze_customer_reply_v1"),"")

    def test_first_touch_buyer_wording_is_rejected_not_rewritten_in_body(self):
        for sentence in (
            "We would like to purchase antioxidants for our plant.",
            "Please send us your quotation for HALS additives.",
            "We are looking for suppliers of UV absorber additives.",
            "I need to buy an antioxidant for our factory.",
        ):
            with self.subTest(sentence=sentence):
                self.assertEqual(TITLES.cold_supplier_body_errors(sentence),
                                 ["cold_email_written_as_buyer"])
                self.assertIn("cold_email_written_as_buyer",
                              COPY.copy_errors(
                                  "Polymer additive supply",
                                  "Hello, I am Alex from Qingdao Lanjing Chemical "
                                  "in China. "+sentence))
        for line in (
            "We supply antioxidants and UV absorbers for polymer applications.",
            "Are you currently sourcing antioxidants for your masterbatches?",
            "We can help you source additives from China.",
        ):
            self.assertEqual(TITLES.cold_supplier_body_errors(line),[])

    def test_another_cold_intro_ai_entrypoint_normalizes_subject_and_audits(self):
        provider_result={
            "suggested_subject":"Polymer additive sourcing enquiry",
            "suggested_body":(
                "Hello Sample Team, We are a China-based supplier of "
                "polymer additives. Could you connect me to the purchasing "
                "colleague if these families may be relevant?"),
            "suggested_message":"Hello Sample Team, we supply polymer additives.",
            "confidence":0.95,"focus_products":[],"risk_flags":[],
        }
        context={
            "allowed_products":[],
            "evidence":[{
                "type":"official_website_research",
                "source":"official first-party CRM research",
                "summary":"https://sample.example/products: UV masterbatch products",
            }],
            "strategy":{},"luoke_business_context":{},"legacy_knowledge":{},
        }
        with patch.object(FIRST.LBC,"PUBLIC_BRAND","lanjing"),\
             patch.object(FIRST.DATABASE,"DB_PATH","/tmp/synthetic_crm_subject_case.sqlite3"),\
             patch.object(FIRST.AIP,"provider_status",
                          return_value={"configured":True,"paused":False,
                                        "enabled":True,"mode":"codex"}),\
             patch.object(FIRST.AIP,"generate_initial_outreach",
                          return_value=provider_result),\
             patch.object(FIRST,"_all_known_codes",return_value=[]),\
             patch.object(FIRST.LBC,"validate_customer_facing_text",return_value=[]),\
             patch("multi_sales_email_policy.ai_sender_context",return_value=None):
            result=FIRST.generate(None,"PRO-TEST",{"id":"CUS-FAKE"},{},"email",True,
                                  prepared_context=context)
        self.assertTrue(result["ok"],result)
        self.assertEqual(result["subject"],
                         "Polymer additive supply for masterbatch applications")
        self.assertEqual(result["metadata"]["provider_subject_original"],
                         provider_result["suggested_subject"])

    def test_new_recipient_subject_corrected_but_existing_smtp_thread_preserved(self):
        proposed={
            "suggested_subject":"Re: Polymer additive sourcing enquiry",
            "suggested_body":"Hello, we can offer polymer additives from China.",
            "risk_flags":[],"focus_products":[],"confidence":0.96,
        }
        baseline={"latest_outbound":{
            "subject":"Polymer additive sourcing enquiry",
            "message_id":"<trusted-parent@sample.example>",
            "body":"Hello, prior legitimate message from China.",
        },"allowed_products":[],"task":{}}
        with patch.object(FUP.LBC,"PUBLIC_BRAND","lanjing"),\
             patch.object(FUP.LBC,"validate_customer_facing_text",return_value=[]):
            same=FUP._normalize(proposed,baseline)
            self.assertEqual(same["subject"],
                             "Re: Polymer additive sourcing enquiry")
            new=FUP._normalize(proposed,{
                **baseline,"task":{"task_type":"referral_followup"}})
            self.assertEqual(new["subject"],"Polymer additive supply")
            bounce=FUP._normalize(proposed,{
                **baseline,"task":{"action":"客户退信恢复更换联系人"}})
            self.assertEqual(bounce["subject"],new["subject"])
            self.assertFalse(any(x.startswith("Re:") for x in (new["subject"],bounce["subject"])))
            no_previous=FUP._normalize({
                **proposed,"suggested_subject":"Procurement enquiry for antioxidants"},
                {"allowed_products":[],"latest_outbound":None,"task":{}})
            self.assertEqual(no_previous["subject"],"Antioxidants supply")

    def test_legacy_4192_subject_preserved_after_4193_routing_migration(self):
        old="Polymer additive sourcing enquiry for FICTIONAL BUYER"
        proposed={"suggested_subject":"Re: "+old,
                  "suggested_body":"We supply polymer additives from China.",
                  "risk_flags":[],"focus_products":[],"confidence":0.97}
        base={"latest_outbound":{"subject":old,"message_id":"<old@fixture.example>",
                                 "body":"Prior safe message."},
              "allowed_products":[],"task":{}}
        with (patch.object(FUP.LBC,"PUBLIC_BRAND","lanjing"),
              patch.object(FUP.LBC,"validate_customer_facing_text",return_value=[])):
            in_thread=FUP._normalize(proposed,base)
            migrated=FUP._normalize(proposed,{
                **base,"fresh_thread_after_legacy":True})
            explicit_supplier=FUP._normalize({
                **proposed,"suggested_subject":"UV absorber supply for polymers"},
                {**base,"fresh_thread_after_legacy":True})
        self.assertEqual(in_thread["subject"],"Re: "+old)
        self.assertEqual(migrated["subject"],"Re: "+old)
        self.assertTrue(migrated["subject"].startswith("Re:"))
        # Existing parent wins over any new AI marketing subject.
        self.assertEqual(explicit_supplier["subject"],"Re: "+old)

    def test_historical_customer_cold_fallback_is_supplier_side(self):
        profile={"stage":"unknown","has_personal_relationship":False,
                 "recipient_replied":False}
        draft=HISTORY.copy_for_customer(profile,"",[])
        self.assertEqual(draft["subject"],
                         "Polymer additive supply | Qingdao Lanjing Chemical")
        self.assertIn("We supply polymer additives",draft["body"])


if __name__=="__main__":
    unittest.main()
