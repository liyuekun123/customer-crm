"""Shared recipient preference for NEW outreach, never for an existing RFC thread.

Evidence of purchasing responsibility outranks a person's name; generic
mailboxes are last-resort referral routes, with info above sales. This is
selection advice, not contact verification or permission to send.
"""
from __future__ import annotations
import re

GENERIC_INFO = frozenset(("info", "contact", "office", "enquiry", "inquiry", "hello", "general", "contacto", "contato"))
GENERIC_SALES = frozenset(("sales", "sale", "export", "marketing", "mktg",
                           "salesinquiry", "salesenquiry", "salesinquiries",
                           "product_sales", "product.sales", "poinquiry",
                           "sales-info", "sales_inquiry", "sales.enquiry",
                           "exportsales", "export.sales", "export_sales"))
# A mailbox such as sales-team@ or sales01@ is still an outbound SALES
# department even if importer metadata incorrectly labels it purchasing.
SALES_MAILBOX_ALIAS = re.compile(
    r"^(?:sales?|export|exportsales|marketing|mktg|poinquiry|"
    r"product[._-]?sales)(?:[._-][a-z0-9_-]+|[0-9]+)?$",re.I)
OTHER_GENERIC = frozenset(("support", "admin", "service", "mail"))
BUYER = re.compile(r"procure|purchas|sourc|buyer|buying|supply.chain|采购|購買|구매|satın.?alma|satinalma|compras|achats?|acquisti|zakupy|achizi[tț]ii|pengadaan|مشتريات", re.I)
RELATED = re.compile(r"technical|r.?&.?d|research|product.develop|engineer|quality|production|manufacturing|研发|技术|生产|质量", re.I)
MANAGEMENT = re.compile(r"manag|director|chief|ceo|founder|owner|总经理|老板", re.I)
BUYER_ALIAS = re.compile(
    r"(?:purchase|purchasing|procurement|sourcing|buyer|buying|"
    r"supply[._-]?chain)(?:[._-].*)?\Z",re.I)
TECH_ALIAS = re.compile(
    r"(?:technical|technology|engineering|rnd|r[._-]?d|lab|"
    r"research|development|quality)(?:[._-].*)?\Z",re.I)
UNSUITABLE = re.compile(r"human.resources|recruit|reception|press|legal|media|hr.department|招聘", re.I)
SALES_ROLE = re.compile(
    r"\b(?:product\s+sales(?:\s+inquiries)?|sales|export\s+sales|"
    r"sales\s+(?:inquiry|enquiry|inquiries|department|team))\b|销售",re.I)
PRODUCT_SALES_PAGE = re.compile(r"product\s+sales\s+inquir(?:y|ies)",re.I)


def classification(contact: dict) -> str:
    """Business purpose only; MX/verified timestamps NEVER affect ranking.

    A company's outbound product-sales enquiry desk is not its purchasing
    function, regardless of mailbox reachability, primary flag or last import.
    """
    email=str(contact.get("email") or "").strip().lower()
    local=email.partition("@")[0]
    role=" ".join(str(contact.get(k) or "") for k in ("role","job_title","department","role_class"))
    name=str(contact.get("name") or "").strip()
    kind=str(contact.get("email_type") or "").lower()
    note=" ".join(str(contact.get(k) or "")[:2200] for k in ("notes","source_text","gateway_reason","role_reason"))
    role_type=str(contact.get("role_type") or "").lower()
    if UNSUITABLE.search(role):return "unsuitable"
    departmental_name=bool(re.search(
        r"\b(?:team|department|desk|inquiries|contact|enquiries)\b|部门|团队",
        name,re.I))
    if local in GENERIC_SALES or SALES_MAILBOX_ALIAS.fullmatch(local) or (
        (not name or kind in {"general","department"} or departmental_name)
        and (SALES_ROLE.search(role) or PRODUCT_SALES_PAGE.search(note) or role_type=="sales_referral")
    ):
        return "sales_department"
    if local in GENERIC_INFO:return "general_inquiry"
    if local in OTHER_GENERIC:return "other_department"
    named=bool(name and email and kind not in {"general","department","unknown"} and "@" not in name and not departmental_name)
    # Explicit functional mailbox alias supports a departmental ROUTE,
    # never a named purchasing employee or a proven demand signal.
    if BUYER_ALIAS.fullmatch(local):return "procurement_department"
    if TECH_ALIAS.fullmatch(local):return "technical_department"
    if BUYER.search(role) or role_type in ("procurement","supply_chain"):
        return "named_procurement" if named else "procurement_department"
    if named and (RELATED.search(role) or role_type in ("technical","rd","product")):return "named_technical"
    if named and (MANAGEMENT.search(role) or role_type=="management"):return "named_management"
    if named:return "named_business"
    if RELATED.search(role) or role_type in ("technical","rd","product"):return "technical_department"
    return "uncategorized"


def priority(contact: dict) -> tuple[int, str]:
    email = str(contact.get("email") or "").strip().lower()
    ranks={
        "named_procurement":0,"procurement_department":2,
        "named_technical":3,"technical_department":5,
        "named_management":6,"named_business":8,
        "uncategorized":12,"other_department":18,
        "general_inquiry":20,"sales_department":30,
        "unsuitable":90,
    }
    return (ranks[classification(contact)],email)


def cold_referral_eligible(contact: dict) -> bool:
    """Autonomous new-outreach/referral route only, NOT existing sent threads.

    A provider's SALES desk sells *its own* products. A working MX, historical
    referral tag or primary flag cannot turn that into a sourcing buyer.
    Keep the contact as research evidence; never auto-cold-email it.
    """
    return classification(contact) not in ("sales_department","unsuitable")


def prospect_referral_eligible(contact: dict) -> bool:
    """Prospect channel policy: sales-role referrals are not new buyer routes.
    Preserve discovery records for audit; do not change verification/DNC.
    A named business-card contact is handled by the separate card provenance
    path, not an invented prospect sales referral.
    """
    return (cold_referral_eligible(contact)
            and str(contact.get("role_type") or "").lower()!="sales_referral")

def prospect_rank(contact: dict) -> tuple:
    return priority(contact)

def is_shared_mailbox(email) -> bool:
    local=str(email or "").strip().lower().partition("@")[0]
    return bool(local in GENERIC_INFO|GENERIC_SALES|OTHER_GENERIC
                or SALES_MAILBOX_ALIAS.fullmatch(local) or BUYER_ALIAS.fullmatch(local)
                or TECH_ALIAS.fullmatch(local))

def original_card_route(conn, customer_id, contact,*,repository=None):
    """Exact source-row match, not merely the text 'card' in a note."""
    source=str(contact.get("source") or "")
    if not (source.startswith("Customer Intake business card:") or source.startswith("External Agent API:")):
        return False
    from lanjing_intake_trial_service import _card_contact
    return _card_contact(conn,{"id":customer_id},contact,repository=repository)


def original_material_route(conn, customer_id, contact,*,repository=None):
    """Exact owner-source contact, distinct from any later research."""
    from lanjing_intake_trial_service import _original_claim
    return bool(str(contact.get("source") or "").startswith(("Customer Intake business card:","Customer Intake original material:","External Agent API:"))
                and _original_claim(conn,customer_id,contact,repository=repository))

def effective_prospect_role(contact: dict) -> str:
    purpose=classification(contact)
    if not prospect_referral_eligible(contact):return "sales_referral" if purpose=="sales_department" else "unknown"
    if purpose in ("general_inquiry","other_department"):return "general"
    return str(contact.get("role_type") or "unknown")
