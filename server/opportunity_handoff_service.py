"""DA-06: conservative inbound-reply handoff into CRM V3 opportunities.

The service consumes already-normalized email_reply_analysis rows.  It does not
call an AI provider and never approves, schedules, sends, quotes, or creates a
second worker.  Automatic handoff is intentionally narrow: the customer's raw
reply must literally contain a supported CRM product token plus an explicit
quote/price or sample request.
"""
from __future__ import annotations

import json
import os
import re
from typing import Any

from db import now_str
import luoke_business_context as LBC
import notification_service as NS
import opportunity_service as OPS
import services as SV


VERSION = "opportunity-handoff-v1"
ENABLED = os.getenv("CRM_OPPORTUNITY_HANDOFF_ENABLED", "0").strip().lower() in {
    "1", "true", "yes", "on",
}


def status() -> dict[str, Any]:
    return {
        "version": VERSION,
        "enabled": ENABLED,
        "modes": ["none", "suggest", "create"],
        "auto_create_boundary": "literal_supported_product_plus_quote_or_sample",
        "creates_outbound_drafts": False,
        "auto_approve": False,
        "auto_schedule": False,
        "auto_send": False,
    }


AUTO_ACTIONS = {"quote", "sample"}
SUGGEST_ACTIONS = {"tds", "sds", "coa", "technical", "availability", "referral"}
AUTO_INTENTS = {"询价", "索样"}
SUGGEST_INTENTS = {"要资料", "技术交流", "转介"}
_QUOTE_RE = re.compile(
    r"\b(?:quote|quotation|price|pricing|offer|cif|fob|exw)\b|询价|报价|价格",
    re.I,
)
_SAMPLE_RE = re.compile(r"\b(?:sample|trial\s+sample)\b|索样|样品|寄样", re.I)
_DOC_RE = re.compile(r"\b(?:tds|sds|msds|coa|data\s+sheet)\b|资料|技术资料", re.I)
_SUGGEST_MARKER = "【V3商机建议】"
_PRE_QUALIFIED_STAGES = {"new", "researching", "ready_to_contact", "contacted", "engaged"}


def _loads(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(x).strip() for x in value if str(x).strip()]
    if not value:
        return []
    try:
        parsed = json.loads(str(value))
    except Exception:
        return []
    return [str(x).strip() for x in parsed if str(x).strip()] if isinstance(parsed, list) else []


def _analysis_bundle(conn, inbound_id: str) -> tuple[dict, dict, dict | None]:
    row = conn.execute(
        """SELECT a.*,i.subject inbound_subject,i.body_text inbound_body,
                  i.customer_id inbound_customer_id,i.event_id inbound_event_id,
                  i.task_id inbound_task_id,c.name customer_name,c.source_primary,c.source_ref
           FROM email_reply_analysis a
           JOIN email_inbound i ON i.id=a.inbound_id
           JOIN customers c ON c.id=a.customer_id
           WHERE a.inbound_id=?""",
        (inbound_id,),
    ).fetchone()
    if not row:
        raise ValueError(f"analysis_not_found:{inbound_id}")
    analysis = dict(row)
    for key in (
        "requested_products_json", "unsupported_products_json",
        "requested_actions_json", "questions_json", "risk_flags_json",
    ):
        analysis[key[:-5]] = _loads(analysis.get(key))
    task = conn.execute(
        """SELECT * FROM tasks
           WHERE customer_id=? AND event_id=? AND task_type='reply_review'
           ORDER BY CASE status WHEN 'open' THEN 0 ELSE 1 END,updated_at DESC,id DESC
           LIMIT 1""",
        (analysis["customer_id"], analysis.get("event_id")),
    ).fetchone()
    return analysis, {
        "id": inbound_id,
        "customer_id": analysis["customer_id"],
        "event_id": analysis.get("event_id"),
        "subject": analysis.get("inbound_subject"),
        "body": analysis.get("inbound_body"),
    }, dict(task) if task else None


def _product_tokens(conn, code: str) -> list[str]:
    products = LBC.allowed_products(conn)
    item = next((x for x in products if str(x.get("code") or "").upper() == code.upper()), None)
    if not item:
        return [code]
    values = [item.get("code"), item.get("name"), *(item.get("aliases") or [])]
    out: list[str] = []
    for value in values:
        token = " ".join(str(value or "").split()).strip()
        if len(token) < 4:
            continue
        for variant in (token, token.replace("-", " "), token.replace(" ", "-")):
            if variant and variant.lower() not in {x.lower() for x in out}:
                out.append(variant)
    return out


def _literal_products(conn, requested_products: list[str], text: str) -> list[str]:
    low = " ".join(str(text or "").split()).lower()
    hits: list[str] = []
    for code in requested_products:
        if any(token.lower() in low for token in _product_tokens(conn, code)):
            hits.append(code)
    return hits


def _literal_catalog_products(conn, text: str) -> list[str]:
    low = " ".join(str(text or "").split()).lower()
    hits: list[str] = []
    for item in LBC.allowed_products(conn):
        code = str(item.get("code") or "").strip()
        if not code:
            continue
        if any(token.lower() in low for token in _product_tokens(conn, code)):
            hits.append(code)
    return hits


def _explicit_auto_actions(actions: list[str], text: str) -> list[str]:
    hits: list[str] = []
    if "quote" in actions and _QUOTE_RE.search(text):
        hits.append("quote")
    if "sample" in actions and _SAMPLE_RE.search(text):
        hits.append("sample")
    return hits


def _active_matching_opportunities(conn, customer_id: str, products: list[str]) -> list[dict]:
    rows = [
        OPS.get_opportunity(conn, r["id"])
        for r in conn.execute(
            """SELECT id FROM sales_opportunities
               WHERE customer_id=? AND stage NOT IN ('won','lost')
               ORDER BY updated_at DESC,id DESC""",
            (customer_id,),
        ).fetchall()
    ]
    wanted = set(products)
    return [x for x in rows if wanted.intersection(set(x.get("product_codes") or []))]


def _linked_opportunity_auto_signal(
    conn, task: dict | None, *, literal_products: list[str], explicit_auto: list[str],
    evidence: dict,
) -> dict[str, Any] | None:
    """Return a conservative upgrade signal for an already-linked early opportunity.

    The reply-review linkage is authoritative for project identity, but we still
    require literal product overlap before moving the stage. A different product
    may be a separate project and therefore remains a human suggestion.
    """
    if not task or not task.get("opportunity_id"):
        return None
    opp = OPS.get_opportunity(conn, task["opportunity_id"])
    if not literal_products or not explicit_auto:
        return {
            "mode": "none", "reason": "reply_task_already_linked",
            "opportunity_id": opp["id"], "task_id": task["id"],
            "evidence": evidence,
        }
    if opp.get("stage") not in _PRE_QUALIFIED_STAGES:
        return {
            "mode": "none", "reason": "reply_task_already_linked",
            "opportunity_id": opp["id"], "task_id": task["id"],
            "evidence": evidence,
        }
    existing_products = set(opp.get("product_codes") or [])
    literal_set = set(literal_products)
    if existing_products and not existing_products.intersection(literal_set):
        return {
            "mode": "suggest",
            "reason": "linked_opportunity_product_mismatch",
            "opportunity_id": opp["id"], "task_id": task["id"],
            "evidence": evidence,
        }
    return {
        "mode": "create",
        "reason": "explicit_product_and_commercial_request_on_linked_opportunity",
        "reuse_opportunity_id": opp["id"],
        "linked_opportunity_upgrade": True,
        "task_id": task["id"],
        "evidence": evidence,
    }


def _advance_linked_opportunity(
    conn, *, opportunity_id: str, task_id: str, evidence: dict,
    source_ref: str, actor: str,
) -> dict[str, Any]:
    opp = OPS.get_opportunity(conn, opportunity_id)
    if opp.get("stage") not in _PRE_QUALIFIED_STAGES:
        return {
            "opportunity_id": opportunity_id, "task_id": task_id,
            "opportunity_updated": False, "stage": opp.get("stage"),
        }
    literal_products = [str(x) for x in evidence.get("literal_products") or [] if str(x)]
    merged_products = list(opp.get("product_codes") or [])
    for code in literal_products:
        if code not in merged_products:
            merged_products.append(code)
    action_label = "报价" if "quote" in (evidence.get("explicit_auto_actions") or []) else "样品"
    values: dict[str, Any] = {
        "stage": "qualified",
        "product_codes": merged_products,
    }
    summary = str(opp.get("demand_summary") or "").strip()
    evidence_line = f"客户在 {source_ref} 中明确提出 {action_label} 请求：{', '.join(literal_products)}"
    if evidence_line not in summary:
        values["demand_summary"] = (summary + "\n" + evidence_line).strip()
    updated = OPS.update_opportunity(
        conn, opportunity_id, values,
        actor=actor,
        reason=(
            f"{VERSION}：已绑定商机收到客户原文明确产品+{action_label}请求；"
            "仅按可核验 literal evidence 从早期阶段推进到 qualified"
        ),
    )
    return {
        "opportunity_id": opportunity_id,
        "task_id": task_id,
        "opportunity_updated": True,
        "stage": updated.get("stage"),
        "product_codes": updated.get("product_codes") or [],
    }


def opportunity_signal(conn, inbound_id: str) -> dict[str, Any]:
    analysis, inbound, task = _analysis_bundle(conn, inbound_id)
    products = analysis.get("requested_products") or []
    unsupported = analysis.get("unsupported_products") or []
    actions = [x.lower() for x in analysis.get("requested_actions") or []]
    risks = analysis.get("risk_flags") or []
    intent = str(analysis.get("suggested_intent") or "")
    raw_text = f"{inbound.get('subject') or ''}\n{inbound.get('body') or ''}"
    literal_products = _literal_products(conn, products, raw_text)
    explicit_auto = _explicit_auto_actions(actions, raw_text)
    confidence = analysis.get("confidence")
    try:
        confidence_value = float(confidence) if confidence is not None else 0.0
    except (TypeError, ValueError):
        confidence_value = 0.0

    evidence = {
        "products": products,
        "literal_products": literal_products,
        "actions": actions,
        "explicit_auto_actions": explicit_auto,
        "intent": intent,
        "confidence": confidence_value,
        "status": analysis.get("status"),
        "risk_flags": risks,
        "unsupported_products": unsupported,
    }
    linked = _linked_opportunity_auto_signal(
        conn, task,
        literal_products=literal_products if (
            analysis.get("status") == "analyzed" and not risks and not unsupported
            and confidence_value >= 0.75
        ) else [],
        explicit_auto=explicit_auto if (
            analysis.get("status") == "analyzed" and not risks and not unsupported
            and confidence_value >= 0.75
        ) else [],
        evidence=evidence,
    )
    if linked is not None:
        return linked
    business_signal = bool(products or actions or intent in AUTO_INTENTS | SUGGEST_INTENTS)
    if not business_signal:
        return {"mode": "none", "reason": "no_business_signal", "evidence": evidence}

    if (
        analysis.get("status") != "analyzed"
        or risks
        or unsupported
        or confidence_value < 0.75
    ):
        return {
            "mode": "suggest",
            "reason": "analysis_not_safe_for_auto_handoff",
            "evidence": evidence,
        }

    if literal_products and explicit_auto and (
        intent in AUTO_INTENTS or bool(AUTO_ACTIONS.intersection(actions))
    ):
        matches = _active_matching_opportunities(
            conn, analysis["customer_id"], literal_products
        )
        if len(matches) > 1:
            return {
                "mode": "suggest",
                "reason": "multiple_matching_opportunities",
                "candidate_opportunity_ids": [x["id"] for x in matches],
                "evidence": evidence,
            }
        return {
            "mode": "create",
            "reason": "explicit_product_and_commercial_request",
            "reuse_opportunity_id": matches[0]["id"] if matches else None,
            "evidence": evidence,
        }

    if (
        products
        or SUGGEST_ACTIONS.intersection(actions)
        or intent in AUTO_INTENTS | SUGGEST_INTENTS
    ):
        return {
            "mode": "suggest",
            "reason": "business_interest_requires_confirmation",
            "evidence": evidence,
        }
    return {"mode": "none", "reason": "weak_signal", "evidence": evidence}


def whatsapp_opportunity_signal(conn, event_id: str) -> dict[str, Any]:
    row = conn.execute(
        """SELECT a.*,e.body,e.customer_id,e.contact_id,c.name customer_name,
                  c.source_primary,c.source_ref
           FROM whatsapp_reply_assist a
           JOIN events e ON e.id=a.event_id
           JOIN customers c ON c.id=a.customer_id
           WHERE a.event_id=? AND e.channel='whatsapp'
             AND e.direction='in' AND e.event_type='客户回复'""",
        (event_id,),
    ).fetchone()
    if not row:
        raise ValueError(f"whatsapp_assist_not_found:{event_id}")
    assist = dict(row)
    assist["risk_flags"] = _loads(assist.get("risk_flags_json"))
    task_row = conn.execute(
        """SELECT * FROM tasks
           WHERE customer_id=? AND event_id=? AND task_type='reply_review'
           ORDER BY CASE status WHEN 'open' THEN 0 ELSE 1 END,updated_at DESC,id DESC
           LIMIT 1""",
        (assist["customer_id"], event_id),
    ).fetchone()
    task = dict(task_row) if task_row else None
    raw_text = str(assist.get("body") or "")
    products = _literal_catalog_products(conn, raw_text)
    actions: list[str] = []
    if _QUOTE_RE.search(raw_text):
        actions.append("quote")
    if _SAMPLE_RE.search(raw_text):
        actions.append("sample")
    doc_request = bool(_DOC_RE.search(raw_text))
    try:
        confidence = float(assist.get("confidence")) if assist.get("confidence") is not None else 0.0
    except (TypeError, ValueError):
        confidence = 0.0
    evidence = {
        "products": products,
        "literal_products": products,
        "actions": actions,
        "explicit_auto_actions": actions,
        "document_request": doc_request,
        "confidence": confidence,
        "status": assist.get("status"),
        "risk_flags": assist["risk_flags"],
    }
    linked = _linked_opportunity_auto_signal(
        conn, task,
        literal_products=products if (
            assist.get("status") == "analyzed" and not assist["risk_flags"]
            and confidence >= 0.75
        ) else [],
        explicit_auto=actions if (
            assist.get("status") == "analyzed" and not assist["risk_flags"]
            and confidence >= 0.75
        ) else [],
        evidence=evidence,
    )
    if linked is not None:
        return linked
    if not products and not actions and not doc_request:
        return {"mode": "none", "reason": "no_business_signal", "evidence": evidence}
    if assist.get("status") != "analyzed" or assist["risk_flags"] or confidence < 0.75:
        return {
            "mode": "suggest",
            "reason": "analysis_not_safe_for_auto_handoff",
            "evidence": evidence,
        }
    if products and actions:
        matches = _active_matching_opportunities(conn, assist["customer_id"], products)
        if len(matches) > 1:
            return {
                "mode": "suggest",
                "reason": "multiple_matching_opportunities",
                "candidate_opportunity_ids": [x["id"] for x in matches],
                "evidence": evidence,
            }
        return {
            "mode": "create",
            "reason": "explicit_product_and_commercial_request",
            "reuse_opportunity_id": matches[0]["id"] if matches else None,
            "evidence": evidence,
        }
    return {
        "mode": "suggest",
        "reason": "business_interest_requires_confirmation",
        "evidence": evidence,
    }


def _source_candidate_id(conn, analysis: dict) -> str | None:
    if analysis.get("source_primary") != "Prospect Discovery":
        return None
    candidate_id = str(analysis.get("source_ref") or "").strip()
    if not candidate_id:
        return None
    row = conn.execute(
        "SELECT crm_customer_id FROM prospect_candidates WHERE id=?",
        (candidate_id,),
    ).fetchone()
    if row and row["crm_customer_id"] == analysis["customer_id"]:
        return candidate_id
    return None


def _append_suggestion(conn, task: dict | None, signal: dict, inbound_id: str) -> str | None:
    evidence = signal.get("evidence") or {}
    products = ", ".join(evidence.get("literal_products") or evidence.get("products") or []) or "-"
    actions = ", ".join(evidence.get("actions") or []) or "-"
    message = (
        f"{_SUGGEST_MARKER} {now_str()}：检测到潜在业务需求，需人工确认是否建立/归入 V3 商机；"
        f"产品={products}；动作={actions}；原因={signal.get('reason')}；inbound={inbound_id}。"
    )
    if task and _SUGGEST_MARKER not in str(task.get("note") or ""):
        old_note = str(task.get("note") or "").rstrip()
        conn.execute(
            "UPDATE tasks SET note=?,updated_at=? WHERE id=?",
            ((old_note + "\n" + message).strip(), now_str(), task["id"]),
        )
        SV.log_change(
            conn, "tasks", task["id"], "note", old_note, (old_note + "\n" + message).strip(),
            reason="DA-06 V3 Handoff：存在商机信号但不足以自动创建", actor="opportunity_handoff",
        )
    notice = NS.upsert_notification(
        conn,
        dedupe_key=f"opportunity-handoff:{inbound_id}",
        kind="opportunity_handoff",
        severity="info",
        title="客户回复可能形成新商机",
        body=message,
        customer_id=(task or {}).get("customer_id"),
    )
    return notice.get("id")


def process_analysis(conn, inbound_id: str) -> dict[str, Any]:
    """Apply the three-state signal with savepoint-backed, idempotent mutation."""
    if not ENABLED:
        return {
            **status(),
            "mode": "none",
            "reason": "handoff_disabled",
            "mutated": False,
            "inbound_id": inbound_id,
        }
    conn.execute("SAVEPOINT opportunity_handoff")
    try:
        analysis, _inbound, task = _analysis_bundle(conn, inbound_id)
        signal = opportunity_signal(conn, inbound_id)
        mode = signal["mode"]
        if mode == "none":
            conn.execute("RELEASE SAVEPOINT opportunity_handoff")
            return {"version": VERSION, **signal, "mutated": False}

        if mode == "suggest":
            notification_id = _append_suggestion(conn, task, signal, inbound_id)
            conn.execute("RELEASE SAVEPOINT opportunity_handoff")
            return {
                "version": VERSION, **signal, "mutated": bool(notification_id),
                "notification_id": notification_id,
            }

        if not task or task.get("status") != "open":
            signal = {
                **signal, "mode": "suggest",
                "reason": "reply_review_task_missing_or_closed",
            }
            notification_id = _append_suggestion(conn, task, signal, inbound_id)
            conn.execute("RELEASE SAVEPOINT opportunity_handoff")
            return {
                "version": VERSION, **signal, "mutated": bool(notification_id),
                "notification_id": notification_id,
            }

        current = conn.execute(
            "SELECT opportunity_id FROM tasks WHERE id=?", (task["id"],)
        ).fetchone()
        if current and current["opportunity_id"]:
            linked_id = current["opportunity_id"]
            if (
                mode == "create"
                and signal.get("linked_opportunity_upgrade")
                and signal.get("reuse_opportunity_id") == linked_id
            ):
                advanced = _advance_linked_opportunity(
                    conn,
                    opportunity_id=linked_id,
                    task_id=task["id"],
                    evidence=signal.get("evidence") or {},
                    source_ref=f"Email inbound {inbound_id}",
                    actor="opportunity_handoff",
                )
                NS.resolve_notification(conn, f"opportunity-handoff:{inbound_id}")
                conn.execute("RELEASE SAVEPOINT opportunity_handoff")
                return {
                    "version": VERSION,
                    **signal,
                    **advanced,
                    "mutated": bool(advanced.get("opportunity_updated")),
                }
            conn.execute("RELEASE SAVEPOINT opportunity_handoff")
            return {
                "version": VERSION, "mode": "none",
                "reason": "reply_task_already_linked",
                "opportunity_id": linked_id,
                "task_id": task["id"], "mutated": False,
            }

        opportunity_id = signal.get("reuse_opportunity_id")
        created = False
        products = (signal.get("evidence") or {}).get("literal_products") or []
        actions = (signal.get("evidence") or {}).get("explicit_auto_actions") or []
        if not opportunity_id:
            action_label = "报价" if "quote" in actions else "样品"
            summary = str(analysis.get("summary") or "").strip()
            opp = OPS.create_opportunity(
                conn,
                analysis["customer_id"],
                title=f"{' / '.join(products[:3])} - 客户明确{action_label}需求",
                source_candidate_id=_source_candidate_id(conn, analysis),
                stage="qualified",
                priority="high",
                product_codes=products,
                demand_summary=summary or f"客户在 {inbound_id} 中明确提出{action_label}需求",
                commercial_context=f"来源：Email 客户回复 {inbound_id} / {analysis.get('event_id') or '-'}",
                next_action=None,
                actor="opportunity_handoff",
            )
            opportunity_id = opp["id"]
            created = True

        cur = conn.execute(
            """UPDATE tasks SET opportunity_id=?,updated_at=?
               WHERE id=? AND status='open' AND opportunity_id IS NULL""",
            (opportunity_id, now_str(), task["id"]),
        )
        if cur.rowcount != 1:
            raise RuntimeError("reply_task_changed_during_opportunity_handoff")
        SV.log_change(
            conn, "tasks", task["id"], "opportunity_id", None, opportunity_id,
            reason=(
                "DA-06 V3 Handoff：客户原文明确产品+报价/样品需求，"
                + ("创建并绑定新商机" if created else "绑定已有匹配商机")
            ),
            actor="opportunity_handoff",
        )
        NS.resolve_notification(conn, f"opportunity-handoff:{inbound_id}")
        conn.execute("RELEASE SAVEPOINT opportunity_handoff")
        return {
            "version": VERSION,
            **signal,
            "opportunity_id": opportunity_id,
            "opportunity_created": created,
            "task_id": task["id"],
            "task_linked": True,
            "mutated": True,
        }
    except Exception:
        conn.execute("ROLLBACK TO SAVEPOINT opportunity_handoff")
        conn.execute("RELEASE SAVEPOINT opportunity_handoff")
        raise



def process_whatsapp_assist(conn, event_id: str) -> dict[str, Any]:
    """Apply DA-06 to a verified WhatsApp reply using raw-message evidence."""
    if not ENABLED:
        return {
            **status(),
            "mode": "none",
            "reason": "handoff_disabled",
            "mutated": False,
            "event_id": event_id,
        }
    conn.execute("SAVEPOINT opportunity_handoff_wa")
    try:
        row = conn.execute(
            """SELECT a.*,e.body,e.customer_id,c.source_primary,c.source_ref
               FROM whatsapp_reply_assist a
               JOIN events e ON e.id=a.event_id
               JOIN customers c ON c.id=a.customer_id
               WHERE a.event_id=?""",
            (event_id,),
        ).fetchone()
        if not row:
            raise ValueError(f"whatsapp_assist_not_found:{event_id}")
        assist = dict(row)
        task_row = conn.execute(
            """SELECT * FROM tasks
               WHERE customer_id=? AND event_id=? AND task_type='reply_review'
               ORDER BY CASE status WHEN 'open' THEN 0 ELSE 1 END,updated_at DESC,id DESC
               LIMIT 1""",
            (assist["customer_id"], event_id),
        ).fetchone()
        task = dict(task_row) if task_row else None
        signal = whatsapp_opportunity_signal(conn, event_id)
        if signal["mode"] == "none":
            conn.execute("RELEASE SAVEPOINT opportunity_handoff_wa")
            return {"version": VERSION, **signal, "mutated": False}
        if signal["mode"] == "suggest":
            notification_id = _append_suggestion(conn, task, signal, f"wa:{event_id}")
            conn.execute("RELEASE SAVEPOINT opportunity_handoff_wa")
            return {
                "version": VERSION, **signal, "mutated": bool(notification_id),
                "notification_id": notification_id,
            }
        if not task or task.get("status") != "open":
            signal = {
                **signal, "mode": "suggest",
                "reason": "reply_review_task_missing_or_closed",
            }
            notification_id = _append_suggestion(conn, task, signal, f"wa:{event_id}")
            conn.execute("RELEASE SAVEPOINT opportunity_handoff_wa")
            return {
                "version": VERSION, **signal, "mutated": bool(notification_id),
                "notification_id": notification_id,
            }

        current = conn.execute(
            "SELECT opportunity_id FROM tasks WHERE id=?", (task["id"],)
        ).fetchone()
        if current and current["opportunity_id"]:
            linked_id = current["opportunity_id"]
            if (
                signal.get("mode") == "create"
                and signal.get("linked_opportunity_upgrade")
                and signal.get("reuse_opportunity_id") == linked_id
            ):
                advanced = _advance_linked_opportunity(
                    conn,
                    opportunity_id=linked_id,
                    task_id=task["id"],
                    evidence=signal.get("evidence") or {},
                    source_ref=f"WhatsApp event {event_id}",
                    actor="opportunity_handoff",
                )
                NS.resolve_notification(conn, f"opportunity-handoff:wa:{event_id}")
                conn.execute("RELEASE SAVEPOINT opportunity_handoff_wa")
                return {
                    "version": VERSION,
                    **signal,
                    **advanced,
                    "mutated": bool(advanced.get("opportunity_updated")),
                }
            conn.execute("RELEASE SAVEPOINT opportunity_handoff_wa")
            return {
                "version": VERSION, "mode": "none",
                "reason": "reply_task_already_linked",
                "opportunity_id": linked_id,
                "task_id": task["id"], "mutated": False,
            }

        opportunity_id = signal.get("reuse_opportunity_id")
        created = False
        products = (signal.get("evidence") or {}).get("literal_products") or []
        actions = (signal.get("evidence") or {}).get("explicit_auto_actions") or []
        if not opportunity_id:
            source_candidate_id = None
            if assist.get("source_primary") == "Prospect Discovery":
                candidate_id = str(assist.get("source_ref") or "").strip()
                hit = conn.execute(
                    "SELECT crm_customer_id FROM prospect_candidates WHERE id=?",
                    (candidate_id,),
                ).fetchone() if candidate_id else None
                if hit and hit["crm_customer_id"] == assist["customer_id"]:
                    source_candidate_id = candidate_id
            action_label = "报价" if "quote" in actions else "样品"
            opp = OPS.create_opportunity(
                conn,
                assist["customer_id"],
                title=f"{' / '.join(products[:3])} - 客户明确{action_label}需求",
                source_candidate_id=source_candidate_id,
                stage="qualified",
                priority="high",
                product_codes=products,
                demand_summary=str(assist.get("summary") or assist.get("body") or "").strip(),
                commercial_context=f"来源：WhatsApp 客户回复 {event_id}",
                next_action=None,
                actor="opportunity_handoff",
            )
            opportunity_id = opp["id"]
            created = True

        cur = conn.execute(
            """UPDATE tasks SET opportunity_id=?,updated_at=?
               WHERE id=? AND status='open' AND opportunity_id IS NULL""",
            (opportunity_id, now_str(), task["id"]),
        )
        if cur.rowcount != 1:
            raise RuntimeError("reply_task_changed_during_opportunity_handoff")
        SV.log_change(
            conn, "tasks", task["id"], "opportunity_id", None, opportunity_id,
            reason=(
                "DA-06 V3 Handoff：WhatsApp 客户原文明确产品+报价/样品需求，"
                + ("创建并绑定新商机" if created else "绑定已有匹配商机")
            ),
            actor="opportunity_handoff",
        )
        NS.resolve_notification(conn, f"opportunity-handoff:wa:{event_id}")
        conn.execute("RELEASE SAVEPOINT opportunity_handoff_wa")
        return {
            "version": VERSION,
            **signal,
            "opportunity_id": opportunity_id,
            "opportunity_created": created,
            "task_id": task["id"],
            "task_linked": True,
            "mutated": True,
        }
    except Exception:
        conn.execute("ROLLBACK TO SAVEPOINT opportunity_handoff_wa")
        conn.execute("RELEASE SAVEPOINT opportunity_handoff_wa")
        raise

