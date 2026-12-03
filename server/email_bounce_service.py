"""Apply permanent DSN bounce evidence to CRM exactly once.

Phase 6 is deliberately narrow: only delivery failures are handled here. Ordinary
customer replies are not parsed, persisted, classified, or acted on by this module.
"""
from __future__ import annotations

import hashlib
import json
import re
import datetime
from urllib.parse import urlparse
from email.utils import getaddresses
from typing import Any

from db import now_str, IdGen
from importers import common as C
import search as S
import services as SV
import notification_service as NS


_SOURCE = "Email MCP IMAP退信同步"

PERMANENCE_RULE_VERSION = "permanent-bounce-v2-recipient-identity"
GENERAL_EMAIL_RULE_VERSION = "official-general-email-v1"
BUSINESS_EMAIL_RULE_VERSION = "official-business-email-v1"
ACCEPTED_WHATSAPP_RULE_VERSION = "accepted-whatsapp-v1"
_GENERAL_LOCALPARTS = frozenset({
    "info", "contact", "office", "hello", "admin", "enquiry", "inquiry",
    "general", "mail",
})
_BUSINESS_LOCALPART_RANK = {
    "procurement": 0,
    "purchasing": 1,
    "purchase": 2,
    "sourcing": 3,
    "buyer": 4,
    "sales": 5,
    "commercial": 6,
    "marketing": 7,
}
_OFFICIAL_GENERAL_SOURCE_PREFIXES = (
    "Agent官网研究:",
    "Prospect Discovery / company_homepage",
    "Prospect Discovery / company_contact_page",
)

_PERMANENT_DIAGNOSTIC = re.compile(
    r"\b5\d\d\b|\b5\.\d+\.\d+\b|"
    r"user unknown|unknown user|no such user|no such recipient|mailbox unavailable|"
    r"mailbox not found|recipient rejected|invalid recipient|"
    r"does not exist|doesn't exist|address rejected|unroute?able address|"
    r"host or domain name not found|mailbox full|quota exceeded|out of storage space",
    re.I,
)

_ENHANCED_CODE_RE = re.compile(r"\b([45]\.\d+\.\d+)\b")

_EXPLICIT_MISSING_MAILBOX = re.compile(
    r"\b(?:no such user|no such recipient|unknown user|user unknown|unknown recipient|"
    r"recipient (?:does not exist|not found|unknown)|"
    r"mailbox (?:does not exist|not found)|"
    r"(?:email |mail )?account (?:does not exist|not found)|"
    r"user doesn't exist|email account.{0,70}does not exist|"
    r"no existe ese usuario|email address could not be found|"
    r"invalid recipient|invalid mailbox|bad recipient address syntax|"
    r"undeliverable address)\b",re.I)

_MAILBOX_FULL_FAILURE = re.compile(
    r"\b(?:mailbox full|full mailbox|mailbox(?: for\s+user)? is full|"
    r"quota exceeded|over quota|out of storage space|insufficient storage|"
    r"quotaexceededexception|storage\s+quota)\b",
    re.I,
)

_MX_OR_ROUTING_FAILURE = re.compile(
    r"\b(?:host or domain name not found|domain (?:does not exist|not found)|"
    r"no mx\b|mx (?:record )?not found|unroute?able address|unable to route|"
    r"hop count exceeded|mail loop|routing loop|"
    r"sendernotauthenticatedforgroup|tenantattribution|relay access denied)\b",
    re.I,
)

_NON_ADDRESS_FAILURE = re.compile(
    r"\b(?:access denied|policy|spam|blocked|blacklist|blocklist|"
    r"relay denied|rate limit|temporary)\b",re.I)


_EXCHANGE_RECIPIENT_REJECTED_541 = re.compile(
    r"\b550\s+5\.4\.1\b.{0,80}\brecipient address rejected\b"
    r"|\brecipient address rejected\s*:\s*access denied\b",
    re.I,
)


def _enhanced_codes(item: dict[str, Any]) -> tuple[str, set[str]]:
    raw_status = str(item.get("status_code") or "").strip()
    raw_diag = str(item.get("diagnostic") or "").strip()
    status_matches = _ENHANCED_CODE_RE.findall(raw_status)
    diag_matches = _ENHANCED_CODE_RE.findall(raw_diag)
    primary = status_matches[0] if status_matches else (diag_matches[0] if diag_matches else raw_status)
    return primary, set(status_matches) | set(diag_matches)


def is_mailbox_full_bounce(item: dict[str, Any]) -> bool:
    """Detect recipient mailbox-full / over-quota DSNs (4.2.2, 5.2.2, quota exceeded)."""
    action = str(item.get("action") or "").lower().strip()
    if action not in ("", "failed"):
        return False
    if _sender_reputation_rejection(item):
        return False
    _, codes = _enhanced_codes(item)
    if codes & {"4.2.2", "5.2.2"}:
        return True
    combined = f"{item.get('status_code') or ''} {item.get('diagnostic') or ''}"
    return bool(_MAILBOX_FULL_FAILURE.search(combined))


def is_mx_or_routing_bounce(item: dict[str, Any]) -> bool:
    """Detect MX unreachable, bad domain, unrouteable address, or permanent routing/group blocks."""
    action = str(item.get("action") or "").lower().strip()
    if action not in ("", "failed"):
        return False
    if _sender_reputation_rejection(item):
        return False
    primary, codes = _enhanced_codes(item)
    if primary.startswith("4."):
        return False
    if codes & {"5.1.2", "5.4.4", "5.4.6", "5.4.14", "5.7.64", "5.7.133"}:
        return True
    combined = f"{item.get('status_code') or ''} {item.get('diagnostic') or ''}"
    return bool(_MX_OR_ROUTING_FAILURE.search(combined))


def proven_missing_mailbox(item:dict[str,Any]) -> bool:
    """Return True when DSN proves this recipient address must be marked do-not-send.

    Covers:
    - Nonexistent mailbox / bad recipient syntax (5.1.1, 5.1.3, 5.1.6, 5.1.10,
      M365 550 5.4.1 Recipient address rejected: Access denied, explicit user/recipient unknown)
    - MX unreachable / domain not found / unrouteable / permanent routing or tenant/group blocks
      (5.1.2, 5.4.4, 5.4.6, 5.4.14, 5.7.64, 5.7.133, Unrouteable address, Host not found)
    - Mailbox full / quota exceeded (4.2.2, 5.2.2, out of storage space, QuotaExceededException)

    Sender-reputation blocklist rejections (e.g. Spamhaus DBL) and ordinary 4xx transient
    server errors NEVER mark the recipient as do-not-send.
    """
    action=str(item.get('action') or '').lower().strip()
    diagnostic=str(item.get('diagnostic') or '')
    status_raw=str(item.get('status_code') or '').strip()
    combined=f"{status_raw} {diagnostic}"
    if action not in ('','failed'):
        return False
    if _sender_reputation_rejection(item):
        return False
    if is_mailbox_full_bounce(item):
        return True
    primary, codes = _enhanced_codes(item)
    if primary.startswith('4.'):
        return False
    if ('5.4.1' in codes and 'recipient address rejected' in combined.lower()) or _EXCHANGE_RECIPIENT_REJECTED_541.search(combined):
        return True
    if codes & {'5.1.1','5.1.3','5.1.6','5.1.10'}:
        return True
    if is_mx_or_routing_bounce(item):
        return True
    if _NON_ADDRESS_FAILURE.search(diagnostic):
        return False
    if _EXPLICIT_MISSING_MAILBOX.search(combined):
        return True
    return False


def has_blocking_bounce(conn, email: str) -> dict[str, Any] | None:
    """Return the latest non-sender-reputation permanent bounce for this address.

    Protects downstream follow-up selection, first-touch preflight, and pre-send
    gates even when a 5xx bounce was recorded as delivery_issue (without events.bounce_addr).
    """
    addr = _email(email)
    if not addr or conn is None:
        return None
    try:
        rows = conn.execute(
            """SELECT id, status_code, diagnostic, bounced_at, outbox_id, match_status
               FROM email_bounces
               WHERE lower(TRIM(IFNULL(recipient,'')))=?
                 AND match_status IN ('applied','contact_only')
               ORDER BY COALESCE(bounced_at, created_at) DESC, id DESC
               LIMIT 10""",
            (addr,),
        ).fetchall()
    except Exception:
        return None
    for raw in rows:
        item = dict(raw)
        if _sender_reputation_rejection(item):
            continue
        return item
    return None


def classify_permanent_bounce(item: dict[str, Any]) -> dict[str, Any]:
    """CRM-side defense-in-depth for permanent DSN evidence.

    Email MCP forwards both permanent and temporary DSNs. Mailbox-full / over-quota
    DSNs (4.2.2 / 5.2.2 / quota exceeded) and 5xx recipient/MX/routing failures
    are classified as permanent DNC-eligible bounces; other 4xx transient errors
    remain temporary.
    """
    action = str(item.get("action") or "").strip().lower()
    status = str(item.get("status_code") or "").strip()
    diagnostic = str(item.get("diagnostic") or "").strip()
    primary, codes = _enhanced_codes(item)
    mailbox_invalid = proven_missing_mailbox(item)

    if is_mailbox_full_bounce(item):
        return {
            "permanent": True,
            "recipient_invalid": True,
            "classification": "permanent",
            "reason": "mailbox_full_dnc",
            "rule_version": PERMANENCE_RULE_VERSION,
        }
    if status.startswith("4.") or primary.startswith("4."):
        return {
            "permanent": False,
            "recipient_invalid": False,
            "classification": "temporary",
            "reason": "enhanced_status_4xx",
            "rule_version": PERMANENCE_RULE_VERSION,
        }
    # The upstream mail server may supply only an SMTP 421/450/451/452 line.
    # This is temporary delivery trouble, not a nonexistent mailbox.
    if not status and re.search(r"\b4(?:[0-9]{2}|\.[0-9]+\.[0-9]+)\b",diagnostic):
        return {
            "permanent": False,
            "recipient_invalid": False,
            "classification": "temporary",
            "reason": "smtp_transient_diagnostic",
            "rule_version": PERMANENCE_RULE_VERSION,
        }
    if (status.startswith("5.") or primary.startswith("5.") or any(c.startswith("5.") for c in codes)) and action in {"", "failed"}:
        return {
            "permanent": True,
            "recipient_invalid": mailbox_invalid,
            "classification": "permanent",
            "reason": "enhanced_status_5xx",
            "rule_version": PERMANENCE_RULE_VERSION,
        }
    if action == "failed" and _PERMANENT_DIAGNOSTIC.search(f"{status} {diagnostic}"):
        return {
            "permanent": True,
            "recipient_invalid": mailbox_invalid,
            "classification": "permanent",
            "reason": "permanent_diagnostic",
            "rule_version": PERMANENCE_RULE_VERSION,
        }
    return {
        "permanent": False,
        "recipient_invalid": False,
        "classification": "unconfirmed",
        "reason": "insufficient_permanent_dsn_evidence",
        "rule_version": PERMANENCE_RULE_VERSION,
    }



def _email(value: Any) -> str:
    addr = str(value or "").strip().lower()
    if "@" in addr:
        local, domain = addr.rsplit("@", 1)
        if len(local) >= 2 and local.startswith('"') and local.endswith('"'):
            local = local[1:-1]
        addr = f"{local}@{domain}"
    return addr


def _mid(value: Any) -> str:
    value = str(value or "").strip()
    if not value:
        return ""
    return value[1:-1].strip().lower() if value.startswith("<") and value.endswith(">") else value.lower()


def _domain(value: Any) -> str:
    text = str(value or "").strip().lower()
    if not text:
        return ""
    if "@" in text and "://" not in text:
        return text.rsplit("@", 1)[-1].strip(".")
    if "://" not in text:
        text = "https://" + text
    try:
        host = (urlparse(text).hostname or "").lower().strip(".")
    except Exception:
        return ""
    return host[4:] if host.startswith("www.") else host


def _same_or_subdomain(email_domain: str, company_domain: str) -> bool:
    if not email_domain or not company_domain:
        return False
    return (
        email_domain == company_domain
        or email_domain.endswith("." + company_domain)
        or company_domain.endswith("." + email_domain)
    )


def _temporary_research_dnd(contact: dict[str, Any]) -> bool:
    return (
        bool(contact.get("is_do_not_send"))
        and str(contact.get("source") or "").startswith("Agent官网研究:")
        and str(contact.get("verify_result") or "") in {"", "待核验"}
        and "核验通过前禁止外发" in str(contact.get("verify_note") or "")
    )


def can_release_general_verification_dnd(contact: dict[str, Any]) -> bool:
    """Only release the temporary DND created by Agent website research."""
    return _temporary_research_dnd(contact)


def select_official_general_email_from_contacts(
    contacts: list[dict[str, Any]],
    *,
    customer_domain: str,
    bounced_email: str,
    historical_bounced_emails: set[str] | list[str] | tuple[str, ...] = (),
) -> dict[str, Any]:
    """Select existing official-site general-mailbox evidence; no web access."""
    bounced = _email(bounced_email)
    blocked = {_email(x) for x in historical_bounced_emails if _email(x)}
    if bounced:
        blocked.add(bounced)
    company_domain = _domain(customer_domain)
    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()

    for raw in contacts:
        contact = dict(raw)
        email = _email(contact.get("email"))
        if not email or email in seen or email in blocked:
            continue
        local = email.split("@", 1)[0]
        if local not in _GENERAL_LOCALPARTS:
            continue
        source = str(contact.get("source") or "").strip()
        if not source.startswith(_OFFICIAL_GENERAL_SOURCE_PREFIXES):
            continue
        if company_domain and not _same_or_subdomain(_domain(email), company_domain):
            continue
        verify = str(contact.get("verify_result") or "").strip()
        if verify in {"退信", "无MX", "语法非法", "封禁"}:
            continue
        if str(contact.get("email_status") or "").strip().lower() in {"bounce", "delivery_issue"}:
            continue
        if bool(contact.get("is_do_not_send")) and not _temporary_research_dnd(contact):
            continue
        seen.add(email)
        candidates.append(contact)

    candidates.sort(
        key=lambda x: (
            0 if str(x.get("source") or "").startswith(
                "Prospect Discovery / company_homepage"
            ) else 1,
            0 if str(x.get("role_class") or "") == "general" else 1,
            str(x.get("id") or ""),
        )
    )
    return {
        "status": "official_general_email_found" if candidates else "no_official_general_email",
        "contact": candidates[0] if candidates else None,
        "candidate_count": len(candidates),
        "candidate_ids": [str(x.get("id") or "") for x in candidates],
        "rule": GENERAL_EMAIL_RULE_VERSION,
    }


def select_official_general_email_candidate(
    conn,
    customer_id: str,
    bounced_email: str,
) -> dict[str, Any]:
    customer = conn.execute(
        "SELECT domain FROM customers WHERE id=?",
        (customer_id,),
    ).fetchone()
    contacts = [
        dict(r) for r in conn.execute(
            "SELECT * FROM contacts WHERE customer_id=?",
            (customer_id,),
        ).fetchall()
    ]
    historical = {
        _email(r["bounce_addr"])
        for r in conn.execute(
            """SELECT DISTINCT bounce_addr FROM events
               WHERE customer_id=? AND TRIM(COALESCE(bounce_addr,''))<>''""",
            (customer_id,),
        ).fetchall()
        if _email(r["bounce_addr"])
    }
    return select_official_general_email_from_contacts(
        contacts,
        customer_domain=(customer["domain"] if customer else ""),
        bounced_email=bounced_email,
        historical_bounced_emails=historical,
    )



def select_official_business_email_from_contacts(
    contacts: list[dict[str, Any]],
    *,
    customer_domain: str,
    bounced_email: str,
    historical_bounced_emails: set[str] | list[str] | tuple[str, ...] = (),
) -> dict[str, Any]:
    """Select existing official procurement/sales mailbox evidence; no web access."""
    bounced = _email(bounced_email)
    blocked = {_email(x) for x in historical_bounced_emails if _email(x)}
    if bounced:
        blocked.add(bounced)
    company_domain = _domain(customer_domain)
    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()

    for raw in contacts:
        contact = dict(raw)
        email = _email(contact.get("email"))
        if not email or email in seen or email in blocked:
            continue
        local = email.split("@", 1)[0]
        if local not in _BUSINESS_LOCALPART_RANK:
            continue
        source = str(contact.get("source") or "").strip()
        if not source.startswith(_OFFICIAL_GENERAL_SOURCE_PREFIXES):
            continue
        if company_domain and not _same_or_subdomain(_domain(email), company_domain):
            continue
        verify = str(contact.get("verify_result") or "").strip()
        if verify in {"退信", "无MX", "语法非法", "封禁"}:
            continue
        if str(contact.get("email_status") or "").strip().lower() in {"bounce", "delivery_issue"}:
            continue
        if bool(contact.get("is_do_not_send")) and not _temporary_research_dnd(contact):
            continue
        seen.add(email)
        candidates.append(contact)

    candidates.sort(
        key=lambda x: (
            _BUSINESS_LOCALPART_RANK.get(
                _email(x.get("email")).split("@", 1)[0], 99
            ),
            0 if str(x.get("role_class") or "") == "采购" else 1,
            0 if str(x.get("source") or "").startswith(
                "Prospect Discovery / company_contact_page"
            ) else 1,
            str(x.get("id") or ""),
        )
    )
    return {
        "status": "official_business_email_found" if candidates else "no_official_business_email",
        "contact": candidates[0] if candidates else None,
        "candidate_count": len(candidates),
        "candidate_ids": [str(x.get("id") or "") for x in candidates],
        "rule": BUSINESS_EMAIL_RULE_VERSION,
    }


def select_official_business_email_candidate(
    conn,
    customer_id: str,
    bounced_email: str,
) -> dict[str, Any]:
    customer = conn.execute(
        "SELECT domain FROM customers WHERE id=?",
        (customer_id,),
    ).fetchone()
    contacts = [
        dict(r) for r in conn.execute(
            "SELECT * FROM contacts WHERE customer_id=?",
            (customer_id,),
        ).fetchall()
    ]
    historical = {
        _email(r["bounce_addr"])
        for r in conn.execute(
            """SELECT DISTINCT bounce_addr FROM events
               WHERE customer_id=? AND TRIM(COALESCE(bounce_addr,''))<>''""",
            (customer_id,),
        ).fetchall()
        if _email(r["bounce_addr"])
    }
    return select_official_business_email_from_contacts(
        contacts,
        customer_domain=(customer["domain"] if customer else ""),
        bounced_email=bounced_email,
        historical_bounced_emails=historical,
    )



def _phone_digits(value: Any) -> str:
    return re.sub(r"\D", "", str(value or ""))


def _accepted_whatsapp_evidence(
    conn,
    *,
    customer_id: str,
    contact: dict[str, Any],
) -> dict[str, Any] | None:
    def load(kind):
        if kind=="inbound":
            return conn.execute(
                """SELECT id,phone_e164,event_id FROM whatsapp_inbound
                   WHERE customer_id=? AND contact_id=? AND match_status='imported'
                   ORDER BY updated_at DESC,id DESC""",
                (customer_id,contact.get("id"))).fetchall()
        if kind=="sent":
            return conn.execute(
                """SELECT id,phone_e164,sent_event_id FROM whatsapp_outbox
                   WHERE customer_id=? AND contact_id=? AND status='sent'
                   ORDER BY COALESCE(executed_at,updated_at,created_at) DESC,id DESC""",
                (customer_id,contact.get("id"))).fetchall()
        if kind=="lookup":
            return conn.execute(
                """SELECT pc.id,pc.candidate_id,pc.whatsapp,pc.wa_lookup_status,
                          pc.wa_checked_at,pc.wa_lookup_source
                   FROM prospect_contacts pc JOIN prospect_candidates p ON p.id=pc.candidate_id
                   WHERE p.crm_customer_id=? AND pc.wa_lookup_status='registered'""",
                (customer_id,)).fetchall()
        raise ValueError("Unknown WhatsApp evidence")
    return accepted_whatsapp_evidence_from_rows(contact,load)


def accepted_whatsapp_evidence_from_rows(contact,load):
    digits = _phone_digits(contact.get("whatsapp"))
    if not 7 <= len(digits) <= 15:
        return None

    # Strongest evidence: a real imported inbound message bound to this exact
    # CRM contact and the exact stored WhatsApp number.
    for row in load("inbound"):
        if _phone_digits(row["phone_e164"]) == digits:
            return {
                "kind": "imported_inbound",
                "ref_id": row["id"],
                "event_id": row["event_id"],
            }

    # A confirmed sent record is also real channel evidence; draft/approved/
    # scheduled/failed states do not count.
    for row in load("sent"):
        if _phone_digits(row["phone_e164"]) == digits:
            return {
                "kind": "confirmed_sent",
                "ref_id": row["id"],
                "event_id": row["sent_event_id"],
            }

    # Prospect lookup evidence is accepted only when it is registered and can
    # be traced to the same promoted CRM customer. Prefer the deterministic
    # provenance marker when present; otherwise require an exact number match.
    notes = str(contact.get("notes") or "")
    marker = re.search(r"Prospect\s+(\S+)\s+/\s+contact\s+(\S+)", notes)
    rows = load("lookup")
    matches = []
    for row in rows:
        if _phone_digits(row["whatsapp"]) != digits:
            continue
        if marker and (
            row["candidate_id"] != marker.group(1) or row["id"] != marker.group(2)
        ):
            continue
        matches.append(dict(row))
    if len(matches) == 1:
        row = matches[0]
        return {
            "kind": "registered_lookup",
            "ref_id": row["id"],
            "checked_at": row.get("wa_checked_at"),
            "source": row.get("wa_lookup_source"),
        }
    return None


def select_accepted_whatsapp_candidate(
    conn,
    customer_id: str,
) -> dict[str, Any]:
    """Select only WhatsApp numbers with existing real acceptance evidence.

    This function never performs a number lookup and never converts phone ->
    WhatsApp. It consumes existing evidence only.
    """
    rows=conn.execute(
        """SELECT * FROM contacts
           WHERE customer_id=? AND TRIM(COALESCE(whatsapp,''))<>''""",
        (customer_id,),
    ).fetchall()
    return select_accepted_whatsapp_from_contacts(rows,lambda contact:_accepted_whatsapp_evidence(
        conn,customer_id=customer_id,contact=contact))


def select_accepted_whatsapp_from_contacts(contacts,evidence_for):
    role_rank = {"采购": 0, "R&D": 1, "老板": 2}
    candidates: list[dict[str, Any]] = []
    for raw in contacts:
        contact = dict(raw)
        if bool(contact.get("is_do_not_send")):
            continue
        evidence = evidence_for(contact)
        if not evidence:
            continue
        contact["_wa_evidence"] = evidence
        candidates.append(contact)

    evidence_rank = {
        "imported_inbound": 0,
        "registered_lookup": 1,
        "confirmed_sent": 2,
    }
    candidates.sort(
        key=lambda x: (
            evidence_rank.get(
                str((x.get("_wa_evidence") or {}).get("kind") or ""), 9
            ),
            -int(bool(x.get("is_fallback"))),
            -int(bool(x.get("is_primary"))),
            role_rank.get(str(x.get("role_class") or ""), 3),
            str(x.get("id") or ""),
        )
    )
    return {
        "status": "accepted_whatsapp_found" if candidates else "no_accepted_whatsapp",
        "contact": candidates[0] if candidates else None,
        "candidate_count": len(candidates),
        "candidate_ids": [str(x.get("id") or "") for x in candidates],
        "rule": ACCEPTED_WHATSAPP_RULE_VERSION,
        "evidence": (
            dict(candidates[0].get("_wa_evidence") or {})
            if candidates else None
        ),
    }


def _recipients(row: dict[str, Any]) -> set[str]:
    return {
        _email(addr)
        for _, addr in getaddresses([str(row.get("to_addr") or ""), str(row.get("cc") or "")])
        if addr and addr.strip()
    }


def _bounce_id(folder: str, uidvalidity: str, uid: str, recipient: str) -> str:
    raw = f"{folder}\n{uidvalidity}\n{uid}\n{recipient}".encode("utf-8")
    return "BNC-" + hashlib.sha256(raw).hexdigest()[:20]


def _find_outbound(conn, item: dict[str, Any]) -> dict[str, Any]:
    """Return a conservative match descriptor.

    Strong match: RFC Message-ID + recipient in the original CRM envelope.
    Historical fallback: outbound event Message-ID + exact contact email.
    Only when the DSN has no original Message-ID may a unique recipient+subject
    outbox match be used.
    """
    recipient = _email(item.get("recipient"))
    original_mid = _mid(item.get("original_message_id"))
    subject = str(item.get("original_subject") or "").strip()

    if not item.get("original_recipient_confirmed", True):
        return {"status": "unmatched", "reason": "DSN recipient does not match attached original headers"}

    if original_mid:
        rows = [
            dict(r) for r in conn.execute(
                """SELECT * FROM email_outbox
                   WHERE COALESCE(smtp_message_id,'')<>''
                     AND status IN ('sent','sent_archive_failed')
                   ORDER BY sent_at DESC, id DESC"""
            )
            if _mid(r["smtp_message_id"]) == original_mid
        ]
        rows = [r for r in rows if recipient in _recipients(r)]
        if len(rows) == 1:
            return {"status": "applied", "outbox": rows[0]}
        if len(rows) > 1:
            return {"status": "ambiguous", "reason": "multiple outbox rows match Message-ID + recipient"}

        events = [
            dict(r) for r in conn.execute(
                """SELECT e.*, ct.email contact_email
                   FROM events e
                   LEFT JOIN contacts ct ON ct.id=e.contact_id
                   WHERE e.channel='email' AND e.direction='out'
                     AND COALESCE(e.message_id,'')<>''"""
            )
            if _mid(r["message_id"]) == original_mid and _email(r["contact_email"]) == recipient
        ]
        if len(events) == 1:
            return {
                "status": "contact_only",
                "customer_id": events[0]["customer_id"],
                "contact_id": events[0].get("contact_id"),
                "outbound_event_id": events[0]["id"],
            }
        if len(events) > 1:
            return {"status": "ambiguous", "reason": "multiple outbound events match Message-ID + recipient"}

        # A supplied but unknown Message-ID is stronger evidence than subject text.
        # Do not silently downgrade to fuzzy matching.
        return {"status": "unmatched", "reason": "original Message-ID not found in CRM"}

    if recipient and subject:
        rows = [
            dict(r) for r in conn.execute(
                """SELECT * FROM email_outbox
                   WHERE status IN ('sent','sent_archive_failed') AND subject=?
                   ORDER BY sent_at DESC, id DESC""",
                (subject,),
            )
            if recipient in _recipients(r)
        ]
        if len(rows) == 1:
            return {"status": "applied", "outbox": rows[0]}
        if len(rows) > 1:
            return {"status": "ambiguous", "reason": "multiple outbox rows match recipient + subject"}

    return {"status": "unmatched", "reason": "no unique outbound evidence"}


def _reason(item: dict[str, Any]) -> str:
    parts = [
        str(item.get("status_code") or "").strip(),
        str(item.get("diagnostic") or "").strip(),
    ]
    return " | ".join(x for x in parts if x) or "永久退信 / permanent delivery failure"


def _sender_reputation_rejection(item: dict[str, Any]) -> bool:
    diagnostic = " ".join(str(item.get('diagnostic') or '').lower().split())
    return any(term in diagnostic for term in (
        'spamhaus dbl', 'domain blocklist', 'domain blacklist',
        'sender domain is blocklisted', 'sender domain is blacklisted',
        'sender domain is listed', 'sending domain is listed',
        'domain is listed in', 'domain listed in spamhaus',
        'url listed in spamhaus', 'blocked sender domain',
    ))


def _mark_contacts(conn, customer_id: str, recipient: str, *, preferred_id: str | None,
                   reason: str, when: str) -> str | None:
    rows = [
        dict(r) for r in conn.execute(
            """SELECT * FROM contacts
               WHERE customer_id=? AND lower(COALESCE(email,''))=?
               ORDER BY CASE WHEN id=? THEN 0 ELSE 1 END, id""",
            (customer_id, recipient, preferred_id or ""),
        )
    ]
    # Never attach a bounced CC address to the outbox's primary To contact.
    # A contact is eligible only when its own mailbox exactly equals the DSN recipient.
    chosen = rows[0]["id"] if rows else None
    for contact in rows:
        new_note = reason
        old_note = str(contact.get("verify_note") or "").strip()
        if old_note and reason not in old_note:
            new_note = f"{old_note}\n{reason}"
        conn.execute(
            """UPDATE contacts SET
                   email_status='bounce', is_do_not_send=1, is_primary=0,
                   verify_result='退信', verify_note=?, verified_at=?
               WHERE id=?""",
            (new_note, when, contact["id"]),
        )
        for field, new in (
            ("email_status", "bounce"),
            ("is_do_not_send", 1),
            ("is_primary", 0),
            ("verify_result", "退信"),
            ("verify_note", new_note),
            ("verified_at", when),
        ):
            SV.log_change(
                conn, "contacts", contact["id"], field, contact.get(field), new,
                reason=f"自动退信同步：{recipient}", actor="system",
            )
    return chosen


def _mark_delivery_review(conn, customer_id: str, recipient: str, *,
                          preferred_id: str | None, reason: str, when: str) -> str | None:
    """Hold future autonomous use of a technically rejected mailbox, not DNC.

    This changes VERIFIED -> pending only for a contact not already DNC.
    A preexisting opt-out/bounce suppression is preserved, never released
    merely because another later message had a routing or policy error.
    """
    rows=[dict(r) for r in conn.execute(
        """SELECT * FROM contacts WHERE customer_id=?
           AND lower(COALESCE(email,''))=? ORDER BY CASE WHEN id=? THEN 0 ELSE 1 END,id""",
        (customer_id,recipient,preferred_id or ""))]
    for contact in rows:
        if contact.get('is_do_not_send'):
            continue
        old_note=str(contact.get('verify_note') or '').strip()
        new_note=old_note if reason in old_note else (old_note+'\n'+reason).strip()
        changes={'email_status':'delivery_issue','verify_result':'待核验',
                 'verify_note':new_note,'verified_at':when}
        conn.execute("""UPDATE contacts SET email_status=?,verify_result=?,
               verify_note=?,verified_at=? WHERE id=? AND is_do_not_send=0""",
            (changes['email_status'],changes['verify_result'],new_note,when,contact['id']))
        for field,value in changes.items():
            if contact.get(field)!=value:
                SV.log_change(conn,'contacts',contact['id'],field,contact.get(field),value,
                    reason='退信仅证实投递异常；需独立复核邮箱，不设永久禁联',actor='system')
    return rows[0]['id'] if rows else None


def select_accepted_email_from_contacts(
    contacts: list[dict[str, Any]],
    *,
    bounced_email: str,
    preferred_contact_id: str | None = None,
    historical_bounced_emails: set[str] | list[str] | tuple[str, ...] = (),
) -> dict[str, Any]:
    """Select another already accepted email for bounce recovery step 1."""
    bounced = _email(bounced_email)
    blocked = {_email(x) for x in historical_bounced_emails if _email(x)}
    if bounced:
        blocked.add(bounced)

    role_rank = {"采购": 0, "R&D": 1, "老板": 2}
    ordered = sorted(
        (dict(x) for x in contacts),
        key=lambda x: (
            0 if str(x.get("id") or "") == str(preferred_contact_id or "") else 1,
            -int(bool(x.get("is_fallback"))),
            -int(bool(x.get("is_primary"))),
            role_rank.get(str(x.get("role_class") or ""), 3),
            str(x.get("id") or ""),
        ),
    )
    candidates: list[dict[str, Any]] = []
    seen_email: set[str] = set()
    for contact in ordered:
        email = _email(contact.get("email"))
        if not email or email in seen_email or email in blocked:
            continue
        if bool(contact.get("is_do_not_send")):
            continue
        if str(contact.get("verify_result") or "").strip() != "通过":
            continue
        if str(contact.get("email_status") or "").strip().lower() in {"bounce", "delivery_issue"}:
            continue
        seen_email.add(email)
        candidates.append(contact)

    return {
        "status": "accepted_email_found" if candidates else "no_accepted_email",
        "contact": candidates[0] if candidates else None,
        "candidate_count": len(candidates),
        "candidate_ids": [str(x.get("id") or "") for x in candidates],
        "rule": "same_customer_accepted_email_v1",
    }


def select_accepted_fallback_email(
    conn,
    customer_id: str,
    bounced_email: str,
    *,
    preferred_contact_id: str | None = None,
) -> dict[str, Any]:
    contacts = [
        dict(r) for r in conn.execute(
            "SELECT * FROM contacts WHERE customer_id=?",
            (customer_id,),
        ).fetchall()
    ]
    historical = {
        _email(r["bounce_addr"])
        for r in conn.execute(
            """SELECT DISTINCT bounce_addr FROM events
               WHERE customer_id=? AND TRIM(COALESCE(bounce_addr,''))<>''""",
            (customer_id,),
        ).fetchall()
        if _email(r["bounce_addr"])
    }
    return select_accepted_email_from_contacts(
        contacts,
        bounced_email=bounced_email,
        preferred_contact_id=preferred_contact_id,
        historical_bounced_emails=historical,
    )


def _create_event(conn, *, customer_id: str, contact_id: str | None,
                  item: dict[str, Any], subject: str, reason: str, when: str) -> str | None:
    folder = str(item.get("folder") or "INBOX")
    uid = str(item.get("uid") or "")
    recipient = _email(item.get("recipient"))
    original_mid = str(item.get("original_message_id") or "").strip() or None
    if original_mid:
        previous = [
            dict(r) for r in conn.execute(
                """SELECT id,message_id FROM events
                   WHERE customer_id=? AND event_type='退信' AND lower(COALESCE(bounce_addr,''))=?""",
                (customer_id, recipient),
            )
            if _mid(r["message_id"]) == _mid(original_mid)
        ]
        if previous:
            return previous[0]["id"]
    else:
        previous = conn.execute(
            """SELECT id FROM events
               WHERE customer_id=? AND event_type='退信'
                 AND lower(COALESCE(bounce_addr,''))=? AND occurred_at_bj=?
               ORDER BY id LIMIT 1""",
            (customer_id, recipient, when),
        ).fetchone()
        if previous:
            return previous["id"]
    body = (
        f"自动检测到永久退信：{recipient}\n"
        f"退信时间：{when} 北京时间\n"
        f"原邮件主题：{subject or '未记录'}\n"
        f"原因：{reason}\n"
        f"IMAP证据：{folder} UID {uid}\n"
        "CRM处理：仅该失败地址标记为退信/禁发；同封邮件其他收件人不自动视为失败。"
    )
    eid = C.add_event(
        conn, IdGen(conn, "events", "EVT"), customer_id,
        contact_id=contact_id, channel="email", direction="in", event_type="退信",
        occurred_at_bj=when,
        subject=f"系统退信/The email is returned: {subject or recipient}",
        body=body, summary=f"{recipient} 永久退信",
        outcome=f"{recipient} 已标记禁发；需改用备用联系人/渠道",
        source=_SOURCE, message_id=original_mid,
    )
    if eid:
        conn.execute(
            "UPDATE events SET bounce_addr=?, bounce_reason=? WHERE id=?",
            (recipient, reason, eid),
        )
        S.index_events(conn, [eid])
    return eid


def _update_outbox(conn, row: dict[str, Any], recipient: str, *, reason: str, when: str) -> str:
    try:
        bounced = {
            _email(x) for x in json.loads(row.get("bounced_recipients_json") or "[]") if _email(x)
        }
    except (TypeError, json.JSONDecodeError):
        bounced = set()
    bounced.add(recipient)
    envelope = _recipients(row)
    status = "bounced" if envelope and envelope.issubset(bounced) else "partial_bounce"
    bounced_json = json.dumps(sorted(bounced), ensure_ascii=False)
    conn.execute(
        """UPDATE email_outbox SET
               delivery_status=?, bounced_recipients_json=?,
               last_bounce_at=?, last_bounce_reason=?,
               needs_attention=1, imap_folder=?, imap_uid=?, updated_at=?
           WHERE id=?""",
        (
            status, bounced_json, when, reason,
            row.get("_imap_folder"), row.get("_imap_uid"), now_str(), row["id"],
        ),
    )
    for field, old, new in (
        ("delivery_status", row.get("delivery_status"), status),
        ("bounced_recipients_json", row.get("bounced_recipients_json"), bounced_json),
        ("last_bounce_at", row.get("last_bounce_at"), when),
        ("last_bounce_reason", row.get("last_bounce_reason"), reason),
        ("needs_attention", row.get("needs_attention"), 1),
    ):
        SV.log_change(
            conn, "email_outbox", row["id"], field, old, new,
            reason=f"自动退信同步：{recipient}", actor="system",
        )
    return status



UNPARSED_RETRY_RULE_VERSION = "unparsed-bounce-retry-v1"
UNPARSED_RETRY_DELAYS_SECONDS = (10 * 60, 60 * 60, 6 * 60 * 60)


def _unparsed_retry_id(folder: str, uidvalidity: str, uid: str) -> str:
    raw = f"{folder}\0{uidvalidity}\0{uid}".encode("utf-8")
    return "UBR-" + hashlib.sha256(raw).hexdigest()[:20]


def _retry_time(base: str, seconds: int) -> str:
    dt = datetime.datetime.fromisoformat(str(base)[:19])
    return (dt + datetime.timedelta(seconds=int(seconds))).strftime("%Y-%m-%d %H:%M:%S")


def _ensure_unparsed_retry_state(
    conn, item: dict[str, Any], *,
    outbox_id: str | None, customer_id: str | None,
    contact_id: str | None, event_id: str | None,
) -> tuple[dict[str, Any], bool]:
    folder = str(item.get("folder") or "INBOX").strip() or "INBOX"
    uidvalidity = str(item.get("imap_uidvalidity") or "").strip()
    uid = str(item.get("uid") or "").strip()
    existing = conn.execute(
        """SELECT * FROM email_bounce_unparsed
           WHERE imap_folder=? AND imap_uidvalidity=? AND imap_uid=?""",
        (folder, uidvalidity, uid),
    ).fetchone()
    if existing:
        return dict(existing), False

    now = now_str()
    rid = _unparsed_retry_id(folder, uidvalidity, uid)
    next_retry = _retry_time(now, UNPARSED_RETRY_DELAYS_SECONDS[0])
    conn.execute(
        """INSERT INTO email_bounce_unparsed(
             id,imap_folder,imap_uidvalidity,imap_uid,dsn_message_id,
             original_message_id,outbox_id,customer_id,contact_id,event_id,
             state,retry_count,max_retries,next_retry_at,last_retry_at,
             last_retry_error,evidence_json,resolved_kind,resolved_payload_json,
             final_reason,created_at,updated_at
           ) VALUES(
             ?,?,?,?,?,?,?,?,?,?,
             'retry_scheduled',0,3,?,NULL,NULL,?,NULL,NULL,NULL,?,?
           )""",
        (
            rid, folder, uidvalidity, uid,
            item.get("dsn_message_id"), item.get("original_message_id"),
            outbox_id, customer_id, contact_id, event_id,
            next_retry,
            json.dumps(item, ensure_ascii=False, sort_keys=True),
            now, now,
        ),
    )
    row = conn.execute(
        "SELECT * FROM email_bounce_unparsed WHERE id=?", (rid,)
    ).fetchone()
    return dict(row), True



def backfill_legacy_unparsed_retries(
    conn, *, dry_run: bool = False, limit: int = 500,
) -> dict[str, Any]:
    """Plan/backfill pre-P3.2 active unparsed-bounce notifications.

    The function never reads IMAP. dry_run=True is strictly read-only.
    """
    prefix = "email-bounce-unparsed:"
    rows = conn.execute(
        """SELECT * FROM crm_notifications
           WHERE kind='email_bounce_unparsed' AND is_resolved=0
           ORDER BY created_at,id
           LIMIT ?""",
        (max(1, min(int(limit or 500), 5000)),),
    ).fetchall()
    planned = []
    created = []
    existing_ids = []
    skipped = []
    for raw in rows:
        notice = dict(raw)
        key = str(notice.get("dedupe_key") or "")
        if not key.startswith(prefix):
            skipped.append({
                "notification_id": notice.get("id"),
                "reason": "invalid_dedupe_key",
            })
            continue
        try:
            folder, uidvalidity, uid = key[len(prefix):].rsplit(":", 2)
        except ValueError:
            skipped.append({
                "notification_id": notice.get("id"),
                "reason": "invalid_dedupe_key",
            })
            continue
        if not uid.isdigit():
            skipped.append({
                "notification_id": notice.get("id"),
                "reason": "invalid_imap_uid",
            })
            continue

        existing = conn.execute(
            """SELECT * FROM email_bounce_unparsed
               WHERE imap_folder=? AND imap_uidvalidity=? AND imap_uid=?""",
            (folder, uidvalidity, uid),
        ).fetchone()
        if existing:
            existing_ids.append(existing["id"])
            continue

        outbox = None
        if notice.get("outbox_id"):
            row = conn.execute(
                "SELECT * FROM email_outbox WHERE id=?",
                (notice["outbox_id"],),
            ).fetchone()
            outbox = dict(row) if row else None
        customer_id = (
            notice.get("customer_id")
            or (outbox or {}).get("customer_id")
        )
        contact_id = (outbox or {}).get("contact_id")
        original_mid = (outbox or {}).get("smtp_message_id")
        event_id = None
        if customer_id:
            for event in conn.execute(
                """SELECT id,message_id FROM events
                   WHERE customer_id=? AND event_type='退信待核实'
                   ORDER BY occurred_at_bj DESC,id DESC""",
                (customer_id,),
            ).fetchall():
                if original_mid and _mid(event["message_id"]) == _mid(original_mid):
                    event_id = event["id"]
                    break

        item = {
            "folder": folder,
            "imap_uidvalidity": uidvalidity,
            "uid": uid,
            "original_message_id": original_mid,
            "transport_error": "legacy_unparsed_bounce_backfill",
            "backfilled_from_notification_id": notice.get("id"),
        }
        plan = {
            "notification_id": notice.get("id"),
            "folder": folder,
            "uidvalidity": uidvalidity,
            "uid": uid,
            "outbox_id": (outbox or {}).get("id"),
            "customer_id": customer_id,
            "contact_id": contact_id,
            "event_id": event_id,
        }
        planned.append(plan)
        if dry_run:
            continue
        retry, was_created = _ensure_unparsed_retry_state(
            conn,
            item,
            outbox_id=(outbox or {}).get("id"),
            customer_id=customer_id,
            contact_id=contact_id,
            event_id=event_id,
        )
        if was_created:
            created.append(retry["id"])
        else:
            existing_ids.append(retry["id"])

    return {
        "dry_run": bool(dry_run),
        "active_notifications": len(rows),
        "planned_count": len(planned),
        "created_count": len(created),
        "existing_count": len(existing_ids),
        "skipped_count": len(skipped),
        "planned": planned,
        "created_ids": created,
        "existing_ids": existing_ids,
        "skipped": skipped,
        "rule_version": UNPARSED_RETRY_RULE_VERSION,
    }


def due_unparsed_retries(
    conn, *, now: str | None = None, limit: int = 20,
) -> list[dict[str, Any]]:
    current = str(now or now_str())[:19]
    return [
        dict(r) for r in conn.execute(
            """SELECT * FROM email_bounce_unparsed
               WHERE state='retry_scheduled'
                 AND next_retry_at IS NOT NULL
                 AND next_retry_at<=?
               ORDER BY next_retry_at,id
               LIMIT ?""",
            (current, max(1, min(int(limit or 20), 100))),
        ).fetchall()
    ]


def record_unparsed_retry_failure(
    conn, retry_id: str, error: str, *,
    now: str | None = None, terminal: bool = False,
) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM email_bounce_unparsed WHERE id=?", (retry_id,)
    ).fetchone()
    if not row:
        raise ValueError(f"unparsed bounce retry not found: {retry_id}")
    current = dict(row)
    if current.get("state") != "retry_scheduled":
        return current

    when = str(now or now_str())[:19]
    count = int(current.get("retry_count") or 0) + 1
    max_retries = int(current.get("max_retries") or 3)
    exhausted = bool(terminal or count >= max_retries)
    next_retry = None
    if not exhausted:
        delay_index = min(count, len(UNPARSED_RETRY_DELAYS_SECONDS) - 1)
        next_retry = _retry_time(when, UNPARSED_RETRY_DELAYS_SECONDS[delay_index])
    state = "exhausted" if exhausted else "retry_scheduled"
    final_reason = str(error or "retry_failed") if exhausted else None
    conn.execute(
        """UPDATE email_bounce_unparsed
           SET state=?,retry_count=?,next_retry_at=?,last_retry_at=?,
               last_retry_error=?,final_reason=?,updated_at=?
           WHERE id=?""",
        (
            state, count, next_retry, when, str(error or "retry_failed"),
            final_reason, when, retry_id,
        ),
    )
    refreshed = conn.execute(
        "SELECT * FROM email_bounce_unparsed WHERE id=?", (retry_id,)
    ).fetchone()
    return dict(refreshed)


def record_unparsed_retry_parsed(
    conn, retry_id: str, record: dict[str, Any], *,
    now: str | None = None,
) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM email_bounce_unparsed WHERE id=?", (retry_id,)
    ).fetchone()
    if not row:
        raise ValueError(f"unparsed bounce retry not found: {retry_id}")
    current = dict(row)
    if current.get("state") != "retry_scheduled":
        return current

    when = str(now or now_str())[:19]
    count = int(current.get("retry_count") or 0) + 1
    conn.execute(
        """UPDATE email_bounce_unparsed
           SET state='resolved_parsed',retry_count=?,next_retry_at=NULL,
               last_retry_at=?,last_retry_error=NULL,resolved_kind=?,
               resolved_payload_json=?,final_reason=NULL,updated_at=?
           WHERE id=?""",
        (
            count, when, str(record.get("kind") or "bounce"),
            json.dumps(record, ensure_ascii=False, sort_keys=True),
            when, retry_id,
        ),
    )
    refreshed = conn.execute(
        "SELECT * FROM email_bounce_unparsed WHERE id=?", (retry_id,)
    ).fetchone()
    return dict(refreshed)



UNPARSED_FINAL_RULE_VERSION = "unparsed-bounce-final-v1"
UNPARSED_FINAL_CLASSES = frozenset({
    "permanent", "temporary", "unrelated", "unknown",
})


def unparsed_finalization_schema_ready(conn) -> bool:
    from database_access import table_columns
    cols = table_columns(conn, "email_bounce_unparsed")
    return {
        "final_classification",
        "final_rule_version",
        "classified_at",
        "applied_bounce_ids_json",
    }.issubset(cols)


def _unparsed_notice_key(row: dict[str, Any]) -> str:
    return (
        f"email-bounce-unparsed:{row.get('imap_folder') or 'INBOX'}:"
        f"{row.get('imap_uidvalidity') or ''}:{row.get('imap_uid') or ''}"
    )


def _load_json_object(value: Any) -> dict[str, Any]:
    try:
        parsed = json.loads(str(value or "{}"))
    except (TypeError, json.JSONDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _final_bounce_items(
    row: dict[str, Any], payload: dict[str, Any],
) -> list[dict[str, Any]]:
    raw_items = payload.get("bounces") or []
    if not isinstance(raw_items, list):
        return []
    out = []
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        item = dict(raw)
        item.setdefault("folder", row.get("imap_folder") or "INBOX")
        item.setdefault("imap_uidvalidity", row.get("imap_uidvalidity") or "")
        item.setdefault("uid", row.get("imap_uid") or "")
        item.setdefault(
            "original_message_id",
            payload.get("original_message_id")
            or row.get("original_message_id"),
        )
        out.append(item)
    return out


def classify_unparsed_final(conn, row_or_id: dict[str, Any] | str) -> dict[str, Any]:
    row = row_or_id
    if isinstance(row_or_id, str):
        fetched = conn.execute(
            "SELECT * FROM email_bounce_unparsed WHERE id=?", (row_or_id,)
        ).fetchone()
        if not fetched:
            raise ValueError(f"unparsed bounce retry not found: {row_or_id}")
        row = dict(fetched)
    else:
        row = dict(row_or_id)

    existing = str(row.get("final_classification") or "").strip()
    if existing in UNPARSED_FINAL_CLASSES:
        return {
            "classification": existing,
            "reason": row.get("final_reason"),
            "rule_version": row.get("final_rule_version")
            or UNPARSED_FINAL_RULE_VERSION,
            "items": [],
            "idempotent": True,
        }

    state = str(row.get("state") or "")
    if state not in {"resolved_parsed", "exhausted"}:
        return {
            "classification": "pending",
            "reason": f"state_not_finalizable:{state or 'missing'}",
            "rule_version": UNPARSED_FINAL_RULE_VERSION,
            "items": [],
        }

    payload = _load_json_object(
        row.get("resolved_payload_json")
        if state == "resolved_parsed"
        else row.get("evidence_json")
    )
    kind = str(
        payload.get("kind")
        or row.get("resolved_kind")
        or ""
    ).strip().lower()

    if kind and kind != "bounce":
        return {
            "classification": "unrelated",
            "reason": f"parsed_non_bounce_kind:{kind}",
            "rule_version": UNPARSED_FINAL_RULE_VERSION,
            "items": [],
        }

    if state == "resolved_parsed":
        items = _final_bounce_items(row, payload)
        if not items:
            return {
                "classification": "unknown",
                "reason": "parsed_bounce_without_recipient_evidence",
                "rule_version": UNPARSED_FINAL_RULE_VERSION,
                "items": [],
            }

        classes: list[str] = []
        matches: list[str] = []
        for item in items:
            if not _email(item.get("recipient")):
                return {
                    "classification": "unknown",
                    "reason": "missing_final_recipient",
                    "rule_version": UNPARSED_FINAL_RULE_VERSION,
                    "items": items,
                }
            match = _find_outbound(conn, item)
            match_status = str(match.get("status") or "unmatched")
            matches.append(match_status)
            if match_status == "unmatched":
                return {
                    "classification": "unrelated",
                    "reason": str(match.get("reason") or "no_unique_outbound_evidence"),
                    "rule_version": UNPARSED_FINAL_RULE_VERSION,
                    "items": items,
                    "match_statuses": matches,
                }
            if match_status == "ambiguous":
                return {
                    "classification": "unknown",
                    "reason": str(match.get("reason") or "ambiguous_outbound_identity"),
                    "rule_version": UNPARSED_FINAL_RULE_VERSION,
                    "items": items,
                    "match_statuses": matches,
                }
            permanence = classify_permanent_bounce(item)
            classes.append(str(permanence.get("classification") or "unconfirmed"))

        unique = set(classes)
        if unique == {"permanent"}:
            classification = "permanent"
            reason = "all_parsed_recipients_confirmed_permanent"
        elif unique == {"temporary"}:
            classification = "temporary"
            reason = "all_parsed_recipients_confirmed_temporary"
        else:
            classification = "unknown"
            reason = "mixed_or_unconfirmed_delivery_classification"
        return {
            "classification": classification,
            "reason": reason,
            "rule_version": UNPARSED_FINAL_RULE_VERSION,
            "items": items,
            "match_statuses": matches,
            "per_recipient_classifications": classes,
        }

    # Exhausted retries have no newly parsed DSN body. Use only persisted
    # original evidence and never upgrade transport/read errors to permanent.
    original_mid = _mid(
        row.get("original_message_id")
        or payload.get("original_message_id")
    )
    if not (row.get("outbox_id") or row.get("customer_id") or original_mid):
        return {
            "classification": "unrelated",
            "reason": "no_outbound_identity_after_retry_exhaustion",
            "rule_version": UNPARSED_FINAL_RULE_VERSION,
            "items": [],
        }

    permanence = classify_permanent_bounce(payload)
    if permanence.get("classification") == "temporary":
        return {
            "classification": "temporary",
            "reason": permanence.get("reason"),
            "rule_version": UNPARSED_FINAL_RULE_VERSION,
            "items": [],
        }
    # Exhausted evidence is never promoted to permanent without a re-parsed
    # Final-Recipient/DSN item that can be re-bound to the CRM envelope.
    return {
        "classification": "unknown",
        "reason": str(
            row.get("final_reason")
            or row.get("last_retry_error")
            or permanence.get("reason")
            or "retry_exhausted_without_safe_final_dsn"
        ),
        "rule_version": UNPARSED_FINAL_RULE_VERSION,
        "items": [],
    }


def _clear_unparsed_attention(conn, row: dict[str, Any], classification: str) -> None:
    outbox_id = str(row.get("outbox_id") or "")
    if not outbox_id or classification not in {"temporary", "unrelated"}:
        return
    outbox = conn.execute(
        """SELECT id,needs_attention,delivery_status,last_bounce_reason
           FROM email_outbox WHERE id=?""",
        (outbox_id,),
    ).fetchone()
    if not outbox:
        return
    reason = str(outbox["last_bounce_reason"] or "")
    if (
        int(outbox["needs_attention"] or 0) == 1
        and not str(outbox["delivery_status"] or "").strip()
        and "系统退信待核实" in reason
    ):
        conn.execute(
            """UPDATE email_outbox SET needs_attention=0,updated_at=?
               WHERE id=?""",
            (now_str(), outbox_id),
        )
        SV.log_change(
            conn, "email_outbox", outbox_id, "needs_attention", 1, 0,
            reason=f"Unparsed Bounce 最终分类={classification}，关闭待核实注意标记",
            actor="system",
        )


def finalize_unparsed_retry(
    conn, retry_id: str, *, dry_run: bool = False,
) -> dict[str, Any]:
    row_raw = conn.execute(
        "SELECT * FROM email_bounce_unparsed WHERE id=?", (retry_id,)
    ).fetchone()
    if not row_raw:
        raise ValueError(f"unparsed bounce retry not found: {retry_id}")
    row = dict(row_raw)

    result = classify_unparsed_final(conn, row)
    classification = str(result.get("classification") or "")
    if classification == "pending":
        return {
            **result,
            "retry_id": retry_id,
            "applied": False,
            "dry_run": bool(dry_run),
        }
    if result.get("idempotent"):
        return {
            **result,
            "retry_id": retry_id,
            "applied": False,
            "dry_run": bool(dry_run),
        }
    if dry_run:
        return {
            **result,
            "retry_id": retry_id,
            "applied": False,
            "dry_run": True,
        }

    applied_ids: list[str] = []
    if classification == "permanent":
        # classify_unparsed_final already proved every item maps uniquely to the
        # CRM outbound envelope and passes the existing permanent-bounce rule.
        for item in result.get("items") or []:
            applied = ingest_bounce(conn, dict(item))
            if not applied.get("permanent"):
                raise RuntimeError("permanent finalization lost permanent evidence")
            bid = str(applied.get("id") or "")
            if bid and bid not in applied_ids:
                applied_ids.append(bid)

    when = now_str()
    conn.execute(
        """UPDATE email_bounce_unparsed
           SET state=?,final_classification=?,final_rule_version=?,
               classified_at=?,final_reason=?,applied_bounce_ids_json=?,
               next_retry_at=NULL,updated_at=?
           WHERE id=?""",
        (
            f"classified_{classification}",
            classification,
            UNPARSED_FINAL_RULE_VERSION,
            when,
            str(result.get("reason") or ""),
            json.dumps(applied_ids, ensure_ascii=False),
            when,
            retry_id,
        ),
    )

    notice_key = _unparsed_notice_key(row)
    if classification == "unknown":
        NS.upsert_notification(
            conn,
            dedupe_key=notice_key,
            kind="email_bounce_unparsed",
            severity="warning",
            title="系统退信最终分类仍未知",
            body=(
                f"IMAP {row.get('imap_folder')} UID {row.get('imap_uid')} "
                "已完成有限重试和确定性分类，但证据仍不足以安全判为 "
                "permanent / temporary / unrelated。"
                f"原因：{result.get('reason') or 'unknown'}。"
                "仅此 unknown 状态保留给人工处理；系统未据此修改联系人禁发状态。"
            ),
            customer_id=row.get("customer_id"),
            outbox_id=row.get("outbox_id"),
        )
    else:
        NS.resolve_notification(conn, notice_key)
        _clear_unparsed_attention(conn, row, classification)

    refreshed = dict(conn.execute(
        "SELECT * FROM email_bounce_unparsed WHERE id=?", (retry_id,)
    ).fetchone())
    return {
        **result,
        "retry_id": retry_id,
        "applied": True,
        "dry_run": False,
        "applied_bounce_ids": applied_ids,
        "state": refreshed.get("state"),
    }


def finalizable_unparsed_retries(conn, *, limit: int = 20) -> list[dict[str, Any]]:
    if not unparsed_finalization_schema_ready(conn):
        return []
    return [
        dict(r) for r in conn.execute(
            """SELECT * FROM email_bounce_unparsed
               WHERE state IN ('resolved_parsed','exhausted')
                 AND (final_classification IS NULL OR trim(final_classification)='')
               ORDER BY updated_at,id
               LIMIT ?""",
            (max(1, min(int(limit or 20), 100)),),
        ).fetchall()
    ]


def finalize_ready_unparsed(
    conn, *, dry_run: bool = False, limit: int = 20,
) -> dict[str, Any]:
    if not unparsed_finalization_schema_ready(conn):
        return {
            "schema_ready": False,
            "status": "schema_pending",
            "processed": 0,
            "counts": {},
            "items": [],
        }
    rows = finalizable_unparsed_retries(conn, limit=limit)
    items = []
    counts: dict[str, int] = {}
    for row in rows:
        result = finalize_unparsed_retry(
            conn, row["id"], dry_run=dry_run
        )
        items.append(result)
        key = str(result.get("classification") or "unknown")
        counts[key] = counts.get(key, 0) + 1
    return {
        "schema_ready": True,
        "status": "planned" if dry_run else "classified",
        "processed": len(items),
        "counts": counts,
        "items": items,
    }


def ingest_unparsed_bounce(conn, item: dict[str, Any]) -> dict[str, Any]:
    """Persist a header-confirmed system bounce without claiming permanent failure.

    The exact original Message-ID may identify one sent outbox row, but missing DSN
    recipient/status evidence means contacts and delivery_status must remain unchanged.
    """
    folder = str(item.get("folder") or "INBOX").strip() or "INBOX"
    uidvalidity = str(item.get("imap_uidvalidity") or "").strip()
    uid = str(item.get("uid") or "").strip()
    original_mid = _mid(item.get("original_message_id"))
    if not uid:
        raise ValueError("unparsed bounce evidence requires uid")

    rows = []
    if original_mid:
        rows = [
            dict(r) for r in conn.execute(
                """SELECT * FROM email_outbox
                   WHERE COALESCE(smtp_message_id,'')<>''
                     AND status IN ('sent','sent_archive_failed')
                   ORDER BY sent_at DESC,id DESC"""
            )
            if _mid(r["smtp_message_id"]) == original_mid
        ]
    outbox = rows[0] if len(rows) == 1 else None
    customer_id = outbox.get("customer_id") if outbox else None
    contact_id = outbox.get("contact_id") if outbox else None
    when = str(item.get("bounced_at") or now_str())
    transport_error = str(item.get("transport_error") or item.get("error") or "").strip()
    reason = "系统退信待核实：正文/DSN不可读取，未确认永久失败"
    if transport_error:
        reason += f"；读取错误：{transport_error}"

    event_id = None
    if outbox and customer_id:
        previous = [
            dict(r) for r in conn.execute(
                """SELECT id,message_id FROM events
                   WHERE customer_id=? AND event_type='退信待核实'""",
                (customer_id,),
            )
            if _mid(r["message_id"]) == original_mid
        ]
        if previous:
            event_id = previous[0]["id"]
        else:
            body = (
                f"检测到系统退信，但未取得可验证的永久DSN正文。\n"
                f"退信时间：{when} 北京时间\n"
                f"原邮件：{outbox.get('id')} / {outbox.get('subject') or '未记录'}\n"
                f"原Message-ID：{outbox.get('smtp_message_id') or item.get('original_message_id') or '未记录'}\n"
                f"IMAP证据：{folder} UID {uid}\n"
                f"{reason}\n"
                "CRM处理：进入10分钟→1小时→6小时的有限自动重试；重试阶段不修改delivery_status，也不自动把联系人设为永久退信/禁发。"
            )
            event_id = C.add_event(
                conn, IdGen(conn, "events", "EVT"), customer_id,
                contact_id=contact_id, channel="email", direction="in",
                event_type="退信待核实", occurred_at_bj=when,
                subject=f"系统退信待核实: {outbox.get('subject') or outbox.get('to_addr') or outbox['id']}",
                body=body, summary="系统退信待核实（未确认永久失败）",
                outcome="暂停外发并自动有限重试解析；3次仍无法归类后再进入最终人工分类",
                source=_SOURCE, message_id=outbox.get("smtp_message_id") or item.get("original_message_id"),
            )
            if event_id:
                S.index_events(conn, [event_id])

        before_attention = outbox.get("needs_attention")
        conn.execute(
            """UPDATE email_outbox SET needs_attention=1,last_bounce_at=?,last_bounce_reason=?,
                      imap_folder=?,imap_uid=?,updated_at=? WHERE id=?""",
            (when, reason, folder, uid, now_str(), outbox["id"]),
        )
        if before_attention != 1:
            SV.log_change(
                conn, "email_outbox", outbox["id"], "needs_attention",
                before_attention, 1, reason="系统退信Header证据待人工核实", actor="system",
            )

    retry, retry_created = _ensure_unparsed_retry_state(
        conn,
        item,
        outbox_id=outbox.get("id") if outbox else None,
        customer_id=customer_id,
        contact_id=contact_id,
        event_id=event_id,
    )
    dedupe_key = f"email-bounce-unparsed:{folder}:{uidvalidity}:{uid}"
    existing_notice = conn.execute(
        "SELECT * FROM crm_notifications WHERE dedupe_key=?",
        (dedupe_key,),
    ).fetchone()
    if existing_notice and not retry_created:
        notice = dict(existing_notice)
    else:
        notice = NS.upsert_notification(
            conn,
            dedupe_key=dedupe_key,
            kind="email_bounce_unparsed",
            severity="warning",
            title="系统退信待核实（自动有限重试）",
            body=(
                f"IMAP {folder} UID {uid} 的Header确认这是系统退信，但正文/DSN无法安全读取。"
                f"{' 已按Message-ID关联到 '+outbox['id']+'。' if outbox else ' 未能唯一关联原邮件。'}"
                f"系统将按 10分钟 → 1小时 → 6小时 最多重试3次；"
                f"首次重试时间：{retry.get('next_retry_at') or '待计算'}。"
                "重试阶段不会把它判定为永久退信，也不会自动禁发联系人。"
            ),
            customer_id=customer_id,
            outbox_id=outbox.get("id") if outbox else None,
        )
    return {
        "match_status": "needs_review" if outbox else ("ambiguous" if len(rows) > 1 else "unmatched"),
        "outbox_id": outbox.get("id") if outbox else None,
        "customer_id": customer_id,
        "contact_id": contact_id,
        "event_id": event_id,
        "notification_id": notice.get("id"),
        "permanent": False,
        "unparsed_retry_id": retry.get("id"),
        "retry_state": retry.get("state"),
        "retry_count": int(retry.get("retry_count") or 0),
        "next_retry_at": retry.get("next_retry_at"),
        "retry_rule_version": UNPARSED_RETRY_RULE_VERSION,
        "duplicate_retry_state": not retry_created,
    }


def ingest_bounce(conn, item: dict[str, Any]) -> dict[str, Any]:
    permanence = classify_permanent_bounce(item)
    if not permanence["permanent"]:
        if permanence["classification"] == "temporary":
            recipient = _email(item.get("recipient"))
            # Store only a successfully associated original sent email and
            # matching recipient. Never use a DSN-only address to poison the
            # company-shared risk report.
            match = (_find_outbound(conn,item) if recipient and
                     item.get("original_message_id") and
                     item.get("original_recipient_confirmed",True) is True
                     else {"status":"unmatched"})
            stored = False
            if match.get("status")=="applied" and match.get("outbox"):
                folder=str(item.get("folder") or "INBOX")
                validity=str(item.get("imap_uidvalidity") or "")
                uid=str(item.get("uid") or "")
                if uid:
                    outbox=match["outbox"]
                    m=re.search(r"\b4[0-9]{2}\b",str(item.get("diagnostic") or ""))
                    from database_access import sql_for
                    stored_row=conn.execute(
                        sql_for(
                            conn,
                            sqlite="""INSERT OR IGNORE INTO email_temporary_delivery_failures
                               (id,recipient,status_code,smtp_reply_code,occurred_at,
                                outbox_id,mailbox_account_id,imap_folder,
                                imap_uidvalidity,imap_uid,created_at)
                               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                            pg="""INSERT INTO email_temporary_delivery_failures
                               (id,recipient,status_code,smtp_reply_code,occurred_at,
                                outbox_id,mailbox_account_id,imap_folder,
                                imap_uidvalidity,imap_uid,created_at)
                               VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                               ON CONFLICT DO NOTHING""",
                        ),
                        (_bounce_id(folder,validity,uid,recipient),recipient,
                         str(item.get("status_code") or (re.search(r"\b4\.\d+\.\d+\b",str(item.get("diagnostic") or ""))[0] if re.search(r"\b4\.\d+\.\d+\b",str(item.get("diagnostic") or "")) else ""))[:20],
                         m.group(0) if m else None,
                         str(item.get("bounced_at") or now_str())[:19],
                         outbox["id"],outbox.get("mailbox_account_id"),
                         folder,validity,uid,now_str()))
                    stored=True
                    duplicate=stored_row.rowcount==0
                    event_id=None
                    if not duplicate:
                        from temporary_delivery_policy import record_effects
                        event_id=record_effects(conn,outbox,item,recipient,str(item.get("bounced_at") or now_str())[:19],bid=_bounce_id(folder,validity,uid,recipient))
                    return {"duplicate":duplicate,"match_status":"temporary_applied",
                            "permanent":False,"permanence_classification":"temporary",
                            "permanence_reason":permanence["reason"],"recipient":recipient,
                            "temporary_observed":True,"event_id":event_id}
            return {
                "duplicate": False,
                "match_status": "temporary_ignored",
                "permanent": False,
                "permanence_classification": permanence["classification"],
                "permanence_reason": permanence["reason"],
                "permanence_rule_version": permanence["rule_version"],
                "recipient": recipient,
                "temporary_observed": stored,
            }

        evidence = dict(item)
        evidence["transport_error"] = (
            "CRM permanent-bounce guard rejected upstream bounce classification: "
            + permanence["reason"]
        )
        review = ingest_unparsed_bounce(conn, evidence)
        return {
            **review,
            "permanent": False,
            "permanence_classification": permanence["classification"],
            "permanence_reason": permanence["reason"],
            "permanence_rule_version": permanence["rule_version"],
        }

    folder = str(item.get("folder") or "INBOX").strip() or "INBOX"
    uidvalidity = str(item.get("imap_uidvalidity") or "").strip()
    uid = str(item.get("uid") or "").strip()
    recipient = _email(item.get("recipient"))
    if not uid or not recipient:
        raise ValueError("bounce evidence requires uid + recipient")

    existing = conn.execute(
        "SELECT * FROM email_bounces WHERE imap_folder=? AND imap_uidvalidity=? AND imap_uid=? AND recipient=?",
        (folder, uidvalidity, uid, recipient),
    ).fetchone()
    if existing:
        return {"duplicate": True, **dict(existing)}

    match = _find_outbound(conn, item)
    status = match["status"]
    outbox = match.get("outbox")
    customer_id = outbox.get("customer_id") if outbox else match.get("customer_id")
    preferred_contact = outbox.get("contact_id") if outbox else match.get("contact_id")
    when = str(item.get("bounced_at") or now_str())
    reason = _reason(item)
    subject = str(item.get("original_subject") or (outbox or {}).get("subject") or "").strip()

    contact_id = None
    event_id = None
    fallback_id = None
    delivery_status = None
    if status in {"applied", "contact_only"} and customer_id:
        sender_reputation = _sender_reputation_rejection(item)
        mailbox_invalid=bool(permanence['recipient_invalid'])
        if not sender_reputation and mailbox_invalid:
            contact_id = _mark_contacts(
                conn, customer_id, recipient, preferred_id=preferred_contact,
                reason=reason, when=when,
            )
        elif not sender_reputation:
            contact_id = _mark_delivery_review(
                conn,customer_id,recipient,preferred_id=preferred_contact,
                reason=reason,when=when)
        if not sender_reputation and mailbox_invalid:
            event_id = _create_event(
                conn, customer_id=customer_id, contact_id=contact_id,
                item=item, subject=subject, reason=reason, when=when,
            )
        if not sender_reputation and mailbox_invalid:
            fallback_selection = select_accepted_fallback_email(
                conn, customer_id, recipient,
            )
            fallback = fallback_selection.get("contact")
            fallback_id = fallback.get("id") if fallback else None
        if outbox:
            enriched = dict(outbox)
            enriched["_imap_folder"] = folder
            enriched["_imap_uid"] = uid
            if sender_reputation:
                delivery_status = 'sender_domain_blocklisted'
                conn.execute("""UPDATE email_outbox SET delivery_status=?,
                    last_bounce_at=?,last_bounce_reason=?,needs_attention=1,
                    updated_at=? WHERE id=?""",
                    (delivery_status,when,reason,now_str(),enriched['id']))
                SV.log_change(conn,'email_outbox',enriched['id'],'delivery_status',
                    enriched.get('delivery_status'),delivery_status,
                    reason='发件域名信誉拒收，不判定收件邮箱无效',actor='system')
            else:
                delivery_status = _update_outbox(
                    conn, enriched, recipient, reason=reason, when=when,
                )
                if delivery_status == "bounced":
                    try:
                        import email_engagement_service as _EES
                        _EES.revoke_for_bounce(conn, enriched["id"])
                    except Exception:
                        pass

    bid = _bounce_id(folder, uidvalidity, uid, recipient)
    conn.execute(
        """INSERT INTO email_bounces
           (id,imap_folder,imap_uidvalidity,imap_uid,recipient,dsn_message_id,original_message_id,
            original_subject,action,status_code,diagnostic,bounced_at,outbox_id,
            customer_id,contact_id,event_id,fallback_contact_id,match_status,
            created_at,updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            bid, folder, uidvalidity, uid, recipient,
            item.get("dsn_message_id"), item.get("original_message_id"), subject or None,
            item.get("action"), item.get("status_code"), item.get("diagnostic"), when,
            outbox.get("id") if outbox else None, customer_id, contact_id, event_id,
            fallback_id, status, now_str(), now_str(),
        ),
    )
    fallback_text = ""
    if fallback_id:
        fallback = conn.execute(
            "SELECT name,email FROM contacts WHERE id=?", (fallback_id,)
        ).fetchone()
        if fallback:
            fallback_text = "；可核验备用联系人：" + " / ".join(
                x for x in (fallback["name"], fallback["email"]) if x
            )

    if status in {"applied", "contact_only"}:
        sender_reputation=_sender_reputation_rejection(item)
        mailbox_invalid=bool(permanence['recipient_invalid'])
        notice_title=(f"发件域名信誉拒收：{recipient}" if sender_reputation else
                      f"邮件退信：{recipient}" if mailbox_invalid else
                      f"邮件投递异常待核查：{recipient}")
        notice_body=(
            "系统已记录发件域名信誉拒收；不将收件人判为无效，不自动切换联系人。"
            if sender_reputation else
            "收件邮箱空间已满（quota/mailbox full）；此地址已标记禁发，其他联系人不受影响。"
            if is_mailbox_full_bounce(item) else
            "收件域名 MX 不可达或永久路由/投递阻断；此地址已标记禁发，其他联系人不受影响。"
            if is_mx_or_routing_bounce(item) else
            "已证实该收件邮箱不存在或地址非法；此地址禁发，其他联系人不受影响。"
            if mailbox_invalid else
            "DSN 没有证实收件邮箱不存在；仅暂停该地址自动使用，保留历史记录，"
            "需核查服务器路由/策略与邮箱身份；不自动切换或发送。"
        )+f"原邮件主题：{subject or '未记录'}；原因：{reason}{fallback_text}"
        notice_kind=('sender_domain_blocklisted' if sender_reputation else
                     'email_bounce' if mailbox_invalid else 'email_delivery_issue')
        notice_severity = "error"
    else:
        notice_title = f"退信待人工处理：{recipient}"
        notice_body = (
            f"检测到永久退信，但未能安全关联唯一原邮件（{status}）。"
            f"退信证据已保存，不会静默丢弃。原因：{match.get('reason') or reason}"
        )
        notice_kind = "email_bounce_unmatched"
        notice_severity = "warning"

    NS.upsert_notification(
        conn,
        dedupe_key=f"email-bounce:{bid}",
        kind=notice_kind,
        severity=notice_severity,
        title=notice_title,
        body=notice_body,
        customer_id=customer_id,
        outbox_id=outbox.get("id") if outbox else None,
        bounce_id=bid,
    )
    return {
        "id": bid, "duplicate": False, "match_status": status,
        "outbox_id": outbox.get("id") if outbox else None,
        "customer_id": customer_id, "contact_id": contact_id,
        "event_id": event_id, "fallback_contact_id": fallback_id,
        "recipient": recipient, "delivery_status": delivery_status,
        "reason": match.get("reason"),
        "permanent": True,
        "recipient_invalid":bool(permanence['recipient_invalid']),
        "permanence_classification": permanence["classification"],
        "permanence_reason": permanence["reason"],
        "permanence_rule_version": permanence["rule_version"],
    }
