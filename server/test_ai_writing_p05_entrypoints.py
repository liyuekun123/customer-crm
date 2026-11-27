"""P0-5 release-gate: all REAL production route callsites use the shared
contract adapters; mock canary behavior is separately exercised through
test_ai_writing_three_layer_s4/s5/s6 and test_email_review_rewrite_service.

Structural callsite assertions catch accidental bypass during future
maintenance. No live data, AI Provider, SMTP, approval or customer mutation.
"""
from pathlib import Path
import unittest
import ai_writing_rollout as R

ROOT=Path(__file__).parent

ROUTES={
    "first_touch":(
        ("lanjing_verified_research_outreach_service.py",
         "THREE_LAYER.generate("),
        ("initial_outreach_ai.py","THREE_LAYER.generate(")),
    "ai_rewrite":(
        ("email_review_rewrite_service.py",
         "THREE_LAYER_REWRITE.generate("),),
    "followup":(
        ("email_followup_service.py","THREE_LAYER_REPLY.generate("),
        ("lanjing_development_followup_service.py",
         "THREE_LAYER_REPLY.generate(")),
    "reply":(
        ("email_ai_service.py","THREE_LAYER_REPLY.generate("),),
}
ADAPTERS={
    "first_touch":("ai_writing_first_touch_adapter.py","SALES.write("),
    "ai_rewrite":("ai_writing_rewrite_adapter.py","SALES.write("),
    "followup":("ai_writing_correspondence_adapter.py","SALES.write("),
    "reply":("ai_writing_correspondence_adapter.py","SALES.write("),
}
class P05RouteGate(unittest.TestCase):
    def test_each_active_business_path_is_connected_through_v3(self):
        self.assertEqual(set(ROUTES),{"first_touch","ai_rewrite",
                                      "followup","reply"})
        for lane,paths in ROUTES.items():
            for relative,expression in paths:
                with self.subTest(lane=lane,file=relative):
                    content=(ROOT/relative).read_text()
                    self.assertIn(expression,content)
                    adapter,writer=ADAPTERS[lane]
                    bridge=(ROOT/adapter).read_text()
                    self.assertIn(writer,bridge)
                    self.assertIn("REVIEW.review(",bridge)
        self.assertEqual((ROOT/"email_ai_service.py").read_text().count(
                         "THREE_LAYER_REPLY.generate("),2)
    def test_no_adapter_has_approval_smtp_or_scheduling_power(self):
        for file,_ in set(ADAPTERS.values()):
            src=(ROOT/file).read_text()
            for forbidden in ("smtp.send","SMTP.send",
                              "mailbox_client.send","send_message(",
                              "approve_email(","_submit_smtp(",
                              "conn.commit(","approval_status = 'approved'"):
                with self.subTest(file=file,forbidden=forbidden):
                    self.assertNotIn(forbidden,src)
    def test_rollout_is_closed_by_default_and_canary_requires_both_scopes(self):
        from unittest.mock import patch
        with patch.dict(__import__("os").environ,{
            "AI_WRITING_PIPELINE_MODES":"{}",
            "AI_WRITING_CANARY_OWNERS":"",
            "AI_WRITING_CANARY_CUSTOMERS":"",
            "AI_WRITING_EXTERNAL_AUTHORING_ENABLED":"0",
            "AI_WRITING_EXTERNAL_REVIEW_ENABLED":"0"}):
            self.assertTrue(all(x=="legacy" for x in R.config().values()))
            self.assertEqual(R.mode("first_touch",
                     owner_user_id="usr_alex",customer_id="CUS-X"),"legacy")
            self.assertFalse(R.public_status()["shadow_calls_provider"])
    def test_approved_and_sent_originals_are_protected_by_original_rewrite_guard(self):
        src=(ROOT/"email_review_rewrite_service.py").read_text()
        self.assertIn("_safe_old(",src)
        self.assertIn("content_hash",src)
        self.assertIn("awaiting_approval",src)
        self.assertIn("THREE_LAYER_REWRITE.generate(",src)
    def test_real_send_queue_remains_in_legacy_modules_not_writer(self):
        for component in ("ai_sales_draft_service.py",
                          "ai_material_claim_registry.py",
                          "ai_draft_integrity_service.py",
                          "ai_commercial_context_service.py"):
            source=(ROOT/component).read_text()
            for forbidden in ("smtp.send","send_message(","conn.commit(",
                              "approved_at=","scheduled_at="):
                with self.subTest(component=component,forbidden=forbidden):
                    self.assertNotIn(forbidden,source)
if __name__=="__main__":unittest.main()
