"""Approval-gated customer-facing drafts for P1-03 Opportunity Tasks."""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

import agent_work_service as AWS
import approval_budget_service as ABS
import email_ai_provider as AIP
import email_ai_service as EAIS
import email_bounce_service as EBS
import email_followup_service as EFS
import luoke_business_context as LBC
import notification_service as NS
import opportunity_service as OPS
import task_rule_policy as TRP


OPPORTUNITY_COMMUNICATION_TYPES = frozenset({
    "opportunity_clarify_need",
    "opportunity_follow_quote_sample",
    "opportunity_trial_feedback",
    "opportunity_resolve_terms",
    "opportunity_contact_followup",
})

_OBJECTIVES = {
    "opportunity_clarify_need": "clarify_need",
    "opportunity_follow_quote_sample": "follow_quote_sample",
    "opportunity_trial_feedback": "collect_trial_feedback",
    "opportunity_resolve_terms": "resolve_terms",
    "opportunity_contact_followup": "no_reply_followup",
}

_CONTACT_RE = re.compile(r"^communication_contact_id=([^\n]+)$", re.M)


def _policy(task: dict) -> dict:
    snap = TRP.policy_snapshot(task.get("policy_json"))
    return (snap.get("policy") or {}) if snap.get("valid") else {}


def _preferred_contact_id(task: dict) -> str | None:
    m = _CONTACT_RE.search(str(task.get("note") or ""))
    token = m.group(1).strip() if m else ""
    return token or None


def _opportunity_products(conn, opp: dict) -> list[dict]:
    codes = [str(x).strip() for x in opp.get("product_codes") or [] if str(x).strip()]
    if not codes:
        return []
    allowed = EAIS._allowed_products(conn)
    wanted = {x.upper() for x in codes}
    return [p for p in allowed if str(p.get("code") or "").upper() in wanted]


def _context_hash(context: dict, prompt_version: str) -> str:
    raw = json.dumps(
        {"prompt_version": prompt_version, "context": context},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _wa_contact(conn, task: dict) -> tuple[dict | None, dict | None]:
    preferred = _preferred_contact_id(task)
    selection = EBS.select_accepted_whatsapp_candidate(conn, task["customer_id"])
    contacts = []
    if preferred:
        row = conn.execute(
            "SELECT * FROM contacts WHERE id=? AND customer_id=?",
            (preferred, task["customer_id"]),
        ).fetchone()
        if row:
            contacts.append(dict(row))
    selected = selection.get("contact")
    if selected and not any(x.get("id") == selected.get("id") for x in contacts):
        contacts.append(selected)
    for contact in contacts:
        evidence = EBS._accepted_whatsapp_evidence(
            conn, customer_id=task["customer_id"], contact=contact,
        )
        if evidence and not bool(contact.get("is_do_not_send")):
            return contact, evidence
    return None, None


def _wa_context(conn, task: dict, opp: dict, customer: dict, contact: dict, evidence: dict) -> dict:
    allowed = _opportunity_products(conn, opp)
    history = EAIS._recent_history(conn, task["customer_id"], None)
    objective = _OBJECTIVES.get(str(task.get("task_type") or ""), "follow_up")
    return {
        "task": {
            "id": task["id"], "task_type": task.get("task_type"),
            "action": task.get("action"), "note": str(task.get("note") or "")[:5000],
        },
        "opportunity": {
            "id": opp["id"], "stage": opp.get("stage"), "action": objective,
            "title": opp.get("title"), "product_codes": opp.get("product_codes") or [],
            "application": opp.get("application"),
            "demand_summary": opp.get("demand_summary"),
            "commercial_context": opp.get("commercial_context"),
        },
        "customer": {
            "id": customer["id"], "name": customer.get("name"),
            "country": customer.get("country"), "customer_type": customer.get("customer_type"),
            "profile_excerpt": str(customer.get("profile_md") or "")[:5000],
        },
        "contact": {
            "id": contact["id"], "name": contact.get("name"), "role": contact.get("role"),
            "role_class": contact.get("role_class"), "whatsapp": contact.get("whatsapp"),
        },
        "accepted_whatsapp_evidence": evidence,
        "recent_history": history,
        "allowed_products": [{
            "code": p.get("code"), "name": p.get("name"), "cas": p.get("cas"),
            "category": p.get("category"), "applications": p.get("applications"),
            "aliases": EAIS._aliases(p.get("aliases")), "source": p.get("source"),
        } for p in allowed],
        "luoke_business_context": LBC.provider_context(conn, technical=bool(allowed)),
        "constraints": {
            "channel": "whatsapp",
            "rules": [
                "Advance only the structured opportunity objective; do not reset the conversation.",
                "Use only facts in recent_history/opportunity/customer/contact context.",
                "Never invent price, MOQ, stock, lead time, sample status, test result, payment term, Incoterm or availability.",
                "For follow_quote_sample, only ask for feedback and purchasing plans; do not repeat old prices, imply they are still valid, or invent any validity period. Order-ready or explicit validity requests need fresh supplier verification first.",
                "Prioritize allowed_products, but treat it as relevance ranking, not a hard SKU blacklist. "
                "Other genuine active Lanjing catalogue grades may be introduced as tentative supply examples, "
                "never as confirmed buyer requests, agreed quotation lines or proven formulation fit.",
                "Human approval is mandatory; never claim this message was sent.",
            ],
        },
    }


def _generate_whatsapp(conn, task: dict, opp: dict, customer: dict) -> dict:
    active = conn.execute(
        """SELECT * FROM whatsapp_outbox WHERE task_id=? AND status NOT IN ('sent','cancelled')
           ORDER BY updated_at DESC,id DESC LIMIT 1""", (task["id"],)
    ).fetchone()
    if active:
        return {"status":"generated","channel":"whatsapp","outbox_id":active["id"],"created_draft":False}
    contact, evidence = _wa_contact(conn, task)
    if not contact:
        return {"status":"blocked","channel":"whatsapp","outbox_id":None,"created_draft":False,"block_reason":"no_accepted_whatsapp_contact","requires_human":False}
    approval_budget = ABS.check(conn, "whatsapp",customer_id=task["customer_id"])
    if not approval_budget.get("allowed"):
        return {
            "status":"approval_cap_reached", "channel":"whatsapp",
            "outbox_id":None, "created_draft":False,
            "block_reason":"approval_cap_reached",
            "approval_budget":approval_budget,
        }
    context = _wa_context(conn, task, opp, customer, contact, evidence)
    context_hash = _context_hash(context, AIP.OPPORTUNITY_WHATSAPP_PROMPT_VERSION)
    provider = AIP.provider_status()
    if not provider.get("configured"):
        reason = "AI Provider 未配置，不能生成 Opportunity WhatsApp 草稿"
        NS.upsert_notification(
            conn, dedupe_key=f"opportunity-wa-ai:{task['id']}", kind="agent_ai_failure",
            severity="error", title="AI Opportunity WhatsApp 生成失败",
            body=f"商机：{opp['id']}；待办：{task['id']}；{reason}。系统未创建发送草稿。",
            customer_id=task["customer_id"],
        )
        return {"status":"failed","failure_kind":"provider_error","block_reason":reason,"channel":"whatsapp","outbox_id":None,"created_draft":False,"provider_failure_persisted":True}
    if conn.in_transaction:
        conn.commit()
    try:
        raw = AIP.generate_opportunity_whatsapp(context)
        NS.resolve_notification(conn, f"opportunity-wa-ai:{task['id']}")
    except AIP.ProviderQuotaError:
        raise
    except AIP.EmailAIError as exc:
        NS.upsert_notification(
            conn, dedupe_key=f"opportunity-wa-ai:{task['id']}", kind="agent_ai_failure",
            severity="error", title="AI Opportunity WhatsApp 生成失败",
            body=f"商机：{opp['id']}；待办：{task['id']}；Provider：{AIP.current_mode()}；{exc}。系统未创建发送草稿。",
            customer_id=task["customer_id"],
        )
        return {"status":"failed","failure_kind":"provider_error","block_reason":str(exc),"channel":"whatsapp","outbox_id":None,"created_draft":False,"provider_failure_persisted":True}

    provider_advisories = [str(x).strip() for x in raw.get("risk_flags") or [] if str(x).strip()]
    risks: list[str] = []
    message = str(raw.get("suggested_message") or "").strip()[:4096]
    if not message:
        risks.append("missing_suggested_message")
    if message and EAIS._PRICE_RE.search(message):
        risks.append("price_claim_in_opportunity_whatsapp")
    if message and EAIS._UNSUPPORTED_CLAIM_RE.search(message):
        risks.append("unsupported_claim_in_opportunity_whatsapp")
    allowed = context.get("allowed_products") or []
    policy_catalog = ((context.get("luoke_business_context") or {}).get("product_policy") or {}).get("sellable_product_catalog") or []
    risks.extend(LBC.validate_customer_facing_text(message, task_allowed_products=allowed, sellable_products=policy_catalog))
    try:
        confidence = float(raw.get("confidence") or 0)
    except (TypeError, ValueError):
        confidence = 0.0
    if confidence < 0.60:
        provider_advisories.append(f"opportunity_whatsapp_confidence_low:{confidence:.2f}")
    risks = list(dict.fromkeys(risks))
    if risks:
        return {
            "status":"needs_review","channel":"whatsapp","outbox_id":None,
            "created_draft":False,"requires_human":True,
            "block_reason":"；".join(risks),"risk_flags":risks,
        }
    ai_draft = {
        "message": message,
        "provider": provider,
        "prompt_version": AIP.OPPORTUNITY_WHATSAPP_PROMPT_VERSION,
        "context_hash": context_hash,
        "metadata": {
            "summary": raw.get("summary"), "suggested_next_step": raw.get("suggested_next_step"),
            "confidence": confidence, "risk_flags": [],
            "opportunity_id": opp["id"], "opportunity_stage": opp.get("stage"),
            "objective": (context.get("opportunity") or {}).get("action"),
        },
        "audit_reason": f"P1-03 Opportunity {opp['id']} 使用真实 AI Provider 生成阶段 WhatsApp 待审批草稿；未批准、未发送",
    }
    created = AWS._create_wa_draft(
        conn, customer, contact, task["id"], f"opportunity:{opp['id']}",
        str(opp.get("stage") or ""), ai_draft, actor="opportunity_worker",
    )
    if created.get("outbox_id"):
        return {"status":"generated","channel":"whatsapp","outbox_id":created["outbox_id"],"created_draft":bool(created.get("created")),"contact_id":contact["id"]}
    return {
        "status":"blocked","channel":"whatsapp","outbox_id":None,"created_draft":False,
        "block_reason":created.get("blocked") or "whatsapp_draft_blocked",
        "approval_budget":created.get("approval_budget"),
    }


def generate_for_task(conn, task_id: str) -> dict:
    row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not row:
        return {"status":"blocked","block_reason":"task_not_found","outbox_id":None,"created_draft":False}
    task = dict(row)
    if str(task.get("task_type") or "") not in OPPORTUNITY_COMMUNICATION_TYPES:
        return {"status":"blocked","block_reason":"not_opportunity_communication_task","outbox_id":None,"created_draft":False}
    if not task.get("opportunity_id"):
        return {"status":"blocked","block_reason":"missing_opportunity_id","outbox_id":None,"created_draft":False,"requires_human":True}
    opp = OPS.get_opportunity(conn, task["opportunity_id"])
    customer_row = conn.execute("SELECT * FROM customers WHERE id=?", (task["customer_id"],)).fetchone()
    if not customer_row:
        return {"status":"blocked","block_reason":"customer_not_found","outbox_id":None,"created_draft":False}
    customer = dict(customer_row)
    channel = str(_policy(task).get("channel") or "").lower()
    preferred = _preferred_contact_id(task)
    if channel == "email":
        try:
            result = EFS.generate_for_task(conn, task_id, create_draft=True, preferred_contact_id=preferred)
        except EFS.EmailFollowupError as exc:
            return {"status":"failed","failure_kind":"provider_error","block_reason":str(exc),"channel":"email","outbox_id":None,"created_draft":False,"provider_failure_persisted":True}
        result["channel"] = "email"
        return result
    if channel == "whatsapp":
        return _generate_whatsapp(conn, task, opp, customer)
    return {"status":"blocked","block_reason":f"unsupported_opportunity_channel:{channel or 'missing'}","channel":channel or None,"outbox_id":None,"created_draft":False,"requires_human":True}
