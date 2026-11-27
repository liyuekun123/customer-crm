"""P1-04 commercial execution fact layer for CRM V3 Opportunities.

This module is deliberately read-only.  It determines what the customer literally
asked for (quote / sample / technical documents), which Opportunity products are
reliably in scope, and what commercial facts are already known.  It may read the
shared quote-calculator history when explicitly requested, but it never invents a
price and never creates an outbox, approval, schedule, shipment, or sample promise.
"""
from __future__ import annotations

import json
import re
from typing import Any

import opportunity_service as OPS
import quote_calculator_service as QCS


VERSION = "opportunity-commercial-assessment-v1"

_QUOTE_RE = re.compile(r"\b(?:quote|quotation|price|pricing|offer|cif|fob|exw)\b|询价|报价|价格", re.I)
_SAMPLE_RE = re.compile(r"\b(?:sample|trial\s+sample|evaluation\s+sample)\b|索样|样品|寄样", re.I)
_DOC_PATTERNS = {
    "TDS": re.compile(r"\bTDS\b|technical\s+data\s+sheet", re.I),
    "SDS": re.compile(r"\b(?:SDS|MSDS)\b|safety\s+data\s+sheet", re.I),
    "COA": re.compile(r"\bCOA\b|certificate\s+of\s+analysis", re.I),
}
_QTY_RE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:kg|kgs|mt|mts|ton|tons|tonne|tonnes)\b", re.I)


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


def _latest_linked_reply(conn, opportunity_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        """SELECT e.id event_id,e.channel,e.occurred_at_bj,e.subject,e.body,t.id task_id
           FROM tasks t
           JOIN events e ON e.id=t.event_id
           WHERE t.opportunity_id=? AND t.task_type='reply_review'
             AND e.direction='in' AND e.event_type='客户回复'
           ORDER BY COALESCE(e.occurred_at_bj,e.created_at) DESC,e.id DESC
           LIMIT 1""",
        (opportunity_id,),
    ).fetchone()
    if not row:
        return None
    out = dict(row)
    if str(out.get("channel") or "").lower() == "email":
        inbound = conn.execute(
            """SELECT id,subject,body_text,received_at_bj
               FROM email_inbound WHERE event_id=?
               ORDER BY updated_at DESC,id DESC LIMIT 1""",
            (out["event_id"],),
        ).fetchone()
        if inbound:
            out["inbound_id"] = inbound["id"]
            out["subject"] = inbound["subject"] or out.get("subject")
            out["body"] = inbound["body_text"] or out.get("body")
            analysis = conn.execute(
                """SELECT status,requested_products_json,requested_actions_json,
                          unsupported_products_json,risk_flags_json,confidence
                   FROM email_reply_analysis WHERE inbound_id=?
                   ORDER BY updated_at DESC,id DESC LIMIT 1""",
                (inbound["id"],),
            ).fetchone()
            if analysis:
                out["analysis"] = dict(analysis)
    return out


def _literal_code(text: str, code: str) -> bool:
    raw = str(code or "").strip()
    if not raw:
        return False
    variants = {raw, raw.replace("-", " "), raw.replace(" ", "-")}
    return any(re.search(r"(?<![A-Z0-9])" + re.escape(v) + r"(?![A-Z0-9])", text, re.I) for v in variants if v)


def _products(opp: dict, reply: dict | None) -> list[str]:
    products = [str(x).strip() for x in opp.get("product_codes") or [] if str(x).strip()]
    analysis = (reply or {}).get("analysis") or {}
    analyzed = _loads(analysis.get("requested_products_json"))
    raw_text = f"{(reply or {}).get('subject') or ''}\n{(reply or {}).get('body') or ''}"
    for code in analyzed:
        if code not in products and _literal_code(raw_text, code):
            products.append(code)
    return products


def _requests(reply: dict | None) -> tuple[list[str], list[str], str]:
    if not reply:
        return [], [], ""
    text = f"{reply.get('subject') or ''}\n{reply.get('body') or ''}".strip()
    requests: list[str] = []
    if _QUOTE_RE.search(text):
        requests.append("quote")
    if _SAMPLE_RE.search(text):
        requests.append("sample")
    docs = [name for name, pattern in _DOC_PATTERNS.items() if pattern.search(text)]
    if docs:
        requests.append("technical_docs")
    return requests, docs, text


def _crm_quote_context(conn, opportunity_id: str) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(
        """SELECT id,event_id,product_code,product_name,price,currency,unit,term,
                  incoterm,destination,qty,moq,packing,valid_until,note,created_at
           FROM quotes WHERE opportunity_id=?
           ORDER BY created_at DESC,id DESC LIMIT 20""",
        (opportunity_id,),
    ).fetchall()]


def assess(conn, opportunity_id: str, *, fetch_quote_history: bool = False) -> dict[str, Any]:
    """Return conservative commercial readiness without mutating CRM state."""
    opp = OPS.get_opportunity(conn, opportunity_id)
    reply = _latest_linked_reply(conn, opportunity_id)
    requests, documents, request_text = _requests(reply)
    products = _products(opp, reply)
    crm_quotes = _crm_quote_context(conn, opportunity_id)

    missing_required: list[str] = []
    if requests and not products:
        missing_required.append("product")

    non_blocking_questions: list[str] = []
    quote_mode = QCS.detect_quote_mode(request_text) if "quote" in requests else None
    if "quote" in requests:
        if not _QTY_RE.search(request_text):
            non_blocking_questions.append("quantity")
        if quote_mode == "CIF" and not any(str(x.get("destination") or "").strip() for x in crm_quotes):
            non_blocking_questions.append("destination_port")
    if "sample" in requests:
        if not _QTY_RE.search(request_text):
            non_blocking_questions.append("sample_quantity")
        non_blocking_questions.append("sample_shipping_details")
    non_blocking_questions = list(dict.fromkeys(non_blocking_questions))

    if not reply:
        status = "needs_clarification"
        reason = "no_reliable_linked_customer_reply"
    elif not requests:
        status = "needs_clarification"
        reason = "no_supported_commercial_request_in_latest_reply"
    elif missing_required:
        status = "needs_clarification"
        reason = "missing_required_commercial_facts"
    else:
        status = "ready"
        reason = "literal_customer_request_and_opportunity_products_available"

    quote_history = {
        "required": "quote" in requests,
        "looked_up": False,
        "source_url": QCS.HISTORY_URL if "quote" in requests else None,
        "quotes": {},
        "missing_prices": [],
        "mode_hint": quote_mode,
        "source_ok": None,
        "source_error": None,
        "missing_price_policy": "editable_blank_not_holding_reply",
    }
    if fetch_quote_history and "quote" in requests and products:
        lookup = QCS.lookup_latest(products, request_text=request_text)
        quote_history.update({
            "looked_up": True,
            "source_url": lookup.get("source_url") or QCS.HISTORY_URL,
            "quotes": lookup.get("quotes") or {},
            "missing_prices": lookup.get("missing_prices") or [],
            "mode_hint": lookup.get("mode_hint"),
            "source_ok": bool(lookup.get("ok")),
            "source_error": lookup.get("error"),
        })

    analysis = (reply or {}).get("analysis") or {}
    evidence = None if not reply else {
        "event_id": reply.get("event_id"),
        "task_id": reply.get("task_id"),
        "channel": reply.get("channel"),
        "occurred_at_bj": reply.get("occurred_at_bj"),
        "inbound_id": reply.get("inbound_id"),
        "analysis_status": analysis.get("status"),
        "analysis_confidence": analysis.get("confidence"),
        "analysis_risk_flags": _loads(analysis.get("risk_flags_json")),
        "analysis_unsupported_products": _loads(analysis.get("unsupported_products_json")),
    }
    return {
        "version": VERSION,
        "opportunity_id": opportunity_id,
        "customer_id": opp["customer_id"],
        "stage": opp.get("stage"),
        "status": status,
        "reason": reason,
        "requested_work": requests,
        "requested_documents": documents,
        "products": products,
        "application": opp.get("application"),
        "demand_summary": opp.get("demand_summary"),
        "commercial_context": opp.get("commercial_context"),
        "missing_required": missing_required,
        "non_blocking_questions": non_blocking_questions,
        "quote_history": quote_history,
        "crm_quote_context": crm_quotes,
        "evidence": evidence,
        "read_only": True,
        "creates_outbox": False,
        "approves": False,
        "schedules": False,
        "sends": False,
    }
