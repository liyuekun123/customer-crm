"""No-network, audit-backed official contact recovery for held Lanjing buyers.

Reconcile an EXISTING unaccepted contact with an EXISTING exact-URL original
company page. Never research a real website, unhold, promote, draft, or send.
No human-reviewed rejection/stale state can be overwritten. An accepted
official *contact* is not permission to contact a held *candidate*.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import re
import uuid
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import agent_work_service as AGENT
import company_runtime_scope as SCOPE
import prospect_identity_risk as IDENTITY
import prospect_contact_service as CONTACT
import prospect_score_service as SCORE
from db import get_conn, now_str

VERSION = "held-contact-cached-official-proof-v1"
TZ = ZoneInfo("Asia/Shanghai")
PER_CYCLE_CAP = 1
DAILY_CAP = 2
PAGE_MAX_AGE_DAYS = 90
DDL = """CREATE TABLE IF NOT EXISTS prospect_held_contact_cache_recoveries(
 id TEXT PRIMARY KEY, candidate_id TEXT NOT NULL, contact_id TEXT NOT NULL UNIQUE,
 evidence_id TEXT NOT NULL, page_sha256 TEXT NOT NULL, created_at TEXT NOT NULL
)"""


def _has_table(conn):
    return bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='prospect_held_contact_cache_recoveries'"
    ).fetchone())


def _host(value):
    try:
        raw = str(value or "").strip()
        u = urlparse(raw if "://" in raw else "https://" + raw)
        return (u.hostname or "").lower().removeprefix("www.")
    except ValueError:
        return ""


def _exact_official_https(url, domain):
    try:
        u = urlparse(str(url or ""))
        return bool(u.scheme == "https" and u.hostname and not u.username
                    and not u.password and u.port in (None, 443)
                    and _host(url) == domain)
    except ValueError:
        return False


def _match_email_excerpt(raw, email):
    """Require the entire email, not a substring of a different mailbox."""
    text = str(raw or "")
    if len(text) < 50 or not email:
        return None
    pattern = r"(?<![a-z0-9.!#$%&'*+/=?^_`{|}~-])" + re.escape(email) + r"(?![a-z0-9.-])"
    found = re.search(pattern, text, re.I)
    if not found:
        return None
    return " ".join(text[max(0,found.start()-170):found.end()+170].split())[:500]


def _proof(conn, candidate, contact, *, now=None):
    """Pure validator: matching saved HTML text is evidence, not a search hit."""
    if candidate.get("discovery_status") != "on_hold" or candidate.get("crm_customer_id"):
        return None
    if candidate.get("contact_research_outcome") != "relevant_no_verified_contact":
        return None
    if candidate.get("buyer_fit") not in {"target_buyer", "distributor_buyer"}:
        return None
    if candidate.get("country_validation_status") != "confirmed":
        return None
    domain = _host(candidate.get("domain") or candidate.get("website"))
    if not domain or IDENTITY.needs_repair(candidate.get("company_name"),domain):
        return None
    email = CONTACT.normalize_email(contact.get("email"))
    if not email or email.rsplit("@", 1)[-1] != domain:
        return None
    url = contact.get("source_url")
    if not _exact_official_https(url, domain):
        return None
    if not str(contact.get("source_type") or "").startswith("company_"):
        return None
    if contact.get("verification_status") not in {"likely", "verified", "discovered"}:
        return None
    if not AGENT._strict_auto_accept(contact):
        return None
    stamp = now or dt.datetime.now(TZ).replace(tzinfo=None)
    oldest = (stamp - dt.timedelta(days=PAGE_MAX_AGE_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    newest = (stamp + dt.timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    # Exact saved URL, official fetched page, bounded freshness. Search
    # snippets / directories / third-party hint rows can NEVER satisfy this.
    for page in conn.execute(
        """SELECT id,raw_text FROM prospect_evidence
           WHERE candidate_id=? AND evidence_type='website_page'
             AND source_url=? AND created_at>=? AND created_at<=?
           ORDER BY created_at DESC,id DESC LIMIT 5""",
        (candidate["id"],url,oldest,newest),
    ):
        excerpt = _match_email_excerpt(page["raw_text"], email)
        if excerpt:
            return {"evidence_id":page["id"],
                    "page_sha256":hashlib.sha256(str(page["raw_text"]).encode()).hexdigest(),
                    "source_excerpt":excerpt}
    return None


def _eligible(conn):
    if SCOPE.active_company() != "LANJING":
        return []
    rows = [dict(x) for x in conn.execute(
        """SELECT * FROM prospect_candidates
           WHERE discovery_status='on_hold' AND crm_customer_id IS NULL
             AND contact_research_outcome='relevant_no_verified_contact'
             AND country_validation_status='confirmed'
             AND buyer_fit IN ('target_buyer','distributor_buyer')
           ORDER BY review_priority DESC,id LIMIT 100""",
    )]
    import prospect_inventory_v3 as INV
    _,duplicates=INV.canonical(conn)
    seen = set()
    results = []
    for candidate in rows:
        if candidate["id"] in duplicates:continue
        for row in conn.execute(
            """SELECT * FROM prospect_contacts
               WHERE candidate_id=? AND verification_status IN
                 ('likely','verified','discovered') AND email IS NOT NULL
               ORDER BY confidence DESC,id LIMIT 20""",
            (candidate["id"],),
        ):
            contact = dict(row)
            if contact["id"] in seen:
                continue
            if _has_table(conn) and conn.execute(
                "SELECT 1 FROM prospect_held_contact_cache_recoveries WHERE contact_id=?",
                (contact["id"],),
            ).fetchone():
                continue
            proof = _proof(conn,candidate,contact)
            if proof:
                seen.add(contact["id"])
                results.append((candidate,contact,proof))
    return results


def run_once(*,limit=PER_CYCLE_CAP):
    """One CRM-owned cycle; no requests, provider, promotions or sends."""
    conn = get_conn()
    events = []
    try:
        if SCOPE.active_company() != "LANJING":
            return {"ok":True,"processed":0,"no_outbound":True,"no_hold_release":True}
        for candidate,contact,_ in _eligible(conn):
            if len(events) >= max(0,min(int(limit),PER_CYCLE_CAP)):
                break
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(DDL)
                stamp = now_str()
                used = conn.execute(
                    "SELECT COUNT(*) FROM prospect_held_contact_cache_recoveries WHERE created_at>=?",
                    (stamp[:10],),
                ).fetchone()[0]
                if used >= DAILY_CAP:
                    conn.rollback()
                    break
                fresh_candidate = conn.execute(
                    "SELECT * FROM prospect_candidates WHERE id=?",(candidate["id"],)
                ).fetchone()
                fresh_contact = conn.execute(
                    "SELECT * FROM prospect_contacts WHERE id=? AND candidate_id=?",
                    (contact["id"],candidate["id"]),
                ).fetchone()
                if not fresh_candidate or not fresh_contact:
                    conn.rollback()
                    continue
                proof = _proof(conn,dict(fresh_candidate),dict(fresh_contact))
                if not proof or conn.execute(
                    "SELECT 1 FROM prospect_held_contact_cache_recoveries WHERE contact_id=?",
                    (contact["id"],),
                ).fetchone():
                    conn.rollback()
                    continue
                conn.execute(
                    """INSERT INTO prospect_held_contact_cache_recoveries
                       (id,candidate_id,contact_id,evidence_id,page_sha256,created_at)
                       VALUES(?,?,?,?,?,?)""",
                    ("HCCR-"+uuid.uuid4().hex,candidate["id"],contact["id"],
                     proof["evidence_id"],proof["page_sha256"],stamp),
                )
                cur = conn.execute(
                    """UPDATE prospect_contacts SET verification_status='accepted',
                         verification_reason=?,
                         source_text=?,updated_at=?
                       WHERE id=? AND candidate_id=?
                         AND verification_status IN ('likely','verified','discovered')""",
                    ("CRM automatic cached exact-domain official-page contact verification; "
                     "held candidate unchanged",proof["source_excerpt"],stamp,
                     contact["id"],candidate["id"]),
                )
                if cur.rowcount != 1:
                    conn.rollback()
                    continue
                SCORE.recalculate(conn,candidate["id"])
                conn.commit()
                events.append({"candidate_id":candidate["id"],"contact_id":contact["id"],
                               "state":"accepted_contact_only"})
            except Exception:
                conn.rollback()
                raise
        return {"ok":True,"version":VERSION,"processed":len(events),"results":events,
                "website_requests":0,"provider_calls":0,"research_attempts_reset":0,
                "no_hold_release":True,"no_promotion":True,"no_outbound":True}
    finally:
        conn.close()


def report(conn):
    if not _has_table(conn):
        recovered=0
    else:
        recovered=conn.execute(
            "SELECT COUNT(*) FROM prospect_held_contact_cache_recoveries"
        ).fetchone()[0]
    eligible = _eligible(conn)
    return {"version":VERSION,"recovered_contacts":recovered,
            "eligible_cached_official_contacts":len(eligible),
            "daily_cap":DAILY_CAP,"no_outbound":True,"no_hold_release":True}
