"""S4 dual first-touch entrypoint bridge and safe default-closed modes."""
import os
import unittest
from unittest.mock import patch
from test_ai_writing_three_layer_s1 import S1Contracts
import ai_writing_rollout as MODE
import ai_writing_first_touch_adapter as BRIDGE

class S4Rollout(S1Contracts):
    def legacy(self):
        return {"suggested_subject":"MCA supply for polymer compounds",
                "suggested_body":"We supply MCA for PA compounding.",
                "focus_products":["MCA"],"risk_flags":[]}
    def execute(self,trace=None,legacy=None):
        customer=dict(self.c.execute("SELECT * FROM customers WHERE id='CUS-X'").fetchone())
        contact=dict(self.c.execute("SELECT * FROM contacts WHERE id='CON-X'").fetchone())
        used=[]
        def provider(req):
            used.append(req)
            return self.legacy() if legacy is None else legacy(req)
        res=BRIDGE.generate(self.c,customer,contact,
             {"luoke_business_context":{"product_policy":{}},
              "as_of":"2026-11-13T10:00:00+08:00"},
             legacy_provider=provider,trace=trace)
        return res,used
    def test_completed_empty_provider_draft_records_review_not_outage(self):
        import ai_sales_draft_service as S
        with patch.dict(os.environ,{
            "AI_WRITING_PIPELINE_MODES":'{"first_touch":"canary"}',
            "AI_WRITING_CANARY_OWNERS":"usr_alex",
            "AI_WRITING_CANARY_CUSTOMERS":"CUS-X"},clear=False):
            trace={}
            with self.assertRaisesRegex(S.WriterError,"did not return draft body"):
                self.execute(trace,legacy=lambda req:{"suggested_subject":"","suggested_body":"",
                    "risk_flags":["company identity conflict"],"_provider_audit":{"result_receipt_id":"fixture"}})
        self.assertTrue(trace["three_layer_result_received"])
        self.assertFalse(trace["three_layer_result_has_body"])
        self.assertEqual(trace["three_layer_result_receipt"],"fixture")
        self.assertIn("company identity conflict",trace["provider_hard_risks"])
    def test_legacy_mode_default(self):
        with patch.dict(os.environ,{"AI_WRITING_PIPELINE_MODES":"{}"},clear=False):
            trace={};result,used=self.execute(trace)
        self.assertEqual(trace["three_layer_mode"],"legacy")
        self.assertEqual(len(used),1)
        self.assertFalse("commercial_context_hash" in used[0])
    def test_shadow_no_extra_call_no_db_writes(self):
        with patch.dict(os.environ,{"AI_WRITING_PIPELINE_MODES":'{"first_touch":"shadow"}'},clear=False):
            before=self.c.total_changes
            trace={};result,used=self.execute(trace)
            self.assertEqual(self.c.total_changes,before)
        self.assertEqual(trace["three_layer_mode"],"shadow")
        self.assertEqual(len(used),1)
        self.assertEqual(len(trace["three_layer_context_hash"]),64)
    def test_canary_closed_without_exact_owner_and_customer(self):
        config={"AI_WRITING_PIPELINE_MODES":'{"first_touch":"canary"}',
                "AI_WRITING_CANARY_OWNERS":"usr_alex",
                "AI_WRITING_CANARY_CUSTOMERS":""}
        with patch.dict(os.environ,config,clear=False):
            self.assertEqual(MODE.mode("first_touch",
              owner_user_id="usr_alex",customer_id="CUS-X"),"legacy")
        config["AI_WRITING_CANARY_CUSTOMERS"]="CUS-X"
        with patch.dict(os.environ,config,clear=False):
            self.assertEqual(MODE.mode("first_touch",
              owner_user_id="usr_iris",customer_id="CUS-X"),"legacy")
            self.assertEqual(MODE.mode("first_touch",
              owner_user_id="usr_alex",customer_id="CUS-X"),"canary")
    def test_canary_uses_v1_context_once_and_returns_legacy_shape(self):
        with patch.dict(os.environ,{
            "AI_WRITING_PIPELINE_MODES":'{"first_touch":"canary"}',
            "AI_WRITING_CANARY_OWNERS":"usr_alex",
            "AI_WRITING_CANARY_CUSTOMERS":"CUS-X"},clear=False):
            trace={};before=self.c.total_changes
            result,used=self.execute(trace)
        self.assertEqual(len(used),1)
        self.assertEqual(self.c.total_changes,before)
        self.assertEqual(result["suggested_subject"],
                         "MCA supply for polymer compounds")
        self.assertEqual(result["focus_products"],["MCA"])
        self.assertEqual(result["three_layer_contract_version"],"commercial-context-v1")
        self.assertEqual(trace["three_layer_hard_errors"],[])
        self.assertIn("seller_catalogue",used[0])
        self.assertEqual(used[0]["commercial_context_hash"],
                         trace["three_layer_context_hash"])
    def test_canary_narrow_legacy_offers_do_not_restrict_full_catalogue(self):
        with patch.dict(os.environ,{
            "AI_WRITING_PIPELINE_MODES":'{"first_touch":"canary"}',
            "AI_WRITING_CANARY_OWNERS":"usr_alex",
            "AI_WRITING_CANARY_CUSTOMERS":"CUS-X"},clear=False):
            def provider(request):
                self.assertEqual({x["code"] for x in request["allowed_products"]},
                                 {"MCA","AO-168"})
                self.assertEqual(
                    [x["code"] for x in request["allowed_products"]],
                    [x["code"] for x in request["seller_catalogue"]])
                self.assertTrue(all(set(x)=={"code"}
                                    for x in request["allowed_products"]))
                return {"suggested_subject":"AO-168 supply for compounds",
                        "suggested_body":"We can supply AO-168 to compounders.",
                        "focus_products":["AO-168"]}
            result,_=self.execute(legacy=provider)
        self.assertEqual(result["focus_products"],["AO-168"])

    def test_canary_provides_compact_model_payload_with_no_duplicate_research(self):
        with patch.dict(os.environ,{
            "AI_WRITING_PIPELINE_MODES":'{"first_touch":"canary"}',
            "AI_WRITING_CANARY_OWNERS":"usr_alex",
            "AI_WRITING_CANARY_CUSTOMERS":"CUS-X"},clear=False):
            trace={}
            captured=[]
            result,_=self.execute(trace,legacy=lambda data:(
                captured.append(data) or self.legacy()))
        self.assertEqual(len(captured),1)
        data=captured[0]
        self.assertEqual(data["model_input_lane"],"first_touch")
        self.assertEqual(data["model_input_schema"],"ai-writing-input-v1")
        self.assertEqual(len(data["allowed_products"]),2)
        self.assertNotIn("crm_customer_reference",data)
        self.assertNotIn("full_historical_relationship",data)
        self.assertLess(trace["three_layer_model_input_bytes"],16000)
        self.assertEqual(trace["three_layer_model_input_bytes"],
                         __import__("ai_writing_input_projection")
                         .json_bytes(data))
        self.assertEqual(result["focus_products"],["MCA"])

    def test_canary_false_manufacturer_claim_does_not_approve(self):
        with patch.dict(os.environ,{
            "AI_WRITING_PIPELINE_MODES":'{"first_touch":"canary"}',
            "AI_WRITING_CANARY_OWNERS":"usr_alex",
            "AI_WRITING_CANARY_CUSTOMERS":"CUS-X"},clear=False):
            with self.assertRaises(ValueError):
                self.execute(legacy=lambda req:{
                   **self.legacy(),"suggested_body":"Our factory manufactures MCA."})
    def test_context_projection_failure_keeps_legacy_for_precrm_prospect(self):
        customer={"id":"NO-CRM-YET","owner_user_id":"usr_alex"}
        trace={};used=[]
        with patch.dict(os.environ,{
            "AI_WRITING_PIPELINE_MODES":'{"first_touch":"canary"}',
            "AI_WRITING_CANARY_OWNERS":"usr_alex",
            "AI_WRITING_CANARY_CUSTOMERS":"NO-CRM-YET"},clear=False):
            out=BRIDGE.generate(self.c,customer,{"id":"CON-X"},
                 {"as_of":"2026-11-13"},legacy_provider=lambda req:(used.append(1) or self.legacy()),
                 trace=trace)
        self.assertEqual(len(used),1)
        self.assertEqual(trace["three_layer_fallback"],"unresolved_customer_context")
        self.assertEqual(out["focus_products"],["MCA"])
if __name__=="__main__":unittest.main()
