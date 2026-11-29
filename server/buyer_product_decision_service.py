"""Read-only, evidence-led product choice for first touches and review rewrites.

No website access, model calls, database writes, approval or sending authority.
Historical imports and official product listings are NOT current buyer demand.
"""
from __future__ import annotations

import datetime as dt
import copy
import hashlib
import json
import re
from urllib.parse import urlparse

VERSION = "buyer-product-decision-v1"
ALIASES = {
    "MDH": ("magnesium hydroxide", "stearic coated magnesium hydroxide"),
    "ATH": ("aluminium hydroxide", "aluminum hydroxide", "alumina trihydrate"),
    "HALS-770": ("uv-770", "tinuvin 770", "hals 770"),
    "DBDPE": ("decabromodiphenyl ethane",),
    "ATO": ("antimony trioxide", "antimony(iii) oxide"),
    "ZINC BORATE": ("zinc borate",),
}
BUYER_RELATIONS = {"buyer", "importer", "consignee", "buyer_importer", "importer_buyer"}
TRADE_TYPES = {"manual_trade_public", "importyeti_trade"}
_DEMAND = re.compile(r"\b(?:quote|quotation|price|purchase|order|buy|sourcing|require|inquiry|enquiry)\b", re.I)


def _date(raw):
    try:
        return dt.date.fromisoformat(str(raw or "")[:10])
    except ValueError:
        return None


def _json(raw):
    if isinstance(raw, dict):
        return raw
    try:
        val = json.loads(raw or "{}")
        return val if isinstance(val, dict) else {}
    except (ValueError, TypeError):
        return {}


def _url(raw):
    val = str(raw or "").strip()
    if any(x in val for x in ("\r","\n","\t","<",">")):
        return ""
    return val[:750] if val.startswith(("https://", "http://")) else ""


def _official(url, domain):
    try:
        host = (urlparse(url).hostname or "").lower().removeprefix("www.")
        site = str(domain or "")
        own = (urlparse(site if "://" in site else "https://" + site).hostname or "").lower().removeprefix("www.")
        return bool(host and own and (host == own or host.endswith("." + own)))
    except ValueError:
        return False


def _matches(text, code):
    code = str(code or "").upper().strip()
    terms = [code, code.replace("-", " ")] + list(ALIASES.get(code, ()))
    return any(len(term)>2 and re.search(r"(?<![A-Za-z0-9])" + re.escape(term) +
              r"(?![A-Za-z0-9])", str(text or ""), re.I) for term in terms)


def reconcile_model_choice(decision, proposal, *, subject="", body="",
                           allowed_products=None):
    """Freeze the ACTUAL drafted product focus after model composition.

    Keep deterministic pre-model scoring unchanged for audit. Provider research
    is useful for an override but its citations are model-reported candidates,
    not independently verified purchase records. No approval/send side effects.
    """
    if not isinstance(decision,dict) or decision.get("version")!=VERSION:
        return decision
    result=copy.deepcopy(decision)
    allowed={str(x.get("code") or "").strip().upper() for x in
             (allowed_products or []) if isinstance(x,dict) and x.get("code")}
    original=str(result.get("primary_product") or "").upper()
    result["pre_model_primary_product"]=original or None
    result["pre_model_selection_reason"]=result.get("selection_reason")
    result["provider_override"]=None
    result["provider_claimed_sources"]=[]
    result["final_product_status"]="family_or_unmatched_copy"
    proposal=proposal if isinstance(proposal,dict) else {}
    research=proposal.get("research") or {}
    sources=(research.get("sources") or []) if isinstance(research,dict) else []
    for source in sources[:12] if isinstance(sources,list) else []:
        if not isinstance(source,dict):
            continue
        url=_url(source.get("url") or source.get("source_url"))
        try:
            if not (url and urlparse(url).hostname):
                continue
        except ValueError:
            continue
        result["provider_claimed_sources"].append({
            "url":url,"title":str(source.get("title") or "")[:130],
            "finding":str(source.get("finding") or "")[:280],
            "verification_status":"provider_reported_not_independently_verified",
        })
        if len(result["provider_claimed_sources"])>=6:
            break
    strategy=str(proposal.get("draft_strategy") or
                 (research.get("writing_decision") if isinstance(research,dict) else "") or ""
                 )[:600]
    result["provider_draft_strategy"]=strategy
    copy_text=str(subject or "")+"\n"+str(body or "")
    mentioned={code for code in allowed if _matches(copy_text,code)}
    focused=[]
    for raw in (proposal.get("focus_products") or [])[:12]:
        code=str(raw or "").strip().upper()
        if code in allowed and code in mentioned and code not in focused:
            focused.append(code)
    if focused:
        final=focused[0]
    elif len(mentioned)==1:
        final=next(iter(mentioned))
    else:
        # Never invent a single exact grade when the text is a family-level
        # introduction or several focus grades are ambiguous.
        final=None
    result["primary_product"]=final
    result["final_product_status"]=(
        "exact_authorized_grade_in_draft" if final else
        "family_or_unmatched_copy")
    if not final:
        result["selection_reason"]=(
            "实际正文未能唯一识别获授权的具体产品；应按产品类别或人工审核文案理解")
        return result
    if final==original:
        result["selection_reason"]=(
            (result.get("pre_model_selection_reason") or
             "Provider 正文采用初步推荐产品")+
            ("；AI 写作补充说明："+strategy+
             "（新增来源尚未经 CRM 独立核验）" if strategy else ""))
        return result
    result["provider_override"]={
        "from":original or None,"to":final,
        "why":strategy or "Provider 正文选择了其他授权产品；未提供可验证的具体理由",
        "new_source_status":"provider_reported_not_independently_verified",
    }
    result["selection_reason"]=(
        "实际邮件选择 "+final+"，初步推荐为 "+(original or "无具体型号")+
        "。Provider 解释："+result["provider_override"]["why"]+
        "；模型新增来源尚未作为 CRM 独立核验的采购事实。")
    all_alternatives=[]
    for choice in result.get("ranking") or []:
        if str(choice.get("code") or "").upper()==final:
            continue
        all_alternatives.append({
            "code":choice.get("code"),"score":choice.get("score"),
            "evidence_basis":choice.get("explanation"),
            "why_not_first":(
                "原始预选排在前面；Provider 基于新的研究及文案目标改变选择。"
                "新增证据尚未独立核验，请审核其来源"
                if str(choice.get("code") or "").upper()==original else
                "实际邮件没有将该产品作为首推；已保存来源不足以证明当前采购")
        })
    result["comparisons"]=all_alternatives[:4]
    return result


def _evidence_id(kind, url, code, text):
    blob = "|".join((kind, url, code, text[:150]))
    return "BPE-" + hashlib.sha256(blob.encode()).hexdigest()[:14]


def _trade(conn, customer,*,repository=None):
    if not callable(getattr(conn, "execute", None)):
        return []
    if repository is not None:
        if repository.conn is not conn:raise ValueError("Trade evidence connection mismatch")
        rows=repository.trade_evidence(customer)
    else:
        try:
            matches = conn.execute(
                "SELECT id FROM prospect_candidates WHERE crm_customer_id=? OR id=? LIMIT 5",
                (customer.get("id"),customer.get("source_ref"))).fetchall()
            ids = [r[0] for r in matches]
            if not ids:
                return []
            rows = conn.execute(
                "SELECT evidence_type,source_url,raw_text,metadata_json,observed_at "
                "FROM prospect_evidence WHERE candidate_id IN (" +
                ",".join("?" for _ in ids) + ") AND evidence_type IN "
                "('manual_trade_public','importyeti_trade','purchase_signal') "
                "ORDER BY created_at DESC LIMIT 50", ids).fetchall()
        except Exception:
            # Existing CRM deployments or synthetic tests may not have Discovery.
            return []
    found = []
    for row in rows:
        r = dict(row)
        data = _json(r["metadata_json"])
        entries = data.get("items", []) if r["evidence_type"] == "purchase_signal" else [data]
        for entry in entries[:25] if isinstance(entries,list) else []:
            if not isinstance(entry,dict):
                continue
            kind = str(entry.get("source_type") or r["evidence_type"])
            relation = str(entry.get("relation") or "").strip().lower()
            url = _url(entry.get("source_url") or r["source_url"])
            description = str(entry.get("product_description") or r["raw_text"] or "")[:550]
            if kind not in TRADE_TYPES or relation not in BUYER_RELATIONS or not url or not description:
                continue
            found.append({"kind":"historical_trade","url":url,
                          "event_date":str(entry.get("shipment_date") or data.get("shipment_date") or "")[:10],
                          "text":description,"code":str(entry.get("product_code") or "").upper(),
                          "scope":"historical_import_not_current_demand"})
    return found


def decide(conn, customer, allowed_products, *, official_evidence=None,
           application_fit_options=None, preselected=None, as_of=None,
           stage="first_touch", buyer_messages=None, include_unoffered=True,repository=None):
    """Produce an auditable advisory; only authorized allowed_products can win."""
    today = _date(as_of) or dt.datetime.now(dt.timezone.utc).date()
    seller = {str(x.get("code") or "").upper():x for x in allowed_products or []
              if isinstance(x,dict) and x.get("code")}
    signals = _trade(conn, customer,**({"repository":repository} if repository is not None else {}))
    for ev in (official_evidence or [])[:25]:
        if not isinstance(ev,dict):
            continue
        url = _url(ev.get("url") or ev.get("source_url"))
        summary = str(ev.get("summary") or ev.get("excerpt") or "")[:850]
        if url and summary and _official(url,customer.get("domain")):
            signals.append({"kind":"official_listing","url":url,
                            "text":summary,"event_date":"",
                            "scope":"company_product_or_application_not_purchase"})
    for msg in (buyer_messages or [])[:8]:
        if not isinstance(msg,dict) or not msg.get("verified_inbound"):
            continue
        body = str(msg.get("body_text") or "")[:1500]
        if body:
            signals.append({"kind":"buyer_request" if _DEMAND.search(body) else "buyer_mention",
                            "url":"","text":body,
                            "event_date":str(msg.get("received_at") or "")[:10],
                            "scope":"actual_inbound_message_not_automatic_order"})
    verified_fit = set()
    for o in application_fit_options or []:
        if not isinstance(o,dict):
            continue
        url = _url(o.get("source_url"))
        if o.get("code") and url and _official(url,customer.get("domain")):
            verified_fit.add((str(o["code"]).upper(), url))
    preselected_codes = {str(p.get("code") or "").upper() for p in preselected or []
                         if isinstance(p,dict)}
    ranking = []
    for code in seller:
        matches=[]
        for sig in signals:
            if sig.get("code") != code and not _matches(sig["text"],code):
                continue
            event = _date(sig["event_date"])
            age = (today-event).days if event and event <= today else None
            freshness = (15 if age is not None and age <= 365 else
                         9 if age is not None and age <= 1095 else
                         4 if age is not None and age <= 2922 else 0)
            strength={"buyer_request":35,"buyer_mention":24,
                      "historical_trade":30,"official_listing":15}[sig["kind"]]
            matches.append({
                "id":_evidence_id(sig["kind"],sig["url"],code,sig["text"]),
                "kind":sig["kind"],"source_url":sig["url"],
                "event_date":sig["event_date"] or None,"claim_scope":sig["scope"],
                "summary":sig["text"][:180],"strength":strength,"freshness":freshness})
        for cand,url in verified_fit:
            if cand==code and not any(x["source_url"]==url for x in matches):
                matches.append({"id":_evidence_id("application_fit",url,code,""),
                                "kind":"application_fit","source_url":url,
                                "event_date":None,"claim_scope":"possible_supplier_offer_not_purchase",
                                "summary":"Official application evidence matched in CRM",
                                "strength":12,"freshness":0})
        matches.sort(key=lambda x:(-x["strength"],-x["freshness"],x["id"]))
        first = matches[0] if matches else None
        parts={"purchase_evidence":first["strength"] if first else 0,
               "business_fit":20 if matches else 9 if code in preselected_codes else 5,
               "seller_authority":20,
               "freshness":max((x["freshness"] for x in matches),default=0),
               "stage_fit":10 if stage=="reply" and first and first["kind"]=="buyer_request" else 8}
        explanation = (
            "有历史实际进口证据，但不能证明当前仍采购" if first and first["kind"]=="historical_trade" else
            "客户真实来信提及产品；应优先处理其实际问题" if first and first["kind"].startswith("buyer_") else
            "官网有相关产品或应用证据；并非采购需求" if first else
            "仅有澜晶可售目录或预选提示，缺少独立客户采购证据")
        ranking.append({"code":code,"score":sum(parts.values()),"scores":parts,
                        "evidence_ids":[e["id"] for e in matches[:5]],"evidence":matches[:5],
                        "buyer_current_demand_confirmed":False,
                        "offer_status":"authorized_seller_offer","explanation":explanation})
    ranking.sort(key=lambda x:(-x["score"],x["code"]))
    opportunities=[]
    for code in sorted(ALIASES) if include_unoffered else []:
        if code in seller:
            continue
        matched=[s for s in signals if s.get("code")==code or _matches(s["text"],code)]
        if matched:
            opportunities.append({"code":code,"offer_status":"supply_not_authorized",
                                  "reason":"有客户相关证据，但不在本次已授权供应目录；须先确认可供货",
                                  "evidence_ids":[_evidence_id(s["kind"],s["url"],code,s["text"])
                                                  for s in matched[:3]]})
    primary = ranking[0] if ranking else None
    # Do not place a changing wall-clock day in Provider evidence digests.
    # This prevents a no-news daily worker tick from buying another AI call.
    return {"version":VERSION,"as_of":str(as_of)[:10] if as_of else None,"stage":stage,
            "primary_product":primary["code"] if primary else None,
            "selection_reason":primary["explanation"] if primary else "未找到已授权供货候选",
            "why_now":"已收到客户真实回复" if stage=="reply" else "当前处于开发/重写阶段；实时采购窗口未知",
            "comparisons":[{"code":o["code"],"score":o["score"],
                            "evidence_basis":o["explanation"],
                            "why_not_first":(
                                o["explanation"]+"；已保存证据的相对支持度低于首选产品"
                                if o["score"] < primary["score"] else
                                o["explanation"]+"；综合证据同分，按型号稳定排序，建议人工判断")}
                           for o in ranking[1:4]],
            "ranking":ranking[:8],"unconfirmed_opportunities":opportunities[:8],
            "buyer_current_demand_assumed":False,
            "advisory_only":True,"send_permission":"none"}
