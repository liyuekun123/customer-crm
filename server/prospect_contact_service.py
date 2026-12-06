"""Prospect contact normalization, conservative deduplication and persistence."""
from __future__ import annotations

import re
import uuid
import json
from urllib.parse import urlparse, urlunparse

import db
import lanjing_contact_priority as PURPOSE

GENERAL_LOCAL_PARTS = {
    "info", "sales", "contact", "contacto", "contato", "office", "admin", "hello", "enquiry", "inquiry",
    "support", "marketing", "export", "service", "mail", "procurement", "purchasing",
}

ROLE_RULES = (
    ("procurement", ("procurement", "purchasing", "sourcing", "satınalma", "satın alma", "satinalma", "satın alım", "satinalim"), "P1"),
    ("supply_chain", ("supply chain",), "P1"),
    ("rd", ("r&d", "research and development", "research & development"), "P1"),
    ("technical", ("technical", "technology manager"), "P1"),
    ("product", ("product manager", "product director"), "P2"),
    ("commercial", ("commercial",), "P2"),
    ("sales_referral", ("sales", "export"), "P3"),
    ("management", ("managing director", "general manager", "gerente general", "gerente", "owner", "chief executive", "ceo", "director"), "P2"),
)
VERIFICATION_LOCKED = {"accepted", "rejected", "stale"}
GATEWAY_ROLES = {"general", "sales_referral", "management", "commercial"}


def normalize_email(value: str | None) -> str | None:
    raw = str(value or "").strip()
    raw = re.sub(r"^mailto:\s*", "", raw, flags=re.I).split("?", 1)[0].strip().lower()
    if not re.fullmatch(r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9.-]+\.[a-z]{2,}", raw):
        return None
    return raw


def is_general_email(value: str | None) -> bool:
    email = normalize_email(value)
    return bool(email and (email.split("@", 1)[0] in GENERAL_LOCAL_PARTS or PURPOSE.is_shared_mailbox(email)))


def normalize_phone(value: str | None) -> str | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    has_plus = raw.startswith("+")
    digits = re.sub(r"\D", "", raw)
    if len(digits) < 7:
        return None
    # Do not guess a country. International inputs stay E.164-like; local inputs stay digits-only.
    return ("+" if has_plus else "") + digits


def normalize_linkedin(value: str | None) -> str | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    if not raw.lower().startswith(("http://", "https://")):
        raw = "https://" + raw.lstrip("/")
    u = urlparse(raw)
    host = (u.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if host != "linkedin.com" and not host.endswith(".linkedin.com"):
        return None
    path = re.sub(r"/+", "/", u.path).rstrip("/") or "/"
    return urlunparse(("https", "www.linkedin.com", path, "", "", ""))


def normalized_contact(contact: dict) -> dict:
    out = dict(contact)
    out["email"] = normalize_email(out.get("email"))
    out["phone"] = normalize_phone(out.get("phone"))
    # WhatsApp is normalized only when the source explicitly supplied a WhatsApp value.
    out["whatsapp"] = normalize_phone(out.get("whatsapp")) if out.get("whatsapp") else None
    out["linkedin"] = normalize_linkedin(out.get("linkedin"))
    return out


def assess_gateway(contact: dict, company_domain: str | None = None) -> dict:
    """Identify a legitimate public company entry point for referral outreach.

    Gateway is intentionally separate from target-role classification. An
    official info mailbox, switchboard/mobile, sales contact or management
    contact may be useful to request a procurement/technical referral without
    being mislabeled as procurement itself.
    """
    c = normalized_contact(contact)
    if not PURPOSE.prospect_referral_eligible(c):
        return {"is_gateway":False,"gateway_reason":"sales_or_unrelated_channel_not_buyer_referral"}
    if bool(c.get("is_gateway")):
        return {
            "is_gateway": True,
            "gateway_reason": c.get("gateway_reason") or "explicit gateway evidence",
        }
    source = str(c.get("source_type") or "")
    official = source.startswith("company_")
    email = c.get("email")
    domain = str(company_domain or "").lower().removeprefix("www.")
    role = classify_role(c.get("job_title"), c.get("department"), email)["role_type"]
    company_email = bool(
        email and domain and (
            email.split("@", 1)[1] == domain
            or email.split("@", 1)[1].endswith("." + domain)
        )
    )
    published_on_official_source = bool(
        official and email and email.lower() in str(c.get("source_text") or "").lower()
    )
    if official and email and is_general_email(email) and (company_email or published_on_official_source):
        return {"is_gateway": True, "gateway_reason": "official company general mailbox"}
    # Unnamed official same-domain departmental mailboxes (procurement / technical / rd)
    # are distinct from general info@ and preserve their exact role_type (never flattened
    # into a single procurement bucket), while allowing bounded gateway verification.
    if (official and email and company_email and not str(c.get("name") or "").strip()
            and role in {"procurement", "supply_chain", "technical", "rd"}):
        return {"is_gateway": True, "gateway_reason": f"official {role} department mailbox"}
    if official and role in {"management", "commercial"} and any(
        c.get(k) for k in ("email", "phone", "linkedin")
    ):
        return {"is_gateway": True, "gateway_reason": f"official {role} referral contact"}
    return {"is_gateway": False, "gateway_reason": None}


def classify_role(job_title: str | None = None, department: str | None = None,
                  email: str | None = None) -> dict:
    """Deterministic role classification. Procurement wins explicit mixed-title conflicts."""
    email_n = normalize_email(email)
    local = email_n.split("@", 1)[0] if email_n else ""
    # A role-bearing mailbox is direct evidence about that specific contact and
    # therefore outranks nearby page text that may describe a different service.
    if local in {"procurement", "purchasing", "purchase", "sourcing", "buyer", "buying"}:
        return {"role_type": "procurement", "priority": "P1",
                "reason": f"explicit department mailbox: {local}", "signals": [local]}
    if PURPOSE.classification({"email":email_n})=="sales_department":
        return {"role_type": "sales_referral", "priority": "P3",
                "reason": f"explicit department mailbox: {local}", "signals": [local]}
    text = " ".join(str(x or "") for x in (job_title, department)).lower()
    if local in PURPOSE.GENERIC_INFO or local in PURPOSE.OTHER_GENERIC:
        return {"role_type":"general","priority":"P3","reason":"shared company mailbox; adjacent role not mailbox owner","signals":[local]}
    signals = []
    for role, terms, priority in ROLE_RULES:
        hits = [term for term in terms if term in text]
        if hits:
            signals.extend(hits)
            return {"role_type": role, "priority": priority,
                    "reason": f"explicit role keyword: {hits[0]}", "signals": signals}
    if email_n and is_general_email(email_n):
        return {"role_type": "general", "priority": "P3",
                "reason": "general company mailbox", "signals": [local]}
    return {"role_type": "unknown", "priority": None, "reason": "no explicit role evidence", "signals": []}


def evaluate_contact(contact: dict, company_domain: str | None = None,
                     current_status: str | None = None) -> dict:
    """Explainable, conservative confidence/verification evaluation; no SMTP or network probes."""
    c = normalized_contact(contact)
    source = str(c.get("source_type") or "")
    official = source.startswith("company_")
    signals = []
    score = 0.15
    if official:
        score += .30; signals.append("official_company_source")
    elif source in {"public_directory", "exhibition_directory", "association_directory", "trade_source"}:
        signals.append("third_party_public_source")
    email = c.get("email")
    if email:
        score += .10; signals.append("valid_email_format")
        email_domain = email.split("@", 1)[1]
        domain = str(company_domain or "").lower().removeprefix("www.")
        if domain and (email_domain == domain or email_domain.endswith("." + domain)):
            score += .15; signals.append("company_domain_email")
        if is_general_email(email):
            signals.append("general_mailbox")
    role = classify_role(c.get("job_title"), c.get("department"), email)
    purpose=PURPOSE.nonbuyer_purpose(c)
    if purpose:
        role={"role_type":"unknown","priority":None,"reason":"nonbuyer purpose: "+purpose,"signals":[purpose]}
    gateway = assess_gateway(c, company_domain)
    if role["role_type"] in {"procurement", "supply_chain", "rd", "technical"}:
        score += .15; signals.append("explicit_priority_role")
    elif role["role_type"] in {"product", "commercial", "management", "sales_referral"}:
        score += .08; signals.append("explicit_business_role")
    if c.get("name") and role["role_type"] not in {"general", "unknown"}:
        score += .10; signals.append("named_role_contact")
    if c.get("whatsapp"):
        score += .05; signals.append("explicit_whatsapp")
    if c.get("linkedin"):
        score += .03; signals.append("public_linkedin_url")
    score = round(min(score, 1.0), 2)
    locked = current_status in VERIFICATION_LOCKED
    if locked:
        status = current_status
        verification_reason = f"manual/terminal status preserved: {current_status}"
    elif official and role["role_type"] == "procurement" and (
        (c.get("name") and email) or (email and email.split("@", 1)[0] in {"procurement", "purchasing", "sourcing"})
    ) and score >= .8:
        status = "verified"
        verification_reason = "strong official procurement evidence"
    elif official and score >= .6:
        status = "likely"
        verification_reason = "official company evidence supports contact"
    else:
        status = "discovered"
        verification_reason = "insufficient evidence for automatic verification"
    return {
        "confidence": score,
        "confidence_reason": "; ".join(signals) or "minimal public evidence",
        "verification_status": status,
        "verification_reason": verification_reason,
        "verification_signals": signals,
        "role_type": role["role_type"], "role_reason": role["reason"], "role_signals": role["signals"],
        "is_gateway": gateway["is_gateway"], "gateway_reason": gateway["gateway_reason"],
    }


def _same_person(existing: dict, incoming: dict) -> bool:
    ename = str(existing.get("name") or "").strip().lower()
    iname = str(incoming.get("name") or "").strip().lower()
    if ename and iname and ename == iname:
        return True
    # Phone identity ignores only formatting / a leading explicit plus. This does
    # not infer a country code; it merely recognizes the same published digits.
    ep=re.sub(r"\D", "", str(existing.get("phone") or ""))
    ip=re.sub(r"\D", "", str(incoming.get("phone") or ""))
    if ep and ip and len(ep)>=8 and ep==ip:
        return True
    if existing.get("linkedin") and incoming.get("linkedin") and existing["linkedin"] == incoming["linkedin"]:
        return True
    ee, ie = existing.get("email"), incoming.get("email")
    if ee and ie and ee == ie:
        # A shared generic mailbox is a channel, not proof that two named people are the same person.
        if is_general_email(ee) and ename and iname and ename != iname:
            return False
        return True
    return False


def find_duplicate(conn, candidate_id: str, contact: dict):
    incoming = normalized_contact(contact)
    for row in conn.execute("SELECT * FROM prospect_contacts WHERE candidate_id=?", (candidate_id,)):
        existing = normalized_contact(dict(row))
        if _same_person(existing, incoming):
            return dict(row)
    return None


def _is_sales_override_blocked_for_shared_info(contact: dict) -> bool:
    """Shared info@/contact@ mailboxes must not be mislabeled as sales_referral
    solely from loose adjacent page text (job_title='sales'). Explicit
    product-sales-inquiry pages or sales@/export@ aliases still stay sales_referral.
    """
    email_n = normalize_email(contact.get("email"))
    if not email_n:
        return False
    local = email_n.split("@", 1)[0]
    if local not in PURPOSE.GENERIC_INFO:
        return False
    note = " ".join(str(contact.get(k) or "")[:2200] for k in ("notes", "source_text", "gateway_reason", "role_reason"))
    if PURPOSE.PRODUCT_SALES_PAGE.search(note):
        return False
    return str(contact.get("source_type") or "").startswith("company_")


def upsert_contact(conn, candidate_id: str, contact: dict) -> dict:
    c = normalized_contact(contact)
    if _is_sales_override_blocked_for_shared_info(c):
        # Clear loose adjacent sales job_title on a shared company info@ mailbox
        # so classify_role and lanjing_contact_priority agree on general_inquiry.
        if PURPOSE.SALES_ROLE.search(str(c.get("job_title") or "")):
            c["job_title"] = None
    role = classify_role(c.get("job_title"), c.get("department"), c.get("email"))
    if PURPOSE.nonbuyer_purpose(c):
        c.update(role_type="unknown",is_gateway=False,
                 role_reason="nonbuyer purpose: "+PURPOSE.nonbuyer_purpose(c),
                 gateway_reason="documented nonbuyer channel")
    if not PURPOSE.prospect_referral_eligible(c) and PURPOSE.classification(c)=="sales_department":
        c["role_type"]="sales_referral"; c["is_gateway"]=False
        c["gateway_reason"]="sales mailbox is not a buyer referral"
    if not PURPOSE.nonbuyer_purpose(c) and (not c.get("role_type") or c.get("role_type") == "unknown"):
        c["role_type"] = role["role_type"]
    c.setdefault("role_reason", role["reason"])
    c.setdefault("role_signals_json", json.dumps(role["signals"], ensure_ascii=False))
    existing = find_duplicate(conn, candidate_id, c)
    now = db.now_str()
    if existing:
        # Preserve stronger/earlier identity data; fill missing channels. Source evidence is never silently
        # replaced by a weaker source. Multiple source evidence is retained separately by website research.
        updates = {}
        if PURPOSE.nonbuyer_purpose(c):
            updates.update(role_type="unknown",is_gateway=0,
                           role_reason=c["role_reason"],gateway_reason=c["gateway_reason"],
                           source_text=c.get("source_text") or existing.get("source_text"))
        for field in ("name", "job_title", "department", "email", "phone", "whatsapp", "linkedin"):
            if not existing.get(field) and c.get(field):
                updates[field] = c[field]
        if bool(c.get("is_gateway")) and not bool(existing.get("is_gateway")):
            updates["is_gateway"] = 1
            if c.get("gateway_reason"):
                updates["gateway_reason"] = c.get("gateway_reason")
        for field in ("wa_lookup_status", "wa_checked_at", "wa_lookup_source", "wa_lookup_job_id"):
            if c.get(field) and c.get(field) != existing.get(field):
                updates[field] = c.get(field)
        role_rank={"unknown":0,"general":1,"sales_referral":2,"product":3,"commercial":3,"management":3,"procurement":4,"supply_chain":4,"rd":4,"technical":4}
        if role_rank.get(c.get("role_type") or "unknown",0) > role_rank.get(existing.get("role_type") or "unknown",0):
            updates["role_type"] = c.get("role_type")
            if c.get("role_reason") is not None: updates["role_reason"] = c.get("role_reason")
            if c.get("role_signals_json") is not None: updates["role_signals_json"] = c.get("role_signals_json")
        if float(c.get("confidence") or 0) > float(existing.get("confidence") or 0):
            for field in ("source_type", "source_url", "source_text", "confidence", "confidence_reason",
                          "verification_reason", "verification_signals_json", "role_reason", "role_signals_json"):
                if c.get(field) is not None:
                    updates[field] = c[field]
            if existing.get("verification_status") not in VERIFICATION_LOCKED and c.get("verification_status"):
                updates["verification_status"] = c["verification_status"]
        combined={**existing,**updates}
        if _is_sales_override_blocked_for_shared_info(combined) and PURPOSE.SALES_ROLE.search(str(combined.get("job_title") or "")):
            updates["job_title"] = None
            combined["job_title"] = None
            if combined.get("role_type") == "sales_referral":
                updates["role_type"] = "general"
                combined["role_type"] = "general"
        if PURPOSE.classification(combined)=="sales_department":
            updates.update(role_type="sales_referral",is_gateway=0,gateway_reason="sales mailbox is not a buyer referral")
        if updates:
            updates["updated_at"] = now
            conn.execute(
                "UPDATE prospect_contacts SET " + ",".join(f"{k}=?" for k in updates) + " WHERE id=?",
                (*updates.values(), existing["id"]),
            )
        return dict(conn.execute("SELECT * FROM prospect_contacts WHERE id=?", (existing["id"],)).fetchone())

    cid = c.get("id") or ("PCO-" + uuid.uuid4().hex[:12])
    conn.execute(
        """INSERT INTO prospect_contacts
           (id,candidate_id,name,job_title,department,role_type,email,phone,whatsapp,linkedin,
             is_gateway,gateway_reason,wa_lookup_status,wa_checked_at,wa_lookup_source,wa_lookup_job_id,
             source_type,source_url,source_text,confidence,confidence_reason,verification_reason,
             verification_signals_json,role_reason,role_signals_json,verification_status,
             is_primary,is_fallback,created_at,updated_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (cid, candidate_id, c.get("name"), c.get("job_title"), c.get("department"), c.get("role_type") or "unknown",
         c.get("email"), c.get("phone"), c.get("whatsapp"), c.get("linkedin"),
         int(bool(c.get("is_gateway"))), c.get("gateway_reason"), c.get("wa_lookup_status") or "not_checked",
         c.get("wa_checked_at"), c.get("wa_lookup_source"), c.get("wa_lookup_job_id"), c.get("source_type") or "manual",
         c.get("source_url"), c.get("source_text"), float(c.get("confidence") or 0), c.get("confidence_reason"),
         c.get("verification_reason"), c.get("verification_signals_json") or "[]", c.get("role_reason"),
         c.get("role_signals_json") or "[]", c.get("verification_status") or "discovered",
         int(bool(c.get("is_primary"))), int(bool(c.get("is_fallback"))), now, now),
    )
    return dict(conn.execute("SELECT * FROM prospect_contacts WHERE id=?", (cid,)).fetchone())
