"""Bounded company identity -> official website resolver.

Used by the intake research worker and source-compatibility audits. Search
results are candidate hints only; the caller's first-party proof gates remain
authoritative. No messages or customer state changes live here.
"""
from __future__ import annotations

import http.client
import ipaddress
import re
import socket
import ssl
from html import unescape
from urllib.parse import urljoin, urlparse, urlsplit, urlunsplit

import prospect_discovery_service as PDS
import prospect_source_lifecycle_v3 as LIFE
import prospect_public_source_crawler as PSC
import prospect_web_search as PWS
import prospect_website_research as PWR
import lanjing_official_geo_evidence as GEO
import third_party_directory_policy as DIR_POLICY

MAX_IDENTITIES_PER_SOURCE = 5
MAX_SEARCH_QUERIES_PER_IDENTITY = 2
MAX_SEARCH_RESULTS_PER_IDENTITY = 5
MAX_SITE_CHECKS_PER_IDENTITY = 2
MAX_WEBSITE_PAGES = 2
MAX_SOURCE_FETCH_ATTEMPTS = 2
MAX_EVIDENCE_SOURCE_BYTES = 350_000
MAX_EVIDENCE_REDIRECTS = 2

_LEGAL_OR_INDUSTRY_RE = re.compile(
    r"(?i)(?:\b(?:co\.?\s*,?\s*ltd\.?|company|corp(?:oration)?|inc\.?|"
    r"ltd\.?|limited|llc|pvt\.?|private|gmbh|jsc|plc|group|industr(?:y|ies)|"
    r"enterprise|polymer|polymers|plastic|plastics|masterbatch|chemical|chemicals|"
    r"rubber|packaging|material|materials|resin|resins|additive|additives|"
    r"colour|color|compound|compounds|cable|wire)\b|บจก\.|หจก\.)"
)
_BAD_NAME_RE = re.compile(
    r"(?i)\b(?:membership|member directory|ordinary member|home|contact|about|"
    r"visitor|exhibitor list|exhibitor showcase|company name|country/region|"
    r"privacy|policy|copyright|newsletter|advertise|add your company|directory|"
    r"publication|tariff|register|registration|terms?|quick links?|exhibition|"
    r"organised|organized|organizer|event|conference)\b"
)
_GENERIC_EXACT_NAMES = {
    "plastic", "plastics", "plastic engineering", "plastic price", "plastic events",
    "plastic jobs", "plastic news", "plastic classifieds", "products", "products directory",
    "business solutions", "e-plastic shop", "e-plastic newsletter", "membership",
    "company", "company name", "country region", "plastic sandesh",
}
_LEGAL_TOKENS = {
    "co","company","ltd","limited","llc","pvt","private","inc","corp","corporation",
    "gmbh","jsc","plc","group","holdings","holding","sa","the","and","of",
}
_GENERIC_TOKENS = {
    "plastic","plastics","polymer","polymers","rubber","chemical","chemicals",
    "industry","industries","industrial","packaging","material","materials",
    "masterbatch","resin","resins","additive","additives","colour","color",
    "compound","compounds","cable","wire","international","global",
    "expo","exhibition","fair","trade","trading","news","media","times",
    "awards","directory","shop","portal",
}
_COUNTRY_TOKENS = {
    "india","indian","vietnam","vietnamese","thai","thailand","china","chinese",
    "korea","korean","singapore","malaysia","indonesia",
}

_KNOWN_DIRECTORY_HOSTS = set(DIR_POLICY.DIRECTORY_PLATFORM_DOMAINS)


def _clean_name(raw: str) -> str:
    text = " ".join(str(raw or "").split()).strip(" -|,;:")
    text = re.sub(r"(?i)^Ad(?:\s*[-–—>]+|\s+)", "", text)
    text = re.sub(r"(?i)\s+ORDINARY\s+MEMBER\s*$", "", text)
    text = re.sub(r"\s+-\s+\([^)]{2,50}\)\s*$", "", text)
    text = re.sub(r"(?i)^Country/Region\s*:\s*[^A-Z]{0,40}", "", text)
    return " ".join(text.split()).strip(" -|,;:>")[:180]


def _plausible_name(name: str) -> bool:
    if not name or len(name) < 3 or len(name) > 180:
        return False
    low = name.lower()
    if _BAD_NAME_RE.search(name) or low in _GENERIC_EXACT_NAMES:
        return False
    if low.startswith(("http://", "https://", "www.")):
        return False
    if len(name.split()) > 18:
        return False
    return bool(_LEGAL_OR_INDUSTRY_RE.search(name))


def _identity_priority(
    name: str, method: str, order: int, source_type: str,
) -> tuple[int, int]:
    low = name.lower()
    score = {"internal_link_label": 4, "public_embedded_data": 3, "public_list_text": 2}.get(method, 1)
    # Association membership already establishes industry context. Preserve
    # source order instead of biasing toward generic words like "rubber".
    if source_type != "association":
        for token in (
            "additive", "masterbatch", "polymer", "plastic", "compound", "chemical",
            "material", "resin", "colour", "color", "rubber", "packaging", "cable",
        ):
            if token in low:
                score += 2
    if re.search(r"(?i)\b(?:ltd\.?|limited|pvt\.?|private|company|corporation|corp\.?|jsc|gmbh)\b", name):
        score += 2
    for token in ("machinery", "machine", "equipment", "engineering", "automation", "tool", "tools", "printing"):
        if token in low:
            score -= 3
    return score, -order


def extract_company_identities(
    html: str, *, source_url: str, source_type: str, limit: int = MAX_IDENTITIES_PER_SOURCE,
    full_pool: bool = False,
) -> list[dict]:
    cap = max(1, min(int(limit), MAX_IDENTITIES_PER_SOURCE))
    pool: list[dict] = []
    seen: set[str] = set()
    scan_cap = 60
    order = 0

    def add(raw_name: str, profile_url: str | None, method: str) -> None:
        nonlocal order
        if len(pool) >= scan_cap:
            return
        name = _clean_name(raw_name)
        key = re.sub(r"[^\w\u0E00-\u0E7F]+", "", name.lower(), flags=re.UNICODE)
        if not _plausible_name(name) or not key or key in seen:
            return
        quality = PDS.company_identity_quality(name, None)
        if quality.get("platform_signal"):
            return
        seen.add(key)
        pool.append({
            "company_name": name,
            "profile_url": profile_url,
            "source_url": source_url,
            "source_type": source_type,
            "extraction_method": method,
            "identity_priority": _identity_priority(name, method, order, source_type)[0],
            "_order": order,
        })
        order += 1

    for url, label in PSC._anchors(html, source_url):
        if len(pool) >= scan_cap:
            break
        if not PSC._same_site(url, source_url):
            continue
        clean_url = urlparse(url)._replace(fragment="").geturl()
        profile_score = PSC._profile_score(clean_url, label, source_url)
        if profile_score >= 3:
            add(label, clean_url, "internal_link_label")
        elif (
            clean_url.rstrip("/") == source_url.rstrip("/")
            and _LEGAL_OR_INDUSTRY_RE.search(label or "")
        ):
            add(label, None, "public_list_text")

    if len(pool) < scan_cap:
        for match in re.finditer(
            r'["\']name["\']\s*:\s*["\']([^"\']{3,180})["\']'
            r'(?=\s*,\s*["\'](?:stand|booth|country)["\'])',
            html or "", re.I,
        ):
            if len(pool) >= scan_cap:
                break
            add(unescape(match.group(1)), None, "public_embedded_data")

    if len(pool) < scan_cap:
        tag_re = re.compile(
            r"<(?:td|th|h[2-6]|li|p|span)\b[^>]*>(.*?)</(?:td|th|h[2-6]|li|p|span)>",
            re.I | re.S,
        )
        for match in tag_re.finditer(html or ""):
            if len(pool) >= scan_cap:
                break
            text = PSC._text(match.group(1))
            if 3 <= len(text) <= 180:
                m = re.search(
                    r"(?i)([A-Z0-9&().'’/\- ]{3,150}?(?:CO\.?\s*,?\s*LTD\.?|"
                    r"LTD\.?|LIMITED|COMPANY|CORPORATION|CORP\.?|PVT\.?\s*LTD\.?|"
                    r"JSC|GMBH))\b", text,
                )
                add(m.group(1) if m else text, None, "public_list_text")

    pool.sort(key=lambda row: (-int(row["identity_priority"]), int(row["_order"])))
    out = []
    for row in (pool if full_pool else pool[:cap]):
        clean = dict(row)
        clean.pop("_order", None)
        out.append(clean)
    return out


def _latin_fold(value: str) -> str:
    """Search-time Vietnamese/Latin accent fold; never alter stored legal names.

    Unicode NFKD removes combining marks but does not convert Vietnamese đ.
    Use this only for candidate discovery and first-party identity matching,
    never as proof of a purchase, contact role or legal registration.
    """
    import unicodedata
    raw=str(value or "").replace("Đ","D").replace("đ","d")
    return "".join(
        char for char in unicodedata.normalize("NFKD",raw)
        if unicodedata.category(char)!="Mn"
    ).lower()


def _ascii_tokens(name: str) -> list[str]:
    tokens = re.findall(r"[a-z0-9]+", _latin_fold(name))
    return [
        t for t in tokens
        if len(t) >= 3 and t not in _LEGAL_TOKENS
        and t not in _GENERIC_TOKENS and t not in _COUNTRY_TOKENS
    ]


def _compact(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", _latin_fold(value))


def _name_evidence(company_name: str, text: str) -> tuple[bool, float]:
    tokens = _ascii_tokens(company_name)
    sample = _latin_fold(text)
    compact_name = _compact(company_name)
    compact_sample = _compact(sample[:4000])
    if compact_name and len(compact_name) >= 6 and compact_name in compact_sample:
        return True, 1.0
    if not tokens:
        # Thai/non-Latin: exact visible source name in result/title/homepage.
        raw = " ".join(_latin_fold(company_name).split())
        return (bool(raw and raw in sample), 1.0 if raw and raw in sample else 0.0)
    unique=set(tokens)
    hits=sum(1 for token in unique
             if re.search(r"(?<![a-z0-9])"+re.escape(token)+r"(?![a-z0-9])",sample))
    ratio=hits/max(1,len(unique))
    if ratio >= 0.6 and hits >= 1:
        return True,ratio
    # Official search titles often display the corporate domain instead of
    # spaced words ("About us - jumeinewmaterial.com"). Allow two consecutive
    # substantive legal-name tokens in that compact name, for CANDIDACY only.
    compact=_compact(sample[:4000])
    for a,b in zip(tokens,tokens[1:]):
        joined=a+b
        if len(joined)>=6 and joined in compact:
            return True,max(ratio,2/max(1,len(unique)))
    return False,ratio


def _homepage_name_evidence(company_name: str, text: str) -> tuple[bool, float]:
    """Stronger first-party identity check than search-title token hints.

    A single shared brand token (e.g. "Acme") cannot identify a legal entity
    when the submitted name is "Acme Polymer Ltd". Prefer the complete legal
    name, otherwise require at least two name-core tokens on the fetched site.
    """
    raw_name=" ".join(_latin_fold(company_name).split())
    sample=_latin_fold(str(text or "")[:12000])
    compact_name=_compact(company_name)
    compact_sample=_compact(sample)
    if compact_name and len(compact_name)>=6 and compact_name in compact_sample:
        return True,1.0
    tokens=[
        token for token in re.findall(r"[a-z0-9]+",raw_name)
        if len(token)>=2 and token not in _LEGAL_TOKENS
        and token not in _COUNTRY_TOKENS
    ]
    unique=list(dict.fromkeys(tokens))
    if not unique:
        raw=" ".join(_latin_fold(company_name).split())
        return (bool(raw and raw in sample),
                1.0 if raw and raw in sample else 0.0)
    # Short legal names sometimes consist of a country word plus ONE
    # distinctive brand token: "Korea PTG Co., Ltd.". Excluding "Korea"
    # leaves only "PTG", which the two-token rule incorrectly rejected.
    # Require the COUNTRY+BRAND phrase together on the fetched first-party
    # page, not the generic country or the brand alone. Do not treat a search
    # title/snippet as first-party proof; country-entity conflict veto runs
    # separately after a fetched match.
    if len(unique)==1:
        legal_bits=re.findall(r"[a-z0-9]+",raw_name)
        brand=unique[0]
        if len(brand)>=3:
            for index,word in enumerate(legal_bits):
                if word!=brand or index==0:
                    continue
                prefix=legal_bits[index-1]
                if prefix not in _COUNTRY_TOKENS:
                    continue
                phrase=re.compile(
                    r"(?<![a-z0-9])"+re.escape(prefix)+
                    r"[\s\W]{1,6}"+re.escape(brand)+r"(?![a-z0-9])",re.I)
                if phrase.search(sample):
                    return True,1.0
    if len(unique)<2:
        return False,0.0
    hits=sum(
        1 for token in unique
        if re.search(r"(?<![a-z0-9])"+re.escape(token)+r"(?![a-z0-9])",sample)
    )
    ratio=hits/max(1,len(unique))
    return hits>=2 and ratio>=0.6,ratio


def _domain_brand_evidence(company_name: str, domain: str) -> bool:
    stem = _compact((domain or "").split(".", 1)[0])
    if len(stem) < 3:
        return False
    tokens = _ascii_tokens(company_name)
    if any(len(token) >= 4 and len(stem)>=4 and token in stem for token in tokens):
        return True
    compact_tokens = "".join(tokens[:3])
    if len(compact_tokens) >= 5 and (compact_tokens in stem or stem in compact_tokens):
        return True
    # A local SME may use the initials of its 3+ distinctive name tokens
    # instead of a long spelling (e.g. a fictional "Bao Lan Kim Trading"
    # using blk.tld). This is only enough to FETCH the candidate. The
    # company's visible first-party homepage must independently identify it.
    brand=[
        x for x in tokens if x not in {"trading","services","service",
                                        "export","import","imports","exports"}
    ]
    acronym="".join(x[0] for x in brand[:6])
    return bool(3 <= len(acronym) <= 6 and stem==acronym)


_GENERIC_REFERENCE_HOSTS={
    "wikipedia.org","britannica.com","bing.com","google.com",
    "search.yahoo.com",
}


def _candidate_url_ok(url: str, source_url: str, title: str) -> bool:
    if not PSC._is_public_http(url):
        return False
    if PSC._same_site(url, source_url):
        return False
    if PSC._utility_external(url) or PSC._platform_external(url, title):
        return False
    host = PSC._host(url)
    if host in _GENERIC_REFERENCE_HOSTS or any(
            host.endswith("."+generic)
            for generic in _GENERIC_REFERENCE_HOSTS):
        return False
    if DIR_POLICY.is_directory_or_platform_host(host):
        return False
    if host in _KNOWN_DIRECTORY_HOSTS or any(
        host.endswith("." + blocked) for blocked in _KNOWN_DIRECTORY_HOSTS
    ):
        return False
    if not host or PDS.company_identity_quality(title or host, host).get("platform_signal"):
        return False
    path = (urlparse(url).path or "").lower()
    if re.search(r"/(?:news|article|articles|blog|press|directory|listing|search|awards|stocks?|markets?|dictionary|horoscope|node/\d+)(?:/|$)", path):
        return False
    return True

R_URL_LABEL = re.compile(r"(?i)^(?:https?://)?(?:www\.)?[a-z0-9.-]+\.[a-z]{2,}(?:/.*)?$")


def _profile_website_candidates(html: str, *, profile_url: str, source_url: str, company_name: str = "") -> list[str]:
    candidates: list[str] = []
    text = PSC._text(html)
    for match in re.finditer(
        r"(?i)\bWebsite\s*:?\s*((?:https?://|www\.)[a-z0-9.-]+\.[a-z]{2,}(?:/[^\s,;|<>{}]*)?)",
        text,
    ):
        candidates.append(match.group(1))
    for url, label in PSC._anchors(html, profile_url):
        low = (label or "").strip().lower()
        company_link = _homepage_name_evidence(company_name,label or "")[0] if company_name else False
        if (
            not PSC._same_site(url, source_url)
            and (
                low in {"website", "official website", "web site", "homepage"}
                or "website" in low
                or R_URL_LABEL.match(low)
                or company_link
            )
        ):
            candidates.append(url)
    out: list[str] = []
    seen: set[str] = set()
    for raw in candidates:
        url = str(raw or "").strip()
        if url.lower().startswith("www."):
            url = "https://" + url
        url = re.sub(r"\s+", "", url)
        if not _candidate_url_ok(url, source_url, ""):
            continue
        root = PSC._root(url)
        if root not in seen:
            seen.add(root)
            out.append(root)
    return out


def _double_doh_card_public_ips(host: str, *, allow_geodns_union: bool = False) -> list[str]:
    """Pin only globally routable IPv4 addresses verified by TWO public DoH resolvers.

    Used solely when the OS DNS returned exclusively RFC2544 Fake-IP TUN
    placeholders (198.18/15). Both HTTPS responses must identify the exact
    requested FQDN and contain ONLY globally routable IPv4 A addresses.
    When `allow_geodns_union=True` and CDN GeoDNS returns disjoint global edge
    PoPs to Google vs Cloudflare DoH, return the verified global union (TLS SNI
    hostname verification still enforces exact domain authenticity).
    """
    import httpx
    answers=[]
    for endpoint in ("https://dns.google/resolve",
                     "https://cloudflare-dns.com/dns-query"):
        try:
            with httpx.Client(timeout=httpx.Timeout(4.0,connect=3.0),
                              follow_redirects=False) as client:
                response=client.get(endpoint,
                    params={"name":host,"type":"A"},
                    headers={"accept":"application/dns-json"})
                response.raise_for_status()
                payload=response.json()
        except (httpx.HTTPError,ValueError,TypeError) as exc:
            raise ValueError("evidence_fakeip_doh_unavailable") from exc
        if (not isinstance(payload,dict) or payload.get("Status")!=0
            or not isinstance(payload.get("Question"),list)
            or not any(
                str(q.get("name") or "").strip().rstrip(".").lower()==host.lower()
                for q in payload["Question"] if isinstance(q,dict))):
            raise ValueError("evidence_fakeip_doh_question_mismatch")
        ips=set()
        try:
            for row in payload.get("Answer") or []:
                if not isinstance(row,dict) or row.get("type")!=1:continue
                ip=ipaddress.ip_address(row["data"])
                if not isinstance(ip,ipaddress.IPv4Address) or not ip.is_global:
                    raise ValueError("non_global_answer")
                ips.add(str(ip))
        except (ValueError,KeyError,TypeError) as exc:
            raise ValueError("evidence_fakeip_doh_non_public_answer") from exc
        if not ips:
            raise ValueError("evidence_fakeip_doh_no_public_a")
        answers.append(ips)
    common=answers[0].intersection(answers[1])
    if common:
        return sorted(common)
    if allow_geodns_union:
        return sorted(answers[0].union(answers[1]))[:4]
    raise ValueError("evidence_fakeip_doh_no_agreed_public_address")


def _safe_fetch_evidence_page(
        url: str, *, allow_verified_card_fakeip: bool = False) -> str:
    """Fetch an Agent-supplied HTTPS evidence page without proxy or SSRF hops.

    DNS is resolved once, every returned address must be globally routable,
    and the socket is pinned to one of those addresses while TLS SNI and Host
    continue to use the original hostname. Redirects are revalidated and
    HTTPS-only. This is deliberately limited to small HTML evidence pages.
    """
    current=str(url or "").strip()
    original_card_host=PSC._host(current) if allow_verified_card_fakeip else None
    for redirect_no in range(MAX_EVIDENCE_REDIRECTS+1):
        parsed=urlsplit(current)
        host=str(parsed.hostname or "").lower().rstrip(".")
        if (len(current)>1024 or parsed.scheme!="https" or not host
                or parsed.username or parsed.password or parsed.port not in (None,443)
                or not PSC._is_public_http(current)):
            raise ValueError("evidence_url_not_public_https")
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            raise ValueError("evidence_ip_literal_rejected")
        infos=socket.getaddrinfo(host,443,type=socket.SOCK_STREAM)
        addresses=[]
        resolved=[ipaddress.ip_address(item[4][0]) for item in infos]
        if all(ip.is_global for ip in resolved):
            addresses=[item[4] for item in infos]
        elif (allow_verified_card_fakeip and resolved
              and all(ip in ipaddress.ip_network("198.18.0.0/15")
                      for ip in resolved)):
            addresses=[(ip,443) for ip in _double_doh_card_public_ips(host)]
        else:
            raise ValueError("evidence_dns_resolved_non_public_address")
        if not addresses:
            raise ValueError("evidence_dns_no_addresses")

        class _PinnedHTTPSConnection(http.client.HTTPSConnection):
            def __init__(self, hostname, address):
                self._pinned_address=address
                super().__init__(hostname,port=443,timeout=6.0,
                                 context=ssl.create_default_context())
            def connect(self):
                raw=socket.create_connection(self._pinned_address,self.timeout)
                self.sock=self._context.wrap_socket(raw,server_hostname=self.host)

        connection=_PinnedHTTPSConnection(host,addresses[0])
        try:
            path=urlunsplit(("","",parsed.path or "/",parsed.query,""))
            connection.request(
                "GET",path,
                headers={"User-Agent":"Mozilla/5.0 (compatible; LanjingCRMIntakeEvidence/1.0)",
                         "Accept":"text/html,application/xhtml+xml",
                         "Accept-Encoding":"identity","Connection":"close"},
            )
            response=connection.getresponse()
            if response.status in (301,302,303,307,308):
                location=response.getheader("Location")
                if not location or redirect_no>=MAX_EVIDENCE_REDIRECTS:
                    raise ValueError("evidence_redirect_limit_or_missing_location")
                target=urljoin(current,location)
                if urlsplit(target).scheme!="https":
                    raise ValueError("evidence_https_downgrade_rejected")
                if (original_card_host
                        and PSC._host(target)!=original_card_host):
                    raise ValueError("evidence_card_offsite_redirect_rejected")
                current=target
                continue
            if response.status!=200:
                raise ValueError(f"evidence_http_status_{response.status}")
            content_type=(response.getheader("Content-Type") or "").lower()
            if content_type and not any(x in content_type for x in
                                        ("text/html","application/xhtml+xml")):
                raise ValueError("evidence_non_html_content")
            declared=response.getheader("Content-Length")
            if declared and declared.isdigit() and int(declared)>MAX_EVIDENCE_SOURCE_BYTES:
                raise ValueError("evidence_page_too_large")
            body=response.read(MAX_EVIDENCE_SOURCE_BYTES+1)
            if len(body)>MAX_EVIDENCE_SOURCE_BYTES:
                raise ValueError("evidence_page_too_large")
            charset_match=re.search(r"charset\s*=\s*[\"']?([a-zA-Z0-9._-]+)",content_type)
            encodings=([charset_match.group(1)] if charset_match else [])+[
                "utf-8-sig","utf-8","gb18030","cp1252"]
            for encoding in encodings:
                try:
                    return body.decode(encoding)
                except (LookupError,UnicodeDecodeError):
                    continue
            return body.decode("utf-8","replace")
        finally:
            connection.close()
    raise ValueError("evidence_redirect_limit")


def _resolve_profile_websites(identity: dict, *, profile_fetcher=None,
                              evidence_fetcher=None) -> tuple[list[dict],list[dict]]:
    company_name=str(identity.get("company_name") or "").strip()
    source_specs=[]
    # Only the upstream intake researcher may supply this key, after linking
    # an exact printed historic business-card email to the CRM customer.
    # Treat its HTTPS root as an UNVERIFIED candidate; reuse strict
    # DNS-pinned public-address checks and independently fetch first-party
    # site HTML before returning any verified company identity.
    card_site=str(identity.get("card_email_domain_candidate_url") or "").strip()
    if card_site:
        card_fetch=(evidence_fetcher or
            (lambda url:_safe_fetch_evidence_page(
                url,allow_verified_card_fakeip=True)))
        source_specs.append((card_site,card_fetch,
                             "original_card_email_domain"))
    profile_url=str(identity.get("profile_url") or "").strip()
    if profile_url:
        source_specs.append((profile_url,profile_fetcher or PSC._fetch,"source_profile"))
    evidence_urls=identity.get("evidence_urls")
    if isinstance(evidence_urls,list):
        for raw in evidence_urls:
            url=str(raw or "").strip()
            if not url or any(x[0]==url for x in source_specs):
                continue
            source_specs.append((url,evidence_fetcher or _safe_fetch_evidence_page,
                                 "submitted_evidence"))
            if len(source_specs)>=MAX_SOURCE_FETCH_ATTEMPTS:
                break
    source_specs=source_specs[:MAX_SOURCE_FETCH_ATTEMPTS]
    candidates=[]
    diagnostics=[]
    seen_sources=set()
    seen_hosts=set()
    for source_url,fetch,source_type in source_specs:
        if source_url in seen_sources:
            continue
        seen_sources.add(source_url)
        parsed=urlsplit(source_url)
        if parsed.scheme!="https" or not PSC._is_public_http(source_url):
            diagnostics.append({"url":source_url[:360],"decision":"source_url_rejected",
                                "fetch_attempted":False})
            continue
        try:
            html=fetch(source_url)
        except Exception as exc:
            # Save a SAFE fetch failure code. "ValueError" alone loses the
            # difference between SSRF rejection, 403 and a blocked redirect.
            message=str(exc)
            safe_code=(message if re.fullmatch(
                r"evidence_[a-z0-9_]{3,110}",message)
                else "evidence_fetch_unclassified")
            diagnostics.append({
                "url":source_url[:360],"decision":"source_fetch_failed",
                "fetch_attempted":True,"error_type":type(exc).__name__,
                "error_code":safe_code,
            })
            continue
        source_text=PSC._text(html)[:12000]
        name_match,name_ratio=_homepage_name_evidence(company_name,source_text)
        if not name_match:
            diagnostics.append({
                "url":source_url[:360],"decision":"source_identity_mismatch",
                "fetch_attempted":True,"name_ratio":round(name_ratio,3),"candidate_count":0,
            })
            continue
        websites=_profile_website_candidates(
            html,profile_url=source_url,source_url=source_url,
            company_name=company_name,
        )
        # An Agent may submit the company's own product/contact page rather
        # than a third-party directory. If the page itself matches the company
        # and contains no external Website link, treat its root only as a
        # candidate; the homepage must still independently pass first-party proof.
        source_root=PSC._root(source_url)
        if source_type=="original_card_email_domain" and _candidate_url_ok(
                source_root,"",""):
            websites=[source_root]+[w for w in websites
                                    if PSC._host(w)!=PSC._host(source_root)]
        elif not websites and _candidate_url_ok(source_root,"",""):
            websites=[source_root]
        diagnostics.append({
            "url":source_url[:360],"decision":"source_identity_matched",
            "fetch_attempted":True,"name_ratio":round(name_ratio,3),"candidate_count":len(websites),
        })
        for website in websites:
            host=PSC._host(website)
            if not host or host in seen_hosts:
                continue
            seen_hosts.add(host)
            candidates.append({
                "status":"candidate","company_name":company_name,
                "website":website,"domain":host,"score":8,"confidence":"candidate",
                "evidence":{
                    "verification_mode":(
                        "original_card_email_domain_candidate"
                        if source_type=="original_card_email_domain" else
                        "source_profile_website_field"
                        if source_type=="source_profile"
                        else "submitted_evidence_website_field"),
                    "source_type":source_type,
                    "source_evidence_url":source_url,
                    "profile_url":source_url,
                    "profile_name_match":True,
                    "profile_name_ratio":round(name_ratio,3),
                    "website_pages_checked":0,
                },
            })
    return candidates,diagnostics


_INTAKE_COUNTRY_CODE={
    "south korea":"KR","korea":"KR","republic of korea":"KR",
    "韩国":"KR","한국":"KR","대한민국":"KR",
    "japan":"JP","日本":"JP",
    "vietnam":"VN","viet nam":"VN","việt nam":"VN","越南":"VN",
    "thailand":"TH","泰国":"TH","ประเทศไทย":"TH",
    "indonesia":"ID","印度尼西亚":"ID","印尼":"ID",
    "india":"IN","印度":"IN",
    "germany":"DE","德国":"DE","deutschland":"DE",
}
_FOREIGN_LEGAL_CUES={
    "JP":(r"株式会社",r"有限会社",r"東京都",r"大阪府",
          r"\bJapan\b",r"〒\s*\d{3}[-ー−]\d{4}"),
    "KR":(r"주식회사",r"대한민국",r"서울특별시",r"경기도",
          r"\bSouth Korea\b",r"\bRepublic of Korea\b"),
    "VN":(r"công ty (?:tnhh|cổ phần)",r"thành phố hồ chí minh",
          r"\bViet\s*Nam\b",r"\bVietnam\b"),
    "TH":(r"บริษัท\s",r"ประเทศไทย",r"\bThailand\b"),
    "ID":(r"\bPT\s+[A-Z]",r"\bIndonesia\b",r"\bJakarta\b"),
    "IN":(r"\bIndia\b",r"\bMumbai\b",r"\bNew Delhi\b"),
    "DE":(r"\bGmbH\b",r"\bDeutschland\b",r"\bGermany\b"),
}
_TARGET_POSITIVE_CUES={
    "KR":(r"대한민국",r"한국",r"주식회사",r"\bSouth Korea\b",
          r"\bRepublic of Korea\b",r"\bGyeonggi\b",r"\bSeoul\b",
          r"경기도",r"서울특별시"),
    "JP":(r"日本",r"株式会社",r"\bJapan\b",r"\bTokyo\b",r"東京都"),
    "VN":(r"Việt Nam",r"\bVietnam\b",r"công ty tnhh"),
    "TH":(r"ประเทศไทย",r"\bThailand\b"),
    "ID":(r"\bIndonesia\b",r"\bJakarta\b"),
    "IN":(r"\bIndia\b",r"\bMumbai\b",r"\bNew Delhi\b"),
    "DE":(r"\bDeutschland\b",r"\bGermany\b"),
}


def official_country_identity_conflict(country: str, website: str,
                                       first_party_text: str) -> dict | None:
    """Only strong first-party foreign legal-entity evidence vetoes a ccTLD.

    A foreign ccTLD or language by itself is not proof of a different legal
    entity. Require target != country-code suffix, an affirmative foreign legal
    marker/address in first-party text, and NO target-country entity evidence.
    """
    target=_INTAKE_COUNTRY_CODE.get(
        " ".join(str(country or "").strip().lower().split()))
    host=PSC._host(website)
    foreign=str(host.rsplit(".",1)[-1]).upper() if host else ""
    if not target or foreign not in _FOREIGN_LEGAL_CUES or target==foreign:
        return None
    txt=str(first_party_text or "")[:24000]
    clues=[cue for cue in _FOREIGN_LEGAL_CUES[foreign]
           if re.search(cue,txt,re.I)]
    if not clues:
        return None
    if any(re.search(cue,txt,re.I)
           for cue in _TARGET_POSITIVE_CUES.get(target,())):
        return None
    return {
        "reason":"foreign_official_legal_identity_conflict",
        "expected_country":target,
        "site_country":foreign,
        "website_host":host,
        "foreign_evidence_marker":clues[0][:60],
    }


def resolve_official_site(
    identity: dict, *, country: str, search_fn=None, research_fn=None,
    profile_fetcher=None, evidence_fetcher=None,
    search_queries: list[str] | None = None,
    site_check_cap: int | None = None,
) -> dict:
    search = search_fn or PWS.search
    research = research_fn or (
        lambda website, products: PWR.research_website(
            website, products, max_pages=MAX_WEBSITE_PAGES
        )
    )
    company_name = str(identity.get("company_name") or "").strip()
    source_url = str(identity.get("source_url") or "").strip()
    queries = (
        [str(x).strip()[:180] for x in search_queries if str(x).strip()][:3]
        if search_queries is not None else
        [f'{company_name} {country}'.strip(),
         f'{company_name} official website'.strip()]
    )
    cap=max(1,min(int(site_check_cap or MAX_SITE_CHECKS_PER_IDENTITY),3))
    diagnostics = {
        "queries": queries,
        "search_calls": 0,
        "search_results_seen": 0,
        "unique_candidate_sites": 0,
        "site_checks": 0,
        "site_check_cap": cap,
        "source_fetch_cap": MAX_SOURCE_FETCH_ATTEMPTS,
        "source_fetches": 0,
        "source_evidence": [],
        "secondary_source_candidates": [],
        "candidate_checks": [],
        "rejected": [],
    }
    if not company_name or DIR_POLICY.is_placeholder_company_name(company_name):
        return {"status": "invalid_identity", "identity": identity, "diagnostics": diagnostics}

    # Persisted country-mismatch domains must not be rediscovered by the
    # next search merely because the English trade name still matches.
    blocked_hosts={
        str(host).strip().lower().removeprefix("www.")
        for host in (identity.get("blocked_country_conflict_hosts") or [])
        if isinstance(host,str) and host.strip()
    }
    checked_hosts: set[str] = set()
    direct_candidates,source_diagnostics=_resolve_profile_websites(
        identity,profile_fetcher=profile_fetcher,evidence_fetcher=evidence_fetcher)
    diagnostics["source_evidence"]=source_diagnostics[:MAX_SOURCE_FETCH_ATTEMPTS]
    diagnostics["source_fetches"]=sum(1 for x in source_diagnostics if x.get("fetch_attempted"))
    for direct in direct_candidates:
        if diagnostics["site_checks"]>=cap:
            break
        direct_root=PSC._root(str(direct.get("website") or ""))
        direct_host=PSC._host(direct_root)
        if not direct_host or direct_host in checked_hosts:
            continue
        if direct_host in blocked_hosts:
            diagnostics["rejected"].append({
                "url":direct_root,
                "reason":"previous_foreign_country_identity_conflict"})
            continue
        checked_hosts.add(direct_host)
        diagnostics["site_checks"]+=1
        source_type=str((direct.get("evidence") or {}).get("source_type") or "")
        is_submitted=source_type=="submitted_evidence"
        is_card=source_type=="original_card_email_domain"
        mode=("original_card_email_domain_then_first_party_homepage" if is_card
              else "submitted_evidence_then_first_party_homepage" if is_submitted
              else "source_profile_then_first_party_homepage")
        decision=("card_email_domain_then_first_party_identity_verified" if is_card
                  else "submitted_evidence_then_first_party_identity_verified" if is_submitted
                  else "source_profile_then_first_party_identity_verified")
        try:
            direct_site=research(direct_root,[])
        except Exception as exc:
            direct_site={}
            diagnostics["rejected"].append({
                "url":direct_root,
                "reason":f"source_candidate_research_error:{type(exc).__name__}",
            })
        direct_pages=direct_site.get("pages") or []
        direct_text=str(direct_site.get("combined_text") or "").strip() or " ".join(
            str(x.get("text") or "") for x in direct_pages if isinstance(x,dict))
        direct_match,direct_ratio=_homepage_name_evidence(company_name,direct_text)
        country_conflict=official_country_identity_conflict(
            country,direct_root,direct_text)
        if country_conflict:
            diagnostics["candidate_checks"].append({
                "url":direct_root,"decision":"first_party_country_identity_conflict",
                **country_conflict,"website_pages_checked":len(direct_pages),
            })
            diagnostics["rejected"].append({
                "url":direct_root,"reason":"official_country_identity_conflict",
            })
            continue
        if direct_pages and direct_match:
            diagnostics["candidate_checks"].append({
                "url":direct_root,"decision":decision,
                "homepage_match":True,"homepage_ratio":round(direct_ratio,3),
                "website_pages_checked":len(direct_pages),
            })
            direct_evidence={
                **(direct.get("evidence") or {}),
                "verification_mode":mode,
                "homepage_match":True,
                "homepage_ratio":round(direct_ratio,3),
                "website_pages_checked":len(direct_pages),
                "email_domain_match":any(
                    PSC._host("https://"+email.rsplit("@",1)[-1])==direct_host
                    for email in (direct_site.get("emails") or []) if "@" in email
                ),
            }
            office_geo=GEO.infer_verified_office_geo(direct_root,direct_site)
            if office_geo:
                direct_evidence["office_geo"]=office_geo
            verified_direct={
                **direct,"website":direct_root,"domain":direct_host,
                "confidence":"high","score":int(direct.get("score") or 0),
                "evidence":direct_evidence,
            }
            if is_card:
                diagnostics["card_email_domain_resolution"]="first_party_verified"
            elif is_submitted:
                diagnostics["evidence_resolution"]="first_party_verified"
            else:
                diagnostics["profile_resolution"]="first_party_verified"
            return {"status":"verified","identity":identity,
                    "resolution":verified_direct,"diagnostics":diagnostics}
        status="homepage_identity_mismatch_or_unreadable"
        if is_card:
            diagnostics["card_email_domain_resolution"]=status
        elif is_submitted:
            diagnostics["evidence_resolution"]=status
        else:
            diagnostics["profile_resolution"]=status
        diagnostics["candidate_checks"].append({
            "url":direct_root,
            "decision":"submitted_evidence_candidate_not_first_party_verified" if is_submitted
                      else "source_profile_candidate_not_first_party_verified",
            "homepage_match":bool(direct_match),
            "homepage_ratio":round(direct_ratio,3),
            "website_pages_checked":len(direct_pages),
        })
        diagnostics["rejected"].append({
            "url":direct_root,"reason":"source_link_not_first_party_proof",
        })

    if diagnostics["site_checks"] >= cap:
        return {"status":"unresolved","identity":identity,"diagnostics":diagnostics}

    # Search both bounded queries before spending any remaining homepage-fetch
    # budget. A plausible same-name result from query 1 must not suppress a
    # better official-domain candidate from query 2. A normalized host consumes
    # at most one homepage check; parent and subsidiary subdomains stay distinct.
    candidate_by_site: dict[str, tuple[int, dict, dict, tuple]] = {}
    result_seen: set[str] = set()
    search_errors: list[str] = []
    for query in queries:
        diagnostics["search_calls"] += 1
        try:
            results = list(search(query, limit=MAX_SEARCH_RESULTS_PER_IDENTITY) or [])
        except Exception as exc:
            search_errors.append(f"{type(exc).__name__}: {exc}"[:300])
            continue
        for row in results[:MAX_SEARCH_RESULTS_PER_IDENTITY]:
            diagnostics["search_results_seen"] += 1
            raw_url = str(row.get("url") or "").strip()
            # Bing/Duck visible URLs occasionally contain presentation spaces.
            # Normalize only whitespace; malformed/non-public hosts still fail closed below.
            url = re.sub(r"\s+", "", raw_url)
            if url in result_seen:
                continue
            result_seen.add(url)
            title = str(row.get("title") or "").strip()
            description = str(row.get("description") or "").strip()
            if not _candidate_url_ok(url, source_url, title):
                # Directories are NOT official-company evidence, but when
                # they clearly name the submitted company we should retain
                # their URL for a separate, non-authoritative company
                # corroboration lane. Do not consume a first-party site
                # check, assert product buying, or grant sending permission.
                secondary_match,_=_name_evidence(company_name,title)
                host=PSC._host(url)
                known_directory=bool(host and (
                    host in _KNOWN_DIRECTORY_HOSTS
                    or any(host.endswith("."+h) for h in _KNOWN_DIRECTORY_HOSTS)
                    or PSC._platform_external(url,title)))
                if (secondary_match and known_directory
                        and len(diagnostics["secondary_source_candidates"])<6
                        and not any(x["host"]==host for x in
                                    diagnostics["secondary_source_candidates"])):
                    diagnostics["secondary_source_candidates"].append({
                        "url":url[:360],"host":host,
                        "verification":"search_result_hint_only",
                        "company_name_match":True,
                    })
                diagnostics["rejected"].append({
                    "url":raw_url,"reason":"non_official_or_platform"})
                continue
            domain = PSC._host(url)
            if domain in blocked_hosts:
                diagnostics["rejected"].append({
                    "url":url,"reason":"previous_foreign_country_identity_conflict"})
                continue
            domain_match = _domain_brand_evidence(company_name, domain)
            title_match, title_ratio = _name_evidence(company_name, title)
            snippet_match, snippet_ratio = _name_evidence(company_name, description)
            # A multilingual legal-name match in a search snippet is a
            # candidate for first-party verification, not a weaker signal
            # than an exhibition site's SEO title. Still require the fetched
            # homepage to independently match the company before acceptance.
            prelim = (3 if domain_match else 0) + (2 if title_match else 0) + (2 if snippet_match else 0)
            if prelim < 2:
                diagnostics["rejected"].append({"url": raw_url, "reason": "weak_search_identity_match"})
                continue
            normalized_row = dict(row)
            normalized_row["url"] = url
            signals = {
                "domain_match": domain_match,
                "title_match": title_match,
                "title_ratio": round(title_ratio, 3),
                "snippet_match": snippet_match,
                "snippet_ratio": round(snippet_ratio, 3),
                "query": query,
            }
            # Strip www but keep subdomains distinct: parent and subsidiary
            # sites may share a registrable domain while serving different legal entities.
            site_key = PSC._host(url)
            if not site_key:
                diagnostics["rejected"].append({"url": raw_url, "reason": "invalid_site_key"})
                continue
            rank_key = (
                prelim, int(domain_match), int(title_match), int(snippet_match),
                round(title_ratio, 3), round(snippet_ratio, 3),
            )
            previous = candidate_by_site.get(site_key)
            if previous is None or rank_key > previous[3]:
                candidate_by_site[site_key] = (prelim, normalized_row, signals, rank_key)

    # Previously rejected URLs were recorded by *this worker's own* search
    # provider. They are navigation candidates only, never official proof.
    # In particular, a local company acronym can be much shorter than the
    # translated English legal name used at intake.
    prior_candidates=identity.get("prior_weak_search_candidate_urls") or []
    if isinstance(prior_candidates,list):
        for prior_url in prior_candidates[:5]:
            prior_url=str(prior_url or "").strip()
            if not prior_url.startswith("https://") or not _candidate_url_ok(
                    prior_url,source_url,""):
                continue
            prior_host=PSC._host(prior_url)
            if not prior_host or prior_host in blocked_hosts:
                continue
            prior_brand=_domain_brand_evidence(company_name,prior_host)
            if prior_host in candidate_by_site:
                # The current search may rediscover the exact host from an
                # audited older attempt. Preserve the stronger current title
                # and snippet signals, but do not lose historical priority.
                # The fetched first-party page still has to prove identity.
                prelim,row,signals,rank_key=candidate_by_site[prior_host]
                candidate_by_site[prior_host]=(
                    prelim,row,{
                        **signals,
                        "prior_search_brand_recovery":prior_brand,
                        "prior_worker_candidate":True,
                    },rank_key)
                continue
            prior_score=3 if prior_brand else 2
            prior_signals={
                "domain_match":prior_brand,"title_match":False,
                "title_ratio":0.0,"snippet_match":False,
                "snippet_ratio":0.0,"query":"previous_worker_search_candidate",
                "prior_search_brand_recovery":prior_brand,
                "prior_worker_candidate":True,
            }
            prior_rank=(prior_score,int(prior_brand),0,0,0.0,0.0)
            candidate_by_site[prior_host]=(
                prior_score,{"url":prior_url,"title":"",
                             "description":"","provider":"prior_worker_search"},
                prior_signals,prior_rank
            )
    ranked = [(score, row, signals)
              for score, row, signals, _ in candidate_by_site.values()]
    diagnostics["unique_candidate_sites"] = len(ranked)
    if not ranked and search_errors and diagnostics["search_results_seen"] == 0:
        return {
            "status": "search_failed", "identity": identity,
            "error": "; ".join(search_errors)[:300],
            "diagnostics": diagnostics,
        }

    ranked.sort(key=lambda x: (
        -int(bool(x[2].get("prior_worker_candidate"))),
        -int(bool(x[2].get("prior_search_brand_recovery"))),
        -x[0],str(x[1].get("url") or "")))
    best = None
    search_only_fallback = None
    for prelim, row, signals in ranked:
        if diagnostics["site_checks"] >= cap:
            break
        root = PSC._root(str(row.get("url") or ""))
        host = PSC._host(root)
        if not host or host in checked_hosts:
            continue
        checked_hosts.add(host)
        diagnostics["site_checks"] += 1
        try:
            site = research(root, [])
        except Exception as exc:
            diagnostics["rejected"].append({
                "url": root, "reason": f"website_research_error:{type(exc).__name__}"
            })
            continue
        # Allow deep_url detail recovery when:
        # 1) root homepage was unreadable/empty (e.g. 403/JS shell), OR
        # 2) host itself matches the company brand (domain_match=True).
        # Never promote a third-party directory whose readable homepage omits
        # the target company and whose domain is unrelated to the company.
        root_pages_readable=bool(site.get("pages"))
        body=str(site.get("combined_text") or "").strip() or " ".join(
            str(q.get("text") or "") for q in (site.get("pages") or [])
            if isinstance(q,dict))
        root_matches=_homepage_name_evidence(company_name,body)[0]
        deep_url=str(row.get("url") or "").strip()
        deep_parts=urlsplit(deep_url)
        deep_allowed=(not root_pages_readable) or bool(signals.get("domain_match"))
        if (not root_matches
                and deep_allowed
                and not re.search(r"/(?:node/\d+|listing|listings|directory|yp)(?:/|$)", (deep_parts.path or "").lower())
                and deep_parts.scheme=="https"
                and PSC._host(deep_url)==host
                and (deep_parts.path not in ("","/") or deep_parts.query)
                and PSC._is_public_http(deep_url)):
            try:
                if research_fn is None:
                    deep_site=PWR.research_website(
                        deep_url, [], max_pages=MAX_WEBSITE_PAGES,
                        exact_official_hint=True)
                else:
                    deep_site=research(deep_url,[])
            except Exception as exc:
                deep_site={}
                diagnostics["candidate_checks"].append({
                    "url":deep_url[:360],
                    "decision":"same_host_detail_fetch_failed",
                    "error_type":type(exc).__name__,
                })
            detail_pages=deep_site.get("pages") or []
            detail_text=str(deep_site.get("combined_text") or "").strip() or " ".join(
                str(q.get("text") or "") for q in detail_pages
                if isinstance(q,dict))
            if detail_pages and _homepage_name_evidence(
                    company_name,detail_text)[0]:
                site=deep_site
                diagnostics["candidate_checks"].append({
                    "url":deep_url[:360],
                    "decision":"same_host_first_party_detail_recovered",
                    "website_pages_checked":len(detail_pages),
                })
        pages = site.get("pages") or []
        if not pages:
            # Some genuine company sites return 403/406 to automated research
            # while public search still exposes a strong exact brand + domain match.
            # Accept only when both domain and title agree with the source company.
            search_only_ok = bool(
                prelim >= 5 and signals["domain_match"] and signals["title_match"]
            )
            if search_only_ok:
                diagnostics["candidate_checks"].append({
                    "url": root, "decision": "search_only_medium",
                    "preliminary_score": prelim, "homepage_match": False,
                    "website_pages_checked": 0,
                })
                candidate_fallback = {
                    "status": "verified",
                    "company_name": company_name,
                    "website": root,
                    "domain": PSC._host(root),
                    "score": prelim,
                    "confidence": "medium",
                    "evidence": {
                        **signals,
                        "verification_mode": "search_domain_title",
                        "homepage_match": False,
                        "homepage_ratio": 0.0,
                        "email_domain_match": False,
                        "search_provider": row.get("provider"),
                        "search_title": row.get("title"),
                        "search_description": row.get("description"),
                        "website_pages_checked": 0,
                        "website_fetch_blocked": True,
                    },
                }
                if search_only_fallback is None:
                    search_only_fallback = candidate_fallback
                continue
            diagnostics["candidate_checks"].append({
                "url": root, "decision": "official_site_unreadable",
                "preliminary_score": prelim, "homepage_match": False,
                "website_pages_checked": 0,
            })
            diagnostics["rejected"].append({"url": root, "reason": "official_site_unreadable"})
            continue
        combined = str(site.get("combined_text") or "").strip() or " ".join(
            str(x.get("text") or "") for x in pages if isinstance(x,dict))
        dir_reason = DIR_POLICY.is_directory_page_content(
            deep_url or root, row.get("title"), combined, emails=site.get("emails"),
            company_name=company_name,
        )
        if dir_reason:
            diagnostics["candidate_checks"].append({
                "url": root, "decision": "directory_page_rejected",
                "reason": dir_reason, "website_pages_checked": len(pages),
            })
            diagnostics["rejected"].append({"url": root, "reason": dir_reason})
            continue
        if (not signals.get("domain_match")
                and DIR_POLICY.is_org_domain_for_commercial_company(host, company_name)):
            diagnostics["candidate_checks"].append({
                "url": root, "decision": "noncommercial_org_domain_rejected",
                "reason": "unrelated_org_domain_for_commercial_company",
                "website_pages_checked": len(pages),
            })
            diagnostics["rejected"].append({
                "url": root, "reason": "unrelated_org_domain_for_commercial_company",
            })
            continue
        homepage_match, homepage_ratio = _homepage_name_evidence(company_name, combined)
        country_conflict=official_country_identity_conflict(country,root,combined)
        if country_conflict:
            diagnostics["candidate_checks"].append({
                "url":root,"decision":"first_party_country_identity_conflict",
                "homepage_match":bool(homepage_match),
                **country_conflict,"website_pages_checked":len(pages),
            })
            diagnostics["rejected"].append({
                "url":root,"reason":"official_country_identity_conflict",
            })
            continue
        email_domain = any(
            PSC._host("https://" + email.rsplit("@", 1)[-1]) == PSC._host(root)
            for email in (site.get("emails") or []) if "@" in email
        )
        score = prelim + (3 if homepage_match else 0) + (1 if email_domain else 0)
        # A matching brand/domain in search results is not first-party proof.
        # When HTML is available, require the fetched company site itself to
        # identify the submitted company; otherwise keep looking within budget.
        accepted = score >= 5 and homepage_match
        evidence = {
            **signals,
            "homepage_match": homepage_match,
            "homepage_ratio": round(homepage_ratio, 3),
            "email_domain_match": email_domain,
            "search_provider": row.get("provider"),
            "search_title": row.get("title"),
            "search_description": row.get("description"),
            "homepage_excerpt": " ".join(combined.split())[:2400],
            "scraped_emails": list(site.get("emails") or [])[:8],
            "website_pages_checked": len(pages),
        }
        if accepted:
            office_geo=GEO.infer_verified_office_geo(root,site)
            if office_geo:
                evidence["office_geo"]=office_geo
        diagnostics["candidate_checks"].append({
            "url": root,
            "decision": "first_party_identity_verified" if accepted else "homepage_identity_mismatch",
            "preliminary_score": prelim,
            "score": score,
            "domain_match": bool(signals["domain_match"]),
            "title_match": bool(signals["title_match"]),
            "homepage_match": bool(homepage_match),
            "homepage_ratio": round(homepage_ratio, 3),
            "email_domain_match": bool(email_domain),
            "website_pages_checked": len(pages),
        })
        candidate = {
            "status": "verified" if accepted else "rejected",
            "company_name": company_name,
            "website": root,
            "domain": PSC._host(root),
            "score": score,
            "confidence": "high" if accepted else "low",
            "evidence": evidence,
        }
        if accepted:
            best = candidate
            break
        diagnostics["rejected"].append({"url": root, "reason": "website_identity_mismatch", "score": score})

    if best:
        return {
            "status": "verified", "identity": identity,
            "resolution": best, "diagnostics": diagnostics,
        }
    if search_only_fallback:
        return {
            "status": "verified", "identity": identity,
            "resolution": search_only_fallback, "diagnostics": diagnostics,
        }
    return {
        "status": "unresolved", "identity": identity,
        "diagnostics": diagnostics,
    }


def recover_source(
    item: dict, *, fetcher=None, search_fn=None, research_fn=None,
    identity_limit: int = MAX_IDENTITIES_PER_SOURCE, scan_cursor=None,
) -> dict:
    source_url = str(item.get("entry_url") or "")
    if item.get("access_mode") == "js_heavy":
        return {
            "status": "replacement_needed_js_heavy", "source_id": item.get("id"),
            "identities": [], "resolutions": [], "pilot_ready": False,
        }
    if item.get("crawl_health") == "blocked":
        return {
            "status": "replacement_needed_blocked", "source_id": item.get("id"),
            "identities": [], "resolutions": [], "pilot_ready": False,
        }
    fetch = fetcher or PSC._fetch
    html = None
    last_error = None
    for _ in range(MAX_SOURCE_FETCH_ATTEMPTS):
        try:
            html = fetch(source_url)
            break
        except Exception as exc:
            last_error = exc
    if html is None:
        return {
            "status": "fetch_failed", "source_id": item.get("id"),
            "identities": [], "resolutions": [], "pilot_ready": False,
            "error": f"{type(last_error).__name__}: {last_error}"[:300] if last_error else "fetch_failed",
        }
    identities = extract_company_identities(
        html, source_url=source_url,
        source_type=str(item.get("source_type") or ""),
        limit=identity_limit, full_pool=scan_cursor is not None,
    )
    identities,next_cursor=LIFE.scan_window(identities,max(1,min(identity_limit,MAX_IDENTITIES_PER_SOURCE)),scan_cursor)
    resolutions = [
        resolve_official_site(
            identity, country=str(item.get("country") or ""),
            search_fn=search_fn, research_fn=research_fn,
            profile_fetcher=fetch,
        )
        for identity in identities
    ]
    verified = [r for r in resolutions if r.get("status") == "verified"]
    pilot_ready = len(verified) >= 2
    status = "recovery_compatible" if pilot_ready else (
        "identity_extracted_but_unresolved" if identities else "no_company_identity"
    )
    return {
        "status": status,
        "scan_cursor":next_cursor,
        "source_id": item.get("id"),
        "source_name": item.get("source_name"),
        "source_type": item.get("source_type"),
        "country": item.get("country"),
        "identities": identities,
        "resolutions": resolutions,
        "verified_count": len(verified),
        "pilot_ready": pilot_ready,
        "limits": {
            "identities_per_source": MAX_IDENTITIES_PER_SOURCE,
            "queries_per_identity": MAX_SEARCH_QUERIES_PER_IDENTITY,
            "search_results_per_identity": MAX_SEARCH_RESULTS_PER_IDENTITY,
            "site_checks_per_identity": MAX_SITE_CHECKS_PER_IDENTITY,
            "website_pages_per_site": MAX_WEBSITE_PAGES,
        },
    }
