"""AQ-02C human-only category-promotion preflight. Never authorizes outbound."""
from __future__ import annotations

import datetime
import json
from urllib.parse import urlparse

import company_runtime_scope as CRS
import prospect_category_fit_service as PCFS
import lanjing_contact_priority as PURPOSE

VERSION = "aq02c-human-category-v1"
VALID_BUYER_FITS = {"target_buyer", "distributor_buyer"}
VALID_ROLES = {"procurement", "supply_chain", "rd", "technical", "product", "management"}
ALLOWED_HARD_BLOCKS = {
    "缺少产品匹配证据",
    "候选处于暂缓状态，请先恢复审核状态",
}
OLD_HOLD_OUTCOME = "relevant_gateway_guard_blocked"
HOLD_CAUSE_MARKER = "Promotion Guard 尚未满足：缺少产品匹配证据"
AUDIT_MAX_AGE_DAYS = 90
PILOT_CANDIDATES = {"PRO-0008", "PRO-0020", "PRO-0026"}
REQUIRED_CONFIRMATION = "我确认仅按产品类别建立客户档案，不代表客户采购具体牌号，也不授权自动外联"


def _host(raw: str | None) -> str:
    try:
        url = str(raw or "")
        if "://" not in url:
            url = "https://" + url
        return (urlparse(url).hostname or "").lower().removeprefix("www.").strip(".")
    except ValueError:
        return ""


def eligible_contact(contact: dict, domain: str) -> bool:
    """Only independently verified, accepted official-company email channels."""
    if not PURPOSE.prospect_referral_eligible(contact):return False
    company = _host(domain)
    email = str(contact.get("email") or "").strip().lower()
    email_domain = email.rsplit("@", 1)[-1] if email.count("@") == 1 else ""
    source = _host(contact.get("source_url"))
    if not company or not email_domain or email_domain != company:
        return False
    if not source or source != company:
        return False
    if not str(contact.get("source_type") or "").startswith("company_"):
        return False
    if contact.get("verification_status") != "accepted":
        return False
    return bool(contact.get("is_gateway") or PURPOSE.effective_prospect_role(contact) in VALID_ROLES)


def evaluate(conn, candidate: dict, guard: dict, *, now: str) -> dict:
    cid = candidate["id"]
    reasons: list[str] = []
    shadow = PCFS.read_shadow(conn, cid)
    accepted = [dict(row) for row in conn.execute(
        "SELECT * FROM prospect_contacts WHERE candidate_id=? AND verification_status='accepted'",
        (cid,),
    )]
    contacts = [row for row in accepted if eligible_contact(row, candidate.get("domain") or candidate.get("website"))]
    excluded = [row["id"] for row in accepted if row["id"] not in {c["id"] for c in contacts}]
    if CRS.active_company() != "LANJING":
        reasons.append("仅澜晶独立工作区允许该类别审核")
    if cid not in PILOT_CANDIDATES:
        reasons.append("AQ-02C 当前仅开放冻结样本中的三家人工审批候选")
    if not shadow or shadow.get("version") != PCFS.VERSION:
        reasons.append("缺少当前版本的 AQ-02B 影子审核")
    else:
        if shadow["verdict"] != "can_develop" or shadow["identity_state"] != "verified_official":
            reasons.append("业务或独立主体核验未通过")
        if not shadow["categories"]:
            reasons.append("缺少明确的产品类别/应用证据")
        if shadow["purchase_proof"] or not shadow["advisory_only"]:
            reasons.append("影子证据边界异常")
        if not all(
            _host(e.get("source_url")) == _host(candidate.get("domain") or candidate.get("website"))
            and bool(e.get("excerpt")) and e.get("purchase_proof") is False
            and e.get("sku_proof") is False
            for e in shadow["evidence"]
        ):
            reasons.append("影子来源与当前官网不一致或证据边界无效")
        try:
            recorded = conn.execute(
                "SELECT reviewed_at FROM prospect_category_fit_shadow WHERE candidate_id=?",
                (cid,),
            ).fetchone()
            stamp = datetime.datetime.fromisoformat(recorded["reviewed_at"])
            now_dt = datetime.datetime.fromisoformat(str(now)[:19])
            if stamp > now_dt + datetime.timedelta(minutes=10) or (now_dt - stamp).days > AUDIT_MAX_AGE_DAYS:
                reasons.append("影子审核已过期或时间异常")
        except (ValueError, TypeError, KeyError):
            reasons.append("审核时间无法确认")
    if candidate.get("buyer_fit") not in VALID_BUYER_FITS:
        reasons.append("仅限已核验的实际采购商或添加剂分销商")
    if candidate.get("country_validation_status") != "confirmed":
        reasons.append("国家/目标法律主体未核验确认")
    if guard.get("company_identity_quality", {}).get("suspicious"):
        reasons.append("企业主名称身份检查未通过")
    if guard.get("duplicate_customer_id"):
        reasons.append("正式 CRM 存在重复客户")
    if guard.get("product_matches"):
        reasons.append("已有 SKU 匹配，请使用常规晋升")
    if guard.get("override_blocks"):
        reasons.extend(guard["override_blocks"])
    for block in guard.get("hard_blocks") or []:
        if block not in ALLOWED_HARD_BLOCKS:
            reasons.append(block)
    if "缺少产品匹配证据" not in (guard.get("hard_blocks") or []):
        reasons.append("类别通道只适用于无具体 SKU 匹配证据的候选")
    if candidate.get("discovery_status") == "on_hold":
        if not __import__("prospect_product_readiness_v3").is_category_only_hold(candidate):
            reasons.append("仅允许解除由产品证据门禁自动产生的暂缓；其他暂缓不能绕过")
    elif candidate.get("discovery_status") not in {"qualified", "discovered"}:
        reasons.append("审核状态不允许类别晋升")
    if not contacts:
        reasons.append("缺少独立 accepted 且域名一致的官网邮箱转介/业务联系人")
    grade = conn.execute(
        "SELECT grade FROM prospect_quality_scores WHERE candidate_id=?", (cid,),
    ).fetchone()
    if not grade or grade["grade"] != "B":
        reasons.append("仅限当前经审核的 V3 B 级固定样本")
    # Review requests are immutable by hash: changes to evidence invalidate old confirmations.
    return {
        "candidate_id": cid, "version": VERSION, "eligible": not reasons,
        "reasons": list(dict.fromkeys(reasons)),
        "review_hash": (shadow or {}).get("review_hash"),
        "verdict": (shadow or {}).get("verdict"),
        "canonical_name": (shadow or {}).get("canonical_name"),
        "categories": (shadow or {}).get("categories") or [],
        "eligible_contact_ids": [c["id"] for c in contacts],
        "excluded_accepted_contact_ids": excluded,
        "requires_explicit_human_confirmation": True,
        "acknowledgement": REQUIRED_CONFIRMATION,
        "sku_purchase_proven": False,
        "automatic_promotion": False,
        "outbound_authorized": False,
        "current_hard_blocks": guard.get("hard_blocks") or [],
    }
