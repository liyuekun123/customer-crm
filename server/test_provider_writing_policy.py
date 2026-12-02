"""Schema and prompt contracts; no real clients or model calls."""
import unittest
import io
import json
import sqlite3
from unittest.mock import patch
import email_ai_provider as AIP
import provider_writing_policy as POLICY
import email_ai_service as SERVICE


class WritingPolicyTests(unittest.TestCase):
    def test_reply_keeps_decision_internal_and_still_blocks_refusal(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE customers(id,excluded,merged_into,status);
            INSERT INTO customers VALUES('fake',0,NULL,'已回复');
            CREATE TABLE contacts(email,is_do_not_send,verify_result);
            CREATE TABLE events(bounce_addr);
        """)
        raw = {"intent":"其他", "suggested_reply_body":"Thank you for confirming.",
               "research":{"writing_decision":{"objective":"内部决策标记"}}}
        inbound = {"customer_id":"fake", "from_addr":"buyer@example.invalid", "subject":"Update"}
        with patch.object(SERVICE.LBC, "validate_customer_facing_text", return_value=[]):
            result = SERVICE._normalize(conn, inbound, {}, raw)
            self.assertEqual(result["provider_research"], raw["research"])
            self.assertNotIn("内部决策标记", result["reply_body"])
            self.assertEqual(result["risk_flags"], [])
            raw["intent"] = "拒绝"
            stopped = SERVICE._normalize(conn, inbound, {}, raw)
            self.assertIn("customer_refusal_no_auto_draft", stopped["risk_flags"])

    def test_http_receives_same_policy_and_keeps_decision_in_audit(self):
        decision = {k: ([] if v["type"] == "array" else "synthetic")
                    for k, v in POLICY.decision_schema()["properties"].items()}
        result = {"research": {"writing_decision": decision}}
        def request(req):
            payload = json.loads(req.data)
            self.assertIn("OWNER SALES WRITING POLICY", payload["writing_decision_instructions"])
            self.assertIn("writing_decision", payload["research_output_schema"]["required"])
            self.assertNotIn("max 2 codes", payload["first_touch_quality_rules"])
            return io.BytesIO(json.dumps(result).encode())
        with (patch.object(AIP, "active_profile", return_value=None),
              patch.object(AIP, "MODE", "http"),
              patch.object(AIP, "HTTP_URL", "http://127.0.0.1:9999/synthetic"),
              patch.object(AIP, "require_provider_enabled"),
              patch.object(AIP, "_require_customer_copy_policy"),
              patch.object(AIP.PUP, "require_task"),
              patch.object(AIP, "_load_routed_skills", return_value=("", [])),
              patch.object(AIP, "_persist_provider_call_audit", return_value=True),
              patch.object(AIP.urllib.request, "urlopen", side_effect=request)):
            out = AIP._http_request("generate_initial_outreach_v1", "synthetic", {})
        self.assertEqual(out["_provider_audit"]["research"]["writing_decision"], decision)

    def test_all_email_paths_require_internal_decision(self):
        for task in POLICY.EMAIL_TASKS:
            schema = AIP._codex_schema(task)
            research = schema["properties"]["research"]
            self.assertIn("writing_decision", research["required"])
            decision = research["properties"]["writing_decision"]
            self.assertEqual(decision["required"],
                             ["objective","selected_products",
                              "evidence_basis","actual_risks"])
            prompt=POLICY.instructions(task)
            self.assertIn("no mandatory",prompt.lower())
            self.assertIn("commercially minded",prompt)
            self.assertIn("SOLE AUTHORITY",prompt)
            self.assertIn("low-effort",prompt)
            self.assertIn("cold outreach",prompt)
            self.assertIn("internal",prompt.lower())
            self.assertIn("No extra planning call",prompt)
            self.assertIn("warm, fluent",prompt)
            self.assertIn("being truthful does not require",prompt.lower())

    def test_gateway_referral_value_shared_across_email_tasks(self):
        for task in POLICY.EMAIL_TASKS:
            prompt=POLICY.instructions(task)
            self.assertIn("mailbox handler",prompt)
            self.assertIn("if forwarded unchanged",prompt)
            self.assertIn("even if the shortlist is empty",prompt)
            self.assertIn("same-model-call semantic self-check",prompt)
            self.assertIn("rather than repeating a referral",prompt)
            self.assertIn("never use",prompt)
            self.assertIn("prohibited recipient routes",prompt)
            self.assertIn("no mandatory word count, SKU count",prompt)

    def test_final_copy_checks_identity_signature_and_commercial_offer(self):
        for task in POLICY.EMAIL_TASKS:
            prompt=POLICY.instructions(task)
            for term in ("all buyer and seller names in subject, greeting and body",
                         "Never carry over a different company",
                         "website navigation title",
                         "do not invite the reader to disregard the email",
                         "Do not repeat the sender's",
                         "not new keyword, length or SKU-count gates"):
                self.assertIn(term,prompt)

    def test_salutation_policy_shared_by_all_email_stages(self):
        for task in POLICY.EMAIL_TASKS:
            prompt=POLICY.instructions(task)
            self.assertIn("reliable evidence associates a recorded personal name",prompt)
            self.assertIn("prefer a concise company-team greeting",prompt)
            self.assertIn("do not force a Team greeting",prompt)
            self.assertIn("a natural Hello, or Hi, is entirely acceptable",prompt)
            self.assertIn("suitable department greeting",prompt)
            self.assertIn("Never guess names from email prefixes",prompt)
            self.assertIn("MX/QEV delivery evidence does not establish personal identity",prompt)
            self.assertIn("not\napproval or transport rules",prompt)
    def test_sales_identity_is_buyer_centered_not_compliance_narrator(self):
        for task in POLICY.EMAIL_TASKS:
            prompt=POLICY.instructions(task)
            self.assertIn("capable",prompt)
            self.assertIn("export salesperson",prompt)
            self.assertIn("real reason to connect",prompt)
            self.assertIn("why should the buyer reply",prompt.lower())
            self.assertIn("don't always begin",prompt.lower())
            self.assertIn("not an AI reviewer",prompt)
            self.assertIn("actual_risks",prompt)
            self.assertIn("Human approval",prompt)
            self.assertNotIn("guaranteed 100%",prompt)
        # The policy is not a hardcoded template nor a keyword-based
        # send/approval gate; it is carried only as model input.
        self.assertEqual(len(POLICY.decision_schema()["required"]),4)

    def test_sales_v6_positioning_and_order_progression_on_all_email_paths(self):
        import luoke_business_context as LBC
        for task in POLICY.EMAIL_TASKS:
            with self.subTest(task=task):
                prompt=POLICY.instructions(task)
                self.assertIn("SPECIALIST POLYMER-ADDITIVES SUPPLIER",prompt)
                self.assertIn("Do not proactively label",prompt)
                self.assertIn("never claim OR IMPLY owned plants",prompt)
                self.assertIn("answer YES truthfully",prompt)
                self.assertIn("Manufacturer identities/origins",prompt)
                self.assertIn("Cold first touch",prompt)
                self.assertIn("Active interest",prompt)
                self.assertIn("Inquiry/quotation",prompt)
                self.assertIn("Sample/negotiation",prompt)
                self.assertIn("No premature",prompt)
                self.assertIn("Never invent price",prompt)
                self.assertIn("not merely that the text is correct",prompt)
        self.assertTrue(LBC._LANJING_COMPANY["manufacturer_status"]==
                        "not_a_factory_or_manufacturer")
        products=[{"code":"AO-168","name":"AO-168"}]
        with patch.object(LBC,"PUBLIC_BRAND","lanjing"):
            self.assertEqual(LBC.validate_customer_facing_text(
                "We supply AO-168 for polymer processing.",
                task_allowed_products=[],sellable_products=products),[])
            self.assertIn("supplier_manufacturer_claim",
                LBC.validate_customer_facing_text(
                    "Our factory manufactures AO-168.",
                    task_allowed_products=[],sellable_products=products))

    def test_whatsapp_and_linkedin_sales_conversion_without_factory_claim(self):
        import luoke_business_context as LBC
        with patch.object(LBC,"PUBLIC_BRAND","lanjing"):
            for task in ("generate_opportunity_whatsapp_v1",
                         "generate_bounce_recovery_whatsapp_v1",
                         "generate_linkedin_outreach_v1"):
                brief=AIP.commercial_posture_guardrail(task)
                self.assertIn("specialist supplier",brief)
                self.assertIn("answer honestly",brief)
                self.assertIn("moves toward a clear requirement or RFQ",brief)
                self.assertIn("premature purchase pressure",brief)
                self.assertIn("Never auto-send",brief)

    def test_unverified_third_party_distributor_identity_not_a_cold_claim(self):
        for task in POLICY.EMAIL_TASKS:
            prompt=POLICY.instructions(task)
            self.assertIn("directory might contain a similar business name",prompt)
            self.assertIn("omit that relationship assertion",prompt)
            self.assertIn("do NOT burden the",prompt)

    def test_ai_self_edits_weak_subject_in_same_call_not_static_fallback(self):
        for task in POLICY.EMAIL_TASKS:
            prompt=POLICY.instructions(task)
            self.assertIn("REWRITE THAT PARTICULAR SUBJECT",prompt)
            self.assertIn("model call",prompt)
            self.assertIn("buyer",prompt.lower())
            self.assertIn("PRESERVE the verified existing subject",prompt)
            self.assertIn("Never pose as a buyer",prompt)
        self.assertEqual(POLICY.decision_schema()["required"],
                         ["objective","selected_products",
                          "evidence_basis","actual_risks"])

    def test_value_led_commercial_identity_across_all_email_provider_tasks(self):
        import luoke_business_context as LBC
        with patch.object(LBC,"PUBLIC_BRAND","lanjing"):
            for task in POLICY.EMAIL_TASKS:
                hint=POLICY.instructions(task)
                safety=AIP.commercial_posture_guardrail(task)
                self.assertIn("sources",hint)
                self.assertIn("supplies",hint)
                self.assertIn("not a prescribed line",hint)
                self.assertIn("owner",hint.lower())
                # The old commercial guard remains available for non-email
                # tasks; it is no longer duplicated inside email prompts.
                self.assertTrue("factory" in safety.lower()
                                or "manufacturer" in safety.lower())
        self.assertEqual(LBC._LANJING_COMPANY["positioning"],
                         "Specialist supplier of polymer additives")
        self.assertEqual(LBC._LANJING_COMPANY["manufacturer_status"],
                         "not_a_factory_or_manufacturer")

    def test_email_model_context_has_one_voice_without_mutating_source(self):
        source={"luoke_business_context":{
            "customer_copy_policy":{"mandatory":True,
                "writing_rules":["legacy rigid wording template"],
                "prewrite_questions":["legacy extra questions"],
                "quote_rules":["do not invent price"]},
            "expert_routing":{"required_sequence":["old style process"],
                              "technical_expert_required_for_this_call":False},
            "product_policy":{"sellable_product_catalog":[{"code":"AO-168"}]},
        },"prospect":{"company_name":"Synthetic Masterbatch Inc."}}
        filtered=AIP._single_owner_voice_context(
            "generate_initial_outreach_v1",source)
        self.assertTrue(filtered["luoke_business_context"]
                        ["customer_copy_policy"]["mandatory"])
        self.assertNotIn("writing_rules",filtered["luoke_business_context"]
                         ["customer_copy_policy"])
        self.assertEqual(filtered["luoke_business_context"]
                         ["customer_copy_policy"]["quote_rules"],
                         ["do not invent price"])
        self.assertEqual(filtered["luoke_business_context"]
                         ["product_policy"]["sellable_product_catalog"][0]["code"],
                         "AO-168")
        self.assertIn("writing_rules",source["luoke_business_context"]
                      ["customer_copy_policy"])
        self.assertNotIn("required_sequence",filtered["luoke_business_context"]
                         ["expert_routing"])
        self.assertIs(AIP._single_owner_voice_context(
            "generate_linkedin_outreach_v1",source),source)

    def test_classification_and_non_email_schema_unchanged(self):
        for task in ("classify_inbound_inquiry_v1", "generate_linkedin_outreach_v1"):
            import polymer_application_knowledge as K
            self.assertEqual(POLICY.instructions(task), K.instructions(task))
            self.assertNotIn("OWNER SALES WRITING POLICY",POLICY.instructions(task))
            research = AIP._codex_schema(task)["properties"].get("research", {})
            self.assertNotIn("writing_decision", research.get("properties", {}))

    def test_first_touch_supplier_introduction_does_not_volunteer_trade_model(self):
        import first_touch_commercial_writing as COMMERCIAL
        hint=COMMERCIAL.brief({"name":None},recipient_grade_verified=False)
        text=hint["truthful_value_options"]
        self.assertIn("NOT a selling phrase",text)
        self.assertIn("do NOT use a fixed template",text)
        for task in POLICY.EMAIL_TASKS:
            prompt=POLICY.instructions(task)
            self.assertIn("AS THE VERIFIED EMPLOYEE SENDER",prompt)
            self.assertIn("Do NOT explain 'sourcing from manufacturers in China'",prompt)
            self.assertIn("answer YES truthfully",prompt)


if __name__ == "__main__":
    unittest.main()
