"""Preserve prospect research at the CRM promotion boundary.

The readable profile is source-labelled and compact. A separate immutable
customer-bound snapshot retains the *complete* prospect evidence, including
unaccepted contacts, without treating them as verified CRM relationships.
Neither operation authorizes customer contact or outbound email.
"""
from __future__ import annotations

import hashlib
import json
import re

from db import now_str

VERSION = "prospect-crm-research-v1"
MAX_PROFILE_CHARS = 60000


def _line(value, limit=500):
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return text[:limit] + ("…" if len(text) > limit else "")


def _values(items, limit=12):
    if isinstance(items,str):
        items=[items]
    if not isinstance(items,(list,tuple)):
        return ""
    return ", ".join(_line(x, 90) for x in items[:limit] if x)


def _json(value, default=None):
    try:
        data=json.loads(value or "null") if isinstance(value,(str,bytes)) else value
        return data if isinstance(data,(dict,list)) else (default if default is not None else {})
    except (TypeError,ValueError,json.JSONDecodeError):
        return default if default is not None else {}


def _research_contacts(conn, prospect_id):
    return [dict(r) for r in conn.execute(
        """SELECT * FROM prospect_contacts WHERE candidate_id=?
           ORDER BY is_primary DESC,confidence DESC,created_at,id""",
        (prospect_id,))]


def _timing_signals(conn, prospect_id):
    return [dict(r) for r in conn.execute(
        """SELECT * FROM prospect_timing_signals WHERE candidate_id=?
           ORDER BY created_at,id""",(prospect_id,))]


def _recent_signal(evidence, kind):
    for ev in reversed(evidence):
        if ev.get("evidence_type")==kind:
            return _json(ev.get("metadata_json"))
    return {}


def _profile(candidate, evidence, matches, contacts, timing, category_check,
             *, promotion_note=""):
    pid=candidate["id"]
    app=_recent_signal(evidence,"application_signal")
    purchase=_recent_signal(evidence,"purchase_signal")
    lines=[
        "# 潜客研究移交 · "+_line(candidate.get("company_name"),160),
        "",
        f"- 来源潜客：{pid}；资料类别：{VERSION}；入库时研究快照",
        "- **重要：**官网出现的产品类别、应用推断、AI 候选型号和公开搜索线索都不是已证实的采购或合作关系。",
        "- 本档案是内部研究，不代表已取得客户回复、报价请求或发送授权；原始证据全文保存在客户关联的研究快照中。",
        "",
        "## 企业身份与业务背景",
        f"- 名称：{_line(candidate.get('company_name'),180)}",
        f"- 官网：{_line(candidate.get('website'),300) or '待核实'}；域名：{_line(candidate.get('domain'),180) or '待核实'}",
        f"- 国家：{_line(candidate.get('country')) or '待核实'}；国家核验：{_line(candidate.get('country_validation_status')) or 'unknown'}",
        f"- 企业类别（内部分类）：{_line(candidate.get('company_type')) or '待判定'}；Buyer ICP：{_line(candidate.get('buyer_fit')) or 'unknown'}",
    ]
    for label,key in (("公司描述","description"),("买家属性依据","buyer_fit_reason"),
                      ("国家核验依据","country_validation_reason"),
                      ("研究优先级说明","review_priority_reason")):
        if candidate.get(key): lines.append(f"- {label}：{_line(candidate[key],900)}")
    if candidate.get("linkedin_url"):
        lines.append("- LinkedIn："+_line(candidate["linkedin_url"],300))
    if promotion_note:
        lines.extend(["","## 入库时人工/系统审核记录","- "+_line(promotion_note,1700)])
    if category_check:
        lines.extend(["","## 入库审核的类别范围",
                      "- 已核验的类别准入："+(_values(category_check.get("categories")) or "未标记"),
                      "- 这是**类别开发资格**，不是具体型号采购证明；原始审核哈希："+_line(category_check.get("review_hash"),100)])

    lines.extend(["","## 应用与采购证据（不同可信度）"])
    if app:
        lines.append("- 官网应用匹配："+_line(app.get("strength") or "未评级",60)+
                     "；树脂："+(_values(app.get("resins")) or "未知")+
                     "；应用："+(_values(app.get("applications")) or "未知"))
        lines.append("- 应用推断类别："+(_values(app.get("category_hypotheses")) or "无"))
        if app.get("interpretation"):
            lines.append("- 研究解释（推断）："+_line(app["interpretation"],1000))
        for item in (app.get("candidate_products") or [])[:15]:
            if isinstance(item,dict):
                lines.append("- 候选产品（仅适配假设）："+
                             _line(item.get("product_code") or item.get("code"),100)+
                             "；"+_line(item.get("reason") or item.get("rationale"),300))
            else:
                lines.append("- 候选产品（仅适配假设）："+_line(item,150))
    if purchase:
        level=_line(purchase.get("level") or "P0",30)
        verified=bool(purchase.get("has_confirmed_trade_buyer"))
        lines.append(f"- 采购证据等级：{level}；真实贸易买家证据："+
                     ("有独立验证标记（仍须核验原始单据）" if verified else "未证实"))
        lines.append("- 采购判断："+_line(purchase.get("interpretation"),1100))
        strongest=purchase.get("strongest") or {}
        if isinstance(strongest,dict) and strongest:
            lines.append("- 最强来源："+_line(strongest.get("reason"),500)+
                         "；"+_line(strongest.get("source_url"),300))
    if not app and not purchase:
        lines.append("- 尚无结构化 HQ-03 应用/采购证据，不得据此断言采购意向。")

    lines.extend(["","## 产品匹配与类别机会"])
    if matches:
        for m in matches[:50]:
            lines.append("- 潜客产品匹配（不是采购证明）："+
                         _line(m.get("product_code"),100)+
                         "；类型 "+_line(m.get("match_type"),70)+
                         "；理由 "+_line(m.get("reason"),400)+
                         "；证据数 "+str(int(m.get("evidence_count") or 0)))
    else:
        lines.append("- 没有经过核验的具体型号匹配；不得把 AI 候选产品写成客户已询价型号。")
    categories=[e for e in evidence if e.get("evidence_type")=="category_opportunity"]
    for ev in categories[:35]:
        meta=_json(ev.get("metadata_json"))
        lines.append("- 类别机会（推断）："+_line(meta.get("category") or ev.get("source_title"),110)+
                     "；来源 "+_line(ev.get("source_url"),270)+
                     "；证据 "+_line(ev.get("id"),65)+
                     "；置信度 "+str(ev.get("confidence") if ev.get("confidence") is not None else "未知"))

    lines.extend(["","## 时机与动态信号（公开来源，不代表已确认需求）"])
    if not timing:
        lines.append("- 暂无时机信号。")
    for signal in timing[:35]:
        lines.append("- "+_line(signal.get("signal_type"),100)+
                     "；日期 "+_line(signal.get("signal_date") or "未注明",45)+
                     "；来源 "+_line(signal.get("source_url"),280)+
                     "；置信度 "+str(signal.get("confidence") if signal.get("confidence") is not None else "未知")+
                     "；记录 "+_line(signal.get("id"),70))

    lines.extend(["","## 联系人研究"])
    accepted=[x for x in contacts if x.get("verification_status")=="accepted"]
    unverified=[x for x in contacts if x.get("verification_status")!="accepted"]
    lines.append(f"- 已接受候选 {len(accepted)} 位；未接受/待核验 {len(unverified)} 位（后者不创建正式 CRM 联系人）。")
    for pc in contacts[:45]:
        confirmed=pc.get("verification_status")=="accepted"
        lines.append("- "+("已接受线索" if confirmed else "待核验线索（不可直接发信）")+
                     "："+_line(pc.get("name") or "未具名",100)+
                     "；角色 "+_line(pc.get("role_type"),75)+
                     ("；转介入口" if pc.get("is_gateway") else "")+
                     "；Email "+_line(pc.get("email"),150)+
                     "；来源 "+_line(pc.get("source_url"),260)+
                     "；记录 "+_line(pc.get("id"),70))

    lines.extend(["","## 原始证据索引（全文见客户关联研究快照）"])
    for ev in evidence[:150]:
        kind=_line(ev.get("evidence_type"),70)
        conf=ev.get("confidence")
        lines.append("- "+_line(ev.get("id"),75)+" · "+kind+
                     " · 置信度 "+(str(conf) if conf is not None else "未知")+
                     " · "+_line(ev.get("source_url"),290)+
                     (" · "+_line(ev.get("source_title"),145) if ev.get("source_title") else ""))
    lines.append(f"- 证据总计 {len(evidence)} 条；上述索引如有截断，客户研究快照仍保存所有原始记录、来源及完整摘录。")
    lines.append(f"- 原始潜客编号：{pid}；可在潜客工作台按编号查看原始研究。")
    result="\n".join(lines)
    if len(result)>MAX_PROFILE_CHARS:
        result=result[:MAX_PROFILE_CHARS]+"\n（显示摘要超长已截断；完整来源记录在客户关联研究快照中）"
    return result


def prepare(conn, candidate, evidence, matches, *,
            category_check=None, actor_user_id=None, promotion_note="",product_admission=None):
    """Pure read projection; caller persists within the promotion transaction."""
    pid=candidate["id"]
    contacts=_research_contacts(conn,pid)
    timing=_timing_signals(conn,pid)
    captured_at=now_str()
    full={
        "version":VERSION,"candidate_id":pid,
        "captured_at":captured_at,"captured_by_user_id":actor_user_id,
        "promotion_review":category_check,
        "promotion_note":promotion_note,
        "product_admission_v3":product_admission,
        "candidate":dict(candidate),
        "evidence":[dict(x) for x in evidence],
        "product_matches":[dict(x) for x in matches],
        "contacts":contacts,
        "timing_signals":timing,
    }
    raw=json.dumps(full,ensure_ascii=False,sort_keys=True,separators=(",",":"),default=str)
    return {
        "profile_md":_profile(candidate,evidence,matches,contacts,timing,category_check,
                              promotion_note=promotion_note),
        "snapshot_json":raw,
        "snapshot_hash":hashlib.sha256(raw.encode("utf-8")).hexdigest(),
        "evidence_count":len(evidence),
    }


def persist(conn, customer_id, candidate_id, prepared):
    """Immutable one-time copy. The prospect FK is intentionally not cascading."""
    conn.execute(
        """INSERT INTO crm_prospect_research_snapshots(
             customer_id,candidate_id,version,snapshot_json,snapshot_hash,
             evidence_count,captured_at)
           VALUES(?,?,?,?,?,?,?)
           ON CONFLICT(customer_id) DO NOTHING""",
        (customer_id,candidate_id,VERSION,prepared["snapshot_json"],
         prepared["snapshot_hash"],prepared["evidence_count"],now_str()))
    row=conn.execute(
        "SELECT candidate_id,snapshot_hash FROM crm_prospect_research_snapshots WHERE customer_id=?",
        (customer_id,)).fetchone()
    if not row or row["candidate_id"]!=candidate_id:
        raise ValueError("customer research snapshot source mismatch")
    return row["snapshot_hash"]


def customer_pending_research_contacts(conn, customer_id):
    """Read-only customer-linked contacts not represented by formal CRM contacts.

    The source link and immutable customer snapshot prevent cross-customer
    mixing.  Research-only records are deliberately NOT rows in `contacts`:
    they must never be selected by draft recipients or SMTP sender rules.
    """
    customer=conn.execute(
        """SELECT source_ref FROM customers
           WHERE id=? AND source_primary='Prospect Discovery'""",
        (customer_id,)).fetchone()
    if not customer or not customer["source_ref"]:
        return []
    pid=customer["source_ref"]
    candidate=conn.execute(
        "SELECT id FROM prospect_candidates WHERE id=? AND crm_customer_id=?",
        (pid,customer_id)).fetchone()
    archive=None
    if conn.execute(
        """SELECT 1 FROM sqlite_master WHERE type='table'
           AND name='crm_prospect_research_snapshots'""").fetchone():
        archive=conn.execute(
            """SELECT snapshot_json FROM crm_prospect_research_snapshots
               WHERE customer_id=? AND candidate_id=?""",
            (customer_id,pid)).fetchone()
    if candidate is None and archive is None:
        return []

    # Keep the promotion-time candidates even if discovery rows are later
    # cleaned up; overlay live records so subsequent research is also visible.
    by_id={}
    if archive:
        original=_json(archive["snapshot_json"])
        if isinstance(original,dict):
            for item in original.get("contacts") or []:
                if isinstance(item,dict) and item.get("id") and item.get("candidate_id")==pid:
                    by_id[item["id"]]=item
    if candidate:
        for item in _research_contacts(conn,pid):
            by_id[item["id"]]=item

    formal=[dict(x) for x in conn.execute(
        "SELECT email,phone,whatsapp,notes FROM contacts WHERE customer_id=?",
        (customer_id,))]
    formal_source_ids=set()
    formal_emails=set()
    formal_phones=set()
    for item in formal:
        match=re.search(
            r"\bProspect\s+"+re.escape(pid)+r"\s*/\s*contact\s+([\w-]+)",
            str(item.get("notes") or ""))
        if match:
            formal_source_ids.add(match.group(1))
        email=str(item.get("email") or "").strip().casefold()
        if email:
            formal_emails.add(email)
        for field in ("phone","whatsapp"):
            phone=re.sub(r"\D","",str(item.get(field) or ""))
            if len(phone)>=8:
                formal_phones.add(phone)

    remaining=[]
    for item in by_id.values():
        if item["id"] in formal_source_ids:
            continue
        email=str(item.get("email") or "").strip().casefold()
        phones=[
            re.sub(r"\D","",str(item.get(field) or ""))
            for field in ("phone","whatsapp")]
        if email and email in formal_emails:
            continue
        if any(len(phone)>=8 and phone in formal_phones for phone in phones):
            continue
        remaining.append({
            "id":item["id"],"candidate_id":pid,
            "name":item.get("name"),"job_title":item.get("job_title"),
            "department":item.get("department"),"role_type":item.get("role_type"),
            "email":item.get("email"),"phone":item.get("phone"),
            "whatsapp":item.get("whatsapp"),"linkedin":item.get("linkedin"),
            "verification_status":item.get("verification_status") or "discovered",
            "verification_reason":_line(item.get("verification_reason"),650),
            "role_reason":_line(item.get("role_reason"),450),
            "confidence":item.get("confidence"),
            "source_type":item.get("source_type"),
            "source_url":item.get("source_url"),
            "source_text":_line(item.get("source_text"),360),
            "is_gateway":bool(item.get("is_gateway")),
            "is_primary":bool(item.get("is_primary")),
            "research_only":True,"can_auto_send":False,
        })
    return sorted(
        remaining,
        key=lambda x: (
            x["verification_status"]!="accepted",
            -(float(x.get("confidence") or 0)),
            str(x["id"])))
