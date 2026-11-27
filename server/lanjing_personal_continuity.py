"""Evidence-based relationship continuity for Alex Li's move from Luoke to Lanjing.

This does not carry legal entity, prices, sample shipment, or sales consent
forward into Lanjing. It permits truthful *personal* history in a fresh thread.
"""
from __future__ import annotations

import re
from typing import Any

QUOTE_DELIVERED = re.compile(
    r"(?:报价邮件已发送|已发送.{0,75}报价|报价.{0,75}已发送|报价回复.{0,40}已发送|"
    r"\b(?:quote|quotation|offer)\b.{0,100}(?:sent|emailed|confirmed)|"
    r"\b(?:sent|emailed)\b.{0,100}\b(?:quote|quotation|offer)\b)", re.I
)
SAMPLE_SENT = re.compile(
    r"(?:样品.{0,20}(?:已寄出|已发送|已寄送|已签收|已送达)|"
    r"(?:寄出|寄送|发出).{0,15}样品|"
    r"(?:sample|samples).{0,70}(?:dispatched|shipped|delivered)|"
    r"(?:dispatched|shipped|delivered).{0,70}(?:sample|samples))", re.I
)
SAMPLE_INTEREST = re.compile(
    r"(?:样品|寄样|试样|sample|samples|sampling|courier)", re.I
)
AUTO_REPLY = re.compile(
    r"(?:auto.?reply|automatic reply|autoresponder|out.?of.?office|"
    r"自动回复|休假自动回复)", re.I
)
PERSONAL = re.compile(
    r"(?:\bdear\s+alex\b|\bhi\s+alex\b|\bhello\s+alex\b|"
    r"\bfrom:\s*alexli@luokechem\.com\b|回复\s*Alex|Alex\s*Li)", re.I
)
_TRANSITION = re.compile(
    r"(?:\bi\s+(?:was\s+)?(?:previously\s+)?with\s+|"
    r"\b(?:when|while)\s+i\s+was\s+with\s+|"
    r"\bpreviously\s+(?:at|with)\s+)"
    r"Qingdao\s+Luoke\s+Chemical(?:\s+Co\.?,?\s+Ltd\.?)?", re.I
)


def permitted_transition_wording(text: str) -> bool:
    """Permit ONLY personal former-employer disclosure, never Luoke sender data."""
    value=str(text or "")
    if re.search(r"(?:luokechem\.com|@luoke|洛可化工|www\.luoke)",value,re.I):
        return False
    stripped=_TRANSITION.sub("",value)
    return bool(_TRANSITION.search(value)) and not re.search(r"\bLuoke\b",stripped,re.I)


def classify(history: dict[str, Any], *, recipient_email: str="") -> dict[str, Any]:
    evidence=history.get("evidence") or []
    reply_evidence=[]
    outbound=[]
    quotes=[]
    sample_discussion=[]
    sample_shipped=[]
    known_email=str(recipient_email or "").strip().lower()
    recipient_replied=False
    alex_recognition=False
    # The archive duplicates one received message as inbound_email and as
    # a CRM customer_reply event. Count only distinct original inbound emails.
    # Match to the *selected recipient*, not some other member of the company.
    inbound_originals={}
    inbound_sender_times=set()
    confirmed_outbound_times=set()
    for item in evidence:
        summary=str(item.get("summary") or "")
        kind=str(item.get("evidence_kind") or "")
        direction=str(item.get("direction") or "")
        ref=str(item.get("evidence_id") or "")
        original_email=item.get("legacy_record_type")=="inbound_email"
        automated=(bool(AUTO_REPLY.search(summary[:175])) if original_email
                   else bool(re.match(r"(?i)^\s*(?:自动回复|autoresponder|automatic reply)\s*[:|]",summary)))
        if kind=="customer_reply" and direction in ("in","inbound") and not automated:
            reply_evidence.append(item)
            if known_email and known_email in summary.lower():
                recipient_replied=True
            if PERSONAL.search(summary):
                alex_recognition=True
            if SAMPLE_INTEREST.search(summary):
                sample_discussion.append(item)
            stamp=str(item.get("observed_at") or "")[:16]
            if (known_email and known_email in summary.lower() and stamp):
                inbound_sender_times.add(stamp)
            if item.get("legacy_record_type")=="inbound_email" and stamp:
                inbound_originals[str(item.get("legacy_record_id") or item.get("evidence_id"))]=stamp
        if kind=="luoke_sales_event" and direction=="out":
            outbound.append(item)
            if ("Email MCP 确认发送成功" in summary or "报价邮件已发送" in summary
                    or "已真实发送" in summary or "已发送" in summary):
                confirmed_outbound_times.add(str(item.get("observed_at") or "")[:16])
            if SAMPLE_INTEREST.search(summary):
                sample_discussion.append(item)
            # Merely asking for samples / courier fees does not imply shipment.
            if SAMPLE_SENT.search(summary) and (
                "样品已寄" in summary or "寄出样品" in summary
                or "发出样品" in summary or re.search(r"(?:sample|samples).{0,70}(?:dispatched|shipped|delivered)",summary,re.I)
            ):
                sample_shipped.append(item)
        if kind=="luoke_quote_reference_only":
            quotes.append(item)
    confirmed_quote=bool(quotes) and any(QUOTE_DELIVERED.search(str(e.get("summary") or "")) for e in outbound)
    if sample_shipped:
        stage="sample_shipped"
    elif confirmed_quote:
        stage="quoted"
    elif sample_discussion:
        stage="sample_discussed"
    elif reply_evidence:
        stage="replied"
    else:
        stage="cold"
    if stage=="cold" and outbound:
        stage="prior_outreach"
    historical_stage=stage
    matched_originals={
        original_id for original_id,stamp in inbound_originals.items()
        if stamp in inbound_sender_times
    }
    # Explicitly conservative: a one-off inquiry, an old quotation, or a
    # reply sent by a DIFFERENT employee does not mean the selected recipient
    # remembers Alex. Multiple real exchanges and two sends are necessary.
    has_relationship=(
        len(matched_originals)>=2 and len(confirmed_outbound_times)>=2
    ) or (
        bool(sample_shipped) and len(matched_originals)>=1
        and len(confirmed_outbound_times)>=2
    )
    recipient_replied=bool(matched_originals)
    if not has_relationship:
        stage="first_touch"
    stage_records={
        "sample_shipped":sample_shipped,
        "quoted":quotes,
        "sample_discussed":sample_discussion,
        "replied":reply_evidence,
    }
    refs=list(dict.fromkeys(
        str(e.get("evidence_id") or "") for e in stage_records.get(stage, []) if e.get("evidence_id")
    ))[:8]
    quoted_codes=list(dict.fromkeys(
        code for e in quotes for code in (e.get("product_codes") or []) if code
    ))
    sampled_codes=list(dict.fromkeys(
        code for e in (sample_shipped or sample_discussion)
        for code in (e.get("product_codes") or []) if code
    ))
    return {
        "stage":stage,
        "historical_stage":historical_stage,
        "has_personal_relationship":has_relationship,
        "recipient_replied":recipient_replied,
        "actual_recipient_reply_count":len(matched_originals),
        "actual_prior_send_count":len(confirmed_outbound_times),
        "alex_recognition_evidence":alex_recognition,
        "historical_sent_quote_verified":confirmed_quote,
        "historical_sample_shipped_verified":bool(sample_shipped),
        "historical_sample_discussion":bool(sample_discussion),
        "historical_quote_reference":bool(quotes),
        "quoted_codes":quoted_codes,
        "sampled_codes":sampled_codes,
        "evidence_refs":refs,
        # No general supplier/factory provenance in the shared read-only
        # evidence projection. Do not assert same factory by default.
        "same_factory_verified":False,
        "historical_company":"LUOKE",
        "current_company":"LANJING",
        "sender":"Alex Li",
    }


def copy_for_customer(profile: dict[str, Any], contact_name: str,
                      product_codes: list[str]) -> dict[str, Any]:
    """Human-editable English copy; safe without source-factory verification."""
    name_parts=str(contact_name or "").strip().split()
    while name_parts and name_parts[0].rstrip(".").lower() in {
        "mr","mrs","ms","miss","dr","prof","m"
    }:
        name_parts.pop(0)
    recipient=name_parts[0] if name_parts else ""
    if not recipient or not re.fullmatch(r"[A-Za-z][A-Za-z'.-]{0,36}",recipient):
        recipient="Purchasing Team"
    codes=", ".join(product_codes[:3]) if product_codes else "polymer additives"
    stage=profile["stage"]
    acquainted=bool(profile.get("has_personal_relationship"))
    intro=(("This is Alex Li. We were previously in touch when I was with Qingdao Luoke Chemical. "
            if profile.get("recipient_replied")
            else "This is Alex Li. I previously corresponded with your team while I was with Qingdao Luoke Chemical. ")
           +
           "I am now with Qingdao Lanjing Chemical Co., Ltd. in China, "
           "and I would be glad to continue supporting your additive sourcing."
           if acquainted else
           "This is Alex Li from Qingdao Lanjing Chemical Co., Ltd. in China. "
           "We supply polymer additives and related materials.")
    if stage=="sample_shipped":
        focus=("I wanted to check how the earlier samples worked in your evaluation. "
               "If you would like to continue with the same manufacturer's grade, "
               "I can first reconfirm the original factory, exact specification and availability "
               "before offering an updated price or arranging further samples.")
        subject="Alex Li | Continuing our sample discussions"
    elif stage=="quoted":
        focus=(f"We previously discussed pricing for products including {codes}. "
               "I can prepare an updated quotation under Lanjing, "
               "based on your latest specifications, quantities and delivery terms.")
        subject="Alex Li | Updated quotation for polymer additives"
    elif stage=="sample_discussed" and acquainted:
        focus=(f"We previously discussed samples or testing of additives such as {codes}. "
               "I would be happy to pick up the technical discussion "
               "and check the original product source and sample arrangements with you.")
        subject="Alex Li | Continuing our sample discussion"
    elif stage=="replied" and acquainted:
        focus=(f"I wanted to reconnect about your requirements for {codes}. "
               "If there is a current project, I can provide an updated quotation "
               "or product information through Lanjing.")
        subject="Alex Li | Continuing our polymer additives discussion"
    else:
        focus=(f"We can discuss sourcing options for {codes}. "
               "If these materials are currently relevant, I would be pleased "
               "to share specifications and prepare a quotation.")
        subject="Polymer additive supply | Qingdao Lanjing Chemical"
    close=("Would an updated quotation be useful at this stage?"
           if stage in ("quoted","replied") else
           ("Would you be the right person to discuss these materials, "
            "or could you point me to the appropriate purchasing colleague?"
            if not acquainted else
            "Would you like me to check the current product options and next steps?"))
    body=(f"Dear {recipient},\n\n{intro}\n\n{focus}\n\n{close}\n\nBest regards,")
    return {"subject":subject,"body":body,
            "stage":stage,"continuity_disclosed":acquainted,
            "same_factory_claim":False}
