"""Exact-grade evidence checks, separate from polymer application/category fit.

The public page must contain a distinctive full product code, never merely
UV-stabilizer, masterbatch, cables, films or similar compatibility terms.
This is conservative and does not infer actual purchasing.
"""
from __future__ import annotations
import json
import re


def explicit_grade_in_text(text: str, product_code: str) -> bool:
    code=str(product_code or "").strip().upper()
    if not code or len(code)<3:
        return False
    tokens=[t for t in re.split(r"[-_ /]+",code) if t]
    if not tokens or not all(re.fullmatch(r"[A-Z0-9]+",t) for t in tokens):
        return False
    # Most grades have a numeric suffix. Registered exceptions (such as DOPO
    # and UV-P) still require the FULL bounded designation, never a stem.
    if not any(char.isdigit() for char in code) and code not in {"DOPO","UV-P","UV-PVC"}:
        return False
    pattern=r"(?<![A-Z0-9])"+r"[-_\s]*".join(re.escape(t) for t in tokens)+r"(?![A-Z0-9])"
    return re.search(pattern,str(text or "").upper()) is not None


def evidence_mentions_grade(raw_text, product_code) -> bool:
    text=str(raw_text or "")
    try:
        parsed=json.loads(text)
    except (ValueError,TypeError):
        parsed=None
    if isinstance(parsed,dict):
        terms=parsed.get("matched_terms") or []
        # Terms are copied from the verified official page, not AI guesses.
        return any(explicit_grade_in_text(str(term),product_code) for term in terms)
    return explicit_grade_in_text(text,product_code)
