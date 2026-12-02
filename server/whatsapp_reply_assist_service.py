"""Read-only AI assistance for verified inbound WhatsApp replies.

This module may analyze and suggest text. It never approves, schedules, or sends a
WhatsApp message. Turning a suggestion into whatsapp_outbox is an explicit human UI action
and still enters the normal awaiting_approval gate.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from db import IdGen, now_str
import email_ai_provider as AIP
import email_ai_service as EAIS
import luoke_business_context as LBC
import notification_service as NS
import opportunity_handoff_service as OHS


class WhatsAppReplyAssistError(RuntimeError):
    pass


def _digits(value: Any) -> str:
    return re.sub(r"\D", "", str(value or ""))


def _loads(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(x) for x in value]
    try:
        parsed = json.loads(str(value or "[]"))
        return [str(x) for x in parsed] if isinstance(parsed, list) else []
    except Exception:
        return []


def _decode(row: Any) -> dict[str, Any] | None:
    if not row:
        return None
    d = dict(row)
    d["risk_flags"] = _loads(d.get("risk_flags_json"))
    try:
        d["provider_payload"] = json.loads(d.get("provider_payload_json") or "{}")
    except Exception:
        d["provider_payload"] = {}
    return d


def get_assist(conn, event_id: str) -> dict[str, Any] | None:
    return _decode(conn.execute(
        "SELECT * FROM whatsapp_reply_assist WHERE event_id=?", (event_id,)
    ).fetchone())


def build_context(conn, event_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    row = conn.execute(
        """SELECT e.*,c.name customer_name,c.country,c.customer_type,c.status customer_status,
                  c.excluded,c.merged_into,c.profile_md,c.tz customer_tz,
                  ct.name contact_name,ct.role contact_role,ct.whatsapp contact_whatsapp,
                  ct.phone contact_phone,ct.is_do_not_send contact_do_not_send
           FROM events e
           JOIN customers c ON c.id=e.customer_id
           LEFT JOIN contacts ct ON ct.id=e.contact_id
           WHERE e.id=?""",
        (event_id,),
    ).fetchone()
    if not row:
        raise WhatsAppReplyAssistError(f"event {event_id} not found")
    event = dict(row)
    if event.get("channel") != "whatsapp" or event.get("direction") != "in" or event.get("event_type") != "客户回复":
        raise WhatsAppReplyAssistError("only verified inbound WhatsApp customer replies can be assisted")
    reply_at = str(event.get("occurred_at_bj") or "").strip()
    if reply_at:
        newer = conn.execute(
            """SELECT id,occurred_at_bj FROM events
               WHERE customer_id=? AND direction='in' AND event_type='客户回复' AND id<>?
                 AND COALESCE(occurred_at_bj,'')>? ORDER BY occurred_at_bj ASC,id ASC LIMIT 1""",
            (event["customer_id"], event["id"], reply_at),
        ).fetchone()
        if newer:
            raise WhatsAppReplyAssistError(
                f"reply context is stale; newer customer reply exists: {newer['id']}"
            )

    staged = conn.execute(
        """SELECT * FROM whatsapp_inbound WHERE event_id=? AND match_status='imported'
           ORDER BY updated_at DESC,id DESC LIMIT 1""",
        (event_id,),
    ).fetchone()
    staged_d = dict(staged) if staged else None
    contact_id = event.get("contact_id") or (staged_d or {}).get("contact_id")
    contact = None
    if contact_id:
        hit = conn.execute(
            "SELECT * FROM contacts WHERE id=? AND customer_id=?", (contact_id, event["customer_id"])
        ).fetchone()
        contact = dict(hit) if hit else None

    products = EAIS._allowed_products(conn)
    context = {
        "inbound": {
            "event_id": event["id"],
            "message_key": (staged_d or {}).get("message_key") or event.get("message_id"),
            "body_text": event.get("body") or "",
            "received_at_bj": event.get("occurred_at_bj"),
            "received_at_local": event.get("occurred_at_local"),
            "phone_e164": (staged_d or {}).get("phone_e164") or _digits((contact or {}).get("whatsapp")),
        },
        "customer": {
            "id": event["customer_id"],
            "name": event.get("customer_name"),
            "country": event.get("country"),
            "customer_type": event.get("customer_type"),
            "status": event.get("customer_status"),
            "profile": str(event.get("profile_md") or "")[:12000],
        },
        "contact": {
            "id": contact_id,
            "name": (contact or {}).get("name") or event.get("contact_name"),
            "role": (contact or {}).get("role") or event.get("contact_role"),
            "whatsapp": (contact or {}).get("whatsapp") or event.get("contact_whatsapp"),
            "phone": (contact or {}).get("phone") or event.get("contact_phone"),
        },
        "business_state": EAIS._business_state(conn, event["customer_id"]),
        "recent_history": EAIS._recent_history(conn, event["customer_id"], event["id"]),
        "luoke_business_context": LBC.provider_context(conn, technical=True),
        "allowed_products": [{
            "code": p.get("code"), "name": p.get("name"), "cas": p.get("cas"),
            "category": p.get("category"), "applications": p.get("applications"),
            "aliases": EAIS._aliases(p.get("aliases")), "source": p.get("source"),
        } for p in products],
        "constraints": {
            "channel": "whatsapp",
            "rules": [
                "Return assistance only; never claim a WhatsApp message was sent.",
                "Never invent prices, specifications, certifications, stock, lead time or test results.",
                "Only recommend products from allowed_products.",
                "If pricing is requested, say pricing must be checked from current approved quote sources.",
                "Do not claim direct equivalence or 100% replacement without verified evidence.",
                "Use the inbound message first, then recent history, customer/contact profile and business state.",
                "Suggested WhatsApp message should be concise professional English and require human approval.",
                "Do not append a signature unless the conversation context clearly requires one.",
            ],
        },
    }
    return event, context


def _input_hash(context: dict[str, Any]) -> str:
    raw = json.dumps(
        {"prompt_version": AIP.WHATSAPP_REPLY_PROMPT_VERSION, "context": context},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _normalize(conn, event: dict[str, Any], context: dict[str, Any], raw: dict[str, Any]) -> dict[str, Any]:
    risks = [str(x).strip() for x in raw.get("risk_flags") or [] if str(x).strip()]
    message = str(raw.get("suggested_message") or "").strip()[:4096]
    if not message:
        risks.append("missing_suggested_message")
    if message and EAIS._PRICE_RE.search(message):
        risks.append("price_claim_in_suggested_message")
    if message and EAIS._UNSUPPORTED_CLAIM_RE.search(message):
        risks.append("unsupported_claim_in_suggested_message")
    if message:
        policy_catalog = (
            ((context.get("luoke_business_context") or {}).get("product_policy") or {})
            .get("sellable_product_catalog") or []
        )
        risks.extend(
            LBC.validate_customer_facing_text(
                message,
                task_allowed_products=context.get("allowed_products") or [],
                sellable_products=policy_catalog,
            )
        )

    customer = conn.execute(
        "SELECT excluded,merged_into,status FROM customers WHERE id=?", (event["customer_id"],)
    ).fetchone()
    if not customer or customer["excluded"] or customer["merged_into"] or customer["status"] in {
        "暂停", "无效联系人", "不再开发",
    }:
        risks.append("customer_not_sendable")

    contact_id = event.get("contact_id")
    staged = conn.execute(
        "SELECT contact_id,phone_e164 FROM whatsapp_inbound WHERE event_id=? AND match_status='imported' ORDER BY updated_at DESC LIMIT 1",
        (event["id"],),
    ).fetchone()
    if not contact_id and staged:
        contact_id = staged["contact_id"]
    contact = conn.execute(
        "SELECT whatsapp,phone,is_do_not_send FROM contacts WHERE id=? AND customer_id=?",
        (contact_id, event["customer_id"]),
    ).fetchone() if contact_id else None
    if not contact:
        risks.append("missing_whatsapp_contact")
    else:
        if contact["is_do_not_send"]:
            risks.append("contact_do_not_send")
        wa = _digits(contact["whatsapp"])
        source_phone = _digits(staged["phone_e164"] if staged else "")
        if not wa:
            risks.append("missing_contact_whatsapp")
        if source_phone and wa and source_phone != wa:
            risks.append("whatsapp_identity_mismatch")

    try:
        confidence = float(raw.get("confidence")) if raw.get("confidence") is not None else None
    except (TypeError, ValueError):
        confidence = None
    if confidence is not None:
        confidence = max(0.0, min(1.0, confidence))

    return {
        "summary": str(raw.get("summary") or "").strip()[:3000],
        "suggested_next_step": str(raw.get("suggested_next_step") or "").strip()[:3000],
        "suggested_message": message,
        "risk_flags": list(dict.fromkeys(risks)),
        "confidence": confidence,
    }


def analyze_event(conn, event_id: str) -> dict[str, Any]:
    event, context = build_context(conn, event_id)
    ihash = _input_hash(context)
    existing = get_assist(conn, event_id)
    if existing and existing.get("status") in {"analyzed", "needs_review"} and existing.get("input_hash") == ihash:
        existing["reused"] = True
        existing["input_stale"] = False
        existing["opportunity_handoff"] = OHS.process_whatsapp_assist(conn, event_id)
        return existing

    now = now_str()
    aid = existing.get("id") if existing else IdGen(conn, "whatsapp_reply_assist", "WRA").next()
    if conn.in_transaction:
        conn.commit()
    try:
        raw = AIP.generate_whatsapp_reply(context)
        normalized = _normalize(conn, event, context, raw)
        NS.resolve_notification(conn, f"whatsapp-reply-ai:{event_id}")
    except AIP.ProviderQuotaError:
        raise
    except AIP.EmailAIError as exc:
        if existing:
            conn.execute(
                """UPDATE whatsapp_reply_assist SET provider=?,model=?,prompt_version=?,input_hash=?,
                   status='failed',error=?,updated_at=?,analyzed_at=? WHERE id=?""",
                (AIP.current_mode(), AIP.current_model(), AIP.WHATSAPP_REPLY_PROMPT_VERSION, ihash, str(exc), now, now, aid),
            )
        else:
            conn.execute(
                """INSERT INTO whatsapp_reply_assist
                   (id,event_id,customer_id,contact_id,provider,model,prompt_version,input_hash,status,
                    risk_flags_json,error,created_at,updated_at,analyzed_at)
                   VALUES(?,?,?,?,?,?,?,?,?,'[]',?,?,?,?)""",
                (aid, event_id, event["customer_id"], event.get("contact_id"), AIP.current_mode(), AIP.current_model(),
                 AIP.WHATSAPP_REPLY_PROMPT_VERSION, ihash, "failed", str(exc), now, now, now),
            )
        NS.upsert_notification(
            conn,
            dedupe_key=f"whatsapp-reply-ai:{event_id}",
            kind="agent_ai_failure",
            severity="error",
            title="AI WhatsApp 回复生成失败",
            body=(
                f"客户：{event.get('customer_name') or event.get('customer_id')}；"
                f"事件：{event_id}；Provider：{AIP.current_mode()}；{exc}。"
                "系统未创建新的 WhatsApp 发送草稿。"
            ),
            customer_id=event.get("customer_id"),
        )
        raise WhatsAppReplyAssistError(str(exc)) from exc

    status = "needs_review" if normalized["risk_flags"] else "analyzed"
    payload = json.dumps(raw, ensure_ascii=False)
    risks = json.dumps(normalized["risk_flags"], ensure_ascii=False)
    values = (
        AIP.current_mode(), AIP.current_model(), AIP.WHATSAPP_REPLY_PROMPT_VERSION, ihash, status,
        normalized["summary"], normalized["suggested_next_step"], normalized["suggested_message"],
        risks, normalized["confidence"], payload, None, now, now,
    )
    if existing:
        conn.execute(
            """UPDATE whatsapp_reply_assist SET provider=?,model=?,prompt_version=?,input_hash=?,status=?,
               summary=?,suggested_next_step=?,suggested_message=?,risk_flags_json=?,confidence=?,
               provider_payload_json=?,error=?,updated_at=?,analyzed_at=? WHERE id=?""",
            values + (aid,),
        )
    else:
        conn.execute(
            """INSERT INTO whatsapp_reply_assist
               (id,event_id,customer_id,contact_id,provider,model,prompt_version,input_hash,status,
                summary,suggested_next_step,suggested_message,risk_flags_json,confidence,provider_payload_json,
                error,created_at,updated_at,analyzed_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (aid, event_id, event["customer_id"], event.get("contact_id")) + values[:-2] + (now, now, now),
        )
    result = get_assist(conn, event_id)
    result["reused"] = False
    result["input_stale"] = False
    result["opportunity_handoff"] = OHS.process_whatsapp_assist(conn, event_id)
    return result
