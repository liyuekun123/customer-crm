"""Purpose-first, human-sounding first-touch writing guidance.

This is a drafting strategy, not a contact permission, product-grade authority
or another customer application-keyword gate. Textual quality observations are
advisory only; deterministic CRM restrictions remain in existing services.
"""
from __future__ import annotations
import re

VERSION="first-touch-value-led-writing-v4-human-voice"

def _role(contact, recipient_grade_verified=False):
    role=(" ".join(str(contact.get("role_class") or "").casefold().split())
          +" "+" ".join(str(contact.get("role") or "").casefold().split()))
    if not recipient_grade_verified:
        return "referral_gateway"
    if re.search(r"(?:\b|^)(?:r&d|technical|engineering|研发|技术)(?:\b|$)",role,re.I):
        return "technical_contact"
    return "purchasing_contact"

def brief(contact, *, recipient_grade_verified=False, allowed_products=None,
          category_only_families=None, identity_context=None):
    """Offer role-based starting points; the writer chooses the actual goal."""
    from contact_identity_policy import person_name
    role=_role(contact or {},recipient_grade_verified)
    has_sku=bool(allowed_products)
    target_name=(
        str((identity_context or {}).get("target_person_name") or "").strip()
        or person_name((contact or {}).get("name"))
    )
    if role=="referral_gateway" and target_name:
        primary=(f"Address {target_name} directly by name to start a relevant "
                 "commercial conversation (even if the mailbox is a company/shared inbox; "
                 "do not use '<Company> Team' or generic forwarding-request phrasing).")
        cta=(f"Write directly to {target_name} around their business and relevant "
             "additive supply options, giving them a practical reason to reply "
             "without framing the note as a generic gatekeeper referral request.")
        subject="Use a factual product/application-linked supplier subject."
        depth="Include meaningful product or application detail where evidenced."
        role="named_business_contact"
    elif role=="referral_gateway":
        primary="Introduce a commercially relevant supplier offer worth forwarding to the responsible raw-material purchasing or formulation contact."
        cta=("Ask to forward this email to raw-material purchasing or the "
             "relevant formulation/technical colleague. Optionally allow an "
             "equally easy alternative: provide the correct business email. "
             "Referral is the low-friction next action, not a substitute for a meaningful supplier offer.")
        subject=("A brief supplier introduction with a useful additive-family "
                 "or application cue; an optional 'purchasing / formulation "
                 "contact' phrase is natural. Do NOT require 'supply' as the "
                 "first word or pretend the recipient requested an RFQ.")
        depth="Keep technical depth proportionate. Explain relevant genuine product families or grades and a practical reason for purchasing to engage; application alone is not a supply offer."
    elif role=="technical_contact":
        primary="Open a technical conversation about a relevant additive family."
        cta="Consider a useful application or formulation question when it advances the conversation."
        subject="An application-linked additive supplier introduction, no made-up demand."
        depth=("Technical context can be meaningful but avoid formula and "
               "performance caveats until the contact requests evaluation.")
    else:
        primary="Introduce a credible additional sourcing option to purchasing."
        cta=("Offer something commercially relevant to their product line "
             "and invite the easiest useful response, such as whether they "
             "are considering suppliers or need information on a grade. "
             "A warm, contextual purchasing question beats a robotic "
             "'Are these grades relevant?' or a supplier-evaluation script. "
             "Don't assume a confirmed buying need, yet don't sound afraid "
             "to make an ordinary supply offer.")
        subject="A clear supplier/category subject, without posing as a buyer seeking quotation."
        depth="Prefer supply relevance and support over premature formulation conditions."
    return {
        "version":VERSION,
        "authority":"Advisory suggestions only. Infer the actual objective and recipient role from current correspondence and research; explicit human instructions and confirmed facts take precedence.",
        "recipient_role":role,
        "single_commercial_goal":primary,
        "primary_call_to_action":cta,
        "subject_direction":subject,
        "technical_depth":depth,
        "grade_policy":("A genuine active Lanjing SKU can be introduced as "
                        "our supply option, never as a proven buyer grade."
                        if has_sku else
                        "The shortlist can be empty. Select relevant authentic "
                        "seller grades or product families from the active "
                        "catalogue without inventing buyer formulations."),
        "family_hints":list(category_only_families or [])[:3],
        "truthful_value_options":(
            "Present Lanjing as a specialist polymer-additive SUPPLIER: relevant "
            "grades, product/specification discussion, commercially practical "
            "quotations and reliable delivery communication, supported by real "
            "quality documents when available. Internal manufacturer sourcing "
            "is background context, NOT a selling phrase to volunteer in the "
            "opening or supplier introduction. "
            "Choose the buyer benefit most relevant to this contact, not a "
            "laundry list. A natural opener is simply 'I'm [verified name] from "
            "Qingdao Lanjing Chemical. We supply polymer additives for [relevant "
            "application].' Adapt freely, do NOT use a fixed template. "
            "Do NOT volunteer a trader label or imply a factory; "
            "answer direct business-model questions truthfully. Progress toward "
            "a useful inquiry, sample discussion or quotation if the buyer "
            "signals a real need. Never promise missing documentation, "
            "guaranteed performance, inventory or unverified certificates."),
        "style":(
            "Use an experienced, tactful SALES voice, not a compliance reviewer "
            "or a catalogue narrator. A true sentence is not necessarily a "
            "useful sales sentence: connect the customer's business to a "
            "practical offer and reason to reply. Do not describe how we "
            "source from manufacturers unless the buyer specifically asks "
            "about the supply model. Avoid clumsy literalism, "
            "isolated factual declarations, a stock 'I noticed' opening and "
            "robotic qualification questions. No prescribed word, product "
            "or question counts. Keep uncertainty and risk review internal, "
            "without defensive caveat paragraphs. Do not volunteer a "
            "'trading supplier' label or invent a factory. Make the next step "
            "worth taking and adapt to the conversation; the unified "
            "provider_writing_policy owns final customer-facing prose.")
    }

_REFERRAL_ACTION=(r"\b(?:forward(?:ing)?|refer(?:ring)?|connect(?:ing)?|"
                 r"introduc(?:e|ing)|direct(?:ing)?|point me to|put me in touch|"
                 r"share|provide|give|send|recommend|tell me|let me know|"
                 r"(?:may|could|can) i have|who handles|which colleague)\b")
_REFERRAL_ROLE=(r"\b(?:purchas(?:e|ing|er|ers)?|procure(?:ment)?|sourcing|"
               r"raw[- ]materials?|technical|formulat(?:ion|ing)?|"
               r"compound(?:ing|er)?|buyer|buyers|materials team)\b")

def has_referral_request(body):
    """Recognize a low-friction role referral in natural business language.

    No mandatory wording, question-mark count or 'forward this introduction'
    template. Recipient role and a request to find them must share a sentence.
    """
    for sentence in re.split(r"(?<=[?.!])\s+|\n{2,}",str(body or "")):
        phrase=" ".join(sentence.split())[:400]
        if (re.search(_REFERRAL_ACTION,phrase,re.I)
                and re.search(_REFERRAL_ROLE,phrase,re.I)):
            return True
    return False

_CAVEAT=(r"(?:depending on|subject to|requires? (?:a |further |technical )?review|"
         r"would require|formulation (?:and|or)|service conditions|technical requirements)")

_PROCESS_OPENING=re.compile(
    r"\bfor\s+(?:(?:an?|the|your|potential|initial)\s+){0,3}"
    r"(?:[A-Z]{1,6}-?[0-9]{2,6}[A-Z0-9-]*\s+)?"
    r"(?:supplier|vendor|manufacturer)\s+(?:evaluation|assessment|review)\b",
    re.I)
_PROCESS_COMPARISON=re.compile(
    r"\b(?:compare|assess|benchmark)\s+"
    r"(?:different |multiple |available )?"
    r"(?:manufacturer|supplier|vendor)\s+specifications?"
    r".{0,110}\bagainst\s+(?:your|the)\s+"
    r"(?:purchasing\s+)?(?:requirements?|standards?|specifications?)\b",
    re.I|re.S)
_PROCESS_DIFFERENCES=re.compile(
    r"\bhighlight\s+(?:the\s+)?differences?\s+for\s+"
    r"(?:your\s+)?(?:review|assessment|evaluation)\b",re.I)
_META_INTRO=re.compile(
    r"\bprompted\s+(?:this\s+introduction|me\s+to\s+introduce)\b",
    re.I)

HUMAN_VOICE_TIPS={
    "premature_supplier_evaluation_opening":
        "客户尚未确认采购，先问相关性，不要一开头就介绍供应商评估流程",
    "bureaucratic_specification_comparison":
        "这段像内部规格对比报告；先确认客户是否采购，再按需提供资料或比较",
    "unnatural_meta_introduction":
        "开头过于书面，建议直接说注意到客户的具体产品或应用",
}


def human_voice_advisories(subject, body, *, stage="first_touch",
                           confirmed_evaluation_request=False):
    """Point out customer-facing process jargon, NEVER block or rewrite text.

    Staging comes from confirmed messages, not whether the draft says
    'evaluation'. A buyer-requested evaluation is appropriate business English.
    These flags are only editing advice, NOT an approval/product/send gate.
    """
    if stage!="first_touch" or confirmed_evaluation_request:
        return []
    raw=str(body or "").split("Best regards,",1)[0][:12000]
    notes=[]
    if _PROCESS_OPENING.search(raw):
        notes.append("premature_supplier_evaluation_opening")
    if _PROCESS_COMPARISON.search(raw) or _PROCESS_DIFFERENCES.search(raw):
        notes.append("bureaucratic_specification_comparison")
    if _META_INTRO.search(raw):
        notes.append("unnatural_meta_introduction")
    return notes


def human_voice_review(subject,body,*,stage="first_touch"):
    return [{"code":code,"label":HUMAN_VOICE_TIPS[code]}
            for code in human_voice_advisories(subject,body,stage=stage)]


def quality_advisories(subject,body,*,role="referral_gateway"):
    """Soft editing hints only, not blocked drafts or proof of reply rates."""
    raw=str(body or "")
    notices=[]
    caveat_count=len(re.findall(_CAVEAT,raw,re.I))
    if role=="referral_gateway" and caveat_count>=3:
        notices.append("overexplained_technical_uncertainty_in_referral_email")
    if role=="referral_gateway" and re.search(
            r"forward (?:this )?introduction",raw,re.I):
        notices.append("abstract_referral_ask")
    if re.search(r"\bAny specific recommendation would require\b",raw,re.I):
        notices.append("unnecessary_prequalification_sentence")
    if role=="referral_gateway" and not has_referral_request(raw):
        notices.append("gateway_missing_concrete_referral_request")
    # Quality observations only, never approval/send restrictions:
    # the seller's actual distribution model is an internal fact, not
    # a necessary introductory label.
    if re.search(r"\b(?:trading[\s-]+(?:supplier|company|business)|middleman)\b",
                 raw,re.I):
        notices.append("unnecessary_trading_identity_label")
    # Flag a vague standalone sales request when no recipient benefit
    # or concrete follow-up is supplied; legitimate customer replies need
    # not include any new sales CTA.
    abstract_ask=re.search(
        r"\b(?:would you be open to discussing|"
        r"would you be interested in considering|"
        r"would you consider (?:an?|our) (?:additional |alternative )?source)",
        raw,re.I)
    tangible_value=re.search(
        r"\b(?:TDS|SDS|COA|technical (?:documents?|documentation|data)|"
        r"specifications?|quotation|quoting|quote|samples?|"
        r"grade requirements?|technical data sheet)\b",
        raw,re.I)
    if abstract_ask and not tangible_value:
        notices.append("vague_discussion_cta_without_next_step_value")
    notices.extend(human_voice_advisories(subject,body))
    return notices
