"""Unified third-party business directory, marketplace, and placeholder-email guard.

Single source of truth shared by:
- prospect_source_identity_resolver (official domain discovery)
- prospect_discovery_service (prospect platform filtering)
- lanjing_existing_remediation_service (remediation non-official host check)
- crm_contact_research_service (scraped website contact persistence)
- lanjing_initial_outreach_service (pre-approval recipient/domain safety check)
"""
from __future__ import annotations

import re
from urllib.parse import urlparse


DIRECTORY_PLATFORM_DOMAINS: frozenset[str] = frozenset({
    # Global / regional business directories & yellow pages
    "bizdirlib.com", "mingluji.com", "all.biz", "cybo.com",
    "kompass.com", "dnb.com", "dunsguide.com", "dandb.com", "hoovers.com",
    "europages.com", "europages.co.uk", "europages.de", "europages.fr",
    "europages.it", "europages.es", "europages.nl", "europages.pl",
    "yellowpages.com", "yellowpages.ca", "yellowpages.com.au", "yellowpages.co.in",
    "worldyellowpages.com", "indianyellowpages.com", "whitepages.com.au",
    "yell.com", "pagesjaunes.fr", "paginegialle.it", "gelbeseiten.de",
    "hotfrog.com", "hotfrog.co.uk", "hotfrog.in", "hotfrog.com.au", "hotfrog.de",
    "cylex.de", "cylex.us", "cylex-uk.co.uk", "cylex.fr", "cylex.it",
    "infobel.com", "infobel.pro", "tuugo.us", "tuugo.info", "tuugo.co.uk",
    "yelp.com", "manta.com", "brownbook.net", "findglocal.com",
    "bizpages.org", "enrollbusiness.com", "businesslist.ph", "businesslist.pk",
    "businesslist.my", "businesslist.co.in", "chamberofcommerce.com",
    "company-listing.org", "listcompany.org", "listofcompaniesin.com",
    "globaldatabase.com", "b2bhint.com", "creditsafe.com",
    # Company registries / credit / financial / data brokers
    "opencorporates.com", "crunchbase.com", "zoominfo.com", "emis.com",
    "zaubacorp.com", "thecompanycheck.com", "tofler.in", "thaicompanycheck.com",
    "siamdir.net", "dataforthai.com", "vnbis.com", "viet-biz.com", "cnverify.com",
    "northdata.com", "northdata.de", "firmenwissen.de", "firmenabc.at",
    "pappers.fr", "societe.com", "verif.com", "infogreffe.fr",
    "ufficiocamerale.it", "registroimprese.it", "einforma.com", "axesor.es",
    "allabolag.se", "proff.no", "krs-online.com.pl", "panoramafirm.pl",
    "moneyhouse.ch", "zefix.ch", "kvk.nl", "drimble.nl",
    "bizno.net", "nicebizinfo.com", "saramin.co.kr", "jobkorea.co.kr",
    "incruit.com", "catch.co.kr", "kedglobal.com",
    "qichacha.com", "tianyancha.com", "aiqicha.baidu.com",
    "rocketreach.co", "apollo.io", "lusha.com", "signalhire.com",
    "adapt.io", "datanyze.com", "pitchbook.com", "bloomberg.com",
    "marketscreener.com",
    # B2B marketplaces, trade/customs portals & chemical directories
    "alibaba.com", "1688.com", "made-in-china.com", "globalsources.com",
    "indiamart.com", "tradeindia.com", "exportersindia.com", "dial4trade.com",
    "justdial.com", "sulekha.com", "tradekey.com", "tradewheel.com",
    "ec21.com", "ecplaza.net", "go4worldbusiness.com", "diytrade.com",
    "ecvv.com", "bikudo.com", "tradekorea.com", "buykorea.org",
    "indotrading.com", "taiwantrade.com", "hktdc.com", "thomasnet.com",
    "wlw.de", "wer-liefert-was.de", "directindustry.com", "ensun.io",
    "avalinks.app", "indiaindustry.biz",
    "volza.com", "panjiva.com", "trademo.com", "importyeti.com",
    "importgenius.com", "eximpedia.app", "vietnamexportdata.com",
    "veritrade.info", "nbd.ltd",
    "chemicalbook.com", "lookchem.com", "chemnet.com", "guidechem.com",
    "molbase.com", "echemi.com", "chemknock.com", "chemdmart.com",
    "specialchem.com", "ulprospector.com", "knowde.com", "matweb.com",
    "chemicalregister.com", "cnchemshop.com", "traderknows.com",
    "sourcezon.com", "tracxn.com", "newpages.com.my", "s-group.io",
    # News, financial media & publishing portals
    "indiatimes.com", "timesinternet.in", "timesofindia.com",
    "moneycontrol.com", "livemint.com", "business-standard.com",
    "financialexpress.com", "hindustantimes.com", "thehindu.com",
    "ndtv.com", "businesstoday.in", "reuters.com", "forbes.com",
    "bbc.com", "bbc.co.uk", "cnn.com", "theguardian.com",
    "nytimes.com", "wsj.com", "ft.com", "economist.com", "cnbc.com",
    # Social, search, encyclopedias & dictionaries
    "linkedin.com", "facebook.com", "instagram.com", "twitter.com", "x.com",
    "youtube.com", "tiktok.com", "wikipedia.org", "britannica.com",
    "cambridge.org", "merriam-webster.com", "oxfordlearnersdictionaries.com",
    "dictionary.com", "wiktionary.org", "collinsdictionary.com",
    "google.com", "bing.com", "yahoo.com", "baidu.com",
})

DIRECTORY_HOST_MARKERS: tuple[str, ...] = (
    "bizdirlib", "mingluji", "dirlib", "bizdir",
    "yellowpages", "yellow-pages", "yellowpage",
    "business-directory", "b2b-directory", "company-directory",
    "supplier-directory", "businesslist",
    "europages", "kompass", "hotfrog", "cylex", "tuugo", "infobel",
    "economictimes", "timesinternet", "chemicalregister",
    "cnchemshop", "traderknows", "sourcezon", "newpages.com", "dictionary.",
)

PLACEHOLDER_OR_PLATFORM_EMAIL_DOMAINS: frozenset[str] = frozenset({
    "example.com", "example.org", "example.net", "company.com",
    "domain.com", "email.com", "yourdomain.com", "yoursite.com",
    "test.com", "sample.com", "placeholder.com",
    "sentry.io", "wixpress.com", "squarespace.com", "wordpress.com",
    "wordpress.org", "shopify.com", "godaddy.com", "cloudflare.com",
})

FREE_WEBMAIL_DOMAINS: frozenset[str] = frozenset({
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.jp", "yahoo.co.in",
    "yahoo.co.id", "yahoo.com.tw", "yahoo.com.hk", "yahoo.fr", "yahoo.de",
    "hotmail.com", "outlook.com", "live.com", "msn.com", "aol.com",
    "icloud.com", "me.com", "qq.com", "163.com", "126.com", "sina.com",
    "naver.com", "daum.net", "hanmail.net", "rediffmail.com", "mail.ru",
    "yandex.ru", "gmx.de", "gmx.net", "web.de", "libero.it", "virgilio.it",
    "orange.fr", "wanadoo.fr", "free.fr", "proton.me", "protonmail.com",
    "zoho.com", "zohomail.com",
})

_DIRECTORY_PATH_RE = re.compile(
    r"/(?:node/\d+|company(?:/|$)|companies(?:/|$)|business(?:/|$)|businesses(?:/|$)|"
    r"firm(?:/|$)|firms(?:/|$)|supplier(?:/|$)|suppliers(?:/|$)|profile(?:/|$)|"
    r"profiles(?:/|$)|listing(?:/|$)|listings(?:/|$)|directory(?:/|$)|"
    r"yp(?:/|$)|biz(?:/|$)|organization(?:/|$)|entity(?:/|$)|"
    r"awards(?:/|$)|stocks?(?:/|$)|markets?(?:/|$)|dictionary(?:/|$)|"
    r"horoscope(?:/|$)|news(?:/|$)|articles?(?:/|$))",
    re.I,
)

# Multi-country numeric/prefix directory subdomains such as 4427-my.all.biz
_NUMERIC_DIR_SUBDOMAIN_RE = re.compile(r"^\d{3,}-[a-z]{2}\.", re.I)

_DIRECTORY_CONTENT_SIGNALS: tuple[re.Pattern, ...] = (
    re.compile(r"\bbusiness\s+directory\b", re.I),
    re.compile(r"\bcompany\s+directory\b", re.I),
    re.compile(r"\bclaim\s+this\s+(?:business|company|listing|page)\b", re.I),
    re.compile(r"\badd\s+your\s+(?:business|company|listing)\b", re.I),
    re.compile(r"\breport\s+(?:this\s+listing|incorrect\s+data|data\s+error)\b", re.I),
    re.compile(r"\bsimilar\s+(?:companies|businesses)\s+(?:nearby|in)\b", re.I),
    re.compile(r"\bbizdirlib\b", re.I),
    re.compile(r"名录集|企业名录|黄页查询"),
    re.compile(r"\b(?:yellow\s*pages|b2b\s+marketplace|supplier\s+directory)\b", re.I),
)

_MEDIA_NEWS_CONTENT_SIGNALS: tuple[re.Pattern, ...] = (
    re.compile(r"\bbreaking\s+news\b", re.I),
    re.compile(r"\blatest\s+(?:business\s+)?news\b", re.I),
    re.compile(r"\bstock\s+market\s+(?:live|today|news)\b", re.I),
    re.compile(r"\b(?:daily\s+)?horoscope\b", re.I),
    re.compile(r"\bproduct\s+of\s+the\s+year\s+awards\b", re.I),
    re.compile(r"\b(?:e-?paper|epaper|subscribe\s+to\s+(?:et|news|prime))\b", re.I),
)

_ASSOCIATION_CONTENT_SIGNALS: tuple[re.Pattern, ...] = (
    re.compile(r"\basociaci[oó]n\s+(?:colombiana|nacional|de\s+industriales|empresarial)\b", re.I),
    re.compile(r"\b(?:trade|industry|manufacturers'?)\s+association\b", re.I),
    re.compile(r"\bchamber\s+of\s+commerce\b", re.I),
    re.compile(r"\b(?:member\s+directory|directorio\s+de\s+afiliados|nuestros\s+afiliados)\b", re.I),
)

_COMPANY_IS_ASSOCIATION_RE = re.compile(
    r"\b(?:association|asociaci[oó]n|chamber|federation|institute|instituto|"
    r"council|guild|society|foundation|consortium|alliance)\b|协会|商会|联合会|研究院",
    re.I,
)

_PLACEHOLDER_COMPANY_RE = re.compile(
    r"^(?:\[.*\]|no\s+company(?:\s+written)?|unknown|n/?a|none|null|tbd|unnamed|"
    r"未填写|无公司名|未知|待补充|[\d.,\s\-_/]+)$",
    re.I,
)

_NONCOMMERCIAL_EMAIL_LOCAL_RE = re.compile(
    r"^(?:notificaciones[-_.]?judiciales|judiciales|juridico|grievance(?:cell)?|"
    r"complaints?|ombudsman|ethics|whistleblow(?:er|ing)?|privacy|dpo|gdpr|"
    r"legal|compliance|abuse|postmaster|webmaster|hostmaster|"
    r"noreply|no-reply|donotreply|do-not-reply|mailer-daemon|unsubscribe|"
    r"investors?|investorrelations|ir|etawards|awards?|press|media|"
    r"editorial|editor|newsroom|recruit(?:ment|ing)?|careers?|jobs?|hr|humanresources)"
    r"(?:[._-].*)?$",
    re.I,
)

_GENERIC_NAME_TOKENS: frozenset[str] = frozenset({
    "co", "ltd", "limited", "inc", "corp", "corporation", "llc", "pvt", "private",
    "gmbh", "kg", "spa", "srl", "sas", "sa", "sdn", "bhd", "plc", "bv", "nv", "ag",
    "jsc", "pt", "cv", "tbk", "group", "holding", "holdings", "international",
    "global", "company", "industries", "industry", "industrial", "enterprise",
    "enterprises", "trading", "trade", "import", "export", "plastics", "plastic",
    "polymer", "polymers", "chemical", "chemicals", "masterbatch", "masterbatches",
    "rubber", "compound", "compounds", "materials", "material", "packaging",
    "color", "colour", "colors", "colours", "tech", "technology", "technologies",
    "solutions", "products", "manufacturing", "mfg", "the", "and", "of", "for",
})

_TWO_LEVEL_SUFFIXES: frozenset[str] = frozenset({
    "co.uk", "co.kr", "co.jp", "co.in", "co.th", "co.id", "co.za", "co.nz", "co.il",
    "com.cn", "com.tw", "com.hk", "com.sg", "com.my", "com.vn", "com.tr", "com.br",
    "com.mx", "com.au", "com.ar", "com.co", "com.pe", "com.pk", "com.ph", "com.eg",
    "com.sa", "com.ua", "com.pl", "com.do", "org.uk", "net.au", "ne.jp", "or.jp",
})


def extract_host(value: str | None) -> str:
    raw = str(value or "").strip().lower()
    if not raw:
        return ""
    if "@" in raw and "://" not in raw:
        raw = raw.rpartition("@")[2]
    if "://" not in raw:
        raw = "https://" + raw
    try:
        host = (urlparse(raw).hostname or "").strip().lower().rstrip(".")
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def registrable_domain(value: str | None) -> str:
    host = extract_host(value)
    if not host:
        return ""
    parts = [p for p in host.split(".") if p]
    if len(parts) < 2:
        return host
    tail2 = ".".join(parts[-2:])
    if tail2 in _TWO_LEVEL_SUFFIXES and len(parts) >= 3:
        return ".".join(parts[-3:])
    return tail2


def domain_stem(value: str | None) -> str:
    reg = registrable_domain(value)
    if not reg:
        return ""
    return re.sub(r"[^a-z0-9]", "", reg.split(".", 1)[0].lower())


def is_directory_or_platform_host(value: str | None) -> bool:
    host = extract_host(value)
    if not host:
        return False
    if host in DIRECTORY_PLATFORM_DOMAINS:
        return True
    if any(host.endswith("." + d) for d in DIRECTORY_PLATFORM_DOMAINS):
        return True
    if any(marker in host for marker in DIRECTORY_HOST_MARKERS):
        return True
    if _NUMERIC_DIR_SUBDOMAIN_RE.match(host):
        return True
    return False


def is_directory_or_placeholder_email(email: str | None, *, company_domain: str | None = None) -> bool:
    addr = str(email or "").strip().lower()
    if "@" not in addr:
        return False
    host = extract_host(addr)
    if not host:
        return True
    # Legitimate SME buyers often publish free webmail addresses (e.g. @yahoo.com,
    # @gmail.com) on their own websites; keep yahoo.com blocked as a company
    # website host, but never misclassify webmail recipients as directory portals.
    if host in FREE_WEBMAIL_DOMAINS:
        return False
    comp_host = extract_host(company_domain) if company_domain else ""
    # Only flag literal placeholder domains (example.com, company.com, etc.)
    # by exact host match when they differ from the customer's own domain.
    if host in PLACEHOLDER_OR_PLATFORM_EMAIL_DOMAINS and host != comp_host:
        return True
    return is_directory_or_platform_host(host)


def is_directory_url_path(url: str | None) -> bool:
    try:
        path = (urlparse(str(url or "")).path or "").lower()
    except ValueError:
        return False
    return bool(_DIRECTORY_PATH_RE.search(path))


def is_placeholder_company_name(name: str | None) -> bool:
    raw = " ".join(str(name or "").split()).strip()
    if not raw or len(raw) < 2:
        return True
    return bool(_PLACEHOLDER_COMPANY_RE.fullmatch(raw))


def is_noncommercial_or_malformed_email(email: str | None) -> bool:
    addr = str(email or "").strip().lower()
    if not addr or "@" not in addr:
        return True
    local, _, domain = addr.partition("@")
    if not local or not domain or "." not in domain:
        return True
    if local.startswith(".") or local.endswith(".") or ".." in local:
        return True
    if domain.startswith(".") or domain.endswith(".") or ".." in domain:
        return True
    return bool(_NONCOMMERCIAL_EMAIL_LOCAL_RE.match(local))


def is_org_domain_for_commercial_company(host: str | None, company_name: str | None = None) -> bool:
    """Reject .org/.gov/.edu as official site for an ordinary commercial company
    unless the domain brand itself matches or the company name is an organization."""
    norm = extract_host(host)
    if not norm:
        return False
    if not norm.endswith((".org", ".gov", ".edu")) and ".org." not in norm and ".gov." not in norm and ".edu." not in norm:
        return False
    if company_name and _COMPANY_IS_ASSOCIATION_RE.search(str(company_name)):
        return False
    return True


def is_directory_page_content(
    url: str | None,
    title: str | None = "",
    text: str | None = "",
    emails: list[str] | None = None,
    company_name: str | None = None,
) -> str | None:
    """Detect whether a fetched candidate page is a third-party directory, media portal, or trade association."""
    host = extract_host(url)
    if is_directory_or_platform_host(host):
        return "known_directory_or_platform_host"
    for mail in emails or ():
        if is_directory_or_placeholder_email(mail):
            mail_host = extract_host(mail)
            if is_directory_or_platform_host(mail_host):
                return f"directory_operator_email_on_page:{mail_host}"
    sample = f"{title or ''}\n{str(text or '')[:16000]}"
    hits = [pat.pattern for pat in _DIRECTORY_CONTENT_SIGNALS if pat.search(sample)]
    if len(hits) >= 2:
        return "directory_page_content_signals"
    if len(hits) == 1 and is_directory_url_path(url):
        return "directory_path_and_content_signal"
    media_hits = [pat.pattern for pat in _MEDIA_NEWS_CONTENT_SIGNALS if pat.search(sample)]
    if len(media_hits) >= 2:
        return "media_or_news_portal_signals"
    if company_name and not _COMPANY_IS_ASSOCIATION_RE.search(str(company_name)):
        assoc_hits = [pat.pattern for pat in _ASSOCIATION_CONTENT_SIGNALS if pat.search(sample)]
        if len(assoc_hits) >= 2 or (len(assoc_hits) == 1 and is_org_domain_for_commercial_company(host, company_name)):
            return "third_party_trade_association_signals"
    return None


def email_domain_related_to_company(
    email: str | None,
    company_domain: str | None,
    company_name: str | None = None,
    *,
    allow_free_webmail: bool = True,
) -> bool:
    """Verify a scraped official-website email plausibly belongs to this company.

    Rejects unrelated third-party footer emails (e.g. hkg@mingluji.com on
    kor.bizdirlib.com, or web-agency footer emails) while preserving legitimate
    corporate aliases/group domains (e.g. yapraksanmasterbatch.com ->
    info@yapraksan.com, kundkundpolymers.com / SCJ Group -> darpan@scjgroup.net).
    """
    addr = str(email or "").strip().lower()
    if "@" not in addr:
        return False
    if is_directory_or_placeholder_email(addr, company_domain=company_domain):
        return False
    mail_host = extract_host(addr)
    if not mail_host:
        return False
    if allow_free_webmail and mail_host in FREE_WEBMAIL_DOMAINS:
        return True
    comp_host = extract_host(company_domain)
    if comp_host:
        if (
            mail_host == comp_host
            or mail_host.endswith("." + comp_host)
            or comp_host.endswith("." + mail_host)
        ):
            return True
        if registrable_domain(mail_host) == registrable_domain(comp_host):
            return True
    mail_stem = domain_stem(mail_host)
    comp_stem = domain_stem(comp_host) if comp_host else ""
    if mail_stem and comp_stem:
        if len(mail_stem) >= 4 and len(comp_stem) >= 4:
            if mail_stem in comp_stem or comp_stem in mail_stem:
                return True
        # Shared distinctive prefix (e.g. petromall / 3rpolymers / yapraksan)
        if len(mail_stem) >= 5 and len(comp_stem) >= 5 and mail_stem[:5] == comp_stem[:5]:
            return True
    if company_name and mail_stem and len(mail_stem) >= 4:
        name_compact = re.sub(r"[^a-z0-9]", "", str(company_name).lower())
        if mail_stem in name_compact:
            return True
        tokens = [
            t for t in re.findall(r"[a-z0-9]+", str(company_name).lower())
            if len(t) >= 4 and t not in _GENERIC_NAME_TOKENS
        ]
        if any(tok in mail_stem or mail_stem in tok for tok in tokens):
            return True
        # Two consecutive tokens (e.g. "SCJ Group" -> "scjgroup")
        all_tokens = re.findall(r"[a-z0-9]+", str(company_name).lower())
        for a, b in zip(all_tokens, all_tokens[1:]):
            joined = a + b
            if len(joined) >= 5 and (joined in mail_stem or mail_stem in joined):
                return True
    return False
