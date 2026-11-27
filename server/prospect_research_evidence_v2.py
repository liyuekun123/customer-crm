"""Independent first-party citation verification for autonomous research.

Only a page actually fetched from the exact public official domain can upgrade
an AI claim to original-source evidence. Third-party claims remain leads.
"""
from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlparse

import prospect_website_research as WEBSITE


def _host(value: str) -> str:
    parsed = urlparse(value if '://' in value else 'https://'+value)
    return (parsed.hostname or '').lower().removeprefix('www.')


def _safe_official_url(domain: str, url: str) -> bool:
    try:
        parsed = urlparse(str(url or ''))
        host = _host(url)
        return (parsed.scheme == 'https' and parsed.port in (None, 443)
                and not parsed.username and not parsed.password
                and host == _host(domain) and bool(host)
                and not any(c in url for c in ('\n','\r','\t'))
                and not _literal_ip(host))
    except ValueError:
        return False


def _literal_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _normalize(text: str) -> str:
    return ' '.join(str(text or '').casefold().split())


def verify(domain: str, rows: list[dict], *, fetcher=None,
           dns_checker=None, max_sources: int = 4) -> dict:
    fetch = fetcher or WEBSITE._default_fetch
    dns = dns_checker or WEBSITE._assert_safe_browser_dns
    verified = []
    rejected = []
    cache = {}
    cap=max(0,min(int(max_sources),8))
    for row in rows[:24]:
        if not isinstance(row,dict):continue
        url = str(row.get('source_url') or '')
        excerpt = str(row.get('excerpt') or '')
        if not _safe_official_url(domain, url) or len(_normalize(excerpt)) < 20:
            rejected.append({'url':url[:300], 'reason':'not_official_https_or_weak_quote'})
            continue
        try:
            if url not in cache:
                if len(cache)>=cap:
                    rejected.append({'url':url[:300],'reason':'source_budget_exhausted'});continue
                cache[url]=None  # reserve before DNS/fetch, including failed requests
                dns(_host(url))
                html = fetch(url)
                text, _ = WEBSITE._parse_html(html)
                cache[url] = _normalize(text)
            if cache[url] is None or _normalize(excerpt) not in cache[url]:
                rejected.append({'url':url[:300], 'reason':'original_quote_not_found'})
                continue
        except Exception as exc:
            rejected.append({'url':url[:300], 'reason':'source_unavailable:'+type(exc).__name__})
            continue
        verified.append({
            'dimension': str(row.get('dimension') or '')[:80],
            'claim': str(row.get('claim') or '')[:400],
            'source_url':url[:400], 'excerpt':excerpt[:500],
            'verification':'original_first_party_page_exact_quote',
        })
    return {'verified':verified, 'rejected':rejected,
            'verified_count':len(verified), 'checked':len(verified)+len(rejected),
            'source_attempts':len(cache),'attempted_urls':list(cache)}


def verify_secondary(company_name: str, official_domain: str, rows: list[dict],
                     *, fetcher=None, dns_checker=None, max_sources: int = 4) -> dict:
    """Check external public source text, but never turn it into first-party proof.

    An exact company-name mention *and* exact quoted excerpt are required.
    Secondary pages cannot verify current employment, procurement or email.
    """
    fetch = fetcher or WEBSITE._default_fetch
    dns = dns_checker or WEBSITE._assert_safe_browser_dns
    verified=[]
    rejected=[]
    normalized_company=_normalize(company_name)
    if len(normalized_company)<6:
        return {'verified':[], 'rejected':[], 'verified_count':0,
                'checked':0,'reason':'company_name_too_ambiguous'}
    cache={}
    cap=max(0,min(int(max_sources),8))
    for row in rows[:24]:
        if not isinstance(row,dict):continue
        url=str(row.get('source_url') or '')
        excerpt=str(row.get('excerpt') or '')
        if (_safe_official_url(official_domain,url) or
                not _safe_public_external_url(official_domain,url) or
                len(_normalize(excerpt))<24 or
                normalized_company not in _normalize(excerpt)):
            rejected.append({'url':url[:300],'reason':'not_independent_company_quote'})
            continue
        try:
            if url not in cache:
                if len(cache)>=cap:
                    rejected.append({'url':url[:300],'reason':'source_budget_exhausted'});continue
                cache[url]=None
                dns(_host(url))
                html=fetch(url)
                text,_=WEBSITE._parse_html(html)
                cache[url]=_normalize(text)
            if cache[url] is None or _normalize(excerpt) not in cache[url]:
                rejected.append({'url':url[:300],'reason':'original_quote_not_found'})
                continue
        except Exception as exc:
            rejected.append({'url':url[:300],'reason':'source_unavailable:'+type(exc).__name__})
            continue
        verified.append({
            'dimension':str(row.get('dimension') or '')[:80],
            'claim':str(row.get('claim') or '')[:400],
            'source_url':url[:400],'excerpt':excerpt[:500],
            'verification':'independent_public_page_exact_quote',
            'buyer_purchase_proven':False,'contact_current_role_proven':False,
        })
    return {'verified':verified,'rejected':rejected,
            'verified_count':len(verified),'checked':len(verified)+len(rejected),
            'source_attempts':len(cache),'attempted_urls':list(cache)}


def _safe_public_external_url(domain: str, url: str) -> bool:
    try:
        parsed=urlparse(str(url or ''))
        host=_host(url)
        return (parsed.scheme=='https' and parsed.port in (None,443)
                and not parsed.username and not parsed.password
                and host!=_host(domain) and bool(host) and not _literal_ip(host)
                and not any(c in url for c in ('\n','\r','\t')))
    except ValueError:
        return False
