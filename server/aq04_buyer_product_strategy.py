"""AQ-04 auditable, conservative Buyer ICP × polymer-additive fit.

Read-only shadow strategy. Does not create SKU product matches, contacts,
promotions, tasks, quotes, email/WA outboxes or send authorization.
The accepted official offering proves an application category at most,
never buyer purchasing a specific raw ingredient.
"""
from __future__ import annotations
import hashlib
import json
import sqlite3
from pathlib import Path

import prospect_category_fit_service as CF
import aq03_evidence_recovery_policy as AQ03
from prospect_category_promotion_service import eligible_contact

ROOT = Path(__file__).resolve().parent.parent
POLICY_PATH = Path(__file__).with_name("aq04_buyer_product_policy.json")
REVIEW_PATH = ROOT / "docs" / "AQ02_B_COHORT_REVIEW_20261023.json"
FROZEN_PATH = ROOT / "backups" / "aq01_wa_decoupling_20261022_212319" / "aq02_b_grade_baseline.json"
ROLE_MAP = {
    "additive_masterbatch_manufacturer_distributor": "masterbatch_producer",
    "compounder": "compounder",
    "engineering_compounder": "compounder",
    "chemical_additive_distributor": "additive_distributor",
    "filler_white_masterbatch_manufacturer": "masterbatch_producer",
    "claimed_polymer_supply": "additive_supplier_peer",
    "commodity_polymer_distributor": "generic_resin_trader",
    "masterbatch_distributor_and_film_manufacturer": "film_processor",
    "online_resin_additive_catalog": "unknown",
    "functional_masterbatch_and_compounder": "masterbatch_producer",
}


def config():
    obj = json.loads(POLICY_PATH.read_text(encoding="utf8"))
    assert obj["mode"] == "read_only_shadow" and obj["scope"] == "LANJING"
    return obj


def _fixed_reviews():
    reviews = json.loads(REVIEW_PATH.read_text(encoding="utf8"))
    frozen = json.loads(FROZEN_PATH.read_text(encoding="utf8"))
    if (reviews["company_scope"] != "LANJING" or reviews["advisory_only"] is not True
        or len(reviews["cohort"]) != 10 or len(frozen["candidates"]) != 10):
        raise ValueError("AQ-04 requires immutable ten-case Lanjing cohort")
    items={r["id"]:r for r in reviews["cohort"]}
    baseline={r["id"]:r for r in frozen["candidates"]}
    if len(items)!=10 or len(baseline)!=10 or set(items)!=set(baseline):
        raise ValueError("AQ-04 cohort drift")
    if any(CF.host(r["domain"]) != CF.host(baseline[cid]["domain"]) for cid,r in items.items()):
        raise ValueError("AQ-04 domain drift")
    return items


def _contact_status(conn, candidate):
    accepted=[dict(r) for r in conn.execute(
        "SELECT * FROM prospect_contacts WHERE candidate_id=? AND verification_status='accepted'",
        (candidate["id"],))]
    valid=[c for c in accepted if eligible_contact(c,candidate.get("domain") or candidate.get("website"))]
    return {"official_accepted":len(valid),"excluded_accepted":len(accepted)-len(valid),
            "source_verified":bool(valid)}


def evaluate(conn, candidate_id, *, reviews=None):
    cfg=config()
    audits=reviews if reviews is not None else _fixed_reviews()
    row=conn.execute("SELECT * FROM prospect_candidates WHERE id=?",(candidate_id,)).fetchone()
    if row is None: raise ValueError("unknown candidate")
    candidate=dict(row)
    source=audits.get(candidate_id)
    reasons=[]
    if not source:
        reasons.append("当前不属于AQ-04十家冻结验收样本，未获审计角色或类别证据")
    elif CF.host(source["domain"]) != CF.host(candidate.get("domain")):
        reasons.append("官网域名与冻结身份不一致")
        source=None
    shadow=CF.read_shadow(conn,candidate_id)
    if not shadow or shadow["version"] != CF.VERSION:
        reasons.append("缺少AQ-02B独立类别审计")
    if source and shadow and (source["verdict"]!=shadow["verdict"] or
                              source["identity"]!=shadow["identity_state"]):
        reasons.append("人工审计结论与持久化证据不一致")
    role=ROLE_MAP.get(source["buyer_role"],"unknown") if source else "unknown"
    role_policy=cfg["roles"][role]
    if candidate.get("discovery_status")=="rejected" or (source and source["verdict"]=="not_target"):
        reasons.append("当前已排除或不符合目标助剂买家")
    if candidate.get("crm_customer_id") or candidate.get("discovery_status")=="promoted_to_crm":
        reasons.append("已入CRM，不能再作为新潜客晋升候选")
    if candidate.get("buyer_fit") in {"supplier_peer","mixed_peer_buyer"}:
        reasons.append("同类供应商/兼具同行属性必须人工澄清")
    if not source or source["identity"]!="verified_official" or candidate.get("country_validation_status")!="confirmed":
        reasons.append("法律主体、公司名称或目标国家未完全确认")
    if not source or source["verdict"]!="can_develop":
        reasons.append("AQ-02A业务结论尚不允许正式开发准备")
    # Revalidate source domain/quoted category with the same AQ-02B policy.
    try:
        vetted=CF.assess({"id":candidate_id,"domain":candidate.get("domain")},source) if source else None
    except (ValueError,KeyError,TypeError):
        vetted=None
        reasons.append("类别证据未通过AQ-02B来源及字面语义验证")
    stored=set((shadow or {}).get("categories") or [])
    available=set(vetted["categories"] if vetted else [])
    if stored!=available:
        reasons.append("持久化类别与经核实官方页面证据不一致")
    contacts=_contact_status(conn,candidate)
    proof=AQ03.candidate_audit(conn,candidate_id)
    policy_categories=cfg["applications"]
    topics=[]
    for cat in sorted(stored & available):
        if cat not in policy_categories: continue
        item=policy_categories[cat]
        warnings=[]
        if cat=="UV Stabilization":
            warnings.append("紫外稳定应用不等于UV Absorber或HALS采购；先核实作用机理")
        if cat=="Flame Retardant" and candidate_id=="PRO-0020":
            warnings.append("LSZH/ATH-MDH路线：不自动推荐BDP或DBDPE；先确认配方")
        if cat=="Flame Retardant" and candidate_id=="PRO-0026":
            warnings.append("已有Presafer/Gabriel-Chemie合作：只能调查互补规格与渠道空白")
        if candidate_id=="PRO-0002":
            warnings.append("AIQ现有Ampacet渠道，需确认自有原料采购权")
        topics.append({
            "application":cat,"label":item["zh"],"candidate_family":item["chemical_family"],
            "technical_screening_examples":list(item["examples"]),
            "examples_are_not_sku_matches":True,
            "evidence_level":"official_category_or_offering_only",
            "questions":list(item["questions"]),"risk_notes":warnings,
            "sku_recommendation_allowed":False,"purchase_proven":False,
        })
    if role=="generic_resin_trader":
        reasons.append("通用树脂分销业务不等于聚合物助剂采购或分销")
    if role=="additive_supplier_peer":
        reasons.append("同行/供应端证据，未核验真实下游采购职能")
    if not topics: reasons.append("没有可核实的目标助剂类别")
    if not contacts["source_verified"]: reasons.append("缺少accepted且属于企业官网域名的安全转介邮箱")
    if proof["independent_trade_purchase_verified"]:
        # Separate API fact only. SKU and actual target raw material remain unknown.
        provenance="independent_trade_buyer_evidence_requires_product_matching"
    else: provenance="no_independent_trade_purchase_proof"
    ready=not reasons and role in {"masterbatch_producer","compounder","additive_distributor","film_processor"}
    action=("human_development_preparation" if ready else
            ("not_target_or_terminal" if role=="generic_resin_trader" or candidate.get("discovery_status")=="rejected"
             else "identity_or_evidence_research"))
    detail={
        "version":cfg["version"],"candidate_id":candidate_id,"company":(source or {}).get("canonical_name") or candidate["company_name"],
        "business_role":role,"role_label":role_policy["zh"],"role_status":role_policy["status"],
        "strategy":role_policy["strategy"],"qualification_questions":role_policy["qualification"],
        "buyer_fit_recorded":candidate.get("buyer_fit"),"company_type_recorded":candidate.get("company_type"),
        "category_topics":topics,"official_contact_summary":contacts,
        "identity_verified":bool(source and source["identity"]=="verified_official"),
        "source_verdict":(source or {}).get("verdict"),"product_purchase_proof":provenance,
        "original_trade_verified":proof["independent_trade_purchase_verified"],
        "unresolved_gaps":list(dict.fromkeys(reasons+list((source or {}).get("gaps") or []))),
        "ready_for_human_development_preparation":bool(ready),"next_action":action,
        "exact_sku_purchase_proven":False,"sku_product_matches_added":0,
        "auto_promote":False,"outbound_authorized":False,"changes_legacy_scores":False,
        "shadow_only":True,"review_hash":(shadow or {}).get("review_hash"),
    }
    detail["policy_hash"]=hashlib.sha256(POLICY_PATH.read_bytes()).hexdigest()[:16]
    return detail


def cohort(conn):
    reviews=_fixed_reviews()
    items=[evaluate(conn,cid,reviews=reviews) for cid in sorted(reviews)]
    return {
        "version":config()["version"],"cohort_size":len(items),
        "human_preparation_count":sum(x["ready_for_human_development_preparation"] for x in items),
        "blocked_count":sum(not x["ready_for_human_development_preparation"] for x in items),
        "items":items,
        "safety":{"shadow_only":True,"sku_matches_created":0,"promotion_guard_unchanged":True,
                  "auto_outbound":False,"legacy_luoke_untouched":True},
    }
