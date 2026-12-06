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
                           "exportsales", "export.sales", "export_sales",
                           "vendas", "venda", "ventas", "venta", "ventasmx",
                           "comercial", "commerciale", "vertrieb", "verkauf",
                           "vendite", "ventes", "sprzedaz", "obchod", "prodej",
                           "satis", "exportacao", "exportacion"))
# A mailbox such as sales-team@, sales01@, ventas@, vendas@, ventasmx@ or
# saikosales@ is an outbound SALES department even if importer metadata
# incorrectly labels it general/purchasing. Applies only to NEW outreach,
# never to existing RFC inbound business reply threads.
SALES_SURNAME_EXCEPTIONS = frozenset((
    "rosales", "morales", "gonzales", "corrales", "canales", "perales", "casales",
))
SALES_MAILBOX_ALIAS = re.compile(
    r"^(?:"
    r"(?:sales?|export|exportsales|marketing|mktg|poinquiry|product[._-]?sales)"
    r"(?:[._-][a-z0-9_-]+|[0-9]+)?"
    r"|"
    r"(?:vendas?|ventas?|comercial|commerciale|vertrieb|verkauf|vendite|ventes|"
    r"sprzedaz|obchod|prodej|satis|exportacao|exportacion)"
    r"(?:[._-][a-z0-9_-]+|mx|br|es|de|fr|it|pl|cz|tr|eu|latam|export|dept|team|info|[0-9]+)?"
    r"|"
    r"[a-z0-9_-]{2,}sales(?:[._-][a-z0-9_-]+|[0-9]+)?"
    r")$",
    re.I,
)
PLACEHOLDER_DOMAINS = frozenset((
    "yourdomain.com", "yoursite.com", "mydomain.com",
    "domain.com", "placeholder.com", "sample.com", "website.com",
))


def _is_sales_mailbox_local(local: str) -> bool:
    if not local or local in SALES_SURNAME_EXCEPTIONS:
        return False
    return bool(local in GENERIC_SALES or SALES_MAILBOX_ALIAS.fullmatch(local))
OTHER_GENERIC = frozenset(("support", "admin", "service", "mail"))
BUYER = re.compile(r"procure|purchas|sourc|buyer|buying|supply.chain|采购|購買|구매|satın.?alma|satinalma|compras|achats?|acquisti|zakupy|achizi[tț]ii|pengadaan|مشتريات", re.I)
RELATED = re.compile(r"technical|r.?&.?d|research|product.develop|engineer|quality|production|manufacturing|研发|技术|生产|质量", re.I)
MANAGEMENT = re.compile(
    r"\b(?:ceo|cfo|coo|cto|vp|vice.president|president|managing|director|chief|"
    r"founder|owner|gm|general.manager|head.of)\b|manag|总经理|老板|管理层|管理|董事|总裁|副总|主管",
    re.I,
)
BUYER_ALIAS = re.compile(
    r"(?:purchase|purchasing|procurement|sourcing|buyer|buying|"
    r"supply[._-]?chain)(?:[._-].*)?\Z",re.I)
TECH_ALIAS = re.compile(
    r"(?:technical|technology|engineering|rnd|r[._-]?d|lab|"
    r"research|development|quality)(?:[._-].*)?\Z",re.I)
UNSUITABLE = re.compile(r"\b(?:human.resources|recruit(?:ment|er|ing)?|reception|press|legal.department|legal.counsel|media|hr.department)\b|招聘", re.I)
# Exact functional aliases and literal mailbox-bound source labels are
# objective purpose evidence, not semantic email-copy quality gates.
NONBUYER_ALIAS = re.compile(
    r"(?:investors?|investor[._-]?relations|shareholders?|securities|finance|"
    r"accounts|accounting|billing|payroll|hr|careers|recruitment|jobs|"
    r"legal|privacy|complaints|grievance|press|media)(?:[._-][a-z0-9]+)?", re.I)
NONBUYER_ROLE = re.compile(
    r"\b(?:investors?\s+(?:relations|quer(?:y|ies)|inquir(?:y|ies))|"
    r"shareholder\s+(?:relations|services)|finance(?:\s+department)?|"
    r"accounting|payroll|recruitment|human resources|legal department|"
    r"privacy officer|securities department)\b|投资者关系|股东咨询|财务部|招聘",re.I)
# Require a purpose heading immediately followed by its literal mailbox
# list. Never attribute a nearby unrelated page heading to every address.
PURPOSE_LABEL = re.compile(
    r"(?:for\s+)?(?:investors?\s+(?:relations|quer(?:y|ies)|inquir(?:y|ies))|"
    r"shareholder\s+(?:relations|queries|inquiries)|finance\s+department|"
    r"recruitment|careers|legal\s+department|privacy\s+inquiries)"
    r"\s*(?:(?:please\s+)?(?:mail|email|write|contact)\s*(?:to)?\s*)?[:–-]\s*",
    re.I)
MAIL = re.compile(r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9.-]+\.[a-z]{2,}",re.I)

def nonbuyer_purpose(contact: dict) -> str | None:
    email=str(contact.get("email") or "").strip().lower()
    if not email:return None
    local, _, email_domain = email.partition("@")
    if email_domain in PLACEHOLDER_DOMAINS:
        return "placeholder_template_domain"
    role=" ".join(str(contact.get(k) or "") for k in ("role","job_title","department","role_class"))
    if NONBUYER_ALIAS.fullmatch(local):return "explicit_nonbuyer_mailbox_alias"
    if contact.get("role_class")=="非采购用途":return "documented_nonbuyer_role"
    # A statutory legal representative may be a genuine managing owner;
    # mixed purchasing/finance responsibilities need commercial review.
    if (NONBUYER_ROLE.search(role) or UNSUITABLE.search(role)) and not re.search(r"\b(?:procurement|purchasing|purchase|sourcing|buyer|buying|supply.chain)\b|采购|購買",role,re.I):
        return "explicit_nonbuyer_role"
    for key in ("source_text","excerpt","notes"):
        raw=str(contact.get(key) or "")[:5000]
        for label in PURPOSE_LABEL.finditer(raw):
            rest=raw[label.end():label.end()+500]
            # Only a contiguous list of literal addresses; stop at any
            # unrelated words or next heading.
            while True:
                m=MAIL.match(rest)
                if not m:break
                if m.group(0).lower()==email:return "literal_nonbuyer_source_label"
                rest=re.sub(r"^[\s,;/&]+","",rest[m.end():])
    return None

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
    if nonbuyer_purpose(contact) or (not email and UNSUITABLE.search(role)):return "unsuitable"
    departmental_name=bool(re.search(
        r"\b(?:team|department|desk|inquiries|contact|enquiries)\b|部门|团队",
        name,re.I))
    if _is_sales_mailbox_local(local) or (
        (not name or kind in {"general","department"} or departmental_name)
        and (SALES_ROLE.search(role) or PRODUCT_SALES_PAGE.search(note) or role_type=="sales_referral")
    ):
        return "sales_department"
    if local in GENERIC_INFO:return "general_inquiry"
    if local in OTHER_GENERIC:return "other_department"
    named=bool(name and email and kind not in {"general","department"} and "@" not in name and not departmental_name)
    # Explicit functional mailbox alias supports a departmental ROUTE,
    # never a named purchasing employee or a proven demand signal.
    if BUYER_ALIAS.fullmatch(local):return "procurement_department"
    if TECH_ALIAS.fullmatch(local):return "technical_department"
    role_or_name = f"{role} {name}" if (named and not role.strip()) else role
    if BUYER.search(role_or_name) or role_type in ("procurement","supply_chain"):
        return "named_procurement" if named else "procurement_department"
    if named and (MANAGEMENT.search(role_or_name) or role_type=="management"):return "named_management"
    if named and (RELATED.search(role_or_name) or role_type in ("technical","rd","product")):return "named_technical"
    if named:return "named_business"
    if RELATED.search(role) or role_type in ("technical","rd","product"):return "technical_department"
    return "uncategorized"


def priority(contact: dict) -> tuple[int, str]:
    email = str(contact.get("email") or "").strip().lower()
    ranks={
        "named_procurement":0,"named_management":1,
        "procurement_department":2,
        "named_technical":3,"technical_department":5,
        "named_business":6,
        "general_inquiry":12,"other_department":18,
        "uncategorized":20,"sales_department":30,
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
                or _is_sales_mailbox_local(local) or BUYER_ALIAS.fullmatch(local)
                or TECH_ALIAS.fullmatch(local) or NONBUYER_ALIAS.fullmatch(local))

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
