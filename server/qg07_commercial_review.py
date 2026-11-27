"""QG-07 human commercial judgment; never an authorization to promote or send.

AQ-02C's fixed audited promotion pilot is intentionally unchanged. Reviews
preserve a current evidence fingerprint; subsequent evidence changes require a
fresh human decision. No worker/AI path writes this ledger.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import uuid
from urllib.parse import urlparse

import prospect_category_promotion_service as CATEGORY
import prospect_exact_grade_evidence as EXACT
import prospect_identity_risk as IDENTITY_RISK

VERSION="qg07-human-commercial-review-v2"
DECISIONS={"category_worth_researching","needs_official_contact",
           "needs_application_proof","not_priority_now"}
DDL="""CREATE TABLE IF NOT EXISTS qg07_commercial_reviews (
 id TEXT PRIMARY KEY, candidate_id TEXT NOT NULL,
 decision TEXT NOT NULL, review_hash TEXT NOT NULL,
 note TEXT NOT NULL, actor TEXT NOT NULL CHECK(actor='web_human'),
 evidence_json TEXT NOT NULL, created_at TEXT NOT NULL,
 UNIQUE(candidate_id,decision,review_hash)
)"""


def _host(text):
    text=str(text or "").strip()
    try:
        return (urlparse(text if "://" in text else "https://"+text).hostname or "").lower().removeprefix("www.")
    except ValueError:
        return ""


def _latest(conn,cid):
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='qg07_commercial_reviews'"
    ).fetchone():
        return None
    r=conn.execute(
        """SELECT id,decision,review_hash,note,created_at,actor FROM qg07_commercial_reviews
           WHERE candidate_id=? ORDER BY created_at DESC,id DESC LIMIT 1""",(cid,),
    ).fetchone()
    return dict(r) if r else None


def preflight(conn,cid):
    row=conn.execute("SELECT * FROM prospect_candidates WHERE id=?",(cid,)).fetchone()
    if not row:
        raise ValueError("潜客不存在")
    candidate=dict(row)
    domain=_host(candidate.get("domain") or candidate.get("website"))
    identity_repair_required=IDENTITY_RISK.needs_repair(
        candidate.get("company_name"),domain
    )
    buyer=candidate.get("buyer_fit") in {"target_buyer","distributor_buyer"}
    confirmed=candidate.get("country_validation_status")=="confirmed"
    active=candidate.get("discovery_status") in {"discovered","qualified"}
    contacts=[dict(x) for x in conn.execute(
        """SELECT id,email,source_url,source_type,role_type,is_gateway,verification_status
           FROM prospect_contacts WHERE candidate_id=? AND verification_status='accepted'
           ORDER BY id""",(cid,),
    )]
    valid_contacts=[x for x in contacts if CATEGORY.eligible_contact(x,domain)]
    pages=[dict(x) for x in conn.execute(
        """SELECT id,evidence_type,source_url,raw_text,product_code FROM prospect_evidence
           WHERE candidate_id=? AND evidence_type IN (
               'website_page','website_product_match','official_product',
               'category_opportunity')
           ORDER BY id""",(cid,),
    )]
    actual_pages=[x for x in pages
                 if x["evidence_type"]=="website_page" and
                 _host(x["source_url"])==domain and str(x["raw_text"] or "").strip()]
    category_clues=[x for x in pages
                    if x["evidence_type"]=="category_opportunity"
                    and _host(x["source_url"])==domain]
    explicit=[x for x in pages if x.get("product_code") and
              _host(x["source_url"])==domain and
              EXACT.evidence_mentions_grade(x.get("raw_text"),x["product_code"])]
    blockers=[]
    if not active:blockers.append("非活跃候选：不能从人工记录中解除暂停或重新入库")
    if not domain or identity_repair_required:
        blockers.append("企业官网主体仍需确认")
    if not buyer:blockers.append("目标下游买家属性尚未确认")
    if not confirmed:blockers.append("目标国家/主体尚未确认")
    if not actual_pages:blockers.append("缺官网原文页面证据")
    if not valid_contacts:blockers.append("缺同公司域名、已验收的官方转介/业务邮箱")
    accepted=not blockers
    sources=[p["source_url"] for p in actual_pages[:4]]
    fingerprint={
        "candidate_id":cid,
        "name":candidate.get("company_name"),"domain":domain,
        "buyer_fit":candidate.get("buyer_fit"),
        "country":candidate.get("country_validation_status"),
        "status":candidate.get("discovery_status"),
        "identity_repair_required":identity_repair_required,
        "contacts":valid_contacts,
        "official_page_digest":[hashlib.sha256(
            (str(p["source_url"])+"|"+str(p["raw_text"])).encode()
        ).hexdigest() for p in actual_pages],
        "category_clue_ids":[p["id"] for p in category_clues],
        "explicit_ids":[p["id"] for p in explicit],
    }
    review_hash=hashlib.sha256(json.dumps(
        fingerprint,ensure_ascii=False,sort_keys=True
    ).encode()).hexdigest()
    latest=_latest(conn,cid)
    return {
        "candidate_id":cid,"company_name":candidate["company_name"],
        "country":candidate.get("country"),"status":candidate.get("discovery_status"),
        "identity_repair_required":identity_repair_required,
        "version":VERSION,"review_hash":review_hash,
        "accepted_official_emails":[x["email"] for x in valid_contacts],
        "contact_evidence_urls":[x["source_url"] for x in valid_contacts],
        "official_page_urls":sources,
        "official_page_count":len(actual_pages),
        "application_clues_count":len(category_clues),
        "explicit_grade_evidence_count":len(explicit),
        "research_attempts":int(candidate.get("contact_research_attempts") or 0),
        "remaining_research_attempts":max(0,2-int(candidate.get("contact_research_attempts") or 0)),
        "category_review_ready":accepted,
        "blockers":blockers,
        "latest_review":latest,
        "latest_review_current":bool(latest and latest["review_hash"]==review_hash),
        "allowed_decisions":[
            "needs_official_contact","needs_application_proof","not_priority_now"
        ]+(["category_worth_researching"] if accepted else []),
        "existing_category_promotion_pilot_unchanged":True,
        "sku_purchase_proven":False,"category_review_is_promotion":False,
        "authorizes_email":False,"automatic_send":False,
    }


def record(conn,cid,*,decision,review_hash,note,actor="web_human",at=None):
    decision=str(decision or "")
    note=str(note or "").strip()
    if actor!="web_human":
        raise ValueError("仅允许明确的人工作业入口记录判断")
    if decision not in DECISIONS:
        raise ValueError("未知的商业审核决定")
    if not 12<=len(note)<=800:
        raise ValueError("人工意见必须为12–800字，并指出依据和下一步")
    check=preflight(conn,cid)
    if check["review_hash"]!=review_hash:
        raise ValueError("审核依据已改变，请重新载入证据再确认")
    if check["status"] not in {"discovered","qualified"}:
        raise ValueError("已暂停、拒绝或已入库潜客不可在此重新授权")
    if decision not in check["allowed_decisions"]:
        raise ValueError("缺少必需官方证据，不能判定为值得开展类别研究")
    existing=conn.execute(
        "SELECT id FROM qg07_commercial_reviews WHERE candidate_id=? AND decision=? AND review_hash=?",
        (cid,decision,review_hash),
    ).fetchone() if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='qg07_commercial_reviews'"
    ).fetchone() else None
    if existing:
        return {"ok":True,"id":existing["id"],"created":False,"idempotent":True,
                "promoted":False,"draft_created":False,"email_sent":False}
    conn.execute(DDL)
    rid="QG07-"+str(uuid.uuid4())
    stamp=at or dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        """INSERT INTO qg07_commercial_reviews
           (id,candidate_id,decision,review_hash,note,actor,evidence_json,created_at)
           VALUES(?,?,?,?,?,?,?,?)""",
        (rid,cid,decision,review_hash,note,"web_human",
         json.dumps({
             "official_page_urls":check["official_page_urls"],
             "accepted_official_emails":check["accepted_official_emails"],
             "category_clue_count":check["application_clues_count"],
             "explicit_grade_evidence_count":check["explicit_grade_evidence_count"],
             "purchase_proof":False,"outreach_authorized":False,
         },ensure_ascii=False),stamp),
    )
    return {"ok":True,"id":rid,"created":True,"idempotent":False,
            "promoted":False,"draft_created":False,"email_sent":False}


def report(conn):
    rows=[dict(x) for x in conn.execute(
        """SELECT id FROM prospect_candidates
           WHERE discovery_status IN ('discovered','qualified')
             AND buyer_fit IN ('target_buyer','distributor_buyer')
           ORDER BY review_priority DESC,updated_at DESC LIMIT 100"""
    )]
    candidates=[preflight(conn,x["id"]) for x in rows]
    candidates.sort(key=lambda x:(
        -int(x["category_review_ready"]),
        -int(bool(x["accepted_official_emails"])),
        -int(x["remaining_research_attempts"]>0),
        x["candidate_id"],
    ))
    return {
        "ok":True,"version":VERSION,"candidate_count":len(candidates),
        "ready_for_human_category_review":sum(
            x["category_review_ready"] for x in candidates),
        "missing_official_contact":sum(
            not x["accepted_official_emails"] for x in candidates),
        "latest_current_human_reviews":sum(
            x["latest_review_current"] for x in candidates),
        "candidates":candidates[:20],
        "safety":{
            "no_auto_customer_promotion":True,
            "no_category_pilot_expansion":True,
            "no_outbox_or_send":True,
            "audited_human_notes_only":True,
        },
    }
