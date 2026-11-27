"""Read-only proof of a company-published, otherwise unclassified email gateway.

An official mailbox is a *referral channel*, not proof of the named person,
their purchasing authority, or a purchased product. Does not grant promotion
or outbound permission. Matches a saved first-party original exactly.
"""
from __future__ import annotations

import datetime as dt
import re
from urllib.parse import urlparse
import prospect_contact_role_intelligence as ROLE_INTELLIGENCE
import lanjing_contact_priority as PURPOSE

MAX_PAGE_AGE_DAYS=90
MIN_CONFIDENCE=0.65


def _hostname(text):
    try:
        u=urlparse(str(text or ""))
        if u.scheme!="https" or not u.hostname or u.username or u.password or u.port not in (None,443):
            return ""
        return u.hostname.lower().removeprefix("www.")
    except ValueError:
        return ""


def proof(conn,candidate,contact,*,now=None,allow_department_mailbox=False):
    """Return a saved page citation for a domain-matched generic referral email.

    Require the literal email on the exact previously fetched HTTPS company
    page. Search summaries, derived scores, candidate source_text and older
    cached discovery hints do not count.
    """
    if not PURPOSE.prospect_referral_eligible(contact):return None
    if candidate.get("discovery_status") not in {"discovered","qualified"}:
        return None
    if candidate.get("crm_customer_id") or candidate.get("country_validation_status")!="confirmed":
        return None
    if candidate.get("buyer_fit") not in {"target_buyer","distributor_buyer"}:
        return None
    if contact.get("verification_status") not in {"likely","verified","discovered"}:
        return None
    role = str(contact.get("role_type") or "unknown")
    department_function = ROLE_INTELLIGENCE.departmental_function(contact.get("email"))
    is_department = (
        allow_department_mailbox
        and department_function in ROLE_INTELLIGENCE.BUYER_FUNCTION_ROLES
        and role in {"unknown", "general", department_function}
    )
    if (role not in {"unknown","general"} and not is_department) or contact.get("name"):
        return None
    if float(contact.get("confidence") or 0)<MIN_CONFIDENCE:
        return None
    if not str(contact.get("source_type") or "").startswith("company_"):
        return None
    domain = str(candidate.get("domain") or "").strip().lower().removeprefix("www.")
    if not domain:
        domain=_hostname(candidate.get("website"))
    else:
        parsed=urlparse("https://"+domain)
        domain=(parsed.hostname or "").removeprefix("www.")
    source=str(contact.get("source_url") or "")
    if not domain or _hostname(source)!=domain:
        return None
    email=str(contact.get("email") or "").strip().lower()
    if (email.count("@")!=1 or email.rsplit("@",1)[-1]!=domain
            or not re.fullmatch(r"[a-z0-9.!#$%&'*+/=?^_\x60{|}~-]+@[a-z0-9.-]+\.[a-z]{2,}",email)):
        return None
    stamp=now or dt.datetime.now()
    oldest=(stamp-dt.timedelta(days=MAX_PAGE_AGE_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    newest=(stamp+dt.timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    # A published mailbox may end a sentence ("technical@firm.com.").
    # Allow terminal punctuation, but not a longer email/domain suffix such
    # as ".co.uk" or ".invalid" to be mistaken for the exact mailbox.
    pattern=re.compile(
        r"(?<![a-z0-9.!#$%&'*+/=?^_\x60{|}~-])"
        + re.escape(email) + r"(?![a-z0-9-]|\.[a-z0-9-])",
        re.I,
    )
    for row in conn.execute(
        """SELECT id,raw_text FROM prospect_evidence
           WHERE candidate_id=? AND evidence_type='website_page' AND source_url=?
             AND created_at>=? AND created_at<=?
           ORDER BY created_at DESC,id DESC LIMIT 8""",
        (candidate["id"],source,oldest,newest),
    ):
        raw=str(row["raw_text"] or "")
        if len(raw)<50:
            continue
        match=pattern.search(raw)
        if match:
            excerpt=" ".join(raw[max(0,match.start()-120):match.end()+120].split())[:450]
            return {"evidence_id":row["id"],"source_url":source,
                    "excerpt":excerpt,"gateway_only":True,
                    "department_function":department_function if is_department else None}
    return None
