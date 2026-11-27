"""AI-assisted Lanjing retained first-touch only from bounded CRM facts."""
import unittest
from unittest.mock import Mock,patch
import lanjing_verified_research_outreach_service as S

FALLBACK=("Polymer sourcing | Lanjing Chemical",
          "Dear Team,\n\nI'm Alex Li from Qingdao Lanjing Chemical in China. "
          "May I ask who is responsible for purchasing polymer additives? "
          "We can share specifications if relevant.\n\nBest regards,")
COMPANY={"id":"CUS-TEST","name":"Synthetic Masterbatch","country":"Germany",
         "domain":"synthetic.test","customer_type":"masterbatch"}
CONTACT={"name":"Sarah","role_class":"采购","source":"LUOKE_SAVED_CONTACT:OLD-01"}
GOOD={
    "suggested_subject":"Polymer additives: sourcing introduction from Lanjing",
    "suggested_body":("Dear Sarah,\n\nI'm Alex Li from Qingdao Lanjing Chemical in China. "
      "I understand Synthetic Masterbatch works with masterbatch and polymer materials. "
      "Our team supplies antioxidants and UV stabilizers to industrial buyers, and I "
      "wanted to ask whether your purchasing team would be interested in reviewing "
      "a brief product catalogue for comparison. Could you let me know the best "
      "person to discuss sourcing options with?\n\nThank you."),
    "confidence":0.92,"focus_products":[],"risk_flags":[],
    "personalization_basis":["CRM customer_type=masterbatch"],
}

class RetainedProviderCopyTests(unittest.TestCase):
    def setUp(self):
        self.provider=patch.object(S.AIP,"provider_status",
            return_value={"callable":True,"mode":"codex"})
        self.policy=patch.object(S.LBC,"provider_context",
            return_value={"customer_copy_policy":{"mandatory":True}})
        self.provider.start();self.policy.start()
        self.addCleanup(self.provider.stop);self.addCleanup(self.policy.stop)

    def _run(self,reply):
        with patch.object(S.AIP,"generate_initial_outreach",return_value=reply) as p:
            output=S._ai_first_touch_copy(None,COMPANY,CONTACT,warm_context={
                "full_historical_relationship":{"historical_company":"LUOKE",
                      "explicit_customer_referral":{"known":False}}})
        return output,p

    def test_provider_draft_is_accepted_only_as_review_copy(self):
        out,p=self._run(GOOD)
        self.assertEqual(out[2],"ai_provider")
        context=p.call_args.args[0]
        self.assertEqual(context["company_id"],"LANJING")
        self.assertEqual(context["allowed_products"],[])
        self.assertEqual(context["product_matches"],[])
        self.assertEqual(context["business_relation_state"],"not_contacted")
        self.assertTrue(any("Human approval" in x for x in context["constraints"]))
        self.assertEqual(context["strategy"]["channel"],"email")

    def test_unsubstantiated_grade_or_company_relation_is_rejected(self):
        for payload in (
           {**GOOD,"suggested_body":GOOD["suggested_body"]+" AO-168"},
           {**GOOD,"suggested_body":GOOD["suggested_body"]+" Our factory manufactures"},
           {**GOOD,"suggested_body":GOOD["suggested_body"]+" Our Luoke relationship"},
           {**GOOD,"focus_products":["AO-168"]},
        ):
            with self.subTest(payload=str(payload)[-45:]):
                out,_=self._run(payload)
                self.assertEqual(out[2],"provider_copy_rejected")
                self.assertEqual(out[:2],(None,None))

    def test_low_self_confidence_is_advisory_not_rejection(self):
        payload={**GOOD,"confidence":0.5}
        details={}
        with patch.object(S.AIP,"generate_initial_outreach",return_value=payload):
            out=S._ai_first_touch_copy(None,COMPANY,CONTACT,
                warm_context={"full_historical_relationship":{
                    "historical_company":"LUOKE",
                    "explicit_customer_referral":{"known":False}}},
                rejection_info=details)
        self.assertEqual(out[2],"ai_provider")
        self.assertEqual(details.get("provider_low_self_confidence_advisory"),0.5)

    def test_low_evidence_first_touch_genuine_product_family_question_is_reviewable(self):
        """CUS-0247-like: no known purchasing role, application or grade demand."""
        draft={
            "suggested_subject":"Polymer additives sourcing introduction",
            "suggested_body":(
                "Dear Team,\n\nI'm Alex Li from Qingdao Lanjing Chemical in China. "
                "We supply antioxidants, UV absorbers, HALS light stabilizers "
                "and flame retardants for polymer applications. "
                "May I ask whether your company currently purchases any of these "
                "additives or would like to review our product list? "
                "If you are not responsible for purchasing, could you kindly "
                "forward this to the appropriate colleague? Thank you."
            ),
            "confidence":0.88,"focus_products":[],
            "risk_flags":[
                "缺少支持客户具体业务、应用或添加剂需求的一手来源摘录；现有 masterbatch 分类及历史内部匹配不足以形成有实质针对性的开发文案，应补充已核实证据后再创建正式草稿。"],
        }
        with patch.object(S.LBC,"provider_context",return_value={
            "customer_copy_policy":{"mandatory":True},
            "product_policy":{"sellable_product_catalog":[
                {"code":"AO-168","category":"抗氧剂"},
                {"code":"UV-P","category":"紫外线吸收剂"},
                {"code":"HALS-770","category":"受阻胺光稳定剂"},
                {"code":"BDP","category":"阻燃剂"}]}}),\
             patch.object(S.AIP,"generate_initial_outreach",return_value=draft) as called:
            details={}
            result=S._ai_first_touch_copy(None,{
                **COMPANY,"id":"CUS-0247","name":"Synthetic Masterbatch Company",
                "country":"Malaysia",
            },{"name":None,"role_class":None,"email":"buyer@synthetic.test"},
            warm_context={"full_historical_relationship":{
                "historical_company":"LUOKE","explicit_customer_referral":{"known":False}},
                "allowed_products":[]},rejection_info=details)
            ctx=called.call_args.args[0]
        self.assertEqual(result[2],"ai_provider")
        self.assertEqual(ctx["operating_product_families"],[
            "antioxidants","UV absorbers","HALS light stabilizers",
            "flame retardants"])
        self.assertTrue(ctx["strategy"]["gateway_mode"])
        self.assertEqual(len(details["advisory_risk_flags"]),1)

    def test_hard_risks_still_block_and_soft_alone_does_not(self):
        hard,soft=S._risk_review([
            "缺少采购需求一手证据",
            "客户明确要求停止联系，不得再发",
            "fabricated customer purchases"])
        self.assertEqual(len(soft),3)
        self.assertEqual(len(hard),0)

    def test_historical_internal_grade_match_is_not_customer_grade_demand(self):
        flagged={**GOOD,
            "suggested_body":GOOD["suggested_body"]+" We recommend AO-626.",
            "focus_products":["AO-626"],
        }
        with patch.object(S.AIP,"generate_initial_outreach",return_value=flagged):
            out=S._ai_first_touch_copy(None,COMPANY,CONTACT,warm_context={
                "full_historical_relationship":{
                    "historical_company":"LUOKE",
                    "explicit_customer_referral":{"known":False}},
                "allowed_products":[{"code":"AO-626"}],
                "product_matches":[{"code":"AO-626","basis":"historical_only"}],
            })
        self.assertEqual(out[2],"provider_copy_rejected")

    def test_short_category_intro_does_not_load_unneeded_technical_skill(self):
        import email_ai_provider as AIP
        ctx={
            "strategy":{"intro_product_categories_only":True,
                        "gateway_mode":True},
            "contact":{"role_class":None},
            "operating_product_families":[
                "antioxidants","UV absorbers","HALS light stabilizers"],
            "allowed_products":[],
        }
        names=AIP.skill_route("generate_initial_outreach_v1",ctx)["skills"]
        self.assertIn("foreign_trade_expert",names)
        self.assertIn("contact_research",names)
        self.assertNotIn("chemical_technical_expert",names)
        self.assertNotIn("tds_sds_branding",names)

    def test_provider_off_or_unavailable_uses_safe_template_without_call(self):
        with patch.object(S.AIP,"provider_status",
                          return_value={"callable":False,"mode":"codex"}),\
             patch.object(S.AIP,"generate_initial_outreach",
                          side_effect=AssertionError("must not call")):
            self.assertEqual(S._ai_first_touch_copy(None,COMPANY,CONTACT)[2],"provider_unavailable")

    def test_error_falls_back_without_outbound(self):
        with patch.object(S.AIP,"generate_initial_outreach",
                          side_effect=RuntimeError("provider busy")):
            out=S._ai_first_touch_copy(None,COMPANY,CONTACT,warm_context={
                "full_historical_relationship":{"historical_company":"LUOKE",
                     "explicit_customer_referral":{"known":False}}})
        self.assertEqual(out[:2],(None,None))
        self.assertEqual(out[2],"provider_error")

    def test_generic_mailbox_is_gateway_but_named_business_person_is_direct(self):
        with patch.object(S.AIP,"generate_initial_outreach",
                          return_value=GOOD) as p:
            S._ai_first_touch_copy(None,COMPANY,
                {"name":None,"email":"info@synthetic.test","role_class":"其他"},
                warm_context={"full_historical_relationship":{
                    "historical_company":"LUOKE",
                    "explicit_customer_referral":{"known":False}}})
            self.assertTrue(p.call_args.args[0]["strategy"]["gateway_mode"])
            S._ai_first_touch_copy(None,COMPANY,{**CONTACT,"role_class":"其他"},
                warm_context={"full_historical_relationship":{
                    "historical_company":"LUOKE",
                    "explicit_customer_referral":{"known":False}}})
            self.assertFalse(p.call_args.args[0]["strategy"]["gateway_mode"])

if __name__=="__main__":
    unittest.main()
