"""CRM-owned no-network discovery of published company mailbox *candidates*.

Only consumes already-stored, recent, exact-domain HTTPS website_page text.
Adds conservative unaccepted gateway contacts; downstream verifier may accept
a channel separately, under its own safety policy. This never unholds,
qualifies, promotes, drafts, sends, extends research budget or guesses a person.
"""
from __future__ import annotations

import datetime as dt
import re
from urllib.parse import urlparse

import company_runtime_scope as SCOPE
import prospect_contact_service as CONTACT
import prospect_identity_risk as IDENTITY
from db import get_conn, now_str

VERSION = "cached-first-party-mailbox-ingest-v1"
PER_CYCLE_MAX = 1
PER_DAY_MAX = 5
PAGE_AGE_DAYS = 90
MAX_MAILBOXES_PER_PAGE = 5
EMAIL_PATTERN = re.compile(
    r"(?<![a-z0-9.!#$%&'*+/=?^_\x60{|}~-])"
    r"([a-z0-9.!#$%&'*+/=?^_\x60{|}~-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)+)"
    r"(?![a-z0-9-]|\.[a-z0-9-])", re.I,
)
CHANNEL_PREFIXES = frozenset({
    "info","contact","contacto","contato","sales","sale","ventas",
    "service","services","servicios","office","enquiry","inquiry",
    "export","commercial","comercial","purchasing","procurement",
    "purchase","sourcing","compras","hello",
})
EXCLUDED_PATH = re.compile(r"/(?:careers?|jobs?|recruit|privacy|terms|cookies?|"
                           r"legal|press|news|blog|gdpr)(?:/|$)",re.I)
ORIGIN = "cached_first_party_email:"


def _host(url):
    try:
        p=urlparse(str(url or ""))
        return p.hostname.lower().removeprefix("www.") if (p.scheme == "https"
            and p.hostname and not p.username and not p.password
            and p.port in (None,443)) else ""
    except ValueError:
        return ""


def _candidate_domain(candidate):
    text=str(candidate.get("domain") or "").strip()
    if text:
        return _host("https://"+text.removeprefix("www."))
    return _host(candidate.get("website"))


def _channel_mailbox(email,domain):
    normalized=CONTACT.normalize_email(email)
    if not normalized or normalized.rsplit("@",1)[-1]!=domain:
        return False
    local=normalized.split("@",1)[0]
    # Do not mint named staff roles or generalize a personal mailbox from
    # an incidental appearance on a page.
    return local in CHANNEL_PREFIXES


def _from_saved_pages(conn,candidate,*,now=None):
    if candidate.get("crm_customer_id"):
        return []
    status=candidate.get("discovery_status")
    if status not in {"discovered","qualified","on_hold"}:
        return []
    if status=="on_hold" and candidate.get("contact_research_outcome")!="relevant_no_verified_contact":
        return []
    if candidate.get("buyer_fit") not in {"target_buyer","distributor_buyer"}:
        return []
    if candidate.get("country_validation_status")!="confirmed":
        return []
    domain=_candidate_domain(candidate)
    if not domain or IDENTITY.needs_repair(candidate.get("company_name"),domain):
        return []
    stamp=now or dt.datetime.now()
    oldest=(stamp-dt.timedelta(days=PAGE_AGE_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    latest=(stamp+dt.timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    cid=candidate["id"]
    existing={CONTACT.normalize_email(r["email"])
        for r in conn.execute("SELECT email FROM prospect_contacts WHERE candidate_id=?",(cid,))
        if r["email"]}
    discovered=[]
    for page in conn.execute(
        """SELECT id,source_url,raw_text FROM prospect_evidence
           WHERE candidate_id=? AND evidence_type='website_page'
             AND created_at BETWEEN ? AND ?
           ORDER BY created_at DESC,id DESC LIMIT 35""",(cid,oldest,latest),
    ):
        url=str(page["source_url"] or "")
        if _host(url)!=domain or EXCLUDED_PATH.search(urlparse(url).path):
            continue
        text=str(page["raw_text"] or "")
        if len(text)<80:
            continue
        page_contacts=0
        for match in EMAIL_PATTERN.finditer(text):
            email=CONTACT.normalize_email(match.group(1))
            if not email or not _channel_mailbox(email,domain):
                continue
            if email in existing or any(x["email"]==email for x in discovered):
                continue
            excerpt=" ".join(text[max(0,match.start()-110):match.end()+110].split())[:340]
            discovered.append({
                "candidate_id":cid,"email":email,"source_url":url,
                "evidence_id":page["id"],"excerpt":excerpt,
            })
            page_contacts+=1
            if len(discovered)>=3 or page_contacts>=MAX_MAILBOXES_PER_PAGE:break
        if len(discovered)>=3:break
    return discovered


def _eligible(conn):
    if SCOPE.active_company()!="LANJING":
        return []
    result=[]
    for row in conn.execute(
        """SELECT * FROM prospect_candidates
           WHERE crm_customer_id IS NULL
             AND country_validation_status='confirmed'
             AND buyer_fit IN ('target_buyer','distributor_buyer')
             AND (discovery_status IN ('discovered','qualified') OR
                  (discovery_status='on_hold'
                   AND contact_research_outcome='relevant_no_verified_contact'))
           ORDER BY review_priority DESC,id LIMIT 150"""
    ):
        for proof in _from_saved_pages(conn,dict(row)):
            result.append(proof)
    return result


def run_once(*,limit=PER_CYCLE_MAX):
    """Bounded CRM worker: one original saved-page channel, no web/AI calls."""
    conn=get_conn()
    added=[]
    try:
        if SCOPE.active_company()!="LANJING":
            return {"ok":True,"created":0,"no_outbound":True,"no_hold_release":True}
        for proof in _eligible(conn):
            if len(added)>=max(0,min(int(limit),PER_CYCLE_MAX)):
                break
            conn.execute("BEGIN IMMEDIATE")
            try:
                day=now_str()[:10]
                used=conn.execute(
                    """SELECT COUNT(*) FROM prospect_contacts
                       WHERE created_at>=? AND confidence_reason LIKE ?""",
                    (day+" 00:00:00",ORIGIN+"%"),
                ).fetchone()[0]
                if used>=PER_DAY_MAX:
                    conn.rollback()
                    break
                row=conn.execute("SELECT * FROM prospect_candidates WHERE id=?",
                                 (proof["candidate_id"],)).fetchone()
                if not row:
                    conn.rollback();continue
                valid={
                    x["email"]:x for x in _from_saved_pages(conn,dict(row))
                }
                new=valid.get(proof["email"])
                if not new or new["source_url"]!=proof["source_url"]:
                    conn.rollback();continue
                # Functional procurement@ is a mailbox, never evidence that
                # a named person has procurement authority. Preserve it as a
                # referral gateway until independent role verification.
                role=CONTACT.classify_role(email=new["email"])["role_type"]
                if role!="sales_referral":
                    role="general"
                created=CONTACT.upsert_contact(conn,proof["candidate_id"],{
                    "email":new["email"],"name":None,
                    "is_gateway":True,"role_type":role,
                    "gateway_reason":"company-published functional mailbox; no named purchaser",
                    "source_type":"company_contact_page",
                    "source_url":new["source_url"],"source_text":new["excerpt"],
                    "confidence":0.72,
                    "verification_status":"likely",
                    "verification_reason":ORIGIN+" original HTTPS company page, pending independent verification",
                    "confidence_reason":ORIGIN+" exact domain and company-published channel; no person or purchase inference",
                    "is_primary":False,
                })
                conn.commit()
                added.append({"candidate_id":proof["candidate_id"],
                              "contact_id":created["id"],"status":"likely"})
            except Exception:
                conn.rollback();raise
        return {"ok":True,"version":VERSION,"created":len(added),"items":added,
                "website_requests":0,"provider_calls":0,"research_attempts_reset":0,
                "no_hold_release":True,"no_promotion":True,"no_outbound":True}
    finally:
        conn.close()


def report(conn):
    eligible=_eligible(conn)
    return {"version":VERSION,"unrecorded_official_mailboxes":len(eligible),
            "candidate_count":len({x["candidate_id"] for x in eligible}),
            "per_cycle_max":PER_CYCLE_MAX,"per_day_max":PER_DAY_MAX,
            "no_outbound":True,"no_hold_release":True}
