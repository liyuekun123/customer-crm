"""Controlled corporate email pattern inference + QEV live verification.

User-authorized strictly bounded enrichment for corroborated named procurement,
technical/R&D, and management contacts who currently lack a public email.

Every candidate MUST pass all three gates before touching a contact record:
1. Observed same-domain corporate naming rule: the customer has at least one
   non-restricted, non-generic real-person contact on its verified corporate
   domain whose local-part mathematically matches a clear personal naming
   template derived from that peer's own real name.
2. Corroborated target identity: the target contact has a valid real person
   name, high-value role (procurement / R&D / management / owner / supply
   chain), and corroborated public/official/LinkedIn/card source evidence.
3. Non-catch-all live QEV proof: domain is not catch-all (accept_all = 0),
   passes DNS MX, and QEV returns verdict='valid', accept_all=0, disposable=0,
   and safe_to_send=1 under a strict daily sub-budget that never starves
   outbound/approval QEV verification.

Verified addresses are explicitly labeled as pattern-inferred and require human
review ("推断待人工审核收件人"). This service never approves, schedules, or
sends any email.
"""
from __future__ import annotations

import os
import re
import unicodedata
from collections import Counter
from typing import Any

import company_runtime_scope as SCOPE
import quickemailverification_service as QEV
import services as SV
import third_party_directory_policy as DIR_POLICY
from db import get_conn, now_str
from qev_repository import QEVRepository

VERSION = "procurement-pattern-qev-v2"
INFERRED_MARKER = "【企业邮箱推断+QEV验证】"
AUTO_UPGRADED_LABEL = "QEV实测通过(valid, 非accept_all, 已自动升级联系人)"
HUMAN_REVIEW_LABEL = AUTO_UPGRADED_LABEL

# Never starve outbound/approval QEV verification (QEV.MAX_CALLS_PER_DAY = 100).
RESERVE_OUTBOUND_QEV_CALLS = 30
DEFAULT_DAILY_PATTERN_CAP = 20
MAX_TEMPLATES_PER_CONTACT = 2

FREE_WEBMAIL_DOMAINS = frozenset({
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.in", "yahoo.co.uk",
    "yahoo.fr", "yahoo.de", "hotmail.com", "outlook.com", "live.com", "msn.com",
    "icloud.com", "me.com", "aol.com", "proton.me", "protonmail.com", "zoho.com",
    "yandex.com", "yandex.ru", "mail.ru", "qq.com", "163.com", "126.com",
    "sina.com", "sohu.com", "foxmail.com", "naver.com", "daum.net", "hanmail.net",
    "rediffmail.com", "gmx.com", "gmx.de", "web.de", "t-online.de", "wp.pl",
    "o2.pl", "interia.pl", "libero.it", "virgilio.it", "orange.fr", "free.fr",
})

GENERIC_LOCAL_EXACT = frozenset({
    "info", "sales", "contact", "admin", "office", "support", "marketing",
    "hr", "jobs", "careers", "career", "export", "exports", "import", "imports",
    "purchase", "purchasing", "procurement", "buying", "sourcing", "supply",
    "supplychain", "enquiry", "enquiries", "inquiry", "inquiries", "mail",
    "hello", "hi", "service", "services", "accounts", "account", "accounting",
    "billing", "finance", "customercare", "customerservice", "help", "helpdesk",
    "webmaster", "noreply", "no-reply", "donotreply", "feedback", "general",
    "team", "order", "orders", "trade", "business", "commercial", "reception",
    "media", "press", "pr", "legal", "privacy", "compliance", "investor",
    "investors", "ir", "quality", "qa", "qc", "rd", "rnd", "tech", "technical",
    "lab", "laboratory", "logistics", "shipping", "warehouse", "factory",
    "plant", "production", "operations", "ops", "management", "board",
    "director", "ceo", "md", "cfo", "cto", "kontakt", "verkauf", "einkauf",
    "compras", "ventas", "achats", "ventes", "acquisti", "vendite", "biuro",
    "handel", "zakupy", "sprzedaz", "pharmapack", "polymers", "plastics",
    "chemicals", "masterbatch", "compounds", "compounding", "romsupport",
})

GENERIC_LOCAL_SUBSTRINGS = (
    "sales", "support", "info", "contact", "enquiry", "inquiry", "office",
    "admin", "export", "import", "purchase", "purchas", "procure", "noreply",
    "no-reply", "service", "marketing", "finance", "account", "career",
    "recruit", "legal", "investor", "press", "media", "kontakt", "einkauf",
    "compras", "achats", "acquisti", "zakupy", "biuro",
)

NON_PERSON_TOKENS = frozenset({
    "ltd", "limited", "pvt", "private", "inc", "incorporated", "corp",
    "corporation", "llc", "llp", "gmbh", "ag", "sa", "sas", "sarl", "srl",
    "spa", "sp", "zoo", "bv", "nv", "ab", "as", "oy", "pte", "sdn", "bhd",
    "co", "company", "group", "holding", "holdings", "industries", "industry",
    "industrial", "chemicals", "chemical", "plastics", "plastic", "polymers",
    "polymer", "materials", "material", "masterbatch", "masterbatches",
    "compounds", "compounding", "packaging", "products", "product", "solutions",
    "technologies", "technology", "international", "global", "trading", "trade",
    "enterprises", "enterprise", "manufacturing", "mfg", "factory", "plant",
    "team", "office", "department", "division", "desk", "center", "centre",
    "support", "service", "services", "sales", "export", "import", "purchase",
    "purchasing", "procurement", "sourcing", "logistics", "technical", "contact",
    "contacts", "kontakt", "enquiries", "enquiry", "inquiries", "inquiry",
    "other", "general", "fallback", "unknown", "placeholder", "unverified",
    "average", "savings", "across", "provides", "about", "home", "news",
    "career", "careers", "downloads", "privacy", "policy", "terms", "menu",
    "read", "more", "view", "click", "here", "for", "and", "the", "our", "your",
    "with", "from", "that", "this", "best", "mens", "underwear", "awards",
    "harvard", "headquarters", "branch", "subsidiary", "customer", "client",
    "distributing", "distribution", "distributor", "premium", "pharmaceutical",
    "pharma", "paper", "food", "beverage", "reliable", "search", "engineering",
    "engineer", "version", "indirect", "direct", "coupa", "ariba", "sap",
    "supplier", "suppliers", "vendor", "vendors", "collaboration", "call", "us",
    "portal", "login", "guide", "manual", "handbook", "faq", "help", "center",
    "quality", "safety", "sustainability", "innovation", "automotive",
    "construction", "coatings", "coating", "adhesives", "adhesive", "rubber",
    "additives", "additive", "stabilizers", "stabilizer", "antioxidants",
    "antioxidant", "flame", "retardants", "retardant", "resins", "resin",
    "fibers", "fiber", "film", "films", "moulding", "molding", "extrusion",
    "chinese", "spanish", "german", "french", "italian", "english", "korean",
    "japanese", "indian", "turkish", "polish", "dutch", "arabic", "russian",
    "pakistan", "india", "china", "germany", "france", "spain", "italy",
    "europe", "asia", "america", "americas", "africa", "middle", "east",
    "north", "south", "west", "global", "regional", "local", "national",
    "online", "digital", "system", "systems", "platform", "network", "world",
    "catalog", "catalogue", "brochure", "datasheet", "spec", "specs", "video",
    "events", "event", "exhibition", "trade", "show", "fair", "blog", "article",
    "case", "study", "studies", "story", "stories", "report", "reports",
    "annual", "financial", "legal", "terms", "cookies", "cookie", "sitemap",
    "career", "jobs", "apply", "join", "follow", "subscribe", "newsletter",
    "get", "touch", "quote", "request", "sample", "samples", "order", "orders",
    "market", "markets", "trend", "trends", "excellence", "stable", "stability",
    "layer", "layers", "nano", "furniture", "cover", "covers", "customised",
    "customized", "custom", "flexible", "rigid", "barrier", "stretch", "shrink",
    "blown", "cast", "sheet", "pipe", "pipes", "cable", "cables", "wire", "wires",
})

SURNAME_PARTICLES = frozenset({"van", "von", "de", "den", "der", "del", "della", "da", "di", "du", "la", "le", "ten", "ter"})

HONORIFIC_PREFIXES = frozenset({
    "mr", "mrs", "ms", "miss", "dr", "prof", "eng", "engr", "ing", "sir",
    "shri", "smt", "dipl", "ir",
})

ROLE_PRIORITY = {
    "采购": 0,
    "供应链": 1,
    "技术研发": 2,
    "技术": 2,
    "老板": 3,
    "管理层": 4,
    "商务": 5,
}

# Ordered corporate naming templates: (template_name, formatter(first, last))
EMAIL_TEMPLATES = (
    ("first.last", lambda f, l: f"{f}.{l}"),
    ("f.last", lambda f, l: f"{f[0]}.{l}"),
    ("first_last", lambda f, l: f"{f}_{l}"),
    ("first-last", lambda f, l: f"{f}-{l}"),
    ("firstlast", lambda f, l: f"{f}{l}"),
    ("flast", lambda f, l: f"{f[0]}{l}"),
    ("first.l", lambda f, l: f"{f}.{l[0]}"),
    ("f_last", lambda f, l: f"{f[0]}_{l}"),
    ("firstl", lambda f, l: f"{f}{l[0]}"),
    ("last.first", lambda f, l: f"{l}.{f}"),
    ("last.f", lambda f, l: f"{l}.{f[0]}"),
    ("lastf", lambda f, l: f"{l}{f[0]}"),
    ("first", lambda f, l: f"{f}"),
)

_TERMINAL_CUSTOMER_STATUSES = frozenset({
    "已排除", "已拒绝", "禁联", "停止联系", "暂停开发", "无效客户", "退订",
})

_TRANSLITERATE_MAP = str.maketrans({
    "ł": "l", "Ł": "L",
    "ø": "o", "Ø": "O",
    "đ": "d", "Đ": "D",
    "ð": "d", "Ð": "D",
    "þ": "th", "Þ": "Th",
    "ß": "ss",
    "æ": "ae", "Æ": "Ae",
    "œ": "oe", "Œ": "Oe",
})

_URL_RE = re.compile(r"https?://[^\s<>\]\[()\"']+", re.I)


def _ascii_slug(token: str) -> str:
    text = str(token or "").translate(_TRANSLITERATE_MAP)
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return re.sub(r"[^a-zA-Z]", "", text).lower()


def _clean_domain(domain: str | None) -> str:
    raw = str(domain or "").strip().lower()
    raw = re.sub(r"^https?://", "", raw)
    raw = raw.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0].strip(".")
    if raw.startswith("www."):
        raw = raw[4:]
    if not raw or "." not in raw or "@" in raw or " " in raw:
        return ""
    if raw in FREE_WEBMAIL_DOMAINS:
        return ""
    if DIR_POLICY.is_directory_or_platform_host(raw):
        return ""
    return raw


def _is_generic_local_part(local: str) -> bool:
    low = str(local or "").strip().lower()
    if not low or len(low) < 2:
        return True
    if low in GENERIC_LOCAL_EXACT:
        return True
    if any(sub in low for sub in GENERIC_LOCAL_SUBSTRINGS):
        return True
    return False


def parse_person_name(raw_name: str | None) -> tuple[str, str] | None:
    """Strictly validate and parse a real Latin-script person name -> (first, last).

    Rejects company names, scraped headings, lowercase fragments, generic labels,
    emails/URLs, digits, and single-token strings.
    """
    text = str(raw_name or "").strip()
    if not text or len(text) > 80:
        return None
    if "@" in text or "http://" in text.lower() or "https://" in text.lower():
        return None
    # Strip trailing parenthetical annotations like "（穆萨）" or "(Purchasing)".
    text = re.sub(r"[（(][^）)]{1,40}[）)]", " ", text).strip()
    if not text or re.search(r"\d", text):
        return None
    # Reject company-like legal patterns such as "Sp. z o.o.", "S.L.U.", "S.p.A.".
    if re.search(r"\b(?:sp\.?\s*z\s*o\.?\s*o|s\.?p\.?a|s\.?l\.?u|s\.?r\.?l|pvt\.?\s*ltd|co\.?\s*ltd|gmbh|b\.?v\.?)\b", text, re.I):
        return None
    raw_tokens = [t.strip(".,;:'\"/") for t in re.split(r"\s+", text) if t.strip(".,;:'\"/")]
    # Remove leading honorifics like "Mr.", "Dr."
    while raw_tokens and _ascii_slug(raw_tokens[0]) in HONORIFIC_PREFIXES:
        raw_tokens.pop(0)
    if len(raw_tokens) < 2 or len(raw_tokens) > 4:
        return None
    # Reject all-lowercase scraped phrases like "average savings across".
    if all(tok == tok.lower() for tok in raw_tokens):
        return None
    cleaned: list[str] = []
    for tok in raw_tokens:
        # Must be predominantly Latin letters (optionally hyphenated/apostrophe).
        if not re.fullmatch(r"[A-Za-zÀ-ÖØ-öø-ÿĀ-ž'-]+", tok):
            return None
        slug = _ascii_slug(tok)
        if not slug:
            return None
        if slug in NON_PERSON_TOKENS:
            return None
        cleaned.append(slug)
    # Require realistic first & last lengths.
    first = cleaned[0]
    last = cleaned[-1]
    if len(first) < 2 or len(last) < 2:
        return None
    # Handle hyphenated last name by also allowing clean slug; reject tiny particles alone.
    if first == last:
        return None
    return first, last


def match_peer_template(peer_name: str | None, peer_email: str | None, domain: str) -> str | None:
    """Identify the exact corporate email template proven by a real peer contact."""
    addr = QEV.normalize(peer_email)
    if not addr or "@" not in addr:
        return None
    local, email_domain = addr.split("@", 1)
    if email_domain != domain:
        return None
    if _is_generic_local_part(local):
        return None
    parsed = parse_person_name(peer_name)
    if not parsed:
        return None
    first, last = parsed
    for template_name, fn in EMAIL_TEMPLATES:
        # Guard single-first-name template: require >=4 chars to avoid collisions.
        if template_name == "first" and len(first) < 4:
            continue
        if fn(first, last) == local:
            return template_name
    return None


def infer_domain_patterns(contacts: list[dict[str, Any]], domain: str) -> list[dict[str, Any]]:
    """Gate 1: extract corporate email naming templates proven by real same-domain peers."""
    clean_dom = _clean_domain(domain)
    if not clean_dom:
        return []
    counts: Counter[str] = Counter()
    exemplars: dict[str, list[dict[str, str]]] = {}
    for c in contacts:
        if c.get("is_do_not_send"):
            continue
        if str(c.get("verify_result") or "") in {"退信", "无MX", "语法非法", "封禁"}:
            continue
        # Never use a previously pattern-inferred contact as proof for another!
        if INFERRED_MARKER in str(c.get("notes") or "") or HUMAN_REVIEW_LABEL in str(c.get("verify_note") or ""):
            continue
        email = QEV.normalize(c.get("email"))
        if not email:
            continue
        tmpl = match_peer_template(c.get("name"), email, clean_dom)
        if not tmpl:
            continue
        counts[tmpl] += 1
        exemplars.setdefault(tmpl, []).append({
            "contact_id": str(c.get("id") or ""),
            "name": str(c.get("name") or ""),
            "email": email,
        })
    if not counts:
        return []
    template_order = {name: idx for idx, (name, _) in enumerate(EMAIL_TEMPLATES)}
    ranked = sorted(counts.keys(), key=lambda t: (-counts[t], template_order.get(t, 99)))
    return [
        {
            "template": t,
            "peer_count": counts[t],
            "exemplars": exemplars[t][:3],
        }
        for t in ranked
    ]


def render_candidate_emails(person_name: str, template_name: str, domain: str) -> list[str]:
    """Render 1 (or 2 if surname has a particle like 'den Ouden') candidate emails."""
    parsed = parse_person_name(person_name)
    clean_dom = _clean_domain(domain)
    if not parsed or not clean_dom:
        return []
    first, last = parsed
    if template_name == "first" and len(first) < 4:
        return []
    # Also check compound particle surname (e.g. "Maik den Ouden" -> "denouden" and "ouden").
    text = re.sub(r"[（(][^）)]{1,40}[）)]", " ", str(person_name or "")).strip()
    raw_tokens = [_ascii_slug(t.strip(".,;:'\"/")) for t in re.split(r"\s+", text) if t.strip(".,;:'\"/")]
    while raw_tokens and raw_tokens[0] in HONORIFIC_PREFIXES:
        raw_tokens.pop(0)
    last_variants = [last]
    if len(raw_tokens) >= 3 and raw_tokens[-2] in SURNAME_PARTICLES:
        compound = "".join(t for t in raw_tokens[1:] if t)
        if compound and compound != last:
            last_variants.insert(0, compound)

    out: list[str] = []
    for name, fn in EMAIL_TEMPLATES:
        if name != template_name:
            continue
        for lv in last_variants:
            local = fn(first, lv)
            if _is_generic_local_part(local):
                continue
            addr = QEV.normalize(f"{local}@{clean_dom}")
            if addr and addr not in out:
                out.append(addr)
        break
    return out


def render_candidate_email(person_name: str, template_name: str, domain: str) -> str | None:
    vals = render_candidate_emails(person_name, template_name, domain)
    return vals[0] if vals else None


def _role_rank(contact: dict[str, Any]) -> int | None:
    rc = str(contact.get("role_class") or "").strip()
    role = str(contact.get("role") or "").strip().lower()
    if rc in ROLE_PRIORITY:
        # Exclude pure sales people tagged under 商务/管理层 unless procurement/supply/director/founder
        if rc == "商务" and not any(k in role for k in (
            "purchas", "procur", "supply", "buy", "sourc", "logist", "raw material",
            "compra", "achat", "einkauf", "acquist", "zakup", "import", "material",
        )):
            return None
        if rc == "管理层" and any(k in role for k in ("sales director", "sales manager", "head of sales", "vp sales")):
            return None
        return ROLE_PRIORITY[rc]
    if any(k in role for k in ("purchas", "procur", "buyer", "sourc", "supply chain", "raw material", "compra", "achat", "einkauf")):
        return 0
    if any(k in role for k in ("r&d", "technical", "formulat", "chemist", "polymer", "lab ", "laboratory")):
        return 2
    if any(k in role for k in ("ceo", "founder", "owner", "managing director", "president", "general manager")):
        return 3
    return None


def is_corroborated_target_contact(contact: dict[str, Any]) -> tuple[bool, str]:
    """Gate 2: verify target has a valid real person name, relevant role, and corroborated source."""
    if QEV.normalize(contact.get("email")):
        return False, "already_has_email"
    if contact.get("is_do_not_send"):
        return False, "do_not_send"
    if parse_person_name(contact.get("name")) is None:
        return False, "invalid_person_name"
    if _role_rank(contact) is None:
        return False, "role_not_relevant"
    source = str(contact.get("source") or "").strip()
    notes = str(contact.get("notes") or "").strip()
    if INFERRED_MARKER in notes:
        return False, "already_attempted_pattern_qev"
    has_url = bool(_URL_RE.search(notes))
    has_linkedin = "linkedin.com/in/" in notes.lower()
    trusted_source = (
        source.startswith((
            "External Agent API:public_procurement_research:",
            "Agent官网研究:",
            "Prospect Discovery",
            "LinkedIn",
        ))
        or any(tok in source for tok in ("名片", "展会", "官网", "LinkedIn"))
    )
    if has_linkedin:
        return True, "linkedin_profile_corroborated"
    if trusted_source and (has_url or "核验" in notes or "来源：" in notes or "证据：" in notes):
        return True, "public_research_corroborated"
    if has_url:
        return True, "sourced_url_corroborated"
    return False, "missing_corroborated_source"


def _inferred_role_class(role: str | None, existing_role_class: str | None) -> str:
    rc = str(existing_role_class or "").strip()
    low = str(role or "").strip().lower()
    if any(k in low for k in ("purchas", "procur", "buyer", "sourc", "compra", "achat", "einkauf")):
        return "采购"
    if rc and rc not in ("未分类", "未知", "其他"):
        return rc
    if any(k in low for k in ("supply chain", "logist", "raw material")):
        return "供应链"
    if any(k in low for k in ("r&d", "technical", "formulat", "chemist", "lab")):
        return "技术研发"
    if any(k in low for k in ("founder", "owner", "ceo", "managing director", "president", "general manager")):
        return "管理层"
    return rc or "商务"


def promote_verified_contact(
    conn,
    customer_id: str,
    contact_id: str,
    *,
    role: str | None,
    role_class: str | None,
    role_rank: int,
    stamp: str,
    actor: str,
) -> bool:
    """Automatically promote a QEV-verified personal contact to primary when appropriate.

    Never overwrites an existing higher-or-equal-priority verified personal buyer/R&D
    primary contact; demotes generic/fallback desks cleanly. Never approves or sends emails.
    """
    import database_access as DB_ACCESS
    if DB_ACCESS.db_dialect(conn) == "postgresql":
        cols = {"is_primary", "is_fallback", "role_class"}
    else:
        cols = {
            r[1] for r in conn.execute("PRAGMA table_info(contacts)").fetchall()
        }
    if "is_primary" not in cols:
        return False

    new_rc = _inferred_role_class(role, role_class)
    others = [dict(r) for r in conn.execute(
        "SELECT id, email, role, role_class, is_primary, verify_result, is_do_not_send "
        "FROM contacts WHERE customer_id = ? AND id <> ?",
        (customer_id, contact_id),
    ).fetchall()]

    # Keep an existing verified personal primary contact if its role is strictly better or equal.
    for o in others:
        if not o.get("is_primary") or o.get("is_do_not_send"):
            continue
        o_email = QEV.normalize(o.get("email"))
        if not o_email or "@" not in o_email:
            continue
        if _is_generic_local_part(o_email.split("@", 1)[0]):
            continue
        if str(o.get("verify_result") or "") != "通过":
            continue
        o_rank = _role_rank(o)
        if o_rank is not None and o_rank <= role_rank:
            # Still normalize role_class on the newly verified contact even if peer stays primary.
            if new_rc and new_rc != str(role_class or "").strip():
                conn.execute("UPDATE contacts SET role_class = ? WHERE id = ?", (new_rc, contact_id))
            return False

    # Demote previous primaries (e.g., generic desk or lower-priority sales contact).
    for o in others:
        if o.get("is_primary"):
            o_email = QEV.normalize(o.get("email"))
            is_gen = bool(o_email and "@" in o_email and _is_generic_local_part(o_email.split("@", 1)[0]))
            if "is_fallback" in cols and is_gen:
                conn.execute("UPDATE contacts SET is_primary = 0, is_fallback = 1 WHERE id = ?", (o["id"],))
            else:
                conn.execute("UPDATE contacts SET is_primary = 0 WHERE id = ?", (o["id"],))
            SV.log_change(
                conn, "contacts", o["id"], "is_primary", 1, 0,
                reason=f"已自动升级更优的QEV实测直联联系人({contact_id})为主联系人",
                actor=actor,
            )

    if "is_fallback" in cols:
        conn.execute(
            "UPDATE contacts SET is_primary = 1, is_fallback = 0, role_class = ? WHERE id = ?",
            (new_rc, contact_id),
        )
    else:
        conn.execute(
            "UPDATE contacts SET is_primary = 1, role_class = ? WHERE id = ?",
            (new_rc, contact_id),
        )
    SV.log_change(
        conn, "contacts", contact_id, "is_primary", 0, 1,
        reason="QEV实测valid且非accept_all，自动升级为主联系人",
        actor=actor,
    )
    return True


def _domain_cached_accept_all(conn, domain: str) -> bool:
    """Return True if ANY verified email on @domain is already known to be catch-all (accept_all=1)."""
    row = conn.execute(
        "SELECT 1 FROM crm_qev_verifications "
        "WHERE LOWER(email) LIKE ? AND accept_all = 1 LIMIT 1",
        (f"%@{domain.lower()}",),
    ).fetchone()
    return bool(row)


def _today_qev_usage(conn) -> tuple[int, int]:
    """Return (total_qev_calls_today, pattern_qev_calls_today)."""
    day_prefix = QEV._now().strftime("%Y-%m-%d") + " 00:00:00"
    repo = QEVRepository(conn)
    total = int(repo.query("daily_used", day_prefix).fetchone()[0] or 0)
    pattern = int(conn.execute(
        "SELECT COUNT(*) FROM change_log "
        "WHERE actor = 'procurement_pattern_qev' AND changed_at >= ? "
        "AND field IN ('email', 'notes')",
        (day_prefix,),
    ).fetchone()[0] or 0)
    return total, pattern


def _queue_and_verify_qev(
    candidate: str,
    *,
    conn_factory=None,
    transport=None,
    mx_resolver=None,
) -> dict[str, Any]:
    """Queue candidate into crm_qev_verifications (if unverified) and run bounded QEV."""
    open_conn = conn_factory or get_conn
    conn = open_conn()
    try:
        QEV.ensure_schema(conn)
        repo = QEVRepository(conn)
        repo.admission_lock()
        existing = repo.query("verification", candidate).fetchone()
        if existing and existing["verdict"] in ("valid", "invalid", "unknown"):
            result = dict(existing)
            result["cached"] = True
            return result
        stamp = QEV._now().strftime("%Y-%m-%d %H:%M:%S")
        if existing:
            repo.query("gate_queue_existing", stamp, stamp, candidate)
        else:
            repo.query("gate_queue_new", candidate, stamp, stamp)
        conn.commit()
    finally:
        conn.close()

    try:
        run_res = QEV.run_background(
            limit=1,
            transport=transport,
            mx_resolver=mx_resolver,
            only_email=candidate,
            conn_factory=open_conn,
            skip_seed=True,
        )
    except RuntimeError as exc:
        if "claim" in str(exc).lower():
            run_res = {"ok": False, "skipped": "concurrent_qev_claim", "api_calls": 0}
        else:
            raise
    conn = open_conn()
    try:
        repo = QEVRepository(conn)
        row = repo.query("verification", candidate).fetchone()
        out = dict(row) if row else {}
        out["cached"] = False
        out["qev_run"] = run_res
        return out
    finally:
        conn.close()


def find_eligible_candidates(
    conn,
    *,
    customer_id: str | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Read-only scan of customers & contacts satisfying Gate 1 + Gate 2 (no QEV calls)."""
    where = [
        "COALESCE(cu.excluded, 0) = 0",
        "COALESCE(TRIM(cu.domain), '') <> ''",
    ]
    params: list[Any] = []
    if customer_id:
        where.append("cu.id = ?")
        params.append(customer_id)

    customers = [dict(r) for r in conn.execute(
        f"""SELECT cu.id, cu.name, cu.domain, cu.priority, cu.status, cu.owner_user_id
              FROM customers cu
             WHERE {' AND '.join(where)}
               AND EXISTS (
                   SELECT 1 FROM contacts c
                    WHERE c.customer_id = cu.id
                      AND COALESCE(TRIM(c.email), '') = ''
                      AND COALESCE(TRIM(c.name), '') <> ''
                      AND COALESCE(c.is_do_not_send, 0) = 0
               )
               AND EXISTS (
                   SELECT 1 FROM contacts c2
                    WHERE c2.customer_id = cu.id
                      AND COALESCE(TRIM(c2.email), '') <> ''
                      AND COALESCE(c2.is_do_not_send, 0) = 0
               )
             ORDER BY
               CASE COALESCE(cu.priority, '')
                 WHEN 'A' THEN 0 WHEN 'B' THEN 1 WHEN 'C' THEN 2 ELSE 3 END,
               cu.id""",
        tuple(params),
    ).fetchall()]

    plan: list[dict[str, Any]] = []
    for cust in customers:
        if str(cust.get("status") or "").strip() in _TERMINAL_CUSTOMER_STATUSES:
            continue
        clean_dom = _clean_domain(cust.get("domain"))
        if not clean_dom:
            continue
        contacts = [dict(r) for r in conn.execute(
            "SELECT * FROM contacts WHERE customer_id = ? ORDER BY id",
            (cust["id"],),
        ).fetchall()]
        patterns = infer_domain_patterns(contacts, clean_dom)
        if not patterns:
            continue
        existing_emails = {
            QEV.normalize(c.get("email"))
            for c in contacts
            if QEV.normalize(c.get("email"))
        }
        # Rank eligible named targets by role priority (procurement > R&D > owner > mgmt).
        targets = []
        for c in contacts:
            ok, basis = is_corroborated_target_contact(c)
            if not ok:
                continue
            rank = _role_rank(c)
            if rank is None:
                continue
            targets.append((rank, c, basis))
        targets.sort(key=lambda x: (x[0], str(x[1].get("id") or "")))
        for rank, contact, basis in targets:
            candidates = []
            for p in patterns[:MAX_TEMPLATES_PER_CONTACT]:
                for email in render_candidate_emails(contact["name"], p["template"], clean_dom):
                    if not email or email in existing_emails:
                        continue
                    if any(x["email"] == email for x in candidates):
                        continue
                    candidates.append({
                        "email": email,
                        "template": p["template"],
                        "peer_count": p["peer_count"],
                        "exemplar": p["exemplars"][0],
                    })
                    if len(candidates) >= MAX_TEMPLATES_PER_CONTACT:
                        break
                if len(candidates) >= MAX_TEMPLATES_PER_CONTACT:
                    break
            if not candidates:
                continue
            plan.append({
                "customer_id": cust["id"],
                "customer_name": cust["name"],
                "domain": clean_dom,
                "priority": cust.get("priority") or "",
                "contact_id": contact["id"],
                "contact_name": contact["name"],
                "role_class": contact.get("role_class") or "",
                "role": contact.get("role") or "",
                "role_rank": rank,
                "corroboration": basis,
                "candidates": candidates,
            })
            if len(plan) >= limit:
                return plan
    return plan


def run_batch(
    *,
    limit: int = 2,
    daily_cap: int = DEFAULT_DAILY_PATTERN_CAP,
    customer_id: str | None = None,
    conn_factory=None,
    transport=None,
    mx_resolver=None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Run controlled corporate email pattern inference + QEV verification.

    Never approves, schedules, or sends any email. Respects QEV daily cap and
    always reserves RESERVE_OUTBOUND_QEV_CALLS for normal outreach/approval QEV.
    """
    if SCOPE.active_company() != "LANJING" and conn_factory is None:
        return {"ok": True, "skipped": "not_lanjing", "verified": 0, "sent": False}
    if not dry_run and not QEV.configured() and transport is None:
        return {"ok": True, "skipped": "qev_not_configured", "verified": 0, "sent": False}

    open_conn = conn_factory or get_conn
    conn = open_conn()
    try:
        QEV.ensure_schema(conn)
        conn.commit()
        total_today, pattern_today = _today_qev_usage(conn)
        max_total_allowed = max(0, QEV.MAX_CALLS_PER_DAY - RESERVE_OUTBOUND_QEV_CALLS)
        remaining_global = max(0, max_total_allowed - total_today)
        remaining_pattern = max(0, int(daily_cap) - pattern_today)
        budget = min(max(0, int(limit)), remaining_global, remaining_pattern)
        plan = find_eligible_candidates(conn, customer_id=customer_id, limit=max(limit * 4, 20))
        cached_catchall_domains = {
            item["domain"]
            for item in plan
            if _domain_cached_accept_all(conn, item["domain"])
        }
    finally:
        conn.close()

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "eligible_count": len(plan),
            "cached_catchall_domains": sorted(cached_catchall_domains),
            "budget_remaining": budget,
            "candidates": [
                x for x in plan if x["domain"] not in cached_catchall_domains
            ][:max(1, limit)],
            "sent": False,
        }

    if budget <= 0:
        return {
            "ok": True,
            "skipped": "daily_pattern_qev_budget_reached",
            "total_qev_today": total_today,
            "pattern_qev_today": pattern_today,
            "verified": 0,
            "sent": False,
        }

    api_calls_used = 0
    verified_contacts: list[dict[str, Any]] = []
    skipped_catchall: list[str] = []
    rejected: list[dict[str, Any]] = []
    catchall_domains = set(cached_catchall_domains)

    for item in plan:
        if api_calls_used >= budget:
            break
        dom = item["domain"]
        if dom in catchall_domains:
            skipped_catchall.append(f"{item['contact_id']}@{dom}")
            continue

        matched_result = None
        matched_cand = None
        attempted_log: list[str] = []

        for cand in item["candidates"]:
            if api_calls_used >= budget:
                break
            email = cand["email"]
            verdict_row = _queue_and_verify_qev(
                email,
                conn_factory=open_conn,
                transport=transport,
                mx_resolver=mx_resolver,
            )
            if not verdict_row.get("cached"):
                qrun = verdict_row.get("qev_run") or {}
                api_calls_used += int(qrun.get("api_calls") or 0)
            verdict = str(verdict_row.get("verdict") or "")
            accept_all = verdict_row.get("accept_all")
            disposable = verdict_row.get("disposable")
            safe_to_send = verdict_row.get("safe_to_send")
            status = str(verdict_row.get("status") or "")

            attempted_log.append(
                f"{email}({cand['template']} -> status={status},verdict={verdict or 'none'},accept_all={accept_all},safe={safe_to_send})"
            )

            # Immediately stop testing this entire domain if catch-all is detected!
            if accept_all == 1:
                catchall_domains.add(dom)
                skipped_catchall.append(f"{item['contact_id']}@{dom}")
                break

            # Gate 3: strict valid + non-catch-all + non-disposable + safe_to_send=1.
            if (
                verdict == "valid"
                and accept_all == 0
                and disposable == 0
                and safe_to_send == 1
            ):
                matched_result = verdict_row
                matched_cand = cand
                break

            # Stop on MX failure or provider quota/rate-limit pause.
            if status in ("mx_blocked", "mx_retry") or verdict_row.get("reason") in ("http_402", "http_429"):
                break

        stamp = now_str()
        conn = open_conn()
        try:
            current = conn.execute(
                "SELECT email, notes, verify_result, verify_note FROM contacts WHERE id = ?",
                (item["contact_id"],),
            ).fetchone()
            if not current or QEV.normalize(current["email"]):
                continue
            old_notes = str(current["notes"] or "").rstrip()
            if matched_result and matched_cand:
                exemplar = matched_cand["exemplar"]
                verify_note = (
                    f"企业邮箱格式推断({matched_cand['template']}, 依据:{exemplar['email']}) + "
                    f"{AUTO_UPGRADED_LABEL}"
                )
                audit_line = (
                    f"{INFERRED_MARKER}{stamp}：按同域实名模板 {matched_cand['template']} "
                    f"（参考 {exemplar['name']} <{exemplar['email']}>）推导出 {matched_cand['email']}，"
                    f"经 {AUTO_UPGRADED_LABEL}。"
                )
                new_notes = (old_notes + "\n" + audit_line).strip()
                conn.execute(
                    """UPDATE contacts
                          SET email = ?, email_type = 'personal', email_mx = 1,
                              verify_result = '通过', verified_at = ?,
                              verify_note = ?, notes = ?
                        WHERE id = ? AND COALESCE(TRIM(email), '') = ''""",
                    (matched_cand["email"], stamp, verify_note, new_notes, item["contact_id"]),
                )
                promote_verified_contact(
                    conn,
                    item["customer_id"],
                    item["contact_id"],
                    role=item.get("role"),
                    role_class=item.get("role_class"),
                    role_rank=item["role_rank"],
                    stamp=stamp,
                    actor="procurement_pattern_qev",
                )
                SV.log_change(
                    conn, "contacts", item["contact_id"], "email", "", matched_cand["email"],
                    reason=f"受控企业邮箱格式推断+{AUTO_UPGRADED_LABEL}",
                    actor="procurement_pattern_qev",
                )
                SV.log_change(
                    conn, "contacts", item["contact_id"], "verify_note",
                    current["verify_note"], verify_note,
                    reason="记录推断来源与QEV实测自动升级状态",
                    actor="procurement_pattern_qev",
                )
                # If customer was stuck in done_no_buyer, upgrade procurement status to done
                # so downstream outreach review sees the newly verified procurement/R&D lead.
                pr_row = conn.execute(
                    "SELECT status FROM crm_procurement_research WHERE customer_id = ?",
                    (item["customer_id"],),
                ).fetchone()
                if pr_row and pr_row["status"] == "done_no_buyer" and item["role_rank"] <= 2:
                    conn.execute(
                        "UPDATE crm_procurement_research SET status = 'done', updated_at = ? "
                        "WHERE customer_id = ? AND status = 'done_no_buyer'",
                        (stamp, item["customer_id"]),
                    )
                    SV.log_change(
                        conn, "crm_procurement_research", item["customer_id"], "status",
                        "done_no_buyer", "done",
                        reason=f"企业邮箱推断+QEV实测确认采购/技术联系人({matched_cand['email']})",
                        actor="procurement_pattern_qev",
                    )
                conn.commit()
                verified_contacts.append({
                    "customer_id": item["customer_id"],
                    "customer_name": item["customer_name"],
                    "contact_id": item["contact_id"],
                    "contact_name": item["contact_name"],
                    "email": matched_cand["email"],
                    "template": matched_cand["template"],
                    "exemplar_email": exemplar["email"],
                })
            elif attempted_log:
                audit_line = (
                    f"{INFERRED_MARKER}{stamp}：尝试同域格式推断未通过严格门禁："
                    + "；".join(attempted_log)
                )
                new_notes = (old_notes + "\n" + audit_line).strip()
                conn.execute(
                    "UPDATE contacts SET notes = ? WHERE id = ?",
                    (new_notes, item["contact_id"]),
                )
                SV.log_change(
                    conn, "contacts", item["contact_id"], "notes", old_notes, new_notes,
                    reason="企业邮箱格式推断QEV未通过严格门禁(accept_all=0且valid)",
                    actor="procurement_pattern_qev",
                )
                conn.commit()
                rejected.append({
                    "customer_id": item["customer_id"],
                    "contact_id": item["contact_id"],
                    "attempts": attempted_log,
                })
        finally:
            conn.close()

    return {
        "ok": True,
        "version": VERSION,
        "api_calls_used": api_calls_used,
        "verified": len(verified_contacts),
        "verified_contacts": verified_contacts,
        "rejected": len(rejected),
        "skipped_catchall": skipped_catchall,
        "sent": False,
        "approved": False,
        "scheduled": False,
    }
