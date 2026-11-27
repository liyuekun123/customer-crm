"""V3 trusted reference index: one sales policy instead of legacy styles."""
import unittest
import ai_writing_prompt_sources as P
import provider_context_monitor as MON

class SkillPromptSources(unittest.TestCase):
    def setUp(self):
        self.manifests=[
            {"name":"luoke_crm_maintain",
             "display_name":"luoke-crm-maintain",
             "path":"/trusted/local/old-luoke/SKILL.md",
             "bytes":18000,
             "source_backed_sections":True,
             "source_sha256":"SYNTHETIC-HASH",
             "selected_sections":["product policy"]},
            {"name":"foreign_trade_expert",
             "display_name":"foreign-trade-chemical-sales-expert",
             "path":"/trusted/local/sales/SKILL.md",
             "bytes":5000,
             "source_backed_sections":True,
             "source_sha256":"SECOND-SYNTHETIC-HASH",
             "selected_sections":["sales"]}
        ]
        self.old=(
            "OLD instructions: always use 3 to 5 products, add referral, "
            "finish the email with two questions. "*300)
    def test_v3_uses_compact_sources_without_old_fixed_rules(self):
        context={"model_input_schema":"ai-writing-input-v1"}
        brief=P.for_model("generate_initial_outreach_v1",context,
                          self.old,self.manifests)
        self.assertLess(len(brief.encode()),1200)
        self.assertIn("luoke-crm-maintain",brief)
        self.assertIn("sole",brief)
        self.assertNotIn("always use 3 to 5",brief)
        self.assertNotIn("finish the email with two questions",brief)
        self.assertIn("/trusted/local/sales/SKILL.md",brief)
    def test_http_does_not_leak_local_file_paths(self):
        brief=P.for_model("generate_customer_followup_v1",
                          {"model_input_schema":"ai-writing-input-v1"},
                          self.old,self.manifests,transport="http")
        self.assertNotIn("/trusted/local",brief)
        self.assertIn("foreign-trade-chemical-sales-expert",brief)
    def test_legacy_and_non_email_routes_are_byte_for_byte_unchanged(self):
        context={"model_input_schema":"legacy"}
        for stage in ("generate_initial_outreach_v1",
                      "generate_customer_followup_v1",
                      "discover_procurement_contacts_v1"):
            self.assertEqual(P.for_model(stage,context,self.old,self.manifests),
                             self.old)
        v3={"model_input_schema":"ai-writing-input-v1"}
        self.assertEqual(P.for_model(
            "discover_procurement_contacts_v1",v3,self.old,self.manifests),
            self.old)
    def test_input_monitor_reports_actual_compact_skill_payload_bytes(self):
        short=P.for_model("generate_initial_outreach_v1",
            {"model_input_schema":"ai-writing-input-v1"},
            self.old,self.manifests)
        model={
            "model_input_schema":"ai-writing-input-v1",
            "commercial_objective":"supplier introduction",
            "supplier_brand":"Qingdao Lanjing Chemical",
            "customer_id":"CUS-SYNTHETIC",
            "contact":{"email":"director@synthetic.test"},
            "luoke_business_context":{"customer_copy_policy":{"mandatory":True}},
            "allowed_products":[{"code":"MCA"}]}
        out=MON.measure("generate_initial_outreach_v1",model,
            self.manifests,actual_input_bytes=19000,
            actual_skill_text_bytes=len(short.encode()))
        self.assertEqual(out["skill_excerpt_bytes"],len(short.encode()))
        self.assertNotIn("first_touch_strategy_missing",out["warnings"])
        self.assertNotIn("active_company_identity_missing",out["warnings"])
        self.assertTrue(out["skill_source_verified"])

if __name__=="__main__":unittest.main()
