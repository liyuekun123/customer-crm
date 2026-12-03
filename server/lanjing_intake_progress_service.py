"""Read-only, evidence-based intake research progress projection.

The percentage means completed observable checkpoints, NOT AI confidence,
purchase intent, customer qualification or permission to send messages.
No mutation, network request or autonomous approval happens in this module.
"""
from __future__ import annotations

import json
import re
from urllib.parse import urlsplit
import datetime as dt

import customer_intake as INTAKE

VERSION = "lanjing-intake-progress-v1"
BUYER_ROLES = {"采购", "R&D", "老板"}
ACCEPTED_SOURCE = "Agent官网研究:"
GOOD_MATCHES = {"strong", "exact"}
# Industry labels like manufacturer/trader/distributor are ROLE labels, not
# additive relevance. A first-party page may instead establish the buyer's
# relevant application (film, PP/PE, plastic pipes, masterbatch, etc.).
# Never treat generic manufacturer/distributor alone as product fit.
FIRST_TOUCH_APPLICATION = re.compile(
    r"\b(?:masterbatch|polymer|plastics?|polypropylene|polyethylene|"
    r"polyolefin|film|packaging|woven|pvc|uPVC|HDPE|LDPE|LLDPE|"
    r"PP|PE|rubber|elastomer|coating|compounding|"
    r"stabiliz(?:er|ation)|antioxidant|injection.mold(?:ing|ed)|"
    r"extrusion|polyamide|polyester|polystyrene|polyurethane|"
    r"(?:PET|PBT|ABS|PC|TPU|TPE|EVA|EPS|XPS)|"
    r"cable.compound|wire.and.cable|fib(?:er|re).manufactur(?:ing|er)|"
    r"agricultural.film|automotive.plastic|flame.retardan(?:t|cy))\b|"
    r"母粒|塑料|薄膜|橡胶|管材|包装|编织袋|抗氧剂|耐候|"
    r"注塑|挤出|工程塑料|阻燃|电缆料|农膜|合成纤维", re.I
)


def first_party_category(findings):
    """An application-based, official-page-backed qualification indicator.

    Return a short evidence label or blank; never infer specific SKU demand.
    The caller must already filter findings to the customer's own domain.
    """
    for finding in findings:
        applications=finding.get("application_keywords") or []
        if not isinstance(applications,list):
            continue
        verified_terms=[
            str(term).strip()[:90] for term in applications
            if isinstance(term,str) and FIRST_TOUCH_APPLICATION.search(term)
        ]
        if verified_terms:
            cls=str(finding.get("company_type") or "").strip()
            return (cls+" · " if cls else "") + "/".join(verified_terms[:4])
        cls=str(finding.get("company_type") or "").strip()
        if cls == "compounder":
            return "compounder · 官网聚合物配混业务（非采购证明）"
        if cls and FIRST_TOUCH_APPLICATION.search(cls):
            return cls
    return ""


# The Worker report quotes *fetched* official-page HTML. A buyer's notes,
# external-agent assertion, SEO summary or free-text company label is not proof.
OFFICIAL_REPORT_MARKER = "【新客户接入官网研究 · 自动生成】"
OFFICIAL_REPORT_EXCERPTS = "官网来源摘要（原文截取，非采购结论）：" 
OFFICIAL_PROCESSING_PHRASES = (
    re.compile(r"\b(?:produziert|herstellt|fertigt)\s+(?:\S+\s+){0,5}?(?:technische|technischen)\s+Kunststoffe\b", re.I),
    re.compile(r"\bMühendislik\s+Plastikleri\s+ve\s+Compound\b", re.I),
    re.compile(r"\b(?:plastic|polymer)\s+compounding\b", re.I),
    re.compile(r"\b(?:engineering|technical)\s+plastic\s+compounds?\b", re.I),
)


# Fetched first-party product-chain text may establish a petrochemical
# MANUFACTURING business category without proving polymer-additive purchasing.
_BASIC_CHEMICAL_PROCESSING=re.compile(
    r"제품\s*생산|생산\s*(?:시설|공장|제품)|제조\s*(?:시설|공정)|"
    r"\b(?:chemical|petrochemical)\s+(?:manufacturing|production)\b",re.I)
_BASIC_CHEMICAL_PRODUCT=re.compile(
    r"(?<![A-Z0-9])(?:BDO|THF|PTMEG)(?![A-Z0-9])",re.I)


def first_party_report_category(profile_md, domain, job_id):
    """Conservative multilingual fallback on the Worker's sourced HTML excerpt.

    This is explicitly NOT a search of user notes or company name. A preserved
    official URL must match the existing company domain; lone ABS/HIPS/PE or
    generic manufacturer/distributor words are never sufficient.
    """
    text=str(profile_md or "")
    if OFFICIAL_REPORT_MARKER not in text or OFFICIAL_REPORT_EXCERPTS not in text:
        return ""
    report=text.rsplit(OFFICIAL_REPORT_MARKER,1)[-1]
    if (not job_id or "任务："+str(job_id)+"；" not in report
            or OFFICIAL_REPORT_EXCERPTS not in report):
        return ""
    excerpts=report.split(OFFICIAL_REPORT_EXCERPTS,1)[1].split("\n联系人：",1)[0]
    for line in excerpts.splitlines()[:6]:
        match=re.fullmatch(r"- (https://\S+?)：\s+(.+)",line.strip())
        if not match or not _same_official(match.group(1),domain):
            continue
        content=match.group(2)[:450]
        if any(pattern.search(content) for pattern in OFFICIAL_PROCESSING_PHRASES):
            return "官网明确的工程塑料生产或聚合物配混业务（尚非采购证明）"
        products=set(x.upper() for x in _BASIC_CHEMICAL_PRODUCT.findall(content))
        if _BASIC_CHEMICAL_PROCESSING.search(content) and len(products)>=2:
            return ("官网列示基础化工产品生产链："+"/".join(sorted(products))+
                    "（仅证明制造业务，非添加剂采购需求）")
    return ""


def _ptmeg_stabilizer_hypotheses(conn, verified_chain, *, repository=None):
    """Advisory supplier-side fit, never company purchasing/grade evidence.

    PTMEG in an independently fetched *official* manufacturing chain can
    motivate a question about stabilization. BHT is not asserted as the
    target company's formula or purchase. No product stage completion and
    no first-touch/send gate changes result from this hint.
    """
    if (not str(verified_chain).startswith("官网列示基础化工产品生产链：")
            or not re.search(r"(?<![A-Z0-9])PTMEG(?![A-Z0-9])",
                             verified_chain,re.I)):
        return []
    from prospect_promotion_repository import PromotionRepository
    repo=repository or PromotionRepository(conn,dialect="sqlite")
    catalog=repo.row("intake_progress_catalog")
    discovery=repo.row("intake_progress_discovery")
    if not catalog or not discovery or discovery["is_active"]!=1:
        return []
    return [{
        "product_code":"AO-264",
        "alias":"BHT",
        "application":"PTMEG anti-oxidative stabilization (to verify)",
        "status":"industry_application_hypothesis",
        "evidence_basis":"first_party_ptmeg_manufacturing_only",
        "buyer_usage_confirmed":False,
        "specific_grade_confirmed":False,
        "supply_offer_authorized":True,
        "verification_question":
            "Does the PTMEG product specification use BHT or another stabilizer?",
        "note":"该公司官网证明生产 PTMEG，不证明使用或采购 AO-264/BHT；"
               "仅可作为技术沟通问题，不得写为其现有配方或询盘。",
    }]


def _host(value):
    raw = str(value or "").strip().lower()
    if not raw:
        return ""
    try:
        host = urlsplit(raw if "://" in raw else "https://" + raw).hostname or ""
    except ValueError:
        return ""
    return host.removeprefix("www.").rstrip(".")


def _same_official(url, domain):
    official = _host(domain)
    candidate = _host(url)
    return bool(official and candidate and
                (candidate == official or candidate.endswith("." + official)))


def _json(raw, fallback):
    try:
        obj = json.loads(raw or "")
        return obj if isinstance(obj, type(fallback)) else fallback
    except (ValueError, TypeError):
        return fallback


def provider_receipt_recovery(conn, customer_id, trial, *, repository=None, receipt_root=None):
    """Safe read-only hint for an owner-confirmed, potentially billed retry."""
    if (trial.get("stage")!="needs_human"
            or not str(trial.get("last_error") or "").startswith(
                "provider_receipt_unsettled:")):
        return {"available":False}
    from prospect_promotion_repository import PromotionRepository
    repo=repository or PromotionRepository(conn,dialect="sqlite")
    if repo.conn is not conn:raise ValueError("Intake receipt repository connection mismatch")
    if repo.index:
        from postgres_worker_paths import private_directory
        try:root=private_directory(receipt_root)
        except (OSError,ValueError) as exc:
            raise RuntimeError("Invalid PostgreSQL Intake receipt root") from exc
    else:
        import email_ai_provider as AIP
        root=AIP.RUNTIME_SETTINGS_PATH.parent/"provider_receipts"
    try:
        import provider_result_receipt as RECEIPTS
        row=repo.row("intake_progress_receipt",customer_id)
        if not row:
            return {"available":False}
        state=RECEIPTS.inspect(
            root,
            str(row["receipt_id"] or ""))
        return {"available":True,**state}
    except (OSError,ValueError,TypeError):
        return {"available":False}


def project(conn, customer_id: str, *, repository=None, receipt_root=None) -> dict | None:
    """Project the latest intake customer; only stored evidence can count."""
    from prospect_promotion_repository import PromotionRepository
    repo=repository or PromotionRepository(conn,dialect="sqlite")
    if repo.conn is not conn:raise ValueError("Intake progress repository connection mismatch")
    customer = repo.row("intake_progress_customer",customer_id)
    if not customer or customer["source_primary"] != "Customer Intake":
        return None
    customer = dict(customer)
    intake = repo.row("intake_progress_link",customer_id)
    if not intake:
        return None
    intake = dict(intake)
    curated_origin = {
        "manual_quick":"员工筛选后主动建档",
        "external_agent":"授权外部 Agent 筛选后提报（直接建档或已人工核实准入）",
    }.get(str(intake.get("source") or ""),"主动提报并通过客户接入审核")
    job = repo.row("intake_progress_job",customer_id)
    job = dict(job) if job else {}
    trial_row=repo.row("intake_progress_trial",customer_id)
    trial=dict(trial_row) if trial_row else {}
    deadline_dt=None
    try:
        deadline_dt=dt.datetime.fromisoformat(str(intake["created_at"])[:19])+dt.timedelta(minutes=30)
    except (ValueError,TypeError):
        pass
    deadline=deadline_dt.strftime("%Y-%m-%d %H:%M:%S") if deadline_dt else None
    result = _json(job.get("result_json"), {})
    official_403 = (
        job.get("status") in ("needs_human","retry")
        and "403" in str(job.get("last_error") or "")
    )
    alternate_403_recorded=bool(repo.row("intake_progress_www",job.get("id") or "")) if official_403 else False
    sitemap_recovery_recorded=bool(repo.row("intake_progress_sitemap",job.get("id") or "")) if (official_403 or job.get("status") in ("retry","running")) else False
    evidence = int(result.get("official_evidence") or 0)
    findings = result.get("official_findings") or []
    if not isinstance(findings, list):
        findings = []
    valid_findings = [x for x in findings if isinstance(x, dict)
                      and _same_official(x.get("site"),customer.get("domain"))]
    official_done = (job.get("status") == "done" and evidence > 0
                     and bool(valid_findings))
    verified_chain=(first_party_report_category(
        customer.get("profile_md"),customer.get("domain"),job.get("id"))
        if official_done else "")
    industry=first_party_category(valid_findings) or verified_chain
    technical_opportunities=_ptmeg_stabilizer_hypotheses(conn,verified_chain,repository=repo)
    # Procurement investigation is an independent evidence lane. The intake
    # company/website can be complete even if no real buyer mailbox exists.
    procurement_record=repo.row("intake_progress_procurement",customer_id)
    procurement=dict(procurement_record) if procurement_record else {}


    # Medium matches to a generic keyword such as "masterbatch" only establish
    # industry context. Not enough for product/SKU/application fit.
    strong = []
    for finding in valid_findings:
        for match in finding.get("product_matches") or []:
            if not isinstance(match,dict):
                continue
            if str(match.get("match_type") or "").lower() not in GOOD_MATCHES:
                continue
            refs=match.get("evidence") or []
            if not any(isinstance(ref,dict) and
                       _same_official(ref.get("source_url"),customer.get("domain"))
                       for ref in refs):
                continue
            code = str(match.get("product_code") or "").strip()
            if code and code not in strong:
                strong.append(code)

    # Failed official-domain probes may still reveal independent directory
    # leads. Those search hits are NOT first-party evidence or buyer facts.
    _secondary_hosts=set()
    _unreadable_hosts=set()
    for _attempt in (result.get("domain_resolution_attempts") or [])[-6:]:
        if not isinstance(_attempt,dict):
            continue
        for _src in (_attempt.get("secondary_source_candidates") or [])[:6]:
            if (isinstance(_src,dict)
                    and _src.get("verification")=="search_result_hint_only"
                    and _src.get("host")):
                _secondary_hosts.add(str(_src["host"]))
        for _rej in (_attempt.get("rejected") or [])[:10]:
            if (isinstance(_rej,dict)
                    and _rej.get("reason")=="official_site_unreadable"
                    and _rej.get("url")):
                _unreadable_hosts.add(str(_rej["url"]).split("/",3)[2])
    # Exact/strong brand-grade evidence from a fetched first-party page also
    # establishes a relevant product BUSINESS CATEGORY. Vietnamese SME pages
    # may not contain English terms like "polymer" or "antioxidant" in their
    # generic classification text. Listing a specific AO/UV/HALS grade is
    # stronger, but it NEVER proves a current PO or switching intention.
    if official_done and strong and not industry:
        industry=("官网明确列示聚合物添加剂产品线："+
                  ", ".join(strong[:3])+
                  "（仅说明经营相关产品，不代表当前采购需求）")

    import shared_business_evidence as SHARED
    external=SHARED.stored(conn,customer,repository=repo)
    external_ready=bool(external["ready"] and not (official_done and industry))
    if not industry and official_done:
        try:
            import lanjing_retained_ai_fit_service as RETAINED_FIT
            if RETAINED_FIT.positive_review(conn, customer_id):
                industry="AI 官网原文适配核验：潜在添加剂下游买方（非英文/非模板官网已锚定原文）"
        except Exception:
            pass
    if not industry and official_done and customer.get("source_primary") == "Prospect Discovery" and customer.get("source_ref"):
        try:
            import prospect_product_readiness_v3 as PPR
            cand_row = conn.execute("SELECT * FROM prospect_candidates WHERE id=?", (customer["source_ref"],)).fetchone()
            if cand_row:
                sv = PPR.semantic_verdict(conn, dict(cand_row))
                if sv and sv.get("decision") == "relevant_buyer":
                    industry="AI 官网原文语义核验：潜在添加剂下游买方"
        except Exception:
            pass
    if not industry and official_done:
        try:
            import prospect_research_ledger_v2 as LEDGER
            verified_rows = LEDGER.read_verified(conn, customer_id)
            if any(r.get("dimension") in ("category", "business") for r in verified_rows):
                industry="AI 深度研究原文核验：已确认主营业务与下游应用类别"
        except Exception:
            pass
    business_industry=industry or ("独立原文交叉核验："+", ".join(external.get("categories") or []) if external_ready else "")
    import owner_card_application_evidence as CARD_EVIDENCE
    owner_card_evidence=CARD_EVIDENCE.confirmed(conn,customer_id,repository=repo)
    manual_wechat_contacts=[dict(x) for x in repo.rows("intake_progress_wechat",customer_id)]
    contacts = [dict(x) for x in repo.rows("intake_progress_contacts",customer_id)]
    official_contacts = [x for x in contacts
                         if str(x.get("source") or "").startswith(ACCEPTED_SOURCE)
                         and _same_official(str(x["source"])[len(ACCEPTED_SOURCE):],
                                            customer.get("domain"))]
    verified_official_inbox=any(
        x.get("verify_result")=="通过" and x.get("email_mx")==1
        and bool(x.get("verified_at")) and not x.get("is_do_not_send")
        for x in official_contacts)
    accepted_buyer = [
        x for x in official_contacts
        if x.get("role_class") in BUYER_ROLES
        and bool(x.get("name")) and bool(x.get("email"))
        and x.get("verify_result") == "通过" and x.get("email_mx") == 1
        and bool(x.get("verified_at")) and not x.get("is_do_not_send")
    ]
    phone_card_leads=[
        x for x in contacts
        if (str(x.get("source") or "").startswith(
                "Customer Intake business card:")
            and str(x.get("phone") or "").strip()
            and not str(x.get("email") or "").strip())
    ]
    hold = bool(customer.get("excluded"))
    technical_hold = (hold and customer.get("status") == "待背调"
                      and customer.get("exclude_reason") == INTAKE.HOLD)
    conflicts = bool(customer.get("merged_into"))
    stages = [
        {
            "key": "identity", "label": "公司建档与归属",
            "done": bool(customer.get("name") and customer.get("country")
                         and customer.get("owner_user_id")) and not conflicts,
            "detail": ("已记录公司名称、国家和负责人；官网仍待独立核验" if not customer.get("domain") else "已保存候选官网和公司归属") if customer.get("owner_user_id")
                      else "缺客户归属/国家/公司名称，需完成建档",
            "next": "补全公司名、国家和负责人；官网另行核验",
        },
        {
            "key": "official", "label": "企业原始证据采集" if SHARED.enabled() else "官网原始证据采集",
            "done": bool(official_done or external_ready),
            "detail": (f"已采集 {evidence} 条官网证据（首轮采集完成，不代表商业背调完成）"
                       if official_done else
                       "独立公共原文已交叉核实企业身份及业务；官网未核实，不等于采购或邮箱证明" if external_ready else
                       ("官网暂不可读取；保留 "
                         +str(len(_secondary_hosts))+" 条不同域名第三方企业目录线索、"
                         +str(len(_unreadable_hosts))+" 个不可读官网候选；"
                         "均不代表官网身份已核实"
                         if (_secondary_hosts or _unreadable_hosts) else
                         "尚未采集到足够的官网原文证据")),
            "next": ("Worker 自动排队/重试，需关注官网可访问性"
                     if job.get("status") in (None,"pending","retry","running")
                     else "官网研究需处理采集失败或缺失的证据"),
        },
        {
            "key": "industry", "label": "企业业务初步识别",
            "done": bool((official_done and industry) or external_ready),
            "detail": (f"官网初步行业分类：{industry}（待商业适配复核）"
                       if official_done and industry else business_industry if external_ready else "缺少可靠原文支持的行业识别"),
            "next": "核实客户是否为添加剂原料的潜在采购方，而非同业供应商",
        },
        {
            "key": "product", "label": "具体产品与应用证据",
            "done": bool(strong or owner_card_evidence),
            "detail": (("名片直接交流证据（已由负责人确认）："
                       +", ".join(x["product_code"]+" 表示兴趣" for x in
                                 owner_card_evidence[:3])
                       +"；技术适用性、当前订单及报价均需重新确认")
                       if owner_card_evidence else
                       "官网发现较具体的产品匹配："+", ".join(strong[:4])
                       if strong else
                       ("官网已证明 PTMEG 生产；AO-264/BHT 是待验证稳定剂应用假设，"
                        "不是该厂采购或使用记录" if technical_opportunities else
                        "只有行业或泛产品关键词；不能证明某个添加剂牌号被实际采购")),
            "next": "继续核实官网明确的功能母粒/配方应用和对应原料类别，不得编造采购牌号",
        },
        {
            "key": "buyer_contact", "label": "采购/技术联系人核验",
            "done": bool(accepted_buyer),
            "detail": (f"有 {len(accepted_buyer)} 位官网来源且核验通过的采购/技术联系人"
                       if accepted_buyer else
                       f"名片有 {len(manual_wechat_contacts)} 位具名微信联系人（可人工审核消息；未核验账号活跃/采购职责）；" if manual_wechat_contacts else
                       f"名片电话联系人已保存 {len(phone_card_leads)} 人，但邮箱与采购身份未证实；" if phone_card_leads else f"官网联系人候选 {len(official_contacts)} 个；"
                       "缺少核验通过的具名采购/技术联系人（通用邮箱不等于采购负责人）"),
            "next": ("独立核验名片联系人，查找公开可信邮箱；不猜邮箱或认定WhatsApp已注册" if phone_card_leads else "查找具名采购/技术人员，核验邮箱来源与可用性；通用邮箱仅作备用转介"),
        },
    ]
    completed=sum(bool(stage["done"]) for stage in stages)
    for stage in stages:
        stage["first_touch_required"]=stage["key"] in (
            "identity","official","industry")
    percent=completed*100//len(stages)
    missing=[{"key":s["key"],"label":s["label"],"next":s["next"]}
             for s in stages if not s["done"]]

    legacy_copy_recovery_eligible=(
        trial.get("stage")=="needs_human" and
        (trial.get("last_error") or "") in (
            "copy_generation:provider_copy_rejected",
            "copy_generation:provider_copy_rejected_cached") and
        int(trial.get("attempts") or 0)<3)
    research_error=str(job.get("last_error") or "")
    oversized_official_page="official document exceeds size cap" in research_error
    oversized_recovery_queued=(
        job.get("status") in ("pending","retry","running")
        and research_error in (
            "larger_official_html_ceiling_v1",
            "bounded_stream_semantic_html_v1"))
    if trial.get("stage")=="awaiting_approval" and trial.get("outbox_id"):
        state="trial_draft_waiting_review"
        headline="已转为试探性首封邮件，等待人工审批"
        next_owner="销售负责人审核首封邮件；不得自动发送"
    elif trial.get("stage")=="manual_first_touch_authorized":
        state="trial_manual_draft_allowed"
        headline="归属负责人已核准首封准入，CRM Worker 正在自动准备待审批邮件"
        next_owner="等待 CRM Worker 校验官方邮箱、历史禁联和 AI 文案后自动生成首封草稿；只有最终发信需你审核"
    elif legacy_copy_recovery_eligible:
        state="trial_policy_recovery_pending"
        headline="旧首封文案被拒，已具备新策略的一次受控恢复机会"
        next_owner=("AI Worker 下次调度采用不同的官网通用邮箱询需策略重试一次；"
                    "不删除旧拒绝记录，也不跳过文案风险审核")
    elif (trial.get("stage")=="needs_human" and
          str(trial.get("last_error") or "").startswith("provider_receipt_unsettled:")):
        state="trial_provider_recovery_pending"
        headline="AI Provider 请求中断，CRM Worker 正在自动恢复"
        next_owner="CRM Worker 自动复用有效结果或按用量限额补试一次；无需人工确认"
    elif oversized_recovery_queued and not official_done:
        state="official_oversize_recovery_queued"
        headline="官网原始网页体积过大，已进入改进提取策略的受控重试"
        next_owner=("CRM Worker 对官方页面进行有界流式读取、过滤脚本样式后提取正文；"
                    "只有采集到可核验的官方证据才会增加进度，不会解除禁发或自动发信")
    elif oversized_official_page and not official_done:
        state="official_oversize_fetch_failed"
        headline="官网页面超过抓取大小上限，自动研究已停止"
        next_owner=("技术原因：官网文档超过当前安全读取上限；"
                    "需要新的受控采集策略或补充可核验的同域官方子页面，"
                    "不是客户行业不匹配，也不是确认无采购意向")
    elif trial.get("stage")=="card_phone_research_deferred":
        if official_done:
            state="intake_card_phone_procurement_research"
            research_status=procurement.get("status")
            if research_status=="done_no_buyer":
                headline="官网已核实；六类来源初查无可靠采购邮箱，已安排冷却复查"
            elif research_status=="done":
                headline="官网已核实；采购联系人线索已归档，仍待邮箱与角色核验"
            elif research_status in ("retry","deferred"):
                headline="官网已核实；采购联系人调查因来源或额度问题延期"
            else:
                headline="公司官网已核实；名片只有电话，采购邮箱专项查证待完成"
            next_owner=(
                "CRM 自主执行公开采购联系人六类来源复核及到期再查；"
                "PTMEG 稳定剂只作为待核验的技术问题。找到可靠邮箱后"
                "仍须独立核验来源、MX、历史禁联和邮件事实，"
                "只能生成待人工审批首封；不猜测名片人邮箱，"
                "不推定购买 AO-264。")
        else:
            state="intake_card_phone_only_evidence_pending"
            headline="名片电话已保存；待核实邮箱与添加剂业务关联，暂不能生成邮件"
            next_owner=("名片已形成联系人记录；官网、韩国企业登记和行业目录仍独立定期复核。"
                        "核实企业身份、产品适配和可靠邮箱后进入待审批首封。"
                        "不猜邮箱，不把手机号当作WhatsApp已注册。")
    elif trial.get("stage")==CARD_EVIDENCE.MANUAL_READY_STAGE and owner_card_evidence:
        state="manual_wechat_review_ready"
        headline="名片直接需求已核实；微信首封人工审核待办已建立"
        next_owner=("优先审核已有具名微信联系人的首封内容并手动联系；"
                    "CRM 不会自动发送微信，不认定手机号已开通WhatsApp。"
                    "采购岗位和邮箱继续独立调查；不得沿用历史手写报价。")
    elif trial.get("stage")=="card_first_touch_pending":
        state="intake_named_card_contact_verification"
        headline="已找到名片具名联系人，官网未查到也正在独立核验邮箱及准备待审首封"
        next_owner=(
            "CRM Worker 先核验名片个人邮箱语法/MX、真实禁联与历史记录；"
            "确认通过后仅生成待人工审批首封。官网仍独立搜索，不推定个人归属、"
            "任职、具体采购型号或当前需求；不能自动发送。")
    elif trial.get("stage")=="evidence_insufficient_no_domain":
        state="auto_domain_evidence_exhausted"
        headline="官网身份证据未建立；已退出重复研究队列"
        next_owner=("CRM 不再反复执行同一搜索；如外部Agent新增有效来源，"
                    "研究会立即恢复。此客户不可发信，不需要人工找邮箱")
    elif trial.get("stage")=="evidence_insufficient_no_contact":
        state="auto_contact_evidence_exhausted"
        headline="邮箱一手来源仍未证实；已退出重复研究队列"
        next_owner=("新官网证据或联系人将立即触发重新核验；"
                    "现有外部邮箱仅保留为线索，不解除禁发")
    elif trial.get("stage")=="domain_research_pending":
        state="auto_official_domain_research"
        headline="CRM 正在自动寻找并核验企业官网，不需人工找域名"
        next_owner=("已改用独立的本地化搜索策略；海关目录仅作为线索，"
                    "需官网原文证明真实公司身份才能继续联系人和首封流程")
    elif trial.get("stage")=="auto_deferred_no_domain":
        state="auto_official_domain_refresh_scheduled"
        headline="官网尚未核实，CRM 安排短期有界复查"
        next_owner=("不要求人工补建邮箱；CRM 继续定期核验公司实体与官网，"
                    "没有第一方证明时不能生成可发送开发信")
    elif trial.get("stage")=="contact_research_pending":
        state="auto_contact_research"
        headline="CRM 自动补查官网采购/转介邮箱，无需人工找联系人"
        next_owner=("官网企业邮箱将自动查找和校验；找到可用邮箱后，自动执行 MX、"
                    "禁联及开发信生成门禁，仅发信须由你审批")
    elif trial.get("stage")=="auto_deferred_no_contact":
        state="auto_contact_refresh_scheduled"
        headline="暂未找到可核验企业邮箱，已自动暂缓并安排复核"
        next_owner=("CRM 按24小时短周期限次复查官网；新增证据立即恢复。"
                    "没有可靠收件人时不得猜测或发送")
    elif trial.get("stage")=="qev_wait":
        state="auto_qev_verification_waiting"
        headline="等待独立邮箱核验，尚未调用写信 AI"
        next_owner="邮箱核验完成后自动恢复前置检查，不消耗写信重试次数。"
    elif trial.get("stage")=="qev_evidence_review":
        state="qev_evidence_review"
        headline="邮箱风险证据待复核"
        next_owner="等待新的独立证据或合格替代联系人，不重复付费核验。"
    elif trial.get("stage")=="category_evidence_waiting":
        state="auto_business_category_evidence_waiting"
        headline="企业身份线索已保存，仍缺可靠的添加剂相关业务证据"
        next_owner=("30分钟只是研究时限，不构成人工写信要求；"
                    "已有证据不足以判断此企业是潜在添加剂采购方。"
                    "新增同域官网业务资料后 Worker 自动重新评估；"
                    "当前不生成没有真实切入点的开发邮件。")
    elif trial.get("stage")=="needs_human":
        state=("official_403_recovery_queued"
               if sitemap_recovery_recorded and job.get("status") in ("retry","running")
               else "trial_needs_human")
        if state=="official_403_recovery_queued":
            headline="官网受阻，Worker 已排队通过站点地图及公开子页面恢复取证"
            next_owner="Worker 自主核实页面；核验成功前仍不得批准或发送新邮件"
        else:
            headline=("官网自动访问被拒绝（HTTP 403），尚不是客户商业排除"
                      if official_403 else
                      "限时研究已完成判定，存在需要人工处理的硬门禁或依赖故障")
            next_owner=(
                "CRM 将受控尝试同域官网及站点地图；不自行确认产品或放行邮件"
                if official_403 and not alternate_403_recorded else
                "同域及官网子页面研究仍受阻，需补可核实的官方资料；不代表客户无效"
                if official_403 else
                "人工处理："+str(trial.get("last_error") or "缺少可靠安全条件"))
    elif conflicts or (hold and not technical_hold):
        state="blocked"
        headline="存在其他排除或合并限制，不能自动开发"
        next_owner="人工处理禁联/合并限制"
    elif job.get("status") in ("running",):
        state="researching"
        headline="官网研究进行中"
        next_owner="AI Worker 正在执行"
    elif job.get("status") in ("pending","retry") or not job:
        state="queued"
        headline=("官网研究待重试" if job.get("status")=="retry"
                  else "等待 AI Worker 官网研究")
        next_owner="AI Worker 已排队或待重试"
    elif job.get("status") == "needs_human":
        state="needs_human"
        headline="官网研究受阻，需要人工处理"
        next_owner="需人工处理官网研究失败"
    elif completed == len(stages):
        state="review_required"
        headline="研究检查项已齐，等待商业准入复核"
        next_owner="需人工商业准入审核（不可自行解禁）"
    else:
        state="evidence_gap"
        headline="官网初筛已完成，仍有深度核验缺项"
        next_owner="CRM 将限时核验官方企业邮箱与安全门禁，尝试生成待审批首封；不要求具体采购牌号或具名采购人"
    last_trial_error=str(trial.get("last_error") or "")
    if oversized_recovery_queued and not official_done:
        trial_blocker_detail=(
            "根因：此前官网下载超过旧体积上限，官方原文未能保存；"
            "后续的 company_category_not_established 只是依赖结果。"
            "Worker 将限次复核，仍须独立第一方证据及邮件人工审批。")
    elif trial.get("stage") in (
            "domain_research_pending","auto_deferred_no_domain",
            "evidence_insufficient_no_domain"):
        trial_blocker_detail=(
            "现有贸易/海关记录没有独立证明官网域名。"
            "CRM 自动搜索公司官网并有限复查；不得将目录网站或相似集团"
            "直接冒认为客户官网，也不将研究缺口标成人工待办。")
    elif trial.get("stage") in (
            "contact_research_pending","auto_deferred_no_contact",
            "evidence_insufficient_no_contact"):
        trial_blocker_detail=(
            "尚无可验证的官网企业邮箱。这是 CRM 自动研究依赖，"
            "不要求员工人工查找。系统短周期有限补查或按新增证据即时恢复，"
            "保留 MX、禁联及最终邮件审批门禁。")
    elif trial.get("stage")=="category_evidence_waiting":
        trial_blocker_detail=(
            "现有一手资料尚不足以确认其塑料、橡胶、母粒等添加剂采购相关业务；"
            "属于证据等待，不是确认无采购意向，也不是人工审批要求。"
            "仍保留当前技术暂挂，官网证据实质变化后自动恢复资格判断。")
    elif oversized_official_page and not official_done:
        trial_blocker_detail=(
            "根因：官方 HTML 超过采集上限（official document exceeds size cap）；"
            "公司品类尚未独立核验，company_category_not_established 不是行业否定结论。")
    elif "provider_copy_rejected_cached" in last_trial_error:
        trial_blocker_detail=(
            "旧 AI 首封文案未通过安全审核，重复相同输入的生成已被缓存阻止；"
            "仅当事实或策略实质变化时才可重新生成，与具名采购人/产品型号无关。")
    elif "provider_copy_rejected" in last_trial_error:
        trial_blocker_detail="AI 首封文案风险审核未通过，需修订策略或处理真正的内容风险。"
    elif "history_suppression" in last_trial_error:
        trial_blocker_detail="历史禁联记录检查暂不可用，尚不能排除真实禁联风险。"
    elif ("provider_receipt_unsettled" in last_trial_error or
          last_trial_error=="copy_generation:provider_error"):
        # Explain this particular runtime failure from an immutable audit
        # record, not from an invented hard gate about buyer contact/SKUs.
        provider_error=""
        try:
            provider_row=repo.row("intake_progress_provider_error",customer_id)
            provider_error=str(provider_row["error"] or "") if provider_row else ""
        except Exception:
            if repo.index:raise
            pass
        if ("in flight or interrupted" in provider_error or
                "provider_receipt_unsettled" in last_trial_error):
            trial_blocker_detail=(
                "AI Provider 回执待自主恢复：优先复用有效输出；确认旧进程结束且无输出后，"
                "CRM Worker 在预算和单请求重试上限内自动补试。无需逐客户人工操作。")
        else:
            trial_blocker_detail="AI Provider 调用失败；属于生成服务故障，不是客户商业适配门禁。"
    elif official_403:
        trial_blocker_detail=(
            "官网阻止自动抓取（HTTP 403），不是产品不匹配或退订。"
            "仅有 Agent 提供的说明不能充当官网独立核验；"
            "CRM 限次尝试同域 www 和官方站点地图子页面，仍失败则保留安全暂挂。"
        )
    else:
        trial_blocker_detail=last_trial_error[:250]

    # Reaching 100% never overrides suppression, initial outreach gates or
    # human review. This v1 is a read model, not a new permission grant.
    ready_for_outreach = False
    permission = ("仅可人工审核试探首封，不得自动发信"
                  if state=="trial_draft_waiting_review" else
                  "CRM Worker 自动准备首封草稿，生成后仍须人工审核发送"
                  if state=="trial_manual_draft_allowed" else
                  "暂禁止直接发信；正进行限时试探首封准备")
    next_requirements = [
        "优先确认客户官网及业务品类与澜晶产品方向相关",
        "官网公开企业邮箱经独立 MX 核验通过；不强制具名采购人",
        "确认不存在明确禁联、硬退信、重复客户和历史联系人限制",
        "生成不臆测采购需求的首封邮件，最终必须由人工审批",
    ]
    return {
        "version": VERSION,"customer_id":customer_id,"source":"customer_intake",
        "curation_label":curated_origin,
        "curation_policy":"主动筛选客户：优先首封安全核验，完整研发/采购背景可后续补充",
        "curation_is_evidence_verified":False,
        "intake_official_email_hint_present":bool(intake.get("official_contact_email")),
        "intake_official_page_hint_present":bool(intake.get("official_contact_url")),
        "progress_percent":percent,"completed":completed,"total":len(stages),
        "stages":stages,"missing":missing,"state":state,"headline":headline,
        "next_action_owner":next_owner,
        "next_action_scheduled":(
            state in {"auto_qev_verification_waiting","trial_policy_recovery_pending","trial_manual_draft_allowed",
                      "auto_business_category_evidence_waiting",
                      "official_403_recovery_queued","trial_provider_recovery_pending",
                      "auto_contact_research","auto_contact_refresh_scheduled",
                      "auto_official_domain_research",
                      "auto_official_domain_refresh_scheduled"} or
            (state in {"queued","researching","evidence_gap"}
             and trial.get("stage") in (None,"pending","retry"))),
        "business_evidence_basis":"official_original" if official_done and industry else "independent_original_profiles" if external_ready else "insufficient",
        "independent_business_evidence":SHARED.context(conn,customer,repository=repo) if external_ready else None,
        "trial_stage":trial.get("stage") or "not_started",
        "trial_attempts":trial.get("attempts") or 0,
        "trial_outbox_id":trial.get("outbox_id"),
        "trial_last_error":trial.get("last_error"),
        "auto_contact_next_check_at":(
            trial.get("next_attempt_at")
            if trial.get("stage") in ("auto_deferred_no_contact",
                                     "auto_deferred_no_domain") else None),
        "provider_receipt_recovery":provider_receipt_recovery(
            conn,customer_id,trial,repository=repo,receipt_root=receipt_root),
        "trial_blocker_detail":trial_blocker_detail,
        "trial_official_inbox_verified":verified_official_inbox,
        "trial_first_touch_research_checks_passed":(
            all(s["done"] for s in stages[:3]) and verified_official_inbox),
        "trial_decision_due_at":deadline,
        "trial_ready_for_review":state=="trial_draft_waiting_review",
        "trial_manual_draft_allowed":state=="trial_manual_draft_allowed",
        "trial_soft_gates":["exact_sku_not_required","named_buyer_not_required",
                            "purchasing_history_not_required"],
        "job_status":job.get("status") or "not_queued",
        "official_site_http_403":official_403,
        "official_site_403_variant_tried":alternate_403_recorded,
        "official_site_403_sitemap_attempted":sitemap_recovery_recorded,
        "attempts":job.get("attempts") or 0,
        "last_worker_at":job.get("updated_at"),
        "next_retry_at":job.get("due_at") if job.get("status") in ("retry","auto_deferred") else None,
        "last_error":job.get("last_error"),
        "official_contact_candidates":len(official_contacts),
        "verified_named_buyers":len(accepted_buyer),
        "product_evidence_count":len(strong)+len(owner_card_evidence),
        "owner_confirmed_card_interests":[
            {"product_code":x["product_code"],"source_kind":x["source_kind"],
             "separate_need":x["separate_need"],"contact_id":x["contact_id"],
             "manual_task_id":x["manual_task_id"]}
            for x in owner_card_evidence],
        "manual_wechat_contact_candidates":[{"id":x["id"],"name":x["name"],
                                              "wechat":x["wechat"]}
                                             for x in manual_wechat_contacts],
        "technical_application_opportunities":technical_opportunities,
        "procurement_research_status":procurement.get("status") or "not_started",
        "procurement_research_attempts":procurement.get("attempt_count") or 0,
        "procurement_next_due_at":procurement.get("next_due_at"),
        "research_checks_complete":completed==len(stages),
        "eligible_for_manual_admission_review":completed==len(stages) and not conflicts,
        "ready_for_outreach":ready_for_outreach,
        "outreach_permission":permission,
        "technical_hold":technical_hold,
        "customer_excluded":hold,
        "admission_state":"manual_admission_not_completed",
        "next_requirements":next_requirements,
        "eta":("官网自动复核时间："+str(job.get("due_at"))
               if trial.get("stage")=="auto_deferred_no_domain" else
               "联系人自动复核时间："+str(trial.get("next_attempt_at"))
               if trial.get("stage")=="auto_deferred_no_contact" else
               "正在自动核验官网域名（需真实第一方证据）"
               if trial.get("stage")=="domain_research_pending" else
               "官网邮箱与首封自动准备中（必须通过校验才生成待审批草稿）"
               if trial.get("stage")=="contact_research_pending" else
               "限时核验决策期限："+deadline+
               "；这是转人工或待审批的截止目标，不是保证发信时间"
               if deadline else "暂无核验截止时间"),
        "progress_explanation":"百分比仅表示五个可验证的研究检查项覆盖率；不是采购概率、商业认可度或发信许可。",
        "no_auto_release":True,"no_auto_send":True,
    }
