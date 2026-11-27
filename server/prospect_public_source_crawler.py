"""Bounded public source crawler shared by directory-style Discovery providers.

DS-03A adds exactly one safe internal-profile hop:
  list/directory page -> same-site public profile -> external company website

It never logs in, bypasses anti-bot controls, follows private APIs, or crawls
recursively. Source/profile hosts are evidence only and can never be returned as
company candidates.
"""
from __future__ import annotations

import ipaddress
import hashlib
import re
from html import unescape
from urllib.parse import urljoin, urlparse
from urllib.request import Request, urlopen

import prospect_discovery_service as PDS

DEFAULT_LIMIT = 12
MAX_DIRECTORY_PAGES = 2
MAX_INTERNAL_PROFILES = 6
MAX_BYTES = 1_000_000
FETCH_TIMEOUT = 10
UA = "Mozilla/5.0 (compatible; LuokeProspectResearch/3.0)"

_UTILITY_HOST_SUFFIXES = (
    "facebook.com", "instagram.com", "linkedin.com", "youtube.com",
    "youtu.be", "twitter.com", "x.com", "t.me", "telegram.me",
    "whatsapp.com", "wa.me", "goo.gl", "google.com", "googleapis.com",
    "maps.app.goo.gl", "pinterest.com", "tiktok.com", "wordpress.org",
    "allaboutcookies.org", "oil-price.net", "lin.ee", "rxglobal.com",
    "relx.com", "informamarkets.com", "informamarkets-info.com",
    "makeinindia.com", "indextb.com", "plastindia.org",
)
_TWO_LEVEL_PUBLIC_SUFFIXES = {
    "co.th", "com.vn", "com.tw", "co.in", "org.in", "gov.in", "ac.in",
    "co.uk", "org.uk", "com.au", "com.sg", "com.my", "co.jp", "co.kr",
}
_COMPANY_LABEL_RE = re.compile(
    r"(?i)\b(?:co\.?\s*,?\s*ltd\.?|company|corp(?:oration)?|inc\.?|"
    r"ltd\.?|limited|llc|pvt\.?|private|gmbh|s\.?a\.?|group|industr(?:y|ies)|"
    r"enterprise|enterprises|holdings?)\b"
)
_INDUSTRY_COMPANY_RE = re.compile(
    r"(?i)\b(?:polymer|polymers|plastic|plastics|masterbatch|chemical|chemicals|"
    r"cable|wire|rubber|packaging|material|materials|resin|resins|additive|"
    r"additives|colour|color|compound|compounds)\b"
)
_NONCOMPANY_LABEL_RE = re.compile(
    r"(?i)\b(?:government|govt|foundation|association|council|chamber|institute|"
    r"university|event|expo|exhibition|trade\s+fair|privacy|accessibility|policy|"
    r"partner|sponsor|media|magazine|jobs?|digital\s+india|make\s+in\s+india)\b"
)
_PROFILE_NEGATIVE_HINTS = (
    "warning", "enquiry", "inquiry", "form", "manual", "register",
    "registration", "book-", "visitor", "visa", "privacy", "terms",
    "about-", "news", "contact",
)
_URL_LABEL_RE = re.compile(r"(?i)^(?:https?://)?(?:www\.)?[a-z0-9.-]+\.[a-z]{2,}(?:/.*)?$")
_SKIP_EXTENSIONS = (
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".zip",
    ".rar", ".jpg", ".jpeg", ".png", ".gif", ".svg", ".webp", ".mp4",
    ".mp3",
)
_PROFILE_HINTS = (
    "exhibitor", "member", "company", "profile", "detail", "listing",
    "supplier", "vendor", "participant", "entrepreneur",
)
_PROFILE_LABEL_HINTS = (
    "view more", "view details", "details", "profile", "read more",
    "company info", "company profile",
)
_NAV_LABELS = {
    "home", "about", "contact", "contact us", "membership", "members",
    "exhibitors", "exhibitor list", "exhibitor profile", "exhibitors profile",
    "exhibitor’s profile", "exhibitors’ profile", "visitor", "visitors",
    "visitor profile", "visitor’s profile", "news", "download", "downloads",
    "login", "register", "registration", "privacy", "terms", "next", "previous",
}


def _fetch(url: str) -> str:
    req = Request(url, headers={"User-Agent": UA, "Accept": "text/html"})
    with urlopen(req, timeout=FETCH_TIMEOUT) as response:
        return response.read(MAX_BYTES).decode("utf-8", "ignore")


def _text(raw: str) -> str:
    raw = re.sub(
        r"<script\b[^>]*>.*?</script>|<style\b[^>]*>.*?</style>",
        " ", raw, flags=re.I | re.S,
    )
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", raw)).split())


def _host(url: str) -> str:
    host = (urlparse(url).hostname or "").strip().lower().rstrip(".")
    return host[4:] if host.startswith("www.") else host


def _is_public_http(url: str) -> bool:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False
    host = parsed.hostname.strip().lower()
    if not re.fullmatch(r"[a-z0-9.-]+", host):
        return False
    if host in {"localhost", "localhost.localdomain"}:
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True
    return not (
        ip.is_private or ip.is_loopback or ip.is_link_local
        or ip.is_reserved or ip.is_unspecified or ip.is_multicast
    )


def _site_key(url: str) -> str:
    host = _host(url)
    parts = [part for part in host.split(".") if part]
    if len(parts) < 2:
        return host
    last_two = ".".join(parts[-2:])
    if last_two in _TWO_LEVEL_PUBLIC_SUFFIXES and len(parts) >= 3:
        return ".".join(parts[-3:])
    return last_two


def _same_site(a: str, b: str) -> bool:
    return bool(_site_key(a)) and _site_key(a) == _site_key(b)


def _utility_external(url: str) -> bool:
    host = _host(url)
    if host in {"tel", "email", "mail"}:
        return True
    if ".gov." in host or host.endswith(".gov"):
        return True
    return any(host == suffix or host.endswith("." + suffix) for suffix in _UTILITY_HOST_SUFFIXES)


def _platform_external(url: str, label: str) -> bool:
    host = _host(url)
    quality = PDS.company_identity_quality(label or host, host)
    return bool(quality.get("platform_signal"))


def _label_matches_domain(url: str, label: str) -> bool:
    compact_label = re.sub(r"[^a-z0-9]", "", (label or "").lower())
    stem = _host(url).split(".", 1)[0]
    compact_stem = re.sub(r"[^a-z0-9]", "", stem)
    return bool(
        len(compact_stem) >= 4
        and (compact_stem in compact_label or compact_label in compact_stem)
    )


def _direct_company_link(
    url: str, label: str, *, empty_link_count: int, source_type: str,
) -> bool:
    low = (label or "").strip().lower()
    if not low:
        # Logo-only association member pages (e.g. TBIA) commonly expose
        # company websites as empty image anchors. Do not generalize this to
        # exhibition/footer logo walls.
        return source_type == "association_directory" and empty_link_count >= 3
    if _NONCOMPANY_LABEL_RE.search(label or ""):
        return False
    if low in {"website", "official website", "web site", "homepage"} or " website" in low:
        return True
    if _URL_LABEL_RE.match(low):
        return True
    if _COMPANY_LABEL_RE.search(label):
        return True
    return bool(_INDUSTRY_COMPANY_RE.search(label or "") and _label_matches_domain(url, label))


def _skip_resource(url: str) -> bool:
    path = urlparse(url).path.lower()
    return any(path.endswith(ext) for ext in _SKIP_EXTENSIONS)


def _root(url: str) -> str:
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}/"


def _anchors(html: str, base_url: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for href, label_html in re.findall(
        r'<a\b[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>',
        html, flags=re.I | re.S,
    ):
        url = urljoin(base_url, unescape(href).strip())
        if not _is_public_http(url) or _skip_resource(url):
            continue
        label = _text(label_html)[:180]
        if not label:
            alt = re.search(r'\b(?:alt|title)=["\']([^"\']+)["\']', label_html, re.I)
            if alt:
                label = " ".join(unescape(alt.group(1)).split())[:180]
        out.append((url, label))
    return out


def _source_context_for_url(html: str, base_url: str, target_url: str) -> dict:
    """Extract bounded same-page company context around one external link.

    This is intentionally low-cost metadata for DS-04 prefiltering; it does not
    fetch the target website. Prefer a containing exhibitor/member block, then
    fall back to a small local window.
    """
    target = urlparse(target_url)._replace(fragment="").geturl()
    anchor_re = re.compile(
        r'<a\b[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>',
        re.I | re.S,
    )
    match = None
    for candidate in anchor_re.finditer(html or ""):
        resolved = urljoin(base_url, unescape(candidate.group(1)).strip())
        resolved = urlparse(resolved)._replace(fragment="").geturl()
        if resolved == target:
            match = candidate
            break
    if not match:
        return {}

    start, end = match.start(), match.end()
    block = ""
    article_start = (html or "").rfind("<article", 0, start)
    article_end = (html or "").find("</article>", end)
    if article_start >= 0 and article_end >= 0 and article_end + 10 - article_start <= 30000:
        block = (html or "")[article_start:article_end + 10]
    else:
        member_start = (html or "").rfind('<div class="single-member-div', 0, start)
        if member_start >= 0 and start - member_start <= 12000:
            next_member = (html or "").find("<!-- Start single member -->", end)
            stop = next_member if next_member >= 0 and next_member - member_start <= 24000 else min(len(html or ""), end + 5000)
            block = (html or "")[member_start:stop]
    if not block:
        block = (html or "")[max(0, start - 1800):min(len(html or ""), end + 1400)]

    company_name = ""
    for pattern in (
        r'class=["\'][^"\']*gs-member-name[^"\']*["\'][^>]*>(.*?)</',
        r'<h3\b[^>]*>(.*?)</h3>',
        r'<h4\b[^>]*>(.*?)</h4>',
    ):
        found = re.search(pattern, block, re.I | re.S)
        if found:
            company_name = _text(found.group(1))[:180]
            if company_name:
                break

    country_clue = ""
    found_country = re.search(
        r'class=["\'][^"\']*\bcountry\b[^"\']*["\'][^>]*>(.*?)</',
        block, re.I | re.S,
    )
    if found_country:
        country_clue = _text(found_country.group(1))[:80]

    return {
        "source_context_text": _text(block)[:2000],
        "source_company_name": company_name or None,
        "source_country_clue": country_clue or None,
    }


def _profile_score(url: str, label: str, source_url: str) -> int:
    if not _same_site(url, source_url):
        return -100
    parsed = urlparse(url)
    clean = parsed._replace(fragment="").geturl()
    if clean.rstrip("/") == source_url.rstrip("/"):
        return -100
    source_parsed = urlparse(source_url)
    if (
        parsed.path.rsplit("/", 1)[-1]
        and parsed.path.rsplit("/", 1)[-1] == source_parsed.path.rsplit("/", 1)[-1]
        and not parsed.query
    ):
        # Alternate-language or mirrored list page, not an individual profile.
        return -100
    path_query = (parsed.path + "?" + parsed.query).lower()
    if any(token in path_query for token in _PROFILE_NEGATIVE_HINTS):
        return -100
    low_label = (label or "").strip().lower()
    if _NONCOMPANY_LABEL_RE.search(label or ""):
        return -100
    score = 0
    if any(h in path_query for h in _PROFILE_HINTS):
        score += 5
    if re.search(r"(?:^|[?&])(id|cid|company_id|member_id|exhibitor_id)=", parsed.query, re.I):
        score += 3
    if any(h in low_label for h in _PROFILE_LABEL_HINTS):
        score += 3
    if low_label and low_label not in _NAV_LABELS and 3 <= len(low_label) <= 120:
        score += 1
    if low_label in _NAV_LABELS:
        score -= 7
    return score


def _external_rows(
    *, html: str, page_url: str, source_url: str, source_title: str,
    source_type: str, provider_id: str, country: str, product_codes: list[str],
    seen: set[str], limit: int, discovery_path: str, profile_url: str | None,
    diagnostics: dict,
) -> list[dict]:
    rows: list[dict] = []
    page_text = _text(html)[:1200]
    anchors = [
        (url, label) for url, label in _anchors(html, page_url)
        if not _same_site(url, source_url)
    ]
    empty_link_count = sum(1 for _, label in anchors if not (label or "").strip())
    for url, label in anchors:
        if _utility_external(url) or _platform_external(url, label):
            diagnostics["utility_links_blocked"] += 1
            continue
        if discovery_path == "direct_external":
            if not _direct_company_link(
                url, label, empty_link_count=empty_link_count, source_type=source_type,
            ):
                diagnostics["noncompany_external_links_blocked"] += 1
                continue
        else:
            low = (label or "").strip().lower()
            if not (
                low in {"website", "official website", "web site", "homepage"}
                or " website" in low
                or _URL_LABEL_RE.match(low)
                or _COMPANY_LABEL_RE.search(label or "")
                or (not low and source_title and source_title.lower() not in _PROFILE_LABEL_HINTS)
            ):
                diagnostics["noncompany_external_links_blocked"] += 1
                continue
        root = _root(url)
        if root in seen:
            continue
        seen.add(root)
        title = source_title or label or _host(url)
        context = _source_context_for_url(html, page_url, url)
        rows.append({
            "title": title[:180],
            "url": root,
            "description": page_text,
            "provider": provider_id,
            "source_type": source_type,
            "source_url": source_url,
            "profile_url": profile_url,
            "discovery_path": discovery_path,
            "country": country,
            "product_codes": list(product_codes),
            "source_context_text": context.get("source_context_text"),
            "source_company_name": context.get("source_company_name"),
            "source_country_clue": context.get("source_country_clue"),
        })
        if len(rows) >= limit:
            break
    return rows


def crawl(
    *, directory_urls: list[str], country: str, product_codes: list[str],
    provider_id: str, source_type: str, limit: int = DEFAULT_LIMIT, fetcher=None, scan_cursor=None,
) -> dict:
    fetch = fetcher or _fetch
    limit = max(1, min(int(limit), DEFAULT_LIMIT))
    out: list[dict] = []
    seen: set[str] = set()
    diagnostics = {
        "directory_pages_attempted": 0,
        "directory_pages_succeeded": 0,
        "directory_pages_failed": 0,
        "internal_profiles_considered": 0,
        "internal_profiles_fetched": 0,
        "internal_profiles_failed": 0,
        "direct_external_candidates": 0,
        "profile_external_candidates": 0,
        "utility_links_blocked": 0,
        "noncompany_external_links_blocked": 0,
        "errors": [],
        "limits": {
            "directory_pages": MAX_DIRECTORY_PAGES,
            "internal_profiles": MAX_INTERNAL_PROFILES,
            "candidate_limit": limit,
            "bytes_per_page": MAX_BYTES,
            "timeout_seconds": FETCH_TIMEOUT,
            "max_total_fetches": MAX_DIRECTORY_PAGES + MAX_INTERNAL_PROFILES,
        },
    }
    profile_budget = MAX_INTERNAL_PROFILES
    incremental = scan_cursor is not None
    entry_key=hashlib.sha256("\n".join(directory_urls).encode()).hexdigest()
    cursor=scan_cursor or {}
    if cursor.get("entry_key")!=entry_key or cursor.get("cycle_complete"):
        cursor={}
    def valid_page(url):
        return _is_public_http(url) and any(_same_site(url,entry) for entry in directory_urls)
    pending=list(dict.fromkeys(x for x in (cursor.get("pending_pages") or directory_urls) if valid_page(x)))[:256] if incremental else list(directory_urls[:MAX_DIRECTORY_PAGES])
    completed_pages=set(cursor.get("completed_pages") or []) if incremental else set()
    completed_profiles=set(cursor.get("completed_profiles") or []) if incremental else set()
    if incremental: seen.update(cursor.get("seen_roots") or [])
    for source_url in pending[:MAX_DIRECTORY_PAGES]:
        if not _is_public_http(source_url):
            diagnostics["directory_pages_failed"] += 1
            diagnostics["errors"].append({"url": source_url, "error": "non_public_url"})
            continue
        diagnostics["directory_pages_attempted"] += 1
        try:
            html = fetch(source_url)
        except Exception as exc:
            diagnostics["directory_pages_failed"] += 1
            diagnostics["errors"].append({"url": source_url, "error": f"{type(exc).__name__}: {exc}"[:300]})
            continue
        diagnostics["directory_pages_succeeded"] += 1
        if incremental:
            for url,label in _anchors(html,source_url):
                if label.strip().casefold() in {"next","next page","next »","›","»","下一页"}:
                    if valid_page(url) and url not in pending and url not in completed_pages and len(pending)<256:
                        pending.append(url)
        direct = _external_rows(
            html=html, page_url=source_url, source_url=source_url,
            source_title="", source_type=source_type, provider_id=provider_id,
            country=country, product_codes=product_codes, seen=seen,
            limit=limit-len(out), discovery_path="direct_external",
            profile_url=None, diagnostics=diagnostics,
        )
        diagnostics["direct_external_candidates"] += len(direct)
        out.extend(direct)
        if len(out) >= limit:
            break

        candidates: list[tuple[int, int, str, str]] = []
        profile_seen: set[str] = set()
        for order, (url, label) in enumerate(_anchors(html, source_url)):
            if not _same_site(url, source_url):
                continue
            clean = urlparse(url)._replace(fragment="").geturl()
            if clean in profile_seen:
                continue
            score = _profile_score(clean, label, source_url)
            if score < 3:
                continue
            profile_seen.add(clean)
            candidates.append((score, order, clean, label))
        candidates.sort(key=lambda item: (-item[0], item[1]))
        diagnostics["internal_profiles_considered"] += len(candidates)

        page_incomplete=False
        for _, _, profile_url, profile_label in candidates:
            if incremental and profile_url in completed_profiles:
                continue
            if profile_budget <= 0 or len(out) >= limit:
                page_incomplete=True
                break
            profile_budget -= 1
            try:
                profile_html = fetch(profile_url)
            except Exception as exc:
                diagnostics["internal_profiles_failed"] += 1
                diagnostics["errors"].append({"url": profile_url, "error": f"{type(exc).__name__}: {exc}"[:300]})
                page_incomplete=True
                continue
            diagnostics["internal_profiles_fetched"] += 1
            rows = _external_rows(
                html=profile_html, page_url=profile_url, source_url=source_url,
                source_title=profile_label, source_type=source_type,
                provider_id=provider_id, country=country,
                product_codes=product_codes, seen=seen,
                limit=limit-len(out), discovery_path="internal_profile",
                profile_url=profile_url, diagnostics=diagnostics,
            )
            diagnostics["profile_external_candidates"] += len(rows)
            out.extend(rows)
            if incremental:
                if len(out)>=limit:
                    page_incomplete=True
                else:
                    completed_profiles.add(profile_url)
        if incremental and not page_incomplete and len(out)<limit:
            completed_pages.add(source_url)
    if incremental:
        remaining=[url for url in pending if url not in completed_pages]
        diagnostics["scan_cursor"]={
            "entry_key":entry_key,"pending_pages":remaining,
            "completed_pages":sorted(completed_pages)[:256],
            "completed_profiles":sorted(completed_profiles)[:2048],
            "seen_roots":sorted(seen)[:2048],"cycle_complete":not remaining,
        }
        diagnostics["coverage_limited"]=bool(remaining) or len(pending)>=256
    diagnostics["candidate_count"] = len(out)
    diagnostics["candidate_domains"] = [_host(row["url"]) for row in out]
    diagnostics["errors"] = diagnostics["errors"][:12]
    return {"rows": out, "diagnostics": diagnostics}
