"""Evidence-bound claims for V2 shadow QualityGate; pure and non-authorizing.

A quote "verified" boolean alone is deliberately insufficient to license
amounts, Incoterms, validity, delivery claims or attachments. Real customer
records are not mutated and this checker does not approve/send anything.
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal, InvalidOperation
import re
import communication_evidence_adapters as EVIDENCE

VERSION="communication_v2_claim_evidence_v1"
_PRICE=re.compile(r"\b(?P<currency>USD|EUR|CNY|RMB)\s*(?P<amount>\d[\d,]*(?:\.\d+)?)\b",re.I)
_DOLLAR=re.compile(r"(?<!\w)\$\s*\d[\d,]*(?:\.\d+)?")
_TRADE=re.compile(r"\b(?:FOB|CIF|CFR|EXW|DAP|DDP)\b",re.I)
_TERMS_ASSERTION=re.compile(
    r"\b(?:we\s+can\s+(?:deliver|ship)\s+in|"
    r"lead\s+time\s+(?:is|of|:)|"
    r"delivery\s+(?:in|within)|"
    r"(?:our\s+)?MOQ\s+(?:is|of|:)|"
    r"(?:our\s+)?payment\s+terms\s+(?:are|is|:)|"
    r"\d{1,3}%\s+(?:advance\s+)?deposit)\b"
    ,re.I)
_SHIPPED=re.compile(
    r"\b(?:sample\s+(?:was\s+|has\s+been\s+)?shipped|"
    r"(?:we|i)\s+(?:have\s+)?shipped\s+(?:the\s+|your\s+)?"
    r"(?:[A-Z0-9-]+\s+){0,3}sample)\b",re.I)
_DELIVERED=re.compile(
    r"\b(?:sample\s+(?:was\s+|has\s+been\s+)?delivered|"
    r"(?:your|the)\s+sample\s+has\s+(?:arrived|been\s+delivered)|"
    r"(?:your|the)\s+sample\s+(?:was\s+)?signed\s+for)\b",re.I)
_TEST_SUCCESS=re.compile(
    r"\b(?:your|the)\s+(?:sample|trial|formulation)\b.{0,65}"
    r"\b(?:passed|successfully\s+passed|met\s+all\s+requirements|"
    r"was\s+successful|has\s+passed)\b",re.I)
_ATTACHMENT=re.compile(
    r"\b(?:i|we)\s+(?:have\s+)?(?:already\s+)?(?:attached|enclosed)\b"
    r".{0,85}\b(?:TDS|SDS|MSDS|COA|specification|document|file)\b",re.I)


def _quote_entries(snapshot:dict) -> list[dict]:
    com=snapshot.get("commercial") or {}
    if not com.get("quotes_verified_for_customer_copy"):
        return []
    try:
        day=dt.date.fromisoformat(str(snapshot["built_at_bj"])[:10])
    except (ValueError,KeyError,TypeError):
        return []
    out=[]
    for q in com.get("approved_quote_claims") or []:
        if not isinstance(q,dict) or not q.get("quote_id") or not q.get("approval_verified"):
            continue
        try:
            expiry=dt.date.fromisoformat(str(q.get("valid_until") or "")[:10])
        except (TypeError,ValueError):
            continue
        if day<=expiry:
            out.append(q)
    return out


def _decimal(value):
    try:return Decimal(str(value).replace(",",""))
    except (InvalidOperation,TypeError,ValueError):return None


def _matching_quote(text:str,approval:list[dict],product_codes:set[str]) -> dict | None:
    """One explicit current quote version must cover all commercial claims."""
    if _DOLLAR.search(text):
        return None  # ambiguous dollar currency
    prices=list(_PRICE.finditer(text))
    for quote in approval:
        qid=str(quote.get("quote_id") or "")
        version=str(quote.get("quote_version") or "")
        offered={str(x).upper() for x in quote.get("product_codes") or []}
        if not qid or not version or not offered or not product_codes.issubset(offered):
            continue
        if not re.search(r"(?<![\w-])"+re.escape(qid)+r"(?![\w-])",
                         text,re.I):
            continue
        if any(_decimal(m.group("amount")) != _decimal(quote.get("unit_price"))
               or m.group("currency").upper()!=str(quote.get("currency") or "").upper()
               for m in prices):
            continue
        terms=[t.strip() for t in quote.get("trade_terms") or []
               if isinstance(t,str) and t.strip()]
        if any(not any(re.match(re.escape(term)+r"(?![\w])",
                 text[m.start():],re.I) for term in terms)
               for m in _TRADE.finditer(text)):
            continue
        return quote
    return None


def _term_is_approved(text: str, quote:dict | None) -> bool:
    assertions=list(_TERMS_ASSERTION.finditer(text))
    if not assertions:
        return True
    if not quote:
        return False
    # Each assertion, not just one in a long sentence, must fall wholly
    # within a separately verified approved text span.
    spans=[]
    for term in quote.get("approved_term_claims") or []:
        if not isinstance(term,str) or not term.strip():
            continue
        for m in re.finditer(re.escape(term.strip()),text,re.I):
            spans.append((m.start(),m.end()))
    return all(any(a<=x.start() and b>=x.end() for a,b in spans)
               for x in assertions)


def blockers(snapshot:dict,draft:dict,*,stage:str) -> list[str]:
    body=str(draft.get("body") or draft.get("suggested_body") or
             draft.get("suggested_message") or "")
    com=snapshot.get("commercial") or {}
    approval=_quote_entries(snapshot)
    catalog={str(x).upper() for x in snapshot.get("seller_catalog_codes") or []}
    product_codes=set(EVIDENCE.product_mentions(body,catalog))
    quoted=_matching_quote(body,approval,product_codes)
    out=[]
    if (_PRICE.search(body) or _DOLLAR.search(body) or _TRADE.search(body)):
        if quoted is None:
            out.append("unapproved_commercial_price_or_term")
    if not _term_is_approved(body,quoted):
        out.append("unapproved_commercial_term_claim")
    if stage=="SAMPLE_TRIAL":
        samples=com.get("samples") or []
        def supported(milestone):
            if not product_codes:
                return any(x.get(milestone) for x in samples)
            eligible={str(x.get("product_code") or "").upper()
                      for x in samples if x.get(milestone)}
            return product_codes.issubset(eligible)
        if _SHIPPED.search(body) and not supported("shipped_at"):
            out.append("sample_delivery_claim_without_shipment_evidence")
        if _DELIVERED.search(body) and not supported("delivered_at"):
            out.append("sample_delivery_claim_without_delivery_evidence")
        if _TEST_SUCCESS.search(body) and not any(
                x.get("test_result_verified") is True
                and x.get("test_result")=="passed" for x in samples):
            out.append("sample_test_success_without_evidence")
    if _ATTACHMENT.search(body):
        verified=set(str(x) for x in com.get("verified_attachment_ids") or [])
        linked=set(str(x) for x in draft.get("attachment_ids") or [])
        if not verified.intersection(linked):
            out.append("unverified_attachment_claim")
    return list(dict.fromkeys(out))
