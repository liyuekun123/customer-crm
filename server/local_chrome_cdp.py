"""Read-only local Chrome/Edge CDP fetcher for authenticated/JS-rendered research pages.

Connects ONLY to a user-started loopback Chrome DevTools debugging endpoint
via either `DevToolsActivePort` (Chrome `chrome://inspect/#remote-debugging`)
or explicit `--remote-debugging-port` HTTP discovery (`9222`/`9223`).
Always validates target URLs against SSRF/private DNS rules, opens a short-lived
tab via flattened CDP `Target.attachToTarget`, closes it in `finally`, and fails
closed on login/auth-wall/CAPTCHA pages.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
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


def _cdp_enabled() -> bool:
    if os.environ.get("CRM_CHROME_CDP_ENABLED") == "0":
        return False
    if os.environ.get("CRM_TEST_MODE") == "1" and os.environ.get("CRM_CHROME_CDP_TEST_ALLOW") != "1":
        return False
    return True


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


def _is_loopback_ws_url(raw: str) -> str | None:
    val = str(raw or "").strip()
    if val.startswith(("ws://127.0.0.1:", "ws://localhost:", "ws://[::1]:")) and "/devtools/" in val:
        return val
    return None


def _tcp_listening(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=0.4):
            return True
    except OSError:
        return False


def _devtools_active_port_files() -> list[Path]:
    explicit = os.environ.get("CRM_CHROME_DEVTOOLS_PORT_FILE", "").strip()
    if explicit:
        return [Path(explicit)]
    home = Path.home()
    candidates = [
        home / "Library/Application Support/Google/Chrome/DevToolsActivePort",
        home / ".config/google-chrome/DevToolsActivePort",
        home / ".config/chromium/DevToolsActivePort",
    ]
    chrome_dir = home / "Library/Application Support/Google/Chrome"
    if chrome_dir.is_dir():
        candidates.extend(sorted(chrome_dir.glob("*/DevToolsActivePort"))[:6])
    return candidates


def _resolve_ws_from_active_port_files() -> str | None:
    for path in _devtools_active_port_files():
        try:
            if not path.is_file():
                continue
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            if len(lines) < 2:
                continue
            port_s = lines[0].strip()
            ws_path = lines[1].strip()
            if not port_s.isdigit() or not ws_path.startswith("/devtools/"):
                continue
            port = int(port_s)
            if not (1 <= port <= 65535) or not _tcp_listening(port):
                continue
            return f"ws://127.0.0.1:{port}{ws_path}"
        except OSError:
            continue
    return None


def _candidate_base_urls(base_url: str | None = None) -> list[str]:
    if not _cdp_enabled():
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
                ws_url = _is_loopback_ws_url((payload or {}).get("webSocketDebuggerUrl") or "")
    except (OSError, ValueError, urllib.error.URLError, json.JSONDecodeError):
        ws_url = None
    with _PROBE_CACHE_LOCK:
        _PROBE_CACHE[base_url] = (now, ws_url)
    return ws_url


def resolve_endpoint(base_url: str | None = None) -> tuple[str, str] | None:
    """Return `(source_label, browser_ws_url)` if a local debug browser responds cleanly."""
    if not _cdp_enabled():
        return None
    if base_url:
        ws = _is_loopback_ws_url(base_url)
        if ws:
            return base_url, ws
    else:
        explicit = os.environ.get("CRM_CHROME_CDP_URL", "").strip()
        ws = _is_loopback_ws_url(explicit)
        if ws:
            return explicit, ws
        if not explicit:
            active_ws = _resolve_ws_from_active_port_files()
            if active_ws:
                return "DevToolsActivePort", active_ws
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


async def _cdp_rpc(
    ws,
    seq_box: list[int],
    method: str,
    params: dict | None = None,
    *,
    session_id: str | None = None,
    timeout: float = 8.0,
) -> dict:
    seq_box[0] += 1
    msg_id = seq_box[0]
    frame: dict = {"id": msg_id, "method": method, "params": params or {}}
    if session_id:
        frame["sessionId"] = session_id
    await ws.send(json.dumps(frame))
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"cdp_timeout:{method}")
        raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
        event = json.loads(raw)
        if event.get("id") != msg_id:
            continue
        if session_id and event.get("sessionId") not in (None, session_id):
            continue
        if event.get("error"):
            err = event["error"]
            raise ChromeCDPError(f"cdp_error:{method}:{err.get('message') or err}")
        return event.get("result") or {}


async def _fetch_async(browser_ws_url: str, target_url: str, timeout_seconds: float) -> dict:
    import websockets

    target_id: str | None = None
    async with websockets.connect(browser_ws_url, open_timeout=3.5, close_timeout=1.0, max_size=4_000_000) as bws:
        bseq = [0]
        created = await _cdp_rpc(bws, bseq, "Target.createTarget", {"url": "about:blank"}, timeout=5.0)
        target_id = str(created.get("targetId") or "")
        if not target_id:
            raise ChromeCDPError("cdp_create_target_failed")
        try:
            attached = await _cdp_rpc(
                bws, bseq, "Target.attachToTarget", {"targetId": target_id, "flatten": True}, timeout=5.0
            )
            session_id = str(attached.get("sessionId") or "")
            if not session_id:
                raise ChromeCDPError("cdp_attach_target_failed")
            await _cdp_rpc(bws, bseq, "Page.enable", session_id=session_id, timeout=4.0)
            nav = await _cdp_rpc(
                bws, bseq, "Page.navigate", {"url": target_url}, session_id=session_id, timeout=10.0
            )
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
                res = await _cdp_rpc(
                    bws,
                    bseq,
                    "Runtime.evaluate",
                    {"expression": expr, "returnByValue": True},
                    session_id=session_id,
                    timeout=5.0,
                )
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
    _, browser_ws = endpoint
    acquired = _TAB_SEMAPHORE.acquire(timeout=min(10.0, float(timeout_seconds)))
    if not acquired:
        raise ChromeCDPError("local_chrome_cdp_busy")
    try:
        return asyncio.run(
            asyncio.wait_for(
                _fetch_async(browser_ws, target_url, float(timeout_seconds)),
                timeout=float(timeout_seconds) + 2.0,
            )
        )
    finally:
        _TAB_SEMAPHORE.release()


# ---------------------------------------------------------------------------
# Read-only ephemeral headless Chrome fallback for public JS-rendered SPAs
# (zero cookies, zero login state, single concurrency, fail-closed on challenges)
# ---------------------------------------------------------------------------
_HEADLESS_SEMAPHORE = threading.BoundedSemaphore(1)
_HEADLESS_MAX_HTML_BYTES = 2_000_000
_HEADLESS_SKIP_HOST_SUFFIXES = (
    "linkedin.com",
    "facebook.com",
    "instagram.com",
    "x.com",
    "twitter.com",
)
_HEADLESS_STATS = {
    "calls": 0,
    "ok": 0,
    "blocked_challenge": 0,
    "timeout": 0,
    "errors": 0,
}


def headless_fetch_stats() -> dict[str, int]:
    """Return structured counters for read-only headless Chrome JS fallback."""
    return dict(_HEADLESS_STATS)


def headless_chrome_binary() -> str | None:
    """Locate native Chrome/Chromium binary without installing third-party browser bundles."""
    import shutil

    env_bin = str(os.environ.get("CRM_HEADLESS_CHROME_BIN") or "").strip()
    if env_bin and os.path.isfile(env_bin) and os.access(env_bin, os.X_OK):
        return env_bin
    for cand in (
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        shutil.which("google-chrome"),
        shutil.which("chromium"),
        shutil.which("chromium-browser"),
    ):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def headless_fetch_html(url: str, *, timeout_seconds: float = 25.0) -> str | None:
    """Render a public JS-heavy company page via ephemeral unauthenticated headless Chrome.

    Safety & compliance guarantees:
    - Reuses `_validate_target_url` (SSRF/private-IP/scheme checks).
    - Skips login-walled social platforms (`linkedin.com`, `facebook.com`, etc.) and PDFs.
    - Uses a fresh empty temporary `--user-data-dir` (zero cookies/auth state), removed on exit.
    - Enforces single concurrency (`BoundedSemaphore(1)`) and hard timeout + kill.
    - Fails closed (`None`) on any CAPTCHA / Turnstile / Cloudflare / login-wall detection.
    """
    import logging
    import subprocess
    import tempfile

    log = logging.getLogger(__name__)
    chrome_bin = headless_chrome_binary()
    if not chrome_bin:
        return None
    try:
        target_url = _validate_target_url(url)
    except Exception as exc:
        log.warning("headless_fetch_html rejected url %s: %s", str(url)[:120], exc)
        return None
    parsed = urlparse(target_url)
    host = str(parsed.hostname or "").lower().removeprefix("www.")
    if ".pdf" in (parsed.path or "").lower():
        return None
    if any(host == s or host.endswith("." + s) for s in _HEADLESS_SKIP_HOST_SUFFIXES):
        return None

    acquired = _HEADLESS_SEMAPHORE.acquire(timeout=min(6.0, float(timeout_seconds)))
    if not acquired:
        return None
    _HEADLESS_STATS["calls"] += 1
    try:
        with tempfile.TemporaryDirectory(prefix="crm-headless-chrome-") as tmpdir:
            cmd = [
                chrome_bin,
                "--headless=new",
                "--disable-gpu",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-extensions",
                "--disable-background-networking",
                "--blink-settings=imagesEnabled=false",
                "--incognito",
                f"--user-data-dir={tmpdir}",
                "--virtual-time-budget=3500",
                "--dump-dom",
                target_url,
            ]
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=False,
            )
            try:
                raw_out, _ = proc.communicate(timeout=float(timeout_seconds))
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.communicate(timeout=2)
                except Exception:
                    pass
                _HEADLESS_STATS["timeout"] += 1
                log.warning("headless_fetch_html timeout (%ss) for %s", timeout_seconds, target_url[:120])
                return None
            if proc.returncode != 0 or not raw_out:
                _HEADLESS_STATS["errors"] += 1
                return None
            html = raw_out[:_HEADLESS_MAX_HTML_BYTES].decode("utf-8", errors="replace")
            if not html.strip():
                return None
            parsed_text, _ = PWR._parse_html(html)
            blocked = _detect_block_reason(target_url, "", parsed_text[:6000])
            if blocked:
                _HEADLESS_STATS["blocked_challenge"] += 1
                log.warning("headless_fetch_html fail-closed (%s) for %s", blocked, target_url[:120])
                return None
            _HEADLESS_STATS["ok"] += 1
            return html
    except Exception as exc:
        _HEADLESS_STATS["errors"] += 1
        log.warning("headless_fetch_html error for %s: %s", target_url[:120], exc)
        return None
    finally:
        _HEADLESS_SEMAPHORE.release()
