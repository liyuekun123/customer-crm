"""Evidence-bounded contact-role intelligence without guessed employee identities.

An exact role-bearing mailbox identifies the company's *departmental function*
only. It does not identify an individual buyer or prove purchases. This
module does not fetch websites, use AI, or make outbound decisions.
"""
from __future__ import annotations

from collections import Counter
import re
import datetime as dt
from urllib.parse import urlparse
import lanjing_contact_priority as PURPOSE

VERSION = "contact-intelligence-buyer-role-v1"

# Entire local part must match. Do NOT use substring, fuzzy pattern or
# first-name resemblance (e.g. buyerjohn@, technicalhelp@).
DEPARTMENT_MAILBOX_ROLES = {
    "procurement": "procurement", "purchasing": "procurement",
    "purchase": "procurement", "sourcing": "procurement",
    "buyer": "procurement", "buying": "procurement",
    "supplychain": "supply_chain", "supply-chain": "supply_chain",
    "supply_chain": "supply_chain", "supply.chain": "supply_chain",
    "technical": "technical", "tech": "technical",
    "research": "rd", "r-and-d": "rd", "r_and_d": "rd",
    "product": "product",
    "sales": "sales_referral", "export": "sales_referral",
}
BUYER_FUNCTION_ROLES = {"procurement", "supply_chain", "technical", "rd", "product"}
NAMED_ROLES = BUYER_FUNCTION_ROLES | {"management"}
MAX_SOURCE_AGE_DAYS = 90
_PUBLIC_EMAIL = re.compile(r"[a-z0-9.!#$%&'*+/=?^_\x60{|}~-]+@[a-z0-9.-]+\.[a-z]{2,}",re.I)


def _official_host(url: str | None) -> str:
    try:
        parsed = urlparse(str(url or ""))
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username
                or parsed.password or parsed.port not in (None, 443)):
            return ""
        return parsed.hostname.lower().removeprefix("www.")
    except ValueError:
        return ""


def departmental_function(email: str | None) -> str | None:
    value = str(email or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9._-]+@[a-z0-9.-]+\.[a-z]{2,}", value):
        return None
    return DEPARTMENT_MAILBOX_ROLES.get(value.split("@", 1)[0])


def role_evidence(contact: dict) -> dict:
    """Separate a named employee from a department inbox and generic gateway."""
    role = str(contact.get("role_type") or "unknown")
    func = departmental_function(contact.get("email"))
    name = str(contact.get("name") or "").strip()
    status = str(contact.get("verification_status") or "")
    if not PURPOSE.prospect_referral_eligible(contact):
        return {"kind":"excluded_referral_route","department_function":func,"named_buyer_confirmed":False,"purchase_proven":False,"role_basis":"sales_or_unrelated_mailbox_purpose"}
    if func and not name:
        return {
            "kind": "department_function_mailbox",
            "department_function": func,
            "named_buyer_confirmed": False,
            "purchase_proven": False,
            "role_basis": "exact_email_local_part",
        }
    if (name and not PURPOSE.is_shared_mailbox(contact.get("email")) and role in NAMED_ROLES
            and status in {"accepted", "verified"}
            and str(contact.get("source_type") or "").startswith("company_")
            and (contact.get("email") or contact.get("linkedin"))):
        return {
            "kind": "named_role_claim",
            "department_function": role,
            "named_buyer_confirmed": False,
            "purchase_proven": False,
            "role_basis": "official_named_role_metadata_requires_original_page",
        }
    if bool(contact.get("is_gateway")):
        return {
            "kind": "company_referral_gateway",
            "department_function": None,
            "named_buyer_confirmed": False,
            "purchase_proven": False,
            "role_basis": "documented_general_referral",
        }
    return {
        "kind": "unverified_role",
        "department_function": func,
        "named_buyer_confirmed": False,
        "purchase_proven": False,
        "role_basis": "insufficient_role_evidence",
    }


def named_buyer_page_proof(conn, candidate: dict, contact: dict, *, now=None) -> dict | None:
    """Verify same original official page names ONE mailbox holder and role.

    Requires name, role title and email within one tight text span, with no
    competing email addresses. A bare team listing/name, a guessed email or a
    LinkedIn link cannot qualify. Never declares a purchase or contacts them.
    """
    meta=role_evidence(contact)
    if meta["kind"]!="named_role_claim":
        return None
    if meta["department_function"] not in BUYER_FUNCTION_ROLES:
        return None
    if candidate.get("discovery_status") not in {"discovered","qualified"}:
        return None
    domain=str(candidate.get("domain") or "").lower().strip().removeprefix("www.")
    if not domain:
        domain=_official_host(candidate.get("website"))
    url=str(contact.get("source_url") or "")
    if not domain or _official_host(url)!=domain:
        return None
    email=str(contact.get("email") or "").strip().lower()
    if not _PUBLIC_EMAIL.fullmatch(email) or email.rsplit("@",1)[-1]!=domain or PURPOSE.is_shared_mailbox(email) or not PURPOSE.prospect_referral_eligible(contact):
        return None
    name=" ".join(str(contact.get("name") or "").split())
    title=" ".join(str(contact.get("job_title") or "").split())
    if (len(name)<4 or len(name)>90 or len(title)<5 or len(title)>130
            or not re.search(r"[a-z]",name,re.I)):
        return None
    stamp=now or dt.datetime.now()
    since=(stamp-dt.timedelta(days=MAX_SOURCE_AGE_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    until=(stamp+dt.timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    pattern=re.compile(
        r"(?<![a-z0-9.!#$%&'*+/=?^_\x60{|}~-])" + re.escape(email)
        + r"(?![a-z0-9-]|\.[a-z0-9-])",re.I
    )
    for page in conn.execute(
        """SELECT id,raw_text FROM prospect_evidence
           WHERE candidate_id=? AND evidence_type='website_page'
             AND source_url=? AND created_at>=? AND created_at<=?
           ORDER BY created_at DESC,id DESC LIMIT 8""",
        (candidate["id"],url,since,until),
    ):
        raw=str(page["raw_text"] or "")
        for match in pattern.finditer(raw):
            span=raw[max(0,match.start()-120):min(len(raw),match.end()+100)]
            if name.lower() not in span.lower() or title.lower() not in span.lower():
                continue
            # More than one email in this segment makes a name/role pairing
            # ambiguous; fail closed instead of attaching a colleague's inbox.
            if len(_PUBLIC_EMAIL.findall(span))!=1:
                continue
            return {
                "evidence_id":page["id"],"source_url":url,
                "kind":"named_official_buyer_role",
                "department_function":meta["department_function"],
                "purchase_proven":False,
                "outbound_authorized":False,
            }
    return None


def summary(contacts: list[dict]) -> dict:
    counts = Counter(role_evidence(c)["kind"] for c in contacts)
    return {
        "version": VERSION,
        "named_role_claims_not_page_verified": counts["named_role_claim"],
        "department_function_mailboxes": counts["department_function_mailbox"],
        "referral_gateways": counts["company_referral_gateway"],
        "unverified_roles": counts["unverified_role"],
        "excluded_referral_routes":counts["excluded_referral_route"],
        "department_mailbox_not_named_buyer": True,
        "no_purchase_inference": True,
        "no_outbound_authority": True,
    }
