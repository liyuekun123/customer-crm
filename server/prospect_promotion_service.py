"""Human-triggered promotion from Prospect Discovery into the formal CRM.

This service is intentionally the only bridge from candidate data to customers.
It never creates email/WhatsApp outbox records and never dispatches anything.
"""
from __future__ import annotations
import json
import os

import json

from db import IdGen, now_str
from importers import common as C
import search as S
import services as SV
import prospect_score_service as PSS
import prospect_discovery_service as PDS
import prospect_identity_risk as IDENTITY_RISK
import prospect_category_fit_service as PCFS
import prospect_category_promotion_service as CPS
import prospect_category_production as PCP
import multi_sales_identity as MULTI_SALES
import prospect_crm_research_transfer as RESEARCH_TRANSFER
import prospect_product_readiness_v3 as PRODUCT
import prospect_promotion_ledger_service as PROMO_LEDGER
from prospect_promotion_repository import PromotionRepository


class PromotionError(RuntimeError):
    pass


def _candidate_bundle(conn, candidate_id: str, *, repository=None) -> tuple[dict, list[dict], list[dict]]:
    repo=repository or PromotionRepository(conn,dialect="sqlite")
    row = repo.row("candidate",candidate_id)
    if not row:
        raise PromotionError("潜客不存在")
    candidate = dict(row)
    evidence = [dict(r) for r in repo.rows("bundle_evidence",candidate_id)]
    matches = [dict(r) for r in repo.rows("bundle_matches",candidate_id)]
    return candidate, evidence, matches


def _review_threshold(conn, candidate: dict, *, repository=None) -> int:
    run_id=candidate.get("discovery_run_id")
    if not run_id: return 45
    repo=repository or PromotionRepository(conn,dialect="sqlite")
    row=repo.row("review_threshold",run_id)
    if not row: return 45
    try:
        snap=json.loads(row["settings_snapshot_json"] or "{}")
        return max(20,min(int((snap.get("core") or {}).get("review_threshold",45)),80))
    except (TypeError,ValueError,json.JSONDecodeError): return 45


def _ambiguous_match_revalidation(
    conn, matches: list[dict], evidence: list[dict], domain=None, *, repository=None
) -> dict:
    """Revalidate stale short-code exact matches using current matching rules.

    Historical prospect_product_matches may predate stricter ambiguity guards.
    Promotion is a trust boundary, so an old APP=strong row is not sufficient:
    the cached official website-page text must still produce a current strong
    match for that same code.
    """
    repo=repository or PromotionRepository(conn,dialect="sqlite")
    pages = [
        str(e.get("raw_text") or "")
        for e in evidence
        if e.get("evidence_type") == "website_page" and str(e.get("raw_text") or "").strip()
        and PRODUCT.host(e.get("source_url"))==PRODUCT.host(domain) and PRODUCT.host(domain)
    ]
    checked: list[dict] = []
    invalid: list[str] = []
    for stored in matches:
        code = str(stored.get("product_code") or "").strip().upper()
        if code not in PDS.AMBIGUOUS_EXACT_CONTEXT:
            continue
        if str(stored.get("match_type") or "") != "strong":
            continue
        product = repo.row("product",code)
        current = None
        if product:
            p = dict(product)
            for page in pages:
                hit = PDS.match_product(p, page)
                if hit and hit.match_type == "strong":
                    current = hit
                    break
        valid = current is not None
        checked.append({
            "product_code": code,
            "valid": valid,
            "matched_terms": list(current.matched_terms) if current else [],
        })
        if not valid:
            invalid.append(code)
    return {"checked": checked, "invalid_codes": invalid}


def promotion_guard(conn, candidate_id: str, *, persist_v2_score: bool=False, repository=None) -> dict:
    """Read-only preflight; only the actual promotion transaction persists V2."""
    repo=repository or PromotionRepository(conn,dialect="sqlite")
    candidate, evidence, matches = _candidate_bundle(conn, candidate_id,repository=repo)
    domain = C.extract_domain(candidate.get("domain") or candidate.get("website"))
    duplicate_customer_id = C.find_customer(
        conn,
        name=candidate.get("company_name"),
        domain=domain,
        email=candidate.get("email"),
        phone=candidate.get("phone"),repository=repo,
    )
    product_matches = [
        {
            "product_code": m.get("product_code"),
            "match_type": m.get("match_type"),
            "match_score": int(m.get("match_score") or 0),
            "reason": m.get("reason") or "",
            "evidence_count": int(m.get("evidence_count") or 0),
        }
        for m in matches
    ]
    hard_blocks: list[str] = []
    hard_block_entries: list[dict] = []
    def _add_hard_block(code: str, message: str) -> None:
        hard_blocks.append(message)
        hard_block_entries.append({"code": code, "message": message})
    override_blocks: list[str] = []
    warnings: list[str] = []
    accepted_contacts = [dict(r) for r in repo.rows("accepted_ordered",candidate_id)]
    relevant_roles = {"procurement","supply_chain","rd","technical","product","management"}
    import lanjing_contact_priority as PURPOSE
    accepted_relevant = [x for x in accepted_contacts if PURPOSE.prospect_referral_eligible(x) and PURPOSE.effective_prospect_role(x) in relevant_roles]
    accepted_gateways = [x for x in accepted_contacts if PURPOSE.prospect_referral_eligible(x) and x.get("is_gateway")]
    if not accepted_contacts:
        warnings.append("尚无人工 accepted 联系人；入库后不会自动创建正式联系人")
    elif not accepted_relevant and accepted_gateways:
        warnings.append("已有 accepted 官网转介入口，但暂无采购/供应链/技术/R&D/产品/管理等目标联系人；可先入 CRM 做转介开发，不要把转介入口当成采购联系人")
    elif not accepted_relevant:
        warnings.append("已有 accepted 联系人，但暂无采购/供应链/技术/R&D/产品/管理等有效业务角色；建议继续找目标联系人后再开发")
    v2_score = (PSS.recalculate_from_repository(repo,candidate_id) if persist_v2_score
                else PSS.calculate_from_repository(repo,candidate_id))

    status = candidate.get("discovery_status")
    if status == "rejected":
        _add_hard_block(PRODUCT.BLOCK_CANDIDATE_REJECTED, "候选已拒绝，请先恢复审核状态")
    elif status == "on_hold":
        _add_hard_block(PRODUCT.BLOCK_CANDIDATE_ON_HOLD, "候选处于暂缓状态，请先恢复审核状态")
    if candidate.get("country_validation_status") == "mismatch":
        _add_hard_block(PRODUCT.BLOCK_COUNTRY_MISMATCH, "实际国家与目标国家冲突，禁止直接入库")
    if (candidate.get("country") and candidate.get("target_country")
            and candidate["country"] != candidate["target_country"]):
        _add_hard_block(
            PRODUCT.BLOCK_COUNTRY_TARGET_CONFLICT,
            f"客户实际国家 {candidate['country']} 与目标市场 "
            f"{candidate['target_country']} 不一致，禁止按目标市场直接入库",
        )
    if duplicate_customer_id:
        _add_hard_block(PRODUCT.BLOCK_DUPLICATE_CRM_CUSTOMER, f"CRM 已存在匹配客户 {duplicate_customer_id}")
    if not evidence:
        _add_hard_block(PRODUCT.BLOCK_MISSING_SOURCE_EVIDENCE, "缺少来源证据")
    # Official category evidence supports admission for more research, not an
    # unverified SKU-purchase claim or permission to send outreach.
    domain_for_category = PCP._host(candidate.get("domain") or candidate.get("website"))
    category_evidence, _ = PCP._evidence(
        conn, candidate_id, domain_for_category, include_downstream=True,repository=repo,
    ) if domain_for_category else ([], [])
    grade_profile=PRODUCT.grade_profile(conn,candidate,repository=repo)
    semantic=PRODUCT.semantic_verdict(conn,candidate,repository=repo)
    if semantic and semantic["decision"]=="nonbuyer":
        _add_hard_block(PRODUCT.BLOCK_AI_NONBUYER_VERDICT, "已保存的 AI 非买家判断具备同主体原始来源佐证，须核实新证据后再晋级")
    category_review_ready=bool(category_evidence and not grade_profile["explicit_grade_verified"]
        and candidate.get("buyer_fit") in {"target_buyer","distributor_buyer"}
        and candidate.get("country_validation_status")=="confirmed")
    category_research_eligible = bool(
        os.environ.get('CRM_PROSPECT_CATEGORY_RESEARCH_V2') == '1'
        and
        category_review_ready and any(not e.get("human_review_only") for e in category_evidence)
        and candidate.get("buyer_fit") in {"target_buyer", "distributor_buyer"}
        and candidate.get("country_validation_status") == "confirmed"
    )
    if not grade_profile["explicit_grade_verified"] and not category_research_eligible:
        _add_hard_block(PRODUCT.BLOCK_MISSING_PRODUCT_OR_CATEGORY_EVIDENCE, "缺少具体产品匹配或已核实的官网业务类别证据")
    elif category_research_eligible:
        warnings.append("仅有官网类别/下游应用证据，不代表采购 SKU；入库后继续研究且不自动外联")
    ambiguous_revalidation = _ambiguous_match_revalidation(conn, matches, evidence, domain,repository=repo)
    for code in ambiguous_revalidation["invalid_codes"]:
        msg = f"{code} 历史强匹配缺少当前规则可验证的化学/阻燃上下文；不作为牌号证据"
        if category_review_ready:
            warnings.append(msg)
        else:
            _add_hard_block(PRODUCT.BLOCK_INVALID_AMBIGUOUS_GRADE, msg)
    identity_quality = PDS.company_identity_quality(candidate.get("company_name"), domain)
    if identity_quality.get("suspicious") or IDENTITY_RISK.needs_repair(candidate.get("company_name"),domain):
        if identity_quality.get("platform_signal"):
            _add_hard_block(
                PRODUCT.BLOCK_PLATFORM_DIRECTORY_IDENTITY,
                "候选主体是商业目录/Marketplace/第三方平台，不是可直接开发的目标公司",
            )
        else:
            _add_hard_block(
                PRODUCT.BLOCK_SUSPICIOUS_COMPANY_IDENTITY,
                "公司主名称疑似网页/SEO标题，禁止直接入库；请先根据官网 About/Contact/页脚主体"
                "或其他权威企业资料修正真实公司名",
            )

    buyer_fit = candidate.get("buyer_fit") or "unknown"
    priority = int(candidate.get("review_priority") or 0)
    review_threshold=_review_threshold(conn,candidate,repository=repo)
    if buyer_fit == "supplier_peer":
        override_blocks.append("候选被识别为同行供应商")
    if priority < review_threshold:
        (warnings if category_review_ready else override_blocks).append(f"审核优先级过低（{priority} < {review_threshold}）")
    if buyer_fit == "mixed_peer_buyer":
        warnings.append("混合型候选同时具有同行和潜在买家属性，需要明确人工确认")
    if candidate.get("country_validation_status") == "unknown":
        warnings.append("实际国家尚未得到官网证据确认")

    official_routes=[x for x in accepted_contacts if CPS.eligible_contact(x,domain)]
    other_route=any(PURPOSE.prospect_referral_eligible(x)
        and PRODUCT.host(x.get("source_url"))==PRODUCT.host(domain) and PRODUCT.host(domain)
        and str(x.get("source_type") or "").startswith("company_")
        and (x.get("is_gateway") or PURPOSE.effective_prospect_role(x) in relevant_roles)
        and (x.get("phone") or x.get("whatsapp")) for x in accepted_contacts)
    auto_ok=bool(not hard_blocks and not override_blocks and status in {"discovered","qualified"}
        and buyer_fit in {"target_buyer","distributor_buyer"}
        and candidate.get("country_validation_status")=="confirmed"
        and (official_routes or (other_route and grade_profile["explicit_grade_verified"])))
    return {
        "candidate_id": candidate_id,
        "company_name": candidate.get("company_name"),
        "buyer_fit": buyer_fit,
        "buyer_fit_reason": candidate.get("buyer_fit_reason"),
        "review_priority": priority,
        "review_threshold": review_threshold,
        "review_tier": candidate.get("review_tier") or "low",
        "review_priority_reason": candidate.get("review_priority_reason"),
        "country": candidate.get("country"),
        "target_country": candidate.get("target_country"),
        "country_validation_status": candidate.get("country_validation_status") or "unknown",
        "country_validation_reason": candidate.get("country_validation_reason"),
        "discovery_status": status,
        "duplicate_customer_id": duplicate_customer_id,
        "product_matches": product_matches,
        "category_fit_shadow": PCFS.read_shadow(conn, candidate_id,repository=repo),
        "category_promotion_policy": "research-admission-v2; verified official category; no SKU/outbound inference",
        "category_research_eligible": category_research_eligible,
        "category_review_ready":category_review_ready,
        "product_evidence_v3":grade_profile,
        "source_bound_semantic_verdict":semantic,
        "automatic_can_promote":auto_ok,
        "category_evidence": category_evidence[:8],
        "evidence_count": len(evidence),
        "company_identity_quality": identity_quality,
        "ambiguous_match_revalidation": ambiguous_revalidation,
        "hard_blocks": hard_blocks,
        "hard_block_codes": [e["code"] for e in hard_block_entries],
        "hard_block_entries": hard_block_entries,
        "override_blocks": override_blocks,
        "warnings": warnings,
        "accepted_contacts": [
            {"id": x["id"], "name": x.get("name"), "role_type": x.get("role_type"),
             "email": x.get("email"), "phone": x.get("phone"), "is_primary": bool(x.get("is_primary"))}
            for x in accepted_contacts
        ],
        "accepted_relevant_contacts": [
            {"id": x["id"], "name": x.get("name"), "role_type": x.get("role_type"),
             "email": x.get("email"), "phone": x.get("phone"), "is_primary": bool(x.get("is_primary"))}
            for x in accepted_relevant
        ],
        "accepted_gateway_contacts": [
            {"id": x["id"], "name": x.get("name"), "role_type": x.get("role_type"),
             "email": x.get("email"), "phone": x.get("phone"), "whatsapp": x.get("whatsapp"),
             "gateway_reason": x.get("gateway_reason"), "is_primary": bool(x.get("is_primary"))}
            for x in accepted_gateways
        ],
        "v2_score": v2_score,
        "can_promote": not hard_blocks and not override_blocks,
        "can_override": not hard_blocks and bool(override_blocks),
        "requires_mixed_confirmation": buyer_fit == "mixed_peer_buyer",
    }


def category_promotion_preflight(conn, candidate_id: str, *, repository=None) -> dict:
    """AQ-02C: read-only business policy gate. Does not release a hold."""
    repo=repository or PromotionRepository(conn,dialect="sqlite")
    candidate, _, _ = _candidate_bundle(conn, candidate_id,repository=repo)
    guard = promotion_guard(conn, candidate_id,repository=repo)
    # The generic automatic-promotion guard intentionally expects a matched
    # SKU or rollout flag. Human *category-only* promotion is a different
    # lane: actual first-party category/identity/contact proof is rechecked
    # independently by CPS/PCP below. Do not leak this exception back into
    # promotion_guard() or permit automatic outreach as a side effect.
    guard = dict(guard)
    guard["hard_blocks"] = [
        "缺少产品匹配证据" if block ==
        "缺少具体产品匹配或已核实的官网业务类别证据" else block
        for block in guard.get("hard_blocks") or []
    ]
    result = (CPS.evaluate(conn, candidate, guard, now=now_str(),repository=repo)
              if candidate_id in CPS.PILOT_CANDIDATES else
              PCP.evaluate(conn, candidate, guard, now=now_str(),repository=repo))
    # Audited canonical identity may differ from discovered alias (Monchy).
    # Check both names to prevent accidental duplicates under a new display name.
    canonical = str(result.get("canonical_name") or "").strip()
    if canonical:
        alias_hit = C.find_customer(
            conn, name=canonical,
            domain=C.extract_domain(candidate.get("domain") or candidate.get("website")),
            email=candidate.get("email"), phone=candidate.get("phone"),repository=repo,
        )
        if alias_hit:
            result["reasons"].append(f"已核验的企业主体在 CRM 已存在：{alias_hit}")
            result["eligible"] = False
    else:
        result["reasons"].append("缺少经复核的企业主体名称")
        result["eligible"] = False
    return result


def promote_candidate(conn, candidate_id: str, *, actor: str = "web",
                      confirm_mixed: bool = False, override: bool = False,
                      override_reason: str | None = None,
                      category_review_hash: str | None = None,
                      category_confirmation: str | None = None,
                      category_note: str | None = None,
                      actor_user_id: str | None = None, repository=None) -> dict:
    """Promote one reviewed candidate atomically. Caller may commit afterwards."""
    repo=repository or PromotionRepository(conn,dialect="sqlite")
    if repo.conn is not conn:raise ValueError("Promotion repository connection mismatch")
    if repo.index:
        from postgres_rehearsal_adapter import require_transaction
        require_transaction(conn)
        conn.execute("SELECT pg_advisory_xact_lock(76431004)")
    conn.execute("SAVEPOINT prospect_promotion")
    try:
        candidate, evidence, matches = _candidate_bundle(conn, candidate_id,repository=repo)
        if candidate["discovery_status"] == "promoted_to_crm":
            if category_review_hash is not None:
                raise PromotionError("候选已经入库，类别审批不可重复确认；请打开原客户")
            existing = candidate.get("crm_customer_id")
            if existing and repo._lookup("promotion_existing",*(existing,)).fetchone():
                conn.execute("RELEASE SAVEPOINT prospect_promotion")
                return {"ok": True, "created": False, "customer_id": existing, "idempotent": True}
            raise PromotionError("潜客已标记入库，但正式客户引用缺失，需要人工修复")
        guard = promotion_guard(conn, candidate_id, persist_v2_score=True,repository=repo)
        if actor in {"agent","daily_acquisition","worker"}:
            import prospect_inventory_v3 as INV
            _,duplicates=INV.canonical(conn,rows=INV._rows(conn,repository=repo))
            if candidate_id in duplicates:raise PromotionError("候选与既有潜客重复，自动晋级已停止")
            origin=repo._lookup("promotion_origin",*(candidate.get("discovery_run_id"),)).fetchone()
            if origin and origin[0] in {"ds04_pilot","lookalike_pilot"}:raise PromotionError("独立来源试点候选未获自动晋级授权")
        category_mode = category_review_hash is not None
        category_check = None
        if category_mode:
            if actor != "human_category_review" or override or confirm_mixed:
                raise PromotionError("AQ-02C 只能通过独立人工审核动作执行，不接受自动调用或常规 override")
            if category_confirmation != CPS.REQUIRED_CONFIRMATION:
                raise PromotionError("请明确确认类别适配不代表实际采购 SKU，且不授权自动外联")
            if not 12 <= len(str(category_note or "").strip()) <= 800:
                raise PromotionError("请填写 12–800 个字符的人工判断理由")
            category_check = category_promotion_preflight(conn, candidate_id,repository=repo)
            if not category_check["eligible"]:
                raise PromotionError("类别晋升前置校验未通过：" + "；".join(category_check["reasons"]))
            if category_check["review_hash"] != category_review_hash:
                raise PromotionError("类别证据已变化，请刷新后重新审核")
        elif actor in {"agent","daily_acquisition","worker"} and (override or not guard["automatic_can_promote"]):
            raise PromotionError("自动晋级须通过现行企业、国家、应用/型号原始证据和有效联系人前置校验")
        elif guard["hard_blocks"]:
            raise PromotionError("；".join(guard["hard_blocks"]))
        if guard["requires_mixed_confirmation"] and not confirm_mixed:
            raise PromotionError("混合型候选需要明确人工确认后才能加入 CRM")
        if guard["override_blocks"]:
            if not override:
                raise PromotionError("；".join(guard["override_blocks"]) + "；如确需入库请使用人工 override")
            reason = str(override_reason or "").strip()
            if len(reason) < 5:
                raise PromotionError("人工 override 必须填写明确原因（至少 5 个字符）")
        else:
            reason = ""

        domain = C.extract_domain(candidate.get("domain") or candidate.get("website"))
        checked_name = category_check["canonical_name"] if category_mode else candidate["company_name"]
        found = C.find_customer(
            conn,
            name=checked_name,
            domain=domain,
            email=candidate.get("email"),
            phone=candidate.get("phone"),repository=repo,
        )
        if found:
            raise PromotionError(f"CRM 已存在匹配客户 {found}，禁止重复创建")

        product_codes = list(guard["product_evidence_v3"]["explicit_official_grade_codes"])
        if (category_mode and category_check.get("review_mode")=="production_category_human") or guard.get("category_research_eligible"):
            product_codes=[]
        if category_mode and product_codes:
            raise PromotionError("类别通道不得携带伪造或已有的 SKU 产品匹配")
        source_urls = []
        for e in evidence:
            u = e.get("source_url")
            if u and u not in source_urls:
                source_urls.append(u)
        if category_mode:
            summary = (
                f"AQ-02C 人工类别适配入库；产品类别：{', '.join(category_check['categories'])}；"
                "具体 SKU 采购未证实、未获得自动外联授权；"
                f"依据审计：{category_review_hash}；人工意见：{str(category_note).strip()}；"
                f"来源：{' ; '.join(source_urls[:4]) or '-'}"
            )
        elif guard.get("category_research_eligible"):
            summary = (
                "Prospect Discovery 官网类别证据入库（继续背调）；"
                "已验证类别：" + ", ".join(
                    x["category"] for x in guard["category_evidence"]
                ) + "；具体采购 SKU 未证实、未获得自动外联授权；"
                f"来源：{' ; '.join(source_urls[:5]) or '-'}"
            )
        else:
            summary = (
                f"Prospect Discovery 入库；评分 {candidate.get('total_score') or 0}；"
                f"官网列示产品（非采购证明）：{', '.join(product_codes) or '-'}；"
                f"关键来源：{' ; '.join(source_urls[:5]) or '-'}"
            )
        origin = PROMO_LEDGER.resolve_candidate_origin(
            conn, candidate_id, candidate=candidate, evidence=evidence
        )
        origin_tag = f"原始采集渠道：{origin['origin_label']} ({origin['origin_channel']})"
        if origin.get("source_id"):
            origin_tag += f" [{origin['source_id']}]"
        summary = f"{origin_tag}；{summary}"
        promoted_at = now_str()

        # Human-readable, source-labelled research goes into the CRM profile.
        # Every source row (including raw text, metadata and unverified contact
        # candidates) is independently frozen in the customer-owned snapshot.
        # This is a data transfer, not an assertion of buyer purchases or a
        # grant of outreach authority.
        research_transfer=RESEARCH_TRANSFER.prepare(
            conn,candidate,evidence,matches,category_check=category_check,
            actor_user_id=actor_user_id,promotion_note=summary,
            product_admission={"version":PRODUCT.VERSION,"research_only":bool(guard.get("category_research_eligible")),
                "category_evidence":guard["category_evidence"],"official_grade_evidence":guard["product_evidence_v3"]["official_grade_evidence"],
                "current_purchase_proven":False},repository=repo)
        customer_id, action = C.upsert_customer(
            conn,
            repo.idgen("customers", "CUS"),
            name=category_check["canonical_name"] if category_mode else candidate["company_name"],
            domain=domain,
            country=C.normalize_country(candidate.get("country")) or candidate.get("country"),
            customer_type=candidate.get("company_type"),
            priority="A" if int(candidate.get("total_score") or 0) >= 80 else "B",
            score=int(candidate.get("total_score") or 0),
            status="待背调",
            source_primary="Prospect Discovery",
            source_file="Prospect Discovery",
            source_ref=candidate_id,
            notes=summary,
            profile_md=research_transfer["profile_md"],repository=repo,
        )
        if action != "created":
            raise PromotionError(f"Promotion 期间命中已有 CRM 客户 {customer_id}，已停止")
        # Promotion ownership is assigned inside this exact savepoint.
        # No-click worker promotions use an explicitly labeled system default.
        automatic_actor = actor in {"agent", "daily_acquisition", "worker"}
        if automatic_actor:
            sales_user_id, assign_source = MULTI_SALES.trusted_new_customer_actor(automated=True)
        elif actor_user_id:
            sales_user_id, assign_source = actor_user_id, "prospect_promotion"
        else:
            sales_user_id, assign_source = MULTI_SALES.trusted_new_customer_actor()
        MULTI_SALES.assign_new_customer(
            conn, customer_id, user_id=sales_user_id,
            source=assign_source if automatic_actor else "prospect_promotion",
            performed_by_user_id=actor_user_id if not automatic_actor else None,repository=repo,
        )
        RESEARCH_TRANSFER.persist(
            conn,customer_id,candidate_id,research_transfer,repository=repo)
        repo._lookup("promotion_source_ref",*(candidate_id, customer_id))
        PROMO_LEDGER.record_promotion_ledger(
            conn,
            customer_id=customer_id,
            candidate_id=candidate_id,
            company_name=category_check["canonical_name"] if (category_mode and category_check) else candidate["company_name"],
            domain=domain,
            country=C.normalize_country(candidate.get("country")) or candidate.get("country"),
            score=int(candidate.get("total_score") or 0),
            origin=origin,
            promoted_at=promoted_at,
            actor=actor,
            promotion_mode=(
                "category_manual"
                if category_mode
                else ("override" if override else ("automatic" if automatic_actor else "manual"))
            ),
            write_row=repo.audit_row,
        )

        contact_ids = []
        accepted_contacts = [dict(r) for r in repo._lookup("accepted_ordered",*(candidate_id,))]
        if category_mode:
            allowed = set(category_check["eligible_contact_ids"])
            accepted_contacts = [pc for pc in accepted_contacts if pc["id"] in allowed]
            if not accepted_contacts:
                raise PromotionError("没有与企业官方域名匹配的已核验联系人")
        # If human review accepted contacts but did not explicitly choose a primary,
        # promote the best accepted contact as primary. The query is already ordered
        # by explicit primary, then confidence, so deliberate choices still win.
        import lanjing_contact_priority as PURPOSE
        manual_actor=actor not in {"agent","daily_acquisition","worker"}
        accepted_contacts.sort(key=lambda pc:(not PURPOSE.prospect_referral_eligible(pc),
            not pc.get("is_primary") if manual_actor else False,
            PURPOSE.prospect_rank(pc)[0],not pc.get("is_primary"),-float(pc.get("confidence") or 0),pc["id"]))
        preferred_id=next((pc["id"] for pc in accepted_contacts if PURPOSE.prospect_referral_eligible(pc)),None)
        for index, pc in enumerate(accepted_contacts):
            provenance = f"Prospect {candidate_id} / contact {pc['id']}"
            source_url = pc.get("source_url")
            notes = provenance + (f" / {source_url}" if source_url else "")
            # The contact table has no dedicated LinkedIn or confidence
            # columns. Keep these research details as labelled notes, rather
            # than silently discard them or invent a verified job title.
            for label,key in (
                ("LinkedIn","linkedin"),("Department","department"),
                ("Contact verification","verification_reason"),
                ("Role evidence","role_reason"),("Source excerpt","source_text"),
            ):
                value=str(pc.get(key) or "").strip()
                if value:
                    notes+=f" / {label}: {value[:500]}"
            notes+=f" / Prospect confidence: {pc.get('confidence')}"
            from contact_identity_policy import mailbox_kind,person_name
            cid = C.add_contact(
                conn, repo.idgen("contacts", "CON"), customer_id,
                name=person_name(pc.get("name")), role=pc.get("job_title") or pc.get("department"),
                email_type=mailbox_kind(pc.get("email"),pc.get("name")),
                role_class=pc.get("role_type"), email=pc.get("email"), phone=pc.get("phone"),
                whatsapp=None if category_mode else pc.get("whatsapp"),
                is_primary=int(pc["id"]==preferred_id),
                source=f"Prospect Discovery / {pc.get('source_type') or 'manual'}", notes=notes,repository=repo,
            )
            if cid and cid not in contact_ids:
                contact_ids.append(cid)
        contact_id = contact_ids[0] if contact_ids else None

        automatic_promotion = actor in {"agent", "daily_acquisition", "worker"}
        promotion_outcome = (
            "AQ-02C 人工类别适配审核加入 CRM（不代表实际 SKU 采购）"
            if category_mode else (
                "自动规则确认加入 CRM" if automatic_promotion else "人工确认加入 CRM"
            )
        )
        event_id = C.add_event(
            conn, repo.idgen("events", "EVT"), customer_id,
            channel="other", direction="out", event_type="准备",
            occurred_at_bj=promoted_at,
            subject="潜客发现入库",
            body=summary,
            summary=summary,
            related_products=product_codes,
            outcome=promotion_outcome,
            source=f"Prospect Discovery / {origin['origin_channel']}",
            contact_id=contact_id,repository=repo,
        )
        if event_id:
            S.index_events(conn, [event_id],repository=repo)

        # An admitted customer must have a concrete next action even when no
        # procurement mailbox or specific purchased SKU has been verified.
        # This is an internal research task, never an outbound/send task.
        next_action = (
            "背调：核实企业业务、产品类别和采购机会；补充官网证据，"
            "确定可验证的联系人及下一步开发策略（未经审批不得发送）"
        )
        task_id = C.add_task(
            conn, repo.idgen("tasks", "TSK"), customer_id,
            action=next_action, due_date=now_str()[:10], event_id=event_id,repository=repo,
        )
        if not task_id:
            raise PromotionError("入库后背调任务创建失败；已回滚客户入库")
        # This owner-scoped V2 task must not be consumed by the old generic
        # contact-only classifier (which can defer work for 30 days).
        repo._lookup("promotion_research_task",*(task_id,))

        old_status = candidate["discovery_status"]
        repo._lookup("promotion_candidate_update",*(customer_id, now_str(), candidate_id))
        SV.log_change(
            conn, "prospect_candidates", candidate_id, "discovery_status",
            old_status, "promoted_to_crm",
            reason=(
                f"AQ-02C 类别级人工晋升：{customer_id}；类别审计：{category_review_hash}；"
                f"人工意见：{str(category_note).strip()}"
                if category_mode else (
                    f"人工 override 加入 CRM：{customer_id}；原因：{reason}"
                    if override else (
                        f"自动规则加入 CRM：{customer_id}"
                        if automatic_promotion else f"人工加入 CRM：{customer_id}"
                    )
                )
            ),
            actor=actor,write_row=repo.audit_row,
        )
        SV.log_change(
            conn, "prospect_candidates", candidate_id, "crm_customer_id",
            candidate.get("crm_customer_id"), customer_id,
            reason="Prospect Promotion", actor=actor,write_row=repo.audit_row,
        )
        import prospect_first_touch_v3 as FIRST_V3
        import prospect_procurement_first_v3 as PROCUREMENT_STAGE
        PROCUREMENT_STAGE.seed(conn,customer_id,repository=repo)
        next_action=FIRST_V3.promote_next_action(conn,customer_id,candidate_id,task_id,
            actor=actor,category_mode=category_mode,research_only=guard.get("category_research_eligible"),repository=repo)
        if next_action=="research":
            import prospect_post_promotion_v3 as POST
            if POST.enabled():
                row=dict(repo._lookup("promotion_task_row",*(task_id,)).fetchone())
                POST.migrate_one(conn,row,repository=repo)
        conn.execute("RELEASE SAVEPOINT prospect_promotion")
        return {
            "next_action":next_action,
            "ok": True, "created": True, "customer_id": customer_id,
            "contact_id": contact_id, "contact_ids": contact_ids, "event_id": event_id, "task_id": task_id,
            "override": bool(override), "guard": guard,
            "category_promotion": bool(category_mode),
            "category_review_hash": category_review_hash if category_mode else None,
            "outbound_authorized": False if category_mode or guard.get("category_research_eligible") else None,
            "research_only_admission":bool(guard.get("category_research_eligible")),
            "origin": origin,
            "promoted_at": promoted_at,
        }
    except Exception:
        conn.execute("ROLLBACK TO SAVEPOINT prospect_promotion")
        conn.execute("RELEASE SAVEPOINT prospect_promotion")
        raise
