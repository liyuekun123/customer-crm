"""P0-3 portable evidence-origin policy: claims != source certificates.

A buyer statement is not the same thing as a supplier capability, a product
research hypothesis or a verified technical/application fit. No model may
promote an external Agent intake to a first-hand buyer statement.
"""
from __future__ import annotations

import re
from email.utils import parseaddr

DIRECT_CARD_SOURCE="owner_supplied_handwritten_business_card_v1"
DIRECT_CARD_STATUS="owner_confirmed_card_notes"

def owner_attested_card(card,customer_id,owner_user_id):
    return bool(
        card.get("customer_id")==customer_id and
        card.get("owner_user_id")==owner_user_id and
        card.get("source_kind")==DIRECT_CARD_SOURCE and
        card.get("source_status")==DIRECT_CARD_STATUS and
        str(card.get("confirmed_at") or "").strip()
    )

def email_address(raw):
    return parseaddr(str(raw or ""))[1].strip().lower()

def verified_buyer_inbound(message,customer_id,contact_rows,customer_domain):
    """Match an already-matched inbound to THIS customer's contact identity.

    Mailbox match_status alone is not proof an unrelated sender is a
    representative of the customer. This avoids cross-entity bleed and
    does not claim to verify SPF/DKIM or external legal authority.
    """
    if (message.get("customer_id") not in (None,customer_id) or
            message.get("match_status") not in (None,"matched","applied")):
        return False
    if str(message.get("kind") or "").lower() in (
        "bounce","delivery_status","auto_reply","out_of_office","spam"):
        return False
    sender=email_address(message.get("from_addr"))
    if "@" not in sender:return False
    contact_emails={email_address(c.get("email"))
                    for c in contact_rows if c.get("customer_id")
                    in (None,customer_id)}
    if sender in contact_emails:return True
    domain=str(customer_domain or "").strip().lower().removeprefix("www.")
    return bool(domain and sender.rsplit("@",1)[-1]==domain)

def normalize_legal_name(value):
    return re.sub(r"[^a-z0-9]+","",str(value or "").casefold())

def intake_bound_to_customer(intake,customer):
    """No third-party profile may silently replace this CRM legal entity."""
    origin_name=normalize_legal_name(intake.get("name"))
    company_name=normalize_legal_name(customer.get("name"))
    aliases=str(customer.get("aliases") or "")
    legal_names={company_name,*(
        normalize_legal_name(x) for x in re.split(r"[,;|]+",aliases) if x.strip())}
    # Name is mandatory for outside profiles, and any supplied company
    # domain must not contradict the actual CRM customer domain.
    if not origin_name or origin_name not in legal_names:
        return False
    src_domain=str(intake.get("domain") or "").strip().lower().removeprefix("www.")
    canonical_domain=str(customer.get("domain") or "").strip().lower().removeprefix("www.")
    return not (src_domain and canonical_domain and
                src_domain!=canonical_domain)

def official_site_bound(finding,customer_domain):
    """Only same exact official host is a bounded signal, not group inference."""
    host=str(finding.get("site") or "").strip().lower()
    host=re.sub(r"^https?://","",host).split("/",1)[0].removeprefix("www.")
    domain=str(customer_domain or "").strip().lower().removeprefix("www.")
    return bool(host and domain and host==domain)

def valid_partner_attestation(evidence,customer_id,brand):
    if not brand or not customer_id:return False
    allowed_source={"independently_verified_partner_directory",
                    "verified_official_company_website",
                    "matched_inbound_email"}
    allowed_level={"independently_verified","direct_buyer_confirmation",
                   "official_first_party_verified"}
    return bool(
        evidence.statement_kind=="buyer_fact" and
        evidence.claim_key in ("verified_partner_relationship",
                               "verified_distribution_agreement") and
        evidence.source_type in allowed_source and
        evidence.verification_level in allowed_level and
        getattr(evidence,"subject_entity_id",None)==customer_id and
        str(brand).strip().lower() in evidence.claim_value.lower()
    )
