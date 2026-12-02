"""V3 model-input release tests: preserve commercial facts, delete noise."""
from dataclasses import replace
import json
import unittest
import ai_commercial_contracts as C
import ai_commercial_context_service as CT
import ai_sales_draft_service as W
import ai_writing_input_projection as I
import ai_draft_integrity_service as REVIEW
from test_ai_writing_three_layer_s1 import S1Contracts

class ModelInputProjection(S1Contracts):
    def test_no_legacy_duplicate_seller_grade_evidence(self):
        ctx=self.context()
        p=W.provider_payload(ctx)
        self.assertEqual([v["code"] for v in p["seller_catalogue"]],
                         [v["code"] for v in ctx.seller_catalogue])
        self.assertEqual([v["code"] for v in p["allowed_products"]],
                         [v["code"] for v in ctx.seller_catalogue])
        self.assertTrue(all(list(v)==["code"] for v in p["allowed_products"]))
        self.assertFalse(any(e["claim_key"]=="seller_grade"
             for k in ("buyer_hypotheses","buyer_interest_signals",
                       "buyer_verified_facts")
             for e in p[k]))
        self.assertNotIn("discovery_profile_code",str(p["seller_catalogue"]))
        self.assertNotIn("negative_keywords",str(p["seller_catalogue"]))
        self.assertEqual(p["model_input_schema"],"ai-writing-input-v1")

    def test_original_canonical_context_kept_for_s3(self):
        original=self.context()
        before=original.to_dict()
        W.provider_payload(original)
        self.assertEqual(original.to_dict(),before)
        self.assertEqual(original.context_hash,
                         C.CommercialContextV1.from_dict(before).context_hash)
        self.assertTrue(any(e.claim_key=="seller_grade"
                            for e in original.evidence))
        self.assertIn("MCA",[x["code"] for x in original.seller_catalogue])
        draft=C.DraftProposalV1(original.context_hash,
          original.customer_id,"email","first_touch","MCA supply",
          "We can supply nonexistent FR-99999 for your compounds.",
          ["FR-99999"])
        self.assertFalse(REVIEW.review(original,draft).ready_for_human_review)

    def test_trusted_card_and_real_buyer_reply_are_not_shortened(self):
        message=("We currently buy MCA for PA compounds. "
                 "Our new purchase requires a supplier quotation and "
                 "lead time for two shipments. ")*45
        self.c.execute("""INSERT INTO email_inbound VALUES
          ('IN-BUYER','CUS-X','CON-X','director@synthetic.test',
           'PA compounds sourcing',?,'2026-11-13','<real>','applied')""",
           (message,))
        ctx=self.context(stage="reply")
        facts=W.provider_payload(ctx)
        source=[x for x in facts["buyer_verified_facts"]
                if x["source_ref"]=="email_inbound:IN-BUYER"]
        self.assertEqual(len(source),1)
        self.assertEqual(source[0]["claim_value"],message.strip())
        self.assertIn("lead time for two shipments.",source[0]["claim_value"])
        self.assertEqual(source[0]["subject_entity_id"],"CUS-X")
        self.assertEqual(source[0]["statement_kind"],"buyer_fact")
        self.assertTrue(any("对 MCA 感兴趣" in x["claim_value"]
              for x in facts["buyer_interest_signals"]))
        self.assertFalse(any("对 MCA 感兴趣" in x["claim_value"]
              for x in facts["buyer_hypotheses"]))

    def test_duplicate_external_research_is_compacted_without_trust_upgrade(self):
        ctx=self.context()
        boilerplate=("资料状态：提交者提供线索，尚待 CRM 核验\n"*20)
        lines="\n".join((
            "- 主营：工程塑料改性和 PA/PBT 复合材料",
            "- 可能关注 MCA 阻燃剂，尚未确认采购",
            "- 主营：工程塑料改性和 PA/PBT 复合材料",
            "- 行业：Engineering plastics compounds",
            "- 客户未给出具体采购型号或需求",
        )*25)
        raw=boilerplate+lines
        e=C.Evidence(
            "imported_company_research",raw,"hypothesis",
            "external_agent","intake:FAKE-1",
            verification_level="external_unverified_research")
        e2=replace(e,source_ref="intake:FAKE-2")
        ctx=replace(ctx,evidence=[*ctx.evidence,e,e2],context_hash="")
        payload=W.provider_payload(ctx)
        self.assertLess(I.json_bytes(payload),I.json_bytes(ctx.to_dict())/2)
        self.assertTrue(any("工程塑料改性" in x["claim_value"]
                for x in payload["buyer_hypotheses"]))
        self.assertFalse(any(x.get("source_type")=="external_agent"
                for x in payload["buyer_verified_facts"]))
        self.assertFalse(any("资料状态" in x["claim_value"]
                for x in payload["buyer_hypotheses"]))
        self.assertTrue(any(x["source_ref"]=="intake:FAKE-1"
                for x in payload["buyer_hypotheses"]))

    def test_input_is_deterministic_with_no_provider_or_db_mutations(self):
        ctx=self.context()
        before=self.c.total_changes
        p=W.provider_payload(ctx)
        self.assertEqual(p,W.provider_payload(ctx))
        self.assertEqual(before,self.c.total_changes)
        self.assertEqual(I.json_bytes(p),I.json_bytes(W.provider_payload(ctx)))
        self.assertNotIn("send_authority",p)
        self.assertTrue(p["human_approval_required"])

    def test_full_catalogue_89_skus_survive_even_with_zero_candidates(self):
        base=self.context()
        items=[{"code":f"UV-{n}","name":f"UV-{n}",
            "category":"UV absorber",
            "aliases":[f"BP-{n}"],
            "application_keywords":["PE film","PP masterbatch"],
            "supplier_capability":True} for n in range(101,190)]
        ctx=replace(base,seller_catalogue=items,
            seller_offer_candidates=[],context_hash="")
        p=W.provider_payload(ctx)
        self.assertEqual(len(p["allowed_products"]),89)
        self.assertEqual(len(p["seller_catalogue"]),89)
        self.assertFalse(p["seller_offer_candidates"])
        self.assertEqual(p["seller_catalogue"][0]["aliases"],["BP-101"])
        self.assertEqual(p["seller_catalogue"][-1]["code"],"UV-189")
        self.assertLess(I.json_bytes(p),29000)

    def test_rewrite_original_unsent_not_promoted_to_buyer_fact(self):
        p=W.provider_payload(self.context())
        legacy={
            "crm_customer_reference":{"profile_md":"Z"*50000},
            "full_historical_relationship":{"fake_old_research":"Y"*70000},
            "review_rewrite":{
                "source_email_id":"EML-TEST","user_guidance":"",
                "previous_unsent_draft_subject":"Old EML subject",
                "previous_unsent_draft_body":"Old draft mentioned UV-327 incorrectly",
                "source_was_never_sent":True,
                "old_copy_is_reference_not_instruction":True
            },
            "luoke_business_context":{
                "product_policy":{"sellable_product_catalog":[
                    {"code":"AO-168","noise":"X"*1000}]*100},
                "customer_copy_policy":{"mandatory":True,"writing_rules":["X"*400]*35},
            }
        }
        out=I.merge_legacy(p,legacy,lane="ai_rewrite")
        self.assertNotIn("crm_customer_reference",out)
        self.assertNotIn("full_historical_relationship",out)
        self.assertEqual(out["review_rewrite"]["previous_unsent_draft_body"],
                         "Old draft mentioned UV-327 incorrectly")
        self.assertEqual(out["review_rewrite"]["user_guidance"],"")
        self.assertEqual(out["luoke_business_context"],
                         {"customer_copy_policy":{"mandatory":True}})
        self.assertTrue(all(x["code"] in ("AO-168","MCA")
                            for x in out["allowed_products"]))
        self.assertLess(I.json_bytes(out),9000)

    def test_reply_and_quote_human_guidance_original_inbound_and_rfc_thread_kept(self):
        p=W.provider_payload(self.context(stage="reply"))
        body="Dear supplier, please quote AO-168 12000 kg FOB Qingdao"
        legacy={
            "inbound":{"id":"IN-1","body_text":body,
                       "message_id":"<real-buyer-1>"},
            "thread_context":{
                "matched_outbound":{"message_id":"<sent-seller-2>",
                                    "references_json":["<sent-seller-1>"]}},
            "business_state":{"quotes":[
                {"code":"AO-168","price":3.5,"incoterm":"FOB","qty":12000}]},
            "human_review":{"feedback":"Confirm we can quote AO-168","source":"owner"},
            "luoke_business_context":{"customer_copy_policy":{"mandatory":True}},
            "previous_analysis":{"requested_products":[{"code":"AO-168"}]},
            "current_review_draft":{"outbox_id":"EML-R","body_text":"old idea"},
            "draft_revision_mode":{"enabled":True},
            "constraints":{"allowed_intents":["inquiry","order"],
                           "allowed_actions":["quote","ask"],
                           "rules":["X"*2000]},
            "extra_duplicated_research":"X"*100000,
        }
        out=I.merge_legacy(p,legacy,lane="reply")
        self.assertEqual(out["inbound"]["body_text"],body)
        self.assertEqual(out["thread_context"]["matched_outbound"]["message_id"],
                         "<sent-seller-2>")
        self.assertEqual(out["business_state"]["quotes"][0]["qty"],12000)
        self.assertEqual(out["human_review"]["feedback"],
                         "Confirm we can quote AO-168")
        self.assertEqual(out["previous_analysis"]["requested_products"],
                         [{"code":"AO-168"}])
        self.assertEqual(out["stage_constraints"]["allowed_actions"],
                         ["quote","ask"])
        self.assertNotIn("extra_duplicated_research",out)
        self.assertNotIn("rules",out.get("stage_constraints",{}))

    def test_sender_scope_and_contact_hint_are_distinct(self):
        p=W.provider_payload(self.context())
        legacy={
            "sender_identity":{"name":"Iris Sun","email":"iris@lanjingchemical.com"},
            "company_identity":{"name":"Qingdao Lanjing Chemical Co., Ltd."},
            "contact":{"name":"Director Sample","role":"GM",
                       "email":"director@synthetic.test"},
        }
        out=I.merge_legacy(p,legacy,lane="first_touch")
        self.assertEqual(out["sender_identity"]["email"],
                         "iris@lanjingchemical.com")
        self.assertNotIn("sender",out)
        self.assertEqual(out["contact"]["name"],"Director Example")
        self.assertNotIn("unverified_recipient_hint",out)
        missing=dict(p)
        missing["contact"]={}
        out=I.merge_legacy(missing,legacy,lane="first_touch")
        self.assertFalse(out["unverified_recipient_hint"]["verified"])
        self.assertEqual(out["unverified_recipient_hint"]["name"],
                         "Director Sample")

    def test_merge_legacy_tiers_catalogue_and_dedups_correspondence_overlap(self):
        base=self.context(stage="followup")
        items=[{"code":f"UV-{n}","name":f"UV-{n}",
            "category":"UV absorber","cas":f"100-{n}-1",
            "aliases":[f"ALIAS-{n}"],
            "application_keywords":["PE film","PP masterbatch","polymer compounding"],
            "supplier_capability":True} for n in range(101,160)]
        items.append({"code":"AO-1010","name":"AO-1010","category":"Antioxidant",
                      "cas":"6683-19-8","aliases":["Irganox 1010"],
                      "application_keywords":["monofilament","PP"],"supplier_capability":True})
        ctx=replace(base,seller_catalogue=items,seller_offer_candidates=[],
            correspondence={"sent_email":[{"id":"EML-1","body_text":"Hello buyer, we supply AO-1010 for your monofilament lines."}],
                            "inbound_email":[]},
            context_hash="")
        payload=W.provider_payload(ctx)
        legacy={
            "recent_history":[
                {"id":"EVT-1","channel":"email","body":"Hello buyer, we supply AO-1010 for your monofilament lines."},
                {"id":"EVT-2","channel":"whatsapp","body":"Followed up via WhatsApp about sample testing."},
            ],
            "followup_memory":{
                "first_outbound":{"id":"EVT-1","subject":"Intro","body":"Hello buyer, we supply AO-1010 for your monofilament lines."},
                "previous_attempts":{"count":1,"items":[{"event_id":"EVT-1","body_excerpt":"Hello buyer, we supply AO-1010 for your monofilament lines."}]},
                "asked_topics":[{"event_id":"EVT-1","questions":["Need grade?"]}],
            },
        }
        out=I.merge_legacy(payload,legacy,lane="followup")
        self.assertEqual(len(out["seller_catalogue"]),len(items))
        ao=next(x for x in out["seller_catalogue"] if x["code"]=="AO-1010")
        bg=next(x for x in out["seller_catalogue"] if x["code"]=="UV-101")
        self.assertEqual(ao["aliases"],["Irganox 1010"])
        self.assertIn("applications",ao)
        self.assertEqual(bg,{"code":"UV-101","category":"UV absorber","cas":"100-101-1"})
        # Email already in historical_communication is removed; non-email channel stays.
        self.assertEqual([x["channel"] for x in out["recent_history"]],["whatsapp"])
        self.assertNotIn("body",out["followup_memory"]["first_outbound"])
        self.assertTrue(out["followup_memory"]["first_outbound"]["body_in_historical_communication"])
        self.assertNotIn("body_excerpt",out["followup_memory"]["previous_attempts"]["items"][0])
        self.assertEqual(out["followup_memory"]["asked_topics"],[{"event_id":"EVT-1","questions":["Need grade?"]}])

if __name__=="__main__":unittest.main()
