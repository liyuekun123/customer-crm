"""Read-only local Chrome/Edge CDP fetcher for authenticated/JS-rendered research pages.

Connects ONLY to a user-started loopback Chrome DevTools debugging endpoint
(e.g. `Google Chrome --remote-debugging-port=9222`) when explicitly available
outside CRM_TEST_MODE. Always validates target URLs against SSRF/private DNS
rules, opens a short-lived tab (`Target.createTarget`), closes it in `finally`,
and fails closed on login/auth-wall/CAPTCHA pages.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse, urlsplit

import prospect_website_research as PWR

DEFAULT_CDP_PORTS = (9222, 9223)
DEFAULT_TIMEOUT_SECONDS = 15.0
NEGATIVE_PROBE_TTL_SECONDS = 15.0
MAX_CONCURRENT_TABS = 2
MAX_TEXT_CHARS = 180_000

_TAB_SEMAPHORE = threading.BoundedSemaphore(MAX_CONCURRENT_TABS)
_PROBE_CACHE_LOCK = threading.Lock()
_PROBE_CACHE: dict[str, tuple[float, str | None]] = {}

RESEARCH_CDP_HOSTS = (
    "www.linkedin.com",
    "linkedin.com",
    "in.linkedin.com",
    "tr.linkedin.com",
    "uk.linkedin.com",
    "de.linkedin.com",
    "fr.linkedin.com",
    "it.linkedin.com",
    "www.tofler.in",
    "www.zaubacorp.com",
    "www.thecompanycheck.com",
    "www.falconebiz.com",
)
_CDP_PREFERRED_SUFFIXES = (
    "linkedin.com",
    "tofler.in",
    "zaubacorp.com",
    "thecompanycheck.com",
    "falconebiz.com",
    "signalhire.com",
    "rocketreach.co",
)
_AUTH_WALL_PATH_RE = re.compile(
    r"(?:^|/)(?:login|log-in|signin|sign-in|authwall|checkpoint|uas/login|uas/request-password-reset|oauth|checkout|cart)(?:/|$)",
    re.I,
)
_SECRET_QUERY_RE = re.compile(r"(?:^|&)(?:token|secret|password|passwd|auth|session|sig|apikey|api_key)=", re.I)
_CHALLENGE_TITLE_RE = re.compile(
    r"(?:just a moment|attention required.*cloudflare|verify you are human|security verification|captcha|sign in\s*\|\s*linkedin|join linkedin|linkedin login)",
    re.I,
)
_LOGIN_BODY_RE = re.compile(
    r"(?:sign in to view .* full profile|join now to see who you already know|authwall|verify you are human|enable javascript and cookies to continue|checking your browser before accessing)",
    re.I,
)


class ChromeCDPError(RuntimeError):
    """Base error for local Chrome CDP fetch failures."""


class ChromeCDPUnavailableError(ChromeCDPError):
    """Raised when no usable local Chrome DevTools debugging endpoint is listening."""


class ChromeCDPBlockedError(ChromeCDPError):
    """Raised fail-closed when navigation hits an auth wall, login screen, or CAPTCHA."""


def prefers_cdp(url: str) -> bool:
    """Return True for hosts that routinely block static HTTP clients or require logged-in sessions."""
    try:
        host = (urlsplit(str(url or "")).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    return any(host == suffix or host.endswith("." + suffix) for suffix in _CDP_PREFERRED_SUFFIXES)


def _is_loopback_http_url(raw: str) -> str | None:
    try:
        parsed = urlparse(str(raw or "").strip())
    except ValueError:
        return None
    if parsed.scheme != "http" or not parsed.hostname or parsed.port is None:
        return None
    host = parsed.hostname.lower()
    if host not in {"127.0.0.1", "localhost", "::1"}:
        return None
    if parsed.path not in ("", "/"):
        return None
    return f"http://{host}:{parsed.port}"


def _candidate_base_urls(base_url: str | None = None) -> list[str]:
    if os.environ.get("CRM_CHROME_CDP_ENABLED") == "0":
        return []
    if os.environ.get("CRM_TEST_MODE") == "1" and os.environ.get("CRM_CHROME_CDP_TEST_ALLOW") != "1":
        return []
    if base_url:
        norm = _is_loopback_http_url(base_url)
        return [norm] if norm else []
    explicit = os.environ.get("CRM_CHROME_CDP_URL", "").strip()
    if explicit:
        norm = _is_loopback_http_url(explicit)
        return [norm] if norm else []
    ports_raw = os.environ.get("CRM_CHROME_CDP_PORTS", "").strip()
    ports: list[int] = []
    if ports_raw:
        for item in ports_raw.split(","):
            item = item.strip()
            if item.isdigit() and 1 <= int(item) <= 65535:
                ports.append(int(item))
    if not ports:
        ports = list(DEFAULT_CDP_PORTS)
    return [f"http://127.0.0.1:{p}" for p in ports]


def _probe_base_ws(base_url: str) -> str | None:
    now = time.monotonic()
    with _PROBE_CACHE_LOCK:
        cached = _PROBE_CACHE.get(base_url)
        if cached and (now - cached[0]) < NEGATIVE_PROBE_TTL_SECONDS:
            return cached[1]
    ws_url: str | None = None
    try:
        req = urllib.request.Request(f"{base_url}/json/version", headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            if getattr(resp, "status", 200) == 200:
                payload = json.loads(resp.read(65536).decode("utf-8", errors="replace"))
                candidate = str((payload or {}).get("webSocketDebuggerUrl") or "")
                if candidate.startswith(("ws://127.0.0.1:", "ws://localhost:", "ws://[::1]:")):
                    ws_url = candidate
    except (OSError, ValueError, urllib.error.URLError, json.JSONDecodeError):
        ws_url = None
    with _PROBE_CACHE_LOCK:
        _PROBE_CACHE[base_url] = (now, ws_url)
    return ws_url


def resolve_endpoint(base_url: str | None = None) -> tuple[str, str] | None:
    """Return `(base_http_url, browser_ws_url)` if a local debug browser responds cleanly."""
    for base in _candidate_base_urls(base_url):
        ws_url = _probe_base_ws(base)
        if ws_url:
            return base, ws_url
    return None


def is_available(base_url: str | None = None) -> bool:
    """Return True when a live local Chrome DevTools debugging endpoint is ready."""
    return resolve_endpoint(base_url) is not None


def _validate_target_url(url: str) -> str:
    value = str(url or "").strip()
    if not value or len(value) > 1600 or any(ord(c) <= 32 or ord(c) == 127 for c in value):
        raise ValueError("invalid_cdp_target_url")
    parsed = urlsplit(value)
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme != "https"
        or not host
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port not in (None, 443)
        or host in {"localhost", "localhost.localdomain"}
        or host.endswith((".local", ".internal", ".test", ".invalid", ".example", ".onion", ".home", ".lan"))
    ):
        raise ValueError("unsafe_cdp_target_url")
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        if "." not in host:
            raise ValueError("unsafe_cdp_target_host") from None
    else:
        if not ip_obj.is_global:
            raise ValueError("nonpublic_cdp_target_ip")
    if _AUTH_WALL_PATH_RE.search(parsed.path or "") or _SECRET_QUERY_RE.search(parsed.query or ""):
        raise ValueError("unsafe_cdp_target_path")
    PWR._assert_safe_browser_dns(host)
    return value


def _detect_block_reason(final_url: str, title: str, text: str) -> str | None:
    parsed = urlsplit(str(final_url or ""))
    if _AUTH_WALL_PATH_RE.search(parsed.path or ""):
        return "auth_wall_redirect"
    if _CHALLENGE_TITLE_RE.search(str(title or "")) and len(text.strip()) < 2000:
        return "login_or_challenge_title"
    head = " ".join(str(text or "")[:1800].split())
    if _LOGIN_BODY_RE.search(head) and len(text.strip()) < 2200:
        return "login_or_challenge_body"
    return None


async def _cdp_rpc(ws, seq_box: list[int], method: str, params: dict | None = None, *, timeout: float = 8.0) -> dict:
    seq_box[0] += 1
    msg_id = seq_box[0]
    await ws.send(json.dumps({"id": msg_id, "method": method, "params": params or {}}))
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"cdp_timeout:{method}")
        raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
        event = json.loads(raw)
        if event.get("id") != msg_id:
            continue
        if event.get("error"):
            err = event["error"]
            raise ChromeCDPError(f"cdp_error:{method}:{err.get('message') or err}")
        return event.get("result") or {}


def _find_page_ws(base_url: str, target_id: str) -> str:
    req = urllib.request.Request(f"{base_url}/json/list", headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=2.0) as resp:
        items = json.loads(resp.read(512_000).decode("utf-8", errors="replace"))
    for item in items if isinstance(items, list) else []:
        if item.get("id") == target_id and item.get("webSocketDebuggerUrl"):
            return str(item["webSocketDebuggerUrl"])
    raise ChromeCDPUnavailableError("cdp_target_ws_missing")


async def _fetch_async(base_url: str, browser_ws_url: str, target_url: str, timeout_seconds: float) -> dict:
    import websockets

    target_id: str | None = None
    async with websockets.connect(browser_ws_url, open_timeout=2.5, close_timeout=1.0, max_size=4_000_000) as bws:
        bseq = [0]
        created = await _cdp_rpc(bws, bseq, "Target.createTarget", {"url": "about:blank"}, timeout=4.0)
        target_id = str(created.get("targetId") or "")
        if not target_id:
            raise ChromeCDPError("cdp_create_target_failed")
        try:
            page_ws_url = await asyncio.to_thread(_find_page_ws, base_url, target_id)
            async with websockets.connect(page_ws_url, open_timeout=2.5, close_timeout=1.0, max_size=4_000_000) as pws:
                pseq = [0]
                await _cdp_rpc(pws, pseq, "Page.enable", timeout=4.0)
                nav = await _cdp_rpc(pws, pseq, "Page.navigate", {"url": target_url}, timeout=10.0)
                if nav.get("errorText") or nav.get("isDownload"):
                    raise ChromeCDPError(f"cdp_navigate_failed:{nav.get('errorText') or 'download'}")
                expr = (
                    "(() => ({url:location.href,title:document.title||'',"
                    "ready:document.readyState||'',"
                    "text:(document.body?.innerText||'').slice(0,200000)}))()"
                )
                deadline = time.monotonic() + max(4.0, timeout_seconds - 2.0)
                await asyncio.sleep(0.9)
                best: dict | None = None
                prev_len = -1
                stable_hits = 0
                while time.monotonic() < deadline:
                    res = await _cdp_rpc(pws, pseq, "Runtime.evaluate", {"expression": expr, "returnByValue": True}, timeout=5.0)
                    val = (res.get("result") or {}).get("value")
                    if isinstance(val, dict):
                        best = val
                        cur_text = str(val.get("text") or "")
                        cur_len = len(cur_text.strip())
                        cur_url = str(val.get("url") or "")
                        if _detect_block_reason(cur_url, str(val.get("title") or ""), cur_text):
                            break
                        if val.get("ready") == "complete" and cur_len >= 250:
                            if cur_len == prev_len:
                                stable_hits += 1
                                if stable_hits >= 1:
                                    break
                            else:
                                stable_hits = 0
                        prev_len = cur_len
                    await asyncio.sleep(0.55)
                if not best:
                    raise ChromeCDPError("cdp_empty_dom")
                final_url = str(best.get("url") or target_url)
                _validate_target_url(final_url)
                title = str(best.get("title") or "")
                text = str(best.get("text") or "")[:MAX_TEXT_CHARS]
                blocked = _detect_block_reason(final_url, title, text)
                if blocked:
                    raise ChromeCDPBlockedError(blocked)
                if not text.strip():
                    raise ChromeCDPError("cdp_empty_text")
                return {
                    "url": target_url,
                    "final_url": final_url,
                    "title": title,
                    "text": text,
                    "transport": "local_chrome_cdp",
                }
        finally:
            if target_id:
                try:
                    await _cdp_rpc(bws, bseq, "Target.closeTarget", {"targetId": target_id}, timeout=2.5)
                except Exception:
                    pass


def fetch_page_text(url: str, *, timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS, base_url: str | None = None) -> dict:
    """Open `url` in an isolated tab on the local debug browser, extract visible text, and close the tab."""
    target_url = _validate_target_url(url)
    endpoint = resolve_endpoint(base_url)
    if not endpoint:
        raise ChromeCDPUnavailableError("local_chrome_cdp_unavailable")
    resolved_base, browser_ws = endpoint
    acquired = _TAB_SEMAPHORE.acquire(timeout=min(10.0, float(timeout_seconds)))
    if not acquired:
        raise ChromeCDPError("local_chrome_cdp_busy")
    try:
        return asyncio.run(
            asyncio.wait_for(
                _fetch_async(resolved_base, browser_ws, target_url, float(timeout_seconds)),
                timeout=float(timeout_seconds) + 2.0,
            )
        )
    finally:
        _TAB_SEMAPHORE.release()
