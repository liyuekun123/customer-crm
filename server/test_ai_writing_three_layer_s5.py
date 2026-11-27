"""S5 rewrite rollout shares S2 writer without bypassing original EML transaction."""
import os,json
from unittest.mock import patch
from test_email_review_rewrite_service import ReviewRewriteTests

class S5Rewrite(ReviewRewriteTests):
    def mode(self,name):
        return patch.dict(os.environ,{
          "AI_WRITING_PIPELINE_MODES":json.dumps({"ai_rewrite":name}),
          "AI_WRITING_CANARY_OWNERS":"usr_alex",
          "AI_WRITING_CANARY_CUSTOMERS":self.cid},clear=False)
    def offer(self,ctx):
        return {
           "suggested_subject":"HALS-770 options for UV masterbatch products",
           "suggested_body":(
              "Dear Dana, Qingdao Lanjing Chemical can supply HALS-770 "
              "for relevant polymer applications. I'd be pleased to discuss "
              "your stabilizer range and any purchasing requirements."),
           "focus_products":["HALS-770"],"risk_flags":[]}
    def test_canary_blank_guidance_unapproved_and_old_archived(self):
        seen=[]
        with self.mode("canary"):
            result=self.rewrite(guidance="",provider=lambda data:(
                seen.append(data) or self.offer(data)))
        draft=self.draft(result["new_id"])
        original=self.draft(self.old)
        self.assertEqual(len(seen),1)
        self.assertIn("commercial_context_hash",seen[0])
        self.assertTrue(seen[0]["seller_catalogue"])
        self.assertEqual(draft["approval_status"],"awaiting_approval")
        self.assertIsNone(draft["scheduled_at"])
        self.assertIsNone(draft["sent_at"])
        self.assertEqual(original["status"],"cancelled")
        meta=json.loads(draft["ai_metadata_json"])
        self.assertEqual(meta["three_layer_diagnostic"]["three_layer_mode"],"canary")
        self.assertEqual(len(meta["three_layer_diagnostic"]["three_layer_context_hash"]),64)
    def test_canary_real_rewrite_adapter_drops_raw_research_not_original_draft(self):
        seen=[]
        with self.mode("canary"):
            result=self.rewrite(guidance="",provider=lambda req:(
                seen.append(req) or self.offer(req)))
        self.assertTrue(result["new_id"])
        self.assertEqual(len(seen),1)
        req=seen[0]
        self.assertEqual(req["model_input_lane"],"ai_rewrite")
        self.assertNotIn("crm_customer_reference",req)
        self.assertNotIn("full_historical_relationship",req)
        self.assertTrue(req["review_rewrite"]["source_was_never_sent"])
        self.assertTrue(req["review_rewrite"]["previous_unsent_draft_subject"])
        self.assertTrue(req["review_rewrite"]["previous_unsent_draft_body"])
        self.assertEqual({x["code"] for x in req["allowed_products"]},
                         {x["code"] for x in req["seller_catalogue"]})

    def test_shadow_one_provider_call_and_unmodified_legacy_prompt(self):
        seen=[]
        with self.mode("shadow"):
            result=self.rewrite(provider=lambda data:(
                seen.append(data) or self.offer(data)))
        self.assertEqual(len(seen),1)
        self.assertNotIn("commercial_context_hash",seen[0])
        meta=json.loads(self.draft(result["new_id"])["ai_metadata_json"])
        self.assertEqual(meta["three_layer_diagnostic"]["three_layer_mode"],"shadow")
    def test_canary_cannot_leak_fabricated_factory_claim(self):
        before=self.conn.execute("SELECT count(*) FROM email_outbox").fetchone()[0]
        with self.mode("canary"),self.assertRaises(Exception):
            self.rewrite(guidance="",provider=lambda data:{
                **self.offer(data),
                "suggested_body":"Our factory manufactures HALS-770."})
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM email_outbox").fetchone()[0],before)
        self.assertEqual(self.draft(self.old)["status"],"awaiting_approval")
    def test_canary_guard_old_content_hash_conflict(self):
        with self.mode("canary"),self.assertRaises(Exception):
            self.rewrite(expected_hash="incorrect-old-content-hash",provider=self.offer)
        self.assertEqual(self.draft(self.old)["status"],"awaiting_approval")
if __name__=="__main__":
    import unittest
    unittest.main()
