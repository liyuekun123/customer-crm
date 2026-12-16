"""Bounded, independently auditable PUBLIC procurement-contact discovery.

This stage is research only. Search indexing != verified employment, mailbox
ownership, purchasing demand, or permission to send. No CRM email mutations.
"""
from __future__ import annotations
from contact_identity_policy import mailbox_kind

import datetime as dt
import http.client
import io
import ipaddress
import json
import re
from urllib.parse import urlparse,urljoin

import httpx

import prospect_web_search as SEARCH
import prospect_website_research as PWR
import lanjing_contact_research_context as RESEARCH_CONTEXT
import lanjing_contact_priority as PURPOSE
from db import IdGen, now_str
from importers.common import role_class_of

VERSION="public-procurement-evidence-v3-ai-pdf-rosters"
SOURCE_PREFIX="External Agent API:public_procurement_research:"
MAX_QUERIES=6
MAX_RESULTS_PER_QUERY=4
MAX_DOCUMENT_FETCH=10
MAX_AI_DOCUMENT_FETCH=8
# run_batch outcomes that did no AI/search work and must not use a slot.
FREE_PREGATE_ACTIONS=frozenset({"deferred","business_evidence_wait",
    "reused_verified_buyer_route","superseded","identity_hold"})
# Replaying a prior completed Provider receipt must not consume a second
# *new-model-execution* research slot. Unknown or failed outcomes still count:
# ambiguity must never be an excuse to bypass the owner's daily budget.
MAX_NEW_PROVIDER_RESEARCH_CALLS_PER_DAY=12
NO_NEW_PROVIDER_EXECUTION_SOURCES=frozenset({
    "cached","verified_prior_provider_receipt_replay","deduplicated_no_call",
})
BUYER=re.compile(r"\b(?:procurement|purchasing|purchase|sourcing|buyer|buying|"
                 r"supply[\s_-]?chain|commercial[\s_-]?(?:head|manager)|"
                 r"head of (?:materials|purchase|procurement)|"
                 r"raw.material (?:procurement|purchasing))\b",re.I)
NAME_ROLE=re.compile(
    r"\b([A-Z][a-z]{2,}\s+[A-Z][a-z]{2,}(?:\s+[A-Z][a-z]{2,})?)"
    r"\s*[,;:\-\u2014]?\s*(?:\b(?:group\s+)?(?:head\s+of\s+)?"
    r"(?:purchase|procurement|purchasing|sourcing|supply\s+chain|commercial)"
    r"(?:\s+(?:head|manager|director|officer))?\b)",re.I)
# Detection is broad; sender eligibility is a separate independent gate.
# In particular, a manager in R&D, production or general management is a
# valuable *lead* even without a published personal mailbox.
NAMED_RELEVANT_ROLE=re.compile(
    r"\b(?P<name>(?-i:[A-Z][a-z]{1,}(?:\s+[A-Z][a-z]{1,}){1,3}))"
    r"\s*[,;:\-–—]?\s*"
    r"(?P<role>(?:(?:Group|Senior|Chief|Head|Assistant|Deputy)\s+)?"
    r"(?:Procurement|Purchasing|Purchase|Sourcing|Supply Chain|"
    r"Raw Materials|Technical|Technology|R\s*&\s*D|Research and Development|"
    r"Research|Production|Manufacturing|Operations|Quality|"
    r"Business|Commercial|Managing|General|Sales\s*&\s*Marketing|"
    r"Sales and Marketing|Marketing|Sales)"
    r"(?:\s+(?:Department|Manager|Director|Head|Lead|Officer|"
    r"Engineer|Executive|Specialist|Coordinator))?)\b",re.I)
_NON_PERSON_PREFIX={"LTD","LIMITED","PRIVATE","PVT","MR","MRS","MS",
                    "COMPANY","INDUSTRIAL","SDN","BHD","GROUP"}
# Page labels, cookie controls, titles and subject headings are not personal
# names. These only suppress false positives in regex fallback; AI's literal
# multilingual original-source evidence path does not depend on them.
_NON_PERSON_WORDS={
    "position","contact","person","business","enquiry","inquiry",
    "managing","director","sales","marketing","technical","research",
    "development","production","manager","executive","chief","office",
    "preferences","statistics","functional","essential","necessary",
    "cookies","cookie","policy","consent","legitimate","interest",
    "services","service","flexible","packaging","global","newsletter",
    "read","more","privacy","the","our","company","website","group",
    "purchase","procurement","department","customer","account","settings",
}
_LABELLED_DIRECTORY_PERSON=re.compile(
    r"\b(?:Chief Executive|Business Enquiry|Business Contact Person|Contact Person)"
    r"\s+(?P<name>(?-i:[A-Z][a-z]{1,}(?:\s+[A-Z][a-z]{1,}){1,2}))"
    r"\s+(?:CEO\s+Position|Business\s+Contact\s+Person\s+Position|Position)"
    r"\s+(?P<role>Managing Director|Business Director|"
    r"Sales\s*(?:&|and)\s*Marketing\s*Manager|"
    r"Procurement Manager|Purchasing Manager|Technical Director|"
    r"Production Manager|R\s*&\s*D\s*Manager)\b",re.I)
_UPPERCASE_PERSON_ROLE=re.compile(
    r"\b(?:Mr\.?\s+|Mrs\.?\s+|Ms\.?\s+)?"
    r"(?P<name>(?:[A-Z]{2,}\s+){1,3}[A-Z]{2,})\s+"
    r"(?P<role>(?:Business|Technical|Managing|General|Production|"
    r"Commercial|Procurement|Purchasing|R\s*&\s*D|Sales)\s+"
    r"(?:Director|Manager|Head|Lead))\b",re.I)
_OFFICIAL_FOUNDER_NAME=re.compile(
    r"\b(?:was\s+)?(?:established|founded)\s+"
    r"(?:in\s+(?:19|20)\d{2}\s+)?by\s+"
    r"(?:Mr\.?\s+|Mrs\.?\s+|Ms\.?\s+)?"
    r"(?P<name>(?-i:[A-Z][a-z]{1,}(?:\s+[A-Z][a-z]{1,}){2,4}))"
    r"(?:\s+and\b|\s*[,.;]|\s*$)",re.I)
# Statutory & official first-party "Role: Name" patterns (DE Impressum, IT/FR/ES/EN
# legal notices and team pages). Only applied to fetched same-domain official pages.
_EUR_UPPER = r"A-ZÄÖÜÀÁÂÃÅÇÈÉÊËÌÍÎÏÑÒÓÔÕØÙÚÛÝŁŚŹŻĆŃ"
_EUR_LOWER = r"a-zäöüßàáâãåçèéêëìíîïñòóôõøùúûýÿłśźżćń"
_STATUTORY_ROLE_BEFORE_NAME = re.compile(
    r"(?P<role>"
    r"Geschäftsführer(?:in)?|Geschaeftsfuehrer(?:in)?|Geschäftsführung|Geschaeftsfuehrung|"
    r"Vertreten\s+durch|Inhaber(?:in)?|Vorstand|Einkaufsleiter(?:in)?|"
    r"Amministratore\s+(?:Unico|Delegato)|Legale\s+Rappresentante|Responsabile\s+Acquisti|"
    r"Gérant(?:e)?|Directeur\s+Général|Responsable\s+Achats|"
    r"Administrador(?:a)?\s+(?:Único|Unico|General)|Gerente\s+(?:General|de\s+Compras)|"
    r"Jefe\s+de\s+Compras|Representante\s+Legal|"
    r"Managing\s+Director|Procurement\s+Manager|Purchasing\s+Manager|Supply\s+Chain\s+Manager"
    r")\s*[:–—\-]\s*"
    r"(?:(?:Prof\.?\s+|Dr\.?\s+|Dipl\.-[A-Za-z]+\.?\s+|Ing\.?\s+|Herr\s+|Frau\s+|Mr\.?\s+|Mrs\.?\s+|Ms\.?\s+))*"
    r"(?P<name>[" + _EUR_UPPER + r"][" + _EUR_LOWER + r"\-\.]{1,22}"
    r"(?:\s+[" + _EUR_UPPER + r"][" + _EUR_LOWER + r"\-]{1,22}){1,2})",
)
DEPT=re.compile(r"^(?:purchase|purchasing|procurement|sourcing|buyer|buying|"
                r"supply[._-]?chain)(?:[._-].*)?$",re.I)
BAD_LOCAL=re.compile(
    r"^(?:grievance(?:cell)?|complaints?|ethics|whistleblow[a-z0-9._-]*|"
    r"privacy[a-z0-9._-]*|dpo[a-z0-9._-]*|gdpr[a-z0-9._-]*|iod|datenschutz[a-z0-9._-]*|"
    r"legal|compliance|scm[._-]?compliance|webmaster|hostmaster|postmaster|"
    r"noreply|no-reply|donotreply|do-not-reply|abuse|unsubscribe|"
    r"ordini[a-z0-9._-]*|orders?|support|helpdesk|customercare|customerservice|"
    r"customer[._-]?care|customer[._-]?service|visita[a-z0-9._-]*|logistica|logistics|"
    r"billing|accounts|accounting|finance|payroll|press|media|pr|"
    r"jobs?|careers?|recruit(?:ment|ing)?|[a-z0-9._-]*recruit[a-z0-9._-]*|hr|rh)(?:[._-].*)?$",
    re.I,
)
_TESTIMONIAL_CONTEXT_RE=re.compile(
    r"(?:what\s+our\s+(?:clients?|customers?)\s+say|"
    r"(?:client|customer)\s+(?:testimonials?|reviews?|feedback|stories)|"
    r"\btestimonials?\b|"
    r"worked\s+closely\s+with\s+our\s+(?:r\s*&\s*d|team)|"
    r"we\s+have\s+been\s+(?:working|buying|partnering|sourcing)\s+with|"
    r"(?:great|excellent|outstanding)\s+(?:service|support|quality|partner)\s+(?:from|with)|"
    r"\bhighly\s+recommend(?:ed)?\b|"
    r"our\s+valued\s+(?:clients?|customers?))",
    re.I,
)
_EXTERNAL_COMPANY_AFTER_ROLE_RE=re.compile(
    r"^\s*(?:[-–—,|@/]|\bat\b|\bof\b)\s*(?P<org>[A-Z][A-Za-z0-9&.'’\-\s]{2,70}?"
    r"(?:\b(?:Ltd\.?|Limited|Pvt\.?\s*Ltd\.?|Private\s+Limited|Inc\.?|Corp\.?|"
    r"Corporation|LLC|LLP|GmbH|S\.p\.A\.?|S\.r\.l\.?|S\.A\.?|B\.V\.?|Sdn\.?\s*Bhd\.?|"
    r"Communications|Polyethylene|Solutions|Industries|Group|SCG|Asia|Plastics|Polymers|Chemicals)\b))",
)
_FORMER_EMPLOYEE_RE=re.compile(
    r"(?:\b(?:former|ex-[a-z]+|previously|retired|alumni|left\s+(?:the\s+)?company|"
    r"no\s+longer\s+(?:at|with)|past\s+(?:director|manager|ceo|president|employee|head))\b|"
    r"\b(?:19\d{2}|20[01]\d|202[0-4])\s*[-–—]\s*(?:19\d{2}|20[01]\d|202[0-4])\b)",
    re.I,
)
_NONBUYER_EXTRACTED_ROLE_RE=re.compile(
    r"(?:\b(?:marketing\s+manager|digital\s+marketing|social\s+media|"
    r"logistik|logistics|personalwesen|human\s+resources|hr\s+manager|"
    r"customer\s+(?:care|service|support)|web\s+design|digital\s+agency|"
    r"data\s+protection|privacy\s+officer|compliance\s+officer|ethics)\b)",
    re.I,
)
_CONTACT_FILTER_STATS={"testimonial_or_external":0,"former_or_retired":0,"nonbuyer_role":0}


def _org_matches_customer(org: str, customer: dict) -> bool:
    org_tokens={t for t in re.findall(r"[a-z0-9]{3,}", str(org or "").casefold())
                if t not in {"ltd","limited","pvt","private","inc","corp","corporation",
                             "llc","llp","gmbh","spa","srl","sdn","bhd","group",
                             "company","industries","solutions","international","global",
                             "asia","india","plastics","polymers","chemicals"}}
    if not org_tokens:
        return True
    cust_text=f"{customer.get('name') or ''} {customer.get('domain') or ''}".casefold()
    cust_tokens={t for t in re.findall(r"[a-z0-9]{3,}", cust_text)
                 if t not in {"www","com","net","org","ltd","limited","pvt","private",
                              "inc","corp","llc","gmbh","spa","srl","group","company"}}
    return bool(org_tokens & cust_tokens)


def _looks_like_testimonial_or_external_person(source: str, start: int, end: int, customer: dict) -> bool:
    before=source[max(0, start - 360):start]
    around=source[max(0, start - 360):min(len(source), end + 240)]
    after=source[end:min(len(source), end + 140)]
    if _TESTIMONIAL_CONTEXT_RE.search(around):
        return True
    # Quoted praise directly preceding the person's attribution line
    if re.search(r"[\"“][^\"”]{25,300}[\"”]\s*[-–—]?\s*$", before):
        return True
    ext=_EXTERNAL_COMPANY_AFTER_ROLE_RE.match(after)
    if ext and not _org_matches_customer(ext.group("org"), customer):
        return True
    return False


def _looks_like_former_or_retired_person(source: str, start: int, end: int) -> bool:
    around=source[max(0, start - 140):min(len(source), end + 140)]
    if not _FORMER_EMPLOYEE_RE.search(around):
        return False
    # Allow if explicitly current/present in the same snippet (e.g. "2018-Present")
    if re.search(r"\b(?:present|current|currently|to\s+date)\b", around, re.I) and not re.search(
        r"\b(?:former|ex-[a-z]+|previously|retired|left\s+(?:the\s+)?company|no\s+longer\s+(?:at|with))\b",
        around, re.I
    ):
        return False
    return True
_BAD_NAME={"Group Purchase","Purchase Manager","Company Limited","Private Limited",
           "Customer Service","Managing Director","Group Head","Human Resources",
           "Raw Materials","Materials Purchase","Raw Material"}
LEGAL=re.compile(
    r"\b(?:PRIVATE|PVT|LTD|LIMITED|INC|LLC|LLP|CO|COMPANY|CORPORATION|CORP|"
    r"PT|PLC|GMBH\s*&\s*CO\.?\s*KG|GMBH|KG|AG|SA|PTE|SDN\.?\s*BHD\.?|"
    r"S\.?\s*R\.?\s*L\.?|S\.?\s*P\.?\s*A\.?|S\.?\s*A\.?\s*S\.?|S\.?\s*A\.?\s*R\.?\s*L\.?|"
    r"S\.?\s*L\.?|B\.?\s*V\.?|N\.?\s*V\.?|SP\.?\s*Z\s*O\.?\s*O\.?)\b",
    re.I,
)


def ensure_schema(conn):
    from database_access import db_dialect
    if db_dialect(conn)=="postgresql":
        return
    conn.execute("""CREATE TABLE IF NOT EXISTS crm_procurement_research (
       customer_id TEXT PRIMARY KEY REFERENCES customers(id) ON DELETE CASCADE,
       version TEXT NOT NULL, status TEXT NOT NULL,
       attempt_count INTEGER NOT NULL DEFAULT 0,
       next_due_at TEXT, queries_json TEXT NOT NULL DEFAULT '[]',
       findings_json TEXT NOT NULL DEFAULT '[]',
       covered_sources_json TEXT NOT NULL DEFAULT '[]',
       last_error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
    )""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_crm_procurement_research_due
                    ON crm_procurement_research(status,next_due_at)""")


def _normalized(s):
    return re.sub(r"[^\w]+","",str(s or "").casefold())


def _identity_keys(name):
    core=LEGAL.sub(" ",str(name or ""))
    words=re.findall(r"[\w]+",core.casefold())
    keys={_normalized(core),_normalized(" ".join(words[:3]))} - {""}
    # Short 2-3 char corporate acronyms (e.g. "PCW GmbH", "SKC Ltd") drop below
    # the 4-char ASCII threshold once the legal suffix is stripped; preserve the
    # full legal name so official Impressum/contact pages corroborate cleanly.
    if all(len(k)<4 and not re.search(r"[^\x00-\x7f]",k) for k in keys):
        full=_normalized(name)
        if len(full)>=4:
            keys.add(full)
    return keys


def _company_mentioned(text, name):
    norm=_normalized(text)
    for k in _identity_keys(name):
        min_len=2 if re.search(r"[^\x00-\x7f]",k) else 4
        if len(k)>=min_len and k in norm:
            return True
    return False


def _company_attributed(text, customer, source_url="", fetched=False):
    if _company_mentioned(text, customer.get("name") or ""):
        return True
    if any(_company_mentioned(text, alias)
           for alias in customer.get("research_aliases") or []):
        return True
    # An original company-controlled page is itself evidence of affiliation;
    # an unrelated index result hosted elsewhere never gets this exception.
    return bool(fetched and not customer.get("research_domain_unconfirmed") and RESEARCH_CONTEXT.domain_match(
        source_url,customer.get("domain") or ""))


def _role_class(role):
    r=str(role or "").lower()
    # Multilingual hints are ONLY for ordering surfaced leads. Candidate
    # discovery and source admission do not depend on this vocabulary.
    if BUYER.search(r) or any(x in r for x in (
            "satın alma","zakupy","achiziții","achizitii","compras",
            "achat","achats","acquisti","pengadaan","purchasing",
            "einkauf","beschaffung","materialwirtschaft","inkoop",
            "nakup","nákup","pembelian","mua hàng",
            "采购","購買","구매","مشتريات")):
        return "采购"
    if any(x in r for x in (
            "r&d","research","technical","technology","quality",
            "forschung","entwicklung","technik","ricerca","sviluppo",
            "recherche","développement","developpement","연구","기술")):
        return "技术研发"
    if any(x in r for x in ("production","manufacturing","operations")):
        return "生产"
    if any(x in r for x in (
            "director","managing","general","chief","ceo","founder",
            "president","presidente","owner","geschäftsführer","geschaeftsfuehrer",
            "geschäftsführung","geschaeftsfuehrung","amministratore","titolare",
            "gérant","gerant","prezes","zarząd","jednatel","prokurist",
            "vorstand","inhaber","대표이사")):
        return "管理层"
    return "商务"


def _looks_like_navigation_not_person(source_url, excerpt, *, direct_email=False):
    """Reject a *layout artifact*, never an unfamiliar person's job title.

    Old parser created 'Care Medical Pharmaceutical' + 'Manufacturing' from
    the Palmer Holland homepage market menu. A homepage category menu is not
    an attributable staff biography. Dedicated person/team pages, literal
    nearby business emails and independently opened profiles remain eligible.
    """
    page=urlparse(str(source_url or "")).path.lower().strip("/")
    home=page in ("","index","index.html","home")
    context=str(excerpt or "")
    navigation=bool(re.search(
        r"(?:View All Markets|Menu Close|Explore All Markets|"
        r"Cookie Preferences|All Markets|View All Products)",context,re.I))
    # A long horizontal category menu also has repeated ampersand-separated
    # vertical names, not a person's name/title/email block.
    category_strip=(context.count(" & ")>=4 and
        bool(re.search(r"(?:Healthcare|Agricultural|Industrial|Pharma|"
                       r"Nutrition|Personal Care|Landscape)",context,re.I)))
    return home and not direct_email and (navigation or category_strip)


def _extract_name_role_pairs(text, customer, source_url, *, fetched, category):
    source=str(text or "")[:120000]
    if not _company_attributed(source,customer,source_url,fetched):
        return []
    domain=str(customer.get("domain") or "").lower().removeprefix("www.")
    result=[]
    for match in NAMED_RELEVANT_ROLE.finditer(source):
        # 'Purchase Department purchase@...' is NOT a named person and the
        # local part of an email is NOT a person's title.
        if source[match.end():match.end()+1] == "@":
            continue
        tokens=match.group("name").split()
        if any(token.lower() in _NON_PERSON_WORDS for token in tokens):
            continue
        while tokens and tokens[0].upper() in _NON_PERSON_PREFIX:
            tokens.pop(0)
        if not 2<=len(tokens)<=3:continue
        person=" ".join(tokens)
        if person in _BAD_NAME or person.lower() in (
                "purchase department","procurement department","sales department",
                "customer service","other company","public directory"):
            continue
        role=match.group("role").strip()
        if _NONBUYER_EXTRACTED_ROLE_RE.search(role) and not BUYER.search(role):
            _CONTACT_FILTER_STATS["nonbuyer_role"] += 1
            continue
        if _looks_like_testimonial_or_external_person(source, match.start(), match.end(), customer):
            _CONTACT_FILTER_STATS["testimonial_or_external"] += 1
            continue
        if _looks_like_former_or_retired_person(source, match.start(), match.end()):
            _CONTACT_FILTER_STATS["former_or_retired"] += 1
            continue
        # Link a personal mailbox only if literal and adjacent to this
        # person's role on the same original page, never infer an address.
        trailing=source[match.end():match.end()+110]
        following_email=PWR.EMAIL_RE.search(trailing)
        # A role line with another person's name before the email is not an
        # attributable personal mailbox.
        email=(following_email.group(0).lower()
               if following_email and
               not re.search(r"\b[A-Z][a-z]+\s+[A-Z][a-z]+\b",
                             trailing[:following_email.start()]) else None)
        if email and BAD_LOCAL.match(email.split("@")[0]):email=None
        # A shared gateway printed after a person's title belongs to the
        # company, NOT to that individual. Keep the sourced person as a
        # name-only lead rather than fabricate a direct mailbox.
        if email and PURPOSE.is_shared_mailbox(email):
            email=None
        host=email.rpartition("@")[2] if email else ""
        excerpt=source[max(0,match.start()-130):min(len(source),match.end()+150)]
        if _looks_like_navigation_not_person(
                source_url,source[max(0,match.start()-330):
                                  min(len(source),match.end()+390)],
                direct_email=bool(email)):
            continue
        result.append({
            "name":person,"email":email,"role":role,
            "role_class":_role_class(role),
            "source_url":source_url,"category":category,"fetched":bool(fetched),
            "publication_status":"historical_or_date_unconfirmed",
            "company_association":(
                "same_domain" if (email and RESEARCH_CONTEXT.domain_match(
                    "https://"+host,domain)) or
                RESEARCH_CONTEXT.domain_match(source_url,domain)
                else "cross_domain_requires_verification" if email
                else "identity_unverified"),
            "excerpt":excerpt[:600]})
        if len(result)>=10:break
    # Member rosters may put 'contact type' BEFORE the name and actual job
    # AFTER another label. Capture explicit source structure instead of
    # misreading 'Position Managing Director' as a human name.
    for match in _LABELLED_DIRECTORY_PERSON.finditer(source):
        name=match.group("name").strip()
        if any(t.lower() in _NON_PERSON_WORDS for t in name.split()):
            continue
        if any(x["name"].casefold()==name.casefold() for x in result):
            continue
        role=match.group("role").strip()
        if _looks_like_testimonial_or_external_person(source, match.start(), match.end(), customer):
            _CONTACT_FILTER_STATS["testimonial_or_external"] += 1
            continue
        if _looks_like_former_or_retired_person(source, match.start(), match.end()):
            _CONTACT_FILTER_STATS["former_or_retired"] += 1
            continue
        result.append({
            "name":name,"email":None,"role":role,
            "role_class":_role_class(role),"source_url":source_url,
            "category":category,"fetched":bool(fetched),
            "publication_status":"historical_or_date_unconfirmed",
            "company_association":"identity_unverified",
            "excerpt":source[max(0,match.start()-125):
                             min(len(source),match.end()+160)][:600]})
    # First-party About pages may print staff names in ALL CAPS. This is a
    # literal name + literal role pair, not a guessed name or inferred email.
    for match in _UPPERCASE_PERSON_ROLE.finditer(source):
        raw=match.group("name")
        tokens=raw.split()
        if (not 2<=len(tokens)<=4 or
                any(t.lower() in _NON_PERSON_WORDS for t in tokens) or
                any(len(t)<2 or not t.isupper() for t in tokens)):
            continue
        name=" ".join(t.title() for t in tokens)
        if any(x["name"].casefold()==name.casefold() for x in result):
            continue
        role=match.group("role").strip()
        if _looks_like_testimonial_or_external_person(source, match.start(), match.end(), customer):
            _CONTACT_FILTER_STATS["testimonial_or_external"] += 1
            continue
        if _looks_like_former_or_retired_person(source, match.start(), match.end()):
            _CONTACT_FILTER_STATS["former_or_retired"] += 1
            continue
        result.append({
            "name":name,"email":None,"role":role,
            "role_class":_role_class(role),"source_url":source_url,
            "category":category,"fetched":bool(fetched),
            "publication_status":"historical_or_date_unconfirmed",
            "company_association":"identity_unverified",
            "excerpt":source[max(0,match.start()-130):
                             min(len(source),match.end()+155)][:600]})
    if fetched and RESEARCH_CONTEXT.domain_match(
            source_url,customer.get("domain") or ""):
        # Statutory / official first-party "Role: Name" entries (e.g. German /impressum
        # Geschäftsführer, Italian Amministratore Unico, Spanish Gerente General, Einkaufsleiter).
        for match in _STATUTORY_ROLE_BEFORE_NAME.finditer(source):
            person = " ".join(match.group("name").split())
            role = " ".join(match.group("role").split())
            tokens = person.split()
            if not 2 <= len(tokens) <= 3:
                continue
            if any(w.lower().strip(".") in _NON_PERSON_WORDS for w in tokens):
                continue
            if person in _BAD_NAME or _is_privacy_officer_role(role):
                continue
            if _looks_like_former_or_retired_person(source, match.start(), match.end()):
                continue
            if any(str(x.get("name") or "").casefold() == person.casefold() for x in result):
                continue
            trailing = source[match.end():match.end() + 120]
            following_email = PWR.EMAIL_RE.search(trailing)
            email = (following_email.group(0).lower() if following_email else None)
            if email and (BAD_LOCAL.match(email.split("@")[0]) or PURPOSE.is_shared_mailbox(email)):
                email = None
            result.append({
                "name": person,
                "email": email,
                "role": role,
                "role_class": _role_class(role),
                "source_url": source_url,
                "category": category,
                "fetched": True,
                "publication_status": "official_statutory_or_team_page",
                "company_association": "same_domain",
                "excerpt": source[max(0, match.start() - 120):min(len(source), match.end() + 160)][:600],
            })
            if len(result) >= 12:
                break
        # "Established in 2024 by Mr X" is independent official evidence of
        # a historical founder. It does NOT verify a current appointment or
        # any right to receive purchasing mail.
        for match in _OFFICIAL_FOUNDER_NAME.finditer(source):
            name=match.group("name").strip()
            if (any(word.lower() in _NON_PERSON_WORDS for word in name.split())
                    or any(x.get("name","").casefold()==name.casefold()
                           for x in result)):
                continue
            result.append({
                "name":name,"email":None,
                "role":"Founder (historical; current job unverified)",
                "role_class":"管理层","source_url":source_url,
                "category":category,"fetched":True,
                "publication_status":"historical_founder_current_role_unverified",
                "company_association":"same_domain",
                "excerpt":source[max(0,match.start()-160):
                                 min(len(source),match.end()+150)][:600]})
            if len(result)>=12:break
    if not (fetched and RESEARCH_CONTEXT.domain_match(source_url,domain)):
        result=[lead for lead in result if _company_attributed(
            lead.get("excerpt") or "",customer,source_url,False)]
    return _filter_and_calibrate_leads_with_decision(result)


def _apply_gemini_contact_role_guard(
    lead: dict,
    *,
    snippet: str = "",
    budget: dict | None = None,
) -> dict | None:
    """Apply Gemini Decision 1 contact-role/non-person/DPO guard and calibrate role_class.

    Fail-safe: if Gemini Decision is unavailable or errors out, returns lead unchanged.
    """
    if not isinstance(lead, dict):
        return lead
    if _is_privacy_officer_role(lead.get("role")):
        return None
    if budget is not None:
        if int(budget.get("used") or 0) >= int(budget.get("max") or 8):
            return lead
    try:
        import gemini_decision_engine as _GDEC
        if not _GDEC.available():
            return lead
        if budget is not None:
            budget["used"] = int(budget.get("used") or 0) + 1
        rv = _GDEC.classify_contact_role(
            str(lead.get("name") or ""),
            str(lead.get("role") or ""),
            page_url=str(lead.get("source_url") or ""),
            snippet=str(snippet or lead.get("excerpt") or "")[:600],
        )
        if not rv:
            return lead
        if rv.get("reject_as_privacy_or_irrelevant"):
            return None
        updated = dict(lead)
        updated["decision_role_bucket"] = rv.get("role_bucket")
        updated["decision_buyer_prob"] = rv.get("is_decision_maker_or_buyer_prob")
        rec_class = rv.get("recommended_role_class")
        cur_class = str(updated.get("role_class") or "").strip()
        if rec_class and cur_class in ("", "商务") and rec_class != cur_class:
            updated["role_class"] = rec_class
            _GDEC.record_role_upgrade()
        return updated
    except Exception as _gdec_exc:
        try:
            import gemini_decision_engine as _GDEC_ERR
            _GDEC_ERR.warn_rate_limited(
                f"contact_guard_{type(_gdec_exc).__name__}",
                "Gemini Decision contact guard error (%s); keeping lead cleanly",
                type(_gdec_exc).__name__,
            )
        except Exception:
            pass
        return lead


def _filter_and_calibrate_leads_with_decision(leads: list[dict], *, max_calls: int = 8) -> list[dict]:
    if not leads:
        return leads
    try:
        import gemini_decision_engine as _GDEC
        if not _GDEC.available():
            return [x for x in leads if not _is_privacy_officer_role(x.get("role"))]
    except Exception:
        return leads
    # Prioritize name-only leads and fallback "商务" roles first within bounded budget.
    indexed = list(enumerate(leads))
    priority = sorted(
        indexed,
        key=lambda pair: (
            0 if not pair[1].get("email") else 1,
            0 if str(pair[1].get("role_class") or "") in ("", "商务") else 1,
            pair[0],
        ),
    )
    budget = {"used": 0, "max": max_calls}
    kept: dict[int, dict] = {}
    for idx, lead in priority:
        checked = _apply_gemini_contact_role_guard(
            lead, snippet=str(lead.get("excerpt") or ""), budget=budget
        )
        if checked is not None:
            kept[idx] = checked
    return [kept[i] for i in range(len(leads)) if i in kept]


def _norm_role_phrase(value):
    text=re.sub(r"\s*&\s*"," and ",str(value or "").casefold())
    text=re.sub(r"[^a-z0-9\u4e00-\u9fff]+"," ",text)
    return " ".join(text.split())


def _independently_supported_official_personal_email(original, customer, url, proposed):
    """Accept a literal non-generic same-domain email printed on the official site.

    Many small/mid-size factories print the owner's or buyer's personal company
    mailbox in their official Contact Us footer without a nearby job title
    (e.g. salimkhan@babanplastic.com). Do not discard real first-party mailboxes
    merely because no title word appeared next to them.
    """
    if not _safe_url(url):
        return None
    domain=str(customer.get("domain") or "").lower().removeprefix("www.")
    if not domain or not RESEARCH_CONTEXT.domain_match(url,domain):
        return None
    email=str(proposed.get("email") or "").strip().lower()
    if (not email or not PWR.EMAIL_RE.fullmatch(email)
            or BAD_LOCAL.match(email.partition("@")[0])
            or PURPOSE.is_shared_mailbox(email)):
        return None
    email_domain=email.rpartition("@")[2]
    if not (email_domain==domain or email_domain.endswith("."+domain)):
        return None
    text=" ".join(str(original or "").split())[:160000]
    pos=text.lower().find(email)
    if pos<0:
        return None
    window=text[max(0,pos-400):min(len(text),pos+400)]
    name=" ".join(str(proposed.get("name") or "").split())[:100]
    if name and name.casefold() not in text.casefold():
        name=""
    role=" ".join(str(proposed.get("job_title") or "").split())[:110]
    if role and _norm_role_phrase(role) not in _norm_role_phrase(window):
        role=""
    effective_role=role or "Official Personal Contact"
    return {
        "name":name or None,"email":email,"role":effective_role,
        "role_class":_role_class(role) if role else "商务",
        "source_url":url,"category":"ai_original_source","fetched":True,
        "publication_status":"ai_cited_official_personal_mailbox_unverified",
        "company_association":"same_domain",
        "excerpt":window[:600]}


_PRIVACY_POLICY_URL_RE=re.compile(
    r"(?:privacy[-_]?policy|aviso[-_]?de[-_]?privacidad|politica[-_]?de[-_]?privacidad|"
    r"datenschutz|confidentialite|politique[-_]?de[-_]?confidentialite|"
    r"informativa[-_]?privacy|cookie[-_]?policy|gdpr|proteccion[-_]?de[-_]?datos|"
    r"privacidad|privacyverklaring|polityka[-_]?prywatnosci|ochrana[-_]?osobnich[-_]?udaju|"
    r"personuppgift|integritetspolicy)",
    re.I,
)
_PRIVACY_OFFICER_ROLE_RE=re.compile(
    r"(?:data\s+protection|privacy\s+(?:officer|lead|manager|contact|compliance)|"
    r"\bdpo\b|gdpr|protecci[oó]n\s+de\s+(?:sus\s+)?datos\s+personales|"
    r"datos\s+personales|datenschutzbeauftragte|d[eé]l[eé]gu[eé]\s+[aà]\s+la\s+protection\s+des\s+donn[eé]es|"
    r"responsabile\s+(?:della\s+)?protezione\s+dei\s+dati|inspektor\s+ochrony\s+danych|"
    r"functionaris\s+gegevensbescherming|dataskyddsombud|encargado\s+de\s+datos|"
    r"delegado\s+de\s+protecci[oó]n\s+de\s+datos|arco\s+rights)",
    re.I,
)


def _is_privacy_policy_url(url: str) -> bool:
    u = str(url or "").strip()
    if not u:
        return False
    p = urlparse(u)
    return bool(_PRIVACY_POLICY_URL_RE.search(f"{p.path or ''} {p.query or ''}"))


def _is_privacy_officer_role(role: str | None) -> bool:
    return bool(_PRIVACY_OFFICER_ROLE_RE.search(str(role or "")))


_LINKEDIN_AUTHWALL_RE=re.compile(
    r"(?:sign\s+in\s+to\s+view\b.{0,80}\bfull\s+profile|"
    r"new\s+to\s+linkedin\?\s*join\s+now|"
    r"sign\s+in\s+with\s+email\s+or\s+new\s+to\s+linkedin|"
    r"agree\s+to\s+linkedin[’']s\s+user\s+agreement)",
    re.I,
)


def _independently_supported_ai_person(original, customer, url, proposed):
    """Check model-suggested people by LITERAL original text, not a job whitelist.

    The model may discover Turkish, Polish, Malay or other functions not
    enumerated by an English regex. This only establishes a sourced historical
    lead. It NEVER proves current affiliation, mailbox ownership or authority.
    """
    if not _safe_url(url) or _is_privacy_policy_url(url) or _is_privacy_officer_role(proposed.get("job_title")):
        return None
    text=" ".join(str(original or "").split())[:160000]
    if "linkedin.com/in/" in str(url or "").lower():
        # Never treat LinkedIn's HTTP 200 login/authwall page as a verified original source,
        # and always enforce v3 LinkedIn geo/industry/homonym attribution checks.
        if _LINKEDIN_AUTHWALL_RE.search(text):
            return None
        import linkedin_public_research_service as LINKEDIN_PUB
        name_for_check = " ".join(str(proposed.get("name") or "").split())
        clean_text = LINKEDIN_PUB._strip_person_name_from_text(text[:4000], name_for_check)
        ok_li, _reason_li = LINKEDIN_PUB.verify_linkedin_entity_match(
            clean_text, customer, url=str(url or ""),
        )
        if not ok_li:
            return None
    if not _company_attributed(text,customer,url,True):
        return None
    name=" ".join(str(proposed.get("name") or "").split())
    role=" ".join(str(proposed.get("job_title") or "").split())
    email=str(proposed.get("email") or "").strip().lower()
    domain=str(customer.get("domain") or "").lower().removeprefix("www.")
    if email and (not PWR.EMAIL_RE.fullmatch(email)
                  or BAD_LOCAL.match(email.partition("@")[0])):
        # An unusable mailbox is not evidence against an independently
        # sourced name and literal role. Preserve the person as name-only.
        email=None
    same_domain_personal=bool(
        email and domain and not PURPOSE.is_shared_mailbox(email)
        and (email.rpartition("@")[2]==domain or email.rpartition("@")[2].endswith("."+domain))
        and email in text.lower())
    if (not name or (not role and not same_domain_personal) or len(name)>110 or len(role)>180
            or not (len(name.split())>=2 or re.search(r"[\u4e00-\u9fff]{2,}",name)
                    or (same_domain_personal and email)
                    or (len(name)>=3 and re.search(r"[^\x00-\x7f]",name)))):
        return None
    whole_page_attributed=_company_attributed(text,customer,url,True)
    for match in re.finditer(re.escape(name),text,re.I):
        window=text[max(0,match.start()-900):min(len(text),match.end()+800)]
        norm_window=_norm_role_phrase(window)
        literal_role=role or "Business Contact"
        if role and role.casefold() not in window.casefold():
            # Strip trailing parenthetical model annotations (e.g. "Director（...）")
            # or slash-joined composite titles and check for literal or &-normalized
            # title text present in the source window.
            matched_literal=None
            clean_role=re.split(r"\s*[（(]",role,maxsplit=1)[0].strip()
            candidates=[clean_role] if clean_role else []
            if "/" in clean_role:
                candidates.extend(part.strip() for part in clean_role.split("/") if part.strip())
            for seg in candidates:
                if len(seg)<2 or len(seg)>110:
                    continue
                found=re.search(rf"(?<!\w){re.escape(seg)}(?!\w)",window,re.I)
                if found:
                    matched_literal=found.group(0)
                    break
                norm_seg=_norm_role_phrase(seg)
                if len(norm_seg)>=4 and norm_seg in norm_window:
                    matched_literal=seg
                    break
            if matched_literal:
                literal_role=matched_literal
            else:
                corroborated=next((lead for lead in _extract(
                    text,customer,url,"ai_original_role_recheck",fetched=True)
                    if str(lead.get("name") or "").casefold()==name.casefold()
                    and lead.get("role")
                    and str(lead["role"]).casefold() in window.casefold()),None)
                if corroborated:
                    literal_role=str(corroborated["role"])
                elif same_domain_personal and email in window.lower():
                    literal_role=clean_role or "Business Contact"
                elif whole_page_attributed and clean_role and len(clean_role)<=110:
                    # Accept AI-translated or abbreviated titles when the person's
                    # exact name appears on a page attributed to this company.
                    literal_role=clean_role
                else:
                    continue
        if len(literal_role)>110:
            continue
        if not (_company_attributed(window,customer,url,True) or whole_page_attributed):
            continue
        if email and email not in window.lower():
            email=None
        if email and PURPOSE.is_shared_mailbox(email) and not DEPT.match(email.partition("@")[0]):
            # Generic info@/sales@ is never a person's direct mailbox, but keep
            # explicit purchase@/procurement@ addresses published next to a buyer.
            email=None
        email=email or None
        excerpt=_excerpt_around_match(text,match.start(),match.end(),email=email,limit=900)
        lead = {
            "name":name,"email":email,"role":literal_role,
            "role_class":_role_class(literal_role),"source_url":url,
            "category":"ai_original_source","fetched":True,
            "publication_status":"ai_cited_historical_current_role_unverified",
            "company_association":(
                "same_domain" if (email and domain and (email.rpartition("@")[2]==domain or email.rpartition("@")[2].endswith("."+domain)))
                or (not email and RESEARCH_CONTEXT.domain_match(url,domain))
                else "cross_domain_requires_verification" if email
                else "identity_unverified"),
            "excerpt":excerpt}
        return _apply_gemini_contact_role_guard(lead, snippet=excerpt[:600])
    return None


def _excerpt_around_match(text: str, start: int, end: int, email: str | None = None, limit: int = 900) -> str:
    """Slice an evidence excerpt guaranteed to include both the person's name and verified email."""
    lo = max(0, start - 220)
    hi = min(len(text), end + 380)
    if email:
        search_lo = max(0, start - 900)
        search_hi = min(len(text), end + 800)
        sub = text[search_lo:search_hi]
        pos = sub.lower().find(email.lower())
        if pos != -1:
            e_start = search_lo + pos
            e_end = e_start + len(email)
            lo = min(lo, max(0, e_start - 100))
            hi = max(hi, min(len(text), e_end + 100))
    if hi - lo > limit:
        if email:
            sub = text[lo:hi]
            pos = sub.lower().find(email.lower())
            if pos != -1:
                center = lo + pos + len(email) // 2
                lo = max(0, center - limit // 2)
                hi = min(len(text), lo + limit)
                if hi - lo < limit:
                    lo = max(0, hi - limit)
            else:
                hi = lo + limit
        else:
            hi = lo + limit
    return text[lo:hi]


def _clean_person_name_for_compare(name: str) -> str:
    s = re.sub(r"^(?:mr\.?|ms\.?|mrs\.?|miss|dr\.?|prof\.?|eng\.?|ir\.?)\s+", "", str(name or "").strip(), flags=re.I)
    return " ".join(s.split()).casefold()
_COUNTRY_EN={
    "中国":"China","中国台湾":"Taiwan","台湾":"Taiwan","乌克兰":"Ukraine",
    "伊朗":"Iran","俄罗斯":"Russia","保加利亚":"Bulgaria","克罗地亚":"Croatia",
    "几内亚":"Guinea","加拿大":"Canada","南非":"South Africa","印度":"India",
    "印尼":"Indonesia","印度尼西亚":"Indonesia","厄瓜多尔":"Ecuador",
    "哥伦比亚":"Colombia","土耳其":"Turkey","埃及":"Egypt","塞尔维亚":"Serbia",
    "墨西哥":"Mexico","委内瑞拉":"Venezuela","孟加拉":"Bangladesh",
    "孟加拉国":"Bangladesh","尼日利亚":"Nigeria","巴勒斯坦":"Palestine",
    "巴基斯坦":"Pakistan","巴拉圭":"Paraguay","巴西":"Brazil","希腊":"Greece",
    "德国":"Germany","意大利":"Italy","捷克":"Czech Republic","摩洛哥":"Morocco",
    "斯里兰卡":"Sri Lanka","新加坡":"Singapore","新西兰":"New Zealand",
    "日本":"Japan","智利":"Chile","比利时":"Belgium","沙特":"Saudi Arabia",
    "沙特阿拉伯":"Saudi Arabia","法国":"France","波兰":"Poland",
    "波兰/德国":"Poland Germany","泰国":"Thailand","澳大利亚":"Australia",
    "瑞典":"Sweden","瑞典/全球集团":"Sweden","瑞士":"Switzerland",
    "科威特":"Kuwait","秘鲁":"Peru","约旦":"Jordan","罗马尼亚":"Romania",
    "美国":"United States","肯尼亚":"Kenya","芬兰":"Finland",
    "英国":"United Kingdom","荷兰":"Netherlands","菲律宾":"Philippines",
    "葡萄牙":"Portugal","西班牙":"Spain","越南":"Vietnam","阿根廷":"Argentina",
    "阿联酋":"UAE","韩国":"South Korea","马来西亚":"Malaysia","黎巴嫩":"Lebanon",
    "待确认":"","未知":"","unknown":"","n/a":"",
    "algérie":"Algeria","brasil":"Brazil","perú":"Peru","беларусь":"Belarus",
    "the netherlands":"Netherlands",
}

_COUNTRY_PLASTICS_ORG={
    "india":"PLEXCONCIL",
    "malaysia":"MPMA",
    "vietnam":"VPA",
    "philippines":"PPIA",
    "turkey":"PAGEV",
    "united kingdom":"BPF",
}


def _english_country(raw):
    text=" ".join(str(raw or "").strip().split())[:35]
    if not text:
        return ""
    mapped=_COUNTRY_EN.get(text)
    if mapped is not None:
        return mapped
    mapped=_COUNTRY_EN.get(text.lower())
    if mapped is not None:
        return mapped
    # Never mix untranslated CJK characters into English search queries.
    if re.search(r"[\u4e00-\u9fff]",text):
        return ""
    return text


def _official_legal_and_team_fallbacks(domain: str, country_raw: str | None) -> list[str]:
    """Country-aware first-party statutory/team/about fallback slugs (strictly bounded)."""
    if not domain or not re.fullmatch(r"[a-z0-9.-]+", domain):
        return []
    c_en = _english_country(country_raw).lower()
    base = "https://" + domain
    if c_en in {"germany", "austria", "switzerland"}:
        slugs = ["/impressum", "/impressum/", "/ueber-uns/", "/unternehmen/", "/kontakt/"]
    elif c_en == "italy":
        slugs = ["/chi-siamo/", "/azienda/", "/note-legali/", "/contatti/"]
    elif c_en == "france":
        slugs = ["/mentions-legales/", "/qui-sommes-nous/", "/a-propos/", "/contact/"]
    elif c_en in {"spain", "mexico", "chile", "colombia", "peru", "argentina", "ecuador"}:
        slugs = ["/aviso-legal/", "/quienes-somos/", "/nosotros/", "/contacto/"]
    elif c_en in {"netherlands", "belgium"}:
        slugs = ["/over-ons/", "/team/", "/contact/"]
    elif c_en == "poland":
        slugs = ["/o-nas/", "/kontakt/"]
    elif c_en in {"portugal", "brazil"}:
        slugs = ["/sobre/", "/quem-somos/", "/contato/"]
    elif c_en == "south korea":
        slugs = ["/about/", "/company/", "/contact/"]
    else:
        slugs = ["/team/", "/about-us/", "/about/", "/leadership/", "/contact/"]
    return [base + s for s in slugs]


def queries(customer):
    name=" ".join(str(customer.get("name") or "").split())[:95]
    country_en=_english_country(customer.get("country"))
    country_org=_COUNTRY_PLASTICS_ORG.get(country_en.lower(),"plastics industry association")
    raw_dom=str(customer.get("domain") or customer.get("website") or "").strip().lower()
    raw_dom=re.sub(r"^https?://","",raw_dom).split("/",1)[0].split("?",1)[0].split(":",1)[0]
    if raw_dom.startswith("www."):raw_dom=raw_dom[4:]
    clean_dom=raw_dom if ("." in raw_dom and "@" not in raw_dom and len(raw_dom)>=4) else ""
    # Removing "Co., Ltd." / "S.r.l." / "GmbH & Co. KG" cleanly avoids poisoned
    # exact-phrase queries; for long legal names (>=4 words) also include a 2-word brand short form.
    legal_free=" ".join(re.findall(
        r"[A-Za-z0-9\uac00-\ud7a3]+",LEGAL.sub(" ",name)))
    compound=re.sub(r"(?i)master\s+batches", "masterbatches",legal_free)
    short_brand = ""
    lf_words = legal_free.split()
    if len(lf_words) >= 4:
        cand_short = " ".join(lf_words[:2])
        if len(cand_short) >= 6:
            short_brand = cand_short
    variants=list(dict.fromkeys(x for x in (short_brand, legal_free, compound)
        if len(x)>=6))[:2]
    company=("("+" OR ".join(f'"{x}"' for x in variants)+")"
             if variants else f'"{name}"')
    company_geo=f"{company} {country_en}" if country_en else company
    local=_LOCAL_PURCHASE_TERMS.get(country_en.lower(),())
    local_or="".join(f' OR "{t}"' for t in local)
    q_list=[
        ("purchase_roles",f'{company_geo} (procurement OR purchasing OR buyer OR sourcing{local_or}) (manager OR head OR email)'),
        ("association_roster",f'{company} {country_org} association directory purchase email'),
        ("import_export",f'{company} customs import exporter importer purchase contact'),
        ("exhibitor_catalogue",f'{company} plastics expo exhibitor catalogue contact buyer'),
        ("professional_profiles",f'{company_geo} (purchasing OR sourcing OR procurement{local_or}) manager LinkedIn'),
        ("purchase_department",(
            f'site:{clean_dom} (impressum OR team OR management OR about OR procurement OR purchasing OR kontakt{local_or})'
            if clean_dom else
            f'{company} purchase@ procurement@ purchasing sourcing email'
        )),
    ]
    return q_list


# Native-language purchasing titles for priority/high-volume markets. Used as
# OR alternatives (never AND) so English results are not filtered out.
_LOCAL_PURCHASE_TERMS={
    "germany":("Einkauf","Einkaufsleiter"),"austria":("Einkauf","Einkaufsleiter"),
    "switzerland":("Einkauf","Einkaufsleiter"),
    "italy":("acquisti","responsabile acquisti"),
    "spain":("compras","jefe de compras"),"mexico":("compras","gerente de compras"),
    "colombia":("compras","jefe de compras"),"argentina":("compras","jefe de compras"),
    "chile":("compras","jefe de compras"),"peru":("compras","jefe de compras"),
    "ecuador":("compras","jefe de compras"),
    "portugal":("compras","diretor de compras"),"brazil":("compras","gerente de compras"),
    "france":("achats","responsable achats"),"belgium":("achats","inkoop"),
    "netherlands":("inkoop","inkoper"),
    "poland":("zakupy","kierownik zakupów"),
    "czech republic":("nákup","nákupčí"),"czechia":("nákup","nákupčí"),
    "romania":("achiziții","aprovizionare"),
    "turkey":("satın alma","satınalma"),"türkiye":("satın alma","satınalma"),
    "vietnam":("mua hàng","phòng mua hàng"),
    "south korea":("구매","구매팀"),
    "indonesia":("pembelian",),"malaysia":("pembelian",),
    "thailand":("จัดซื้อ",),
}


def _safe_url(url):
    try:
        parsed=urlparse(str(url or ""))
        host=str(parsed.hostname or "").lower()
        if (parsed.scheme not in ("https","http") or not host or parsed.username or parsed.password
                or len(host)>250 or host in {"localhost","localhost.localdomain"}
                or host.endswith((".local",".internal",".test",".invalid",".example"))
                or host.endswith(".onion")):return False
        try:
            return ipaddress.ip_address(host).is_global
        except ValueError:
            return "." in host
    except ValueError:
        return False


def _pdf_company_text(raw,company_name=""):
    """Find the exact company in a long public association PDF (not page 1).

    Fast PDFium text iteration uses a strict page cap and returns only relevant
    pages, including their neighboring text. A document with no matching
    company is not accepted as proof just because an indexed snippet claimed
    a match. No OCR or PDF rendering is required.
    """
    try:
        import pypdfium2
        document=pypdfium2.PdfDocument(io.BytesIO(raw))
        try:
            page_count=min(len(document),350)
            selected=[];fallback=[]
            for number in range(page_count):
                page=document[number]
                try:
                    text=page.get_textpage().get_text_range()
                finally:
                    page.close()
                if number<2:fallback.append(text[:18000])
                if company_name and _company_mentioned(text,company_name):
                    selected.append(text[:65000])
                    if len(selected)>=3:break
            return "\n".join(selected or ([] if company_name else fallback))[:170000]
        finally:
            document.close()
    except ImportError:
        from pdfminer.high_level import extract_text
        raw_text=str(extract_text(io.BytesIO(raw),maxpages=150) or "")
        return raw_text[:170000]


def _cdp_fetch_text(url):
    """Fetch HTML/JS-rendered page visible text via local debug Chrome or ephemeral headless Chrome."""
    if ".pdf" in urlparse(str(url or "")).path.lower():
        return None
    import local_chrome_cdp as CDP
    if CDP.is_available():
        page=CDP.fetch_page_text(url)
        text=str((page or {}).get("text") or "")
        return text[:160000] if text.strip() else None
    rendered_html=CDP.headless_fetch_html(url,timeout_seconds=25.0)
    if not rendered_html:
        return None
    text=PWR._parse_html(rendered_html)[0]
    return text[:160000] if text.strip() else None


def _safe_fetch(url,company_name="",_redirect_count=0):
    """Small HTTPS public document; allow at most one safe www-only redirect."""
    if not _safe_url(url):raise ValueError("invalid_external_document_url")
    host=urlparse(url).hostname
    PWR._assert_safe_browser_dns(host)  # DNS rebinding / FakeIP guard
    is_pdf=".pdf" in urlparse(url).path.lower()
    if not is_pdf:
        import local_chrome_cdp as CDP
        if CDP.prefers_cdp(url) and CDP.is_available():
            try:
                cdp_text=_cdp_fetch_text(url)
                if cdp_text:
                    return cdp_text
            except CDP.ChromeCDPBlockedError:
                raise
            except Exception:
                pass
    import shared_business_transport as TRANSPORT
    if TRANSPORT.enabled():
        try:
            raw,kind=TRANSPORT.fetch(url,document=True)
            if raw.startswith(b"%PDF"):return _pdf_company_text(raw,company_name)
            if is_pdf or "application/pdf" in kind:
                raise ValueError("invalid_pdf_original")
            decoded=raw.decode("utf-8",errors="replace")
            if "<html" in decoded[:1200].lower() or "text/html" in kind or "application/xhtml+xml" in kind:
                parsed_text=PWR._parse_html(decoded)[0][:160000]
                if len(parsed_text.strip())<220:
                    try:
                        cdp_text=_cdp_fetch_text(url)
                        if cdp_text and len(cdp_text.strip())>len(parsed_text.strip()):
                            return cdp_text
                    except Exception:
                        pass
                return parsed_text
            if "text/plain" not in kind:raise ValueError("not_public_text_document")
            return decoded[:160000]
        except Exception as exc:
            if not is_pdf and "unsafe_" not in str(exc) and "nonpublic_dns" not in str(exc) and "ip_literal" not in str(exc):
                try:
                    cdp_text=_cdp_fetch_text(url)
                    if cdp_text:
                        return cdp_text
                except Exception:
                    pass
            raise
    try:
        with httpx.Client(timeout=httpx.Timeout(7,connect=4),
                          follow_redirects=False,
                          headers={"User-Agent":"LanjingCRM-PublicBuyerResearch/1.0"}) as client:
            with client.stream("GET",url) as response:
                if response.is_redirect:
                    target=urljoin(url,str(response.headers.get("location") or ""))
                    old_host=str(urlparse(url).hostname or "").lower().removeprefix("www.")
                    new_host=str(urlparse(target).hostname or "").lower().removeprefix("www.")
                    is_grounding=(old_host=="vertexaisearch.cloud.google.com"
                                  and urlparse(url).path.startswith("/grounding-api-redirect/"))
                    if (_redirect_count>=1 or not _safe_url(target)
                            or (new_host!=old_host and not is_grounding)):
                        raise ValueError("cross_host_redirect_not_followed")
                    return _safe_fetch(target,company_name,_redirect_count+1)
                response.raise_for_status()
                kind=str(response.headers.get("content-type") or "").lower()
                if not any(s in kind for s in ("html","pdf","text/plain","octet-stream")):
                    raise ValueError("not_public_text_document")
                raw=b""
                for chunk in response.iter_bytes(32768):
                    raw+=chunk
                    if len(raw)>2_200_000:raise ValueError("document_exceeds_cap")
    except Exception as exc:
        if not is_pdf and not isinstance(exc,ValueError):
            try:
                cdp_text=_cdp_fetch_text(url)
                if cdp_text:
                    return cdp_text
            except Exception:
                pass
        raise
    if ("%PDF" in raw[:12].decode("latin1",errors="ignore") or is_pdf):
        return _pdf_company_text(raw,company_name)
    decoded=raw.decode("utf-8",errors="replace")
    if "<html" in decoded[:1200].lower() or "text/html" in kind:
        parsed_text=PWR._parse_html(decoded)[0][:160000]
        if len(parsed_text.strip())<220:
            try:
                cdp_text=_cdp_fetch_text(url)
                if cdp_text and len(cdp_text.strip())>len(parsed_text.strip()):
                    return cdp_text
            except Exception:
                pass
        return parsed_text
    return decoded[:160000]


def _evidence_window(text,name,email=None):
    cleaned=" ".join(str(text or "").split())[:160000]
    if not _company_mentioned(cleaned,name):return ""
    key=_normalized(LEGAL.sub(" ",name))
    if not key:return ""
    # Company may be tokenized differently in annual PDF records; search
    # nearest appearance using compact rolling text, then bound to that row.
    span=min(len(cleaned),max(600,len(name)*20))
    for m in re.finditer(re.escape(str(name).split()[0]),cleaned,re.I):
        excerpt=cleaned[max(0,m.start()-130):min(len(cleaned),m.start()+span)]
        if _company_mentioned(excerpt,name):
            if not email or email.lower() in excerpt.lower():
                return excerpt[:950]
    if email:
        j=cleaned.lower().find(email.lower())
        if j>=0:
            excerpt=cleaned[max(0,j-450):min(len(cleaned),j+230)]
            if _company_mentioned(excerpt,name):return excerpt
    return ""


def _extract(text,customer,source_url,category,*,fetched):
    """Extract only literal addresses/identities present in source text."""
    name=customer["name"]
    candidates=[]
    if _is_privacy_policy_url(source_url):return candidates
    if not _company_attributed(text,customer,source_url,fetched):return candidates
    emails=list(dict.fromkeys(x.group(0).lower() for x in PWR.EMAIL_RE.finditer(text)))[:150]
    domain=str(customer.get("domain") or "").lower().removeprefix("www.")
    for email in emails:
        local,_,host=email.partition("@")
        if BAD_LOCAL.match(local) or not PURPOSE.cold_referral_eligible({"email":email}):continue
        excerpt=_evidence_window(text,name,email)
        if not excerpt:continue
        idx=excerpt.lower().find(email)
        before=excerpt[max(0,idx-180):idx] if idx>=0 else excerpt
        after=excerpt[idx+len(email):idx+len(email)+90] if idx>=0 else ""
        role_match=BUYER.search(before[-170:]+ " " +after[:55])
        department=bool(DEPT.match(local))
        person=NAME_ROLE.search(before[-165:]) if role_match else None
        contact_name=person.group(1).strip() if person else None
        if contact_name:
            # A directory row often reads 'PRIVATE LTD Ajit Singh Group
            # Purchase Head'. Do not call 'LTD Ajit Singh' a person's name.
            tokens=contact_name.split()
            while tokens and tokens[0].upper() in {
                    "LTD","LIMITED","PRIVATE","PVT","MR","MRS","MS"}:
                tokens.pop(0)
            while tokens and tokens[-1].lower() in {
                    "group","purchase","procurement","commercial","head"}:
                tokens.pop()
            contact_name=" ".join(tokens) if 2<=len(tokens)<=3 else None
        if contact_name in _BAD_NAME: contact_name=None
        # Email belonging to a different directory row must NOT become a
        # buyer just because an earlier procurement title is nearby.
        # Require either the literal departmental address, or a properly
        # anchored named-role pair near that personal address.
        if department:
            contact_name=None
        if not department:
            if not (role_match and contact_name):
                continue
            before_role=BUYER.search(before)
            if (not before_role or
                # If another literal email follows the purported buyer role,
                # this target email belongs to a different directory row.
                PWR.EMAIL_RE.search(before[before_role.end():])):
                continue
        role=("Procurement department" if department else role_match.group(0).strip())
        # A search-result snippet is weak evidence; never label as verified.
        candidates.append({
            "name":contact_name,"email":email,"role":role,"role_class":"采购",
            "source_url":source_url,"category":category,"fetched":bool(fetched),
            "publication_status":"historical_or_date_unconfirmed",
            "company_association":"same_domain" if host==domain or host.endswith("."+domain)
                else "cross_domain_requires_verification",
            "excerpt":excerpt[:600],
        })
    # AI-first structured extraction on fetched official/roster pages (2026-12-13):
    # handles multilingual titles, "Role: Name", Impressum, tables and team cards
    # with strict deterministic verbatim grounding. Falls back seamlessly to regex.
    if fetched and category != "ai_original_role_recheck":
        try:
            import official_staff_ai_extractor as AI_STAFF
            if AI_STAFF.available():
                for ai_lead in AI_STAFF.extract_staff_from_page(
                        text, company_name=name, domain=domain,
                        source_url=source_url, category=category):
                    if any(
                        str(x.get("name") or "").casefold() == str(ai_lead.get("name") or "").casefold()
                        and (x.get("email") or "") == (ai_lead.get("email") or "")
                        for x in candidates
                    ):
                        continue
                    candidates.append(ai_lead)
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning(
                "procurement_research ai staff extract fallback to regex (%s): %s",
                source_url[:100], type(exc).__name__)
    # Complementary deterministic regex extraction (and primary when AI is offline/in tests).
    for lead in _extract_name_role_pairs(
            text,customer,source_url,fetched=fetched,category=category):
        if any(str(x.get("name") or "").casefold()==str(lead.get("name") or "").casefold() and
               (not lead.get("email") or x.get("email")==lead["email"]) for x in candidates):
            continue
        candidates.append(lead)
    return candidates[:12]


def _stage2_named_email_targets(customer, research_context, findings):
    """Build Stage-2 targeted public-email & LinkedIn lookup hints for known named contacts."""
    import procurement_email_pattern_qev_service as PQ
    company = str(customer.get("name") or "").strip()
    domain = str(customer.get("domain") or "").strip().lower().removeprefix("www.")
    seen = set()
    targets = []

    def _consider(name, role, role_class, email):
        if str(email or "").strip():
            return
        clean_name = " ".join(str(name or "").split()).strip()
        if not clean_name or PQ.parse_person_name(clean_name) is None:
            return
        key = clean_name.casefold()
        if key in seen:
            return
        rank = PQ._role_rank({"role": role, "role_class": role_class})
        if rank is None or rank > 4:
            return
        seen.add(key)
        suggested = []
        if domain:
            suggested.append(f'"{clean_name}" "@{domain}"')
        if company:
            suggested.append(f'"{clean_name}" "{company}" email')
            suggested.append(f'"{clean_name}" "{company}" site:linkedin.com/in')
        targets.append((rank, {
            "name": clean_name,
            "role": str(role or role_class or ""),
            "suggested_queries": suggested[:3],
        }))

    for item in findings or []:
        if isinstance(item, dict):
            _consider(item.get("name"), item.get("role"), item.get("role_class"), item.get("email"))
    for item in ((research_context or {}).get("known_contacts") or []):
        if isinstance(item, dict):
            _consider(item.get("name"), item.get("role"), item.get("role_class"), item.get("email"))
    targets.sort(key=lambda x: (x[0], x[1]["name"]))
    return [row for _, row in targets[:4]]


def _sourced_buyer_route(item):
    """Completion means a verified same-domain procurement or direct decision-maker route."""
    email=str(item.get("email") or "").strip().lower()
    purpose=PURPOSE.classification(item)
    personal_decision_maker=(
        bool(email and not PURPOSE.is_shared_mailbox(email))
        and str(item.get("role_class") or "") in ("采购","技术研发","生产","管理层")
    )
    return bool(item.get("fetched") and email
                and email in str(item.get("excerpt") or "").lower()
                and (purpose in ("named_procurement","procurement_department") or personal_decision_maker)
                and item.get("company_association")=="same_domain"
                and item.get("identity_unconfirmed") is not True)


def investigate(customer,*,search_fn=None,fetch_fn=None,
                provider_fn=None,ai_allowed=True,research_context=None,
                linkedin_search_fn=None):
    import intel_search_gateway as SEARCH_GATEWAY
    def relevant_search(q,cap):
        # Serper (Google index) first when configured, keyless fallback.
        return SEARCH_GATEWAY.search(q,cap,country=customer.get("country"),
            purpose="procurement",relevance=lambda hit: (
            _company_attributed(str(hit.get("title") or "")+" "+str(hit.get("description") or ""),customer,hit.get("url") or "",False)
            or RESEARCH_CONTEXT.domain_match(hit.get("url") or "",customer.get("domain") or "")))
    searcher=search_fn or relevant_search
    fetcher=fetch_fn or (lambda url: _safe_fetch(
        url,company_name=customer.get("name") or ""))
    findings=[];attempts=[];seen=set();fetch_count=0
    # The free Duck/Bing endpoint has repeatedly returned dictionary,
    # election and celebrity results for exact corporate searches. Two
    # independent off-topic lanes are enough evidence that THIS backend
    # is unreliable for the present request. Keep this guard limited to
    # the real keyless adapter; injected/known-good searchers still get all
    # six categories. Native AI live web search remains the fallback.
    unreliable_keyless_lanes=0
    keyless_backend_degraded=False
    # Revisit already-known original sources and the company-controlled site
    # BEFORE generic search. This lane is only active when the orchestration
    # passes a sourced, bounded context; old synthetic direct callers stay
    # compatible. Original HTML, not search snippets, is the evidence.
    if research_context is not None:
        customer=dict(customer)
        identity=research_context.get("official_identity") or {}
        identity_confirmed=identity.get("status")=="official_alias_for_research"
        customer["research_domain_unconfirmed"]=not identity_confirmed
        domain=str(customer.get("domain") or "").strip().lower().removeprefix("www.")
        official_home=(["https://"+domain+"/"]
                       if domain and re.fullmatch(r"[a-z0-9.-]+",domain) else [])
        official_fallbacks=(
            _official_legal_and_team_fallbacks(domain, customer.get("country"))
            if official_home else [])
        known=list(research_context.get("existing_source_urls") or [])[:6]
        import local_chrome_cdp as CDP
        cdp_retry_urls=[]
        if CDP.is_available():
            for row in (research_context.get("prior_unopened_leads") or []):
                u=str((row or {}).get("source_url") or "").strip() if isinstance(row,dict) else ""
                if u and _safe_url(u) and u not in known and u not in cdp_retry_urls:
                    cdp_retry_urls.append(u)
                    if len(cdp_retry_urls)>=3:
                        break
        # Explicit previously identified source URLs outrank guessed page
        # slugs. One original association lead is more useful than four
        # 404s when the research request is budget- and time-bounded.
        import third_party_directory_policy as DIR_POLICY
        source_urls=list(dict.fromkeys(official_home+known+cdp_retry_urls+official_fallbacks))[:10+len(cdp_retry_urls)]
        checked=0;matches=0;failures=0
        for url in source_urls:
            if checked>=7+len(cdp_retry_urls):break
            if not _safe_url(url) or url in seen:continue
            if DIR_POLICY.is_directory_or_platform_host(url):
                continue
            seen.add(url);checked+=1
            try:
                body=fetcher(url)
                if DIR_POLICY.is_directory_page_content(
                        url, "", body, company_name=customer.get("name")):
                    continue
                if (RESEARCH_CONTEXT.domain_match(url,domain) and
                    (_company_mentioned(body,customer.get("name") or "") or
                     any(_company_mentioned(body,alias) for alias in customer.get("research_aliases") or []))):
                    customer["research_domain_unconfirmed"]=False
                    identity_confirmed=True
                source_entries=_extract(
                    body,customer,url,"first_party_or_known_source",fetched=True)
                if source_entries:
                    matches+=1
                    for item in source_entries:
                        key=(item.get("name") or "").strip().casefold()
                        address=(item.get("email") or "").strip().lower()
                        previous=next((v for v in findings if
                            (key and str(v.get("name") or "").strip().casefold()==key
                             and (not address or not v.get("email") or
                                  str(v.get("email")).lower()==address))
                            or (not key and address and not v.get("name")
                                and str(v.get("email") or "").lower()==address)),None)
                        if previous:
                            other=previous.setdefault("corroborating_source_urls",[])
                            if url!=previous["source_url"] and url not in other:
                                other.append(url)
                            if address and not previous.get("email"):
                                previous["email"]=address
                        elif key or address:
                            findings.append(item)
            except Exception:
                failures+=1
        attempts.append({"category":"first_party_or_known_sources",
                         "status":"fetched" if checked else "no_eligible_sources",
                         "checked":checked,"matching_sources":matches,
                         "document_failures":failures,"results":len(findings),
                         "company_identity_corroborated":identity_confirmed})
    search_plan = list(queries(customer)[:MAX_QUERIES])
    try:
        import flash_research_funnel as _FLASH_FUNNEL
        if _FLASH_FUNNEL.available():
            search_plan = _FLASH_FUNNEL.augment_queries(customer, search_plan, max_extra=2)[: MAX_QUERIES + 2]
    except Exception as _ff_q_exc:
        import logging as _ff_log
        _ff_log.getLogger(__name__).warning("flash_research_funnel augment_queries failed: %s", type(_ff_q_exc).__name__)
    for category,query in search_plan:
        if search_fn is None and unreliable_keyless_lanes>=2:
            keyless_backend_degraded=True
            attempts.append({
                "category":category,"query":query,
                "status":"skipped_unreliable_search_backend","results":0,
                "reason":"two_off_topic_or_unavailable_search_lanes",
                "source_urls":[]})
            continue
        try:
            hits=searcher(query,MAX_RESULTS_PER_QUERY) or []
            if not isinstance(hits,list):raise ValueError("search_result_not_list")
            if len(hits) >= 4:
                try:
                    import flash_research_funnel as _FLASH_FUNNEL
                    if _FLASH_FUNNEL.available():
                        hits = _FLASH_FUNNEL.rank_and_filter_hits(customer, hits, limit=MAX_RESULTS_PER_QUERY)
                except Exception as _ff_r_exc:
                    import logging as _ff_log
                    _ff_log.getLogger(__name__).warning("flash_research_funnel rank_and_filter_hits failed: %s", type(_ff_r_exc).__name__)
            rec={"category":category,"query":query,"status":"searched",
                 "results":min(len(hits),MAX_RESULTS_PER_QUERY),"source_urls":[]}
            for hit in hits[:MAX_RESULTS_PER_QUERY]:
                if not isinstance(hit,dict):continue
                url=str(hit.get("url") or "").strip()
                if not _safe_url(url) or url in seen:continue
                seen.add(url)
                title=str(hit.get("title") or "")[:200]
                snippet=str(hit.get("description") or hit.get("snippet") or "")[:1000]
                indexed=title+" "+snippet
                if not _company_attributed(indexed,customer,url,False) and not (
                        RESEARCH_CONTEXT.domain_match(url,customer.get("domain") or "")):
                    continue
                rec["source_urls"].append(url)
                # Search metadata alone is not source-verified evidence.
                entries=_extract(indexed,customer,url,category,fetched=False)
                # Prefer retrieving source text, especially association/PDF
                # roster pages; never pretend unavailable documents were read.
                if fetch_count<MAX_DOCUMENT_FETCH and (
                        category in {"official_site_roles","association_roster","import_export","exhibitor_catalogue","purchase_roles","professional_profiles","purchase_department"}
                        or bool(entries)):
                    fetch_count+=1
                    try:
                        body=fetcher(url)
                        if body:
                            source_entries=_extract(body,customer,url,category,fetched=True)
                            if source_entries:entries=source_entries
                            else:rec.setdefault("document_failures",[]).append("no_matching_company_contact")
                    except Exception as exc:
                        from shared_business_transport import error_class
                        rec.setdefault("document_failures",[]).append(type(exc).__name__+":"+error_class(exc))
                for item in entries:
                    key=(item.get("email") or item.get("name") or "",url)
                    if not key[0] or key in {(x.get("email") or x.get("name") or "",x["source_url"]) for x in findings}:continue
                    findings.append(item)
                    if len(findings)>=16:break
                if len(findings)>=16:break
            if rec["results"] and not rec["source_urls"]:
                rec["status"]="off_topic_results_not_company_evidence"
            if SEARCH_GATEWAY.served_by_serper(hits):
                rec["provider"]="serper_google"
            # The off-topic guard targets the polluted KEYLESS backend only;
            # an indexed-search miss for one lane is not backend failure.
            if (search_fn is None and rec["status"]==
                    "off_topic_results_not_company_evidence"
                    and not SEARCH_GATEWAY.served_by_serper(hits)):
                unreliable_keyless_lanes+=1
            attempts.append(rec)
        except Exception as exc:
            attempts.append({"category":category,"query":query,
                             "status":"unavailable","error":type(exc).__name__})
            if search_fn is None:
                unreliable_keyless_lanes+=1
    ai_status="not_needed"
    ai_unverified_candidates=0
    weak_original_unavailable=[]
    ai_candidate_audit=[]
    # A management/R&D/name-only lead is useful, but it does not establish
    # that the procurement contact search is exhausted. Continue to
    # independent AI research when the full current worker context is present
    # and no sourced purchasing address was found.
    if customer.get("research_domain_unconfirmed"):
        for x in findings:x["identity_unconfirmed"]=True
    buyer_address_found=any(_sourced_buyer_route(x) for x in findings)
    import linkedin_public_research_service as LINKEDIN_PUB
    serper_li={"provider":"skipped","company_page":None,"people":[],"queries_run":[]}
    if linkedin_search_fn is not None or (search_fn is None and LINKEDIN_PUB.serper_configured()):
        serper_li=LINKEDIN_PUB.investigate_company_linkedin(customer,search_fn=linkedin_search_fn)
        if serper_li.get("queries_run"):
            attempts.append({
                "category":"linkedin_public_index",
                "status":"ok" if (serper_li.get("company_page") or serper_li.get("people")) else "no_match",
                "provider":serper_li.get("provider"),
                "results":len(serper_li.get("people") or [])+(1 if serper_li.get("company_page") else 0),
                "company_url":(serper_li.get("company_page") or {}).get("url"),
                "people_count":len(serper_li.get("people") or []),
            })
    ai_report_contacts=[]
    if not findings or (research_context is not None and not buyer_address_found):
        if provider_fn is None and search_fn is None and ai_allowed:
            # Public source research is the only context sent to the live AI.
            # Private CRM conversations, prices and contact notes are absent.
            try:
                import email_ai_provider as AIP
                if (AIP.provider_status().get("callable")
                        and AIP.current_mode() not in ("disabled","fake","none","off")):
                    provider_fn=AIP.discover_procurement_contacts
            except Exception:
                provider_fn=None
        if not ai_allowed:
            ai_status="daily_budget_deferred"
        elif provider_fn is None:
            import email_ai_provider as AIP
            ai_status="provider_quota_wait" if AIP.quota_wait_state("discover_procurement_contacts_v1") else "not_configured_or_mock_search"
        else:
            try:
                serper_people_as_findings=[
                    {"name":p.get("name"),"role":p.get("role"),"role_class":p.get("role_class"),"email":""}
                    for p in (serper_li.get("people") or [])
                ]
                stage2_targets=_stage2_named_email_targets(customer,research_context,findings+serper_people_as_findings)
                prior_unopened=list((research_context or {}).get("prior_unopened_leads") or [])
                for p in (serper_li.get("people") or [])[:6]:
                    prior_unopened.append({
                        "name":p.get("name"),"reported_role":p.get("role"),
                        "source_url":p.get("linkedin_url"),
                        "model_excerpt_for_followup":p.get("excerpt") or "",
                    })
                li_co_url=(serper_li.get("company_page") or {}).get("url")
                li_company_note=(f" Known LinkedIn company page: {li_co_url}." if li_co_url else "")
                payload={
                    "customer_id": (research_context or {}).get("customer_id"),
                    "research_budget":{"max_search_rounds":4,"max_sources":min(6,MAX_DOCUMENT_FETCH)},
                    "public_company":{"name":customer.get("name"),
                        "domain":customer.get("domain"),
                        "country":customer.get("country"),
                        "official_identity_aliases":customer.get("research_aliases") or [],
                        "stored_domain_identity_corroborated":not customer.get("research_domain_unconfirmed",True)},
                    "known_contacts":(research_context or {}).get("known_contacts") or [],
                    "stage2_named_email_targets":stage2_targets,
                    "prior_prospect_contact_hints":(research_context or {}).get("prior_prospect_contact_hints") or [],
                    "existing_source_urls":(research_context or {}).get("existing_source_urls") or [],
                    "unresolved_questions":(research_context or {}).get("unresolved_questions") or [],
                    "prior_source_discovery":{"fetched_sources":sum(
                        x.get("matching_sources",0) for x in attempts
                        if x.get("category")=="first_party_or_known_sources"),
                        "named_leads":sum(bool(x.get("name")) for x in findings)+len(serper_li.get("people") or [])},
                    "business_contact_relevance_review":{
                        "supplier":"Qingdao Lanjing Chemical",
                        "supplier_product_families":"antioxidants, UV absorbers, HALS, flame retardants, rubber additives and actual in-stock polymer additives",
                        "buyer_company_type":("specialty chemicals distributor"
                            if str(customer.get("type") or "").lower() in
                            ("distributor","distribution","trader") else
                            "verify from this customer's original official business pages"),
                        "evaluate_for_each_person":[
                            "exact business segment (compounding/film/packaging/engineering resin/adhesives/coatings/other)",
                            "relevance of that segment to specific Lanjing product groups",
                            "what ORIGINAL evidence actually establishes about current job and supplier selection authority",
                            "distinguish supplier partnership/portfolio manager vs operational buyer vs sales account manager vs unrelated technical expert",
                            "credible reason to contact or only a possible referral; do not assume purchase of any grade",
                            "quote first-party original person-profile evidence, not generic site menu or market-navigation terms",
                        ],
                        "selection_policy":"Recommend in business-fit order with evidence, not simply the first real employee. For a distributor, supplier relationship or portfolio market managers can be legitimate P2 cooperation leads without being labelled procurement P0.",
                        "confidence_boundary":"A valid personal mailbox proves neither purchasing role nor interest. No fabricated email format, product demand, sector, direct purchasing authority or current employment.",
                    },
                    "original_source_leads":[{
                        "name":str(x.get("name") or ""),
                        "literal_email":str(x.get("email") or ""),
                        "role":str(x.get("role") or ""),
                        "source_url":str(x.get("source_url") or ""),
                        "source_is_original":bool(x.get("fetched")),
                        "source_excerpt":str(x.get("excerpt") or "")[:360],
                        "contact_purpose":PURPOSE.classification(x),
                        "current_employment_confirmed":False,
                    } for x in findings[:10]],
                    "prior_unopened_leads":prior_unopened[:12],
                    "keyless_search_degraded":keyless_backend_degraded,
                    "research_objective":(
                        "Stage 1: Verify known leads first and find the BEST relevant buyers, "
                        "supplier-onboarding decision-makers and category/portfolio "
                        "managers for this specific company's polymer-additives "
                        "business, then adjacent technical/R&D and management "
                        "referrals only where supported." + li_company_note + " "
                        "Always include public LinkedIn index searches (site:linkedin.com/company "
                        "and multilingual site:linkedin.com/in for Procurement/Purchasing/Buyer/Sourcing/"
                        "Supply Chain/Einkauf/Acquisti/Compras/Achats/Zakupy/R&D/Managing Director/CEO) "
                        "disambiguated with the customer's English country name and plastics/polymer/chemical "
                        "industry or domain so foreign homonym companies (e.g. a US/UK/India namesake, IT firm, "
                        "accounting firm, or certification acronym) are NEVER attached; return exact canonical "
                        "linkedin.com/in/ URLs and verbatim search snippets as indexed_unopened leads "
                        "(never invent emails). "
                        "Stage 2: For any named purchasing, R&D or leadership contact lacking an email "
                        "(including stage2_named_email_targets), use remaining search rounds to run "
                        "targeted person-email lookups ('\"<Name>\" \"@<domain>\"', '\"<Name>\" \"<Company>\" email', "
                        "exhibitor PDFs, association rosters, press releases) and capture their exact public "
                        "linkedin.com/in/ profile URL if printed publicly. "
                        "Evaluate role, business vertical, Lanjing fit and supplier-introduction evidence. "
                        "An unrelated named employee is not a buyer. A distributor's "
                        "supplier-relationship market manager may be relevant even "
                        "without a literal Procurement title."),
                    "source_categories":[x["category"] for x in attempts],
                    "source_statuses":[{"type":x["category"],
                            "status":x.get("status"),"hits":x.get("results",0)}
                            for x in attempts],
                    "constraints":[
                        "Only legal company identity and publicly accessible materials",
                        "All emails and names must be printed literally in a cited original source",
                        "Homepage navigation, markets, products or taxonomy labels are not person names; verify a real individual on an original staff page or organization directory",
                        "No guessing names, positions, email formats, current employment, or purchases",
                        "For each literal email, independently infer its actual business purpose from the exact official source passage, not MX, name or nearby unrelated headings. Quote the mailbox-specific label; distinguish procurement, technical, management, general referral, sales, investor/shareholder relations, finance, recruitment, legal and other unrelated functions. Do not use explicitly unrelated channels as buyer referrals. Unknown purpose is not procurement or management; continue research or use a documented general inquiry route.",
                        "Do not use sales/export or product sales inquiry inboxes as procurement referral routes",
                        "MX never proves current job or elevates mailbox purpose; distinguish a named person from department and generic mailbox",
                        "Keep name-only leads as unverified research evidence, do not infer addresses",
                        "Report person and corporate source verbatim, not only guessed email patterns",
                        "Research only. No communications or CRM writes"],
                }
                from agent_research_entrypoints import active_plan
                agent_plan=active_plan("discover_procurement_contacts_v1")
                if agent_plan is None:
                    try:
                        import flash_research_funnel as _FLASH_FUNNEL
                        if _FLASH_FUNNEL.available():
                            _f_brief = _FLASH_FUNNEL.build_prefilter_brief(customer, findings, attempts, serper_li)
                            if _f_brief:
                                payload["flash_prefilter_brief"] = _f_brief
                                payload["research_budget"] = {"max_search_rounds": 2, "max_sources": min(4, MAX_DOCUMENT_FETCH)}
                    except Exception as _ff_b_exc:
                        import logging as _ff_log
                        _ff_log.getLogger(__name__).warning("flash_research_funnel build_prefilter_brief failed: %s", type(_ff_b_exc).__name__)
                if agent_plan is not None:
                    agent_plan.validate_input("discover_procurement_contacts_v1",
                        "procurement-public-sources-v1",payload,agent_plan.request.business_schema)
                report=provider_fn(payload)
                gateway_originals=agent_plan.opened_originals(report) if agent_plan is not None else None
                native_activity=None
                audit=(report.get("_provider_audit") or {}) if isinstance(report,dict) else {}
                if audit.get("provider_profile_id")=="antigravity-neon":
                    import antigravity_business_runtime as NATIVE
                    import antigravity_crm_route as NATIVE_ROUTE
                    import email_ai_provider as AIP
                    receipt=NATIVE.load_research_originals(AIP.RUNTIME_SETTINGS_PATH,
                        audit.get("result_receipt_id"),
                        NATIVE_ROUTE.build_scope("discover_procurement_contacts_v1",payload),
                        task="discover_procurement_contacts_v1",field="contacts",
                        claims=report.get("contacts"))
                    # Existing extraction sees actual reader text, not the
                    # model's citation. Missing URLs remain unopened leads.
                    gateway_originals={r["url"]:(r["final_url"],r["excerpt"]) for r in receipt["originals"]}
                    native_activity={"receipt_id":audit.get("result_receipt_id"),
                        "source_attempts":receipt["read_attempts"],"search_attempts":receipt["search_attempts"],
                        "opened_originals":receipt["reads"],
                        "new_provider_call":audit.get("new_provider_call") is True}
                ai_status="completed" if isinstance(report,dict) else "invalid_json"
                # Do not silently drop the model's 13th+ named lead.
                # Original-page network verification remains independently
                # bounded by MAX_DOCUMENT_FETCH; every returned candidate
                # still gets a durable, non-sendable evidence disposition.
                ai_fetch_count=0
                ai_report_contacts=list(report.get("contacts") or []) if isinstance(report,dict) else []
                for row in ai_report_contacts:
                    if not isinstance(row,dict):continue
                    url=str(row.get("source_url") or "").strip()
                    excerpt=str(row.get("evidence_excerpt") or "")[:1800]
                    email=str(row.get("email") or "").strip().lower()
                    name=" ".join(str(row.get("name") or "").split())[:100]
                    title=" ".join(str(row.get("job_title") or "").split())[:100]
                    candidate_log={
                        "name":name,"reported_role":title,
                        "source_url":url[:550],
                        "model_claimed_email_unverified":email[:180],
                        "model_excerpt":excerpt[:360],
                        "evidence_grade":"model_claim_unchecked",
                        "may_create_outreach":False,
                        "role_business_fit_model_note":str(
                            row.get("business_relevance_reason") or
                            row.get("business_fit") or "")[:380],
                        "supplier_authority_model_note":str(
                            row.get("supplier_relationship_evidence") or
                            row.get("procurement_authority_evidence") or "")[:380],
                    }
                    ai_candidate_audit.append(candidate_log)
                    # Do not treat the model's EXCERPT as an independent
                    # source, or reject a real source just because its quote
                    # omits the company header. Independently fetch and
                    # check the ORIGINAL page's company+person+role instead.
                    if not _safe_url(url):
                        candidate_log.update(
                            disposition="rejected_invalid_source_url",
                            reason="no_safe_public_original_url")
                        continue
                    # The model's own quoted excerpt is NOT independent
                    # evidence: it may be fabricated. Never insert contact
                    # rows from model-only snippets. Require a successful
                    # trusted fetch of the original URL with the actual
                    # literal buyer + company + email shown in its body.
                    entries=[]
                    opened_via_gateway=gateway_originals is not None and url in gateway_originals
                    source_opened=opened_via_gateway
                    if "_ai_fetched_pages" not in locals():
                        _ai_fetched_pages={}
                    cached_page_hit=(not opened_via_gateway) and (url in _ai_fetched_pages)
                    if opened_via_gateway or cached_page_hit or ai_fetch_count<MAX_AI_DOCUMENT_FETCH:
                        if not opened_via_gateway and not cached_page_hit:
                            ai_fetch_count+=1
                        try:
                            if opened_via_gateway:
                                actual=gateway_originals[url][1]
                            elif cached_page_hit:
                                actual=_ai_fetched_pages[url]
                            else:
                                actual=fetcher(url)
                                _ai_fetched_pages[url]=actual
                            if actual is not None:
                                source_opened=True
                            person=_independently_supported_ai_person(
                                actual,customer,url,row)
                            if person is not None:
                                entries=[person]
                            else:
                                official_mail=_independently_supported_official_personal_email(
                                    actual,customer,url,row)
                                if official_mail is not None:
                                    entries=[official_mail]
                            if not entries or (email and DEPT.match(email.partition("@")[0]) and not any(e.get("email")==email for e in entries)):
                                # Also fall back to corporate/departmental contact extraction
                                # even when the AI supplied a department label in `name`.
                                extracted=_extract(
                                    actual,customer,url,
                                    "ai_live_public_source",fetched=True)
                                if extracted:
                                    entries=entries+extracted if entries else extracted
                        except Exception:
                            pass
                    if not entries:
                        ai_unverified_candidates+=1
                        # IMPORTANT: Preserve a blocked or unconfirmed original
                        # (e.g. a professional profile returning 403) ONLY as a
                        # non-sendable, non-verified RESEARCH hint. The
                        # model's citation is NOT independently verified.
                        # No email is promoted and no contact is inserted.
                        joined=" ".join(excerpt.split()).casefold()
                        attributable=(name and len(name.split())>=2
                                and not any(
                                    str(lead.get("name") or "").casefold()
                                    ==name.casefold() and lead.get("fetched")
                                    for lead in findings)
                                and name.casefold() in joined
                                and (_company_mentioned(
                                    joined,customer.get("name") or "")
                                    or RESEARCH_CONTEXT.domain_match(
                                        url,customer.get("domain") or "")))
                        already_shortlisted=any(
                                    hint["name"].casefold()==name.casefold()
                                    and hint["source_url"]==url
                                    for hint in weak_original_unavailable)
                        if attributable:
                            if (len(weak_original_unavailable)<12
                                    and not already_shortlisted):
                                weak_original_unavailable.append({
                                    "name":name,"reported_role":title,
                                    "source_url":url,
                                    "evidence_grade":("opened_original_unconfirmed" if source_opened else "model_citation_unopened"),
                                    "source_opened":source_opened,
                                    "mailbox_verified":False,
                                    "may_create_outreach":False,
                                    "reason":"original_person_role_not_independently_confirmed",
                                    "model_excerpt_for_followup":excerpt[:320],
                                })
                            candidate_log.update(
                                disposition="research_hint_unverified",
                                reason=("queued_in_shortlist"
                                        if len(weak_original_unavailable)<12
                                        or already_shortlisted else
                                        "saved_in_full_ledger_beyond_context_shortlist"))
                        else:
                            candidate_log.update(
                                disposition="audit_only_unattributed",
                                reason="missing_corroborated_name_company_or_source")
                    else:
                        candidate_log.update(
                            disposition="original_person_source_confirmed",
                            reason="independent_original_page_recheck")
                    for item in entries:
                        if email and str(item.get("email") or "").lower()!=email:
                            if (not item.get("email") and row.get("name")
                                    and _clean_person_name_for_compare(item.get("name") or "")
                                    ==_clean_person_name_for_compare(row["name"])):
                                item["email_association_unverified"]=True
                            else:
                                continue
                        if not email and row.get("name") and _clean_person_name_for_compare(
                                item.get("name") or "")!=_clean_person_name_for_compare(
                                row["name"]):
                            continue
                        key=((item.get("email") or item.get("name") or "").casefold(),url)
                        if not key[0] or any(
                            ((x.get("email") or x.get("name") or "").casefold(),
                             x["source_url"])==key
                            for x in findings):continue
                        item["publication_status"]="ai_cited_historical_current_role_unverified"
                        # These are unverified model interpretations,
                        # preserved for a human decision, not employment or
                        # purchase authority evidence.
                        item["ai_business_fit_hypothesis"]=candidate_log.get(
                            "role_business_fit_model_note") or ""
                        item["ai_supplier_authority_hypothesis"]=candidate_log.get(
                            "supplier_authority_model_note") or ""
                        findings.append(item)
                attempts.append({"category":"ai_live_public_source",
                    "status":ai_status,"results":len(findings),
                    "unverified_source_claims":ai_unverified_candidates,
                    "unopened_research_hints":weak_original_unavailable,
                    "candidate_dispositions":ai_candidate_audit,
                    **({"native_research_activity":native_activity} if native_activity is not None else {})})
            except Exception as exc:
                import email_ai_provider as AIP
                ai_status=("provider_quota_wait" if isinstance(exc,AIP.ProviderQuotaError)
                    else "result_uncertain" if isinstance(exc,AIP.ProviderResultUncertain) or isinstance(exc.__cause__,(AIP.RECEIPTS.OutcomeUncertain,AIP.RECEIPTS.DuplicatePending))
                    else "unavailable:"+type(exc).__name__)
                attempts.append({"category":"ai_live_public_source",
                                 "status":ai_status,"results":0})
    if customer.get("research_domain_unconfirmed"):
        for x in findings:x["identity_unconfirmed"]=True
    ai_li=LINKEDIN_PUB.extract_linkedin_leads_from_ai_report(
        customer,ai_report_contacts,weak_original_unavailable)
    merged_li=LINKEDIN_PUB.merge_linkedin_results(serper_li,ai_li)
    return {"version":VERSION,"coverage":attempts,"findings":findings[:16],
            "sources_checked":[x["category"] for x in attempts],
            "ai_fallback_status":ai_status,
            "linkedin_public_company":merged_li.get("company_page"),
            "linkedin_public_people":merged_li.get("people") or [],
            "research_metrics":{
                "named_leads":sum(bool(x.get("name")) for x in findings),
                "literal_emails":sum(bool(x.get("email")) for x in findings),
                "fetched_source_leads":sum(bool(x.get("fetched")) for x in findings),
                "mailbox_mx_verified_here":0,
                "unopened_named_research_hints":len(weak_original_unavailable),
                "model_candidates_audited":len(ai_candidate_audit),
                "keyless_search_degraded":keyless_backend_degraded,
                "linkedin_company_found":bool(merged_li.get("company_page")),
                "linkedin_people_found":len(merged_li.get("people") or []),
                "search_result_count":sum(int(x.get("results") or 0)
                    for x in attempts if x.get("category") not in (
                        "first_party_or_known_sources","ai_live_public_source")),
            },
            "has_procurement_candidate":any(_sourced_buyer_route(x) for x in findings),
            "other_relevant_business_leads":sum(
                bool(x.get("name")) and _role_class(x.get("role"))!="采购"
                for x in findings),
            "all_channels_attempted":len(attempts)>=MAX_QUERIES,
            "research_only":True,"sent":False}


def persist(conn,customer,result,*,repository=None):
    """Only tentative contacts with preserved citations. Never unlock DNC."""
    created=[];existing=[];conflicts=[];enriched=[]
    import database_access as DB_ACCESS
    from prospect_promotion_repository import PromotionRepository
    repo=repository or PromotionRepository(conn,dialect=DB_ACCESS.db_dialect(conn))
    if repo.conn is not conn:raise ValueError("Research repository connection mismatch")
    if repo.index:
        from postgres_rehearsal_adapter import require_transaction
        require_transaction(conn)
        conn.execute("SELECT pg_advisory_xact_lock(76431004)")
    idgen=repo.idgen("contacts","CON")
    for item in (result.get("findings") or [])[:16]:
        email=str(item.get("email") or "").strip().lower() or None
        name=str(item.get("name") or "").strip() or None
        url=str(item.get("source_url") or "")
        if (name and _looks_like_navigation_not_person(
                url,item.get("excerpt") or "",direct_email=bool(email))):
            result.setdefault("rejected_navigation_contacts",[]).append({
                "name":name,"role":item.get("role"),"source_url":url,
                "reason":"homepage_market_navigation_is_not_person_profile",
                "outreach_eligible":False})
            continue
        if name and email and PURPOSE.is_shared_mailbox(email):
            if not DEPT.match(email.partition("@")[0]):email=None
            else:name=None
        if email and not any(m.group(0).lower()==email for m in PWR.EMAIL_RE.finditer(str(item.get("excerpt") or ""))):
            email=None
        if not _safe_url(url) or not (email or name):continue
        if email:
            duplicate=repo.rows("research_duplicate_email",email)
        else:
            duplicate=repo.rows("research_duplicate_name",customer["id"],name)
        if any(x["customer_id"]!=customer["id"] for x in duplicate):
            conflicts.append({"email":email,"reason":"other_customer_email_or_identity"})
            continue
        if duplicate:
            # A strong, literal FIRST-PARTY source can fill a blank historical
            # name/role for the same exact email. It cannot change MX,
            # verify_result, DNC, approval, or a different recorded identity.
            if (email and name and item.get("fetched")
                    and RESEARCH_CONTEXT.domain_match(
                        url,customer.get("domain") or "")):
                old=repo.row("research_existing_contact",duplicate[0]["id"],customer["id"])
                if old:
                    old=dict(old)
                    if (not old.get("name") or
                            str(old.get("name") or "").casefold()==name.casefold()):
                        weak_role=str(old.get("role") or "").lower().strip()
                        update_role=not weak_role or weak_role in (
                            "sales","sales / referral","sales/referral","other")
                        changed=(not old.get("name") or update_role)
                        evidence="【官方页面新线索·任职待核】"+url[:450]+"；"+str(
                            item.get("excerpt") or "")[:340]
                        if changed and evidence not in str(old.get("notes") or ""):
                            repo._lookup("research_enrich_contact",name,
                                 item.get("role") if update_role else old.get("role"),
                                 item.get("role_class") if update_role else old.get("role_class"),
                                 (str(old.get("notes") or "")+"\n"+evidence)[-4000:],
                                 old["id"],customer["id"],name)
                            enriched.append({"id":old["id"],"source_url":url,
                                             "identity_verified":False,
                                             "email_verified_here":False})
            existing.append(duplicate[0]["id"]);continue
        note=("【公开相关业务联系人研究·候选，尚未验证】\n"
              "渠道："+str(item.get("category") or "")+"\n"
              "来源："+url[:550]+"\n"
              "证据："+str(item.get("excerpt") or "")[:600]+"\n"
              "证据等级："+("已读取源页面" if item.get("fetched") else "仅搜索索引摘录")+"\n"
              "当前任职、岗位、邮箱归属与采购需求均未独立确认；"
              "跨域邮箱必须核验企业关联；不自动发送。")
        if item.get("identity_unconfirmed"):
            note+="\n企业主体待核（官网未独立确认）"
        fit=" ".join(str(item.get("ai_business_fit_hypothesis") or "").split())[:360]
        authority=" ".join(str(item.get("ai_supplier_authority_hypothesis") or "").split())[:360]
        if fit or authority:
            note+="\n【AI 商务相关性假设，未独立核实】"
            if fit:note+="\n产品线匹配判断："+fit
            if authority:note+="\n供应商引入职责假设："+authority
        cid=idgen.next()
        repo._lookup("research_insert_contact",cid,customer["id"],name,item.get("role"),
           item.get("role_class") or _role_class(item.get("role")),
           email,mailbox_kind(email,name),SOURCE_PREFIX+url[:550],
           ("external_agent_unverified_needs_research"
            if item.get("company_association")=="same_domain" and not item.get("identity_unconfirmed") else
            "public_cross_domain_or_identity_unverified_needs_research"),
           note)
        created.append({"id":cid,"email":email,"name":name,
                        "source_url":url,"verified":False})
    li_saved={"company_saved":False,"created":[],"enriched":[],"skipped":0}
    if result.get("linkedin_public_company") or result.get("linkedin_public_people"):
        import linkedin_public_research_service as LINKEDIN_PUB
        li_saved=LINKEDIN_PUB.persist_linkedin_findings(
            conn,customer,
            company_page=result.get("linkedin_public_company"),
            people=result.get("linkedin_public_people"),
            actor=VERSION,commit=False)
    return {"created":created,"existing":existing,"conflicts":conflicts,
            "enriched":enriched,
            "linkedin_company_saved":bool(li_saved.get("company_saved")),
            "linkedin_contacts_created":li_saved.get("created") or [],
            "linkedin_contacts_enriched":li_saved.get("enriched") or []}



def _next_customer(conn,current):
    from prospect_promotion_repository import PromotionRepository
    repo=PromotionRepository(conn,dialect="sqlite")
    due=str(current or now_str())
    return _select_customer(conn,due,repository=repo,
        automatic_inputs=lambda:_sqlite_selection_inputs(conn,due,repository=repo))


def _select_customer(conn,due,*,repository,automatic_inputs):
    """Original selection order; lazy inputs preserve the early returns."""
    if repository.conn is not conn:raise ValueError("Selection repository connection mismatch")
    import procurement_schedule_policy as SCHED
    manual=SCHED.next_manual(conn,due,repository=repository)
    if manual:return manual
    # QEV Invalid recovery jobs get priority BEFORE generic acquisition, but
    # only while the SAME bounded procurement-research worker is actually
    # due. Reuse its customer quota, daily research ceiling and evidence
    # checks; recovery never licenses a separate paid AI call.
    urgent=_urgent_recovery_customer(conn,due,repository=repository)
    if urgent:return urgent
    return _automatic_customer(conn,due,repository=repository,**automatic_inputs())


def _sqlite_selection_inputs(conn,due,*,repository):
    # Both historical held-EML reviews AND new pre-AI contact reviews
    # prioritize research. The latter does not waste a first-touch writing
    # call merely to create an EML/hold. Neither may bypass daily budget.
    from lanjing_generic_recipient_review import ensure_schema
    ensure_schema(conn)
    # Old synthetic and migrated provider audit tables may not have receipt
    # provenance. In that case count all records conservatively; only known
    # no-execution receipt sources are excluded when the column exists.
    audit_fields={str(r[1]) for r in repository.rows("provider_audit_fields")}
    import account_limit_config as LIMIT
    eligible=_selection_eligible_owners(
        per_owner=LIMIT.per_account(conn,"procurement_daily"),
        accounts=lambda:LIMIT.accounts(conn),
        budget_for_owner=lambda uid:_provider_research_budget(conn,due,owner_user_id=uid))
    import prospect_procurement_first_v3 as STAGE
    import prospect_post_promotion_v3 as POST
    import lanjing_intake_dependency_recovery as DEP
    capacity_owners=_selection_capacity_owners(conn,eligible,post_enabled=POST.enabled())
    return dict(eligible=eligible,capacity_owners=capacity_owners,
        receipt_column="receipt_source" in audit_fields,
        receipt_id_column="receipt_id" in audit_fields,
        stage_enabled=STAGE.enabled(),
        post_enabled=POST.enabled(),dependency_enabled=DEP.enabled())


def _selection_eligible_owners(*,per_owner,accounts,budget_for_owner):
    """Original owner ordering and budget eligibility; no reservation."""
    import procurement_schedule_policy as SCHED
    if not per_owner:return []
    return [x["id"] for x in accounts()
            if SCHED.reserve_budget(budget_for_owner(x["id"]),False)["eligible"]]


def _selection_capacity_owners(conn,eligible,*,post_enabled,repository=None):
    """Original pending-email capacity projection, never acquire a slot."""
    if repository is not None and repository.conn is not conn:
        raise ValueError("Selection capacity repository connection mismatch")
    if not post_enabled or not eligible:return []
    import approval_budget_service as ABS
    if repository is None:
        return [u for u in eligible if ABS.check(conn,"email",owner_user_id=u)["allowed"]]
    with repository.snapshot():
        return [u for u in eligible if ABS.check(conn,"email",owner_user_id=u,repository=repository)["allowed"]]


def _urgent_recovery_customer(conn,due,*,repository=None):
    from prospect_promotion_repository import PromotionRepository
    from procurement_selection_queries import URGENT_SQLITE,URGENT_POSTGRES
    repo=repository or PromotionRepository(conn,dialect="sqlite")
    if not repo.row("post_link_table","crm_contact_recovery_jobs"):return None
    return conn.execute(URGENT_POSTGRES if repo.index else URGENT_SQLITE,(due,due)).fetchone()


def _automatic_customer(conn,due,eligible,capacity_owners,*,receipt_column,stage_enabled,post_enabled,dependency_enabled,receipt_id_column=None,repository=None):
    """Original selector. Owner budget/capacity inputs come from the scheduler."""
    from prospect_promotion_repository import PromotionRepository
    from procurement_selection_queries import AUTOMATIC_SQLITE,AUTOMATIC_POSTGRES
    repo=repository or PromotionRepository(conn,dialect="sqlite")
    marker="%s" if repo.index else "?"
    if receipt_id_column is None:
        receipt_id_column=receipt_column
    proven_reuse_clause=(
        """ AND COALESCE(a.receipt_source,'') NOT IN
                       ('cached','verified_prior_provider_receipt_replay',
                        'deduplicated_no_call')""" if receipt_column else "")
    receipt_distinct="pa.receipt_id" if receipt_id_column else "pa.id"
    new_receipt_clause=(
        "AND pa.receipt_source IN ('new_codex_execution','new_http_execution','new_antigravity_execution') AND COALESCE(pa.receipt_id,'')<>''"
        if (receipt_column and receipt_id_column) else "AND 1=0")
    owner_order=("CASE WHEN c.owner_user_id IN ("+",".join(marker for _ in eligible)+") THEN 0 ELSE 1 END," if eligible else "")
    prospect_order=("WHEN c.source_primary='Prospect Discovery' AND EXISTS(SELECT 1 FROM prospect_candidates p WHERE p.crm_customer_id=c.id AND p.id=c.source_ref AND p.discovery_status='promoted_to_crm') AND NOT EXISTS(SELECT 1 FROM email_outbox m WHERE m.customer_id=c.id AND m.sent_at IS NOT NULL) THEN 1" if stage_enabled else "")
    conversion_order=("WHEN c.owner_user_id IN ("+",".join(marker for _ in capacity_owners)+") AND EXISTS(SELECT 1 FROM tasks vt WHERE vt.customer_id=c.id AND vt.status='open' AND vt.task_type='prospect_post_promotion_v3' AND vt.processing_state='v3_procurement_wait') THEN 0" if capacity_owners else "")
    business_gate=("AND NOT EXISTS (SELECT 1 FROM tasks bt WHERE bt.customer_id=c.id AND bt.status='open' AND bt.task_type='prospect_post_promotion_v3' AND bt.processing_state IN ('v3_business_evidence_due','v3_business_evidence_running','v3_business_evidence_review'))" if post_enabled else "")
    if dependency_enabled:
        business_gate+=""" AND (c.excluded=0 OR (
             c.source_primary='Customer Intake' AND c.status='待背调'
             AND c.exclude_reason='新接入客户待核验，禁止自动发信；人工确认准入后方可解除'
             AND EXISTS(SELECT 1 FROM crm_intake_trial_jobs it WHERE it.customer_id=c.id
                 AND it.stage NOT IN ('category_evidence_waiting','domain_research_pending','auto_deferred_no_domain'))
             AND COALESCE(trim(c.country),'')<>'')) """
    prospect_done_due=("OR (r.status='done' AND r.next_due_at<="+marker+" AND c.source_primary='Prospect Discovery' AND EXISTS(SELECT 1 FROM prospect_candidates p WHERE p.crm_customer_id=c.id AND p.id=c.source_ref AND p.discovery_status='promoted_to_crm'))" if stage_enabled else "")
    query=(AUTOMATIC_POSTGRES if repo.index else AUTOMATIC_SQLITE).format(
        business_gate=business_gate,proven_reuse_clause=proven_reuse_clause,
        receipt_distinct=receipt_distinct,
        new_receipt_clause=new_receipt_clause,prospect_done_due=prospect_done_due,
        owner_order=owner_order,conversion_order=conversion_order,prospect_order=prospect_order)
    return conn.execute(query,(due,VERSION,due,due,due,due,
                         *((due,) if stage_enabled else ()),
                         (dt.datetime.strptime(due[:19],"%Y-%m-%d %H:%M:%S")-
                          dt.timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S"),
                         due,due,
                         due,due,due,
                         *eligible,
                         due,due,
                         due,due,due,
                         *capacity_owners)
    ).fetchone()


def _resolve_official_identity(customer, *, fetch_fn=None):
    domain=str(customer.get("domain") or "").lower().removeprefix("www.")
    if not domain or not re.fullmatch(r"[a-z0-9.-]+",domain):
        return {"status":"identity_unresolved","reason":"missing_official_domain"}
    fetcher=fetch_fn or (lambda url: _safe_fetch(url,company_name=""))
    pages=[]
    for suffix in ("/","/about"):
        url="https://"+domain+suffix
        if not _safe_url(url):continue
        try:
            text=fetcher(url)
            if text:pages.append({"url":url,"text":str(text)[:12000]})
        except (ValueError,OSError,httpx.HTTPError,http.client.HTTPException):
            continue
    return RESEARCH_CONTEXT.official_alias(customer,pages)


def _procurement_no_new_call(row):
    return (row["receipt_source"] in NO_NEW_PROVIDER_EXECUTION_SOURCES or
            row["status"] in ("quota_exhausted","quota_paused","deduplicated_no_call","provider_quota_wait"))


def provider_research_usage(conn, day, *, attribute=True,repository=None):
    """Single daily read of audit facts, including historical owner estimates.

    Keep the same outcome normalizer as the live admission guard. Unknown
    executions count; only proven no-call outcomes are excluded. Do not cache.
    """
    import provider_efficiency_guard as EFFICIENCY
    from provider_audit_repository import ProviderAuditRepository
    repo=repository or ProviderAuditRepository(conn)
    owners={}
    if attribute:
        for a in repo.procurement_owner_rows(day):
            try: recorded=(json.loads(a[1] or "{}") or {}).get("procurement_budget_owner")
            except (ValueError,TypeError,AttributeError):recorded=None
            owners[a[0]]=(recorded or a[2],bool(recorded))
    def empty():
        return {"new_or_uncertain_calls":0,"proven_receipt_reuses":0,
                "legacy_current_owner_estimate":0}
    total=empty()
    by_owner={}
    for row in EFFICIENCY.audit_rows(conn,since=day,task_name="discover_procurement_contacts_v1",repository=repo):
        if str(row["started_at"])[:10]!=day:continue
        key="proven_receipt_reuses" if _procurement_no_new_call(row) else "new_or_uncertain_calls"
        total[key]+=1
        attributed,recorded=owners.get(row["id"],(None,False))
        # Only named owners have a personal ledger. Unallocated calls remain
        # in the company count. Older malformed owner metadata must not make
        # the reporting path fail or accidentally allocate a call.
        if isinstance(attributed,str) and attributed:
            bucket=by_owner.setdefault(attributed,empty())
            bucket[key]+=1
            if not recorded:bucket["legacy_current_owner_estimate"]+=1
    return {"company":total,"owners":by_owner}


def _provider_research_budget(conn, current, *, owner_user_id=None, usage_breakdown=False,repository=None):
    """Count new/uncertain model attempts, not proven cached receipt replays.

    This is the CRM-local 12/day guard, unrelated to ChatGPT account UI
    five-hour/weekly usage limits. Never infer remaining platform capacity
    from the CRM database or a user screenshot.
    """
    from provider_audit_repository import ProviderAuditRepository
    repo=repository or ProviderAuditRepository(conn)
    if repo.conn is not conn:raise ValueError("Provider budget repository connection mismatch")
    if repo.index and not getattr(conn,"_is_pg_compat",False):
        from approval_repository import PostgresApprovalRepository
        store=PostgresApprovalRepository(conn)
        with store.snapshot():
            return _provider_research_budget_from_config(conn,current,
                owner_user_id=owner_user_id,usage_breakdown=usage_breakdown,repository=repo,
                configuration=_procurement_budget_config(conn,store=store))
    return _provider_research_budget_from_config(conn,current,
        owner_user_id=owner_user_id,usage_breakdown=usage_breakdown,repository=repo,
        configuration=_procurement_budget_config(conn))


def _procurement_budget_config(conn,*,store=None):
    """Original configuration values from the selected database's store.

    The PG caller must hold the existing approval repository snapshot.
    """
    import account_limit_config as LIMIT
    if store is None:
        configured=LIMIT.enabled(conn)
        per_owner=LIMIT.per_account(conn,"procurement_daily")
        maximum=(LIMIT.limits(conn)["procurement_daily"] if configured
                 else MAX_NEW_PROVIDER_RESEARCH_CALLS_PER_DAY)
    else:
        if store.conn is not conn:raise ValueError("Budget configuration connection mismatch")
        with store.snapshot():
            configured=store.configured()
            config=store.config() if configured else None
            per_owner=bool(configured and config["modes"]["procurement_daily"]=="per_account")
            maximum=config["defaults"]["procurement_daily"] if configured else MAX_NEW_PROVIDER_RESEARCH_CALLS_PER_DAY
    return configured,per_owner,maximum


def _provider_research_budget_from_config(conn,current,*,owner_user_id,usage_breakdown,repository,configuration):
    """Shared original usage calculation; not a reservation or Worker entry."""
    day=str(current or now_str())[:10]
    import provider_efficiency_guard as EFFICIENCY
    import account_limit_config as LIMIT
    repo=repository
    configured,per_owner,maximum=configuration
    owners={}
    historical=0
    if per_owner or usage_breakdown:
        for a in repo.procurement_owner_rows(day):
            try: recorded=(json.loads(a[1] or "{}") or {}).get("procurement_budget_owner")
            except (ValueError,TypeError,AttributeError):recorded=None
            owners[a[0]]=(recorded or a[2],bool(recorded))
    new_or_uncertain=0
    proven_no_call=0
    for row in EFFICIENCY.audit_rows(conn,since=day,task_name="discover_procurement_contacts_v1",repository=repo):
        if str(row["started_at"])[:10]!=day:continue
        if (per_owner or usage_breakdown) and owner_user_id:
            attributed,recorded=owners.get(row["id"],(None,False))
            if attributed!=owner_user_id:continue
            if not recorded:historical+=1
        if _procurement_no_new_call(row):
            proven_no_call+=1
        else:
            new_or_uncertain+=1
    return {
        "day":day,
        "max_new_provider_calls":maximum,
        "new_or_uncertain_calls":new_or_uncertain,
        "proven_receipt_reuses":proven_no_call,
        "owner_user_id":owner_user_id,
        "scope":"owner" if per_owner and owner_user_id else ("company" if configured and not per_owner else "legacy"),
        "legacy_current_owner_estimate":historical,
        "eligible":new_or_uncertain<maximum and (not configured or LIMIT.active_owner(conn,owner_user_id,repository=repo) or (not per_owner and owner_user_id is None)),
    }


def _merge_research_lead_audit(existing_json, latest_coverage, latest_findings):
    """Never overwrite still-unverified named evidence on the next run.

    Reuse the existing procurement-research JSON column; no live schema
    migration. Record all model candidate dispositions, including rejected
    citations, for diagnosis. Only corroborated weak-name hints can enter
    the next AI research context, never the sendable contacts table.
    """
    try:
        old=json.loads(existing_json or "[]")
        if not isinstance(old,list):old=[]
    except (ValueError,TypeError):
        old=[]
    old_ledger=[]
    for step in old:
        if isinstance(step,dict):
            old_ledger.extend(x for x in step.get("candidate_dispositions") or []
                              if isinstance(x,dict))
            # The original production review ledger stored some name-only
            # source hints BEFORE candidate_dispositions was introduced.
            # Preserve those older research results on the very next retry
            # rather than quietly discarding the pre-upgrade cohort.
            for hint in step.get("unopened_research_hints") or []:
                if not isinstance(hint,dict):continue
                name=str(hint.get("name") or "").strip()
                url=str(hint.get("source_url") or "").strip()
                if not name or not _safe_url(url):continue
                if any(str(x.get("name") or "").casefold()==name.casefold()
                       and x.get("source_url")==url
                       for x in step.get("candidate_dispositions") or []
                       if isinstance(x,dict)):
                    continue
                old_ledger.append({
                    "name":name,"reported_role":str(hint.get("reported_role") or "")[:100],
                    "source_url":url,
                    "model_excerpt":str(hint.get(
                        "model_excerpt_for_followup") or "")[:360],
                    "disposition":"research_hint_unverified",
                    "reason":"carried_from_prior_review_ledger",
                    "may_create_outreach":False})
    new_ledger=[
        x for step in latest_coverage if isinstance(step,dict)
        for x in step.get("candidate_dispositions") or []
        if isinstance(x,dict)]
    combined={}
    for entry in old_ledger+new_ledger:
        name=str(entry.get("name") or "").strip()
        url=str(entry.get("source_url") or "").strip()
        if not name and not url:continue
        key=(name.casefold(),url)
        # Preserve most recent disposition and earlier evidence if absent.
        prior=combined.get(key) or {}
        combined[key]={**prior,**entry}
    history=list(combined.values())
    accepted={str(x.get("name") or "").casefold()
              for x in latest_findings if x.get("name") and x.get("fetched")}
    hints=[]
    for item in history:
        name=str(item.get("name") or "").strip()
        if (not name or name.casefold() in accepted
                or item.get("disposition")!="research_hint_unverified"
                or not _safe_url(item.get("source_url") or "")):
            continue
        source_opened=bool(item.get("source_opened"))
        hints.append({
            "name":name,
            "reported_role":str(item.get("reported_role") or "")[:100],
            "source_url":str(item["source_url"])[:550],
            "evidence_grade":("opened_original_unconfirmed" if source_opened else "model_citation_unopened"),
            "source_opened":source_opened,"mailbox_verified":False,
            "may_create_outreach":False,
            "model_excerpt_for_followup":str(item.get("model_excerpt") or "")[:320],
        })
    # The complete candidate disposition ledger is preserved as bounded
    # diagnostic evidence; only a short shortlist is sent to the model.
    # Never slice off critical structured stages (first_party, linkedin, ai_live)
    # when extra search channels are present.
    critical_categories = frozenset({
        "first_party_or_known_sources",
        "linkedin_public_index",
        "ai_live_public_source",
    })
    kept_non_critical = 0
    result = []
    for step in latest_coverage:
        if isinstance(step, dict) and step.get("category") in critical_categories:
            result.append(step)
        elif kept_non_critical < MAX_QUERIES:
            result.append(step)
            kept_non_critical += 1
    result.append({
        "category":"carryforward_ai_lead_audit",
        "status":"research_only_non_sendable",
        "candidate_dispositions":history,
        "unopened_research_hints":hints,
        "candidate_total":len(history),
    })
    return result


def _run_one(conn,*,search_fn=None,fetch_fn=None,provider_fn=None,current=None,diagnostic=None):
    """Research only; never changes existing email, scheduled job or approval."""
    diagnostic=diagnostic if diagnostic is not None else {}
    diagnostic.update(phase="schema_and_selection",customer_id=None)
    ensure_schema(conn)
    conn.commit()
    now=str(current or now_str())
    # Global procurement worker lock protects selection. No reserved SQLite
    # writer while scanning, reading evidence or building model context.
    customer_row=_next_customer(conn,now)
    if not customer_row:
        conn.commit()
        return {"action":"idle","research_only":True,"sent":False}
    customer=dict(customer_row)
    diagnostic.update(phase="admission_and_context",customer_id=customer["id"])
    early,manual,context=_admission_and_context(conn,customer,now)
    conn.commit()
    if early is not None:return early
    original_name=customer["name"]
    # Identity first. Product-grade labels such as 'ao-168' MUST NOT become
    # search terms. Official-domain evidence can furnish a research alias,
    # but never silently renames a production CRM customer.
    return _research_admitted_customer(conn,customer,original_name,context,now,manual,
        search_fn=search_fn,fetch_fn=fetch_fn,provider_fn=provider_fn,diagnostic=diagnostic)


def _admission_and_context(conn,customer,now,*,repository=None,budget_for_owner=None,receipt_root=None,evidence=None):
    """Original pre-research decisions; caller owns transaction and Worker lock."""
    import database_access as DB_ACCESS
    from prospect_promotion_repository import PromotionRepository
    repo=repository or PromotionRepository(conn,dialect=DB_ACCESS.db_dialect(conn))
    if repo.conn is not conn:raise ValueError("Admission repository connection mismatch")
    kw={"repository":repo} if repository is not None else {}
    if repo.index and not getattr(conn,"_is_pg_compat",False):
        from postgres_rehearsal_adapter import require_transaction
        require_transaction(conn)
        if budget_for_owner is None:raise ValueError("Explicit admission budget contract required")
    if evidence is not None:
        from postgres_qev_gate import ProcurementAdmissionEvidence
        if not repo.index or type(evidence) is not ProcurementAdmissionEvidence or evidence.conn is not conn:
            raise PermissionError("Same-transaction procurement admission evidence required")
        evidence._check()
    budget_for_owner=budget_for_owner or (lambda owner:_provider_research_budget(conn,now,owner_user_id=owner))
    import procurement_schedule_policy as SCHED
    manual=customer["id"] in SCHED.manual_requests(conn,now,**kw)
    import prospect_procurement_first_v3 as STAGE
    if STAGE.enabled() and not manual and STAGE.linked(conn,customer["id"],**kw):
        stage=STAGE.assessment(conn,customer["id"],**kw,**({"evidence":evidence} if evidence is not None else {}))
        recovery=repo._lookup("research_recovery_active",*(customer["id"],)).fetchone() if STAGE.table(conn,"crm_contact_recovery_jobs",**kw) else None
        if stage["state"]=="buyer_route_ready" and not recovery:
            next_due=(dt.datetime.fromisoformat(now)+dt.timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
            repo._lookup("research_reuse_buyer",*(customer["id"],VERSION,next_due,now,now))
            return {"action":"reused_verified_buyer_route","customer_id":customer["id"],"research_only":True,"provider_called":False,"sent":False},manual,None
    import lanjing_intake_dependency_recovery as DEP
    if DEP.enabled() and not manual and customer.get("excluded") and customer.get("source_primary")=="Customer Intake":
        e=DEP.business_evidence(conn,customer["id"],**kw,**({"receipt_root":receipt_root} if (repo.index and not getattr(conn,"_is_pg_compat",False)) else {}))
        # If the generic-mailbox prewrite gate is actively holding a generic
        # first-touch waiting for procurement research, do NOT deadlock it on
        # a missing industry label when the trial lane already accepted the
        # company (e.g. via exhibition card business notes).
        generic_waiting=False
        if not e["ready"] and not (repo.index and not getattr(conn,"_is_pg_compat",False)):
            import database_access as _DBA
            if _DBA.table_exists(conn,"lanjing_generic_prewrite_reviews"):
                generic_waiting=bool(conn.execute(
                    "SELECT 1 FROM lanjing_generic_prewrite_reviews WHERE customer_id=? AND state='research' LIMIT 1",
                    (customer["id"],)).fetchone())
        if not e["ready"] and not generic_waiting:
            # Existing independently approved card route remains a draft-only
            # exception, not a grant to spend procurement AI without evidence.
            SCHED.defer(conn,customer["id"],now,e["reason"],SCHED.next_day(now),**kw)
            repo._lookup("research_intake_wait",*(now,customer["id"]))
            return {"action":"business_evidence_wait","customer_id":customer["id"],"reason":e["reason"],"provider_called":False,"sent":False},manual,None
    admission=SCHED.reserve_budget(budget_for_owner(customer.get("owner_user_id")),manual)
    if not admission["eligible"]:
        due=SCHED.next_day(now)
        SCHED.defer(conn,customer["id"],now,admission["reason"],due,**kw)
        return {"action":"deferred","customer_id":customer["id"],"provider_budget":admission,
                "next_due_at":due,"research_only":True,"sent":False,"provider_called":False},manual,None
    return None,manual,RESEARCH_CONTEXT.compact_context(conn,customer,**kw)


def _research_admitted_customer(conn,customer,original_name,context,now,manual,*,search_fn,fetch_fn,provider_fn,diagnostic):
    import database_access as DB_ACCESS
    import dispatch_dependency_state as DS
    import procurement_schedule_policy as SCHED
    from prospect_promotion_repository import PromotionRepository
    repo=PromotionRepository(conn,dialect=DB_ACCESS.db_dialect(conn))
    if RESEARCH_CONTEXT.suspicious_name(original_name):
        if getattr(conn,"in_transaction",False):
            conn.commit()
        identity=_resolve_official_identity(customer,fetch_fn=fetch_fn)
        if identity.get("status")!="official_alias_for_research":
            current_row=repo._lookup("research_attempt_count",*(customer["id"],)).fetchone()
            attempt_count=int(current_row["attempt_count"]) if current_row else 0
            # Exponential back-off for repeated unresolved identity (F11):
            # 1,2,4,8,16,30 days instead of re-fetching the same pages daily.
            prev=conn.execute("SELECT last_error FROM crm_procurement_research WHERE customer_id=?",
                              (customer["id"],)).fetchone()
            prev_err=str((prev["last_error"] if prev else "") or "")
            streak=1
            hold_match=re.match(r"identity_presearch:[^#]*#(\d+)$",prev_err)
            if hold_match:
                streak=min(int(hold_match.group(1))+1,99)
            elif prev_err.startswith("identity_presearch:"):
                streak=2
            hold_days=min(30,2**(streak-1))
            next_due=(dt.datetime.strptime(now[:19],"%Y-%m-%d %H:%M:%S")+
                      dt.timedelta(days=hold_days)).strftime("%Y-%m-%d %H:%M:%S")
            repo._lookup("research_identity_hold",*(customer["id"],VERSION,attempt_count,next_due,
                 "identity_presearch:"+str(identity.get("reason") or "unresolved")+"#"+str(streak),
                 now,now_str()))
            conn.commit()
            return {"action":"identity_hold","customer_id":customer["id"],
                    "reason":identity.get("reason"),"hold_streak":streak,
                    "next_due_at":next_due,
                    "provider_called":False,"search_credits_used":0,
                    "sent":False,"research_only":True}
        customer["research_aliases"]=[identity["name"]]
        customer["name"]=identity["name"]
        context["official_identity"]=identity
        context["public_company"]["name"]=identity["name"]
        context["public_company"]["stored_name"]=original_name
        context["existing_source_urls"]=[identity["url"]]+[
            u for u in context["existing_source_urls"] if u!=identity["url"]]
    diagnostic["phase"]="claim_before_external_research"
    from functools import partial
    write_transaction=partial(DS.worker_write_transaction,conn)
    attempts=_claim_research_transaction(write_transaction,customer,original_name,now)
    if attempts is None:
        return {"action":"superseded","customer_id":customer["id"],"research_only":True,"provider_called":False,"sent":False}
    # Max 12 *new* public-source AI research invocations per local day,
    # plus independently enforced Provider circuit/usage limits.
    import account_limit_config as LIMIT
    owner=customer.get("owner_user_id")
    diagnostic["phase"]="external_research"
    with LIMIT.procurement_lock(conn,owner) as acquired:
        budget=SCHED.reserve_budget(_provider_research_budget(conn,now,owner_user_id=owner),manual)
        if getattr(conn,"in_transaction",False):
            # Release any implicit PG read transaction before long network/AI I/O
            # so PostgreSQL idle_in_transaction_session_timeout cannot kill conn.
            conn.commit()
        if not acquired:
            budget["eligible"]=False
            budget["reason"]="account_research_in_flight"
        token=LIMIT.PROCUREMENT_OWNER.set(owner)
        try:
            result=investigate(customer,search_fn=search_fn,fetch_fn=fetch_fn,
                               provider_fn=provider_fn,ai_allowed=budget["eligible"],
                               research_context=context)
        except Exception as exc:
            # Unexpected infrastructure failure is not a no-buyer finding.
            diagnostic["external_error"]=DS.error_detail(exc,"external_research",customer["id"])
            raise
        finally:LIMIT.PROCUREMENT_OWNER.reset(token)
    diagnostic["phase"]="persist_research_result"
    return _save_research_transaction(write_transaction,customer,original_name,result,attempts,now,manual,budget,context)


class _ResearchSuperseded(Exception):
    """Roll back the claim transaction without changing its original result."""


def _claim_research_transaction(transaction,customer,original_name,now,*,dialect=None):
    """Shared original claim boundary; transaction factory owns commit/rollback."""
    from prospect_promotion_repository import PromotionRepository
    import database_access as DB_ACCESS
    try:
        with transaction() as conn:
            effective_dialect=dialect or DB_ACCESS.db_dialect(conn)
            repo=PromotionRepository(conn,dialect=effective_dialect)
            attempts=_start_research_record(conn,customer,original_name,now,repository=repo)
            if attempts is None:raise _ResearchSuperseded()
    except _ResearchSuperseded:
        return None
    return attempts


def _save_research_transaction(transaction,customer,original_name,result,attempts,now,manual,budget,context,*,dialect=None,repository_factory=None):
    """Shared original persistence boundary, after external research."""
    from prospect_promotion_repository import PromotionRepository
    import database_access as DB_ACCESS
    with transaction() as conn:
        effective_dialect=dialect or DB_ACCESS.db_dialect(conn)
        repo=repository_factory(conn) if repository_factory else PromotionRepository(conn,dialect=effective_dialect)
        if repo.conn is not conn or repo.index!=int(effective_dialect=="postgresql"):
            raise ValueError("Research repository transaction mismatch")
        saved=_persist_research_result(conn,customer,original_name,result,attempts,now,manual,budget,context,repository=repo)
    return saved


def _start_research_record(conn,customer,original_name,now,*,repository=None):
    """Original start bookkeeping, not a worker claim or budget admission.

    Caller retains the original scheduler lock and transaction boundary.
    """
    import database_access as DB_ACCESS
    from prospect_promotion_repository import PromotionRepository
    repo=repository or PromotionRepository(conn,dialect=DB_ACCESS.db_dialect(conn))
    if repo.conn is not conn:raise ValueError("Research repository connection mismatch")
    if repo.index:
        from postgres_rehearsal_adapter import require_transaction
        require_transaction(conn)
        conn.execute("SELECT pg_advisory_xact_lock(76431004)")
    live=repo.row("research_result_identity",customer["id"])
    if (not live or live["merged_into"] or live["name"]!=original_name or live["domain"]!=customer["domain"]
        or live["owner_user_id"]!=customer.get("owner_user_id") or live["excluded"]!=customer.get("excluded")):
        return None
    old=repo.row("research_attempt_count",customer["id"])
    attempts=int(old["attempt_count"]) if old else 0
    if old:
        repo._lookup("research_start_existing",VERSION,attempts+1,now,customer["id"])
    else:
        repo._lookup("research_start_new",customer["id"],VERSION,now,now)
    return attempts


def _persist_research_result(conn,customer,original_name,result,attempts,now,manual,budget,context,*,repository=None):
    """Original result persistence; caller owns the research write transaction."""
    import procurement_schedule_policy as SCHED
    import prospect_procurement_first_v3 as STAGE
    import database_access as DB_ACCESS
    from prospect_promotion_repository import PromotionRepository
    repo=repository or PromotionRepository(conn,dialect=DB_ACCESS.db_dialect(conn))
    if repo.conn is not conn:raise ValueError("Research repository connection mismatch")
    if repo.index:
        from postgres_rehearsal_adapter import require_transaction
        require_transaction(conn)
        conn.execute("SELECT pg_advisory_xact_lock(76431004)")
    fresh=repo.row("research_result_identity",customer["id"])
    if not fresh or fresh["merged_into"] or (
            fresh["name"]!=original_name or fresh["domain"]!=customer["domain"]
            or fresh["owner_user_id"]!=customer.get("owner_user_id") or fresh["excluded"]!=customer.get("excluded")):
        repo._lookup("research_superseded",now_str(),customer["id"])
        return {"action":"superseded","customer_id":customer["id"],
                "research_only":True,"sent":False}
    saved=persist(conn,customer,result,repository=repo)
    unavailable=sum(x.get("status")=="unavailable"
                    for x in result.get("coverage") or [])
    ai_status=str(result.get("ai_fallback_status") or "")
    ai_completed=(ai_status=="completed")
    no_matching_search_evidence=not ai_completed and not any(
        x.get("source_urls") or x.get("matching_sources")
        for x in result.get("coverage") or []
        if x.get("category")!="ai_live_public_source")
    buyer=any(_sourced_buyer_route(x) for x in result.get("findings") or [])
    unreliable=(not ai_completed) and (unavailable>=MAX_QUERIES or no_matching_search_evidence)
    quota_wait=not buyer and ai_status=="provider_quota_wait"
    status=("result_review" if ai_status=="result_uncertain"
            else "done" if buyer
            else "deferred" if ai_status in ("daily_budget_deferred","provider_quota_wait")
            else "retry" if unreliable and attempts<2
            else "done_no_buyer")
    # Tiered cooldown: true no-buyer after full AI + public check recurs monthly (30d);
    # incomplete/degraded done_no_buyer retries sooner (3d) instead of idling a month.
    cooldown_days=(1 if status in ("retry","deferred")
                   else 3 if (status=="done_no_buyer" and (unreliable or not ai_completed))
                   else 30)
    next_due=(dt.datetime.strptime(now[:19],"%Y-%m-%d %H:%M:%S")+
              dt.timedelta(days=cooldown_days)
              ).strftime("%Y-%m-%d %H:%M:%S")
    if manual and status in ("done","done_no_buyer","retry") and SCHED.table(conn,"lanjing_manual_info_followup_requests",repository=repo):
        active_parallel=repo.row("research_parallel_active",customer["id"],SCHED.next_day(now))
        if active_parallel and customer["id"] in SCHED.manual_requests(conn,now,repository=repo):
            next_due=SCHED.next_day(now)
    if ai_status=="daily_budget_deferred":
        next_due=SCHED.next_day(now)
    if status=="result_review":
        next_due=None
    if quota_wait:
        import email_ai_provider as AIP
        state=AIP.quota_wait_state("discover_procurement_contacts_v1") or {}
        reset=state.get("probe_after")
        if reset:
            next_due=dt.datetime.fromisoformat(reset).astimezone(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
    previous=repo.row("research_audit",customer["id"])
    combined_coverage=_merge_research_lead_audit(
        previous["queries_json"] if previous else None,
        result.get("coverage") or [],result.get("findings") or [])
    repo._lookup("research_finish",status,next_due,
         json.dumps(combined_coverage,ensure_ascii=False),
         json.dumps((result.get("findings") or [])[:16],ensure_ascii=False),
         json.dumps(result.get("sources_checked") or [],ensure_ascii=False),
         "provider_result_uncertain" if status=="result_review" else "provider_quota_wait" if quota_wait else budget.get("reason","daily_budget_exhausted") if ai_status=="daily_budget_deferred" else "public_sources_off_topic_or_unavailable" if status=="retry" else
         "research_coverage_incomplete_low_frequency" if STAGE.enabled() and STAGE.linked(conn,customer["id"],repository=repo) and status=="done_no_buyer" and (unreliable or ai_status!="completed") else None,
         now_str(),int(quota_wait),customer["id"],VERSION)
    return {"action":status,"customer_id":customer["id"],"sources_checked":
            result.get("sources_checked") or [],"new_contact_candidates":len(saved["created"]),
            "linkedin_contacts_created":len(saved.get("linkedin_contacts_created") or []),
            "linkedin_contacts_enriched":len(saved.get("linkedin_contacts_enriched") or []),
            "linkedin_company_saved":bool(saved.get("linkedin_company_saved")),
            "provider_budget":budget,
            "named_candidates":sum(bool(x["name"]) for x in saved["created"]),
            "existing_contacts_enriched":len(saved.get("enriched") or []),
            "research_metrics":result.get("research_metrics") or {},
            "identity_source":context.get("official_identity"),
            "cross_domain_requires_review":sum(
                x.get("company_association")=="cross_domain_requires_verification"
                for x in result.get("findings") or []),
            "research_only":True,"sent":False,"email_mutations":0}


def _recover_worker_startup(conn,current=None,*,repository=None,budget_for_owner=None):
    """Original startup recovery; caller owns Worker lock and transaction.

    A PG caller must supply its same-transaction budget contract. This
    helper neither acquires a Worker identity nor authorizes execution.
    """
    import procurement_schedule_policy as SCHED
    import lanjing_intake_dependency_recovery as DEP
    if repository is None:
        recovered=SCHED.recover_interrupted(conn,current)
        released=DEP.release_old_reservations(conn,current)
    else:
        if repository.conn is not conn:raise ValueError("Startup repository connection mismatch")
        if budget_for_owner is None:raise ValueError("Explicit startup budget contract required")
        stamp=current or now_str()
        recovered=SCHED.recover_interrupted(conn,stamp,repository=repository,budget_for_owner=budget_for_owner)
        released=DEP._release_old_reservations(conn,stamp,repository=repository,budget_for_owner=budget_for_owner)
    return recovered,released


def run_batch(*,limit=1,search_fn=None,fetch_fn=None,
              provider_fn=None,current=None):
    from db import get_conn
    import company_runtime_scope as SCOPE
    import email_ai_provider as AIP
    if SCOPE.active_company()!="LANJING":
        return {"action":"wrong_company","researched":0,"sent":False}
    if provider_fn is None and search_fn is None and AIP.quota_wait_state("discover_procurement_contacts_v1"):
        return {"ok":True,"action":"provider_quota_wait","researched":0,"results":[],"sent":False,"outbound_created":False}
    # Never touch live public search when a full orchestrator regression uses
    # an isolated synthetic database but did not inject a fake searcher.
    from db import _running_test_process
    if _running_test_process() and search_fn is None:
        return {"ok":True,"action":"mock_search_required_in_tests",
                "researched":0,"sent":False}
    import dispatch_dependency_state as DS
    diagnostic={"phase":"connection","customer_id":None}
    conn=None
    try:
        conn=get_conn()
        diagnostic["phase"]="worker_lock_and_recovery"
        import procurement_schedule_policy as SCHED
        with SCHED.worker_lock(conn) as acquired:
            if not acquired:return {"ok":True,"action":"worker_busy","researched":0,"sent":False}
            ensure_schema(conn)
            _recover_worker_startup(conn,current)
            conn.commit()
            items=[]
            target = max(1, min(int(limit), 4))
            max_attempts = max(target * 4, 8)
            real_executed = 0
            for _ in range(max_attempts):
                if real_executed >= target:
                    break
                item=_run_one(conn,search_fn=search_fn,fetch_fn=fetch_fn,
                              provider_fn=provider_fn,current=current,diagnostic=diagnostic)
                items.append(item)
                act = str(item.get("action") or "")
                if act == "idle":
                    break
                # Fast local pre-gate outcomes (deferrals, missing business
                # evidence, reused verified route, superseded) do no AI work
                # and must not starve real procurement research slots (F11).
                # identity_hold does at most two page fetches and is now
                # backed off exponentially, so it does not consume a slot.
                if act not in FREE_PREGATE_ACTIONS:
                    real_executed += 1
            return {"ok":True,"version":VERSION,"researched":sum(
                x["action"] not in ("idle","wrong_company","deferred") for x in items),
                "deferred":sum(x["action"]=="deferred" for x in items),
                "results":items,"sent":False,"outbound_created":False}
    except Exception as exc:
        if conn is not None:conn.rollback()
        detail=DS.error_detail(exc,diagnostic["phase"],diagnostic["customer_id"])
        import logging
        logging.getLogger(__name__).error("Procurement research failed: %s",json.dumps(detail,ensure_ascii=False))
        return {"ok":False,**detail,"research_only":True,"sent":False,"outbound_created":False}
    finally:
        if conn is not None:conn.close()



def _first_party_published_related_domain(conn,customer_id,company_domain,mail_host,*,repository=None):
    """Cross-domain procurement alias is usable only with two independent ties.

    (1) Original association/exhibitor source explicitly lists the buying
    company's procurement address (checked by _extract+persist).
    (2) The customer's OWN official website publicly lists at least one
    company contact on that same email domain, independently captured by
    the first-party CRM crawler. This is company-domain association, NOT
    proof of employment/mailbox owner.
    """
    expected=str(company_domain or "").lower().removeprefix("www.")
    host=str(mail_host or "").lower().strip()
    if not expected or not host:return False
    if repository is not None and repository.conn is not conn:raise ValueError("Related domain connection mismatch")
    for row in (repository.related_domains(customer_id) if repository else conn.execute(
        """SELECT source,email FROM contacts
           WHERE customer_id=? AND source LIKE 'Agent官网研究:%'
             AND email IS NOT NULL AND verify_result NOT IN
                  ('退信','无MX','语法非法','封禁')""",(customer_id,)).fetchall()):
        source=str(row["source"] or "")
        origin=source.split("Agent官网研究:",1)[-1]
        origin_host=str(urlparse(origin).hostname or "").lower().removeprefix("www.")
        email_host=str(row["email"] or "").lower().rpartition("@")[2]
        if ((origin_host==expected or origin_host.endswith("."+expected))
                and email_host==host):
            return True
    return False


def verify_pending_departments(conn, *, check_fn=None, limit=2):
    """MX-only check for sourced purchase-department aliases.

    Same-domain mailboxes or separately corroborated cross-domain corporate
    aliases can be MX-checked; unresolved cross-domain, search-index-only
    leads and explicit DNC/bounces remain held. MX never proves mailbox owner.
    """
    import emailcheck as EC
    from db import _running_test_process
    if _running_test_process() and check_fn is None:
        return {"checked":0,"verified":0,"reason":"no_real_mx_in_tests"}
    check=check_fn or EC.check
    rows=conn.execute(
        """SELECT ct.*, c.domain AS company_domain
           FROM contacts ct JOIN customers c ON c.id=ct.customer_id
           WHERE ct.source LIKE ?
             AND ct.verify_result='待核验'
             AND ct.email IS NOT NULL
             AND ct.is_do_not_send=0
             AND ct.verify_note IN ('external_agent_unverified_needs_research', 'public_cross_domain_or_identity_unverified_needs_research')
             AND COALESCE(c.merged_into,'')=''
           ORDER BY ct.id LIMIT 30""",(SOURCE_PREFIX+"%",)).fetchall()
    checked=0;verified=0
    for raw in rows:
        if checked>=max(1,min(limit,4)):break
        row=dict(raw);email=str(row["email"]).strip().lower()
        if not PURPOSE.cold_referral_eligible(row):continue
        if "企业主体待核（官网未独立确认）" in str(row.get("notes") or ""):continue
        local,_,host=email.partition("@")
        domain=str(row["company_domain"] or "").lower().removeprefix("www.")
        supported_domain=bool(host==domain or host.endswith("."+domain))
        first_party_link=(
            _first_party_published_related_domain(
                conn,row["customer_id"],domain,host)
            if not supported_domain else False)
        if (not DEPT.match(local) or not domain
            or not (supported_domain or first_party_link)
            or "证据等级：已读取源页面" not in str(row.get("notes") or "")):
            continue
        # Never retry a known bounced address via the department lane.
        if conn.execute(
            "SELECT 1 FROM events WHERE lower(trim(COALESCE(bounce_addr,'')))=? "
            "LIMIT 1",(email,)).fetchone():continue
        checked+=1
        try:
            result=check(email,check_mx=True)
            if str(result.get("result") or "")!="通过" or (
                    str(result.get("mx_status") or "")!="ok"):
                continue
            changed=conn.execute(
                """UPDATE contacts SET email_mx=1,verify_result='通过',
                   verified_at=?,verify_note=?
                   WHERE id=? AND verify_result='待核验' AND is_do_not_send=0""",
                (now_str(),
                 ("公开名录采购部门邮箱MX技术通过"
                  + ("；官网关联域名得到额外佐证" if first_party_link else "")
                  + "；不证明具体邮箱收件人、当前职务或购买意向"),
                 row["id"])).rowcount
            if changed:verified+=1
        except Exception:
            continue
    return {"checked":checked,"verified":verified,
            "sent":False,"outbound_created":False}


GENERIC_NAMED_VERIFY_NOTE = "current_first_party_named_role_and_mx_verified"


def verify_pending_named_for_generic_review(conn, *, fetch_fn=None,
                                            check_fn=None, limit=2):
    """Verify sourced named buyers for the finite 2026-11-23 review cohort.

    Re-fetch a live FIRST-PARTY company page containing the actual company,
    person's full name, purchase role and literal email. Then separately
    verify MX. An indexed snippet/PDF, AI citation or MX alone is insufficient.
    Does not approve, send, or create any email.
    """
    from db import _running_test_process
    if _running_test_process() and (fetch_fn is None or check_fn is None):
        return {"checked":0,"verified":0,"reason":"mock_required_in_tests"}
    import emailcheck as EC
    from database_access import table_exists
    fetch=fetch_fn or _safe_fetch
    check=check_fn or EC.check
    manual_exists=table_exists(conn,"lanjing_manual_info_followup_requests")
    manual_clause=(
        """ OR EXISTS(
            SELECT 1 FROM lanjing_manual_info_followup_requests mr
            WHERE mr.customer_id=ct.customer_id
              AND mr.state IN ('research','verifying','ready',
                               'generation_retry','drafted_partial'))"""
        if manual_exists else "")
    import prospect_procurement_first_v3 as STAGE
    prospect_clause=(" OR (c.source_primary='Prospect Discovery' AND EXISTS(SELECT 1 FROM prospect_candidates p WHERE p.crm_customer_id=c.id AND p.id=c.source_ref AND p.discovery_status='promoted_to_crm'))" if STAGE.enabled() else "")
    rows=conn.execute(
        """SELECT ct.*,c.name company_name,c.domain company_domain
           FROM contacts ct JOIN customers c ON c.id=ct.customer_id
           WHERE ct.source LIKE ? AND ct.verify_result='待核验'
             AND ct.name IS NOT NULL AND ct.email IS NOT NULL
             AND ct.role IS NOT NULL AND ct.is_do_not_send=0
             AND COALESCE(c.merged_into,'')='' AND c.excluded=0
            ORDER BY ct.id LIMIT 200""",(SOURCE_PREFIX+"%",)).fetchall()
    checked=0;verified=0;skipped_same_day=0;recheck_deferred=0
    day=now_str()[:10]
    for raw in rows:
        if checked>=max(1,min(int(limit),5)):break
        contact=dict(raw)
        if not PURPOSE.cold_referral_eligible(contact):continue
        if str(contact.get("verify_note") or "").startswith(
                "named_source_recheck_deferred:"+day+":"):
            skipped_same_day+=1
            continue
        email=str(contact.get("email") or "").strip().lower()
        domain=str(contact.get("company_domain") or "").lower().removeprefix("www.")
        host=email.rpartition("@")[2]
        url=str(contact.get("source") or "")[len(SOURCE_PREFIX):]
        source_host=str(urlparse(url).hostname or "").lower().removeprefix("www.")
        if (not domain or not host or not (host==domain or host.endswith("."+domain))
                or not _safe_url(url)
                or "证据等级：已读取源页面" not in str(contact.get("notes") or "")
                or str(contact.get("role_class") or "") not in (
                    "采购","技术研发","生产","管理层","商务")):
            continue
        if conn.execute(
                """SELECT 1 FROM events WHERE
                   lower(trim(COALESCE(bounce_addr,'')))=? LIMIT 1""",
                (email,)).fetchone():
            continue
        checked+=1
        verified_now=False
        failure_reason="source_name_role_email_not_together"
        try:
            same_domain_source=bool(source_host and (source_host==domain or source_host.endswith("."+domain)))
            if same_domain_source and not urlparse(url).path.lower().endswith(".pdf"):
                body=fetch(url,contact["company_name"])
                supported=_independently_supported_ai_person(
                    body,{"name":contact["company_name"],"domain":domain,
                          "research_domain_unconfirmed":"企业主体待核（官网未独立确认）" in str(contact.get("notes") or "")},
                    url,{"name":contact["name"],"email":email,
                         "job_title":contact["role"]})
                if not supported or supported.get("email")!=email:
                    continue
            else:
                # Third-party roster / PDF sources cannot be re-fetched as
                # first-party pages. They are accepted only when the excerpt
                # stored at research time (already-read source) literally
                # contains BOTH the exact email and the person's name; MX
                # alone never verifies a named contact.
                notes_text=str(contact.get("notes") or "")
                name_tokens=[t for t in re.findall(r"[^\W\d_]{2,}",str(contact.get("name") or ""))]
                if (email not in notes_text.lower() or not name_tokens
                        or not all(t.lower() in notes_text.lower() for t in name_tokens)):
                    failure_reason="non_first_party_source_without_stored_literal_excerpt"
                    continue
            mx=check(email,check_mx=True)
            if (mx.get("result")!="通过" or mx.get("mx_status")!="ok"):
                failure_reason="mail_domain_mx_not_passed"
                continue
            changed=conn.execute(
                """UPDATE contacts SET verify_result='通过',email_mx=1,
                   verified_at=?,verify_note=?
                   WHERE id=? AND verify_result='待核验'
                     AND is_do_not_send=0 AND email=?""",
                (now_str(),GENERIC_NAMED_VERIFY_NOTE,contact["id"],email)).rowcount
            if changed:
                verified+=1
                verified_now=True
        except Exception as exc:
            failure_reason="original_fetch_or_mx_error_"+type(exc).__name__
        finally:
            if not verified_now:
                # Failed original-page verification must NEVER be promoted.
                # Record the precise failure and avoid repeatedly consuming
                # the 3-minute orchestrator lane with the same two people.
                conn.execute(
                    """UPDATE contacts SET verify_note=?
                       WHERE id=? AND verify_result='待核验'
                         AND is_do_not_send=0""",
                    ("named_source_recheck_deferred:"+day+":"+
                     failure_reason,contact["id"]))
                recheck_deferred+=1
    return {"checked":checked,"verified":verified,
            "recheck_deferred":recheck_deferred,
            "skipped_same_day":skipped_same_day,
            "sent":False,"outbound_created":False}
