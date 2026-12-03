"""Read-only bridge to the shared FOB/CIF quote calculator history.

Customer quote preparation must use the calculator's shared production history,
not CRM-local quote rows.  This module never writes to the calculator and never
invents a missing price: an unmatched product is returned with price=None.
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from typing import Any


BASE_URL = os.environ.get(
    "FOB_QUOTE_CALCULATOR_URL",
    "https://fob-quote-calculator.liyuekunqd.chatgpt.site",
).rstrip("/")
HISTORY_URL = f"{BASE_URL}/api/quote-history"
_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 Chrome/152 Safari/537.36"
)
_DASHES = str.maketrans({"–": "-", "—": "-"})
_FOB_RE = re.compile(r"\bFOB\b", re.I)
_CIF_RE = re.compile(r"\bCIF\b", re.I)


def normalize_product(value: Any) -> str:
    return re.sub(r"\s+", "", str(value or "").strip().upper().translate(_DASHES))


def detect_quote_mode(text: Any) -> str | None:
    value = str(text or "")
    # If both appear, do not guess which commercial term controls the request.
    has_fob = bool(_FOB_RE.search(value))
    has_cif = bool(_CIF_RE.search(value))
    if has_fob == has_cif:
        return None
    return "FOB" if has_fob else "CIF"


def fetch_history() -> dict[str, Any]:
    req = urllib.request.Request(
        HISTORY_URL,
        headers={
            "User-Agent": _UA,
            "Accept": "application/json",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        },
    )
    try:
        # This is a small deterministic data lookup, not an AI generation. Keep
        # a bounded network wait so an unavailable quote site degrades to blanks
        # instead of blocking the CRM worker indefinitely.
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        history = payload.get("history") if isinstance(payload, dict) else None
        if not isinstance(history, list):
            raise ValueError("quote calculator returned no history array")
        return {"ok": True, "history": history, "source_url": HISTORY_URL, "error": None}
    except Exception as exc:
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        return {
            "ok": False,
            "history": [],
            "source_url": HISTORY_URL,
            "error": str(exc)[:500],
        }


def _mode(row: dict[str, Any]) -> str:
    value = str(row.get("quoteMode") or "FOB").strip().upper()
    return "CIF" if value == "CIF" else "FOB"


def _price(row: dict[str, Any]) -> float | None:
    mode = _mode(row)
    raw = (
        row.get("cifFinalQuote")
        if mode == "CIF"
        else row.get("fobFinalQuote")
    )
    if raw is None:
        raw = row.get("finalQuote")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def select_latest(
    history: list[dict[str, Any]],
    products: list[str],
    *,
    request_text: str = "",
) -> dict[str, Any]:
    """Select one historical customer quote per exact product.

    The API already returns newest-first.  Explicit FOB/CIF requests prefer that
    mode.  When no term is stated, FOB is preferred so a destination-specific
    CIF record does not silently become a generic offer.
    """
    mode_hint = detect_quote_mode(request_text)
    by_product: dict[str, list[dict[str, Any]]] = {}
    for raw in history:
        if not isinstance(raw, dict):
            continue
        key = normalize_product(raw.get("product"))
        if key:
            by_product.setdefault(key, []).append(raw)

    quotes: dict[str, dict[str, Any]] = {}
    missing: list[str] = []
    for product in products:
        rows = by_product.get(normalize_product(product), [])
        preferred_mode = mode_hint or "FOB"
        selected = next((row for row in rows if _mode(row) == preferred_mode and _price(row)), None)
        if selected is None and mode_hint is None:
            selected = next((row for row in rows if _price(row)), None)
        if selected is None:
            missing.append(product)
            quotes[product] = {
                "product": product,
                "price": None,
                "currency": "USD",
                "unit": "kg",
                "quote_mode": mode_hint or "FOB",
                "destination": None,
                "history_id": None,
                "created_at": None,
                "source": "quote_calculator",
            }
            continue
        quotes[product] = {
            "product": product,
            "price": _price(selected),
            "currency": "USD",
            "unit": "kg",
            "quote_mode": _mode(selected),
            "destination": (
                str(selected.get("destinationPort") or "").strip() or None
                if _mode(selected) == "CIF"
                else None
            ),
            "history_id": selected.get("id"),
            "created_at": selected.get("createdAt"),
            "supplier_name": selected.get("supplierName"),
            "source": "quote_calculator",
        }
    return {
        "quotes": quotes,
        "missing_prices": missing,
        "mode_hint": mode_hint,
    }



def lookup_modes(
    products: list[str], *, modes: list[str], destination: str | None = None,
) -> dict[str, Any]:
    """One history fetch, one independent exact-term quote for each mode.

    Never substitute FOB for CIF, or a CIF destination other than the one
    requested. Form-aware prices need direct form evidence in source metadata.
    """
    fetched=fetch_history()
    by_mode={}
    missing=[]
    for mode in dict.fromkeys(str(m).upper() for m in modes if str(m).upper() in {"FOB","CIF"}):
        selected=select_latest(fetched.get("history") or [],products,request_text=mode)
        by_mode[mode]=selected["quotes"]
        for p,quote in by_mode[mode].items():
            if mode=="CIF" and quote.get("price") is not None and destination:
                def city(value):
                    return (str(value or "").lower().replace("genoa","genova")
                            .split(",")[0].strip())
                if city(destination)!=city(quote.get("destination")):
                    quote["price"]=None
                    quote["history_id"]=None
                    quote["source_mismatch"]="CIF destination does not match"
            if quote.get("price") is None:
                missing.append(f"{p} {mode} {destination or ''}".strip())
    return {"ok":bool(fetched.get("ok")),"quotes_by_term":by_mode,
            "missing_prices":missing,"source_url":fetched.get("source_url") or HISTORY_URL,
            "error":fetched.get("error"),"source":"quote_calculator"}

def lookup_latest(products: list[str], *, request_text: str = "") -> dict[str, Any]:
    clean = [str(x or "").strip() for x in products if str(x or "").strip()]
    fetched = fetch_history()
    selected = select_latest(
        fetched.get("history") or [],
        clean,
        request_text=request_text,
    )
    return {
        **selected,
        "ok": bool(fetched.get("ok")),
        "source_url": fetched.get("source_url") or HISTORY_URL,
        "error": fetched.get("error"),
    }
