"""Keyless MVP web-search provider using Bing public search surfaces.

HTML results are preferred for normal ranked web results; RSS remains a fallback.
The provider only returns search-result metadata and never sends messages.
"""
from __future__ import annotations

from html.parser import HTMLParser
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET

import httpx


SEARCH_URL = "https://www.bing.com/search"
DUCK_SEARCH_URL = "https://html.duckduckgo.com/html/"
DEFAULT_LIMIT = 8
PROVIDER_TIMEOUT_SECONDS = 10.0
TRANSIENT_RETRY_DELAY_SECONDS = 0.5


def _get_with_transient_retry(url: str, *, headers: dict[str, str]):
    last_exc: Exception | None = None
    for attempt in range(2):
        try:
            with httpx.Client(timeout=PROVIDER_TIMEOUT_SECONDS, follow_redirects=True, headers=headers) as client:
                response = client.get(url)
                response.raise_for_status()
                return response
        except (httpx.TimeoutException, httpx.ConnectError, httpx.RemoteProtocolError) as exc:
            last_exc = exc
            if attempt == 0:
                time.sleep(TRANSIENT_RETRY_DELAY_SECONDS)
                continue
            raise
    if last_exc is not None:
        raise last_exc
    raise WebSearchError("unreachable")


class WebSearchError(RuntimeError):
    pass


class _DuckHtmlParser(HTMLParser):
    def __init__(self, query: str, cap: int):
        super().__init__()
        self.query = query
        self.cap = cap
        self.results: list[dict] = []
        self.current: dict | None = None
        self.in_title = False
        self.in_url = False
        self.in_snippet = False

    def handle_starttag(self, tag, attrs):
        classes = (dict(attrs).get("class") or "").split()
        if tag == "a" and "result__a" in classes and len(self.results) < self.cap:
            self.current = {"query": self.query, "title": "", "url": "",
                            "description": "", "provider": "duckduckgo_html"}
            self.in_title = True
        elif self.current is not None and tag == "a" and "result__url" in classes:
            self.in_url = True
        elif self.current is not None and tag == "a" and "result__snippet" in classes:
            self.in_snippet = True

    def handle_endtag(self, tag):
        if tag != "a" or self.current is None:
            return
        if self.in_title:
            self.in_title = False
        elif self.in_url:
            self.in_url = False
        elif self.in_snippet:
            self.in_snippet = False
            if self.current.get("url"):
                self.results.append(self.current)
            self.current = None

    def handle_data(self, data):
        text = " ".join(str(data or "").split())
        if not text or self.current is None:
            return
        if self.in_title:
            self.current["title"] = (self.current["title"] + " " + text).strip()
        elif self.in_url:
            visible = text.replace(" ", "")
            if visible and not visible.startswith(("http://", "https://")):
                visible = "https://" + visible
            self.current["url"] = visible
        elif self.in_snippet:
            self.current["description"] = (self.current["description"] + " " + text).strip()


def _parse_duck_html(text: str, query: str, cap: int) -> list[dict]:
    parser = _DuckHtmlParser(query, cap)
    parser.feed(text or "")
    out: list[dict] = []
    seen: set[str] = set()
    for row in parser.results:
        if not row.get("url") or row["url"] in seen:
            continue
        seen.add(row["url"])
        out.append(row)
        if len(out) >= cap:
            break
    return out


class _BingHtmlParser(HTMLParser):
    def __init__(self, query: str, cap: int):
        super().__init__()
        self.query = query
        self.cap = cap
        self.results: list[dict] = []
        self.in_algo = False
        self.in_h2 = False
        self.in_link = False
        self.in_desc = False
        self.in_cite = False
        self.href: str | None = None
        self.cite: list[str] = []
        self.title: list[str] = []
        self.desc: list[str] = []

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        if tag == "li" and "b_algo" in (attr.get("class") or "").split():
            self.in_algo = True
            self.href = None
            self.cite = []
            self.title = []
            self.desc = []
        elif self.in_algo and tag == "h2":
            self.in_h2 = True
        elif self.in_algo and self.in_h2 and tag == "a" and not self.href:
            href = (attr.get("href") or "").strip()
            if href.startswith(("http://", "https://")):
                self.href = href
                self.in_link = True
        elif self.in_algo and tag == "p":
            self.in_desc = True
        elif self.in_algo and tag == "cite":
            self.in_cite = True

    def handle_endtag(self, tag):
        if not self.in_algo:
            return
        if tag == "a":
            self.in_link = False
        elif tag == "h2":
            self.in_h2 = False
        elif tag == "p":
            self.in_desc = False
        elif tag == "cite":
            self.in_cite = False
        elif tag == "li":
            if self.href and len(self.results) < self.cap:
                display_url = " ".join(self.cite).strip().replace(" › ", "/")
                # Bing display citations may insert whitespace on *both*
                # sides of dots and hyphens ("https://www. foo.com/a - b").
                # Trust a direct valid href first; use a cleaned citation only
                # for a Bing tracking link or when the href is invalid.
                cleaned = re.sub(r"\s*([./-])\s*",r"\1",display_url)
                citation = urllib.parse.urlparse(cleaned)
                citation_valid=bool(
                    citation.scheme in {"http","https"} and citation.hostname
                    and not re.search(r"\s",citation.hostname)
                    and not citation.username and not citation.password
                )
                href=urllib.parse.urlparse(self.href)
                href_direct=bool(
                    href.hostname and not href.hostname.casefold().endswith(".bing.com")
                )
                result_url=(
                    self.href if href_direct
                    else cleaned if citation_valid else self.href
                )
                self.results.append({
                    "query": self.query,
                    "title": " ".join(self.title).strip(),
                    "url": result_url,
                    "description": " ".join(self.desc).strip(),
                    "provider": "bing_html",
                })
            self.in_algo = False

    def handle_data(self, data):
        text = " ".join(str(data or "").split())
        if not text or not self.in_algo:
            return
        if self.in_link:
            self.title.append(text)
        elif self.in_cite:
            self.cite.append(text)
        elif self.in_desc:
            self.desc.append(text)


def _parse_html(text: str, query: str, cap: int) -> list[dict]:
    parser = _BingHtmlParser(query, cap)
    parser.feed(text or "")
    out: list[dict] = []
    seen: set[str] = set()
    for row in parser.results:
        if row["url"] in seen:
            continue
        seen.add(row["url"])
        out.append(row)
        if len(out) >= cap:
            break
    return out


def _parse_rss(text: str, query: str, cap: int) -> list[dict]:
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise WebSearchError(f"invalid search response: {exc}") from exc
    out: list[dict] = []
    seen: set[str] = set()
    for item in root.findall(".//item"):
        link = (item.findtext("link") or "").strip()
        if not link or link in seen:
            continue
        seen.add(link)
        out.append({
            "query": query,
            "title": (item.findtext("title") or "").strip(),
            "url": link,
            "description": (item.findtext("description") or "").strip(),
            "provider": "bing_rss",
        })
        if len(out) >= cap:
            break
    return out


def search(query: str, limit: int = DEFAULT_LIMIT, *, relevance=None) -> list[dict]:
    q = str(query or "").strip()
    if not q:
        return []
    cap = max(1, min(int(limit), 20))
    headers = {"User-Agent": "LuokeCRM-ProspectDiscovery/1.0"}
    # A syntactically successful search with wholly unrelated hits is not
    # a successful corporate lookup. Try the next independent endpoint;
    # return unrelated hits only as diagnostic hints, never source proof.
    unrelated=[]
    def select(rows):
        if relevance is None:return rows
        matched=[r for r in rows if relevance(r)]
        if not matched:unrelated.extend(rows[:cap])
        return matched[:cap]
    duck_error: Exception | None = None
    try:
        duck_url = DUCK_SEARCH_URL + "?" + urllib.parse.urlencode({"q": q})
        response = _get_with_transient_retry(duck_url, headers=headers)
        rows = select(_parse_duck_html(response.text, q, cap))
        if rows:
            return rows
    except httpx.HTTPError as exc:
        duck_error = exc

    html_error: Exception | None = None
    try:
        html_url = SEARCH_URL + "?" + urllib.parse.urlencode({"q": q, "count": cap})
        response = _get_with_transient_retry(html_url, headers=headers)
        rows = select(_parse_html(response.text, q, cap))
        if rows:
            return rows
    except httpx.HTTPError as exc:
        html_error = exc

    try:
        rss_url = SEARCH_URL + "?" + urllib.parse.urlencode({"q": q, "format": "rss"})
        response = _get_with_transient_retry(rss_url, headers=headers)
        return select(_parse_rss(response.text, q, cap)) or unrelated[:cap]
    except (httpx.HTTPError, WebSearchError) as exc:
        if unrelated:return unrelated[:cap]
        if duck_error and html_error:
            raise WebSearchError(
                f"web search unavailable: duck={duck_error}; html={html_error}; rss={exc}"
            ) from exc
        if html_error:
            raise WebSearchError(f"web search unavailable: html={html_error}; rss={exc}") from exc
        raise WebSearchError(f"web search unavailable: {exc}") from exc
