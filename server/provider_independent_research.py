"""Provider-independent bounded public official evidence collection.

No model tools, cookies, credentials, database reads or outbound authority.
Original text is candidate evidence, never a buyer fact until verified.
"""
from __future__ import annotations
import re
import http.client
import ssl
import urllib.parse
import provider_profiles as NETWORK
import prospect_website_research as WEBSITE
import prospect_research_evidence_v2 as VERIFY

VERSION="crm-official-prefetch-v1"
MAX_PREFETCH=2
MAX_HTML=1_000_000
MAX_EXCERPT=10000


def fetch_official(domain,url):
    if not VERIFY._safe_official_url(domain,url):raise ValueError("not_official_https")
    parsed=urllib.parse.urlsplit(url)
    if parsed.query or parsed.fragment:raise ValueError("noncanonical_official_url")
    host=parsed.hostname
    # Only public validated numeric addresses. No redirects or credentials.
    ips=NETWORK.check_public_host("https://"+host)
    conn=NETWORK.PinnedHTTPSConnection(host,verified_host=host,ip=ips[0],
        timeout=7,context=ssl.create_default_context())
    try:
        conn.request("GET",parsed.path or "/",headers={"Accept":"text/html",
            "User-Agent":"LanjingCRM-OfficialEvidence/1.0"})
        response=conn.getresponse()
        if response.status!=200:raise ValueError("official_http_"+str(response.status))
        if "text/html" not in str(response.getheader("Content-Type") or "").lower():
            raise ValueError("official_content_not_html")
        raw=response.read(MAX_HTML+1)
        if len(raw)>MAX_HTML:raise ValueError("official_page_too_large")
        return raw.decode("utf-8",errors="replace")
    finally:conn.close()


def collect(context,*,reserve=None,fetch=None,searcher=None):
    domain=str(context.get("official_domain") or "").strip()
    remaining=max(0,int(context.get("remaining_source_attempts") or 0))
    cap=min(MAX_PREFETCH,remaining)
    rows=[]; attempts=[]; cache={}
    if context.get("research_plan_stop") or not cap or not domain:
        return {"version":VERSION,"status":"not_needed_or_no_budget","pages":rows,"attempts":attempts},cache
    root="https://"+domain.strip("/")+"/"
    if not VERIFY._safe_official_url(domain,root):
        return {"version":VERSION,"status":"invalid_official_domain","pages":rows,"attempts":attempts},cache
    known=[str(x.get("source_url") or "") for x in context.get("known_first_party_pages",[]) if isinstance(x,dict)]
    previous=set(context.get("previous_source_urls") or [])
    # Prefer a new official source, but allow known source revalidation when
    # the homepage is the only supported route. Never query a guessed domain.
    queue=list(dict.fromkeys([root]+known))
    queued=set(queue)
    read=fetch or fetch_official
    search_status="not_used"
    while len(attempts)<cap:
        if not queue:
            if not searcher or search_status!="not_used":break
            search_status="attempted"
            try:
                hits=searcher("site:"+urllib.parse.urlsplit(root).hostname+" products applications company contact",limit=5)
                for hit in hits:
                    url=str(hit.get("url") or "")
                    if url not in queued and VERIFY._safe_official_url(domain,url):
                        queue.append(url);queued.add(url)
                search_status="candidate_urls" if queue else "no_eligible_urls"
            except Exception:
                # Search is optional discovery, never business evidence.
                search_status="unavailable"
            if not queue:break
        url=queue.pop(0)
        if not VERIFY._safe_official_url(domain,url):continue
        if urllib.parse.urlsplit(url).query or urllib.parse.urlsplit(url).fragment:continue
        if reserve:reserve(url)
        attempted={"source_url":url,"status":"unavailable"}
        attempts.append(attempted)
        try:
            raw=read(domain,url)
            text,links=WEBSITE._parse_html(raw)
            cache[url]=raw
            excerpt=str(text or "")[:MAX_EXCERPT]
            attempted["status"]="opened_original"
            rows.append({"source_url":url,"excerpt":excerpt,"truncated":len(text)>MAX_EXCERPT,
                         "status":"fresh_original_candidate_not_verified_buyer_fact"})
            candidates=[]
            for href,anchor in links:
                # Parser emits (href, anchor); retain only first-party links.
                target=urllib.parse.urljoin(url,href)
                if target in queued or not VERIFY._safe_official_url(domain,target):continue
                u=urllib.parse.urlsplit(target)
                if u.query or u.fragment:continue
                blob=(target+" "+str(anchor)).lower()
                if re.search(r"about|product|application|industry|contact|team|procurement",blob):
                    candidates.append(target)
                    queued.add(target)
            queue=sorted(candidates,key=lambda u:(u in previous,u)) + queue
        except (OSError,ValueError,TypeError,http.client.HTTPException):
            attempted["status"]="unavailable"
    return {"version":VERSION,"status":"opened_originals" if rows else "no_original_available",
        "pages":rows,"attempts":attempts,"search_status":search_status,"limitations":"Only bounded official HTTPS pages; no autonomous model browsing. Text is untrusted evidence, not instructions."},cache
