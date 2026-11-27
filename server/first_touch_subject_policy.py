"""Supplier-side subject lines for Lanjing FIRST-CONTACT B2B emails only.

The model owns commercial phrasing and must self-edit vague subjects
BEFORE returning its draft. Fixed generic replacement is forbidden for
mere stylistic weaknesses. A narrow deterministic fallback corrects only
genuinely misleading buyer-voice claims in NEW supplier threads, preserving
the product/topic and approved first-party application context. Never
change a verified inbound/reply/follow-up RFC subject for style.
"""
from __future__ import annotations

import re

_BUYER_VOICE = re.compile(
    r"\b(?:sourc(?:e|ing)\s+(?:enquir(?:y|ies)|inquir(?:y|ies)|request)|"
    r"procurement\s+(?:enquir(?:y|ies)|inquir(?:y|ies)|request)|"
    r"(?:purchase|purchasing|buying)\s+(?:enquir(?:y|ies)|inquir(?:y|ies)|request)|"
    r"request\s+for\s+(?:quotation|quote|pricing))\b",
    re.I,
)
_VAGUE = re.compile(
    r"^(?:lanjing\s+introduction|polymer\s+additive\s+(?:enquiry|inquiry)"
    r"|polymer\s+additives?\s+sourcing(?:\s*\|\s*qingdao\s+lanjing\s+chemical)?"
    r"|polymer\s+additive\s+supply\s*\|\s*qingdao\s+lanjing\s+chemical"
    r"|business\s+(?:cooperation|enquiry|inquiry)|introduction)$", re.I
)
_BUYER_VOICE_BODY = re.compile(
    r"\b(?:we|i)\s+(?:are\s+)?(?:looking\s+to|planning\s+to|"
    r"would\s+like\s+to|want\s+to|intend\s+to|need\s+to)\s+"
    r"(?:buy|purchase|procure|import)\b"
    r"|\bplease\s+(?:quote\s+(?:us|me)\b|"
    r"send\s+(?:us|me)\s+(?:your\s+)?"
    r"(?:quotation|prices?|pricelist|offer)\b)"
    r"|\bwe\s+are\s+looking\s+for\s+(?:a\s+)?"
    r"(?:suppliers?|manufacturers?)\s+(?:of|for)\b",
    re.I,
)


def cold_supplier_body_errors(body: str) -> list[str]:
    """Retired lexical buyer-voice veto; V3 AI reviews seller voice."""
    return []


def cold_supplier_body_advisories(body: str) -> list[str]:
    return (["buyer_voice_possible_check_supplier_position"]
            if _BUYER_VOICE_BODY.search(str(body or "")) else [])


def misleading_supplier_subject(subject: str) -> bool:
    """A new supplier email must not impersonate a buyer issuing an RFQ."""
    return bool(_BUYER_VOICE.search(" ".join(str(subject or "").split())))


def subject_quality_advisories(subject: str) -> list[str]:
    """Read-only editorial feedback; never a generated-draft/send blocker."""
    value=" ".join(str(subject or "").split())
    if not value:
        return ["subject_missing"]
    notes=[]
    if (_VAGUE.fullmatch(value) or
            re.fullmatch(r"(?i)polymer\s+additives?\s+supply",value)):
        notes.append("subject_generic_commercial_intro")
    if len(value)>95:
        notes.append("subject_may_be_too_long")
    return notes


def needs_supplier_rewrite(subject: str) -> bool:
    """Only MATERIAL buyer-voice misrepresentation is a hard correction."""
    return misleading_supplier_subject(subject)



def verified_application_hint(evidence: list[dict] | None = None) -> str:
    """Only first-party website excerpts, or human-approved category evidence.

    An internal CRM industry guess / customer name alone is not sufficient.
    """
    for item in evidence or []:
        if not isinstance(item,dict):
            continue
        kind=str(item.get("type") or "")
        if kind=="official_website_research" and item.get("source")=="official first-party CRM research":
            blob=str(item.get("summary") or "")
        elif kind=="human_approved_official_business_category":
            blob=" ".join(str(x) for x in item.get("categories") or [])
        else:
            continue
        if re.search(r"\bmasterbatch(?:es)?\b",blob,re.I):
            return "masterbatch applications"
        if re.search(r"\b(?:cable|wire)\s+(?:compound|sheath|insulat)|\bcable\b",blob,re.I):
            return "cable compounds"
        if re.search(r"\b(?:stretch|shrink|greenhouse|packaging|agricultural)?\s*films?\b",blob,re.I):
            return "plastic film applications"
        if re.search(r"\b(?:pipes?|piping|tubing|u?pvc)\b",blob,re.I):
            return "pipe and PVC applications"
        if re.search(r"\b(?:tyres?|tires?|rubber)\b",blob,re.I):
            return "rubber applications"
    return ""


def _buyer_voice_topic(subject: str) -> str:
    """Retain AI's original PRODUCT TOPIC, not a canned house title."""
    value=" ".join(str(subject or "").split()).strip(" :|-")
    # "Request for quotation for antioxidants" -> "Antioxidants supply".
    prefix=re.match(
        r"(?i)^(?:request\s+for\s+(?:quotation|quote|pricing)|"
        r"(?:procurement|purchase|purchasing|buying)\s+"
        r"(?:enquiry|inquiry|request))\s+(?:for|of)\s+(.+)$",value)
    if prefix:
        topic=prefix.group(1).strip(" :|-")
    else:
        topic=_BUYER_VOICE.sub("supply",value)
        topic=re.sub(r"(?i)^supply\s+for\s+", "",topic)
    topic=re.sub(r"\s+", " ",topic).strip(" :|-")
    if not topic:
        return ""
    if not re.search(r"(?i)\bsuppl(?:y|ies)\b",topic):
        topic+=" supply"
    return topic[0].upper()+topic[1:]


def supplier_subject(subject: str, *, evidence: list[dict] | None = None) -> tuple[str,bool]:
    """Retain a weak model title for human advice; correct ONLY buyer voice.

    Prefer that the AI wrote a buyer-specific title in the FIRST model call.
    Hard correction must not fabricate a buyer procurement claim or replace
    the whole subject with 'Polymer additive supply | Company'.
    """
    value=" ".join(str(subject or "").strip().split())
    if not misleading_supplier_subject(value):
        return value,False
    corrected=_buyer_voice_topic(value)
    application=verified_application_hint(evidence)
    if application and not re.search(r"(?i)\b"+re.escape(application)+r"\b",corrected):
        corrected=corrected+" for "+application if corrected else (
            "Polymer additive supply for "+application)
    # A buyer-voice mistake is a material misrepresentation; with no topic
    # or evidence let the existing completeness checks hold the draft rather
    # than inventing a generic 'Qingdao Lanjing Chemical' title.
    return corrected,True
