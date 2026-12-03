"""P0-4 source-attested high-impact claim verifier.

This small registry verifies MATERIAL commercial assertions against the
versioned, source-bound context. Regex only discovers candidate claim types;
it never penalizes an English phrase, word count, sales tone or CTA.
Trusted authorization is a structured source record, NOT model confidence.
"""
from __future__ import annotations
import re
from decimal import Decimal,InvalidOperation
import ai_evidence_provenance as SOURCE

FACT_PROOF={
    "partner_affiliation":{
        "claim_keys":{"verified_partner_relationship","verified_distribution_agreement"},
        "source_types":{"independently_verified_partner_directory",
                        "verified_official_company_website",
                        "matched_inbound_email"},
        "verification_levels":{"independently_verified",
                               "direct_buyer_confirmation",
                               "official_first_party_verified"},
        "entity":"buyer",
    },
    "supplier_certification":{
        "claim_keys":{"verified_supplier_certificate"},
        "source_types":{"verified_supplier_quality_document"},
        "verification_levels":{"owner_verified_current"},
        "entity":"LANJING",
    },
    "supplier_availability":{
        "claim_keys":{"verified_stock_availability","verified_delivery_commitment"},
        "source_types":{"owner_confirmed_supply_commitment"},
        "verification_levels":{"owner_verified_current"},
        "entity":"LANJING",
    },
}
_BRAND=re.compile(
    r"(?i)\blisted\s+(?:in|on)\s+(?:the\s+)?"
    r"([a-z][a-z0-9&. -]{1,50}?)['’]s\s+"
    r"(?:distributor|partner|representative)\s+(?:network|directory|list)")
_RELATIONSHIP=re.compile(
    r"(?i)\blisted\s+(?:in|on)\b.{0,90}"
    r"\b(?:distributor|partner|representative)\s+(?:network|directory|list)\b"
    r"|\b(?:official|exclusive|authorized)\s+"
    r"(?:distributor|partner|representative)\b"
)
_FACTORY=re.compile(
    r"(?i)\b(?:our|we\s+own|we\s+operate|our\s+company\s+owns)"
    r"\s+(?:own\s+)?(?:factory|factories|manufacturing\s+plant"
    r"|production\s+(?:plant|line))\b"
    r"|\bwe\s+(?:directly\s+)?manufacture\b"
    r"|\bfactory[- ]direct\b")
_CERT=re.compile(
    r"(?i)\b(?:REACH\s+(?:registered|compliant)|"
    r"FDA\s+(?:approved|compliant)|"
    r"UL\s*-?\s*94\s*V[- ]?0\s+(?:certified|guaranteed)|"
    r"(?:certified|guaranteed|guarantee|meets|achieves|complies\s+with)"
    r"\s+UL\s*-?\s*94\s*V[- ]?0)\b")
_STOCK=re.compile(
    r"(?i)\b(?:in\s+stock\s+(?:now|today)|"
    r"available\s+for\s+immediate\s+shipment|"
    r"guaranteed\s+(?:delivery|lead\s*time)|"
    r"ready\s+to\s+ship\s+(?:immediately|today|tomorrow))\b")
_PRICE=re.compile(
    r"(?i)\b(FOB|CIF|CFR|EXW)\b.{0,75}?"
    r"\b(USD|US\$|EUR|RMB|CNY|\$|€)\s*(\d+(?:\.\d+)?)\b")

def _bound_proof(ctx,claim_type,subject,value=""):
    rule=FACT_PROOF[claim_type]
    for e in ctx.evidence:
        if (e.statement_kind not in ("buyer_fact","supplier_capability")
                or e.claim_key not in rule["claim_keys"]
                or e.source_type not in rule["source_types"]
                or e.verification_level not in rule["verification_levels"]
                or e.subject_entity_id!=subject):
            continue
        if value:
            # A different brand's certificate/distribution evidence cannot
            # be borrowed. Require token boundary, not substring BrandA/AB.
            if not re.search(r"(?i)(?<!\w)"+re.escape(value)+r"(?!\w)",
                             e.claim_value):continue
        return True
    return False

def _grade_near_material_claim(ctx,text,position):
    """Specific grade near high-impact claim; alias resolves to seller SKU.

    Do not borrow another grade's verified document or quote merely because
    both are mentioned in the same email.
    """
    import ai_product_master_service as MASTER
    aliases=MASTER.catalogue_index(ctx.seller_catalogue)
    snippet=text[max(0,position-90):position]
    # Quote or certification claim most often follows the product grade.
    found=[]
    for alias,canonical in aliases.items():
        for m in re.finditer(r"(?i)(?<![\w])"+re.escape(alias)+r"(?![\w])",snippet):
            found.append((m.end(),canonical))
    return max(found)[1] if found else None

def _proof_for_specific_grade(ctx,claim_type,canonical,keyword):
    """Only source-bound attestation for THIS grade and claim kind counts."""
    import ai_product_master_service as MASTER
    aliases=MASTER.catalogue_index(ctx.seller_catalogue)
    tokens=[k for k,v in aliases.items() if v==canonical]
    rule=FACT_PROOF[claim_type]
    for e in ctx.evidence:
        if (e.statement_kind!="supplier_capability"
            or e.claim_key not in rule["claim_keys"]
            or e.source_type not in rule["source_types"]
            or e.verification_level not in rule["verification_levels"]
            or e.subject_entity_id!="LANJING"):
            continue
        if keyword.lower() not in e.claim_value.lower():continue
        if any(re.search(r"(?i)(?<![\w])"+re.escape(x)+r"(?![\w])",
                         e.claim_value) for x in tokens):
            return True
    return False

def _quoted_amount_supported(ctx,incoterm,currency,amount,*,grade=None):
    normalized_currency={"US$":"USD","$":"USD","€":"EUR"}
    currency=normalized_currency.get(currency.upper(),currency.upper())
    quotes=ctx.correspondence.get("quote_history") or []
    # Quote-history facts are NOT current firm offers, but a precise old
    # quote may be referenced in a human-reviewed follow-up if all details
    # match. No matching evidence => material commercial error.
    for quote in quotes:
        try:
            x=Decimal(str(quote.get("price")))
            y=Decimal(str(amount))
        except (ValueError,TypeError,InvalidOperation):continue
        source_currency=normalized_currency.get(
            str(quote.get("currency") or "").upper(),
            str(quote.get("currency") or "").upper())
        quoted_grade=str(quote.get("product_code") or "").upper()
        if (grade and quoted_grade!=grade):continue
        if (x==y and source_currency==currency and
            str(quote.get("incoterm") or "").upper()==incoterm.upper()):
            return True
    return False

_NEGATION_RE = re.compile(
    r"\b(?:not|n't|never|no|neither|rather\s+than|instead\s+of|non-)"
    r"(?:\s+(?:a|an|the|own|operate|run|be|being))*\s*$",
    re.I,
)
_QUESTION_OR_CONDITIONAL_RE = re.compile(
    r"\b(?:if|whether|need|needs|require|requires|required|requiring|"
    r"looking\s+for|seeking|let\s+us\s+know|please\s+confirm|can\s+you|"
    r"do\s+you|would\s+you|for\s+(?:your|any)|in\s+case)\b",
    re.I,
)


def verify(ctx,draft):
    text=draft.subject+"\n"+draft.body
    hard=[];soft=[]
    for fm in _FACTORY.finditer(text):
        prior=text[max(0,fm.start()-35):fm.start()]
        if not _NEGATION_RE.search(prior):
            hard.append("false_manufacturer_identity")
            break
    if _RELATIONSHIP.search(text):
        match=_BRAND.search(text)
        brand=match.group(1).strip() if match else ""
        if not brand or not _bound_proof(
            ctx,"partner_affiliation",ctx.customer_id,brand):
            # Autonomous research may read partner affiliation directly from
            # the buyer's public website; surface as a human review note instead
            # of destroying the draft.
            soft.append("unverified_buyer_partner_affiliation")
    for cert in _CERT.finditer(text):
        grade=_grade_near_material_claim(ctx,text,cert.start())
        keyword=("REACH" if "REACH" in cert.group().upper()
            else "FDA" if "FDA" in cert.group().upper() else "UL94")
        if not grade or not _proof_for_specific_grade(
            ctx,"supplier_certification",grade,keyword):
            clause_start=max(0,text.rfind("\n",0,cert.start())+1,cert.start()-90)
            clause_end=min(len(text),cert.end()+60)
            clause=text[clause_start:clause_end]
            if _QUESTION_OR_CONDITIONAL_RE.search(text[clause_start:cert.start()]) or "?" in clause:
                soft.append("regulatory_inquiry_requires_human_review")
            else:
                hard.append("unsupported_regulatory_or_technical_performance")
    for stock in _STOCK.finditer(text):
        grade=_grade_near_material_claim(ctx,text,stock.start())
        if not grade or not _proof_for_specific_grade(
            ctx,"supplier_availability",grade,"availability"):
            hard.append("unverified_stock_or_delivery_commitment")
    for match in _PRICE.finditer(text):
        term,currency,amount=match.groups()
        grade=_grade_near_material_claim(ctx,text,match.start())
        if not grade or not _quoted_amount_supported(
                ctx,term,currency,amount,grade=grade):
            hard.append("unverified_commercial_price")
        else:
            soft.append("historical_quote_requires_current_owner_confirmation")
    risks=draft.writing_decision.get("actual_risks") or []
    if isinstance(risks,list):
        risk_text=" ".join(str(x).lower() for x in risks)
        if _RELATIONSHIP.search(text) and any(
                token in risk_text for token in (
                "identity mismatch","same legal entity","company name difference",
                "legal entity","relationship unverified","主体","名称差异",
                "关系尚未","关联尚未")):
            soft.append("model_reported_legal_entity_conflict_in_material_claim")
    return list(dict.fromkeys(hard)),list(dict.fromkeys(soft))
