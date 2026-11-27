"""Evidence-bound recipient identity; never authorizes contact or delivery."""
from __future__ import annotations
import re
import lanjing_contact_priority as P

ROLE_LABELS = {
    "assistenza tecnica":"Technical Assistance",
    "assistenza vendite italia":"Italy Sales Assistance",
    "assistenza logistica e vendite":"Logistics and Sales Assistance",
    "assistenza vendite":"Sales Assistance",
    "amministrazione":"Administration",
    "procurement":"Procurement", "purchasing":"Purchasing",
    "technical assistance":"Technical Assistance",
    "technical support":"Technical Support",
    "sales/logistics":"Sales / Logistics",
    "customs/logistics":"Customs / Logistics", "sales":"Sales",
}
ROLE_RE = re.compile(r"(?<![\w/])("+"|".join(re.escape(x) for x in sorted(ROLE_LABELS,key=len,reverse=True))+r")\s*[:–-]?\s*$",re.I)

def person_name(value):
    name=" ".join(str(value or "").split())
    if not name or len(name)>100 or re.search(r"[@\d<>/]|\b(?:team|department|desk|inquiries|enquiries|market|emails|contact|office|company|general|sales|procurement|purchasing|support|com)\b",name,re.I):
        return None
    if not all(re.fullmatch(r"[^\W\d_]+(?:[.'’\-][^\W\d_]+)*\.?",w,re.UNICODE) for w in name.split()):
        return None
    return name

def mailbox_kind(email,name=None):
    local=str(email or "").strip().lower().partition("@")[0]
    if not email:return "unknown"
    if local in P.GENERIC_INFO:return "general"
    if P.is_shared_mailbox(email) or re.fullmatch(r"(?:hr|legal|privacy|admin|service|support|accounts|finance|logistics|recruitment|careers|billing|orders|researchdevelopment|researchanddevelopment|research[._-]development)(?:[._-].*)?",local):
        return "department"
    if person_name(name):return "named"
    return "unknown"

def literal_identity(email,excerpt):
    """Use literal printed names only; email tokens are anchors, not names.
    Accept exact two-token adjacent matches, or an explicitly labelled name
    with matching initial/surname and only phone/fax fields before the email.
    Conflicting matches are left for review.
    """
    if mailbox_kind(email)!="unknown":return {}
    text=" ".join(str(excerpt or "").split())
    local=str(email).partition("@")[0]
    tokens=re.split(r"[._-]",local)
    if len(tokens)!=2 or not all(t.isalpha() for t in tokens):return {}
    a,b=tokens
    if len(b)<2:return {}
    if len(a)>=2:
        names=r"(?:"+re.escape(a)+r"\s+"+re.escape(b)+r"|"+re.escape(b)+r"\s+"+re.escape(a)+r")"
        roles=r"(?:"+ "|".join(re.escape(x) for x in sorted(ROLE_LABELS,key=len,reverse=True))+r")"
        pat=(r"(?<![\w@.])(?P<name>"+names+r")\s*[:;,–-]?\s*"
             r"(?:(?P<title>"+roles+r")\s*[:;,–-]?\s*)?"
             +re.escape(email)+r"(?![\w.@-])")
    else:
        pat=r"\b(?:Contact(?: person)?|Name)\s*[:–-]?\s*(?P<name>"+re.escape(a)+r"[^\W\d_]+\s+"+re.escape(b)+r")\s*(?:(?:Phone|Tel|Fax|Mobile)\s*[:.]?\s*[+\d(). /-]+\s*)*"+re.escape(email)+r"(?![\w.@-])"
    found=[]
    for m in re.finditer(pat,text,re.I):
        name=person_name(m.group("name"))
        if not name:continue
        label=ROLE_RE.search(text[max(0,m.start()-90):m.start()])
        prior=ROLE_LABELS[label.group(1).lower()] if label else None
        title=m.groupdict().get("title")
        direct=ROLE_LABELS[title.lower()] if title else None
        role=direct if direct and (not prior or prior==direct) else prior if not direct else None
        found.append((name,role))
    if len({n.casefold() for n,r in found})!=1:return {}
    roles={r for n,r in found if r}
    return {"name":found[0][0],"job_title":next(iter(roles)) if len(roles)==1 else None}

def candidate_identity(candidate):
    email=candidate.get("email")
    excerpt=" ".join(str(candidate.get("source_text") or "").split())
    found=literal_identity(email,excerpt)
    if found:return found
    # The official HTML team-card parser emits exactly one name, one title
    # and one address from the same DOM card, joined by this delimiter.
    name=person_name(candidate.get("name"))
    role=str(candidate.get("job_title") or "").strip()
    if (candidate.get("source_type")=="company_team_page" and name and role
            and mailbox_kind(email,name)=="named"
            and excerpt.casefold()==f"{name} · {role} · {email}".casefold()):
        return {"name":name,"job_title":role}
    return {}

def enrich_candidate(candidate):
    c=dict(candidate)
    evidence=candidate_identity(c)
    existing=person_name(c.get("name"))
    if evidence and (not existing or existing.casefold()==evidence["name"].casefold()):
        c["name"]=evidence["name"]
        if evidence.get("job_title"):
            c["job_title"]=evidence["job_title"]
    return c

def recipient_context(contact):
    c=dict(contact or {})
    name=person_name(c.get("name"))
    kind=mailbox_kind(c.get("email"),name)
    if kind=="named":
        # The name is recorded, not independently certified by this helper.
        hint=("Prefer a natural personal greeting when the recorded name is reliably tied "
              "to this recipient; use a given name only when clear. If the name is uncertain "
              "but the mailbox appears personal, Hello or Hi is fine; never force Team. "
              "Never infer a name from the email.")
    elif kind=="department":
        hint=("Prefer a suitable known department greeting. Adapt naturally to established "
              "correspondence; do not invent an individual.")
    elif kind=="general":
        hint=("Prefer a company-team greeting using the actual customer name for cold outreach. "
              "Adapt naturally to established correspondence; do not invent an individual.")
    else:
        hint=("Identity and mailbox type are unresolved. If context suggests a likely personal "
              "mailbox, Hello or Hi is natural and acceptable; never force Team. If mailbox "
              "type is unclear, prefer a company-team greeting on cold first touch when natural. "
              "Adapt to follow-up or reply context. Do not infer a personal name from the email "
              "prefix or treat mailbox appearance as identity evidence.")
    return {"mailbox_kind":kind,"recorded_person_name":name if kind=="named" else None,
            "greeting_advice":hint,"quality_only":True}

def review_greeting(contact,body,*,stage=None):
    first=next((line.strip() for line in str(body or "").splitlines() if line.strip()),"")
    kind=recipient_context(contact)["mailbox_kind"]
    if kind=="named" and re.match(r"^(?:dear|hello|hi)\b[^\n,]*\bteam\b",first,re.I):
        return "named_recipient_team_greeting"
    # Only advise on clearly identified cold-outreach routes. Unknown may
    # mean a personal mailbox; never penalize Hello there or in established
    # exchanges. No classification or guessed name from an email prefix.
    if stage=="first_touch" and kind in {"named","general","department"} and re.fullmatch(r"(?:hello|hi)[,!.]?",first,re.I):
        return "bare_greeting_prefer_person_or_company_team"
    return None
