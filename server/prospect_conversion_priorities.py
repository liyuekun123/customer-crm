"""Read-only evidence-backed next-business-actions for Lanjing prospect backlog.

Do not mistake cached first-party category language for a customer's actual
purchase, or a historic sample-only category route for current approval.
This module chooses what is worth *verifying next*, not who is authorized to
receive an email.
"""
from __future__ import annotations

import re
from collections import Counter
from urllib.parse import urlparse

import prospect_category_fit_service as CATEGORY
import prospect_category_production as PRODUCTION
import prospect_identity_risk as IDENTITY
from prospect_category_promotion_service import PILOT_CANDIDATES
from importers import common as CRM_COMMON


def _host(raw):
    return CATEGORY.host(str(raw or ""))


def _same_official_page(page,domain):
    # For evidence grading, use exact company domain only; do not allow
    # an attacker-controlled subdomain or off-site directory to grant status.
    return _host(page.get("source_url"))==_host(domain)


def _category_proof(pages,domain):
    findings=[]
    seen=set()
    for p in pages:
        if not _same_official_page(p,domain):continue
        # Careers/contact/news/navigation menus are not evidence that this
        # buyer actually offers/uses the named additive. Generic old product
        # match JSON is also derived data, not the source site's actual copy.
        path=(urlparse(str(p["source_url"] or "")).path or "/").lower()
        if any(segment in path.split("/") for segment in (
            "careers","career","jobs","contact","newsletter","news","login",
        )):continue
        raw=str(p.get("raw_text") or "")
        if raw.lstrip().startswith(("{","[")):continue
        for cat,pattern in CATEGORY.PATTERNS.items():
            match=re.search(pattern,raw,re.I)
            if match and cat not in seen:
                start=max(0,match.start()-65)
                stop=min(len(raw),match.end()+100)
                findings.append({
                    "category":cat,"source_url":p["source_url"],
                    "excerpt":" ".join(raw[start:stop].split())[:200],
                    "tier":"first_party_category_mention_only",
                    "sku_purchase_proven":False,
                })
                seen.add(cat)
    return findings


def _action(p,gate,category_findings,category_shadow,grade):
    status=str(p.get("discovery_status") or "")
    if status in ("rejected","promoted_to_crm"):
        return "closed","终止或已入 CRM，不再作为新线索研究"
    if not gate["identity_verified"]:
        return "verify_identity","核对官网法定主体及品牌名称；搜索标题不算公司"
    if not gate["buyer_fit_evidence"]:
        return "verify_buyer","核对是否真正生产/分销塑料下游，不按同行产品相似判断买家"
    if not gate["country_confirmed"]:
        return "verify_country","核对注册主体、地址和经营国家；第三方摘要仅可当线索"
    if not gate["official_contacts"]:
        return "verify_contact","核实官网发布的销售/采购邮箱；第三方邮箱需要额外来源"
    if not category_findings and not gate["explicit_grade_codes"]:
        return "verify_application","已有官方渠道，但没找到直接的抗氧剂/UV/HALS/阻燃剂类别原文；优先确认应用"
    if status=="on_hold":
        return "held_evidence_review","可用官网类别线索，但暂停未解除；应等待新独立证据/复核日期，不重置研究次数"
    if category_findings and not gate["explicit_grade_codes"]:
        return "commercial_category_evaluation","可评价类别适配，但现有 AQ-02C 类别入库通道仅冻结试点；不得直接晋升或发信"
    return "existing_promotion_guard","优先走现有正式客户准入预检，仍需独立审核"


def summarize(conn,rows,gates,*,limit=7,repository=None):
    """Candidate IDs are preserved and never modified."""
    candidate_ids=[p["id"] for p in rows]
    if not candidate_ids:
        return {"priorities":[],"counts":{},"qualified_for_category_promotion":0}
    active_ids=[p["id"] for p in rows if p.get("discovery_status") not in ("rejected","promoted_to_crm")]
    if repository is not None:
        repo = repository
    else:
        from prospect_promotion_repository import PromotionRepository
        repo = PromotionRepository(conn).preload_promotion_candidates(active_ids).preload_crm_lookup()
    score_by_candidate={}
    shadow_by_candidate={}
    for p in rows:
        if p.get("discovery_status") in ("rejected","promoted_to_crm"):continue
        cid=p["id"]
        grade=repo.row("quality_grade",cid)
        score_by_candidate[cid]=grade["grade"] if grade else "unknown"
        shadow_by_candidate[cid]=CATEGORY.read_shadow(conn,cid,repository=repo)
    ranked=[]
    counts=Counter()
    category_hint=0
    ready_for_human=[]
    for p in rows:
        cid=p["id"]
        if p.get("discovery_status") in ("rejected","promoted_to_crm"):continue
        gate=gates[cid]
        # Use the SAME strict official-copy/category policy as the human
        # preflight (including supported local-language wording); a loose
        # keyword hit in a menu must not be counted as progress evidence.
        official_proof,page_hashes=PRODUCTION._evidence(
            conn,cid,PRODUCTION._host(p.get("domain") or p.get("website")),
            include_downstream=True,repository=repo
        )
        proof=[{**x,"tier":"first_party_category_offering",
                "sku_purchase_proven":False} for x in official_proof]
        shadow=shadow_by_candidate[cid]
        grade=score_by_candidate[cid]
        action,text=_action(p,gate,proof,shadow,grade)
        if (cid not in PILOT_CANDIDATES and gate["official_contacts"]
                and gate["identity_verified"] and gate["country_confirmed"]
                and gate["buyer_fit_evidence"]):
            domain=_host(p.get("domain") or p.get("website"))
            alias=CRM_COMMON.find_customer(
                conn,name=p.get("company_name"),domain=domain,
                email=p.get("email"),phone=p.get("phone"),
                repository=repo,
            )
            matches=[
                {
                    "product_code": x.get("product_code"),
                    "match_type": x.get("match_type"),
                    "match_score": x.get("match_score"),
                }
                for x in repo.matches(cid)
            ]
            hard=[]
            if p["discovery_status"]=="on_hold":
                hard.append("候选处于暂缓状态，请先恢复审核状态")
            if not matches:hard.append("缺少产品匹配证据")
            # This preview never grants approval: actual commit always calls
            # full production preflight under a DB transaction.
            advisory=PRODUCTION.evaluate(conn,p,{
                "duplicate_customer_id":alias,
                "product_matches":matches,
                "hard_blocks":hard,"override_blocks":(
                    ["审核优先级低于45"] if int(p.get("review_priority") or 0)<45 else []
                ),
            },now="",repository=repo,
            precomputed_evidence=(official_proof,page_hashes),
            precomputed_grade={
                "explicit_grade_verified":bool(gate.get("explicit_grade_codes")),
                "explicit_official_grade_codes":gate.get("explicit_grade_codes") or [],
            })
            if advisory["eligible"]:
                ready_for_human.append({
                    "id":cid,"name":p.get("company_name"),
                    "country":p.get("country"),
                    "categories":advisory["categories"],
                    "hold_review":advisory["requires_human_hold_override"],
                    "next_action":"由人工打开官网原文，确认类别与联系渠道后建立客户档案；不授权自动发信",
                })
                action="human_category_approval"
                text="已具备类别人工审核前置条件；仍需人工确认，不表示已批准或证明牌号采购"
            elif action=="commercial_category_evaluation":
                action="verify_application"
                text="类别正式准入尚未满足："+("；".join(advisory["reasons"][:2])
                                  or "请补官网类别与业务证据")
        counts[action]+=1
        category_hint+=bool(proof)
        # Can-review-category ≠ can-approve-category: the latter requires an
        # eligibility check on the locked AQ-02C review route.
        subject_to_frozen_pilot=cid in PILOT_CANDIDATES
        action_weight={
            "human_category_approval":120,
            "commercial_category_evaluation":100,"existing_promotion_guard":96,
            "verify_application":90,"verify_contact":78,"verify_country":74,
            "verify_identity":68,"verify_buyer":62,
            "held_evidence_review":50,
        }.get(action,0)
        if grade=="B" and proof and gate["official_contacts"]:
            action_weight+=11
        if p.get("discovery_status")=="on_hold" and action!="human_category_approval":
            action_weight-=50
            text="目前仍暂停；"+text+"。不可据此增加官网研究次数"
        ranked.append({
            "id":cid,"name":p.get("company_name"),
            "country":p.get("country"),
            "state":p.get("discovery_status"),
            "action_kind":action,"next_action":text,
            "priority":int(p.get("review_priority") or 0),
            "rank":action_weight,
            "first_party_category_evidence":proof[:3],
            "grade":grade,
            "official_contact":bool(gate["official_contacts"]),
            "research_attempts":int(p.get("contact_research_attempts") or 0),
            "next_review":p.get("next_contact_review_at"),
            "category_route_pilot_only":subject_to_frozen_pilot,
            "category_shadow_ready":bool(
                shadow and shadow.get("verdict")=="can_develop"
                and shadow.get("identity_state")=="verified_official"),
            "cannot_auto_send":True,
        })
    ranked.sort(key=lambda x:(-x["rank"],-x["priority"],x["id"]))
    return {
        "priorities":ranked[:max(1,min(limit,25))],
        "counts":dict(counts),
        "first_party_category_evidence_candidates":category_hint,
        "human_category_review_preflight":ready_for_human[:25],
        "human_category_review_preflight_count":len(ready_for_human),
        # No positive approval may be inferred from this analysis. The actual
        # promotion preflight is separate and independently locks evidence.
        "qualified_for_category_promotion":0,
        # Historical AQ-02C is limited to three pilots, but newer candidates
        # use the production human-only category route with independent
        # transaction-time guard. Do not misreport all review as frozen.
        "category_route_limited_to_frozen_pilot":False,
        "category_review_requires_human_approval":True,
        "safety":{"read_only":True,"no_research_reset":True,
                  "no_evidence_auto_upgrade":True,"no_outbound":True},
    }
