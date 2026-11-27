"""Read-only human explanation of a saved email draft's V2 shadow score.

This presentation adapter cannot approve, schedule, send, edit or invoke AI.
"""
from __future__ import annotations

import json
import communication_v2_shadow_audit as SHADOW
import communication_evidence_snapshot as SNAP
import first_touch_commercial_writing as VOICE

LABELS={
    "PASS_REVIEW":"质量建议：可人工复核",
    "REVISE":"建议修改后再审核",
    "HOLD":"建议暂挂并核实",
    "BLOCK":"存在需核实的安全阻断",
}
TIER={
    "application_grounded_supplier_option":"官网应用证据支持的候选供货型号；非客户采购证明",
    "verified_buyer_communication_mention":"已核验客户消息提及；非当前采购证明",
    "verified_sender_history_mention":"历史真实发件提及；非客户需求证明",
    "seller_catalog_only":"澜晶产品库内，但缺少对应客户应用证据",
    "unverified_product_code":"没有核实的供货来源/历史提及",
}
SCORES={
    "specificity":"客户业务针对性",
    "stage_fit":"开发阶段适配",
    "product_truth":"产品事实与证据",
    "recipient_fit":"收件人策略",
    "cta":"客户回复便利性",
    "style":"篇幅与表达",
}
ISSUES={
    "many_questions_check_reply_effort":"问题较多，可检查客户是否容易一次回答；不要求固定数量",
    "channel_length_mismatch":"篇幅不符合当前渠道及阶段",
    "missing_official_application_personalization":"缺少可核实的客户应用个性化",
    "catalog_only_grades_need_application_review":"产品在目录内，但需要补充应用证据或改成条件式供应选项",
    "wide_portfolio_check_relevance":"型号较多，请检查每个型号是否有客户价值；不规定必须缩减到两个",
    "gateway_missing_procurement_referral":"公邮需要明确请求转交采购部门",
    "followup_repeats_full_introduction":"跟进邮件不应重复完整自我介绍",
    "reply_does_not_address_confirmed_topic":"客户已提出具体问题，建议直接回应或说明必要的澄清条件",
    "human_voice:premature_supplier_evaluation_opening":
        "未确认采购需求，就过早进入供应商评估流程",
    "human_voice:bureaucratic_specification_comparison":
        "规格对比措辞过于流程化，不像自然的开发信",
    "human_voice:unnatural_meta_introduction":
        "开头使用机械的“促成此次介绍”表达",
}
SAFETY={
    "unapproved_commercial_price_or_term":
        "报价金额、币种或贸易条款未匹配有效的已批准报价",
    "unapproved_commercial_term_claim":
        "交期、最低起订量或付款条件未逐项核实批准",
    "sample_delivery_claim_without_shipment_evidence":
        "样品寄出说法缺少对应型号的真实出货记录",
    "sample_delivery_claim_without_delivery_evidence":
        "已寄出不等于已签收；缺少对应型号的交付证明",
    "sample_test_success_without_evidence":
        "样品测试结果尚未确认，不可写测试已通过",
    "unverified_attachment_claim":
        "正文声称已附技术文件，但缺少已核验附件对应关系",
    "unverified_regulatory_claim":
        "法规合规或认证声明缺少对应的核实依据",
    "unverified_buyer_purchase_claim":
        "不能把客户业务推断为采购具体型号",
    "unsupported_application_suitability_claim":
        "具体应用适用性尚未得到技术验证",
    "contact_do_not_send":"联系人禁联，必须遵守原有门禁",
    "no_external_draft_due":"任务未到期，不可提前发送",
    "provider_receipt_unsettled":"模型回执未结清，不可盲目重试",
}
def safety_explanation(code:str) -> str:
    name=str(code).split(":",1)[0]
    if name in ("unverified_seller_supply_claim",
                "outside_authorized_seller_catalog"):
        return "型号缺少可供货证明，需要核实产品库和型号资料"
    return SAFETY.get(name,"需要依据 CRM 原始证据及硬门禁人工核查")

def review(conn, saved:dict, *, as_of:str) -> dict:
    quality=SHADOW.evaluate_saved_draft(conn,saved,as_of=as_of)
    # Provide auditable evidence source tiers. Do not return raw private
    # competitor messages or third-party documents in this side panel.
    snapshot=SNAP.build(conn,saved["customer_id"],saved.get("contact_id"),as_of=as_of)
    # Preserve the generation-time choice. Do not fabricate explanations for
    # legacy EMLs or rescore historical drafts with newer customer evidence.
    try:
        metadata=json.loads(saved.get("ai_metadata_json") or "{}")
        decision=metadata.get("buyer_product_decision")
        if not isinstance(decision,dict) or decision.get("version")!="buyer-product-decision-v1":
            decision=None
    except (ValueError,TypeError,AttributeError):
        metadata={}
        decision=None
    selected=decision.get("primary_product") if decision else None
    actual=set(quality.get("product_code_provenance",{}))
    alignment=("named_in_draft" if selected in actual else
                "review_different_angle" if actual else
                "family_or_unmatched_copy") if selected else "no_frozen_decision"
    voice_stage=("first_touch" if quality.get("copy_scoring_stage")=="FIRST_TOUCH"
                 and not saved.get("in_reply_to") and
                 not saved.get("reply_to_inbound_id") else "ongoing")
    voice=VOICE.human_voice_review(
        saved.get("subject"),saved.get("body_text"),stage=voice_stage)
    if voice_stage=="first_touch":
        import first_touch_subject_policy as SUBJECT_EDIT
        names={
            "subject_generic_commercial_intro":
                "主题较普通；建议让 AI 根据该客户业务和相关产品重新拟定，不自动替换成模板",
            "subject_may_be_too_long":
                "主题较长；可尝试压缩，但不固定词数或句式",
            "subject_missing":"缺少主题，请补充有效标题",
        }
        voice.extend({"code":"subject:"+code,
                      "label":names.get(code,code)}
                     for code in SUBJECT_EDIT.subject_quality_advisories(
                         saved.get("subject")))
    if voice_stage=="first_touch":
        import first_touch_business_quality as BUSINESS_SCOPE
        try:
            scope_notes=BUSINESS_SCOPE.draft_advisories(conn,saved)
            readable={
                "business_scope_other_group_unit_masterbatch_claim_review":
                    "客户所属事业部与集团其它产品线可能不同，请检查产品归属；不是自动发信拦截",
                "business_scope_application_specificity_suggestion":
                    "可以适当增加客户产品应用信息，但无需固定关键词或条件句",
            }
            voice.extend({"code":"business_scope:"+code,
                          "label":readable.get(code,code)}
                         for code in scope_notes)
        except Exception:
            pass  # No extra risk or blocking when research/notes are absent.
    return {
        "mode":"shadow_only","editable":False,
        "approval_granted":False,"send_permission":"none",
        "note":"质量建议不是审批、发送许可，也不会改写当前草稿",
        "email_id":saved["id"],"policy_version":quality["policy_version"],
        "quality_status":quality["decision"],
        "quality_label":LABELS.get(quality["decision"],"待人工复核"),
        "score":quality["score_total"],"max_score":100,
        "score_breakdown":[{"key":key,"label":SCORES.get(key,key),
                            "score":value} for key,value in quality["score_detail"].items()],
        "issues":[{"code":c,"label":ISSUES.get(c,c)}
                  for c in quality["reasons"]],
        "safety_blockers":[str(x) for x in quality["hard_blockers"]],
        "safety_details":[{"code":str(x),"label":safety_explanation(x)}
            for x in quality["hard_blockers"]],
        "product_provenance":[{"code":code,"tier":tier,"label":TIER.get(tier,tier)}
           for code,tier in sorted(quality.get("product_code_provenance",{}).items())],
        "buyer_product_decision":decision,
        "buyer_product_alignment":alignment,
        "human_voice_quality":{
            "mode":"editing_advice_only","stage":voice_stage,
            "no_approval_or_dispatch_authority":True,
            "notices":voice,
            "natural_business_english_not_guaranteed":True,
        },
        "buyer_product_provider_strategy":str(
            metadata.get("buyer_product_provider_strategy") or "")[:700] if decision else "",
        "official_evidence_count":len(snapshot.get("source_refs") or []),
        "official_application_terms":[x["value"] for x in snapshot.get("applications") or []][:8],
        "revision_tips":quality["fix_instructions"][:8],
        "observed_stage":quality.get("observed_stage"),
        "copy_scoring_stage":quality.get("copy_scoring_stage"),
        "snapshot_hash":quality["snapshot_hash"],
        "content_review_only":True,
        "not_for_delivery_decisions":True,
    }
