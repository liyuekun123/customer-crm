"""Bounded, same-domain website research for Prospect Discovery MVP.

This module is deliberately conservative:
- max 5 pages;
- same-domain links only;
- no JavaScript/browser automation;
- no AI completion of missing facts;
- every extracted fact retains the page URL that produced it.
"""
from __future__ import annotations

import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from html import escape as html_escape
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

import httpx

import prospect_discovery_service as PDS
import prospect_contact_service as PCS


def _application_keyword_found(term, page_text):
    """Whole-token matching prevents PE in 'people', ABS in 'absolute', etc.

    CJK application names are often joined with other Han characters, so
    those are intentionally substring-matched rather than Latin word-bound.
    """
    key=str(term or "").strip()
    if not key:
        return False
    haystack=str(page_text or "")
    if re.search(r"[\u3400-\u9fff]",key):
        return key.casefold() in haystack.casefold()
    # ASCII boundaries also recognize "PP母粒" without matching "people".
    return bool(re.search(r"(?<![A-Za-z0-9_])"+re.escape(key)+r"(?![A-Za-z0-9_])",haystack,re.I))


DEFAULT_MAX_PAGES = 3
MAX_PAGES = 5
DEFAULT_FETCH_WORKERS = 4
MAX_FETCH_WORKERS = 6


def _website_fetch_workers(max_workers: int | None = None, *, custom_fetcher: bool = False) -> int:
    if max_workers is not None:
        raw = max_workers
    else:
        env_raw = os.environ.get("CRM_WEBSITE_FETCH_WORKERS")
        if env_raw is None or not str(env_raw).strip():
            return 1 if custom_fetcher else DEFAULT_FETCH_WORKERS
        raw = env_raw
    try:
        return max(1, min(int(raw), MAX_FETCH_WORKERS))
    except (TypeError, ValueError):
        return 1 if custom_fetcher else DEFAULT_FETCH_WORKERS
FETCH_TIMEOUT = httpx.Timeout(connect=12.0, read=12.0, write=5.0, pool=5.0)
# Modern company pages often inline large CSS and JSON-LD scripts. The old
# 256 Ki-character ceiling discarded otherwise valid first-party HTML before
# the parser could extract its visible content. This is still a strict cap:
# never silently truncate a page and claim to have read the entire source.
MAX_OFFICIAL_DOCUMENT_CHARS = 1_048_576
# Bound *decoded* downloaded HTML even when compressed on the wire. Modern
# sites can have megabytes of inline application JS that is not visible
# evidence. Never read an unbounded response or silently truncate it.
MAX_OFFICIAL_STREAM_BYTES = 32 * 1024 * 1024
PAGE_HINTS = (
    ("contact", ("contact", "contacts", "reach us", "contatti", "contatto",
                 "contacto", "contato", "kontakt", "liên hệ", "lien-he", "ติดต่อ",
                 "iletisim", "iletişim", "fale-conosco", "fale conosco", "hubungi",
                 "お問い合わせ", "お問合せ", "문의하기", "문의", "联系我们", "聯絡我們",
                 "контакты", "контакт", "اتصل بنا", "تواصل معنا", "contactez")),
    ("procurement", ("procurement", "purchasing", "supplier", "vendor",
                     "compras", "achat", "einkauf", "acquisti", "satinalma",
                     "satınalma", "закупки", "采购", "採購")),
    ("team", ("team", "management", "people", "leadership",
              "staff", "employees", "employee", "our-experts",
              "our_experts", "experts", "our-people", "our_people",
              "equipe", "equipo", "ekibimiz", "mitarbeiter")),
    ("about", ("about", "company", "profile")),
    ("sales", ("sales",)),
    ("services", ("service", "toll", "support")), 
    ("distributor", ("distributor", "distributors", "dealer", "dealers", "where to buy", "partners", "representative")),
    ("products", ("product", "products", "solutions", "prodotti", "produits",
                  "produkte", "productos", "produtos", "solucoes", "soluções",
                  "sản phẩm", "san-pham", "ผลิตภัณฑ์")),
    ("applications", ("application", "applications", "industries",
                      "applicazioni", "anwendungen", "ứng dụng", "ung-dung")),
)
EMAIL_RE = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.I)
PHONE_RE = re.compile(r"(?:\+?\d[\d\s().-]{6,}\d)")
WHATSAPP_HINT_RE = re.compile(r"\b(?:whatsapp|wa)\b", re.I)
ROLE_HINT_RE = re.compile(
    r"\b(procurement|purchasing|sourcing|satınalma|satın alma|satinalma|satın alım|satinalim|supply chain|r&d|research and development|"
    r"technical|product manager|product director|commercial|sales|export|managing director|general manager|director|owner|chief executive|ceo)\b", re.I
)


def _decode_cf_email(value: str | None) -> str | None:
    """Decode Cloudflare email-protection data-cfemail without executing JS."""
    raw = str(value or "").strip()
    if not raw or len(raw) < 4 or len(raw) % 2:
        return None
    try:
        data = bytes.fromhex(raw)
    except ValueError:
        return None
    key = data[0]
    try:
        decoded = "".join(chr(b ^ key) for b in data[1:])
    except Exception:
        return None
    return decoded if EMAIL_RE.fullmatch(decoded) else None


def _phone_candidates(text: str) -> list[str]:
    """Conservative phone extraction for public company pages.

    Reject fax/equipment noise and do not concatenate several published local
    numbers into one fake giant number. Parenthesized area-code numbers are
    extracted individually before the generic international-number pass.
    """
    source=text or ""; out=[]
    explicit_spans=[]
    # Thai switchboards are sometimes published as `+66 (0)2-867-7771-4`,
    # meaning a line range rather than one long telephone number. Preserve the
    # explicitly published first line and let the range suffix remain evidence.
    for m in re.finditer(r"\+66\s*\(0\)\s*\d[-\s]\d{3}[-\s]\d{4}[-–]\d\b", source):
        raw=m.group(0).strip()
        base=re.sub(r"[-–]\d\s*$", "", raw).strip()
        digits=re.sub(r"\D", "", base)
        before=(source[max(0,m.start()-16):m.start()] or "").lower()
        if 10 <= len(digits) <= 15 and not re.search(r"\bfax\.?\s*[:#-]?\s*$", before) and base not in out:
            out.append(base); explicit_spans.append((m.start(),m.end()))
    # International country code followed by a compact subscriber number, e.g.
    # `+20 1026000019 - 01026000020`. Capture it before the generic regex can
    # merge the whole list into an over-long pseudo number.
    for m in re.finditer(r"\+\s*\d{1,3}\s+\d{8,11}\b", source):
        raw=m.group(0).strip(); digits=re.sub(r"\D", "", raw)
        before=(source[max(0,m.start()-16):m.start()] or "").lower()
        if 10 <= len(digits) <= 15 and not re.search(r"\bfax\.?\s*[:#-]?\s*$", before) and raw not in out:
            out.append(raw); explicit_spans.append((m.start(),m.end()))
    # A second compact local mobile/phone in the same published list is kept
    # only when nearby text or the list separator makes the phone context clear.
    for m in re.finditer(r"\b0\d{9,10}\b", source):
        before=(source[max(0,m.start()-40):m.start()] or "").lower()
        if not (re.search(r"\b(?:mobile|phone|tel|call)\b", before) or re.search(r"[-–—/]\s*$", before)):
            continue
        raw=m.group(0).strip()
        if raw not in out:
            out.append(raw); explicit_spans.append((m.start(),m.end()))
    # Common local 3-3-4 grouping, e.g. `011 452 6940 38 Mopedi Road`.
    # Capture the phone before a following street number can be concatenated.
    for m in re.finditer(r"\b0\d{2}\s+\d{3}\s+\d{4}\b", source):
        raw=m.group(0).strip(); digits=re.sub(r"\D", "", raw)
        before=(source[max(0,m.start()-16):m.start()] or "").lower()
        if not re.search(r"\bfax\.?\s*[:#-]?\s*$", before) and raw not in out:
            out.append(raw); explicit_spans.append((m.start(),m.end()))
    # Hyphenated international numbers such as +27-31-500-1755 are common on
    # company sites. Capture exactly the canonical groups so a following street
    # number/counter cannot be swallowed into the phone.
    for m in re.finditer(r"\+\s*\d{1,3}[- ]\d{2,4}[- ]\d{3}[- ]\d{4}", source):
        raw=m.group(0).strip(); digits=re.sub(r"\D", "", raw)
        before=(source[max(0,m.start()-16):m.start()] or "").lower()
        if 10 <= len(digits) <= 15 and not re.search(r"\bfax\.?\s*[:#-]?\s*$", before) and raw not in out:
            out.append(raw); explicit_spans.append((m.start(),m.end()))
    # International number with an explicit area code. Capture the conventional
    # subscriber grouping only, so adjacent carousel counters such as
    # `+90(322) 394 39 90 01 23 ...` cannot be swallowed into the phone.
    for m in re.finditer(r"\+\s*\d{1,3}\s*\(\d{2,5}\)\s*\d{3}\s*\d{2}\s*\d{2}", source):
        raw=m.group(0).strip(); digits=re.sub(r"\D", "", raw)
        before=(source[max(0,m.start()-16):m.start()] or "").lower()
        if 10 <= len(digits) <= 15 and not re.search(r"\bfax\.?\s*[:#-]?\s*$", before) and raw not in out:
            out.append(raw); explicit_spans.append((m.start(),m.end()))
    for m in re.finditer(r"\(\d{2,5}\)\s*\d(?:[\d .-]{4,}\d)", source):
        raw=m.group(0).strip(); digits=re.sub(r"\D", "", raw)
        # Stop at the first subscriber number if page text lists several numbers
        # after one area code, e.g. `(6221) 87916450 87916509 - 87916516`.
        mm=re.match(r"(\(\d{2,5}\)\s*\d{6,9})", raw) or re.match(r"(\(\d{2,5}\)\s*\d{3}\s*\d{2}\s*\d{2})", raw)
        if mm: raw=mm.group(1); digits=re.sub(r"\D", "", raw)
        before=(source[max(0,m.start()-16):m.start()] or "").lower()
        if len(digits)>=8 and not re.search(r"\bfax\s*[:#-]?\s*$", before) and raw not in out:
            out.append(raw); explicit_spans.append((m.start(),m.end()))
    for m in PHONE_RE.finditer(source):
        if any(m.start()<b and m.end()>a for a,b in explicit_spans):
            continue
        raw=m.group(0).strip()
        if raw.count("(") > raw.count(")"):
            raw=raw.rsplit("(",1)[0].rstrip()
        digits=re.sub(r"\D", "", raw)
        before=(source[max(0,m.start()-24):m.start()] or "").lower()
        if raw.lstrip().startswith("+27") and len(digits) > 11:
            sa = re.match(r"^\+27(?:[\s()\-]*\d){9}", raw)
            if sa:
                raw = sa.group(0).rstrip()
                digits = re.sub(r"\D", "", raw)
        if (
            re.search(r"\bcnpj\s*[:#-]?\s*$", before)
            or re.search(r"\bvat(?:\s*(?:no|number|registration))?\s*[:#-]?\s*$", before)
            or re.search(r"\b(?:company|co\.?\s*reg|registration|reg|sst|tin)\s*(?:no|number|registration)?\.?\s*[:#-]?\s*[a-z]?\s*$", before)
            or (re.search(r"\bcas\s*[:#-]?\s*$", before) and re.fullmatch(r"\d{2,7}-\d{2}-\d", raw))
            or re.fullmatch(r"\d{2}\.\d{3}\.\d{3}[./]\d{4}-\d{2}", raw)
        ):
            continue
        if len(digits) < 8 or len(digits) > 15:
            continue
        # Reject common non-phone numeric ranges emitted by corporate pages:
        # copyright years (1999-2016), ISO standard/year (9001-2008), and
        # event date fragments (2006 26-29). Keep ordinary local 4-4 phones.
        if re.fullmatch(r"(?:19|20)\d{2}\s*[-/]\s*(?:19|20)\d{2}", raw):
            continue
        if re.fullmatch(r"\d{4}\s*[-/]\s*(?:19|20)\d{2}", raw):
            continue
        if re.fullmatch(r"(?:19|20)\d{2}\s+\d{1,2}\s*[-/]\s*\d{1,2}", raw):
            continue
        # Also reject common date/certificate artifacts that visually resemble
        # local phone numbers once punctuation is flattened by page text.
        if re.fullmatch(r"\d{1,2}\s*[.-]\s*\d{1,2}\s*[.-]\s*(?:19|20)\d{2}", raw):
            continue
        if re.fullmatch(r"\d{4}\s*[- ]\s*(?:19|20)\d{2}", raw):
            continue
        compact=re.sub(r"\D", "", raw)
        if len(compact) >= 8 and re.fullmatch(r"(?:19|20)\d{2}\d{4}(?:19|20)\d{2}", compact):
            continue
        if len(compact)==8:
            # ddmmyyyy / yyyymmdd calendar dates become phone-like after HTML text flattening.
            dd,mm,yyyy=int(compact[:2]),int(compact[2:4]),int(compact[4:])
            yyyy2,mm2,dd2=int(compact[:4]),int(compact[4:6]),int(compact[6:])
            if (1<=dd<=31 and 1<=mm<=12 and 1900<=yyyy<=2100) or (1900<=yyyy2<=2100 and 1<=mm2<=12 and 1<=dd2<=31):
                continue
            # Thai corporate reports often print Buddhist-year ranges such as 2550-2549.
            y1,y2=int(compact[:4]),int(compact[4:])
            if 2400<=y1<=2700 and 2400<=y2<=2700:
                continue
        before=(source[max(0,m.start()-28):m.start()] or "").lower()
        after=(source[m.end():m.end()+16] or "").lower()
        if re.fullmatch(r"\d{4}\s*-\s*\d{4}", raw) and (
            re.search(r"\b(?:blok|block|lot|unit|ruko)\b[^0-9]{0,14}$", before)
            or re.match(r"\s*(?:jl\.?|jalan|street|st\.?|road|rd\.?)\b", after)
        ):
            continue
        if re.search(r"(?:\biso|\breach|\brohs?|pah[- ]?cc|turt|certificate|belgesi)\s*[-:#a-z0-9 ]*$", before):
            continue
        if re.search(r"\bcep\s*[:#-]?\s*$", before) and re.fullmatch(r"\d{5}\s*-\s*\d{3}", raw):
            continue
        if re.search(r"\bfax\.?\s*[:#-]?\s*$", before):
            continue
        if re.match(r"\s*(?:kg|g|lb|tons?|t)\s*/?\s*(?:h|hr|hour)\b", after):
            continue
        if raw not in out: out.append(raw)
    return out


class _PageParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts: list[str] = []
        self.links: list[tuple[str, str]] = []
        self._href: str | None = None
        self._anchor_parts: list[str] = []
        self._skip = 0
        self._cf_email_span = 0

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        attrs_d = dict(attrs)
        if tag in {"script", "style", "noscript", "select"}:
            self._skip += 1
        if tag == "a":
            self._href = attrs_d.get("href")
            self._anchor_parts = []
            # A mailto link whose visible anchor says only "Email" must
            # retain its literal address in saved website_page raw text.
            # Otherwise a genuinely published named contact cannot be
            # independently checked against the later first-party cache.
            href=str(self._href or "")
            if href.lower().startswith("mailto:"):
                addr=href[7:].split("?",1)[0].strip()
                if EMAIL_RE.fullmatch(addr):
                    self.parts.append(addr)
        if tag == "span" and "__cf_email__" in str(attrs_d.get("class") or ""):
            decoded = _decode_cf_email(attrs_d.get("data-cfemail"))
            if decoded:
                self.parts.append(decoded)
                if self._href is not None:
                    self._anchor_parts.append(decoded)
                self._cf_email_span += 1

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in {"script", "style", "noscript", "select"} and self._skip:
            self._skip -= 1
        if tag == "a" and self._href:
            self.links.append((self._href, " ".join(self._anchor_parts).strip()))
            self._href = None
            self._anchor_parts = []
        if tag == "span" and self._cf_email_span:
            self._cf_email_span -= 1

    def handle_data(self, data):
        if self._skip or self._cf_email_span:
            return
        text = " ".join(data.split())
        if not text:
            return
        self.parts.append(text)
        if self._href is not None:
            self._anchor_parts.append(text)


def _parse_html(html: str) -> tuple[str, list[tuple[str, str]]]:
    p = _PageParser()
    p.feed(html or "")
    return " ".join(p.parts), p.links


def _canonical_home(website: str) -> str:
    raw = str(website or "").strip()
    if not raw:
        raise ValueError("website is required")
    if not raw.lower().startswith(("http://", "https://")):
        raw = "https://" + raw
    u = urlparse(raw)
    if not u.hostname:
        raise ValueError("invalid website")
    return f"{u.scheme}://{u.netloc}/"


def _same_domain(home: str, url: str) -> bool:
    return PDS.normalize_candidate_identity("", home)["domain"] == PDS.normalize_candidate_identity("", url)["domain"]


class _OfficialSemanticHTML(HTMLParser):
    """Loss-minimizing, bounded HTML reduction for oversized first-party pages.

    A complete response is parsed (no prefix-only evidence). Preserve
    visible text, real link targets and staff-card class attributes, while
    discarding scripts/styles and other non-visible payload. This output
    is still derived solely from the fetched official URL, never an AI
    reconstruction. Fail closed if the useful result itself is oversized.
    """
    OMIT = {"script", "style", "noscript", "template", "svg", "canvas",
            "iframe", "select"}
    KEEP = {"html", "head", "title", "body", "main", "header", "footer",
            "nav", "section", "article", "aside", "div", "span", "p",
            "h1", "h2", "h3", "h4", "h5", "h6", "a", "ul", "ol", "li",
            "dl", "dt", "dd", "address", "label", "table", "tr", "td",
            "th", "b", "strong", "em", "i", "small", "br", "img"}
    ATTRS = {"href", "class", "id", "title", "alt", "data-cfemail"}
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.length = 0
        self.omit_depth = 0

    def _add(self, value):
        if not value:
            return
        self.length += len(value)
        if self.length > MAX_OFFICIAL_DOCUMENT_CHARS:
            raise ValueError("official visible document exceeds semantic size cap")
        self.parts.append(value)

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in self.OMIT:
            self.omit_depth += 1
            return
        if self.omit_depth or tag not in self.KEEP:
            return
        safe_attrs = []
        for name, value in attrs:
            if not name or name.lower() not in self.ATTRS or not isinstance(value, str):
                continue
            # Preserve enough for contact cards and Cloudflare public email
            # obfuscation; don't copy huge inline attributes or event handlers.
            if len(value) > 2000:
                continue
            if name.lower() == "href" and value.strip().lower().startswith(
                    ("javascript:", "data:", "vbscript:")
            ):
                continue
            safe_attrs.append(f' {name.lower()}="{html_escape(value, quote=True)}"')
        self._add("<" + tag + "".join(safe_attrs) + ">")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in self.OMIT:
            if self.omit_depth:
                self.omit_depth -= 1
            return
        if not self.omit_depth and tag in self.KEEP and tag not in {"img", "br"}:
            self._add("</" + tag + ">")

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_data(self, data):
        if not self.omit_depth and data.strip():
            self._add(html_escape(data, quote=False))

    def result(self):
        return "".join(self.parts)


def _bounded_official_body(response, *, is_html):
    """Consume the full streaming response with both byte and evidence caps."""
    chunks = []
    raw_chars = 0
    decoded_bytes = 0
    compact = None
    for piece in response.iter_text(chunk_size=65536):
        decoded_bytes += len(piece.encode("utf-8"))
        if decoded_bytes > MAX_OFFICIAL_STREAM_BYTES:
            raise ValueError("official document exceeds hard streaming size cap")
        raw_chars += len(piece)
        if compact is None and raw_chars <= MAX_OFFICIAL_DOCUMENT_CHARS:
            chunks.append(piece)
            continue
        if not is_html:
            raise ValueError("official document exceeds size cap")
        if compact is None:
            compact = _OfficialSemanticHTML()
            compact.feed("".join(chunks))
            chunks.clear()
        compact.feed(piece)
    if compact is not None:
        compact.close()
        reduced = compact.result()
        text, _ = _parse_html(reduced)
        if not text.strip():
            raise ValueError("oversized official HTML has no visible evidence")
        return reduced
    return "".join(chunks)


def _default_fetch(url: str) -> str:
    headers = {"User-Agent": "LanjingCRM-ProspectDiscovery/1.0 (+bounded company research)"}
    # HTTP clients normally follow cross-domain redirects. That is unsafe
    # for evidence labelled company_contact_page: a third-party page cannot
    # become first-party proof just because the starting URL was official.
    # Keep the existing TLS timeout but bound each redirect and verify the
    # actual destination before the next request.
    initial=urlparse(url)
    if initial.scheme not in {"http","https"} or not initial.hostname:
        raise ValueError("invalid official website URL")
    current=url
    with httpx.Client(timeout=FETCH_TIMEOUT, follow_redirects=False, headers=headers) as client:
        for _ in range(4):
            with client.stream("GET", current) as r:
                if r.status_code in {301,302,303,307,308}:
                    location=str(r.headers.get("location") or "")
                    if not location:
                        raise ValueError("redirect without location")
                    target=urljoin(current,location)
                    dest=urlparse(target)
                    if (dest.scheme not in {"http","https"} or not dest.hostname
                            or dest.username or dest.password or not _same_domain(url,target)):
                        raise ValueError("redirect outside official company domain")
                    current=target
                    continue
                r.raise_for_status()
                content_type=(r.headers.get("content-type") or "").lower()
                path=urlparse(current).path.lower()
                is_index=path.endswith((".xml",".xml.gz","/robots.txt"))
                accepted=(("xml" in content_type or "text/plain" in content_type)
                          if is_index else ("text/html" in content_type))
                if not accepted:
                    raise ValueError("unexpected content type for official evidence")
                return _bounded_official_body(r, is_html=not is_index)
    raise ValueError("official website redirect limit exceeded")


def _pick_priority_links(home: str, links: list[tuple[str, str]],
                         *, base_url: str | None = None) -> list[tuple[str, str]]:
    scored: list[tuple[int, str, str]] = []
    seen = {home}
    for href, anchor in links:
        href = (href or "").strip()
        if not href or href.lower().startswith(("#", "mailto:", "tel:", "javascript:", "data:")):
            continue
        # Secondary-page relative links must resolve from the actual page, not
        # the root homepage. Do not follow alternate protocols or outside sites.
        url = urljoin(base_url or home, href)
        parsed = urlparse(url)
        if parsed.scheme not in {"https", "http"} or not parsed.hostname:
            continue
        url = parsed._replace(fragment="").geturl()
        if not _same_domain(home, url):
            continue
        path_text = parsed.path.lower()
        anchor_text = str(anchor or "").lower()
        # A news/blog/recruitment URL remains non-product content even when
        # its anchor happens to say "Product innovation news". Otherwise a
        # 3-4 page crawl may skip the company's genuine product/sector page.
        if any(segment in path_text for segment in (
                "/blog/", "/blogs/", "/news/", "/career/", "/careers/",
                "/recruit", "/job/", "/jobs/")):
            continue
        score = 99
        kind = "other"
        # Destination path outranks a generic anchor (e.g. /contact with
        # visible text "Contact our team" must remain a contact page).
        # Within one path, specific /contact/procurement still wins.
        categories = ("procurement", "team", "contact", "sales",
                      "services", "products", "applications", "about", "distributor")
        hints_by_label=dict(PAGE_HINTS)
        for source in (path_text,anchor_text):
            for label in categories:
                if any(h in source for h in hints_by_label[label]):
                    score,kind=categories.index(label),label
                    break
            if score!=99:
                break
        if score == 99 or url in seen:
            continue
        seen.add(url)
        scored.append((score, url, kind))
    # For equally classified product links, prefer the company's product
    # overview ahead of a deep /antioxidants/grade.html item. A narrow crawl
    # otherwise misses the overview's published company inquiry mailbox.
    # Keep procurement/team/contact category priority unchanged.
    scored.sort(key=lambda x: (
        x[0],
        len([part for part in urlparse(x[1]).path.split("/") if part])
            if x[2]=="products" else 0,
        x[1],
    ))
    return [(url, kind) for _, url, kind in scored]


def _sector_product_priority(url: str, anchor: str = "") -> int:
    """Prioritize published application/sector catalogues, not news or careers.

    In a capped 3-5-page intake crawl, generic products landing pages and
    SEO articles often occupy every slot before a product-specific industry
    sector. This classifier only orders *actual same-domain links* already
    published on a fetched first-party page. It is not proof of buying intent.
    """
    path=urlparse(url).path.casefold()
    label=str(anchor or "").casefold()
    if any(part in path for part in (
        "/news/", "/blog/", "/recruit", "/tuyen-dung",
        "/tin-tuc/", "/bai-viet/", "/article/", "/career",
    )):
        return 0
    # Slugs and navigation headings used across Vietnamese/English/European
    # polymer/chemical SMEs. A sector page is more informative than the
    # parent index, but individual product URLs must not consume all pages.
    sector_slugs=(
        "nganh-nhua", "nganh-cao-su", "nganh-son-phu",
        "plastics", "polymers", "rubber", "masterbatch",
        "polyolefin", "antioxidant", "stabilizer",
        "coatings", "compounding", "plastic-additive",
    )
    if any(s in path for s in sector_slugs):
        return 2
    if any(s in label for s in (
        "ngành nhựa", "ngành cao su", "chất chống oxy hóa",
        "plastic additives", "rubber additives",
        "antioxidants", "polyolefins",
    )):
        return 1
    return 0


def _second_level_sector_links(home: str, page: dict,
                               queue: list[tuple[str,str]],
                               visited: set[str]) -> list[tuple[str,str]]:
    """Follow one genuine sector page from a company catalogue overview."""
    if page.get("page_type") not in {"products","applications"}:
        return []
    pending={url for url,_ in queue}
    candidates=[]
    for index,(href,anchor) in enumerate(page.get("links") or []):
        if not href or href.lower().startswith(
                ("mailto:","tel:","#","javascript:","data:")):
            continue
        resolved=urljoin(page["url"],href)
        parsed=urlparse(resolved)
        url=parsed._replace(fragment="").geturl()
        if not _same_domain(home,url) or url in visited or url in pending:
            continue
        priority=_sector_product_priority(url,anchor)
        if not priority:
            continue
        # When multiple sectors are equally specific, retain the order in
        # which the company itself publishes those links; alphabetic URLs
        # can incorrectly favor /nganh-cao-su/ over /nganh-nhua/.
        candidates.append((-priority,index,url,"products"))
    candidates.sort()
    return [(url,kind) for _,_,url,kind in candidates[:1]]


def _balanced_research_links(home: str, links: list[tuple[str, str]],
                             page_cap: int, *, homepage_has_channel: bool = False) -> list[tuple[str, str]]:
    """Reserve scarce site pages for BOTH a company channel and its products.

    The discovery worker used to read home/contact/team before products with
    the default three-page cap, leaving no genuine category/application
    evidence for its own downstream qualification. This ordering uses the
    exact same first-party links and the exact same page budget.
    """
    ordered=_pick_priority_links(home,links)
    if page_cap<3:
        # A two-page run has only one non-homepage slot. Preserve the
        # historical contact-first guarantee; an unverified homepage cannot
        # substitute a team page for the company's general entry channel.
        return sorted(ordered,key=lambda entry: 0 if entry[1]=="contact" else 1)
    chosen=[]
    # A dedicated procurement or vendor-contact page is more actionable
    # than a generic contact form. If the homepage *already* publishes a
    # concrete company channel, spend the remaining contact-slot on the
    # team page instead of rereading another generic contact page.
    # Category/application always retains its own slot.
    contact_groups=(
        ({"procurement"}, {"team"}, {"contact","sales"})
        if homepage_has_channel else
        ({"procurement"}, {"contact","sales"}, {"team"})
    )
    contact_pick=next(
        (group for group in contact_groups
         if any(entry[1] in group for entry in ordered)),
        {"team"},
    )
    for priority_group in (contact_pick, {"products","applications"}):
        options=[
            entry for entry in ordered
            if entry[1] in priority_group and entry not in chosen
        ]
        if homepage_has_channel and priority_group=={"products","applications"}:
            # When the homepage itself already publishes a company mailbox,
            # reserve the scarce product slot for a specific application
            # sector instead of a generic catalogue index.
            options.sort(key=lambda x:-_sector_product_priority(x[0]))
        if options: chosen.append(options[0])
    # A second optional sector page outranks an unrelated blog/careers link
    # without exceeding the original page budget.
    if homepage_has_channel:
        sectors=[
            entry for entry in ordered if entry not in chosen
            and entry[1] in {"products","applications"}
            and _sector_product_priority(entry[0])>0
        ]
        sectors.sort(key=lambda x:-_sector_product_priority(x[0]))
        if sectors: chosen.append(sectors[0])
    return chosen+[entry for entry in ordered if entry not in chosen]


def _second_level_contact_links(home: str, page: dict, pages: list[dict],
                                queue: list[tuple[str,str]],
                                visited: set[str]) -> list[tuple[str,str]]:
    """Find deeper same-domain contacts without increasing the page budget.

    If the homepage lists only a product/about page, a genuine /contact link
    on that page used to be ignored. Prefer its exact link over an unvisited
    generic about/team page. Do not displace a direct contact already queued.
    """
    if any(p["page_type"] in {"contact","procurement","sales","team"} for p in pages):
        return []
    if any(_published_company_channel(home,p["text"],p["links"]) for p in pages):
        return []
    queued={url for url,_ in queue}
    if any(kind in {"contact","procurement","sales"} for _,kind in queue):
        return []
    return [
        entry for entry in _pick_priority_links(
            home,page.get("links") or [],base_url=page["url"]
        )
        if entry[1] in {"contact","procurement","sales"}
        and entry[0] not in visited and entry[0] not in queued
    ][:1]


def _published_company_channel(home: str, text: str, links: list[tuple[str,str]]) -> bool:
    """Count only a plausible *company* channel before choosing a team page.

    Third-party email addresses, examples, phone-like ISO/CAS numbers and
    anonymous linked-in accounts do not justify skipping the contact page.
    """
    domain=(urlparse(home).hostname or "").lower().removeprefix("www.")
    if not domain:return False
    for email in EMAIL_RE.findall(text):
        if not _is_placeholder_email(email,home) and email.lower().rsplit("@",1)[-1]==domain:
            return True
    for href,_ in links:
        raw=str(href or "").strip()
        if raw.lower().startswith("mailto:"):
            email=raw[7:].split("?",1)[0].lower()
            if (EMAIL_RE.fullmatch(email) and not _is_placeholder_email(email,home)
                    and email.rsplit("@",1)[-1]==domain):
                return True
    # A valid labelled phone number can be a real company channel.
    return bool(
        re.search(r"\b(?:phone|telephone|tel|mobile|call|switchboard)\s*[:：\-]?\s*"
                  r"(?:\+\d[\d ()-]{7,}\d|\(\d{2,5}\)[\d ()-]{6,}\d)",
                  text,re.I)
    )


def _source_type(page_type: str) -> str:
    return {
        "homepage": "company_homepage", "contact": "company_contact_page",
        "procurement": "company_contact_page", "team": "company_team_page",
        "about": "company_team_page", "sales": "company_contact_page",
        "distributor": "company_distributor_page",
        "services": "company_contact_page",
        "products": "company_product_page",
    }.get(page_type, "company_homepage")


def _is_placeholder_email(value: str, page_url: str | None = None) -> bool:
    email = str(value or "").strip().lower()
    if not email:
        return False
    local, _, domain = email.partition("@")
    if local in {"yourname", "youremail", "email"}:
        return True
    if domain in {"example.com", "example.net", "example.org"}:
        # Test fixtures often use example.com as both website + mailbox domain.
        # In production, a real company website publishing an example.* mailbox
        # is template/demo data and must not become a contact channel.
        site = (urlparse(str(page_url or "")).hostname or "").lower().removeprefix("www.")
        return site != domain
    return False


def _is_placeholder_linkedin(value: str) -> bool:
    url = str(value or "").strip().lower().rstrip("/")
    return bool(re.search(r"linkedin\.com/(?:company/|in/)?(?:yourpage|your-page|companyname|company-name|username|profile)$", url))


def _is_placeholder_phone(value: str) -> bool:
    digits = re.sub(r"\D", "", str(value or ""))
    return digits in {"1234567890", "12345678900", "0123456789"}


def _contact_candidates(page: dict) -> list[dict]:
    """Conservative public contact extraction. It never guesses a person or a channel.

    Channels are paired only when page-local evidence is unambiguous. In
    particular, emails and phones are *not* paired by list index: company pages
    often publish HQ, branch, fax, mobile and department contacts in different
    orders. Ambiguous channels remain separate contact rows rather than being
    stitched into a false person/contact.
    """
    text = page["text"]
    email_hits=[(m.group(0),m.start(),m.end()) for m in EMAIL_RE.finditer(text) if not _is_placeholder_email(m.group(0), page.get("url"))]
    visible_emails={e.lower() for e,_,_ in email_hits}
    for href, anchor_text in page.get("links") or []:
        h=(href or "").strip()
        if not h.lower().startswith("mailto:"):
            continue
        email=h[7:].split("?",1)[0].strip()
        if not EMAIL_RE.fullmatch(email) or _is_placeholder_email(email, page.get("url")) or email.lower() in visible_emails:
            continue
        a=(anchor_text or "").strip()
        pos=text.find(a) if a else -1
        email_hits.append((email,pos,pos+len(a) if pos>=0 else -1))
        visible_emails.add(email.lower())
    # Header/footer templates often repeat the same mailbox several times.
    # Treat one published address as one channel before attempting any pairing.
    deduped_email_hits=[]
    seen_emails=set()
    for hit in email_hits:
        key=hit[0].lower()
        if key in seen_emails:
            continue
        seen_emails.add(key)
        deduped_email_hits.append(hit)
    email_hits=deduped_email_hits
    phones = [phone for phone in _phone_candidates(text) if not _is_placeholder_phone(phone)]
    phone_hits=[]
    phone_labels={}
    for phone in phones:
        positions=[m.start() for m in re.finditer(re.escape(phone),text)]
        if not positions:
            continue
        pos=positions[0]
        label=None
        # Prefer the occurrence that carries an explicit channel label. Header
        # and footer templates often repeat the same number, and the first/last
        # copy is not necessarily the most informative one.
        for candidate_pos in positions:
            before=text[max(0,candidate_pos-36):candidate_pos]
            lm=re.search(r"\b(mobile|phone|tel(?:ephone)?|call|contact)\s*[:\-]?\s*$",before,re.I)
            if lm:
                pos=candidate_pos
                label=lm.group(1).lower()
                break
        phone_hits.append((phone,pos,pos+len(phone)))
        if label:
            phone_labels[len(phone_hits)-1]=label
    linkedin_links = [
        urljoin(page["url"], href) for href, _ in page.get("links") or []
        if "linkedin.com/" in (href or "").lower() and not _is_placeholder_linkedin(urljoin(page["url"], href))
    ]
    explicit_whatsapp_numbers = set()
    for href, _ in page.get("links") or []:
        h=(href or "").strip()
        m=re.search(r"(?:https?://)?(?:wa\.me/|api\.whatsapp\.com/send\?phone=)(\+?\d{8,15})", h, re.I)
        if m:
            digits=re.sub(r"\D", "", m.group(1))
            if len(digits)>=8:
                explicit_whatsapp_numbers.add("+"+digits)
    if not email_hits and not phone_hits and not linkedin_links and not explicit_whatsapp_numbers:
        return []

    # Only pair an email with a phone when exactly one published phone is close
    # to that email. A page with multiple nearby phones is ambiguous by design.
    email_phone={}
    used_phone_indexes=set()
    # Pairing is allowed only on a page with one phone total. If a company
    # publishes several HQ/branch/mobile numbers, proximity is not sufficient
    # evidence that any one belongs to a particular mailbox. Keep channels
    # separate rather than creating a plausible-but-false contact.
    if len(phone_hits)==1:
        pi=0; phone,ps,pe=phone_hits[0]
        candidates=[]
        for ei,(email,es,ee) in enumerate(email_hits):
            if ps>=ee and ps-ee<=90:
                candidates.append((ps-ee,ei,email,es,ee))
        if len(candidates)==1:
            _,ei,_,_,_=candidates[0]
            email_phone[ei]=(phone,ps,pe); used_phone_indexes.add(pi)
    # A company header/contact strip that explicitly publishes one general
    # mailbox and one labelled Mobile channel is an unambiguous *company
    # gateway* pair, even if a separate switchboard Phone is also listed.
    # This does not claim a person identity; it only keeps the company's
    # referral channels together.
    general_email_indexes=[
        ei for ei,(email,_,_) in enumerate(email_hits)
        if PCS.is_general_email(email)
    ]
    labelled_mobile_by_number={}
    for pi,label in phone_labels.items():
        if label != "mobile":
            continue
        digits=re.sub(r"\D","",phone_hits[pi][0])
        labelled_mobile_by_number.setdefault(digits,pi)
    labelled_mobile_indexes=list(labelled_mobile_by_number.values())
    if (
        not email_phone
        and page.get("page_type") in {"homepage","contact"}
        and len(general_email_indexes)==1
        and len(labelled_mobile_indexes)==1
    ):
        ei=general_email_indexes[0]; pi=labelled_mobile_indexes[0]
        phone,ps,pe=phone_hits[pi]
        email_phone[ei]=(phone,ps,pe)
        used_phone_indexes.add(pi)

    raw_contacts=[]
    for ei,(email,es,ee) in enumerate(email_hits):
        phone,ps,pe=email_phone.get(ei,(None,-1,-1))
        raw_contacts.append((email,phone,es,ee,ps,pe,None))
    for pi,(phone,ps,pe) in enumerate(phone_hits):
        if pi not in used_phone_indexes:
            raw_contacts.append((None,phone,-1,-1,ps,pe,None))
    for linkedin in linkedin_links:
        raw_contacts.append((None,None,-1,-1,-1,-1,linkedin))
    visible_phone_digits={re.sub(r"\D","",phone) for phone,_,_ in phone_hits}
    for wa in sorted(explicit_whatsapp_numbers):
        if re.sub(r"\D","",wa) not in visible_phone_digits:
            raw_contacts.append((None,wa,-1,-1,-1,-1,None))

    out=[]
    for email,phone,es,ee,ps,pe,linkedin in raw_contacts:
        if email:
            anchor_pos=es; anchor_end=ee; anchor_value=email
        elif phone:
            anchor_pos=ps; anchor_end=pe; anchor_value=phone
        else:
            anchor_pos=-1; anchor_end=-1; anchor_value=None
        context = text[max(0,anchor_pos-120):anchor_end+120] if anchor_pos>=0 else ""
        role_match = None
        if context and anchor_pos >= 0:
            rel_anchor = anchor_pos - max(0, anchor_pos-120)
            preceding = [m for m in ROLE_HINT_RE.finditer(context) if m.start() <= rel_anchor]
            role_match = preceding[-1] if preceding else None
            if role_match:
                gap = max(0, rel_anchor - role_match.end())
                between = context[role_match.end():max(role_match.end(), rel_anchor)].lower()
                before_role = context[max(0, role_match.start() - 24):role_match.start()].lower()
                # Reject role keywords that sit inside an introductory prose sentence
                # (e.g. "...plant & production and procurement. Polyurethane Systems foo@...")
                # instead of serving as the direct heading for this mailbox.
                if (
                    gap > 64
                    or re.search(r"[.!?。！？](?:\s|$)", between)
                    or re.search(r"(?:,\s*(?:and\s+)?|\band\s+)$", before_role)
                    or re.search(
                        r"\b(contact us|contact info|home|about us|business unit|industries|products|careers?|"
                        r"corporate headquarters|company profile|certifications?|sitemap|agenc(?:y|ies)|branches?|head office)\b",
                        between,
                    )
                ):
                    role_match = None
        # Department-style and shared company email addresses identify their own
        # role more directly than a nearby page heading. Reuse lanjing_contact_priority
        # so info@ / contact@ / technical@ / purchasing@ / sales@ do not inherit
        # an adjacent section heading (e.g. a neighboring "Sales:" label).
        import lanjing_contact_priority as _PURPOSE
        email_local = (email or "").split("@", 1)[0].lower() if email else ""
        direct_mailbox_role = bool(email_local) and (
            email_local in _PURPOSE.GENERIC_INFO
            or email_local in _PURPOSE.OTHER_GENERIC
            or email_local in _PURPOSE.GENERIC_SALES
            or bool(_PURPOSE.SALES_MAILBOX_ALIAS.fullmatch(email_local))
            or bool(_PURPOSE.BUYER_ALIAS.fullmatch(email_local))
            or bool(_PURPOSE.TECH_ALIAS.fullmatch(email_local))
        )
        title = None if direct_mailbox_role else (role_match.group(1) if role_match else None)
        name=None
        if role_match:
            prefix=context[max(0,role_match.start()-80):role_match.start()]
            m=re.search(r"(?:(?:Mr|Ms|Mrs|Dr)\.?\s+)?([A-Z][A-Za-z.'-]+(?:\s+[A-Z][A-Za-z.'-]+){1,2})\s*[-,:]\s*$",prefix)
            if m: name=m.group(1)
        phone_digits=re.sub(r"\D","",phone or "")
        link_whatsapp=next((w for w in explicit_whatsapp_numbers if re.sub(r"\D","",w)==phone_digits),None) if phone_digits else None
        if explicit_whatsapp_numbers:
            whatsapp=link_whatsapp
        else:
            whatsapp=phone if phone and WHATSAPP_HINT_RE.search(text[max(0,ps-40):pe+40]) else None
        base={
            "name":name,"job_title":title,"department":None,
            "email":email,"phone":phone,"whatsapp":whatsapp,"linkedin":linkedin,
            "source_type":_source_type(page["page_type"]),"source_url":page["url"],
            # Preserve the actual section publishing this channel. Saving
            # only the first 500 page characters loses a footer/contact email
            # and prevents the later exact-source cached-channel check.
            # A mailto-only address is explicitly labelled as link evidence.
            "source_text":(context[:500] if context else
                           ("mailto:"+email if email else text[:500])),
        }
        from contact_identity_policy import enrich_candidate
        base = enrich_candidate(base)
        phone_label = None
        if phone:
            for pi,(pval,_,_) in enumerate(phone_hits):
                if pval == phone:
                    phone_label = phone_labels.get(pi)
                    break
        if (
            page.get("page_type") in {"homepage","contact"}
            and phone
            and phone_label in {"mobile","phone","tel","telephone","call","contact"}
            and not role_match
        ):
            base["is_gateway"] = True
            base["gateway_reason"] = f"official company {phone_label} channel"
        assessment=PCS.evaluate_contact(base,company_domain=urlparse(page["url"]).hostname)
        base.update({
            "role_type":assessment["role_type"],"role_reason":assessment["role_reason"],
            "role_signals_json":__import__("json").dumps(assessment["role_signals"],ensure_ascii=False),
            "confidence":assessment["confidence"],"confidence_reason":assessment["confidence_reason"],
            "verification_status":assessment["verification_status"],"verification_reason":assessment["verification_reason"],
            "verification_signals_json":__import__("json").dumps(assessment["verification_signals"],ensure_ascii=False),
            "is_gateway":assessment["is_gateway"],"gateway_reason":assessment["gateway_reason"],
        })
        out.append(base)
    return out


_TEAM_CARD_CLASSES = {
    "indurance-team-item", "team-content", "team-member", "team-member-card",
    "team-card", "staff-card", "employee-card", "person-card",
    "leadership-card", "management-card", "member-card",
}
_TEAM_VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img",
                   "input", "link", "meta", "param", "source", "wbr"}


class _TeamCardTree(HTMLParser):
    """Tiny bounded HTML tree to keep channels inside their actual team card."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = {"tag": "root", "attrs": {}, "children": []}
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        node = {"tag": tag, "attrs": dict(attrs), "children": []}
        self.stack[-1]["children"].append(node)
        if tag not in _TEAM_VOID_TAGS and len(self.stack) < 100:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        tag = tag.lower()
        for idx in range(len(self.stack) - 1, 0, -1):
            if self.stack[idx]["tag"] == tag:
                del self.stack[idx:]
                break

    def handle_data(self, data):
        if data.strip():
            self.stack[-1]["children"].append(data)


def _team_nodes(node):
    if isinstance(node, str):
        return
    yield node
    for child in node["children"]:
        yield from _team_nodes(child)


def _team_text(node):
    if isinstance(node, str):
        return node
    if node["tag"] in {"script", "style", "noscript"}:
        return ""
    return " ".join(" ".join(_team_text(c) for c in node["children"]).split())


def _team_classes(node):
    return {x.lower() for x in str(node["attrs"].get("class") or "").split()}


def _team_card_roots(node):
    if isinstance(node, str):
        return
    if node["tag"] in {"div", "article", "section", "li"} and (
        _team_classes(node) & _TEAM_CARD_CLASSES
    ):
        yield node
        return  # never read a second, nested "team-content" as a new person
    for child in node["children"]:
        yield from _team_card_roots(child)


def _plausible_person_name(value):
    words = str(value or "").strip().split()
    if not 2 <= len(words) <= 7 or len(value) > 120:
        return False
    if re.search(r"\d|@|https?://", value, re.I):
        return False
    if PCS.classify_role(value)["role_type"] != "unknown":
        return False
    if words[0].lower().strip(".") in {"our", "about", "meet", "contact", "team", "the"}:
        return False
    return sum(bool(re.search(r"[^\W\d_]", w, re.UNICODE)) for w in words) >= 2


def _team_contacts_from_html(page: dict) -> list[dict]:
    """Extract exactly one name/position and at most one personal inbox per card.

    Generic or departmental mailboxes are *company channels*, not that
    employee's address; keep them as separate _contact_candidates output.
    A card with multiple personal emails likewise has no safely assignable
    personal mailbox. LinkedIn is attached only from within this card.
    """
    # Contacts and about pages also commonly publish explicit staff cards.
    # This does not create additional network fetches: it reuses a page
    # already selected under the fixed research budget.
    if page.get("page_type") not in {"team", "procurement", "contact", "about", "homepage"}:
        return []
    html = str(page.get("html") or "")
    if not html:
        return []
    parser = _TeamCardTree()
    parser.feed(html[:300000])
    out = []
    for card in list(_team_card_roots(parser.root))[:60]:
        nodes = list(_team_nodes(card))
        names = []
        titles = []
        for node in nodes:
            tags = _team_classes(node)
            value = _team_text(node).strip()
            if not value or len(value) > 160:
                continue
            is_heading = bool(re.fullmatch(r"h[1-6]", node["tag"]))
            if is_heading and (
                not tags or any("name" in t or t=="title" for t in tags)
            ) and _plausible_person_name(value):
                names.append(value)
            if node["tag"] in {"span", "p", "div", "small", "h4", "h5", "h6"} and (
                any(any(part in t for part in
                        ("designation", "position", "job-title", "member-role",
                         "employee-role", "person-role", "team-role",
                         "staff-role", "member-title")) for t in tags)
                or (node["tag"] in {"span", "p", "h4", "h5", "h6"} and
                    PCS.classify_role(value)["role_type"] != "unknown"
                    and len(value) <= 90)
            ):
                titles.append(value)
        names = list(dict.fromkeys(names))
        titles = list(dict.fromkeys(titles))
        if len(names) != 1 or len(titles) != 1:
            continue
        name, title = names[0], titles[0]
        # Conflicting named cards and vague headings are not role evidence.
        if not _plausible_person_name(name):
            continue
        emails = {email.lower() for email in EMAIL_RE.findall(_team_text(card))
                  if not _is_placeholder_email(email, page["url"])}
        personal_links = []
        for node in nodes:
            if node["tag"] != "a":
                continue
            href=str(node["attrs"].get("href") or "")
            if href.lower().startswith("mailto:"):
                addr=href[7:].split("?", 1)[0].strip().lower()
                if EMAIL_RE.fullmatch(addr) and not _is_placeholder_email(addr,page["url"]):
                    emails.add(addr)
            elif "linkedin.com/in/" in href.lower():
                link=PCS.normalize_linkedin(urljoin(page["url"],href))
                if link:
                    personal_links.append(link)
        personal_emails=[
            e for e in emails
            if not PCS.is_general_email(e)
            and PCS.classify_role(email=e)["role_type"]=="unknown"
        ]
        # No personal address when a card publishes multiple addresses:
        # otherwise the card may have a shared department/group inbox.
        email=personal_emails[0] if len(emails)==1 and len(personal_emails)==1 else None
        linkedin=personal_links[0] if len(set(personal_links))==1 else None
        base={
            "name":name, "job_title":title, "department":None,
            "email":email, "phone":None, "whatsapp":None,
            "linkedin":linkedin, "source_type":"company_team_page",
            "source_url":page["url"],
            "source_text":f"{name} · {title}" + (f" · {email}" if email else ""),
        }
        assessment=PCS.evaluate_contact(base,company_domain=urlparse(page["url"]).hostname)
        base.update({
            "role_type":assessment["role_type"],"role_reason":assessment["role_reason"],
            "role_signals_json":__import__("json").dumps(assessment["role_signals"],ensure_ascii=False),
            "confidence":assessment["confidence"],"confidence_reason":assessment["confidence_reason"],
            "verification_status":assessment["verification_status"],"verification_reason":assessment["verification_reason"],
            "verification_signals_json":__import__("json").dumps(assessment["verification_signals"],ensure_ascii=False),
            "is_gateway":assessment["is_gateway"],"gateway_reason":assessment["gateway_reason"],
        })
        out.append(base)
    return out


def _dedupe_researched_contacts(contacts: list[dict]) -> list[dict]:
    """Merge the same public channel/person repeated across headers, footers and pages."""
    merged=[]
    for incoming in contacts:
        normalized_in=PCS.normalized_contact(incoming)
        existing=next(
            (x for x in merged if PCS._same_person(PCS.normalized_contact(x), normalized_in)),
            None,
        )
        if existing is None:
            merged.append(dict(incoming))
            continue
        for field in ("name","job_title","department","email","phone","whatsapp","linkedin"):
            if not existing.get(field) and incoming.get(field):
                existing[field]=incoming[field]
        if incoming.get("is_gateway"):
            existing["is_gateway"]=True
            if not existing.get("gateway_reason"):
                existing["gateway_reason"]=incoming.get("gateway_reason")
        if float(incoming.get("confidence") or 0) > float(existing.get("confidence") or 0):
            for field in (
                "role_type","role_reason","role_signals_json","confidence","confidence_reason",
                "verification_status","verification_reason","verification_signals_json",
                "source_type","source_url","source_text",
            ):
                if incoming.get(field) is not None:
                    existing[field]=incoming[field]
    return merged


def _official_named_hotline_contacts(page: dict) -> list[dict]:
    """Capture explicit named business hotline rows from fetched official HTML.

    Some SMEs publish 'Hotline: [person] - [phone]' rather than staff cards.
    Only a single, unambiguous person and phone in ONE visible p/li element
    qualify. Never infer purchasing responsibility, email or WhatsApp.
    """
    if page.get("page_type") not in {"homepage","contact","team","about"}:
        return []
    html=str(page.get("html") or "")
    if not html:
        return []
    parser=_TeamCardTree()
    parser.feed(html[:300000])
    results=[]
    seen=set()
    for node in _team_nodes(parser.root):
        if isinstance(node,str) or node["tag"] not in {"p","li"}:
            continue
        snippet=" ".join(_team_text(node).split())
        if len(snippet)>170 or not re.search(
            r"(?i)(?:\bhotline\b|liên hệ|người liên hệ|contact person)",snippet
        ):
            continue
        phones=_phone_candidates(snippet)
        if len(phones)!=1:
            continue
        phone=phones[0]
        before=snippet.split(phone,1)[0].strip()
        before=re.sub(
            r"(?i)^(?:hotline|liên hệ|người liên hệ|contact person)"
            r"(?:\s*\d{1,2})?\s*[:：\-–—]?\s*","",before).strip()
        before=re.sub(r"(?i)^(?:mr|ms|mrs)\.?\s+","",before)
        name=before.strip(" :：-–—,")
        words=name.split()
        if not _plausible_person_name(name) or not 2<=len(words)<=6:
            continue
        # A legal entity in ALL CAPS must never be mistaken for a person.
        if not all(
            len(word)>=2 and word[0].isupper() and
            any(char.islower() for char in word[1:])
            for word in words
        ):
            continue
        digits=re.sub(r"\D","",phone)
        if digits in seen:
            continue
        seen.add(digits)
        base={
            "name":name,"job_title":None,"department":None,
            "email":None,"phone":phone,"whatsapp":None,"linkedin":None,
            "source_type":_source_type(page["page_type"]),
            "source_url":page["url"],"source_text":snippet[:500],
        }
        assessment=PCS.evaluate_contact(
            base,company_domain=urlparse(page["url"]).hostname)
        base.update({
            "role_type":assessment["role_type"],
            "role_reason":assessment["role_reason"],
            "role_signals_json":__import__("json").dumps(
                assessment["role_signals"],ensure_ascii=False),
            "confidence":assessment["confidence"],
            "confidence_reason":assessment["confidence_reason"],
            "verification_status":assessment["verification_status"],
            "verification_reason":assessment["verification_reason"],
            "verification_signals_json":__import__("json").dumps(
                assessment["verification_signals"],ensure_ascii=False),
            "is_gateway":True,
            "gateway_reason":"named public company hotline; buying role not verified",
        })
        results.append(base)
        if len(results)>=8:
            break
    return results


def research_contacts(pages: list[dict]) -> dict:
    contacts: list[dict] = []
    for page in pages:
        contacts.extend(_team_contacts_from_html(page))
        contacts.extend(_official_named_hotline_contacts(page))
        # Structured person cards take precedence over page-global keyword
        # proximity. Merge later scraped email/LinkedIn channels *into* the
        # card when they exactly match, never vice versa: otherwise a correct
        # "Procurement Manager" title could be shortened to "Procurement".
        contacts.extend(_contact_candidates(page))
    contacts=_dedupe_researched_contacts(contacts)
    useful = [c for c in contacts if c.get("name") or (c.get("role_type") not in ("general", "unknown"))]
    if useful:
        status = "contact_found"
    elif contacts:
        status = "general_contact_only"
    else:
        status = "no_contact_found"
    return {"contacts": contacts, "contact_research_status": status}


def _official_page_address(home: str, address: str) -> bool:
    """No third-party sitemap entry, userinfo, custom ports or URL fragments."""
    try:
        candidate=urlparse(address)
        base=urlparse(home)
        return bool(
            candidate.scheme=="https" and candidate.hostname
            and not candidate.username and not candidate.password
            and candidate.port in (None,443)
            and candidate.hostname.lower().removeprefix("www.")
                ==(base.hostname or "").lower().removeprefix("www.")
            and not candidate.query and not candidate.fragment
            and len(address)<800
        )
    except ValueError:
        return False


def _sitemap_entries(document: str, home: str) -> tuple[list[str],list[str]]:
    """A sitemap is discovery only; never count XML text as first-party proof."""
    if len(document)>262144 or "<!DOCTYPE" in document.upper() or "<!ENTITY" in document.upper():
        return [],[]
    try:
        xml=ET.fromstring(document)
    except ET.ParseError:
        return [],[]
    root=xml.tag.rsplit("}",1)[-1]
    if root not in {"urlset","sitemapindex"}:
        return [],[]
    values=[]
    for item in xml.iter():
        if item.tag.rsplit("}",1)[-1]!="loc" or not item.text:
            continue
        value=item.text.strip()
        if _official_page_address(home,value) and value not in values:
            values.append(value)
        if len(values)>=100:
            break
    return (values,[]) if root=="urlset" else ([],[
        u for u in values if urlparse(u).path.lower().endswith(".xml")
    ])


def _official_403_fallback(home: str, fetch) -> tuple[list[tuple[str,str]],list[dict]]:
    """Limited sitemap discovery only after a genuine 403 homepage response.

    At most robots + sitemap + one sitemap index child. Every candidate
    document must be fetched again as HTML before it can become evidence.
    """
    errors=[]
    root=home.rstrip("/")
    robots_sitemap=[]
    disallowed=[]
    try:
        robots=fetch(root+"/robots.txt")
        if len(robots)>65536:
            raise ValueError("robots.txt too long")
        for line in robots.splitlines()[:400]:
            match=re.match(r"^\s*(Sitemap|Disallow)\s*:\s*(\S+)",line,re.I)
            if not match:
                continue
            tag,value=match.groups()
            if tag.lower()=="sitemap" and _official_page_address(home,value):
                if value not in robots_sitemap:
                    robots_sitemap.append(value)
            elif tag.lower()=="disallow" and value.startswith("/"):
                disallowed.append(value)
    except Exception as exc:
        errors.append({"url":root+"/robots.txt","error":str(exc)[:160]})
    if "/" in disallowed:
        errors.append({"url":root+"/robots.txt",
                       "error":"robots_disallow_all: do not crawl fallback pages"})
        return [],errors

    sitemap_list=(robots_sitemap[:1] or [root+"/sitemap.xml"])
    sitemap_list=[u for u in sitemap_list if _official_page_address(home,u)]
    found=[]
    idx=0
    while idx<len(sitemap_list) and idx<2:
        sitemap=sitemap_list[idx]
        idx+=1
        try:
            entries,nested=_sitemap_entries(fetch(sitemap),home)
            found+=entries
            if nested and len(sitemap_list)<2:
                # Prefer the page sitemap over image/news/media collections.
                filtered=[u for u in nested
                          if not re.search(r"image|video|news|tag|author",u,re.I)]
                sitemap_list.append(sorted(filtered or nested,
                                          key=lambda u:("page" not in u.lower(),u))[0])
        except Exception as exc:
            errors.append({"url":sitemap,"error":str(exc)[:160]})
    scored=_balanced_research_links(
        home,[(u,urlparse(u).path) for u in found],MAX_PAGES+4)
    filtered=[]
    for url,kind in scored:
        path=urlparse(url).path
        if (kind=="other" or any(path.startswith(rule) for rule in disallowed)
                or re.search(r"/(?:login|admin|account|cart|checkout)(?:/|$)",path,re.I)):
            continue
        filtered.append((url,kind))
    # When the official site publishes no usable sitemap, try only three
    # conventional public paths, not a domain dictionary scan.
    if not filtered:
        for slug,kind in (("contato/","contact"),("products/","products"),
                          ("contact/","contact")):
            url=root+"/"+slug
            if not any(urlparse(url).path.startswith(x) for x in disallowed):
                filtered.append((url,kind))
    return filtered[:3],errors


def _assert_safe_browser_dns(host: str) -> None:
    """Allow public DNS, or trusted Fake-IP TUN with independent public DoH.

    Shadowrocket/Xray Fake-IP may map EVERY ordinary public hostname to an
    RFC-2544 benchmarking address in 198.18.0.0/15. That is not an actual
    private destination. Only this specific TUN placeholder is eligible for
    a double public DNS-over-HTTPS cross-check; localhost, RFC1918, link-local
    and mixed/ambiguous results ALWAYS remain rejected.
    """
    import ipaddress
    import socket
    addresses=socket.getaddrinfo(host,443,type=socket.SOCK_STREAM)
    if not addresses:
        raise ValueError("official browser DNS lookup has no addresses")
    resolved={ipaddress.ip_address(item[4][0]) for item in addresses}
    if all(ip.is_global for ip in resolved):
        return
    fake_range=ipaddress.ip_network("198.18.0.0/15")
    if not all(ip in fake_range for ip in resolved):
        raise ValueError("official browser target has non-public DNS address")
    for endpoint in (
        "https://dns.google/resolve",
        "https://cloudflare-dns.com/dns-query",
    ):
        try:
            with httpx.Client(
                timeout=httpx.Timeout(4.0,connect=3.0),
                follow_redirects=False,
            ) as client:
                response=client.get(
                    endpoint,params={"name":host,"type":"A"},
                    headers={"accept":"application/dns-json"})
                response.raise_for_status()
                payload=response.json()
            if (not isinstance(payload,dict)
                    or payload.get("Status")!=0
                    or not isinstance(payload.get("Question"),list)
                    or not any(
                        str(q.get("name") or "").rstrip(".").lower()==host.lower()
                        for q in payload["Question"] if isinstance(q,dict))):
                raise ValueError("public DoH returned mismatched domain")
            public=[
                ipaddress.ip_address(ans["data"])
                for ans in payload.get("Answer") or []
                if isinstance(ans,dict) and ans.get("type")==1
            ]
            if not public or not all(addr.is_global for addr in public):
                raise ValueError("public DoH did not verify global addresses")
        except (httpx.HTTPError,ValueError,KeyError,TypeError) as exc:
            raise ValueError(
                "fake-ip network needs independent public DNS verification"
            ) from exc


def _render_official_page_in_ephemeral_browser(url: str) -> dict:
    """Fetch visible DOM text with isolated, short-lived Chromium via CDP.

    Use only after ordinary static HTML research has independently established
    this first-party domain, and only on a previously selected company URL.
    No personal browser profile/cookies/extensions. Reject redirects away from
    the official domain, credentials, custom ports and private DNS targets.
    Return browser-visible text; script source and guessed emails are NOT proof.
    """
    import asyncio
    import json
    import pathlib
    import subprocess
    import tempfile
    import urllib.request

    home=_canonical_home(url)
    if not _official_page_address(home,url):
        raise ValueError("invalid official browser-render target")
    host=urlparse(url).hostname
    _assert_safe_browser_dns(host)
    executable=next((
        x for x in (
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        ) if pathlib.Path(x).is_file()
    ),None)
    if not executable:
        raise RuntimeError("isolated headless Chromium is unavailable")

    async def render():
        import websockets  # optional local browser transport, no network API tokens
        with tempfile.TemporaryDirectory(prefix="lanjing_rendered_official_") as profile:
            proc=subprocess.Popen(
                [executable,"--headless=new","--disable-gpu",
                 "--disable-extensions","--disable-background-networking",
                 "--disable-sync","--no-first-run","--no-default-browser-check",
                 "--remote-debugging-port=0",
                 "--remote-debugging-address=127.0.0.1",
                 "--user-data-dir="+profile,"about:blank"],
                stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,start_new_session=True)
            try:
                ready=pathlib.Path(profile)/"DevToolsActivePort"
                # Startup under a headless launchd worker can lag an
                # interactive shell. The old 5.25s cap rejected healthy
                # browsers during heavy CRM runs.
                for _ in range(90):
                    if ready.exists():break
                    if proc.poll() is not None:
                        raise RuntimeError("isolated Chromium exited before DevTools")
                    await asyncio.sleep(.15)
                if not ready.exists():
                    raise TimeoutError(
                        "isolated Chromium startup timeout; "
                        "child_exit="+str(proc.poll()))
                port=int(ready.read_text().splitlines()[0])
                if not (1<=port<=65535):
                    raise ValueError("invalid local DevTools port")
                def page_target():
                    with urllib.request.urlopen(
                            f"http://127.0.0.1:{port}/json/list",timeout=3) as response:
                        return next(item for item in json.load(response)
                            if item.get("type")=="page"
                            and item.get("url")=="about:blank")
                target=await asyncio.to_thread(page_target)
                async with websockets.connect(
                        target["webSocketDebuggerUrl"],
                        open_timeout=3,close_timeout=1,max_size=2_000_000) as ws:
                    seq=0
                    async def command(method,params=None):
                        nonlocal seq
                        seq+=1
                        key=seq
                        await ws.send(json.dumps({
                            "id":key,"method":method,"params":params or {}}))
                        while True:
                            event=json.loads(await asyncio.wait_for(ws.recv(),timeout=6))
                            if event.get("id")!=key:
                                continue
                            if event.get("error"):
                                raise RuntimeError(
                                    "browser CDP "+method+" failed")
                            return event.get("result") or {}
                    await command("Page.enable")
                    nav=await command("Page.navigate",{"url":url})
                    if nav.get("errorText") or nav.get("isDownload"):
                        raise RuntimeError("official rendered navigation failed")
                    expression=(
                        "(() => ({url:location.href,"
                        "text:(document.body?.innerText||'').slice(0,400000),"
                        "links:[...document.querySelectorAll('a[href]')].slice(0,200)"
                        ".map(a=>[a.getAttribute('href'),(a.innerText||'').slice(0,160)])"
                        "}))()"
                    )
                    last=None
                    for _ in range(10):
                        await asyncio.sleep(.45)
                        evaluated=await command("Runtime.evaluate",{
                            "expression":expression,"returnByValue":True})
                        value=(evaluated.get("result") or {}).get("value")
                        if not isinstance(value,dict):
                            continue
                        final_url=str(value.get("url") or "")
                        if not _official_page_address(home,final_url):
                            raise ValueError("rendered page navigated outside official domain")
                        visible=str(value.get("text") or "")
                        last={"url":final_url,"page_type":"homepage",
                              "text":visible,"links":value.get("links") or []}
                        if visible and any(
                            address.lower().rsplit("@",1)[-1]==
                            (urlparse(home).hostname or "").lower().removeprefix("www.")
                            for address in EMAIL_RE.findall(visible)
                        ):
                            return last
                    return last or {}
            finally:
                try:
                    proc.terminate()
                    await asyncio.to_thread(proc.wait,3)
                except (OSError,subprocess.TimeoutExpired):
                    proc.kill()
                    await asyncio.to_thread(proc.wait,3)
    return asyncio.run(asyncio.wait_for(render(),timeout=36.0))


def confirm_published_mailbox_hints(research: dict, hinted_emails: list[str], *,
                                    fetcher=None, extra_pages: int = 2,
                                    allow_any_published: bool = False,
                                    allow_rendered: bool = False,
                                    rendered_fetcher=None) -> dict:
    """Independently corroborate existing CRM mailbox leads on official HTML.

    This is a bounded evidence-completion step: after an ordinary capped crawl,
    visit at most four company-linked pages plus two sitemap-derived pages.
    A separate, explicitly approved worker strategy may render ONE localized
    company homepage in an isolated temporary browser, to verify only visible
    DOM text after JavaScript runs. Imported email hints are NEVER proof on
    their own, and the final browser address must remain first-party.
    """
    pages=list(research.get("pages") or [])
    website=str(research.get("website") or "")
    home=_canonical_home(website)
    base_domain=(urlparse(home).hostname or "").lower().removeprefix("www.")
    hints=sorted({
        str(mail).strip().lower() for mail in hinted_emails
        if isinstance(mail,str) and EMAIL_RE.fullmatch(str(mail).strip())
        and str(mail).lower().rsplit("@",1)[-1]==base_domain
        and not _is_placeholder_email(mail,home)
    })[:4]
    if (not hints and not allow_any_published) or not pages:
        return {"pages":[],"contacts":[],"checked_urls":[],"errors":[]}
    def matched(page):
        url=str(page.get("url") or "")
        if not _official_page_address(home,url):
            return []
        seen={x.lower() for x in EMAIL_RE.findall(str(page.get("text") or ""))}
        for href,_ in page.get("links") or []:
            href=str(href or "")
            if href.lower().startswith("mailto:"):
                seen.add(href[7:].split("?",1)[0].strip().lower())
        return [mail for mail in hints if mail in seen]
    def records(page):
        matched_hints=matched(page)
        text=str(page.get("text") or "")
        # Existing Agent emails prioritize corroboration, but another
        # genuinely published same-domain mailbox is equally valid company
        # referral evidence. Never infer or invent an address.
        corporate_email_domain=(urlparse(home).hostname or "").lower().removeprefix("www.")
        all_visible={e.lower() for e in EMAIL_RE.findall(text)}
        for href,_ in page.get("links") or []:
            href=str(href or "")
            if href.lower().startswith("mailto:"):
                all_visible.add(href[7:].split("?",1)[0].strip().lower())
        other_official=sorted(
            e for e in all_visible
            if EMAIL_RE.fullmatch(e)
            and e.rsplit("@",1)[-1]==corporate_email_domain
            and not _is_placeholder_email(e,page.get("url"))
            and e not in matched_hints
        )[:3]
        entries=[]
        for mail in matched_hints+other_official:
            idx=text.lower().find(mail)
            excerpt=(text[max(0,idx-90):idx+len(mail)+120]
                     if idx>=0 else "Official mailto:"+mail)
            entries.append({
                "email":mail,"name":None,"job_title":None,
                "role_type":"general","is_gateway":True,
                "source_type":_source_type(page.get("page_type") or "homepage"),
                "source_url":page["url"],"source_text":excerpt[:500],
                "verification_status":"discovered",
            })
        return entries
    verified=[]
    for page in pages:
        if _official_page_address(home,str(page.get("url") or "")):
            verified.extend(records(page))
    if verified:
        return {"pages":[],"contacts":verified,"checked_urls":[],"errors":[]}
    if not extra_pages:
        return {"pages":[],"contacts":[],"checked_urls":[],"errors":[]}

    # Only follow links exposed by ALREADY fetched official HTML, not guessed
    # company URLs or third-party directories. Bound failures independently.
    used={str(pg.get("url") or "") for pg in pages}
    choices={}
    # A site may have its public contact/footer only on the localized
    # landing page (for example /en/), while an Agent-supplied /en/company/
    # article has the same branding but an incomplete contact widget.
    # Treat the locale landing URL as a NAVIGATION candidate, never as email
    # evidence until independently fetched. Only derive a 2-letter locale
    # root from a URL that was already fetched and independently accepted as
    # first-party evidence. The page budget stays unchanged.
    for page in pages:
        parent=str(page.get("url") or "")
        if not _official_page_address(home,parent):
            continue
        parts=[part for part in urlparse(parent).path.split("/") if part]
        if (parts and re.fullmatch(r"[a-z]{2}(?:-[a-z]{2})?",parts[0],re.I)):
            localized=urljoin(home,parts[0].lower()+"/")
            if localized not in used and _official_page_address(home,localized):
                choices[localized]=-1
        for href,_ in page.get("links") or []:
            candidate=urljoin(parent,str(href or "").strip())
            if not _official_page_address(home,candidate) or candidate in used:
                continue
            path=urlparse(candidate).path.lower()
            rank=(-1 if re.fullmatch(r"/[a-z]{2}(?:-[a-z]{2})?/",path) else
                  0 if "contact" in path else
                  1 if re.search(r"/products?(?:\.html|/|$)",path) else
                  2 if "about" in path else
                  3 if "sales" in path or "service" in path else
                  4 if "team" in path else
                  5 if "application" in path else 9)
            if rank>=9:
                continue
            choices[candidate]=min(rank,choices.get(candidate,99))
    fetched=[]
    checked=[]
    errors=[]
    fetch=fetcher or _default_fetch
    for url,_rank in sorted(choices.items(),key=lambda x:(x[1],x[0])):
        if len(checked)>=max(0,min(int(extra_pages),4)):
            break
        checked.append(url)
        try:
            html=fetch(url)
            text,links=_parse_html(html)
        except Exception as exc:
            errors.append({"url":url,"error":str(exc)[:180]})
            continue
        path=urlparse(url).path.lower()
        kind=("contact" if "contact" in path else
              "products" if "product" in path else
              "about" if "about" in path else
              "services" if "service" in path or "support" in path else
              "homepage")
        page={"url":url,"page_type":kind,"text":text,"links":links}
        entries=records(page)
        fetched.append(page)
        if entries:
            verified.extend(entries)
            break
    sitemap_checked=[]
    if not verified and extra_pages:
        # Site-owned robots/sitemap URLs are DISCOVERY hints, not evidence.
        # The existing sitemap helper enforces robots disallow and keeps
        # cross-domain URLs out. Only successfully fetched HTML can be proof.
        sitemap_links,sitemap_errors=_official_403_fallback(home,fetch)
        errors.extend(sitemap_errors)
        already=used|set(checked)
        for url,kind in sitemap_links:
            if len(sitemap_checked)>=2:
                break
            if url in already or not _official_page_address(home,url):
                continue
            sitemap_checked.append(url)
            try:
                html=fetch(url)
                text,links=_parse_html(html)
            except Exception as exc:
                errors.append({"url":url,"error":str(exc)[:180]})
                continue
            page={"url":url,"page_type":kind,"text":text,"links":links}
            fetched.append(page)
            entries=records(page)
            if entries:
                verified.extend(entries)
                break
    rendered_checked=[]
    rendered_errors=[]
    if not verified and hints and extra_pages and allow_rendered:
        # Only attempt dynamic DOM recovery for a first-party localized
        # homepage discovered by this crawl. A screenshot-visible footer may
        # be rendered by JavaScript and absent from raw HTTP HTML. Never scan
        # product pages or unverified third-party links in a browser.
        locale=next((
            u for u in checked
            if re.fullmatch(r"/[a-z]{2}(?:-[a-z]{2})?/",
                            urlparse(u).path.lower())
            and _official_page_address(home,u)
        ),None)
        if locale:
            rendered_checked.append(locale)
            try:
                browser=rendered_fetcher or _render_official_page_in_ephemeral_browser
                page=browser(locale)
                if page and _official_page_address(home,str(page.get("url") or "")):
                    found=records(page)
                    if found:
                        fetched.append(page)
                        verified.extend(found)
            except Exception as exc:
                rendered_errors.append({
                    "url":locale,"error":type(exc).__name__+":"+str(exc)[:110]})
    return {"pages":fetched,"contacts":verified,"checked_urls":checked,
            "sitemap_checked_urls":sitemap_checked,
            "rendered_checked_urls":rendered_checked,
            "rendered_errors":rendered_errors,"errors":errors+rendered_errors}


_RIANOX_AO_GRADE = re.compile(
    r"(?<![A-Za-z0-9])RIANOX\s*[-®™]?\s*(?:AO[-\s]*)?"
    r"(?P<grade>1010|1076|168|1098|245|3114|1035|626|686|1330)"
    r"(?![A-Za-z0-9])",
    re.I,
)


def _published_rianox_ao_aliases(text: str) -> dict[str,str]:
    """Map explicit first-party branded antioxidant grades to generic AO keys.

    Only a published 'RIANOX 1010' style *full brand + exact grade* is
    recognized; no bare numeric substring, claimed purchase orders, guessed
    chemistry or synthetic web evidence. The raw published term is retained.
    """
    aliases={}
    for match in _RIANOX_AO_GRADE.finditer(str(text or "")):
        code="AO-"+match.group("grade")
        aliases.setdefault(code,match.group(0))
    return aliases


def aggregate_product_matches(products, pages, combined):
    """Existing website product aggregation, independent of database engine."""
    matches: list[dict] = []
    product_keywords: set[str] = set()
    application_keywords: set[str] = set()
    # Exact branded grade aliases for the *matching layer* only.
    # Source pages remain untouched and include the literal named product.
    rianox_aliases=[
        _published_rianox_ao_aliases(page.get("text") or "")
        for page in pages
    ]
    for product in products:
        for term in PDS._json_list(product, "application_keywords_json"):
            if _application_keyword_found(term,combined):
                application_keywords.add(term)
        evidence_hits: list[dict] = []
        best = None
        rank = {"negative": 5, "strong": 4, "medium": 3, "weak": 2}
        for page,aliases in zip(pages,rianox_aliases):
            code=str(product.get("product_code") or "").strip().upper()
            brand_term=aliases.get(code)
            # The generic matcher recognizes AO-1010, not RIANOX 1010.
            # Add an exact AO key only when the corresponding branded grade
            # is literally present on this same first-party source page.
            match_text=(page["text"] + (" "+code if brand_term else ""))
            m=PDS.match_product(product,match_text)
            if not m:
                continue
            matched_terms=([brand_term] if brand_term and
                           not _application_keyword_found(code,page["text"])
                           else list(m.matched_terms))
            evidence_hits.append({
                "source_url": page["url"],
                "page_type": page["page_type"],
                "match_type": m.match_type,
                "reason": (f"first-party branded grade {brand_term} "
                           f"maps to generic antioxidant {code}; not purchase proof"
                           if brand_term else m.reason),
                "matched_terms": matched_terms,
                **({"published_grade_alias":brand_term,
                    "generic_grade_key":code} if brand_term else {}),
            })
            product_keywords.update(matched_terms)
            if best is None or rank.get(m.match_type, 0) > rank.get(best.match_type, 0):
                best = m
        if best:
            matches.append({
                "product_code": best.product_code,
                "match_type": best.match_type,
                "match_score": best.match_score,
                "reason": best.reason,
                "evidence_count": len(evidence_hits),
                "evidence": evidence_hits,
            })

    return matches, product_keywords, application_keywords


def research_website(website: str, products: list[dict], *, fetcher=None,
                     max_pages: int = DEFAULT_MAX_PAGES,
                     rescue_403: bool = False,
                     exact_official_hint: bool = False,
                     recovery_transport: bool = False,
                     research_focus: str = "", prior_page_urls=(), recovery_fetcher=None,
                     fetch_workers: int | None = None) -> dict:
    from shared_business_transport import enabled as shared_enabled, fetch as shared_fetch, error_class
    if recovery_fetcher is not None and fetcher is None:
        raise ValueError("Both isolated transport functions required")
    shared = (fetcher is None or recovery_fetcher is not None) and shared_enabled()
    standard_fetch=fetcher or _default_fetch
    pinned_fetch=recovery_fetcher or shared_fetch
    pinned = bool(recovery_transport)
    fallback_used = False
    strategy_lock = threading.Lock()
    def shared_strategy(url):
        nonlocal pinned,fallback_used
        with strategy_lock:
            use_pinned = pinned
        if use_pinned:return pinned_fetch(url)
        try:return standard_fetch(url)
        except Exception as original:
            with strategy_lock:
                if pinned:
                    return pinned_fetch(url)
                if fallback_used or not url.startswith("https://") or error_class(original) not in {"tls","certificate","timeout","dns"}:
                    raise
                fallback_used=True
            try:body=pinned_fetch(url)
            except Exception as fallback:
                raise ValueError("standard transport "+error_class(original)+"; pinned recovery: "+str(fallback)[:240]) from fallback
            with strategy_lock:
                pinned=True
            return body
    fetch = shared_strategy if shared else standard_fetch
    workers = _website_fetch_workers(fetch_workers, custom_fetcher=(fetcher is not None))
    cap = max(1, min(int(max_pages), MAX_PAGES))
    home = _canonical_home(website)
    if shared and recovery_transport and home.startswith("http://"):home="https://"+home[7:]
    if exact_official_hint and str(website).startswith("https://"):
        # An employee/agent-supplied path may lead to product evidence when
        # the homepage is unavailable. The path is not evidence until fetched.
        candidate=str(website)
        if _official_page_address(home,candidate) and urlparse(candidate).path not in ("","/"):
            home=candidate
    queue: list[tuple[str, str]] = [(home, "homepage")]
    visited: set[str] = set()
    pages: list[dict] = []
    errors: list[dict] = []

    headless_used = 0
    def _fetch_and_parse(target_url: str):
        nonlocal headless_used
        html_doc = fetch(target_url)
        parsed_text, parsed_links = _parse_html(html_doc)
        # Bounded read-only JS-SPA fallback: when a real public company webpage
        # returns an almost-empty shell (<300 chars), render once via ephemeral
        # unauthenticated headless Chrome (max 2 renders per site scan).
        if fetcher is None and len(parsed_text.strip()) < 300:
            with strategy_lock:
                can_render = headless_used < 2
                if can_render:
                    headless_used += 1
            if can_render:
                try:
                    import local_chrome_cdp as _CDP
                    rendered_html = _CDP.headless_fetch_html(target_url, timeout_seconds=25.0)
                    if rendered_html:
                        r_text, r_links = _parse_html(rendered_html)
                        if len(r_text.strip()) > len(parsed_text.strip()) + 150:
                            return rendered_html, r_text, r_links
                except Exception as _hexc:
                    import logging
                    logging.getLogger(__name__).warning("prospect_website_research headless fallback failed for %s: %s", target_url[:120], _hexc)
        return html_doc, parsed_text, parsed_links

    while queue and len(pages) < cap and (not shared or len(visited)<cap+2):
        remaining_pages = cap - len(pages)
        remaining_visits = (cap + 2 - len(visited)) if shared else remaining_pages
        if not pages or workers <= 1:
            batch_size = 1
        elif len(pages) == 1 and remaining_pages >= 3:
            # Reserve 1 slot for second-level contact/sector links discovered on wave 1.
            batch_size = min(workers, remaining_pages - 1, remaining_visits)
        else:
            batch_size = min(workers, remaining_pages, remaining_visits)
        batch_size = max(1, batch_size)

        wave: list[tuple[str, str]] = []
        while queue and len(wave) < batch_size:
            cand_url, cand_type = queue.pop(0)
            if cand_url in visited:
                continue
            visited.add(cand_url)
            wave.append((cand_url, cand_type))
        if not wave:
            continue

        wave_outcomes: list[tuple[str, str, tuple | None, Exception | None]] = []
        if len(wave) == 1:
            u0, pt0 = wave[0]
            try:
                wave_outcomes.append((u0, pt0, _fetch_and_parse(u0), None))
            except Exception as exc:
                wave_outcomes.append((u0, pt0, None, exc))
        else:
            with ThreadPoolExecutor(max_workers=len(wave), thread_name_prefix="crm-web-fetch") as pool:
                futs = [(u, pt, pool.submit(_fetch_and_parse, u)) for u, pt in wave]
                for u, pt, fut in futs:
                    try:
                        wave_outcomes.append((u, pt, fut.result(), None))
                    except Exception as exc:
                        wave_outcomes.append((u, pt, None, exc))

        for url, page_type, parsed, exc in wave_outcomes:
            if exc is not None:
                errors.append({"url":url,"error":str(exc),"error_class":error_class(exc)} if shared else {"url":url,"error":str(exc)})
                if shared and page_type=="homepage" and not pages and error_class(exc) in {"tls","certificate","timeout","dns","http403","http404"}:
                    h=urlparse(url).hostname or ""
                    alt=("https://"+h[4:]+"/" if h.startswith("www.") else "https://www."+h+"/") if h else ""
                    if alt and alt not in visited and not any(q[0]==alt for q in queue):
                        queue.append((alt,"homepage"))
                if (rescue_403 and page_type=="homepage" and not pages
                        and "403" in str(exc)):
                    candidates,discovery_errors=_official_403_fallback(
                        _canonical_home(home),fetch)
                    errors+=discovery_errors
                    # A successful sitemap is not evidence: only subsequently
                    # fetched HTML from same-domain pages can enter pages[].
                    queue[:0]=[(u,k) for u,k in candidates if u not in visited]
                continue
            if len(pages) >= cap:
                break
            html, text, links = parsed
            pages.append({"url": url, "page_type": page_type, "text": text, "links": links, "html": html})
            if page_type == "homepage":
                homepage_has_channel=_published_company_channel(home,text,links)
                ordered=_balanced_research_links(home, links, cap, homepage_has_channel=homepage_has_channel)
                if research_focus in {"business_evidence","named_contact"}:
                    # Reuse existing evidence and prioritize a new original page
                    # for the missing prerequisite, within the existing cap.
                    known=set(prior_page_urls)
                    kinds=({"products","applications"} if research_focus=="business_evidence" else {"procurement","team"})
                    ordered=sorted(ordered,key=lambda x:(x[1] not in kinds,x[0] in known))
                    complement=({"procurement","team","contact"} if research_focus=="business_evidence" else {"products","applications"})
                    if cap>=3 and ordered and ordered[0][1] in kinds:
                        other=next((x for x in ordered[1:] if x[1] in complement and x[0] not in known),None)
                        if other:
                            ordered.remove(other);ordered.insert(1,other)
                for candidate in ordered:
                    if candidate[0] not in visited and candidate not in queue:
                        queue.append(candidate)
            elif len(pages) < cap:
                # Adaptive link discovery uses the same original page cap and only
                # URLs actually published on a previously fetched company page.
                # New contact page goes ahead of lower-value About/Team leftovers.
                deeper = _second_level_contact_links(home,pages[-1],pages,queue,visited)
                if deeper:
                    queue[:0] = deeper
                # A genuine product index frequently links to the sector-specific
                # catalogue one level down. Give it one reserved chance before
                # unrelated SEO articles/recruitment pages consume the cap.
                sectors=_second_level_sector_links(home,pages[-1],queue,visited)
                if sectors:
                    queue[:0]=sectors

    combined = "\n".join(p["text"] for p in pages)
    contact_research = research_contacts(pages)
    if not pages and errors:
        contact_research["contact_research_status"] = "needs_manual_review"
    import prospect_business_identity as BUSINESS
    identity = BUSINESS.classify_pages(pages)
    # A served-industry page must not establish the company's own production.
    primary_text = "\n".join(p["text"] for p in pages
                             if not BUSINESS._industry_page(p))
    company_type = (identity["primary_business"]
                    or PDS.classify_company_type(primary_text))
    if (company_type in ("masterbatch", "compounder")
            and not identity["own_downstream_confirmed"]
            and not identity["own_downstream_product_page"]):
        # Homepage navigation may repeat /industries/masterbatch/.
        # That word is not proof of the company's own production.
        company_type = None
    company_type_evidence = None
    email_sources: dict[str, set[str]] = {}
    phone_sources: dict[str, set[str]] = {}
    for page in pages:
        if company_type and company_type_evidence is None and PDS.classify_company_type(page["text"]) == company_type:
            company_type_evidence = {"source_url": page["url"], "page_type": page["page_type"]}
        for email in EMAIL_RE.findall(page["text"]):
            if not _is_placeholder_email(email, page.get("url")):
                email_sources.setdefault(email, set()).add(page["url"])
        for href,_ in page.get("links") or []:
            h=(href or "").strip()
            if h.lower().startswith("mailto:"):
                email=h[7:].split("?",1)[0].strip()
                if EMAIL_RE.fullmatch(email) and not _is_placeholder_email(email, page.get("url")):
                    email_sources.setdefault(email, set()).add(page["url"])
        for phone in _phone_candidates(page["text"]):
            if _is_placeholder_phone(phone):
                continue
            clean = " ".join(phone.split())
            phone_sources.setdefault(clean, set()).add(page["url"])
    emails = sorted(email_sources)
    phones = sorted(phone_sources)

    linkedin = None
    linkedin_source_url = None
    for page in pages:
        for href, _ in page.get("links") or []:
            if "linkedin.com/" in (href or "").lower():
                candidate_linkedin = urljoin(page["url"], href)
                if _is_placeholder_linkedin(candidate_linkedin):
                    continue
                linkedin = candidate_linkedin
                linkedin_source_url = page["url"]
                break
        if linkedin:
            break

    matches, product_keywords, application_keywords = aggregate_product_matches(products,pages,combined)

    if company_type == BUSINESS.EQUIPMENT_TYPE:
        # Machine applications are not buyer-side additive requirements.
        matches = []
        application_keywords = set()
        company_type_evidence = identity.get("primary_evidence") or company_type_evidence
    return {
        "website": home,
        "pages": pages,
        "errors": errors,
        "company_type": company_type,
        "company_type_evidence": company_type_evidence,
        "business_identity": identity,
        "served_industries": identity["served_industries"],
        "emails": emails,
        "email_evidence": [{"value": k, "source_urls": sorted(v)} for k, v in sorted(email_sources.items())],
        "phones": phones,
        "phone_evidence": [{"value": k, "source_urls": sorted(v)} for k, v in sorted(phone_sources.items())],
        "linkedin_url": linkedin,
        "linkedin_source_url": linkedin_source_url,
        "product_keywords": sorted(product_keywords),
        "application_keywords": sorted(application_keywords),
        "matches": matches,
        "contacts": contact_research["contacts"],
        "contact_research_status": contact_research["contact_research_status"],
        "official_team_contact_yield": {
            "pages_used": len(pages), "page_cap": cap,
            "team_or_procurement_pages": sum(
                pg["page_type"] in {"team", "procurement"} for pg in pages
            ),
            "named_role_contacts": sum(
                bool(c.get("name") and c.get("job_title"))
                and c.get("source_type") == "company_team_page"
                for c in contact_research["contacts"]
            ),
            "named_role_with_personal_email": sum(
                bool(c.get("name") and c.get("job_title") and c.get("email"))
                and c.get("source_type") == "company_team_page"
                for c in contact_research["contacts"]
            ),
            "role_is_not_proof_of_purchase": True,
            "no_budget_expansion": True,
            "no_outbound_authority": True,
        },
        "combined_text": combined,
    }


def persist_researched_contacts(conn, candidate_id: str, research: dict) -> list[dict]:
    """Persist discovered public contacts without granting CRM/outbound authority."""
    saved = []
    saved_ids = set()
    for contact in research.get("contacts") or []:
        row=PCS.upsert_contact(conn, candidate_id, contact)
        if row["id"] not in saved_ids:
            saved.append(row); saved_ids.add(row["id"])
    status = research.get("contact_research_status") or ("contact_found" if saved else "no_contact_found")
    conn.execute(
        "UPDATE prospect_candidates SET contact_research_status=?,updated_at=? WHERE id=?",
        (status, __import__("db").now_str(), candidate_id),
    )
    conn.commit()
    return saved
