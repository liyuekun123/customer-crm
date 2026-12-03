"""QG-12: low-cost first-party contact attestation for newly discovered buyers.

This is NOT an additional website research attempt. It checks saved original
official-site pages against *existing* contact records, with strict company
domain matching. Only an explicit published company-domain sales/procurement
alias may be accepted as a referral GATEWAY; this does not assert inbox
deliverability, purchasing authority, an exact SKU, or permission to contact.

No held customer is reopened, no extra research tries, no promotion or drafts.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import qg03_development_readiness as QG03
import prospect_identity_risk as IDENTITY_RISK
from db import get_conn, now_str

VERSION="qg12-evidence-to-contact-v2"
TZ=ZoneInfo("Asia/Shanghai")
MAX_PER_CYCLE=3
MAX_PER_DAY=12
LOOKBACK_DAYS=30
ALIASES={
    "sales","technicalsales","export","exports","commercial",
    "purchasing","purchase","procurement","business","bd","b2b",
    "enquiry","enquiries","inquiry","inquiries",
}
EVIDENCE_TYPES=("website_page","official_product")
DDL="""CREATE TABLE IF NOT EXISTS qg12_contact_attestations(
 contact_id TEXT PRIMARY KEY,
 candidate_id TEXT NOT NULL,
 evidence_hash TEXT NOT NULL,
 status TEXT NOT NULL,
 email TEXT,
 source_url TEXT,
 reason TEXT NOT NULL,
 auto_gateway_accepted INTEGER NOT NULL DEFAULT 0,
 checked_at TEXT NOT NULL
)"""


def _host(value):
    try:
        v=str(value or "").strip()
        u=urlparse(v if "://" in v else "https://"+v)
        return (u.hostname or "").lower().removeprefix("www.")
    except ValueError:return ""


def _text_contains_email(content,email):
    email=str(email or "").strip().lower()
    if not email:return False
    return bool(re.search(
        r"(?<![\w.+-])"+re.escape(email)+r"(?![\w.-])",
        str(content or "").lower(),
    ))


def _pages(conn,cid,domain):
    return [dict(r) for r in conn.execute(
        """SELECT source_url,raw_text FROM prospect_evidence
           WHERE candidate_id=? AND evidence_type IN ('website_page','official_product')
           ORDER BY created_at DESC,id DESC""",(cid,),
    ) if _host(r["source_url"])==domain and str(r["raw_text"] or "").strip()]


def _state(contact,domain,pages):
    email=str(contact.get("email") or "").strip().lower()
    if email.count("@")!=1:return "no_valid_email","没有结构完整的邮箱",None
    local,mail_host=email.split("@")
    matches=[p for p in pages if _text_contains_email(p["raw_text"],email)]
    if not matches:return "not_in_official_page","现有官网原文没有精确出现该邮箱",None
    url=matches[0]["source_url"]
    if mail_host!=domain:
        return "external_mailbox_review","官网公布了该邮箱，但并非企业同域邮箱，不自动认可",url
    if not str(contact.get("source_type") or "").startswith("company_"):
        return "non_official_contact_record","来源记录类型不符合官网联系人规则",url
    if _host(contact.get("source_url"))!=domain:
        return "contact_source_domain_mismatch","联系人来源网址与企业官网不同域",url
    if contact.get("verification_status")=="rejected":
        return "previously_rejected","保留之前拒绝结论",url
    if contact.get("verification_status")=="accepted":
        return "already_accepted","此前已有验收记录，不覆盖",url
    if not local or local not in ALIASES or float(contact.get("confidence") or 0)<0.70:
        return "official_unclassified","公司同域邮箱出现在官网，但没有充分依据自动定义为业务转介邮箱",url
    if contact.get("role_type") not in (None,"","unknown"):
        return "role_requires_independent_review","已存在特定角色标记，不覆盖人工或其他分类",url
    return "first_party_gateway_verified","官网原文出现公司同域业务别名，仅核验官方转介来源；非送达或采购权证明",url


def _fingerprint(contact,domain,pages):
    payload={
        "id":contact["id"],"email":contact.get("email"),
        "company_domain":domain,"contact_source":contact.get("source_url"),
        "source_type":contact.get("source_type"),
        "role":contact.get("role_type"),
        "confidence":contact.get("confidence"),
        "status_rejected":contact.get("verification_status")=="rejected",
        "pages":[(p["source_url"],hashlib.sha256(p["raw_text"].encode()).hexdigest()) for p in pages],
    }
    return hashlib.sha256(json.dumps(
        payload,sort_keys=True,ensure_ascii=False,
    ).encode()).hexdigest()


def _candidates(conn):
    cutoff=(dt.datetime.now(TZ)-dt.timedelta(days=LOOKBACK_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    rows=[dict(r) for r in conn.execute(
        """SELECT * FROM prospect_candidates
           WHERE created_at>=? AND buyer_fit IN ('target_buyer','distributor_buyer')
             AND discovery_status IN ('discovered','qualified','on_hold')
             AND crm_customer_id IS NULL
           ORDER BY created_at DESC,id DESC LIMIT 100""",
        (cutoff,),
    )]
    return [p for p in rows if not IDENTITY_RISK.needs_repair(
        p.get("company_name"),p.get("domain") or p.get("website")
    )]


def _present(conn):
    import database_access as DB_ACCESS
    return DB_ACCESS.table_exists(conn,"qg12_contact_attestations")


def run_once(*,limit=MAX_PER_CYCLE):
    """Analyze at most 3 new contact sources per cycle, using cached pages."""
    conn=get_conn()
    completed=[]
    try:
        if not _present(conn):
            conn.execute(DDL)
        stamp=now_str()
        used=conn.execute(
            "SELECT COUNT(*) FROM qg12_contact_attestations WHERE checked_at>=?",
            (stamp[:10],),
        ).fetchone()[0]
        if used>=MAX_PER_DAY:
            return {"ok":True,"action":"daily_attestation_cap",
                    "processed":0,"results":[],"no_outbound":True}
        cap=min(MAX_PER_CYCLE,max(0,int(limit)),MAX_PER_DAY-used)
        for p in _candidates(conn):
            if len(completed)>=cap:break
            company_domain=_host(p.get("domain") or p.get("website"))
            if not company_domain:continue
            pages=_pages(conn,p["id"],company_domain)
            if not pages:continue
            contacts=[dict(x) for x in conn.execute(
                """SELECT * FROM prospect_contacts WHERE candidate_id=?
                   AND email IS NOT NULL AND TRIM(email)!=''
                   ORDER BY id""",(p["id"],),
            )]
            for contact in contacts:
                if len(completed)>=cap:break
                fingerprint=_fingerprint(contact,company_domain,pages)
                previous=conn.execute(
                    "SELECT evidence_hash FROM qg12_contact_attestations WHERE contact_id=?",
                    (contact["id"],),
                ).fetchone()
                if previous and previous["evidence_hash"]==fingerprint:
                    continue
                status,reason,url=_state(contact,company_domain,pages)
                # This is an official contact SOURCE acceptance only. Even a
                # high-confidence gateway cannot reopen low-frequency holds.
                approved=status=="first_party_gateway_verified"
                conn.execute("BEGIN IMMEDIATE")
                try:
                    fresh=conn.execute(
                        """SELECT id,verification_status,is_gateway FROM prospect_contacts
                           WHERE id=? AND candidate_id=?""",
                        (contact["id"],p["id"]),
                    ).fetchone()
                    candidate=conn.execute(
                        "SELECT discovery_status,contact_research_attempts FROM prospect_candidates WHERE id=?",
                        (p["id"],),
                    ).fetchone()
                    if not fresh or not candidate or candidate["discovery_status"] not in (
                        "discovered","qualified","on_hold",
                    ):
                        conn.rollback();continue
                    if fresh["verification_status"]!=contact["verification_status"]:
                        conn.rollback();continue
                    if approved:
                        conn.execute(
                            """UPDATE prospect_contacts SET verification_status='accepted',
                               is_gateway=1,gateway_reason=?,verification_reason=?,
                               updated_at=? WHERE id=? AND candidate_id=?
                               AND verification_status IN ('likely','discovered')""",
                            ("QG12 explicitly published official same-domain sales alias",
                             "QG12 verified first-party source, mailbox deliverability unverified",
                             stamp,contact["id"],p["id"]),
                        )
                    conn.execute(
                        """INSERT INTO qg12_contact_attestations(
                           contact_id,candidate_id,evidence_hash,status,email,
                           source_url,reason,auto_gateway_accepted,checked_at)
                           VALUES(?,?,?,?,?,?,?,?,?)
                           ON CONFLICT(contact_id) DO UPDATE SET
                           evidence_hash=excluded.evidence_hash,status=excluded.status,
                           email=excluded.email,source_url=excluded.source_url,
                           reason=excluded.reason,
                           auto_gateway_accepted=excluded.auto_gateway_accepted,
                           checked_at=excluded.checked_at""",
                        (contact["id"],p["id"],fingerprint,status,
                         contact["email"],url,reason,int(approved),stamp),
                    )
                    conn.commit()
                except Exception:
                    conn.rollback();raise
                completed.append({
                    "candidate_id":p["id"],"contact_id":contact["id"],
                    "status":status,"auto_gateway_accepted":approved,
                    "source_url":url,
                })
        return {"ok":True,"version":VERSION,"processed":len(completed),
                "results":completed,"provider_calls":0,"website_fetches":0,
                "no_hold_release":True,"no_outbound":True}
    finally:conn.close()


def report(conn):
    rows=[dict(x) for x in conn.execute(
        "SELECT * FROM qg12_contact_attestations ORDER BY checked_at DESC,contact_id"
    )] if _present(conn) else []
    since=(dt.datetime.now(TZ)-dt.timedelta(days=LOOKBACK_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    cohort=[dict(x) for x in conn.execute(
        """SELECT c.* FROM prospect_candidates c
           JOIN discovery_runs d ON d.id=c.discovery_run_id
           WHERE c.created_at>=? AND d.created_by='daily_acquisition'
           ORDER BY c.created_at DESC,c.id DESC LIMIT 30""",(since,),
    )]
    items=[]
    for p in cohort:
        stage=QG03.candidate(conn,p)
        contacts=[r for r in rows if r["candidate_id"]==p["id"]]
        if p["discovery_status"]=="on_hold":
            action="暂停中：等新增独立证据或正常到期；不能重置2次官网研究预算"
        elif stage["research_eligible"]:
            action="已进入原有Agent官网补证队列；不得额外重复执行"
        elif stage["official_contacts"]:
            action="已有可核对的官方渠道，仍须独立通过产品/类别资格门槛"
        else:
            action="保留待核验联系人及应用证据缺口，不能直接发送"
        items.append({
            "candidate_id":p["id"],"company_name":p["company_name"],
            "discovery_run_id":p["discovery_run_id"],
            "discovery_status":p["discovery_status"],
            "country_state":p["country_validation_status"],
            "research_attempts":p["contact_research_attempts"],
            "contact_attestations":len(contacts),
            "official_gateway_found":any(x["auto_gateway_accepted"] for x in contacts),
            "has_accepted_official_contact":bool(stage["official_contacts"]),
            "category_review_ready":bool(stage["category_approval_required"]),
            "explicit_grade_verified":bool(stage["explicit_grade_codes"]),
            "auto_promotion_preflight":bool(stage["auto_promotion_preflight"]),
            "next_action":action,
        })
    return {"ok":True,"version":VERSION,"cohort_window_days":LOOKBACK_DAYS,
            "cohort_count":len(items),
            "cohort_active":sum(x["discovery_status"] in ("discovered","qualified") for x in items),
            "cohort_held":sum(x["discovery_status"]=="on_hold" for x in items),
            "accepted_official_channels":sum(x["has_accepted_official_contact"] for x in items),
            "candidate_category_review_ready":sum(x["category_review_ready"] for x in items),
            "actual_sku_verified":sum(x["explicit_grade_verified"] for x in items),
            "automated_source_checks":len(rows),
            "auto_accepted_gateways":sum(x["auto_gateway_accepted"] for x in rows),
            "external_mailbox_manual_review":sum(x["status"]=="external_mailbox_review" for x in rows),
            "items":items[:15],
            "safety":{"cached_official_pages_only":True,
                      "no_extra_official_research":True,"no_provider_calls":True,
                      "no_hold_release":True,"no_category_approval_override":True,
                      "no_purchased_sku_assertion":True,
                      "no_customer_promotion":True,"no_outbound":True}}
