"""Automatic referral workflow for matched Email/WhatsApp inbound replies.

High-confidence referrals may update CRM contacts and enqueue a structured
referral_followup task. Customer-facing copy is generated later by the General Worker
through the real AI Provider; this module never writes a fixed-template outbound draft,
approves, schedules, or sends messages.
"""
from __future__ import annotations

import hashlib
import datetime
import json
import re
from urllib.parse import urlparse
from typing import Any

import emailcheck as EC
import services as SV
import task_rule_policy as TRP
import whatsapp_scheduler_client as WSC
from db import IdGen, get_conn, now_str
from importers import common as C


_EMAIL_RE = re.compile(r"(?i)(?<![A-Z0-9._%+\-])([A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,})(?![A-Z0-9._%+\-])")
_REFERRAL_PATTERNS = [
    re.compile(r"(?i)\b(?:please\s+)?(?:get\s+in\s+touch\s+with|contact|reach\s+out\s+to|speak\s+with|talk\s+to|connect\s+with|write\s+to)\s+(?:our\s+)?(?:colleague\s+)?([A-ZÀ-ÖØ-Ý][A-Za-zÀ-ÖØ-öø-ÿ'’\-]{1,30}(?:\s+[A-ZÀ-ÖØ-Ý][A-Za-zÀ-ÖØ-öø-ÿ'’\-]{1,30}){0,2})\b"),
    re.compile(r"(?i)\b(?:entre\s+em\s+contato\s+com|fale\s+com|contate)\s+([A-ZÀ-ÖØ-Ý][A-Za-zÀ-ÖØ-öø-ÿ'’\-]{1,30}(?:\s+[A-ZÀ-ÖØ-Ý][A-Za-zÀ-ÖØ-öø-ÿ'’\-]{1,30}){0,2})\b"),
]
_REFERRAL_CUE_RE = re.compile(
    r"(?i)\b(?:please\s+contact|please\s+get\s+in\s+touch|get\s+in\s+touch\s+with|"
    r"reach\s+out\s+to|speak\s+with|talk\s+to|connect\s+with|write\s+to|"
    r"contact\s+our|forward(?:ed)?\s+(?:you|this)\s+to|entre\s+em\s+contato\s+com|"
    r"fale\s+com|contate)\b"
)
_PROCUREMENT_RE = re.compile(r"(?i)\b(procurement|purchasing|purchase|buyer|sourcing|compras|suprimentos)\b")
_TECH_RE = re.compile(r"(?i)\b(technical|technology|r\s*&?\s*d|research|development|laboratory|lab)\b")
_GENERIC_LOCAL = {"info","sales","purchase","purchasing","procurement","buyer","office","contact","admin","commercial","marketing"}


def _email(v: Any) -> str:
    return str(v or "").strip().strip("<>").lower()


def _company_domain(customer: dict[str, Any], conn) -> str:
    domain = str(customer.get("domain") or "").strip().lower().lstrip("www.")
    if domain:
        return domain
    website = str(customer.get("website") or "").strip()
    if website:
        try:
            host = (urlparse(website if "://" in website else "https://" + website).hostname or "").lower()
            if host.startswith("www."):
                host = host[4:]
            if host:
                return host
        except Exception:
            pass
    rows = conn.execute(
        "SELECT email FROM contacts WHERE customer_id=? AND TRIM(COALESCE(email,''))<>''",
        (customer["id"],),
    ).fetchall()
    domains = []
    for row in rows:
        _, dom = EC.split_addr(row["email"])
        if dom and not EC.is_public_domain(dom):
            domains.append(dom.lower())
    return domains[0] if len(set(domains)) == 1 else ""


def _phone(v: Any) -> str:
    digits = "".join(ch for ch in str(v or "") if ch.isdigit())
    return digits if 7 <= len(digits) <= 15 else ""


def _recent_inbound_context(conn, customer_id: str, channel: str, source_contact_id: str | None,
                            source_event_id: str) -> tuple[str, list[str], list[dict[str, Any]]]:
    current = conn.execute("SELECT * FROM events WHERE id=?", (source_event_id,)).fetchone()
    if not current:
        return "", [], []
    rows = conn.execute(
        """SELECT id,subject,body,attachments,created_at,contact_id
           FROM events
           WHERE customer_id=? AND channel=? AND direction='in' AND event_type='客户回复'
           ORDER BY created_at DESC,id DESC LIMIT 5""",
        (customer_id, channel),
    ).fetchall()
    chosen = []
    for row in rows:
        if source_contact_id and row["contact_id"] and row["contact_id"] != source_contact_id:
            continue
        chosen.append(dict(row))
        if len(chosen) >= 4:
            break
    chosen.reverse()
    text_parts, ids, cards = [], [], []
    for row in chosen:
        ids.append(row["id"])
        text_parts.extend([str(row.get("subject") or ""), str(row.get("body") or "")])
        raw_att = row.get("attachments")
        if not raw_att:
            continue
        try:
            att = json.loads(raw_att)
        except Exception:
            text_parts.append(str(raw_att))
            continue
        items = att if isinstance(att, list) else [att]
        for item in items:
            if isinstance(item, dict) and str(item.get("type") or "") == "contact_card":
                card = {
                    "contactName": str(item.get("contactName") or "").strip() or None,
                    "phoneE164": _phone(item.get("phoneE164")) or None,
                }
                cards.append(card)
                label = "Shared contact"
                if card["contactName"]:
                    label += f": {card['contactName']}"
                if card["phoneE164"]:
                    label += f" +{card['phoneE164']}"
                text_parts.append(label)
            else:
                text_parts.append(str(item))
    deduped_cards = []
    seen_cards = set()
    for card in cards:
        key = (card.get("contactName"), card.get("phoneE164"))
        if key not in seen_cards:
            seen_cards.add(key)
            deduped_cards.append(card)
    return "\n".join(x for x in text_parts if x.strip()), ids, deduped_cards


def _extract_name(text: str, email_addr: str) -> str:
    # Common multi-message WhatsApp phrasing: "His name, Naser Ahmed, managing Director".
    # Prefer this explicit self-contained name statement before the broader referral
    # patterns, which can otherwise capture filler such as "with him His".
    named = re.search(
        r"(?i)\b(?:his|her|their)\s+name\s*(?:is|[:,-])?\s*[,\s]*"
        r"([A-Z][A-Za-z.'-]+(?:\s+[A-Z][A-Za-z.'-]+){0,3})"
        r"(?=\s*[,;]|\s+(?:managing|procurement|purchasing|sales|technical|director|manager)\b|$)",
        text,
    )
    if named:
        value = " ".join(named.group(1).split()).strip(" .,:;")
        if value:
            return value[:120]
    for pat in _REFERRAL_PATTERNS:
        m = pat.search(text)
        if m:
            name = " ".join(m.group(1).split()).strip(" .,:;")
            if name:
                return name[:120]
    local = email_addr.split("@", 1)[0] if "@" in email_addr else ""
    if local and local.lower() not in _GENERIC_LOCAL:
        parts = [x for x in re.split(r"[._\-]+", local) if x]
        if 1 <= len(parts) <= 3 and all(len(x) > 1 for x in parts):
            return " ".join(x.capitalize() for x in parts)[:120]
    return ""


def _role(text: str, email_addr: str) -> tuple[str, str]:
    local = email_addr.split("@", 1)[0].lower() if "@" in email_addr else ""
    combined = f"{text}\n{local}"
    if _PROCUREMENT_RE.search(combined):
        return "Purchasing / Procurement", "procurement"
    if _TECH_RE.search(combined):
        return "Technical / R&D", "technical"
    if re.search(r"(?i)\b(?:managing\s+director|general\s+manager|director|owner|ceo|president)\b", combined):
        return "Management", "management"
    return "Referred contact", "unknown"


def _create_or_update_contact(conn, customer: dict[str, Any], source_contact_id: str | None,
                              name: str, email_addr: str, role: str, role_class: str,
                              confidence: float, evidence_note: str, phone_e164: str = "",
                              phone_is_whatsapp: bool = True) -> tuple[dict[str, Any], bool]:
    existing = conn.execute(
        "SELECT * FROM contacts WHERE customer_id=? AND lower(COALESCE(email,''))=? LIMIT 1",
        (customer["id"], email_addr),
    ).fetchone()
    verification = EC.check(email_addr, check_mx=True)
    now = now_str()
    if existing:
        cid = existing["id"]
        before = dict(existing)
        updates = {
            "name": before.get("name") or name,
            "role": before.get("role") or role,
            "role_class": before.get("role_class") or role_class,
            "email_mx": 1 if verification.get("mx_status") == "ok" else (0 if verification.get("mx_status") == "none" else None),
            "verify_result": verification.get("result"),
            "verify_note": verification.get("note"),
            "verified_at": now,
            "phone": before.get("phone") or (f"+{phone_e164}" if phone_e164 else None),
            "whatsapp": before.get("whatsapp") or (f"+{phone_e164}" if phone_e164 and phone_is_whatsapp else None),
            "notes": ((before.get("notes") or "").rstrip() + "\n" + evidence_note).strip(),
        }
        conn.execute(
            """UPDATE contacts SET name=?,role=?,role_class=?,email_mx=?,verify_result=?,verify_note=?,
                   verified_at=?,phone=?,whatsapp=?,notes=? WHERE id=?""",
            (updates["name"],updates["role"],updates["role_class"],updates["email_mx"],
             updates["verify_result"],updates["verify_note"],updates["verified_at"],updates["phone"],
             updates["whatsapp"],updates["notes"],cid),
        )
        created = False
    else:
        cid = IdGen(conn, "contacts", "CON").next()
        current_primary = conn.execute(
            "SELECT * FROM contacts WHERE customer_id=? AND is_primary=1 ORDER BY id LIMIT 1",
            (customer["id"],),
        ).fetchone()
        source_is_current_primary = bool(
            current_primary and source_contact_id and current_primary["id"] == source_contact_id
        )
        current_is_core = bool(
            current_primary and str(current_primary["role_class"] or "") in {"procurement", "technical"}
        )
        make_primary = bool(
            (role_class in {"procurement", "technical"} and (not current_primary or not current_is_core))
            or (source_is_current_primary and not current_is_core)
        )
        if make_primary:
            conn.execute("UPDATE contacts SET is_primary=0 WHERE customer_id=?", (customer["id"],))
        mx_value = 1 if verification.get("mx_status") == "ok" else (0 if verification.get("mx_status") == "none" else None)
        dnd = 1 if verification.get("result") in {"无MX","语法非法"} else 0
        conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,role,role_class,level,email,email_type,email_status,
                 phone,whatsapp,is_primary,is_fallback,is_do_not_send,source,verified_at,notes,email_mx,verify_result,verify_note
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                cid,customer["id"],name or None,role,role_class,"A",email_addr,"named",
                "valid" if verification.get("result")=="通过" else None,
                f"+{phone_e164}" if phone_e164 else None,
                f"+{phone_e164}" if phone_e164 and phone_is_whatsapp else None,
                1 if make_primary else 0,0,dnd,
                f"customer_referral_auto:{source_contact_id or 'unknown'}",now,evidence_note,
                mx_value,verification.get("result"),verification.get("note"),
            ),
        )
        SV.log_change(
            conn,"contacts",cid,"created",None,email_addr,
            reason=f"客户明确转介绍自动创建联系人；confidence={confidence:.2f}",actor="system",
        )
        created = True
        if make_primary and source_contact_id:
            src = conn.execute("SELECT notes FROM contacts WHERE id=?", (source_contact_id,)).fetchone()
            if src:
                note = ((src["notes"] or "").rstrip() + f"\nReferral source: introduced {name or email_addr} ({email_addr}).").strip()
                conn.execute("UPDATE contacts SET notes=? WHERE id=?", (note,source_contact_id))
    row = conn.execute("SELECT * FROM contacts WHERE id=?", (cid,)).fetchone()
    return dict(row), created


def _task(conn, customer_id: str, event_id: str, review_task_id: str | None,
          contact: dict[str, Any], evidence_note: str, *, channel: str = "email") -> str:
    now = now_str()
    action = f"联系客户转介绍联系人 {contact.get('name') or contact.get('email')}"
    channel = "whatsapp" if str(channel or "").lower() == "whatsapp" else "email"
    note = (
        "【客户转介绍自动识别】\n" + evidence_note + "\n"
        f"新联系人：{contact.get('name') or ''} {contact.get('email') or ''}\n"
        f"referral_contact_id={contact.get('id') or ''}\n"
        "该联系人是新的首触达对象：必须由真实 AI Provider 基于转介证据生成文案；"
        "Provider 失败不得使用固定模板。任何 Email/WhatsApp 发送仍须人工批准。"
    )
    policy = {
        "on_reply": "analyze_reply",
        "on_no_reply": "prepare_followup",
        "on_bounce": "disable_bounced_contact",
        "on_no_contact": "research_contact",
        "after_max_attempts": "low_frequency",
        "channel": channel,
        "allow_channel_switch": False,
        "requires_approval": True,
    }
    if review_task_id:
        row = conn.execute("SELECT * FROM tasks WHERE id=?", (review_task_id,)).fetchone()
        if row and row["status"] == "open":
            rule = TRP.normalize_task_rule(
                task_type="referral_followup", policy=policy,
                trigger_type="customer_referral", trigger_at=now,
                attempt_index=0, max_attempts=2, requires_approval=True,
                auto_policy="prepare_referral", source_event_id=event_id,
                worker_state="pending", next_worker_at=now,
            )
            conn.execute(
                """UPDATE tasks SET action=?,due_date=?,event_id=?,kind='action',priority='A',note=?,is_send=1,
                   task_type=?,rule_version=?,trigger_type=?,trigger_at=?,attempt_index=?,
                   max_attempts=?,requires_approval=?,auto_policy=?,policy_json=?,
                   source_event_id=?,worker_state=?,processing_state='idle',next_worker_at=?,updated_at=?
                   WHERE id=?""",
                (
                    action,now,event_id,note,rule["task_type"],rule["rule_version"],rule["trigger_type"],
                    rule["trigger_at"],rule["attempt_index"],rule["max_attempts"],
                    rule["requires_approval"],rule["auto_policy"],rule["policy_json"],
                    rule["source_event_id"],rule["worker_state"],rule["next_worker_at"],now,
                    review_task_id,
                ),
            )
            return review_task_id
    tid = C.add_structured_task(
        conn, IdGen(conn, "tasks", "TSK"), customer_id,
        action=action, due_date=now, event_id=event_id,
        kind="action", priority="A", note=note, is_send=1,
        task_type="referral_followup", trigger_type="customer_referral",
        trigger_at=now, max_attempts=2, requires_approval=True,
        auto_policy="prepare_referral", policy=policy,
        source_event_id=event_id, next_worker_at=now,
    )
    return tid


def process_manual_phone_referral(
    conn,
    *,
    customer_id: str,
    source_event_id: str,
    result_note: str,
    source_contact_id: str | None = None,
) -> dict[str, Any]:
    """Convert a user-recorded phone referral into the same safe referral pipeline.

    The phone conversation is authoritative evidence that a referral happened,
    but it does not prove an email/domain/WhatsApp identity. Only a same-company
    email with passing MX becomes an automatic referral_followup Task. Other
    cases are preserved as referral evidence and returned to contact research.
    """
    customer_row = conn.execute(
        "SELECT * FROM customers WHERE id=?", (customer_id,)
    ).fetchone()
    if not customer_row:
        return {"handled": False, "reason": "customer_not_found"}
    customer = dict(customer_row)
    if customer.get("excluded") or customer.get("merged_into"):
        return {"handled": False, "reason": "customer_not_active"}
    text = str(result_note or "").strip()
    if not text:
        return {"handled": False, "reason": "missing_manual_referral_note"}

    emails = []
    for addr in _EMAIL_RE.findall(text):
        value = _email(addr)
        if value and not value.endswith(("@luokechem.com", "@lanjingchemical.com")) and value not in emails:
            emails.append(value)
    phone_matches = re.findall(r"\+?\d[\d\s().-]{6,18}\d", text)
    phones = []
    for raw in phone_matches:
        value = _phone(raw)
        if value and value not in phones:
            phones.append(value)
    referred_phone = phones[0] if len(phones) == 1 else ""

    cdom = _company_domain(customer, conn)
    referred_email = ""
    domain_match = False
    if emails:
        def score_email(value: str) -> tuple[int, str]:
            _, dom = EC.split_addr(value)
            same = bool(cdom and dom and (dom == cdom or dom.endswith("." + cdom)))
            return (1 if same else 0, value)
        emails.sort(key=score_email, reverse=True)
        referred_email = emails[0]
        _, rdom = EC.split_addr(referred_email)
        domain_match = bool(cdom and rdom and (rdom == cdom or rdom.endswith("." + cdom)))

    name = _extract_name(text, referred_email)
    role, role_class = _role(text, referred_email)
    confidence = 0.99 if domain_match and name else (0.97 if domain_match else 0.82)
    target = referred_email or referred_phone or hashlib.sha256(text.encode()).hexdigest()[:20]
    signature = f"{customer_id}|phone|{source_event_id}|{target}"
    fingerprint = hashlib.sha256(signature.encode()).hexdigest()
    existing = conn.execute(
        "SELECT * FROM referral_detection WHERE fingerprint=?", (fingerprint,)
    ).fetchone()
    if existing:
        return {"handled": True, "duplicate": True, **dict(existing)}

    detection_id = IdGen(conn, "referral_detection", "REF").next()
    evidence = {
        "event_ids": [source_event_id] if source_event_id else [],
        "text_excerpt": text[-2500:],
        "manual_phone_referral": True,
        "source": "user_recorded_phone_result",
    }
    evidence_note = (
        f"Manual phone referral recorded in event {source_event_id}; "
        f"referred email={referred_email or 'none'}; referred phone={referred_phone or 'none'}; "
        f"customer domain={cdom or 'unknown'}; role={role}."
    )

    if not referred_email or not domain_match:
        conn.execute(
            """INSERT INTO referral_detection(
                 id,customer_id,source_channel,source_event_id,source_contact_id,source_inbound_id,
                 fingerprint,referred_name,referred_email,referred_phone,referred_role,confidence,domain_match,
                 explicit_referral,status,evidence_json,note,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,1,'needs_research',?,?,?,?)""",
            (
                detection_id, customer_id, "phone", source_event_id, source_contact_id, None,
                fingerprint, name or None, referred_email or None, referred_phone or None,
                role, confidence, 0, json.dumps(evidence, ensure_ascii=False),
                "电话转介已记录，但缺少可核验的同域企业邮箱；仅进入自动联系人研究，不自动外发。",
                now_str(), now_str(),
            ),
        )
        return {
            "handled": True, "status": "needs_research", "detection_id": detection_id,
            "referred_name": name or None, "referred_email": referred_email or None,
            "referred_phone": referred_phone or None, "task_id": None,
        }

    contact, created = _create_or_update_contact(
        conn, customer, source_contact_id, name, referred_email, role, role_class,
        confidence, evidence_note, phone_e164=referred_phone,
        phone_is_whatsapp=False,
    )
    if contact.get("verify_result") != "通过" or contact.get("is_do_not_send"):
        conn.execute(
            """INSERT INTO referral_detection(
                 id,customer_id,source_channel,source_event_id,source_contact_id,source_inbound_id,
                 fingerprint,referred_name,referred_email,referred_phone,referred_role,confidence,domain_match,
                 explicit_referral,status,contact_id,evidence_json,note,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,1,'needs_research',?,?,?, ?,?)""",
            (
                detection_id, customer_id, "phone", source_event_id, source_contact_id, None,
                fingerprint, contact.get("name"), referred_email, referred_phone or None,
                role, confidence, 1, contact["id"], json.dumps(evidence, ensure_ascii=False),
                "电话转介邮箱属于同域，但邮箱核验未通过；保留联系人证据并进入自动研究，不外发。",
                now_str(), now_str(),
            ),
        )
        return {
            "handled": True, "status": "needs_research", "detection_id": detection_id,
            "contact_id": contact["id"], "contact_created": created,
            "referred_email": referred_email, "referred_phone": referred_phone or None,
            "task_id": None,
        }

    task_id = _task(
        conn, customer_id, source_event_id, None, contact, evidence_note
    )
    status = "auto_applied_no_draft"
    conn.execute(
        """INSERT INTO referral_detection(
             id,customer_id,source_channel,source_event_id,source_contact_id,source_inbound_id,
             fingerprint,referred_name,referred_email,referred_phone,referred_role,confidence,domain_match,
             explicit_referral,status,contact_id,task_id,email_outbox_id,evidence_json,note,created_at,updated_at
           ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?,?,?,?,?,?,?)""",
        (
            detection_id, customer_id, "phone", source_event_id, source_contact_id, None,
            fingerprint, contact.get("name"), referred_email, referred_phone or None,
            role, confidence, 1, status, contact["id"], task_id, None,
            json.dumps(evidence, ensure_ascii=False),
            "电话转介已核验同域邮箱并落库；等待 General Worker 调用真实 AI Provider 生成待审批首次联系草稿。",
            now_str(), now_str(),
        ),
    )
    SV.log_change(
        conn, "referral_detection", detection_id, "status", None, status,
        reason=f"人工电话转介自动接棒；联系人 {contact['id']}；待办 {task_id}；未生成/发送外发",
        actor="system",
    )
    return {
        "handled": True, "status": status, "detection_id": detection_id,
        "contact_id": contact["id"], "contact_created": created,
        "task_id": task_id, "email_outbox_id": None,
        "referred_name": contact.get("name"), "referred_email": referred_email,
        "referred_phone": referred_phone or None, "draft_status": "queued_provider",
    }


_WA_REFERRAL_RETRY_MINUTES = (30, 120, 1440)


def _wa_json(raw: Any) -> dict[str, Any]:
    try:
        value = json.loads(str(raw or "{}"))
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


def _wa_e164(value: Any) -> str | None:
    digits = _phone(value)
    return f"+{digits}" if digits and 7 <= len(digits) <= 15 else None


def _wa_retry_at(attempt: int) -> str | None:
    if attempt < 1 or attempt > len(_WA_REFERRAL_RETRY_MINUTES):
        return None
    dt = datetime.datetime.fromisoformat(now_str()[:19]) + datetime.timedelta(
        minutes=_WA_REFERRAL_RETRY_MINUTES[attempt - 1]
    )
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _wa_referral_event_text(conn, event_ids: list[str]) -> tuple[str, list[dict[str, Any]]]:
    parts: list[str] = []
    cards: list[dict[str, Any]] = []
    for eid in event_ids:
        row = conn.execute(
            "SELECT subject,body,attachments FROM events WHERE id=?", (eid,)
        ).fetchone()
        if not row:
            continue
        parts.extend([str(row["subject"] or ""), str(row["body"] or "")])
        try:
            raw = json.loads(row["attachments"] or "[]")
        except Exception:
            raw = []
        for item in raw if isinstance(raw, list) else [raw]:
            if not isinstance(item, dict) or item.get("type") != "contact_card":
                continue
            card = {
                "contactName": str(item.get("contactName") or "").strip() or None,
                "phoneE164": _phone(item.get("phoneE164")) or None,
            }
            if card not in cards:
                cards.append(card)
            parts.append("Shared contact: " + " / ".join(
                x for x in (card["contactName"], f"+{card['phoneE164']}" if card["phoneE164"] else None) if x
            ))
    return "\n".join(x for x in parts if x.strip()), cards


def _wa_referral_merge_group(conn, rows: list[dict[str, Any]]) -> dict[str, Any]:
    canonical = sorted(
        rows, key=lambda x: (str(x.get("created_at") or ""), str(x.get("id") or "")),
        reverse=True,
    )[0]
    event_ids: list[str] = []
    cards: list[dict[str, Any]] = []
    evidence = _wa_json(canonical.get("evidence_json"))
    for row in rows:
        item = _wa_json(row.get("evidence_json"))
        for eid in list(item.get("event_ids") or []) + [row.get("source_event_id")]:
            if eid and str(eid) not in event_ids:
                event_ids.append(str(eid))
        for card in item.get("contact_cards") or []:
            if isinstance(card, dict) and card not in cards:
                cards.append(card)
    text, event_cards = _wa_referral_event_text(conn, event_ids)
    for card in event_cards:
        if card not in cards:
            cards.append(card)
    card_names = [str(x.get("contactName") or "").strip() for x in cards if x.get("contactName")]
    name = _extract_name(text, "") or (card_names[0] if len(set(card_names)) == 1 else "")
    role, _ = _role(text + "\n" + "\n".join(card_names), "")
    evidence.update({
        "event_ids": event_ids,
        "contact_cards": cards,
        "text_excerpt": text[-3000:],
        "phone_only_referral": True,
    })
    conn.execute(
        """UPDATE referral_detection SET referred_name=COALESCE(NULLIF(?,''),referred_name),
           referred_role=?,evidence_json=?,note=?,updated_at=? WHERE id=?""",
        (
            name, role, json.dumps(evidence, ensure_ascii=False),
            "同一转介绍号码的连续 WhatsApp 证据已自动合并；等待只读 WA 注册核验，不外发。",
            now_str(), canonical["id"],
        ),
    )
    for row in rows:
        if row["id"] == canonical["id"]:
            continue
        conn.execute(
            """UPDATE referral_detection SET status='duplicate_closed',note=?,updated_at=?
               WHERE id=?""",
            (f"与 {canonical['id']} 为同一客户/同一转介绍号码；证据已合并，不重复处理。", now_str(), row["id"]),
        )
    return dict(conn.execute(
        "SELECT * FROM referral_detection WHERE id=?", (canonical["id"],)
    ).fetchone())


def _wa_referral_contact(conn, detection: dict[str, Any], *, registered: bool) -> dict[str, Any]:
    phone = _wa_e164(detection.get("referred_phone"))
    if not phone:
        raise ValueError("invalid referred phone")
    evidence = _wa_json(detection.get("evidence_json"))
    text = str(evidence.get("text_excerpt") or "")
    card_names = [
        str(x.get("contactName") or "").strip()
        for x in evidence.get("contact_cards") or []
        if isinstance(x, dict) and x.get("contactName")
    ]
    name = str(detection.get("referred_name") or "").strip()
    if not name or name.lower() in {"with him", "with him his", "him", "his"}:
        name = _extract_name(text, "") or (card_names[0] if len(set(card_names)) == 1 else "")
    role, role_class = _role(text + "\n" + str(detection.get("referred_role") or ""), "")
    candidates = [dict(r) for r in conn.execute(
        "SELECT * FROM contacts WHERE customer_id=? ORDER BY id", (detection["customer_id"],)
    ).fetchall()]
    contact = next((x for x in candidates if _phone(x.get("phone")) == _phone(phone) or _phone(x.get("whatsapp")) == _phone(phone)), None)
    note = (
        f"Customer referral {detection['id']}; explicit phone/contact-card evidence; "
        f"WA registration verified={registered}."
    )
    if contact:
        conn.execute(
            """UPDATE contacts SET name=CASE WHEN COALESCE(name,'')='' THEN ? ELSE name END,
               role=CASE WHEN COALESCE(role,'')='' OR role='Referred contact' THEN ? ELSE role END,
               role_class=CASE WHEN COALESCE(role_class,'') IN ('','unknown') THEN ? ELSE role_class END,
               phone=COALESCE(NULLIF(phone,''),?),
               whatsapp=CASE WHEN ?=1 THEN ? ELSE whatsapp END,
               source=COALESCE(NULLIF(source,''),'customer_referral_auto:whatsapp'),
               notes=TRIM(COALESCE(notes,'') || ?) WHERE id=?""",
            (name or None, role, role_class, phone, 1 if registered else 0, phone, "\n" + note, contact["id"]),
        )
        return dict(conn.execute("SELECT * FROM contacts WHERE id=?", (contact["id"],)).fetchone())
    cid = IdGen(conn, "contacts", "CON").next()
    has_primary = bool(conn.execute(
        "SELECT 1 FROM contacts WHERE customer_id=? AND is_primary=1 LIMIT 1",
        (detection["customer_id"],),
    ).fetchone())
    conn.execute(
        """INSERT INTO contacts(
             id,customer_id,name,role,role_class,level,phone,whatsapp,is_primary,is_fallback,
             is_do_not_send,source,notes
           ) VALUES(?,?,?,?,?,'A',?,?,?,0,0,'customer_referral_auto:whatsapp',?)""",
        (
            cid, detection["customer_id"], name or None, role, role_class, phone,
            phone if registered else None, 0 if has_primary else 1, note,
        ),
    )
    SV.log_change(
        conn, "contacts", cid, "created", None, phone,
        reason=f"客户 WhatsApp/联系人卡片明确转介自动创建联系人；detection={detection['id']}",
        actor="system",
    )
    return dict(conn.execute("SELECT * FROM contacts WHERE id=?", (cid,)).fetchone())


def _wa_referral_research_task(conn, detection: dict[str, Any], contact: dict[str, Any], reason: str) -> str:
    marker = f"referral_detection={detection['id']}"
    existing = conn.execute(
        "SELECT id FROM tasks WHERE customer_id=? AND status='open' AND note LIKE ? ORDER BY id LIMIT 1",
        (detection["customer_id"], "%" + marker + "%"),
    ).fetchone()
    if existing:
        return existing["id"]
    now = now_str()
    return C.add_structured_task(
        conn, IdGen(conn, "tasks", "TSK"), detection["customer_id"],
        action="自动研究客户转介绍号码对应的采购/技术联系人",
        due_date=now, kind="waiting", priority="A", is_send=0,
        note=(
            "【客户转介绍号码自动研究】\n" + marker + "\n" +
            f"号码：{_wa_e164(detection.get('referred_phone')) or ''}\n原因：{reason}\n"
            "由 CRM/Agent 自动核验 Email/LinkedIn/官网角色；不是人工技术核验。"
        ),
        task_type="contact_research", trigger_type="referral_channel_unavailable",
        trigger_at=now, requires_approval=False, auto_policy="research_contact",
        policy={"channel": "any", "requires_approval": False, "on_no_contact": "low_frequency"},
        source_event_id=detection.get("source_event_id"), next_worker_at=now,
    )


def _wa_referral_finish(conn, detection: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    evidence = _wa_json(detection.get("evidence_json"))
    status = str(result.get("status") or result.get("state") or "error").strip().lower()
    expected = _wa_e164(detection.get("referred_phone"))
    observed = _wa_e164(result.get("phoneE164"))
    if observed and expected and _phone(observed) != _phone(expected):
        status = "invalid"
    evidence.update({
        "wa_lookup_status": status,
        "wa_lookup_checked_at": now_str(),
        "wa_lookup_result": result.get("result"),
    })
    if status == "registered" and result.get("registered") is True and expected:
        contact = _wa_referral_contact(conn, detection, registered=True)
        if contact.get("is_do_not_send"):
            tid = _wa_referral_research_task(conn, detection, contact, "referred contact is do-not-send")
            conn.execute(
                """UPDATE referral_detection SET status='needs_research',contact_id=?,task_id=?,
                   evidence_json=?,note=?,updated_at=? WHERE id=?""",
                (contact["id"], tid, json.dumps(evidence, ensure_ascii=False),
                 "WA 已确认注册，但联系人是 do-not-send；转自动研究，不外发。", now_str(), detection["id"]),
            )
            return {"status": "needs_research", "contact_id": contact["id"], "task_id": tid}
        task_id = _task(
            conn, detection["customer_id"], detection.get("source_event_id") or "",
            None, contact,
            f"WhatsApp/contact-card referral {detection['id']}; WA Bridge registration confirmed for {expected}.",
            channel="whatsapp",
        )
        conn.execute(
            """UPDATE referral_detection SET status='auto_applied_no_draft',contact_id=?,task_id=?,
               evidence_json=?,note=?,updated_at=? WHERE id=?""",
            (contact["id"], task_id, json.dumps(evidence, ensure_ascii=False),
             "WA 转介绍号码已确认注册；等待 General Worker 调用真实 AI Provider 生成 awaiting_approval 草稿；未批准、未排程、未发送。",
             now_str(), detection["id"]),
        )
        return {"status": "registered", "contact_id": contact["id"], "task_id": task_id}

    if status in {"not_registered", "invalid"}:
        contact = _wa_referral_contact(conn, detection, registered=False)
        tid = _wa_referral_research_task(conn, detection, contact, f"WhatsApp registration={status}")
        conn.execute(
            """UPDATE referral_detection SET status='needs_research',contact_id=?,task_id=?,
               evidence_json=?,note=?,updated_at=? WHERE id=?""",
            (contact["id"], tid, json.dumps(evidence, ensure_ascii=False),
             f"转介绍号码 WA 核验={status}；自动改走 Email/LinkedIn/官网联系人研究，不外发。",
             now_str(), detection["id"]),
        )
        return {"status": "needs_research", "contact_id": contact["id"], "task_id": tid}

    if status in {"unavailable", "error"}:
        attempt = int(evidence.get("wa_lookup_attempt") or 1)
        retry_at = _wa_retry_at(attempt)
        evidence["wa_lookup_next_at"] = retry_at
        if retry_at:
            conn.execute(
                """UPDATE referral_detection SET status='wa_lookup_retry',evidence_json=?,note=?,updated_at=?
                   WHERE id=?""",
                (json.dumps(evidence, ensure_ascii=False),
                 "WA 注册核验暂不可用；系统将自动低频重试，不转人工、不外发。", now_str(), detection["id"]),
            )
            return {"status": "wa_lookup_retry", "next_at": retry_at}
        contact = _wa_referral_contact(conn, detection, registered=False)
        tid = _wa_referral_research_task(conn, detection, contact, "WA registration lookup exhausted")
        conn.execute(
            """UPDATE referral_detection SET status='needs_research',contact_id=?,task_id=?,
               evidence_json=?,note=?,updated_at=? WHERE id=?""",
            (contact["id"], tid, json.dumps(evidence, ensure_ascii=False),
             "WA 注册核验多次不可用；转自动联系人研究，不外发。", now_str(), detection["id"]),
        )
        return {"status": "needs_research", "contact_id": contact["id"], "task_id": tid}

    conn.execute(
        "UPDATE referral_detection SET status='wa_lookup_pending',evidence_json=?,updated_at=? WHERE id=?",
        (json.dumps(evidence, ensure_ascii=False), now_str(), detection["id"]),
    )
    return {"status": "pending"}


def _wa_referral_queue(conn, detection: dict[str, Any]) -> dict[str, Any]:
    evidence = _wa_json(detection.get("evidence_json"))
    phone = _wa_e164(detection.get("referred_phone"))
    if not phone:
        return _wa_referral_finish(conn, detection, {"status": "invalid", "registered": False})
    try:
        result = WSC.create_phone_lookup(phone)
    except WSC.WhatsAppSchedulerError as exc:
        attempt = int(evidence.get("wa_lookup_attempt") or 0) + 1
        evidence.update({
            "wa_lookup_attempt": attempt,
            "wa_lookup_status": "error",
            "wa_lookup_error": str(exc),
        })
        conn.execute(
            "UPDATE referral_detection SET evidence_json=?,updated_at=? WHERE id=?",
            (json.dumps(evidence, ensure_ascii=False), now_str(), detection["id"]),
        )
        detection = dict(conn.execute(
            "SELECT * FROM referral_detection WHERE id=?", (detection["id"],)
        ).fetchone())
        return _wa_referral_finish(conn, detection, {
            "status": "error", "phoneE164": phone, "registered": None,
            "result": {"error": str(exc)},
        })
    evidence.update({
        "wa_lookup_attempt": int(evidence.get("wa_lookup_attempt") or 0) + 1,
        "wa_lookup_job_id": result.get("id"),
        "wa_lookup_status": str(result.get("status") or result.get("state") or "pending").lower(),
        "wa_lookup_queued_at": now_str(),
        "wa_lookup_next_at": None,
    })
    conn.execute(
        "UPDATE referral_detection SET status='wa_lookup_pending',evidence_json=?,note=?,updated_at=? WHERE id=?",
        (json.dumps(evidence, ensure_ascii=False),
         "客户转介绍号码正在进行只读 WhatsApp 注册核验；不会发送消息。", now_str(), detection["id"]),
    )
    detection = dict(conn.execute(
        "SELECT * FROM referral_detection WHERE id=?", (detection["id"],)
    ).fetchone())
    if str(result.get("status") or "").lower() != "pending" and str(result.get("state") or "").lower() != "pending":
        return _wa_referral_finish(conn, detection, result)
    return {"status": "pending", "job_id": result.get("id")}


def sync_phone_only_referrals(limit: int = 20) -> dict[str, Any]:
    """Merge, queue, and reconcile explicit phone-only WhatsApp referrals."""
    conn = get_conn()
    try:
        rows = [dict(r) for r in conn.execute(
            """SELECT * FROM referral_detection
               WHERE source_channel='whatsapp' AND COALESCE(referred_phone,'')<>''
                 AND status IN ('needs_review','wa_lookup_pending','wa_lookup_retry')
               ORDER BY updated_at,id LIMIT ?""",
            (max(1, min(int(limit or 20), 100)),),
        ).fetchall()]
        groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for row in rows:
            groups.setdefault((row["customer_id"], _phone(row.get("referred_phone"))), []).append(row)
        canonical = [_wa_referral_merge_group(conn, group) for group in groups.values()]
        conn.commit()
        items = []
        now = datetime.datetime.fromisoformat(now_str()[:19])
        for detection in canonical:
            try:
                evidence = _wa_json(detection.get("evidence_json"))
                status = str(detection.get("status") or "")
                if status == "needs_review":
                    result = _wa_referral_queue(conn, detection)
                elif status == "wa_lookup_retry":
                    retry_at = None
                    try:
                        retry_at = datetime.datetime.fromisoformat(str(evidence.get("wa_lookup_next_at") or "")[:19])
                    except Exception:
                        pass
                    result = {"status": "waiting_retry", "next_at": evidence.get("wa_lookup_next_at")} if retry_at and retry_at > now else _wa_referral_queue(conn, detection)
                else:
                    job_id = str(evidence.get("wa_lookup_job_id") or "").strip()
                    if not job_id:
                        result = _wa_referral_queue(conn, detection)
                    else:
                        try:
                            lookup = WSC.phone_lookup(job_id)
                        except WSC.WhatsAppSchedulerError as exc:
                            lookup = {"status": "error", "phoneE164": detection.get("referred_phone"), "registered": None, "result": {"error": str(exc)}}
                        result = _wa_referral_finish(conn, detection, lookup)
                conn.commit()
                items.append({"detection_id": detection["id"], **result})
            except Exception as exc:
                conn.rollback()
                items.append({"detection_id": detection["id"], "status": "error", "error": str(exc)})
        return {
            "ok": True,
            "checked": len(canonical),
            "registered": sum(1 for x in items if x.get("status") == "registered"),
            "pending": sum(1 for x in items if x.get("status") in {"pending", "waiting_retry", "wa_lookup_retry"}),
            "research": sum(1 for x in items if x.get("status") == "needs_research"),
            "items": items,
        }
    finally:
        conn.close()


def process_customer_referral(
    conn,
    *,
    customer_id: str,
    source_channel: str,
    source_event_id: str,
    source_contact_id: str | None = None,
    source_inbound_id: str | None = None,
    review_task_id: str | None = None,
) -> dict[str, Any]:
    customer_row = conn.execute("SELECT * FROM customers WHERE id=?", (customer_id,)).fetchone()
    if not customer_row:
        return {"handled":False,"reason":"customer_not_found"}
    customer = dict(customer_row)
    if customer.get("excluded") or customer.get("merged_into"):
        return {"handled":False,"reason":"customer_not_active"}

    text, event_ids, contact_cards = _recent_inbound_context(
        conn,customer_id,source_channel,source_contact_id,source_event_id
    )
    if not text:
        return {"handled":False,"reason":"no_text"}

    explicit = bool(_REFERRAL_CUE_RE.search(text))
    emails = []
    for addr in _EMAIL_RE.findall(text):
        e = _email(addr)
        if not e or e.endswith(("@luokechem.com", "@lanjingchemical.com")):
            continue
        if e not in emails:
            emails.append(e)
    source_email = ""
    if source_contact_id:
        src = conn.execute("SELECT email FROM contacts WHERE id=?", (source_contact_id,)).fetchone()
        source_email = _email(src["email"]) if src else ""
    emails = [e for e in emails if e != source_email]
    card_phones = [str(c.get("phoneE164") or "") for c in contact_cards if c.get("phoneE164")]
    referred_phone = card_phones[0] if len(set(card_phones)) == 1 else ""
    if not explicit or (not emails and not referred_phone):
        return {"handled":False,"reason":"no_high_confidence_referral"}

    cdom = _company_domain(customer,conn)
    def score_email(e: str) -> tuple[int,str]:
        _, dom = EC.split_addr(e)
        return (1 if cdom and dom and (dom==cdom or dom.endswith("." + cdom)) else 0, e)
    referred_email = ""
    domain_match = False
    if emails:
        emails.sort(key=score_email,reverse=True)
        referred_email = emails[0]
        _, rdom = EC.split_addr(referred_email)
        domain_match = bool(cdom and rdom and (rdom==cdom or rdom.endswith("." + cdom)))
    card_names = [str(c.get("contactName") or "").strip() for c in contact_cards if c.get("contactName")]
    name = _extract_name(text,referred_email) or (card_names[0] if len(set(card_names)) == 1 else "")
    role, role_class = _role(text + "\n" + "\n".join(card_names),referred_email)
    confidence = 0.99 if domain_match and name and contact_cards else (0.98 if domain_match and name else (0.94 if domain_match else 0.76))

    signature_target = referred_email or referred_phone
    signature = f"{customer_id}|{source_channel}|{source_event_id}|{signature_target}"
    fingerprint = hashlib.sha256(signature.encode()).hexdigest()
    existing_det = conn.execute(
        "SELECT * FROM referral_detection WHERE fingerprint=?",(fingerprint,)
    ).fetchone()
    if existing_det:
        return {"handled":True,"duplicate":True,**dict(existing_det)}

    # A referral often arrives as several WhatsApp messages (name first, then
    # email/contact card).  A later parser enrichment must not create another
    # action task or another outbound draft for the same referred person merely
    # because source_event_id changed.  Reuse the already-handled target and
    # enrich its evidence/contact record instead.
    target_det = None
    if referred_email:
        target_det = conn.execute(
            """SELECT * FROM referral_detection
               WHERE customer_id=? AND lower(COALESCE(referred_email,''))=?
                 AND status IN ('auto_applied_draft','auto_applied_no_draft','approval_cap_reached','backfilled_sent')
               ORDER BY created_at DESC,id DESC LIMIT 1""",
            (customer_id,referred_email),
        ).fetchone()
    elif referred_phone:
        target_det = conn.execute(
            """SELECT * FROM referral_detection
               WHERE customer_id=? AND COALESCE(referred_phone,'')=?
                 AND status IN ('auto_applied_draft','auto_applied_no_draft','approval_cap_reached','backfilled_sent')
               ORDER BY created_at DESC,id DESC LIMIT 1""",
            (customer_id,referred_phone),
        ).fetchone()
    if target_det:
        prior = dict(target_det)
        try:
            evidence = json.loads(prior.get("evidence_json") or "{}")
            if not isinstance(evidence, dict):
                evidence = {}
        except Exception:
            evidence = {}
        merged_ids = []
        for value in list(evidence.get("event_ids") or []) + event_ids:
            if value and value not in merged_ids:
                merged_ids.append(value)
        existing_cards = evidence.get("contact_cards")
        if not isinstance(existing_cards,list):
            existing_cards = []
        merged_cards = []
        seen_cards = set()
        for card in existing_cards + contact_cards:
            if not isinstance(card,dict):
                continue
            normalized = {
                "contactName": str(card.get("contactName") or "").strip() or None,
                "phoneE164": _phone(card.get("phoneE164")) or None,
            }
            key = (normalized["contactName"],normalized["phoneE164"])
            if key not in seen_cards:
                seen_cards.add(key)
                merged_cards.append(normalized)
        evidence["event_ids"] = merged_ids
        evidence["text_excerpt"] = text[-2500:]
        evidence["contact_cards"] = merged_cards
        new_phone = prior.get("referred_phone") or referred_phone or None
        conn.execute(
            """UPDATE referral_detection
               SET referred_phone=?,evidence_json=?,note=?,updated_at=?
               WHERE id=?""",
            (
                new_phone,
                json.dumps(evidence,ensure_ascii=False),
                "同一转介绍联系人收到新增证据，已补充原记录；未重复创建待办或外发草稿。",
                now_str(),
                prior["id"],
            ),
        )
        contact_id = prior.get("contact_id")
        if contact_id and referred_phone:
            contact = conn.execute("SELECT * FROM contacts WHERE id=?",(contact_id,)).fetchone()
            if contact:
                before = dict(contact)
                phone_value = before.get("phone") or f"+{referred_phone}"
                whatsapp_value = before.get("whatsapp") or f"+{referred_phone}"
                role_value = before.get("role")
                role_class_value = before.get("role_class")
                if role_class == "procurement" and role_class_value not in {"procurement","technical"}:
                    role_value, role_class_value = role, role_class
                conn.execute(
                    "UPDATE contacts SET phone=?,whatsapp=?,role=?,role_class=? WHERE id=?",
                    (phone_value,whatsapp_value,role_value,role_class_value,contact_id),
                )
        return {
            "handled":True,"duplicate":True,"evidence_enriched":True,
            "status":prior.get("status"),"detection_id":prior["id"],
            "contact_id":prior.get("contact_id"),"task_id":prior.get("task_id"),
            "email_outbox_id":prior.get("email_outbox_id"),
            "referred_email":referred_email,"referred_phone":new_phone,
        }

    evidence_note = (
        f"Referral detected from {source_channel} event {source_event_id}; "
        f"evidence events={','.join(event_ids)}; explicit referral={explicit}; "
        f"referred email={referred_email or 'none'}; referred phone={referred_phone or 'none'}; "
        f"contact cards={len(contact_cards)}; customer domain={cdom or 'unknown'}."
    )
    detection_id = IdGen(conn,"referral_detection","REF").next()

    if not domain_match:
        conn.execute(
            """INSERT INTO referral_detection(
                 id,customer_id,source_channel,source_event_id,source_contact_id,source_inbound_id,
                 fingerprint,referred_name,referred_email,referred_phone,referred_role,confidence,domain_match,
                 explicit_referral,status,evidence_json,note,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,'needs_review',?,?,?,?)""",
            (
                detection_id,customer_id,source_channel,source_event_id,source_contact_id,source_inbound_id,
                fingerprint,name or None,referred_email or None,referred_phone or None,role,confidence,0,1,
                json.dumps({"event_ids":event_ids,"text_excerpt":text[-2500:],"contact_cards":contact_cards},ensure_ascii=False),
                "转介绍缺少可核验的同域企业邮箱或邮箱域名不一致，未自动创建联系人。",now_str(),now_str(),
            ),
        )
        return {"handled":True,"status":"needs_review","detection_id":detection_id,"confidence":confidence,
                "referred_phone":referred_phone or None}

    contact, created = _create_or_update_contact(
        conn,customer,source_contact_id,name,referred_email,role,role_class,confidence,evidence_note,
        phone_e164=referred_phone,
    )
    task_id = _task(conn,customer_id,source_event_id,review_task_id,contact,evidence_note)
    # Do not draft inline. The General
    # Task Worker owns referral copy generation through the real Provider so a
    # slow/capacity-limited Provider cannot block inbound synchronization.
    outbox_id = None
    draft_status = "queued_provider"
    status = "auto_applied_no_draft"
    detection_note = (
        "高置信客户转介绍已自动落库；已创建 referral_followup Task，等待 General Worker "
        "调用真实 AI Provider。Provider 失败不会生成固定模板；任何外发仍需人工审批。"
    )
    conn.execute(
        """INSERT INTO referral_detection(
             id,customer_id,source_channel,source_event_id,source_contact_id,source_inbound_id,
             fingerprint,referred_name,referred_email,referred_phone,referred_role,confidence,domain_match,
             explicit_referral,status,contact_id,task_id,email_outbox_id,evidence_json,note,created_at,updated_at
           ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            detection_id,customer_id,source_channel,source_event_id,source_contact_id,source_inbound_id,
            fingerprint,contact.get("name"),referred_email,referred_phone or None,role,confidence,1,1,status,
            contact["id"],task_id,outbox_id,
            json.dumps({"event_ids":event_ids,"text_excerpt":text[-2500:],"contact_cards":contact_cards},ensure_ascii=False),
            detection_note,now_str(),now_str(),
        ),
    )
    if source_channel=="email" and source_inbound_id:
        conn.execute(
            """UPDATE email_inbound SET ai_ignored_at=COALESCE(ai_ignored_at,?),
                   ai_ignored_reason=COALESCE(ai_ignored_reason,'referral_auto_followup'),
                   ai_ignored_by=COALESCE(ai_ignored_by,'system')
               WHERE id=?""",
            (now_str(),source_inbound_id),
        )
    SV.log_change(
        conn,"referral_detection",detection_id,"status",None,status,
        reason=f"自动识别客户转介绍；联系人 {contact['id']}；待办 {task_id}；草稿 {outbox_id or 'none'}",
        actor="system",
    )
    return {
        "handled":True,"status":status,"detection_id":detection_id,"confidence":confidence,
        "contact_id":contact["id"],"contact_created":created,"task_id":task_id,
        "email_outbox_id":outbox_id,"referred_email":referred_email,
        "referred_phone":referred_phone or None,
        "draft_status":draft_status,
        "draft_block_reason":None,
        "approval_budget":None,
    }
