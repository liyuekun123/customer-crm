"""P2-03 read-only migration audit for paused/replied/low-frequency customers."""
from __future__ import annotations
from collections import Counter
import re
from typing import Any
import customer_followup_policy_v2 as P
from customer_followup_policy_v2_projector import project_customer

AUDIT_STATES = {"paused", "replied", "low_frequency"}

RULES = [
    ("do_not_contact_requested", "high", (r"do not contact", r"不要联系", r"禁止联系")),
    ("explicit_no", "high", (r"we don.?t need", r"not interested", r"明确拒绝", r"停止继续追问")),
    ("local_source", "high", (r"local(?:ly)? purchas", r"local source", r"(?:buy|source)[\s\S]{0,80}(?:from\s+)?the\s+local\s+market", r"本地采购", r"本地购买")),
    ("incumbent_supplier", "high", (r"fixed supplier", r"current supplier", r"incumbent", r"固定供应商")),
    ("supplier_type_barrier", "high", (r"manufacturer or (?:just )?trader", r"if you are trader[\s\S]{0,100}price[\s\S]{0,80}not be competitive", r"贸易商.{0,40}(?:价格|竞争)")),
    ("referral_given", "high", (r"referr", r"转介", r"new contact", r"新联系人")),
    ("quote_requested", "high", (
        r"request.{0,20}quot", r"\b(?:please\s+)?quot(?:e|ation)\b",
        r"\b(?:share|send|provide|offer)(?:\s+(?:us|me))?(?:\s+the)?\s+(?:rates?|prices?)\b",
        r"询价", r"报价",
    )),
    ("sample_requested", "high", (r"request.{0,20}sample", r"索样", r"样品")),
    ("technical_info_requested", "medium", (r"tds", r"sds", r"coa", r"technical", r"技术资料")),
    ("origin_barrier", "high", (r"anti.?dump", r"origin", r"原产", r"反倾销")),
    ("no_current_need", "high", (r"no (?:current )?need", r"not need", r"当前无需求", r"无需求")),
    ("no_current_need", "high", (r"if we need your product[\s\S]{0,40}(?:let|will let) you know",)),
    ("catalog_requested", "high", (r"(?:share|send).{0,30}(?:catalog|catalogue|profile)", r"产品目录", r"公司资料")),
    ("sourcing_confirmed", "high", (r"currently purchases?", r"currently buys?", r"当前采购", r"正在采购")),
    ("identity_unverified", "high", (r"identity", r"无法建立.{0,30}关联", r"归属待核实")),
    ("no_valid_contact", "medium", (r"no valid contact", r"无有效联系人", r"硬退信")),
    ("policy_market_pause", "high", (r"市场.*(?:暂停|关闭|开放)", r"market.*pause", r"委内瑞拉")),
    ("future_review", "medium", (r"新触发", r"re-?evaluat", r"重新评估", r"低频", r"安静收尾")),
]

# Within one evidence item, explicit commercial dispositions outrank generic
# technical words that may merely appear in a quoted thread/signature.
RULE_PRIORITY = {
    "do_not_contact_requested": 100, "explicit_no": 95, "local_source": 90,
    "incumbent_supplier": 90, "supplier_type_barrier": 89, "origin_barrier": 88, "no_current_need": 85,
    "referral_given": 80, "sample_requested": 75, "quote_requested": 74,
    "catalog_requested": 70, "sourcing_confirmed": 70,
    "technical_info_requested": 60, "identity_unverified": 55,
    "no_valid_contact": 50, "policy_market_pause": 50, "future_review": 20,
}

def _match(text: str):
    hits=[]
    for code,conf,patterns in RULES:
        matched=next((p for p in patterns if re.search(p,text,re.I)),None)
        if matched:
            if code == "quote_requested" and _quote_is_negated(text):
                continue
            hits.append((RULE_PRIORITY.get(code,0),code,conf,matched))
    if not hits: return None
    _,code,conf,matched=max(hits,key=lambda x:x[0])
    return code,conf,matched

def _quote_is_negated(text: str) -> bool:
    """Do not turn explicit 'no quote needed' wording into quote intent."""
    patterns = (
        r"(?:本次|目前|暂时|暂)?\s*(?:仅|只)?[^。；;\n]{0,30}(?:不|无需|不用|暂不)\s*(?:需要)?\s*报价",
        r"(?:不|无需|不用|暂不)\s*(?:需要)?\s*(?:询价|报价|价格)",
        r"(?:no|not)\s+(?:quote|quotation|price)\s+(?:needed|required)",
        r"(?:do\s+not|don't)\s+(?:need|require)\s+(?:a\s+)?(?:quote|quotation|price)",
    )
    return any(re.search(p, text, re.I) for p in patterns)

def _meaningful_inbound(e: dict[str, Any]) -> bool:
    text=_text(e.get("intent"),e.get("subject"),e.get("summary"),e.get("body"),e.get("outcome")).lower()
    if not text.strip(): return False
    # Reactions / automatic wrappers may quote the whole previous thread. They
    # are evidence that a message exists, but not evidence of customer intent.
    if e.get("event_type") in {"其他","自动回复"}:
        # Automatic/platform messages are never customer intent evidence.
        return False
    return True

def _inbound_business_text(e: dict[str, Any]) -> str:
    """Prefer the customer's authored portion over quoted prior thread text."""
    body=str(e.get("body") or "")
    # Common reply separators seen in CRM email ingestion. This deliberately
    # keeps only the text before the first quoted-thread marker.
    cuts=("------------------ Original Message ------------------", "\n>", "\r\n>",
          "tarihinde şunu yazdı:", " wrote:", "\n________________________________\nFrom:",
          "\n-----Messaggio originale-----", "\nFrom:", "\nDa:", "\nSent:")
    pos=[body.find(x) for x in cuts if body.find(x)>=0]
    if pos: body=body[:min(pos)]
    # Body is primary: summary/outcome may be an ingestion wrapper such as
    # "客户邮件已自动入库" and should not drown out the customer's own words.
    # For genuine customer replies the authored body is authoritative.  CRM
    # intent/summary fields may contain analyst wording such as “询价” or
    # “origin”, which must not manufacture a disposition absent from the reply.
    if str(e.get("event_type") or "") == "客户回复" and body.strip():
        return body.lower()
    return _text(body,e.get("intent"),e.get("summary"),e.get("outcome")).lower()

def _latest(conn, sql: str, cid: str):
    row=conn.execute(sql,(cid,)).fetchone()
    return dict(row) if row else None

def _text(*parts: Any) -> str:
    return " ".join(str(x or "") for x in parts).strip()

def audit_customer(conn, customer_id: str) -> dict[str, Any]:
    projection=project_customer(conn,customer_id)
    if projection.get("error"): return projection
    current=projection["current"]["classified_state"]
    if current not in AUDIT_STATES:
        return {"customer_id":customer_id,"read_only":True,"in_scope":False,"current_state":current}
    pause=_latest(conn, """SELECT id,reason,changed_at,evidence_json FROM change_log
        WHERE entity='customers' AND entity_id=? AND field='status'
        ORDER BY id DESC LIMIT 1""", customer_id)
    # P2-03 is an audit, not a latest-message classifier. Emoji reactions,
    # acknowledgements and later thread noise must not erase the business
    # meaning of an earlier reliable reply, so inspect a bounded evidence window.
    inbounds=[dict(r) for r in conn.execute("""SELECT id,occurred_at_bj,event_type,intent,subject,body,summary,outcome,source
        FROM events WHERE customer_id=? AND direction IN ('in','inbound')
        ORDER BY occurred_at_bj DESC,id DESC LIMIT 12""",(customer_id,)).fetchall()]
    inbound=inbounds[0] if inbounds else None
    opp=_latest(conn, """SELECT id,stage,demand_summary,commercial_context,blocker,next_action
        FROM sales_opportunities WHERE customer_id=? ORDER BY updated_at DESC,id DESC LIMIT 1""", customer_id)
    disposition=None; confidence="low"; rule="insufficient_evidence"; evidence_level=None
    # Evidence precedence: explicit customer business reply > structured
    # opportunity > human/status reason. Do not concatenate these sources:
    # weaker historical text must never override stronger customer evidence.
    for e in inbounds:
        if not _meaningful_inbound(e): continue
        business_text=_inbound_business_text(e)
        m=_match(business_text)
        if m:
            disposition,confidence,matched=m; rule=f"inbound:{e['id']}:{matched}"; evidence_level="customer_inbound"; break
    if not disposition and opp:
        m=_match(_text(opp.get("demand_summary"),opp.get("commercial_context"),opp.get("blocker"),opp.get("next_action")).lower())
        if m:
            disposition,confidence,matched=m; rule=f"opportunity:{opp['id']}:{matched}"; evidence_level="structured_opportunity"
    if not disposition and pause:
        m=_match(_text(pause.get("reason"),pause.get("evidence_json")).lower())
        if m:
            disposition,confidence,matched=m; rule=f"status_change:{pause['id']}:{matched}"; evidence_level="status_reason"
    if not disposition and current=="low_frequency":
        disposition="future_review"; confidence="medium"; rule="open_low_frequency_review"; evidence_level="lifecycle_fallback"
    if not disposition and current=="replied":
        disposition="interest_general"; confidence="low"; rule="reply_exists_but_intent_not_proven"; evidence_level="lifecycle_fallback"
    needs_human=confidence!="high" or disposition in {"identity_unverified","do_not_contact_requested","explicit_no"}
    return {
        "policy_version":P.POLICY_VERSION,"read_only":True,"in_scope":True,
        "customer_id":customer_id,"customer_name":projection.get("customer_name"),
        "current_state":current,"projected_relationship_state":projection["projected"]["relationship_state"],
        "suggested_disposition":disposition,"confidence":confidence,"reason":rule,
        "evidence_level":evidence_level,
        "needs_human_review":needs_human,
        "evidence":{"status_change":pause,"latest_inbound":inbound,
                    "inbound_window":inbounds,"latest_opportunity":opp},
        "mutation_contract":{"write_back":False,"task_mutation":False,"outbound_mutation":False,"schedule_mutation":False},
    }

def audit_all(conn, *, limit=2000):
    rows=conn.execute("""SELECT id FROM customers WHERE lifecycle_state IN ('paused','replied','low_frequency')
        ORDER BY lifecycle_state,id LIMIT ?""",(max(1,min(int(limit or 2000),10000)),)).fetchall()
    items=[audit_customer(conn,str(r["id"])) for r in rows]
    count=lambda key:dict(sorted(Counter(key(x) for x in items).items(),key=lambda kv:str(kv[0])))
    review=[{"customer_id":x["customer_id"],"customer_name":x["customer_name"],
             "current_state":x["current_state"],"suggested_disposition":x["suggested_disposition"],
             "confidence":x["confidence"],"reason":x["reason"]} for x in items if x["needs_human_review"]]
    return {"policy_version":P.POLICY_VERSION,"read_only":True,"checked":len(items),
            "state_counts":count(lambda x:x["current_state"]),
            "disposition_counts":count(lambda x:x["suggested_disposition"] or "unclassified"),
            "confidence_counts":count(lambda x:x["confidence"]),
            "human_review_count":len(review),"human_review":review,"items":items,
            "mutation_contract":{"write_back":False,"task_mutation":False,"outbound_mutation":False,"schedule_mutation":False}}
