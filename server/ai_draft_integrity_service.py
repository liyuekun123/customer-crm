"""Layer 3 portable content-integrity review (NEVER approval/send authority).

Independent of CRM DB/provider. CRM still applies all current owner/recipient,
DNC, RFC parent, commercial price/attachments, human approval, content hash
and SMTP preflight at actual approval / dispatch. Do NOT duplicate SMTP.
"""
from __future__ import annotations
import re
import ai_commercial_contracts as C

class ReviewError(ValueError):pass

_GRADE=re.compile(r"(?<![a-z0-9])(?:AO|HALS|UV|FR)[- ]\d{2,5}[a-z0-9-]*",re.I)
def _catalog_aliases(c):
    import ai_product_master_service as MASTER
    return set(MASTER.catalogue_index(c.seller_catalogue))

# Material assertions about a buyer's third-party commercial affiliation
# require corroborated evidence. This is a FACT risk, not an English style
# or word-count quota. A model-discovered directory entry is not, by itself,
# proof that a similar-named entity is this CRM's legal customer.
def _provider_risk_codes(proposal):
    flags=proposal.writing_decision.get("actual_risks") or []
    if not isinstance(flags,list):return []
    # Model's own risk report is useful for a HUMAN reviewer. It must not
    # grant fact authority or become a blanket hard gate by itself.
    codes=[]
    for note in flags[:10]:
        value=str(note or "").lower()
        if any(phrase in value for phrase in (
            "legal entity","identity mismatch","same legal entity",
            "company name difference","buyer entity","法人","主体","名称差异",
            "关联尚未","relationship unverified","关系尚未")):
            codes.append("provider_reported_identity_or_affiliation_risk")
        else:
            codes.append("provider_reported_fact_review_advisory")
    return list(dict.fromkeys(codes))


def _advisories(subject,body,stage):
    notes=[]
    if stage=="first_touch":
        import first_touch_subject_policy as SUBJECT
        notes.extend(SUBJECT.subject_quality_advisories(subject))
    try:
        import first_touch_commercial_writing as VOICE
        # This is a read-only suggestion; regex confidence is not an
        # objective quality score or blocker.
        notes.extend("human_voice:"+str(x)
                     for x in VOICE.human_voice_advisories(body))
    except (AttributeError,TypeError):
        pass
    # Do NOT judge usefulness on mandatory number of SKUs or questions.
    return list(dict.fromkeys(notes))

def review(context,proposal)->C.DraftReviewV1:
    try:
        c=(context if isinstance(context,C.CommercialContextV1)
           else C.CommercialContextV1.from_dict(context))
        d=(proposal if isinstance(proposal,C.DraftProposalV1)
           else C.DraftProposalV1(**proposal))
    except (TypeError,KeyError,ValueError) as exc:
        raise ReviewError("invalid input contract: "+str(exc)) from exc
    if d.context_hash!=c.context_hash or d.customer_id!=c.customer_id:
        raise ReviewError("different customer or stale context snapshot")
    if d.channel!=c.channel or d.stage!=c.stage:
        raise ReviewError("stage/channel mismatch")
    hard=[]
    text=d.subject+"\n"+d.body
    if not d.subject.strip():hard.append("subject_missing")
    if c.stage=="first_touch":
        if re.match(r"(?i)^re\s*:",d.subject.strip()):
            hard.append("invented_first_touch_thread")
        import first_touch_subject_policy as SUBJECT
        # Buyer-voice is semantically ambiguous and has no independent
        # transport effect. Record advice but never treat a regex as proof.
    if c.stage!="first_touch":
        thread=str(c.stage_requirements.get("thread_subject") or "")
        if thread and d.subject!=thread:
            hard.append("thread_subject_mismatch")
    import ai_material_claim_registry as MATERIAL
    material_errors,material_notes=MATERIAL.verify(c,d)
    hard.extend(material_errors)
    sku=_catalog_aliases(c)
    sku_norm={s.upper().replace(" ","-") for s in sku} | {s.upper().replace("-","").replace(" ","") for s in sku}
    mentions={x.upper().replace(" ","-") for x in _GRADE.findall(text)}
    # Only check explicit SKU-like entries in selected_products; allow product
    # family names such as "Antioxidants" or "Light stabilizers".
    mentioned_selected={
        str(x).upper().replace(" ","-")
        for x in d.selected_products
        if _GRADE.fullmatch(str(x).strip())
    }
    for code in sorted(mentions|mentioned_selected):
        if code not in sku and code not in sku_norm and code.replace("-","") not in sku_norm:
            hard.append("unknown_seller_grade:"+code)
    # Do not infer buyer procurement or usage from regex word patterns.
    # Contextual claims must be evaluated by the AI with actual evidence;
    # unresolved buyer-demand ambiguity belongs in human draft review, not
    # a non-semantic hard block. Seller-catalogue/technical fact gates remain.
    # Prices and terms are controlled by actual existing quote/owner review;
    # don't hallucinate numeric offer; direct-request handling always goes
    # through the CRM commercial coverage and human approval service.
    soft_quote_advisory=False
    if c.stage=="followup" and (c.correspondence.get("quote_history") or []):
        # Sent quotes are not present-day authority for old prices/validity.
        # A *definite* promise of continuing validity is a material
        # commercial assertion; a question, negation or proposal to REQUOTE
        # is not. Only the actual quote/term evidence can authorize this.
        claim=re.search(
            r"(?i)\b(?:our|the)\s+(?:previous|original|earlier|quoted)\s+"
            r"(?:prices?|rates?|quotation|quote|offer)\s+"
            r"(?:are|is|remain|remains)\s+(?:still\s+)?"
            r"(?:valid|unchanged|applicable|binding)\b",d.body)
        if claim:
            prior=d.body[max(0,claim.start()-85):claim.start()].lower()
            uncertain=bool(re.search(
                r"\b(?:whether|if|can you confirm|please confirm|"
                r"could you check|not sure|cannot confirm|can't confirm|"
                r"we need to verify)\b",prior))
            if uncertain:
                soft_quote_advisory=True
            else:
                hard.append("unverified_historical_quote_still_valid")
    # Price, brand affiliation, company manufacturing, availability and
    # certification are verified by the structured source registry above.
    # Style/length/CTA never enter this hard fact path.
    if bool(c.delivery_constraints.get("recipient_do_not_send")):
        hard.append("recipient_do_not_contact")
    if bool(c.delivery_constraints.get("customer_stop_reason")):
        hard.append("customer_stopped")
    advisory=_advisories(d.subject,d.body,c.stage)
    from contact_identity_policy import review_greeting
    greeting_note=review_greeting(c.recipient,d.body,stage=c.stage)
    if greeting_note:advisory.append(greeting_note)
    if c.stage=="first_touch":
        import first_touch_subject_policy as SUBJECT
        if SUBJECT.misleading_supplier_subject(d.subject):
            advisory.append("possible_buyer_voice_subject")
        advisory.extend(SUBJECT.cold_supplier_body_advisories(d.body))
    if soft_quote_advisory:
        advisory.append("historical_quote_validity_requires_owner_review")
    if c.stage=="followup":
        import ai_followup_commercial_quality as COMMERCIAL_QUALITY
        # Context-specific sales value is editorial advice, never approval
        # or SMTP authority and never a fixed SKU-count/wording requirement.
        advisory.extend(COMMERCIAL_QUALITY.assess(c,d)["notes"])
    advisory.extend(material_notes)
    advisory.extend(_provider_risk_codes(d))
    return C.DraftReviewV1(
        context_hash=c.context_hash,hard_errors=list(dict.fromkeys(hard)),
        soft_advisories=advisory,ready_for_human_review=not hard,
    )

def review_crm(conn,row,context,proposal):
    """Optional CRM adapter; additive to existing SEND/approval gates, never
    a substitute for email_outbox_service.pre_send_errors()."""
    result=review(context,proposal)
    issues=list(result.hard_errors)
    import email_outbox_service as EOS
    issues.extend(EOS.mandatory_ai_source_errors(row,conn))
    return C.DraftReviewV1(
        context_hash=result.context_hash,
        hard_errors=list(dict.fromkeys(issues)),
        soft_advisories=result.soft_advisories,
        ready_for_human_review=not issues)
