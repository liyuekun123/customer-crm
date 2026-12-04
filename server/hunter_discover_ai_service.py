"""Hunter.io Discover AI prospect discovery + live quota/usage service.

Adds Hunter.io Discover AI (`POST https://api.hunter.io/v2/discover`) as an
additional prospect discovery source feeding cleanly into CRM's
`discovery_runs`, `prospect_candidates`, and `prospect_evidence` tables, while
exposing real-time Hunter Email Finder credits and Discover AI monthly search
usage/remaining counters.

Safety invariants:
- Never exposes CRM_HUNTER_API_KEY in responses, database rows, or logs.
- Strictly blocks Russia / Iran queries and domains per project exclusion rules.
- Deduplicates against BOTH existing `customers` and `prospect_candidates`
  before inserting any new candidate.
- Never auto-promotes, auto-approves, schedules, or sends any communication.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

try:
    import httpx
except Exception:  # pragma: no cover
    httpx = None

import market_profile_policy as MARKET
import procurement_b2b_email_finder_service as B2B
import procurement_email_pattern_qev_service as PQ
import services as SV
import third_party_directory_policy as DIR_POLICY
from db import IdGen, now_str

VERSION = "hunter-discover-ai-v1"
CREATED_BY = "hunter_discover_ai"
HUNTER_ACCOUNT_ENDPOINT = "https://api.hunter.io/v2/account"
HUNTER_DISCOVER_ENDPOINT = "https://api.hunter.io/v2/discover"
DISCOVER_AI_MONTHLY_LIMIT_ENV = "CRM_HUNTER_DISCOVER_AI_MONTHLY_LIMIT"
DEFAULT_DISCOVER_AI_MONTHLY_LIMIT = 30
HTTP_TIMEOUT_SECONDS = 45
ACCOUNT_CACHE_TTL_SECONDS = 30

_BANNED_COUNTRY_RE = re.compile(r"\b(?:russia|russian|iran|iranian)\b|俄罗斯|伊朗", re.I)
_BANNED_TLDS = (".ru", ".su", ".ir")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")

_COUNTRY_ZH: dict[str, str] = {
    "South Korea": "韩国",
    "Malaysia": "马来西亚",
    "Vietnam": "越南",
    "Singapore": "新加坡",
    "Germany": "德国",
    "Italy": "意大利",
    "France": "法国",
    "Spain": "西班牙",
    "Netherlands": "荷兰",
    "Belgium": "比利时",
    "Poland": "波兰",
    "Portugal": "葡萄牙",
    "Czech Republic": "捷克",
    "United Kingdom": "英国",
    "Romania": "罗马尼亚",
    "Thailand": "泰国",
    "Indonesia": "印度尼西亚",
    "Philippines": "菲律宾",
    "Japan": "日本",
    "Taiwan": "中国台湾",
    "United States": "美国",
    "Canada": "加拿大",
    "Mexico": "墨西哥",
    "Brazil": "巴西",
    "Argentina": "阿根廷",
    "Chile": "智利",
    "Australia": "澳大利亚",
    "Turkey": "土耳其",
    "UAE": "阿联酋",
    "Saudi Arabia": "沙特阿拉伯",
    "Egypt": "埃及",
    "South Africa": "南非",
    "India": "印度",
    "Pakistan": "巴基斯坦",
    "Bangladesh": "孟加拉国",
}

_CCTLD_COUNTRY: dict[str, str] = {
    ".kr": "South Korea",
    ".my": "Malaysia",
    ".vn": "Vietnam",
    ".sg": "Singapore",
    ".de": "Germany",
    ".it": "Italy",
    ".fr": "France",
    ".es": "Spain",
    ".nl": "Netherlands",
    ".be": "Belgium",
    ".pl": "Poland",
    ".pt": "Portugal",
    ".cz": "Czech Republic",
    ".uk": "United Kingdom",
    ".ro": "Romania",
    ".th": "Thailand",
    ".id": "Indonesia",
    ".ph": "Philippines",
    ".jp": "Japan",
    ".tw": "Taiwan",
    ".us": "United States",
    ".ca": "Canada",
    ".mx": "Mexico",
    ".br": "Brazil",
    ".ar": "Argentina",
    ".cl": "Chile",
    ".au": "Australia",
    ".tr": "Turkey",
    ".ae": "UAE",
    ".sa": "Saudi Arabia",
    ".eg": "Egypt",
    ".za": "South Africa",
}

REGION_GROUPS: list[dict[str, Any]] = [
    {
        "id": "region:asia_focus",
        "label": "重点亚太 4 国（韩/马/越/新）",
        "countries": ["South Korea", "Malaysia", "Vietnam", "Singapore"],
        "query_location": "South Korea, Malaysia, Vietnam, and Singapore",
    },
    {
        "id": "region:europe_focus",
        "label": "重点欧洲 11 国（德/意/法/西/荷/比/波/葡/捷/英/罗）",
        "countries": [
            "Germany", "Italy", "France", "Spain", "Netherlands", "Belgium",
            "Poland", "Portugal", "Czech Republic", "United Kingdom", "Romania",
        ],
        "query_location": "Germany, Italy, France, Spain, Netherlands, Belgium, Poland, and United Kingdom",
    },
    {
        "id": "region:sea",
        "label": "东南亚 5 国（马/越/新/泰/印尼）",
        "countries": ["Malaysia", "Vietnam", "Singapore", "Thailand", "Indonesia"],
        "query_location": "Malaysia, Vietnam, Singapore, Thailand, and Indonesia",
    },
    {
        "id": "region:europe",
        "label": "整个欧洲 (Europe)",
        "countries": ["Europe"],
        "query_location": "Europe",
    },
    {
        "id": "region:global",
        "label": "不限国家（全球按行业匹配）",
        "countries": [],
        "query_location": "",
    },
]

INDUSTRY_PRESETS: list[dict[str, Any]] = [
    {
        "id": "masterbatch_compounding",
        "label": "塑料母粒与聚合物改性厂",
        "en_phrase": "Plastic masterbatch, polymer compounding and plastic additives manufacturers",
        "product_codes": ["AO-1010", "AO-168", "HALS-944", "UV-326"],
    },
    {
        "id": "film_packaging_pipe",
        "label": "农膜 / 包装膜 / 塑料管材厂",
        "en_phrase": "Plastic film, agricultural film, packaging film and plastic pipe manufacturers",
        "product_codes": ["AO-1010", "AO-168", "HALS-944", "UV-531"],
    },
    {
        "id": "cable_flame_retardant",
        "label": "线缆料与阻燃改性厂",
        "en_phrase": "Flame retardant polymer compounding, wire and cable compound manufacturers",
        "product_codes": ["AO-1010", "AO-1024", "FR-972", "DBDPE"],
    },
    {
        "id": "chemical_distributor",
        "label": "聚合物助剂 / 化工经销商",
        "en_phrase": "Polymer additives, specialty chemicals and plastic masterbatch distributors",
        "product_codes": ["AO-1010", "AO-168", "HALS-770", "UV-326"],
    },
    {
        "id": "engineering_plastics",
        "label": "工程塑料 / 汽车电子改性厂",
        "en_phrase": "Engineering plastics, thermoplastic compounding and automotive plastic manufacturers",
        "product_codes": ["AO-1010", "AO-168", "AO-1098", "UV-326"],
    },
    {
        "id": "recycled_plastics",
        "label": "再生塑料与造粒厂",
        "en_phrase": "Recycled plastics, PCR polymer compounding and plastic pelletizing manufacturers",
        "product_codes": ["AO-1010", "AO-168", "HALS-944"],
    },
]

_ZH_TERM_MAP: list[tuple[str, str]] = [
    ("色母粒", "color masterbatch"),
    ("填充母粒", "filler masterbatch"),
    ("功能母粒", "functional masterbatch"),
    ("母粒", "plastic masterbatch"),
    ("改性塑料", "modified plastics and polymer compounding"),
    ("改性", "polymer compounding"),
    ("造粒", "plastic pelletizing and compounding"),
    ("抗氧剂", "polymer antioxidants"),
    ("光稳定剂", "HALS light stabilizers"),
    ("抗紫外", "UV absorbers and UV stabilizers"),
    ("紫外线吸收剂", "UV absorbers"),
    ("阻燃", "flame retardant plastics"),
    ("线缆", "wire and cable compound"),
    ("电缆", "wire and cable compound"),
    ("农膜", "agricultural greenhouse film"),
    ("包装膜", "plastic packaging film"),
    ("包装", "plastic packaging"),
    ("薄膜", "plastic film"),
    ("管材", "plastic pipes"),
    ("注塑", "plastic injection molding"),
    ("吹塑", "blow molding plastics"),
    ("挤出", "plastic extrusion"),
    ("工程塑料", "engineering plastics"),
    ("再生塑料", "recycled plastics"),
    ("回收塑料", "recycled plastics"),
    ("助剂", "plastic additives"),
    ("经销商", "chemical distributors"),
    ("贸易商", "chemical distributors and trading companies"),
    ("工厂", "manufacturers"),
    ("生产商", "manufacturers"),
    ("厂家", "manufacturers"),
]

_ACCOUNT_CACHE: dict[str, Any] = {"fetched_at": 0.0, "data": None}

# Ready-to-use high-ROI presets aligned with 2026-12-04 focus market strategy
DISCOVER_PRESETS: list[dict[str, Any]] = [
    {
        "id": "asia_focus_all",
        "label": "亚太重点 4 国 · 母粒与助剂厂",
        "country": "region:asia_focus",
        "countries": ["South Korea", "Malaysia", "Vietnam", "Singapore"],
        "industry": "masterbatch_compounding",
        "query": "Plastic masterbatch, polymer compounding and plastic additives manufacturers in South Korea, Malaysia, Vietnam, and Singapore",
        "product_codes": ["AO-1010", "AO-168", "HALS-944", "UV-326"],
    },
    {
        "id": "kr_masterbatch",
        "label": "韩国 · 母粒与聚合物改性厂",
        "country": "South Korea",
        "countries": ["South Korea"],
        "industry": "masterbatch_compounding",
        "query": "Plastic masterbatch, polymer compounding and plastic additives manufacturers in South Korea",
        "product_codes": ["AO-1010", "AO-168", "HALS-944", "UV-326"],
    },
    {
        "id": "my_masterbatch",
        "label": "马来西亚 · 母粒/包装/改性厂",
        "country": "Malaysia",
        "countries": ["Malaysia"],
        "industry": "masterbatch_compounding",
        "query": "Plastic masterbatch, polymer compounding and plastic film packaging manufacturers in Malaysia",
        "product_codes": ["AO-1010", "AO-168", "HALS-944", "UV-326"],
    },
    {
        "id": "vn_masterbatch",
        "label": "越南 · 母粒/管材/包装厂",
        "country": "Vietnam",
        "countries": ["Vietnam"],
        "industry": "film_packaging_pipe",
        "query": "Plastic masterbatch, filler masterbatch, polymer compounding and plastic packaging manufacturers in Vietnam",
        "product_codes": ["AO-1010", "AO-168", "HALS-944", "UV-326"],
    },
    {
        "id": "sg_polymers",
        "label": "新加坡 · 聚合物助剂与化工贸易/生产商",
        "country": "Singapore",
        "countries": ["Singapore"],
        "industry": "chemical_distributor",
        "query": "Polymer additives, specialty chemicals, masterbatch and plastic compounding companies in Singapore",
        "product_codes": ["AO-1010", "AO-168", "HALS-770", "UV-326"],
    },
    {
        "id": "de_masterbatch",
        "label": "德国 · 母粒与工程塑料改性厂",
        "country": "Germany",
        "countries": ["Germany"],
        "industry": "engineering_plastics",
        "query": "Plastic masterbatch, polymer compounding and flame retardant plastics manufacturers in Germany",
        "product_codes": ["AO-1010", "AO-168", "HALS-944", "FR-972"],
    },
    {
        "id": "it_masterbatch",
        "label": "意大利 · 母粒与塑料助剂厂商",
        "country": "Italy",
        "countries": ["Italy"],
        "industry": "masterbatch_compounding",
        "query": "Plastic masterbatch, thermoplastic compounding and polymer additive manufacturers in Italy",
        "product_codes": ["AO-1010", "AO-168", "HALS-944", "UV-531"],
    },
    {
        "id": "eu_cable_fr",
        "label": "欧洲 · 线缆料与阻燃改性厂",
        "country": "region:europe",
        "countries": ["Europe"],
        "industry": "cable_flame_retardant",
        "query": "Flame retardant polymer compounding, wire and cable compound and masterbatch manufacturers in Europe",
        "product_codes": ["AO-1010", "AO-1024", "FR-972", "DBDPE"],
    },
]


def _hunter_api_key() -> str:
    return str(os.environ.get(B2B.HUNTER_KEY_ENV) or "").strip()


def _discover_monthly_limit() -> int:
    try:
        return max(1, int(os.environ.get(DISCOVER_AI_MONTHLY_LIMIT_ENV) or DEFAULT_DISCOVER_AI_MONTHLY_LIMIT))
    except ValueError:
        return DEFAULT_DISCOVER_AI_MONTHLY_LIMIT


def _read_json_body(resp, max_bytes: int = 4 * 1024 * 1024) -> dict[str, Any]:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = resp.read(65536)
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if total > max_bytes:
            raise ValueError(f"Hunter API response exceeded {max_bytes} bytes")
    return json.loads(b"".join(chunks).decode("utf-8"))


def _http_fetch_account(api_key: str) -> dict[str, Any]:
    if httpx is not None:
        resp = httpx.get(
            HUNTER_ACCOUNT_ENDPOINT,
            params={"api_key": api_key},
            headers={"Accept": "application/json", "User-Agent": "LanjingCRM/1.0"},
            timeout=HTTP_TIMEOUT_SECONDS,
        )
        resp.raise_for_status()
        return resp.json()
    qs = urllib.parse.urlencode({"api_key": api_key})
    req = urllib.request.Request(
        f"{HUNTER_ACCOUNT_ENDPOINT}?{qs}",
        headers={"Accept": "application/json", "User-Agent": "LanjingCRM/1.0"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
        return _read_json_body(resp, max_bytes=262144)


def _http_discover(query: str, limit: int, api_key: str) -> dict[str, Any]:
    if httpx is not None:
        resp = httpx.post(
            HUNTER_DISCOVER_ENDPOINT,
            json={"query": query, "limit": limit},
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "X-API-KEY": api_key,
                "User-Agent": "LanjingCRM/1.0",
            },
            timeout=HTTP_TIMEOUT_SECONDS,
        )
        resp.raise_for_status()
        return resp.json()
    payload = json.dumps({"query": query, "limit": limit}).encode("utf-8")
    req = urllib.request.Request(
        HUNTER_DISCOVER_ENDPOINT,
        data=payload,
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "X-API-KEY": api_key,
            "User-Agent": "LanjingCRM/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
        return _read_json_body(resp, max_bytes=4 * 1024 * 1024)


def _cycle_start_from_reset(reset_date: str | None) -> str:
    """Compute current monthly billing cycle start timestamp from Hunter's reset_date."""
    if reset_date and len(str(reset_date)) >= 10:
        try:
            rd = datetime.date.fromisoformat(str(reset_date)[:10])
            # Approximate one month earlier (same day of previous month).
            year = rd.year - 1 if rd.month == 1 else rd.year
            month = 12 if rd.month == 1 else rd.month - 1
            day = min(rd.day, 28)
            start = datetime.date(year, month, day)
            return start.isoformat() + " 00:00:00"
        except ValueError:
            pass
    today = datetime.date.today()
    return today.replace(day=1).isoformat() + " 00:00:00"


def _normalize_company_name(name: str | None) -> str:
    text = re.sub(r"[^a-z0-9]+", " ", str(name or "").lower()).strip()
    return text


def _count_discover_runs(conn, cycle_start: str) -> tuple[int, int]:
    cycle = int(conn.execute(
        """SELECT COUNT(*) FROM discovery_runs
            WHERE created_by = ? AND status IN ('completed', 'running')
              AND COALESCE(started_at, '') >= ?""",
        (CREATED_BY, cycle_start),
    ).fetchone()[0] or 0)
    total = int(conn.execute(
        """SELECT COUNT(*) FROM discovery_runs
            WHERE created_by = ? AND status IN ('completed', 'running')""",
        (CREATED_BY,),
    ).fetchone()[0] or 0)
    return cycle, total


def _recent_runs(conn, limit: int = 8) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT id, status, country_scope, product_scope, queries_json,
                  found_companies, new_candidates, qualified_candidates,
                  started_at, completed_at, error
             FROM discovery_runs
            WHERE created_by = ?
            ORDER BY started_at DESC, id DESC
            LIMIT ?""",
        (CREATED_BY, max(1, min(int(limit), 20))),
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            qs = json.loads(d.get("queries_json") or "[]")
            query_text = qs[0].get("query") if qs and isinstance(qs[0], dict) else ""
        except Exception:
            query_text = ""
        try:
            countries = json.loads(d.get("country_scope") or "[]")
        except Exception:
            countries = []
        out.append({
            "id": d["id"],
            "status": d["status"],
            "country": ", ".join(countries[:4]) + ("…" if len(countries) > 4 else "") if countries else "",
            "query": query_text,
            "found_companies": int(d.get("found_companies") or 0),
            "new_candidates": int(d.get("new_candidates") or 0),
            "started_at": d.get("started_at"),
            "completed_at": d.get("completed_at"),
            "error": d.get("error"),
        })
    return out


def _list_enabled_countries(conn) -> list[dict[str, Any]]:
    """Read enabled discovery_countries from CRM DB, ordered by priority."""
    try:
        rows = conn.execute(
            "SELECT country, region, priority, is_enabled FROM discovery_countries "
            "WHERE COALESCE(is_enabled, 1) = 1 "
            "ORDER BY CASE priority WHEN 'high' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END, country"
        ).fetchall()
    except Exception:
        rows = []
    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        name = str(d.get("country") or "").strip()
        if not name or _BANNED_COUNTRY_RE.search(name):
            continue
        zh = _COUNTRY_ZH.get(name, name)
        out.append({
            "country": name,
            "label": f"{zh} ({name})" if zh != name else name,
            "region": d.get("region") or "",
            "priority": d.get("priority") or "normal",
        })
    if not out:
        for name in ("South Korea", "Malaysia", "Vietnam", "Singapore", "Germany", "Italy", "France", "Spain"):
            zh = _COUNTRY_ZH.get(name, name)
            out.append({"country": name, "label": f"{zh} ({name})", "region": "", "priority": "high"})
    return out


def _resolve_region_and_countries(
    country: str | None,
    countries: list[str] | None,
) -> tuple[list[str], str]:
    """Resolve country/region selector + multi-select into (country_list, english_location_phrase)."""
    cleaned: list[str] = []
    if countries:
        for item in countries:
            c = str(item or "").strip()
            if c and c not in cleaned:
                cleaned.append(c)
    raw_c = str(country or "").strip()
    if raw_c.startswith("region:"):
        for rg in REGION_GROUPS:
            if rg["id"] == raw_c:
                return list(rg["countries"]), str(rg["query_location"] or "")
    elif raw_c and raw_c not in cleaned:
        cleaned.insert(0, raw_c)

    if not cleaned:
        return [], ""
    if len(cleaned) == 1:
        return cleaned, cleaned[0]
    if len(cleaned) == 2:
        return cleaned, f"{cleaned[0]} and {cleaned[1]}"
    return cleaned, ", ".join(cleaned[:-1]) + f", and {cleaned[-1]}"


def _translate_zh_hint(text: str) -> str:
    """Convert common Chinese plastics/additives keywords to English phrases for Hunter Discover AI."""
    s = " ".join(str(text or "").split()).strip()
    if not s or not _CJK_RE.search(s):
        return s
    matched: list[str] = []
    for zh, en in _ZH_TERM_MAP:
        if zh in s and en not in matched:
            matched.append(en)
    # Also preserve any ASCII tokens (e.g., PE, PP, PVC, AO-1010, HALS, UV-326)
    ascii_tokens = re.findall(r"[A-Za-z0-9][A-Za-z0-9\-/+]{1,24}", s)
    parts: list[str] = []
    if matched:
        parts.append(", ".join(matched))
    if ascii_tokens:
        parts.append(" ".join(ascii_tokens))
    return " ".join(parts).strip()


def build_discover_query(
    *,
    query: str | None = None,
    industry: str | None = None,
    country: str | None = None,
    countries: list[str] | None = None,
) -> tuple[str, list[str], list[str]]:
    """Build clean English Hunter Discover AI query + (country_list, default_product_codes)."""
    raw_q = " ".join(str(query or "").split()).strip()
    ind_id = str(industry or "").strip()
    ind_obj = next((x for x in INDUSTRY_PRESETS if x["id"] == ind_id), None)
    default_codes = list(ind_obj["product_codes"]) if ind_obj else ["AO-1010", "AO-168", "HALS-944", "UV-326"]

    country_list, loc_phrase = _resolve_region_and_countries(country, countries)

    # Check Russia/Iran across all inputs before building query
    joined_check = " ".join([raw_q, str(country or ""), " ".join(country_list)])
    if _BANNED_COUNTRY_RE.search(joined_check):
        raise ValueError("根据合规排除规则，禁止挖掘俄罗斯或伊朗客户")

    if not raw_q:
        base = ind_obj["en_phrase"] if ind_obj else INDUSTRY_PRESETS[0]["en_phrase"]
    elif _CJK_RE.search(raw_q):
        translated = _translate_zh_hint(raw_q)
        base_ind = ind_obj["en_phrase"] if ind_obj else "Plastic masterbatch and polymer compounding manufacturers"
        base = f"{translated}, {base_ind}" if translated else base_ind
    else:
        base = raw_q

    # Append location phrase if caller picked country/region and query doesn't already mention it
    if loc_phrase:
        low_base = base.lower()
        already_has_loc = any(c.lower() in low_base for c in country_list if c)
        if not already_has_loc:
            base = f"{base} in {loc_phrase}"

    return base.strip(), country_list, default_codes


def _infer_country_from_domain(domain: str) -> str:
    dom = str(domain or "").strip().lower()
    for tld, cname in _CCTLD_COUNTRY.items():
        if dom.endswith(tld):
            return cname
    return ""


def quota_snapshot(
    conn,
    *,
    force_refresh: bool = False,
    account_transport=None,
) -> dict[str, Any]:
    """Return live Hunter credits + Discover AI usage/remaining + presets + countries (never leaks key)."""
    key = _hunter_api_key()
    configured = bool(key or account_transport is not None)
    account_data: dict[str, Any] = {}
    account_error: str | None = None

    if configured:
        now_ts = time.monotonic()
        use_cache = (
            account_transport is None
            and not force_refresh
            and _ACCOUNT_CACHE.get("data") is not None
            and (now_ts - float(_ACCOUNT_CACHE.get("fetched_at") or 0.0)) < ACCOUNT_CACHE_TTL_SECONDS
        )
        if use_cache:
            account_data = dict(_ACCOUNT_CACHE["data"])
        else:
            try:
                raw = (account_transport or _http_fetch_account)(key)
                account_data = raw.get("data") if isinstance(raw, dict) and isinstance(raw.get("data"), dict) else {}
                if account_transport is None and account_data:
                    _ACCOUNT_CACHE["fetched_at"] = now_ts
                    _ACCOUNT_CACHE["data"] = dict(account_data)
            except urllib.error.HTTPError as exc:
                account_error = f"http_{exc.code}"
            except Exception as exc:
                account_error = type(exc).__name__

    quota_available = bool(configured and not account_error and account_data)
    reqs = account_data.get("requests") if isinstance(account_data.get("requests"), dict) else {}
    credits_raw = reqs.get("credits") if isinstance(reqs.get("credits"), dict) else {}
    searches_raw = reqs.get("searches") if isinstance(reqs.get("searches"), dict) else {}
    verif_raw = reqs.get("verifications") if isinstance(reqs.get("verifications"), dict) else {}

    reset_date = str(account_data.get("reset_date") or "") or None
    cycle_start = _cycle_start_from_reset(reset_date)
    discover_used, discover_all_time = _count_discover_runs(conn, cycle_start)
    discover_available = _discover_monthly_limit()
    discover_remaining = max(0, discover_available - discover_used)

    # Also surface Hunter Email Finder today usage from B2B service
    try:
        finder_today_used = B2B._today_finder_usage(conn)
    except Exception:
        finder_today_used = 0

    return {
        "ok": True,
        "version": VERSION,
        "configured": configured,
        "quota_available": quota_available,
        "plan_name": account_data.get("plan_name") or ("未配置" if not configured else "Unknown"),
        "reset_date": reset_date,
        "account_error": account_error,
        "credits": {
            "used": float(credits_raw.get("used") or 0),
            "available": float(credits_raw.get("available") or 0),
            "remaining": float(credits_raw.get("remaining") or 0),
        },
        "email_finder_searches": {
            "used": int(searches_raw.get("used") or 0),
            "available": int(searches_raw.get("available") or 0),
            "remaining": int(searches_raw.get("remaining") or 0),
            "crm_daily_used": finder_today_used,
            "crm_daily_cap": B2B._daily_cap_setting(),
        },
        "verifications": {
            "used": int(verif_raw.get("used") or 0),
            "available": int(verif_raw.get("available") or 0),
            "remaining": int(verif_raw.get("remaining") or 0),
        },
        "discover_ai": {
            "used": discover_used,
            "available": discover_available,
            "remaining": discover_remaining,
            "all_time_runs": discover_all_time,
            "reset_date": reset_date,
            "note": "CRM 本月已调用统计（不消耗上方邮箱 Credits）",
        },
        "countries": _list_enabled_countries(conn),
        "region_groups": REGION_GROUPS,
        "industries": INDUSTRY_PRESETS,
        "presets": DISCOVER_PRESETS,
        "recent_runs": _recent_runs(conn),
    }


def _existing_domain_and_name_sets(conn) -> tuple[set[str], set[str], set[str], set[str]]:
    cust_domains: set[str] = set()
    cust_names: set[str] = set()
    for r in conn.execute("SELECT domain, name FROM customers").fetchall():
        d = PQ._clean_domain(r["domain"])
        if d:
            cust_domains.add(d)
        n = _normalize_company_name(r["name"])
        if n:
            cust_names.add(n)

    cand_domains: set[str] = set()
    cand_names: set[str] = set()
    for r in conn.execute("SELECT domain, company_name, normalized_name FROM prospect_candidates").fetchall():
        d = PQ._clean_domain(r["domain"])
        if d:
            cand_domains.add(d)
        n = _normalize_company_name(r["normalized_name"] or r["company_name"])
        if n:
            cand_names.add(n)
    return cust_domains, cust_names, cand_domains, cand_names


_ISO2_COUNTRY: dict[str, str] = {
    "KR": "South Korea",
    "MY": "Malaysia",
    "VN": "Vietnam",
    "SG": "Singapore",
    "DE": "Germany",
    "IT": "Italy",
    "FR": "France",
    "ES": "Spain",
    "NL": "Netherlands",
    "BE": "Belgium",
    "PL": "Poland",
    "PT": "Portugal",
    "CZ": "Czech Republic",
    "GB": "United Kingdom",
    "UK": "United Kingdom",
    "RO": "Romania",
    "TH": "Thailand",
    "ID": "Indonesia",
    "PH": "Philippines",
    "JP": "Japan",
    "TW": "Taiwan",
    "US": "United States",
    "CA": "Canada",
    "MX": "Mexico",
    "BR": "Brazil",
    "AR": "Argentina",
    "CL": "Chile",
    "AU": "Australia",
    "TR": "Turkey",
    "AE": "UAE",
    "SA": "Saudi Arabia",
    "EG": "Egypt",
    "ZA": "South Africa",
}


def _infer_country_from_company_signals(domain: str, company_name: str) -> str:
    by_tld = _infer_country_from_domain(domain)
    if by_tld:
        return by_tld
    hay = f"{domain} {company_name}".lower()
    if re.search(r"\bsdn\.?\s*bhd\.?\b|malaysia", hay):
        return "Malaysia"
    if re.search(r"công ty tnhh|\bvietnam\b|vietmasterbatch|tungviet|hoachat", hay):
        return "Vietnam"
    if re.search(r"\bpte\.?\s*ltd\.?\b|singapore", hay):
        return "Singapore"
    if re.search(r"\bkorea\b|[\uac00-\ud7a3]", hay):
        return "South Korea"
    if re.search(r"\bgmbh\b|\bag\b.*\bgermany\b", hay):
        return "Germany"
    if re.search(r"\bs\.p\.a\.?\b|\bs\.r\.l\.?\b", hay):
        return "Italy"
    return ""


def _infer_country_from_meta(meta: dict[str, Any], explicit_country: str | None) -> str:
    if explicit_country and str(explicit_country).strip():
        c = str(explicit_country).strip()
        return _ISO2_COUNTRY.get(c.upper(), c)
    filters = meta.get("filters") if isinstance(meta.get("filters"), dict) else {}
    hq = filters.get("headquarters_location") if isinstance(filters.get("headquarters_location"), dict) else {}
    inc = hq.get("include") if isinstance(hq.get("include"), list) else []
    countries_found: list[str] = []
    for item in inc:
        if isinstance(item, dict) and item.get("country"):
            raw_c = str(item["country"]).strip()
            norm_c = _ISO2_COUNTRY.get(raw_c.upper(), raw_c)
            if norm_c not in countries_found:
                countries_found.append(norm_c)
    # Only assign a meta-level country when Hunter filtered by exactly ONE country
    if len(countries_found) == 1:
        return countries_found[0]
    return ""


def run_discover_ai(
    conn,
    *,
    query: str = "",
    country: str | None = None,
    countries: list[str] | None = None,
    industry: str | None = None,
    limit: int = 25,
    product_codes: list[str] | None = None,
    discover_transport=None,
    account_transport=None,
) -> dict[str, Any]:
    """Execute one Hunter Discover AI search and ingest deduplicated prospects into CRM."""
    clean_query, target_countries, default_codes = build_discover_query(
        query=query,
        industry=industry,
        country=country,
        countries=countries,
    )
    if len(clean_query) < 5:
        raise ValueError("请先选择客户行业或输入更具体的潜客描述")

    key = _hunter_api_key()
    if not key and discover_transport is None:
        raise ValueError("尚未配置 CRM_HUNTER_API_KEY，无法调用 Hunter Discover AI")

    snap_before = quota_snapshot(conn, account_transport=account_transport)
    if snap_before["discover_ai"]["remaining"] <= 0:
        raise ValueError(
            f"本月 Hunter Discover AI 次数已用尽（{snap_before['discover_ai']['used']}/{snap_before['discover_ai']['available']}）"
        )

    capped_limit = max(1, min(int(limit or 25), 50))
    codes = [str(x).strip() for x in (product_codes or default_codes) if str(x).strip()]
    started = now_str()

    # Perform live Hunter Discover AI HTTP call BEFORE opening write mutations
    try:
        resp = (discover_transport or _http_discover)(clean_query, capped_limit, key)
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read(500).decode("utf-8", errors="ignore")
        except Exception:
            pass
        raise RuntimeError(f"Hunter Discover API 请求失败 (HTTP {exc.code}): {detail[:200]}") from exc
    except Exception as exc:
        raise RuntimeError(f"Hunter Discover API 调用异常: {type(exc).__name__}: {exc}") from exc

    orgs = resp.get("data") if isinstance(resp, dict) and isinstance(resp.get("data"), list) else []
    meta = resp.get("meta") if isinstance(resp, dict) and isinstance(resp.get("meta"), dict) else {}
    single_target_country = (
        target_countries[0]
        if len(target_countries) == 1 and target_countries[0] not in ("Europe", "Asia", "Global")
        else ""
    )
    resolved_country = _infer_country_from_meta(meta, single_target_country or None)
    if _BANNED_COUNTRY_RE.search(resolved_country):
        raise ValueError("Hunter 返回的目标国家命中合规排除规则（俄罗斯/伊朗）")
    run_country_scope = target_countries if target_countries else ([resolved_country] if resolved_country else [])

    cust_domains, cust_names, cand_domains, cand_names = _existing_domain_and_name_sets(conn)
    run_id = IdGen(conn, "discovery_runs", "DRN").next()
    cand_idgen = IdGen(conn, "prospect_candidates", "PRO")
    ev_idgen = IdGen(conn, "prospect_evidence", "PEV")

    created_items: list[dict[str, Any]] = []
    skipped_existing_customer = 0
    skipped_existing_candidate = 0
    skipped_filtered = 0
    seen_batch_domains: set[str] = set()

    completed = now_str()
    queries_payload = [{
        "query": clean_query,
        "source": "hunter_discover_ai",
        "limit": capped_limit,
        "hunter_meta_results": meta.get("results"),
        "hunter_filters": meta.get("filters") or {},
    }]
    conn.execute(
        """INSERT INTO discovery_runs (
               id, product_scope, country_scope, created_by, queries_json,
               intent_stats_json, funnel_stats_json, progress_json,
               settings_snapshot_json, status, started_at, completed_at,
               found_companies, new_candidates, qualified_candidates
           ) VALUES (?,?,?,?,?,?,?,?,?,'running',?,?,0,0,0)""",
        (
            run_id,
            json.dumps(codes, ensure_ascii=False),
            json.dumps(run_country_scope, ensure_ascii=False),
            CREATED_BY,
            json.dumps(queries_payload, ensure_ascii=False),
            json.dumps({"hunter_discover_ai": {"returned": len(orgs)}}, ensure_ascii=False),
            json.dumps({"raw_results": len(orgs)}, ensure_ascii=False),
            json.dumps({"source": "hunter_discover_ai", "step": "ingesting"}, ensure_ascii=False),
            json.dumps({"version": VERSION, "limit": capped_limit}, ensure_ascii=False),
            started,
            completed,
        ),
    )

    for org in orgs:
        if not isinstance(org, dict):
            skipped_filtered += 1
            continue
        raw_domain = str(org.get("domain") or "").strip().lower()
        raw_name = " ".join(str(org.get("organization") or "").split()).strip()
        clean_dom = PQ._clean_domain(raw_domain)
        if not clean_dom or any(clean_dom.endswith(tld) for tld in _BANNED_TLDS):
            skipped_filtered += 1
            continue
        if DIR_POLICY.is_directory_or_platform_host(clean_dom):
            skipped_filtered += 1
            continue
        if not raw_name:
            raw_name = clean_dom.split(".", 1)[0].replace("-", " ").title()
        if _BANNED_COUNTRY_RE.search(raw_name):
            skipped_filtered += 1
            continue
        norm_name = _normalize_company_name(raw_name)
        if clean_dom in seen_batch_domains:
            skipped_existing_candidate += 1
            continue
        if clean_dom in cust_domains or (norm_name and norm_name in cust_names):
            skipped_existing_customer += 1
            continue
        if clean_dom in cand_domains or (norm_name and norm_name in cand_names):
            skipped_existing_candidate += 1
            continue
        seen_batch_domains.add(clean_dom)

        ec = org.get("emails_count") if isinstance(org.get("emails_count"), dict) else {}
        personal_cnt = int(ec.get("personal") or 0)
        generic_cnt = int(ec.get("generic") or 0)
        total_cnt = int(ec.get("total") or (personal_cnt + generic_cnt))

        # Higher priority & score when Hunter already indexes personal corporate emails
        if personal_cnt >= 3:
            rev_prio, rev_tier, score = 75, "high", 55
        elif personal_cnt >= 1:
            rev_prio, rev_tier, score = 65, "high", 48
        elif total_cnt >= 1:
            rev_prio, rev_tier, score = 55, "medium", 42
        else:
            rev_prio, rev_tier, score = 45, "medium", 35

        desc = (
            f"【Hunter Discover AI 潜客来源】查询：{clean_query}\n"
            f"Hunter 邮箱覆盖：个人邮箱 {personal_cnt} 个 / 通用邮箱 {generic_cnt} 个 / 合计 {total_cnt} 个；"
            "已入潜客池，待官网深研与联系人核验。"
        )
        cid = cand_idgen.next()
        website = f"https://{clean_dom}"
        cand_country = (
            single_target_country
            or _infer_country_from_company_signals(clean_dom, raw_name)
            or (resolved_country if resolved_country not in ("Europe",) else "")
        )
        cand_target_country = cand_country or (run_country_scope[0] if len(run_country_scope) == 1 else "")
        conn.execute(
            """INSERT INTO prospect_candidates (
                   id, discovery_run_id, company_name, normalized_name,
                   country, target_country, country_validation_status,
                   country_validation_reason, country_validation_signals_json,
                   website, domain, company_type, buyer_fit, buyer_fit_reason,
                   buyer_fit_signals_json, review_priority, review_tier,
                   review_priority_reason, description, contact_research_status,
                   contact_research_attempts, discovery_status, total_score,
                   created_at, updated_at
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'not_started',0,'discovered',?,?,?)""",
            (
                cid,
                run_id,
                raw_name[:160],
                norm_name[:160],
                cand_country or None,
                cand_target_country or None,
                "likely" if cand_country else "unknown",
                "Hunter Discover AI 国家筛选匹配" if cand_country else "多国/区域检索，待官网确认国家",
                json.dumps([f"hunter_discover_ai:{cand_country or ','.join(run_country_scope) or 'global'}"], ensure_ascii=False),
                website,
                clean_dom,
                "manufacturer_or_compounder",
                "target_buyer",
                f"Hunter Discover AI 命中目标行业（Hunter 个人邮箱数={personal_cnt}）",
                json.dumps([
                    "source:hunter_discover_ai",
                    f"hunter_personal_emails:{personal_cnt}",
                    f"hunter_generic_emails:{generic_cnt}",
                ], ensure_ascii=False),
                rev_prio,
                rev_tier,
                f"Hunter Discover AI 命中（个人邮箱={personal_cnt}, 总邮箱={total_cnt}）",
                desc,
                score,
                completed,
                completed,
            ),
        )
        ev_id = ev_idgen.next()
        conn.execute(
            """INSERT INTO prospect_evidence (
                   id, candidate_id, product_code, evidence_type, source_url,
                   source_title, raw_text, confidence, metadata_json,
                   provenance, observed_at, created_at
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                ev_id,
                cid,
                codes[0] if codes else None,
                "hunter_discover_ai",
                website,
                f"Hunter Discover AI: {raw_name}",
                desc,
                0.75 if personal_cnt > 0 else 0.60,
                json.dumps({
                    "run_id": run_id,
                    "query": clean_query,
                    "emails_count": {"personal": personal_cnt, "generic": generic_cnt, "total": total_cnt},
                }, ensure_ascii=False),
                "hunter_discover_ai",
                completed,
                completed,
            ),
        )
        created_items.append({
            "id": cid,
            "company_name": raw_name,
            "domain": clean_dom,
            "website": website,
            "country": cand_country or resolved_country,
            "emails_count": {"personal": personal_cnt, "generic": generic_cnt, "total": total_cnt},
            "total_score": score,
        })

    funnel = {
        "raw_results": len(orgs),
        "new_candidates": len(created_items),
        "skipped_existing_customer": skipped_existing_customer,
        "skipped_existing_candidate": skipped_existing_candidate,
        "skipped_filtered": skipped_filtered,
    }
    conn.execute(
        """UPDATE discovery_runs
              SET status = 'completed', completed_at = ?,
                  found_companies = ?, new_candidates = ?,
                  funnel_stats_json = ?, progress_json = ?
            WHERE id = ?""",
        (
            now_str(),
            len(orgs),
            len(created_items),
            json.dumps(funnel, ensure_ascii=False),
            json.dumps({"source": "hunter_discover_ai", "step": "completed", **funnel}, ensure_ascii=False),
            run_id,
        ),
    )
    SV.log_change(
        conn, "discovery_runs", run_id, "status", "running", "completed",
        reason=f"Hunter Discover AI 挖掘完成：返回 {len(orgs)} 家，新增潜客 {len(created_items)} 家",
        actor=CREATED_BY,
    )
    conn.commit()

    # Invalidate cached account snapshot so UI immediately reflects fresh quota
    _ACCOUNT_CACHE["fetched_at"] = 0.0
    snap_after = quota_snapshot(conn, force_refresh=True, account_transport=account_transport)
    return {
        "ok": True,
        "run_id": run_id,
        "query": clean_query,
        "country": ", ".join(run_country_scope) if run_country_scope else resolved_country,
        "found_companies": len(orgs),
        "new_candidates": len(created_items),
        "skipped_existing_customer": skipped_existing_customer,
        "skipped_existing_candidate": skipped_existing_candidate,
        "skipped_filtered": skipped_filtered,
        "items": created_items,
        "quota": snap_after,
        "sent": False,
        "promoted": 0,
    }
