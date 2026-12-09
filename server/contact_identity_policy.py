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

_NON_PERSON_RE = re.compile(
    r"\b(?:team|department|desk|inquiries|enquiries|market|emails|contact|"
    r"office|company|general|sales|procurement|purchasing|support|com|"
    r"logistics|customs|info|admin|administration|service|services|finance|"
    r"accounts|accounting|billing|orders|hr|legal|privacy|marketing|"
    r"recruitment|careers|reception|switchboard|helpdesk|noreply|postmaster|"
    r"webmaster|export|import|ceo|cfo|coo|cto|director|manager|president|"
    r"owner|founder|vp|head|"
    r"industries|leadership|serve|awards|exhibitions|infrastructure|"
    r"directions|waze|masterbatch|masterbatches|strengthens|trends|overview|"
    r"solutions|products|manufacturing|technology|materials|chemicals|"
    r"polymers|plastics|additives)\b",
    re.I,
)
_TOKEN_RE = re.compile(r"[^\W\d_]+(?:[.'’\-][^\W\d_]+)*\.?", re.UNICODE)
_FREE_WEBMAIL_DOMAINS = frozenset({
    "gmail.com", "googlemail.com", "yahoo.com", "hotmail.com", "outlook.com",
    "live.com", "msn.com", "icloud.com", "me.com", "aol.com", "proton.me",
    "protonmail.com", "naver.com", "hanmail.net", "daum.net", "qq.com",
    "163.com", "126.com", "sina.com", "yandex.com", "mail.ru",
})
_PROCUREMENT_ROLE_CLASSES = frozenset({
    "procurement", "purchasing", "sourcing", "buyer", "采购",
})
_EXECUTIVE_ROLE_CLASSES = frozenset({
    "decision_maker", "executive", "management", "owner", "ceo", "决策人", "管理层",
})
_TECHNICAL_ROLE_CLASSES = frozenset({
    "technical", "r&d", "rd", "研发", "技术",
})
_PROCUREMENT_ROLE_RE = re.compile(
    r"(?:\b(?:purchas\w*|procur\w*|buyer|buyers|sourc\w*|supply\s*chain|"
    r"raw\s*material\w*|material\s*manager|import\s*manager)\b|"
    r"采购|买手|供应链|物料|구매|자재)",
    re.I,
)
_EXECUTIVE_ROLE_RE = re.compile(
    r"(?:\b(?:c\.?e\.?o\.?|chief\s+executive|managing\s+director|"
    r"general\s+manager|president|pr[ée]sident(?:e)?|directeur\s+g[ée]n[ée]ral|"
    r"g[ée]rant|vice\s+president|v\.?p\.?|owner|founder|"
    r"co-?founder|proprietor|partner|board\s+member|executive\s+director|"
    r"director|head\s+of|plant\s+manager|operations\s+director|chairman|"
    r"gesch[äa]ftsf[üu]hrer(?:in)?|vertreten\s+durch|vorstand|inhaber|"
    r"amministratore(?:\s+unico|\s+delegato)?|"
    r"representante\s+legal|administrador(?:\s+exclusivo|\s+[úu]nico)?|"
    r"socio\s+fundador|gerente(?:\s+general)?)\b|"
    r"대표이사|대표|사장|总经理|总裁|董事长|法人|老板|总监|负责人)",
    re.I,
)
_TECHNICAL_ROLE_RE = re.compile(
    r"(?:\b(?:r\s*&\s*d|research\s*(?:and|&)\s*development|"
    r"technical\s*(?:director|manager|head|lead)|formulat\w*|compound\w*|"
    r"polymer\s*(?:engineer|specialist|manager)|chief\s+chemist|"
    r"lab\s*manager)\b|研发|技术总监|配方|总工)",
    re.I,
)
_PERSON_INVALID_RE = re.compile(
    r"(?:离职|left\s+company|no\s+longer\s+(?:at|with)|wrong\s+company|"
    r"非该公司|错误联系人|\bfake\b)",
    re.I,
)
_OPT_OUT_RE = re.compile(
    r"(?:拒收|禁联|退订|明确拒绝|拉黑|\bopt[\s-]*out\b|\bunsubscribe\b|"
    r"\bdo\s+not\s+contact\b|\brefused\b|\bblacklist\b|\bcomplaint\b|"
    r"\b(?:please\s+)?stop\s+(?:emailing|contacting|sending|messaging)\b)",
    re.I,
)
_BOUNCE_ONLY_RE = re.compile(
    r"(?:退信|\bbounce\w*\b|\bundeliverable\b|\binvalid\b|"
    r"\bmailbox\s+not\s+found\b|\bnot\s+deliverable\b)",
    re.I,
)


def _single_person_name(segment):
    seg = " ".join(str(segment or "").split()).strip(" -–—,.;:")
    if not seg or len(seg) > 100:
        return None
    if re.search(r"[@\d<>/|｜()（）]", seg):
        return None
    if _NON_PERSON_RE.search(seg):
        return None
    tokens = seg.split()
    if not tokens or not all(_TOKEN_RE.fullmatch(w) for w in tokens):
        return None
    return seg


def _split_bilingual_segments(raw):
    # Support business-card formats like "David Park / 박 금 조",
    # "박 금 조 | David Park", "David Park (박금조)", "David Park (CEO)".
    parts = []
    for chunk in re.split(r"[/|｜]", raw):
        chunk = chunk.strip()
        if not chunk:
            continue
        parens = re.findall(r"[（(]([^()（）]+)[)）]", chunk)
        base = re.sub(r"[（(][^()（）]+[)）]", " ", chunk).strip()
        if base:
            parts.append(base)
        for p in parens:
            p = p.strip()
            if p:
                parts.append(p)
    return parts


def _same_as_company(name, company_name):
    if not name or not company_name:
        return False
    a = re.sub(r"[\W_]+", "", str(name).casefold())
    b = re.sub(r"[\W_]+", "", str(company_name).casefold())
    return bool(a and b and a == b)


def _clean_role(value):
    text = " ".join(str(value or "").split()).strip()
    return text or None


def person_name(value):
    raw = " ".join(str(value or "").split())
    if not raw or len(raw) > 120 or re.search(r"[@\d<>]", raw):
        return None
    direct = _single_person_name(raw)
    if direct:
        return direct
    if not re.search(r"[/|｜(（]", raw):
        return None
    segments = _split_bilingual_segments(raw)
    valid = []
    for seg in segments:
        cleaned = _single_person_name(seg)
        if cleaned and cleaned.casefold() not in {x.casefold() for x in valid}:
            valid.append(cleaned)
    if not valid:
        return None
    latin = [x for x in valid if re.search(r"[A-Za-z]", x)]
    non_latin = [x for x in valid if not re.search(r"[A-Za-z]", x)]
    if len(latin) == 1:
        return latin[0]
    if len(latin) > 1:
        return None
    if len(non_latin) == 1:
        return non_latin[0]
    return None


def is_company_mailbox(email, company_name=None):
    addr = str(email or "").strip().lower()
    if "@" not in addr:
        return False
    if mailbox_kind(addr) in {"general", "department"}:
        return True
    local, _, domain = addr.partition("@")
    if domain in _FREE_WEBMAIL_DOMAINS:
        return False
    if re.search(
        r"(?:^|[-_.])(?:admin|info|sales|office|desk|hq|enquiry|inquiry|"
        r"contact|contactus|support|management|customerservice|"
        r"ventas|ventasnacionales|compras|contacto|atencion|"
        r"commercial|commerciale|vendite|acquisti|einkauf|vertrieb|verkauf)$",
        local,
    ):
        return True
    domain_label = domain.split(".")[0] if domain else ""
    local_alnum = re.sub(r"[^a-z0-9]", "", local)
    dom_alnum = re.sub(r"[^a-z0-9]", "", domain_label)
    if local_alnum and dom_alnum and local_alnum == dom_alnum:
        return True
    if (
        company_name
        and len(local_alnum) >= 2
        and not re.search(r"[._-]", local)
    ):
        comp_tokens = re.findall(r"[a-z0-9]+", str(company_name).casefold())
        if local_alnum in comp_tokens:
            return True
        acronym = "".join(t[0] for t in comp_tokens if t and t[0].isalpha())
        if len(acronym) >= 2 and local_alnum == acronym:
            return True
    return False


def _decision_maker_tier(contact):
    role_class = str(contact.get("role_class") or "").strip().casefold()
    role_text = " ".join(
        str(contact.get(k) or "").strip()
        for k in ("role", "title", "job_title")
    ).strip()
    if role_class in _PROCUREMENT_ROLE_CLASSES or (
        role_text and _PROCUREMENT_ROLE_RE.search(role_text)
    ):
        return 1
    if role_class in _EXECUTIVE_ROLE_CLASSES or (
        role_text and _EXECUTIVE_ROLE_RE.search(role_text)
    ):
        return 2
    if role_class in _TECHNICAL_ROLE_CLASSES or (
        role_text and _TECHNICAL_ROLE_RE.search(role_text)
    ):
        return 3
    return None


def _person_addressing_eligibility(contact):
    """Return (allowed, bounce_only_flag) for addressing a named person via company mailbox."""
    blob = " ".join(
        str(contact.get(k) or "")
        for k in ("notes", "verify_result", "status")
    )
    if _PERSON_INVALID_RE.search(blob) or _OPT_OUT_RE.search(blob):
        return False, False
    if bool(contact.get("is_do_not_send")):
        if _BOUNCE_ONLY_RE.search(blob):
            return True, True
        return False, False
    return True, False


def select_target_person(contact, *, customer_contacts=None, company_name=None):
    c = dict(contact or {})
    own_name = person_name(c.get("name"))
    if own_name and not _same_as_company(own_name, company_name):
        return {
            "name": own_name,
            "role": _clean_role(c.get("role") or c.get("title") or c.get("job_title")),
            "source": "contact_record",
            "contact_id": c.get("id"),
        }
    email = str(c.get("email") or "").strip()
    if not email or not customer_contacts or not is_company_mailbox(email, company_name=company_name):
        return None
    self_id = str(c.get("id") or "").strip()
    self_email = email.lower()
    ranked = []
    for raw in customer_contacts:
        if not isinstance(raw, dict):
            try:
                row = dict(raw)
            except Exception:
                continue
        else:
            row = raw
        row_id = str(row.get("id") or "").strip()
        row_email = str(row.get("email") or "").strip().lower()
        if self_id and row_id and row_id == self_id:
            continue
        if not self_id and row_email and row_email == self_email and not person_name(row.get("name")):
            continue
        cand_name = person_name(row.get("name"))
        if not cand_name or _same_as_company(cand_name, company_name):
            continue
        allowed, bounce_only = _person_addressing_eligibility(row)
        if not allowed:
            continue
        tier = _decision_maker_tier(row)
        if tier is None:
            continue
        verified = bool(row.get("verified_at")) or str(row.get("verify_result") or "").strip().lower() in {
            "pass", "passed", "valid", "deliverable", "ok", "通过",
        }
        ranked.append((
            tier,
            1 if bounce_only else 0,
            0 if bool(row.get("is_primary")) else 1,
            0 if verified else 1,
            row_id,
            cand_name.casefold(),
            {
                "name": cand_name,
                "role": _clean_role(row.get("role") or row.get("title") or row.get("job_title")),
                "source": "customer_decision_maker",
                "contact_id": row.get("id"),
            },
        ))
    if not ranked:
        return None
    ranked.sort(key=lambda x: x[:6])
    return ranked[0][6]


def load_customer_contacts(conn, customer_id, *, repository=None):
    if not customer_id:
        return []
    try:
        if repository is not None and callable(getattr(repository, "rows", None)):
            return [
                dict(r)
                for r in repository.rows(
                    "SELECT * FROM contacts WHERE customer_id=? ORDER BY id LIMIT 30",
                    (customer_id,),
                )
            ]
        if conn is None or not callable(getattr(conn, "execute", None)):
            return []
        return [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM contacts WHERE customer_id=? ORDER BY id LIMIT 30",
                (customer_id,),
            ).fetchall()
        ]
    except Exception:
        return []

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

def _two_token_personal_email(email):
    """Return (tok_a, tok_b) if email looks like a two-token personal corporate mailbox."""
    addr = str(email or "").strip().lower()
    if "@" not in addr or mailbox_kind(addr) != "unknown":
        return None
    local, _, domain = addr.partition("@")
    if not domain or domain in _FREE_WEBMAIL_DOMAINS:
        return None
    tokens = [t for t in re.split(r"[._-]", local) if t]
    if len(tokens) != 2 or not all(t.isalpha() and len(t) >= 2 for t in tokens):
        return None
    if any(_NON_PERSON_RE.fullmatch(t) for t in tokens):
        return None
    return tokens[0], tokens[1]


_RESEARCH_NEGATION_RE = re.compile(
    r"(?:无法核验|未能确认|未查明|无法确认|未确认|尚未确认|未记录|cannot\s+verify|could\s+not\s+verify|not\s+confirmed|unverified)",
    re.I,
)


def extract_verified_name_from_research(email, provider_research):
    """Extract a corroborated full name from AI research matching a two-token personal email.

    Never fabricates a name from the email prefix alone: requires the exact two
    name tokens to appear as a literal full name in positive research evidence
    (sources or non-negated strategy text).
    """
    pair = _two_token_personal_email(email)
    if not pair or not isinstance(provider_research, dict):
        return None
    status = str(provider_research.get("status") or "").strip().lower()
    if status in ("not_needed", "failed", "blocked"):
        return None
    a, b = pair
    name_pat = re.compile(
        rf"(?<![\w@.])({re.escape(a)}\s+{re.escape(b)}|{re.escape(b)}\s+{re.escape(a)})(?![\w@.-])",
        re.I,
    )
    texts = []
    sources = provider_research.get("sources")
    if isinstance(sources, (list, tuple)):
        for src in sources[:20]:
            if isinstance(src, dict):
                for k in ("title", "summary", "excerpt", "snippet", "evidence", "claim"):
                    v = str(src.get(k) or "").strip()
                    if v and not _RESEARCH_NEGATION_RE.search(v):
                        texts.append(v)
            elif isinstance(src, str) and src.strip() and not _RESEARCH_NEGATION_RE.search(src):
                texts.append(src.strip())
    strategy = str(provider_research.get("strategy") or "").strip()
    if strategy:
        for clause in re.split(r"[。；;!\n]+|(?<=\.)\s+", strategy):
            clause = clause.strip()
            if clause and not _RESEARCH_NEGATION_RE.search(clause):
                texts.append(clause)
    matches = []
    for txt in texts:
        for m in name_pat.finditer(txt):
            cand = person_name(m.group(1))
            if cand:
                matches.append(cand)
    if not matches:
        return None
    if len({x.casefold() for x in matches}) != 1:
        return None
    return {"name": matches[0], "source": "ai_provider_research"}


def enrich_candidate(candidate):
    c=dict(candidate)
    evidence=candidate_identity(c)
    existing=person_name(c.get("name"))
    if evidence and (not existing or existing.casefold()==evidence["name"].casefold()):
        c["name"]=evidence["name"]
        if evidence.get("job_title"):
            c["job_title"]=evidence["job_title"]
    return c

def recipient_context(contact, *, customer_contacts=None, company_name=None):
    c = dict(contact or {})
    own_name = person_name(c.get("name"))
    if own_name and _same_as_company(own_name, company_name):
        own_name = None
    kind = mailbox_kind(c.get("email"), own_name)
    target = select_target_person(
        c, customer_contacts=customer_contacts, company_name=company_name
    )
    target_name = target["name"] if target else None
    target_role = target["role"] if target else None
    source = target["source"] if target else None
    direct_to_person = bool(target_name)
    role_suffix = f" ({target_role})" if target_role else ""
    if kind == "named":
        # The name is recorded, not independently certified by this helper.
        hint = (
            f"Prefer a natural personal greeting directly addressing {target_name}{role_suffix} "
            "when the recorded name is reliably tied to this recipient; use a given name "
            "or Mr./Ms. Surname only when clear. Do NOT use a '<Company> Team' greeting or "
            "generic 'please forward to purchasing' gatekeeper phrasing. If the name is uncertain "
            "but the mailbox appears personal, Hello or Hi is fine; never force Team. "
            "Never infer a name from the email."
        )
    elif direct_to_person:
        origin_desc = (
            "recorded on this recipient's business card/contact record"
            if source == "contact_record"
            else "confirmed in CRM for this company"
        )
        hint = (
            f"Although this address is a {kind} company/shared mailbox, a confirmed target person "
            f"({target_name}{role_suffix}) is {origin_desc}. Address the email DIRECTLY to "
            f"{target_name} by name (e.g., Dear {target_name.split()[0]}, or Dear Mr./Ms. Surname "
            "when honorific is clear) as the intended reader. When writing to a public/company mailbox, "
            "address ONLY this single highest-priority person — NEVER address two or more people together "
            "in the greeting (e.g., never 'Dear A and B,'), even if multiple co-directors exist in CRM. "
            "Do NOT use a '<Company> Team' greeting "
            "and do NOT write generic 'please forward this to your purchasing department' gatekeeper "
            "phrasing — addressing the confirmed decision-maker directly improves internal routing. "
            "Never fabricate prior contact, invent honorifics/gender, or claim the shared inbox is "
            "exclusively private."
        )
    elif kind == "department":
        hint = (
            "Prefer a suitable known department greeting. Adapt naturally to established "
            "correspondence; do not invent an individual."
        )
    elif kind == "general":
        hint = (
            "Prefer a company-team greeting using the actual customer name for cold outreach. "
            "Adapt naturally to established correspondence; do not invent an individual."
        )
    else:
        if _two_token_personal_email(c.get("email")):
            hint = (
                "This mailbox looks like a personal corporate address (first.last@domain) "
                "whose name is not yet recorded in CRM. If web search is authorized, verify "
                "the recipient's real full name and role first: if confirmed in public evidence, "
                "use a natural personal greeting (e.g., Dear Firstname,) and record the verified "
                "full name in research.strategy/sources; if NOT confirmed, Hello or Hi is fine "
                "and never guess a name from the email prefix alone."
            )
        else:
            hint = (
                "Identity and mailbox type are unresolved. If context suggests a likely personal "
                "mailbox, Hello or Hi is natural and acceptable; never force Team. If mailbox "
                "type is unclear, prefer a company-team greeting on cold first touch when natural. "
                "Adapt to follow-up or reply context. Do not infer a personal name from the email "
                "prefix or treat mailbox appearance as identity evidence."
            )
    return {
        "mailbox_kind": kind,
        "recorded_person_name": own_name,
        "target_person_name": target_name,
        "target_person_role": target_role,
        "addressed_person_source": source,
        "direct_to_person": direct_to_person,
        "greeting_advice": hint,
        "quality_only": True,
    }


def review_greeting(contact, body, *, stage=None, customer_contacts=None, company_name=None):
    first = next((line.strip() for line in str(body or "").splitlines() if line.strip()), "")
    existing = contact.get("identity_and_greeting") if isinstance(contact, dict) else None
    if isinstance(existing, dict) and "mailbox_kind" in existing and customer_contacts is None and company_name is None:
        ctx = existing
    else:
        ctx = recipient_context(
            contact, customer_contacts=customer_contacts, company_name=company_name
        )
    kind = ctx.get("mailbox_kind")
    direct = bool(ctx.get("direct_to_person")) or kind == "named"
    if direct and re.match(r"^(?:dear|hello|hi)\b[^\n,]*\bteam\b", first, re.I):
        return "named_recipient_team_greeting"
    if (
        ctx.get("direct_to_person")
        and stage != "reply"
        and (
            ctx.get("addressed_person_source") == "customer_decision_maker"
            or kind in {"general", "department"}
        )
        and re.match(r"^(?:dear|hello|hi)\b[^\n,]*(?:\band\b|&|/)[^\n,]*,", first, re.I)
    ):
        return "multi_person_greeting_pick_single_priority_contact"
    # Only advise on clearly identified cold-outreach routes. Unknown may
    # mean a personal mailbox; never penalize Hello there or in established
    # exchanges. No classification or guessed name from an email prefix.
    if (
        stage == "first_touch"
        and (direct or kind in {"named", "general", "department"})
        and re.fullmatch(r"(?:hello|hi)[,!.]?", first, re.I)
    ):
        return "bare_greeting_prefer_person_or_company_team"
    return None
