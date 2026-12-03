"""Conservative attachment selection and validation for CRM email drafts.

Automatic selection is intentionally narrow: only an explicit attachment/data-sheet
intent plus uniquely identified product/document pairs may attach files.  Ambiguous or
missing material stays unresolved for human review instead of guessing.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Mapping


PROJECT_ROOT = Path(__file__).resolve().parents[2]
BRANDED_DIR = PROJECT_ROOT / "output" / "pdf" / "luoke-branded"

_TYPE_PATTERNS = {
    "TDS": re.compile(r"\b(?:TDS|TECHNICAL\s+DATA\s+SHEETS?|PRODUCT\s+DATA\s+SHEETS?|DATASHEETS?)\b|(?<!SAFETY )\bDATA\s+SHEETS?\b", re.I),
    "SDS": re.compile(r"\b(?:SDS|MSDS|SAFETY\s+DATA\s+SHEETS?)\b", re.I),
    "COA": re.compile(r"\b(?:COA|CERTIFICATES?\s+OF\s+ANALYSIS)\b", re.I),
}
# A document name or an offer to send a document is not an attachment.
# Only affirmative statements that refer to this message may select files.
_ATTACH_INTENT = re.compile(
    r"\b(?:attach(?:ed|ing|ment|ments)?|enclose(?:d)?|enclosing)\b", re.I,
)
_QUOTED_THREAD_START = re.compile(
    r"(?im)^\s*(?:"
    r"-{2,}\s*(?:original|forwarded)\s+message\s*-{2,}|"
    r"-{2,}\s*(?:原始邮件|转发邮件)\s*-{2,}|"
    r"begin\s+forwarded\s+message\s*:|"
    r"on\s+.{4,200}?\s+wrote:\s*|"
    r"from:\s*[^\n]+(?:@[^\s]+|<[^>]+>)\s*|"
    r"发件人[：:]\s*\S+"
    r")\s*$"
)
_NEGATED_ATTACHMENT = re.compile(
    r"\b(?:no need to|do not|don't|not|won't|will not|without|"
    r"no further|no additional|no new)\s+(?:\w+\s+){0,4}"
    r"(?:attach|enclos|includ|attachment)", re.I,
)
_OPTIONAL_ATTACHMENT = re.compile(
    r"\b(?:could|can|would)\s+you\s+(?:\w+\s+){0,5}"
    r"(?:attach|enclose|include)\b|"
    r"\b(?:can|could|would be happy to)\s+(?:\w+\s+){0,4}"
    r"(?:attach|enclose|include)\b.*\b(?:if needed|if required|on request)\b",
    re.I,
)
_PRIOR_ATTACHMENT = re.compile(
    r"\b(?:previously|earlier|last (?:email|message|week|month)|"
    r"prior (?:email|message|quote|quotation)|original (?:email|message|quote)|"
    r"already (?:sent|shared|provided)|(?:sent|shared|provided) (?:before|earlier|previously))\b",
    re.I,
)
_PRESENT_ATTACHMENT_COMMITMENT = re.compile(
    r"\b(?:please|kindly)\s+(?:find|see|review|refer\s+to)\s+(?:\w+\s+){0,10}(?:attached|enclosed)\b|"
    r"\b(?:i|we)(?:\s+(?:have|am|are)|['’](?:ve|m|re))\s+(?:(?:now|also|already)\s+){0,3}"
    r"(?:attached|attaching|enclosed|enclosing)\b|"
    r"\b(?:i|we)\s+(?:attached|enclosed)\b|"
    r"\b(?:is|are)\s+(?:now\s+)?(?:attached|enclosed)\b|"
    r"\b(?:attached|enclosed)\s+(?:is|are)\b|"
    r"^\s*(?:attached|enclosed)\s*[:\-]?\s+(?:herewith\s+|the\s+|our\s+)?\S+|"
    r"^\s*[^.!?;:]{1,120}\s+(?:attached|enclosed)\s*[.!]?\s*$|"
    r"\b(?:i|we)\s+will\s+(?:attach|enclose)\b[^.!?]*\b(?:this|current)\s+(?:email|message)\b",
    re.I,
)
_FUTURE_OR_CONDITIONAL = re.compile(
    r"^\s*(?:if|once|when|after|upon|subject to)\b[^,;]*[,;]|"
    r"\b(?:if\s+(?:needed|required|requested|you\s+(?:need|require|request|would like|want))|"
    r"on\s+request|upon\s+request|in\s+(?:a|the|our|my)\s+(?:next|future|separate|following)\s+(?:email|message)|"
    r"later|tomorrow|next\s+week)\b|"
    r"\b(?:i|we)\s+(?:can|could|may|might|would)\s+(?:\w+\s+){0,5}(?:attach|enclose)\b",
    re.I,
)


def _current_message(body: str) -> str:
    """Exclude quoted/forwarded history; its attachments are NOT this draft's."""
    match = _QUOTED_THREAD_START.search(body)
    current = body[:match.start()] if match else body
    # Many mail clients prefix every historical line with '>'; do not count
    # quoted attachment promises even when no explicit header survived.
    return "\n".join(line for line in current.splitlines()
                     if not re.match(r"^\s*>", line))


def _current_attachment_intent(chunk: str) -> bool:
    if not _ATTACH_INTENT.search(chunk):
        return False
    if (_NEGATED_ATTACHMENT.search(chunk) or _OPTIONAL_ATTACHMENT.search(chunk)
            or _FUTURE_OR_CONDITIONAL.search(chunk) or chunk.rstrip().endswith("?")):
        return False
    # Prior-message references cannot authorize new attachments. A statement
    # explicitly referring to this email remains eligible.
    if _PRIOR_ATTACHMENT.search(chunk) and not re.search(
            r"\b(?:this|current)\s+(?:email|message)\b",chunk,re.I):
        return False
    return bool(_PRESENT_ATTACHMENT_COMMITMENT.search(chunk))


def _loads(value: Any) -> list[str]:
    if isinstance(value, (list, tuple)):
        return [str(x).strip() for x in value if str(x).strip()]
    try:
        parsed = json.loads(str(value or "[]"))
    except Exception:
        return []
    return [str(x).strip() for x in parsed if str(x).strip()] if isinstance(parsed, list) else []


def _resolve(raw: str) -> Path | None:
    p = Path(str(raw or "")).expanduser()
    candidates = [p] if p.is_absolute() else [PROJECT_ROOT / p, PROJECT_ROOT / "customer-crm" / p]
    return next((x.resolve() for x in candidates if x.is_file()), None)


def _doc_identity(path: Path) -> tuple[str | None, str | None]:
    name = path.stem
    upper = name.upper()
    doc_type = None
    match = None
    for kind in ("TDS", "SDS", "COA"):
        m = re.search(rf"(?:^|[ _-]){kind}(?:$|[ _-])", upper)
        if m:
            doc_type, match = kind, m
            break
    if not doc_type or not match:
        return None, None
    product = name[:match.start()].strip(" _-")
    # Files supplied directly by Lanjing commonly include a company prefix:
    # Lanjing_HALS-944_TDS.pdf and HALS-944_TDS.pdf describe the same grade.
    # Keep the product/document match strict after removing only recognized
    # sender branding; arbitrary customer or manufacturer names are not
    # discarded and cannot be used to assert equivalence.
    product = re.sub(
        r"^(?:(?:QINGDAO[ _-]+)?LANJING(?:[ _-]+CHEMICAL)?|LUOKE)[ _-]+",
        "",product,flags=re.I)
    product = re.sub(r"^(HALS|AO|UV)[ _-]+(?=[A-Z0-9])",r"\1-",product,flags=re.I)
    return (product.upper() or None), doc_type


def _candidate_files(conn=None,*,repository=None) -> list[dict[str, Any]]:
    paths: list[Path] = []
    if BRANDED_DIR.is_dir():
        paths.extend(sorted(x.resolve() for x in BRANDED_DIR.iterdir() if x.is_file()))
    if conn is not None:
        try:
            for row in (repository.attachment_events() if repository is not None else conn.execute("SELECT attachments FROM events WHERE COALESCE(attachments,'')<>''")):
                for raw in _loads(row[0]):
                    hit = _resolve(raw)
                    if hit:
                        paths.append(hit)
        except Exception:
            pass
    seen: set[str] = set()
    out = []
    for path in paths:
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        product, doc_type = _doc_identity(path)
        if product and doc_type:
            out.append({"path": key, "product": product, "doc_type": doc_type})
    return out


def detect_request(subject: str | None, body: str | None, *, conn=None,repository=None) -> dict[str, Any]:
    subject_text = str(subject or "").strip()
    body_text = _current_message(str(body or ""))
    # A reply retains the old subject; it cannot promise this reply's files.
    fresh_subject = subject_text and not re.match(r"^\s*(?:re|fw|fwd)\s*:", subject_text, re.I)
    chunks = [subject_text] if fresh_subject and _current_attachment_intent(subject_text) else []
    chunks.extend(
        x.strip() for x in re.split(r"(?<=[.!?])\s+|\n+", body_text)
        if x.strip() and _current_attachment_intent(x)
    )
    context = "\n".join(chunks)
    doc_types = [kind for kind, pat in _TYPE_PATTERNS.items() if pat.search(context)]
    requested = bool(context and doc_types)
    products: list[str] = []
    if requested:
        for item in _candidate_files(conn,repository=repository):
            product = item["product"]
            if product in products:
                continue
            if re.search(rf"(?<![A-Z0-9]){re.escape(product)}(?![A-Z0-9])", context, re.I):
                products.append(product)
    return {
        "requested": requested,
        "doc_types": doc_types,
        "products": products,
    }


def auto_select(subject: str | None, body: str | None, *, conn=None) -> dict[str, Any]:
    request = detect_request(subject, body, conn=conn)
    if not request["requested"]:
        return {**request, "attachments": [], "unresolved": []}
    candidates = _candidate_files(conn)
    selected: list[str] = []
    unresolved: list[str] = []
    if not request["products"]:
        unresolved.append("无法从邮件中唯一识别需要附件的产品")
    for product in request["products"]:
        for kind in request["doc_types"]:
            hits = [x["path"] for x in candidates if x["product"] == product and x["doc_type"] == kind]
            label = f"{product} {kind}"
            if len(hits) == 1:
                selected.append(hits[0])
            elif not hits:
                unresolved.append(f"未找到 {label}")
            else:
                unresolved.append(f"{label} 有多个候选文件")
    return {
        **request,
        "attachments": list(dict.fromkeys(selected)),
        "unresolved": unresolved,
    }


def _size_label(size: int | None) -> str:
    if size is None:
        return "—"
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def audit(row: Mapping[str, Any], *, conn=None,repository=None) -> dict[str, Any]:
    attachments = _loads(row.get("attachments_json") if row.get("attachments_json") is not None else row.get("attachments"))
    request = detect_request(row.get("subject"), row.get("body_text"), conn=conn,repository=repository)
    details = []
    attached_pairs: set[tuple[str, str]] = set()
    errors: list[str] = []
    warnings: list[str] = []
    for idx, raw in enumerate(attachments):
        hit = _resolve(raw)
        probe = hit if hit else Path(raw).expanduser()
        product, doc_type = _doc_identity(probe)
        if product and doc_type:
            attached_pairs.add((product, doc_type))
        size = hit.stat().st_size if hit else None
        details.append({
            "index": idx,
            "path": raw,
            "name": probe.name or raw,
            "exists": bool(hit),
            "size_bytes": size,
            "size_label": _size_label(size),
            "extension": probe.suffix.lower().lstrip(".") or None,
            "product": product,
            "doc_type": doc_type,
        })
        if not hit:
            errors.append(f"附件不存在: {raw}")

    if request["requested"]:
        if not attachments:
            warnings.append("正文明确表示有附件，但当前邮件没有附件")
        if request["products"]:
            for product in request["products"]:
                for kind in request["doc_types"]:
                    if (product, kind) not in attached_pairs:
                        warnings.append(f"缺少正文所述附件: {product} {kind}")
        elif not attachments:
            warnings.append("正文明确要求附件，但无法识别对应产品")
    return {
        **request,
        "details": details,
        "errors": list(dict.fromkeys(errors)),
        "warnings": list(dict.fromkeys(warnings)),
        "ok": not errors,
    }


def validation_errors(row: Mapping[str, Any], *, conn=None,repository=None) -> list[str]:
    """Hard stop only for a physically missing referenced attachment.

    Filename-to-body matching is an editorial hint; it cannot independently
    deny owner approval or scheduled/immediate dispatch. Actual file bytes,
    employee ownership and immutable SMTP receipts are checked separately.
    """
    return audit(row, conn=conn,repository=repository)["errors"]
