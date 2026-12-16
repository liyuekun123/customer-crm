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
import procurement_linkedin_handoff_service as LH
import quickemailverification_service as QEV
import services as SV
import third_party_directory_policy as DIR_POLICY
from db import IdGen, get_conn, now_str

VERSION = "hunter-discover-ai-v1"
CREATED_BY = "hunter_discover_ai"
DOMAIN_SEARCH_ACTOR = "hunter_domain_search"
HUNTER_ACCOUNT_ENDPOINT = "https://api.hunter.io/v2/account"
HUNTER_DISCOVER_ENDPOINT = "https://api.hunter.io/v2/discover"
HUNTER_DOMAIN_SEARCH_ENDPOINT = "https://api.hunter.io/v2/domain-search"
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
        "id": "pa_nylon_compounding",
        "label": "PA6/PA66 尼龙改性 & 热稳定剂厂",
        "en_phrase": "Polyamide PA6 PA66 nylon compounding, glass-fiber reinforced engineering plastics and automotive under-the-hood plastic compound manufacturers",
        "product_codes": ["CuI", "KBr", "AO-1098", "ADP", "MCA"],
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
    ("热稳定剂", "copper halide heat stabilizers for polyamide"),
    ("尼龙", "polyamide nylon PA6 PA66"),
    ("聚酰胺", "polyamide PA6 PA66"),
    ("碘化亚铜", "copper(I) iodide CuI heat stabilizer"),
    ("溴化钾", "potassium bromide KBr heat stabilizer"),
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
    {
        "id": "eu_pa_nylon",
        "label": "欧洲 · PA6/PA66 尼龙改性 & 热稳定剂厂",
        "country": "region:europe_focus",
        "countries": ["Germany", "Italy", "France", "Poland", "Czech Republic", "Spain", "United Kingdom"],
        "industry": "pa_nylon_compounding",
        "query": "Polyamide PA6 PA66 nylon compounding and glass-fiber reinforced engineering plastics manufacturers in Germany, Italy, France, Poland, Czech Republic, Spain, and United Kingdom",
        "product_codes": ["CuI", "KBr", "AO-1098", "ADP", "MCA"],
    },
    {
        "id": "asia_pa_nylon",
        "label": "亚太 · PA6/PA66 尼龙改性厂（韩/马/越）",
        "country": "region:asia_focus",
        "countries": ["South Korea", "Malaysia", "Vietnam"],
        "industry": "pa_nylon_compounding",
        "query": "Polyamide PA6 PA66 nylon compounding and engineering plastics manufacturers in South Korea, Malaysia, and Vietnam",
        "product_codes": ["CuI", "KBr", "AO-1098", "ADP", "MCA"],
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


def _http_domain_search(domain: str, limit: int, api_key: str) -> dict[str, Any]:
    params = {"domain": domain, "limit": max(1, min(int(limit or 10), 10)), "api_key": api_key}
    if httpx is not None:
        resp = httpx.get(
            HUNTER_DOMAIN_SEARCH_ENDPOINT,
            params=params,
            headers={"Accept": "application/json", "User-Agent": "LanjingCRM/1.0"},
            timeout=HTTP_TIMEOUT_SECONDS,
        )
        resp.raise_for_status()
        return resp.json()
    qs = urllib.parse.urlencode(params)
    req = urllib.request.Request(
        f"{HUNTER_DOMAIN_SEARCH_ENDPOINT}?{qs}",
        headers={"Accept": "application/json", "User-Agent": "LanjingCRM/1.0"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
        return _read_json_body(resp, max_bytes=2 * 1024 * 1024)


def _existing_entity_maps(conn) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Build lookup maps for existing customers (with contact stats) and prospect candidates."""
    contact_stats: dict[str, dict[str, Any]] = {}
    try:
        for r in conn.execute(
            "SELECT customer_id, email, email_type, COALESCE(is_do_not_send, 0) AS dns FROM contacts"
        ).fetchall():
            cid = str(r["customer_id"] or "")
            if not cid:
                continue
            st = contact_stats.setdefault(cid, {"total": 0, "has_personal_email": False})
            st["total"] += 1
            addr = QEV.normalize(r["email"])
            if addr and "@" in addr and not int(r["dns"] or 0):
                local = addr.split("@", 1)[0]
                if str(r["email_type"] or "").lower() == "personal" or not PQ._is_generic_local_part(local):
                    st["has_personal_email"] = True
    except Exception:
        pass

    cust_by_domain: dict[str, dict[str, Any]] = {}
    cust_by_name: dict[str, dict[str, Any]] = {}
    for r in conn.execute("SELECT id, name, domain, country FROM customers").fetchall():
        d = dict(r)
        st = contact_stats.get(d["id"], {"total": 0, "has_personal_email": False})
        info = {
            "id": d["id"],
            "name": d.get("name") or "",
            "domain": PQ._clean_domain(d.get("domain")),
            "country": d.get("country") or "",
            "contact_count": st["total"],
            "has_personal_email": st["has_personal_email"],
        }
        if info["domain"]:
            cust_by_domain[info["domain"]] = info
        n = _normalize_company_name(info["name"])
        if n:
            cust_by_name[n] = info

    cand_by_domain: dict[str, dict[str, Any]] = {}
    cand_by_name: dict[str, dict[str, Any]] = {}
    for r in conn.execute(
        "SELECT id, company_name, normalized_name, domain, country, email, review_priority, review_tier, total_score "
        "FROM prospect_candidates"
    ).fetchall():
        d = dict(r)
        info = {
            "id": d["id"],
            "company_name": d.get("company_name") or "",
            "domain": PQ._clean_domain(d.get("domain")),
            "country": d.get("country") or "",
            "email": d.get("email") or "",
            "review_priority": int(d.get("review_priority") or 0),
            "review_tier": d.get("review_tier") or "low",
            "total_score": int(d.get("total_score") or 0),
        }
        if info["domain"]:
            cand_by_domain[info["domain"]] = info
        n = _normalize_company_name(d.get("normalized_name") or info["company_name"])
        if n:
            cand_by_name[n] = info

    return cust_by_domain, cust_by_name, cand_by_domain, cand_by_name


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

    cust_by_domain, cust_by_name, cand_by_domain, cand_by_name = _existing_entity_maps(conn)
    run_id = IdGen(conn, "discovery_runs", "DRN").next()
    cand_idgen = IdGen(conn, "prospect_candidates", "PRO")
    ev_idgen = IdGen(conn, "prospect_evidence", "PEV")

    created_items: list[dict[str, Any]] = []
    existing_customer_matches: list[dict[str, Any]] = []
    existing_candidate_matches: list[dict[str, Any]] = []
    skipped_existing_customer = 0
    skipped_existing_candidate = 0
    enriched_existing_customers = 0
    enriched_existing_candidates = 0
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
        ec = org.get("emails_count") if isinstance(org.get("emails_count"), dict) else {}
        personal_cnt = int(ec.get("personal") or 0)
        generic_cnt = int(ec.get("generic") or 0)
        total_cnt = int(ec.get("total") or (personal_cnt + generic_cnt))

        matched_cust = cust_by_domain.get(clean_dom) or (cust_by_name.get(norm_name) if norm_name else None)
        if matched_cust:
            skipped_existing_customer += 1
            seen_batch_domains.add(clean_dom)
            cust_id = matched_cust["id"]
            # 0-credit enrichment: backfill missing domain & log Hunter personal-email signal
            backfilled = False
            if not matched_cust["domain"] and clean_dom:
                conn.execute(
                    "UPDATE customers SET domain = ?, updated_at = ? WHERE id = ?",
                    (clean_dom, completed, cust_id),
                )
                SV.log_change(
                    conn, "customers", cust_id, "domain", "", clean_dom,
                    reason=f"Hunter Discover AI ({run_id}) 补充公司域名",
                    actor=CREATED_BY,
                )
                matched_cust["domain"] = clean_dom
                backfilled = True
            if personal_cnt >= 1:
                SV.log_change(
                    conn, "customers", cust_id, "hunter_discover_signal", "",
                    f"personal={personal_cnt},generic={generic_cnt},total={total_cnt},domain={clean_dom}",
                    reason=f"Hunter Discover AI ({run_id}) 发现已有客户存在 {personal_cnt} 个个人企业邮箱，可按需拉取补联系人",
                    actor=CREATED_BY,
                )
                backfilled = True
            if backfilled:
                enriched_existing_customers += 1
            existing_customer_matches.append({
                "customer_id": cust_id,
                "company_name": matched_cust["name"] or raw_name,
                "domain": matched_cust["domain"] or clean_dom,
                "country": matched_cust["country"] or _infer_country_from_company_signals(clean_dom, raw_name),
                "contact_count": matched_cust["contact_count"],
                "has_personal_email": matched_cust["has_personal_email"],
                "needs_personal_email": not matched_cust["has_personal_email"],
                "emails_count": {"personal": personal_cnt, "generic": generic_cnt, "total": total_cnt},
            })
            continue

        matched_cand = cand_by_domain.get(clean_dom) or (cand_by_name.get(norm_name) if norm_name else None)
        if matched_cand:
            skipped_existing_candidate += 1
            seen_batch_domains.add(clean_dom)
            cand_id = matched_cand["id"]
            if personal_cnt >= 1:
                new_prio = 75 if personal_cnt >= 3 else 65
                new_score = 55 if personal_cnt >= 3 else 48
                if new_prio > matched_cand["review_priority"] or new_score > matched_cand["total_score"]:
                    conn.execute(
                        "UPDATE prospect_candidates SET review_priority = ?, review_tier = 'high', "
                        "total_score = ?, updated_at = ? WHERE id = ?",
                        (max(new_prio, matched_cand["review_priority"]), max(new_score, matched_cand["total_score"]), completed, cand_id),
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
                        cand_id,
                        codes[0] if codes else None,
                        "hunter_discover_ai",
                        f"https://{clean_dom}",
                        f"Hunter Discover AI Signal: {raw_name}",
                        f"Hunter 邮箱覆盖：个人 {personal_cnt} / 通用 {generic_cnt} / 合计 {total_cnt}",
                        0.75,
                        json.dumps({"run_id": run_id, "emails_count": {"personal": personal_cnt, "generic": generic_cnt, "total": total_cnt}}, ensure_ascii=False),
                        "hunter_discover_ai",
                        completed,
                        completed,
                    ),
                )
                enriched_existing_candidates += 1
            existing_candidate_matches.append({
                "candidate_id": cand_id,
                "company_name": matched_cand["company_name"] or raw_name,
                "domain": matched_cand["domain"] or clean_dom,
                "country": matched_cand["country"] or _infer_country_from_company_signals(clean_dom, raw_name),
                "has_email": bool(matched_cand["email"]),
                "emails_count": {"personal": personal_cnt, "generic": generic_cnt, "total": total_cnt},
            })
            continue
        seen_batch_domains.add(clean_dom)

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
        "enriched_existing_customers": enriched_existing_customers,
        "enriched_existing_candidates": enriched_existing_candidates,
        "skipped_filtered": skipped_filtered,
        "items": created_items,
        "existing_customer_matches": existing_customer_matches,
        "existing_candidate_matches": existing_candidate_matches,
        "quota": snap_after,
        "sent": False,
        "promoted": 0,
    }


def _hunter_contact_sort_key(item: dict[str, Any]) -> tuple[int, int, int]:
    """Sort Hunter domain-search contacts: personal procurement/R&D/mgmt first, highest confidence first."""
    is_personal = 0 if str(item.get("type") or "").lower() == "personal" else 1
    role_text = " ".join(filter(None, [str(item.get("position") or ""), str(item.get("department") or "")]))
    rc = PQ._inferred_role_class(role_text, None)
    rc_rank = {"采购": 0, "供应链": 1, "技术研发": 2, "管理层": 3, "商务": 4}.get(rc, 5)
    conf = int(item.get("confidence") or 0)
    return (is_personal, rc_rank, -conf)


def _norm_person_key(name: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(name or "").lower()).strip()


def enrich_domain_contacts(
    conn,
    *,
    domain: str,
    customer_id: str | None = None,
    candidate_id: str | None = None,
    limit: int = 10,
    domain_transport=None,
    account_transport=None,
    qev_transport=None,
    mx_resolver=None,
    conn_factory=None,
) -> dict[str, Any]:
    """On-demand Hunter Domain Search (1 Credit) to pull, dedup, QEV-check, and save new contacts.

    Works for both existing CRM `customers` and `prospect_candidates`:
    - Deduplicates by normalized email and normalized person name.
    - Backfills missing fields (role, phone, LinkedIn, missing email, company country/notes)
      without overwriting existing confirmed data.
    - Never approves, schedules, or sends any communication.
    """
    clean_dom = PQ._clean_domain(domain)
    if not clean_dom:
        raise ValueError("缺少有效公司域名，无法调用 Hunter Domain Search")
    if any(clean_dom.endswith(tld) for tld in _BANNED_TLDS):
        raise ValueError("根据合规排除规则，禁止查寻俄罗斯或伊朗域名")
    if DIR_POLICY.is_directory_or_platform_host(clean_dom):
        raise ValueError("该域名属于第三方黄页或平台站，禁止拉取联系人")

    key = _hunter_api_key()
    if not key and domain_transport is None:
        raise ValueError("尚未配置 CRM_HUNTER_API_KEY，无法调用 Hunter Domain Search")

    snap_before = quota_snapshot(conn, account_transport=account_transport)
    if snap_before.get("quota_available") and float(snap_before["credits"]["remaining"]) < 1.0:
        raise ValueError("Hunter Credits 余额不足（< 1），无法执行 Domain Search")

    # Auto-resolve customer_id or candidate_id by domain if not explicitly provided
    target_cust = None
    if customer_id:
        row = conn.execute("SELECT id, name, domain, country, notes FROM customers WHERE id = ?", (customer_id,)).fetchone()
        if row:
            target_cust = dict(row)
    if target_cust is None:
        for r in conn.execute("SELECT id, name, domain, country, notes FROM customers WHERE COALESCE(TRIM(domain), '') <> ''").fetchall():
            if PQ._clean_domain(r["domain"]) == clean_dom:
                target_cust = dict(r)
                break

    target_cand = None
    if candidate_id:
        row = conn.execute(
            "SELECT id, company_name, domain, country, email, phone, linkedin_url, description, review_priority, total_score "
            "FROM prospect_candidates WHERE id = ?",
            (candidate_id,),
        ).fetchone()
        if row:
            target_cand = dict(row)
    elif target_cust is None:
        for r in conn.execute(
            "SELECT id, company_name, domain, country, email, phone, linkedin_url, description, review_priority, total_score "
            "FROM prospect_candidates WHERE COALESCE(TRIM(domain), '') <> ''"
        ).fetchall():
            if PQ._clean_domain(r["domain"]) == clean_dom:
                target_cand = dict(r)
                break

    if target_cust is None and target_cand is None:
        raise ValueError(f"在 CRM 客户库和潜客库中均未找到域名 {clean_dom} 对应的记录")

    capped_limit = max(1, min(int(limit or 10), 10))
    try:
        resp = (domain_transport or _http_domain_search)(clean_dom, capped_limit, key)
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read(500).decode("utf-8", errors="ignore")
        except Exception:
            pass
        raise RuntimeError(f"Hunter Domain Search 请求失败 (HTTP {exc.code}): {detail[:200]}") from exc
    except Exception as exc:
        raise RuntimeError(f"Hunter Domain Search 调用异常: {type(exc).__name__}: {exc}") from exc

    data = resp.get("data") if isinstance(resp, dict) and isinstance(resp.get("data"), dict) else {}
    raw_emails = data.get("emails") if isinstance(data.get("emails"), list) else []
    org_name = str(data.get("organization") or "").strip()
    hunter_country = _ISO2_COUNTRY.get(str(data.get("country") or "").strip().upper(), str(data.get("country") or "").strip())
    hunter_industry = str(data.get("industry") or "").strip()
    hunter_desc = str(data.get("description") or "").strip()
    hunter_pattern = str(data.get("pattern") or "").strip()
    hunter_company_li = str(data.get("linkedin") or "").strip()

    if _BANNED_COUNTRY_RE.search(hunter_country):
        raise ValueError("Hunter 返回的公司国家命中合规排除规则（俄罗斯/伊朗）")

    stamp = now_str()
    company_backfilled: list[str] = []
    added_contacts: list[dict[str, Any]] = []
    updated_contacts: list[dict[str, Any]] = []
    skipped_existing_contacts: list[dict[str, Any]] = []
    rejected_invalid_contacts: list[dict[str, Any]] = []

    # Sort returned contacts: personal procurement/R&D/mgmt first
    sorted_emails = sorted([e for e in raw_emails if isinstance(e, dict)], key=_hunter_contact_sort_key)

    # Check if QEV can run (use passed qev_transport in tests, or live QEV key in prod)
    qev_enabled = qev_transport is not None or bool(str(os.environ.get("CRM_QEV_API_KEY") or "").strip())
    open_conn_fn = conn_factory or get_conn
    max_qev_checks = 5

    # Pre-verify top new personal emails via QEV BEFORE opening any DB write transaction
    qev_results_by_email: dict[str, dict[str, Any]] = {}
    if target_cust is not None and qev_enabled:
        existing_email_set = {
            QEV.normalize(r["email"])
            for r in conn.execute("SELECT email FROM contacts WHERE customer_id = ?", (target_cust["id"],)).fetchall()
            if QEV.normalize(r["email"])
        }
        qev_checked = 0
        for item in sorted_emails:
            if qev_checked >= max_qev_checks:
                break
            addr = QEV.normalize(item.get("value"))
            if not addr or "@" not in addr or addr in existing_email_set:
                continue
            local, dom_part = addr.split("@", 1)
            if dom_part != clean_dom:
                continue
            ver_obj = item.get("verification") if isinstance(item.get("verification"), dict) else {}
            hunter_ver = str(ver_obj.get("status") or "").lower()
            confidence = int(item.get("confidence") or 0)
            if hunter_ver == "invalid" or confidence < 50:
                continue
            is_generic = str(item.get("type") or "").lower() != "personal" or PQ._is_generic_local_part(local)
            if is_generic:
                continue
            qev_checked += 1
            try:
                qev_results_by_email[addr] = PQ._queue_and_verify_qev(
                    addr,
                    conn_factory=open_conn_fn,
                    transport=qev_transport,
                    mx_resolver=mx_resolver,
                )
            except Exception:
                qev_results_by_email[addr] = {"error": "qev_skipped"}

    if target_cust is not None:
        cid = target_cust["id"]
        # Backfill missing company fields cleanly
        if not PQ._clean_domain(target_cust.get("domain")):
            conn.execute("UPDATE customers SET domain = ?, updated_at = ? WHERE id = ?", (clean_dom, stamp, cid))
            SV.log_change(conn, "customers", cid, "domain", "", clean_dom, reason="Hunter Domain Search 补充域名", actor=DOMAIN_SEARCH_ACTOR)
            company_backfilled.append(f"domain={clean_dom}")
        if not str(target_cust.get("country") or "").strip() and hunter_country:
            conn.execute("UPDATE customers SET country = ?, updated_at = ? WHERE id = ?", (hunter_country, stamp, cid))
            SV.log_change(conn, "customers", cid, "country", "", hunter_country, reason="Hunter Domain Search 补充国家", actor=DOMAIN_SEARCH_ACTOR)
            company_backfilled.append(f"country={hunter_country}")
        meta_bits = []
        if hunter_industry:
            meta_bits.append(f"行业：{hunter_industry}")
        if hunter_pattern:
            meta_bits.append(f"邮箱格式：{hunter_pattern}@{clean_dom}")
        if hunter_company_li:
            meta_bits.append(f"公司LinkedIn：{hunter_company_li}")
        if hunter_desc:
            meta_bits.append(f"简介：{hunter_desc[:180]}")
        old_cust_notes = str(target_cust.get("notes") or "")
        if meta_bits and "【Hunter公司信息】" not in old_cust_notes:
            note_line = f"【Hunter公司信息 {stamp[:10]}】" + "；".join(meta_bits)
            new_cust_notes = (old_cust_notes.rstrip() + "\n" + note_line).strip()
            conn.execute("UPDATE customers SET notes = ?, updated_at = ? WHERE id = ?", (new_cust_notes, stamp, cid))
            SV.log_change(conn, "customers", cid, "notes", "", note_line[:160], reason="Hunter Domain Search 补充公司资料", actor=DOMAIN_SEARCH_ACTOR)
            company_backfilled.append("company_profile_notes")

        existing_rows = [dict(r) for r in conn.execute("SELECT * FROM contacts WHERE customer_id = ? ORDER BY id", (cid,)).fetchall()]
        by_email: dict[str, dict[str, Any]] = {}
        by_name: dict[str, dict[str, Any]] = {}
        for c in existing_rows:
            em = QEV.normalize(c.get("email"))
            if em:
                by_email[em] = c
            nk = _norm_person_key(c.get("name"))
            if nk:
                by_name[nk] = c

        con_idgen = IdGen(conn, "contacts", "CON")
        max_new_adds = 8
        for item in sorted_emails:
            addr = QEV.normalize(item.get("value"))
            if not addr or "@" not in addr:
                continue
            local, dom_part = addr.split("@", 1)
            if dom_part != clean_dom:
                continue
            ver_obj = item.get("verification") if isinstance(item.get("verification"), dict) else {}
            hunter_ver = str(ver_obj.get("status") or "").lower()
            confidence = int(item.get("confidence") or 0)
            if hunter_ver == "invalid" or confidence < 50:
                rejected_invalid_contacts.append({"email": addr, "reason": f"hunter({hunter_ver or 'low_conf'},{confidence})"})
                continue

            is_generic = str(item.get("type") or "").lower() != "personal" or PQ._is_generic_local_part(local)
            # Only accept generic emails if customer currently has ZERO contacts at all
            if is_generic and (existing_rows or added_contacts):
                continue

            first_name = str(item.get("first_name") or "").strip()
            last_name = str(item.get("last_name") or "").strip()
            full_name = " ".join(x for x in (first_name, last_name) if x).strip()
            position = str(item.get("position") or "").strip()
            department = str(item.get("department") or "").strip()
            role_text = position or department
            role_class = PQ._inferred_role_class(role_text, None)
            phone = str(item.get("phone_number") or "").strip()
            li_url = LH.extract_linkedin_profile_url(item.get("linkedin"))

            # Case 1: Email already exists on a CRM contact -> backfill only missing info
            if addr in by_email:
                ex = by_email[addr]
                changed_fields: list[str] = []
                new_role = ex.get("role") or role_text
                new_rc = ex.get("role_class") or role_class
                new_phone = ex.get("phone") or phone
                old_notes = str(ex.get("notes") or "")
                new_notes = old_notes
                if not ex.get("role") and role_text:
                    changed_fields.append("role")
                if (not ex.get("role_class") or ex.get("role_class") in ("未分类", "未知", "其他")) and role_class:
                    new_rc = role_class
                    changed_fields.append("role_class")
                if not ex.get("phone") and phone:
                    changed_fields.append("phone")
                if li_url and li_url.lower() not in old_notes.lower():
                    new_notes = (old_notes.rstrip() + f"\nLinkedIn：{li_url}").strip()
                    changed_fields.append("linkedin")
                if changed_fields:
                    conn.execute(
                        "UPDATE contacts SET role = ?, role_class = ?, phone = ?, notes = ? WHERE id = ?",
                        (new_role, new_rc, new_phone, new_notes, ex["id"]),
                    )
                    SV.log_change(
                        conn, "contacts", ex["id"], ",".join(changed_fields), "",
                        f"Hunter补充({','.join(changed_fields)})",
                        reason=f"Hunter Domain Search ({clean_dom}) 为已有联系人补充缺失资料",
                        actor=DOMAIN_SEARCH_ACTOR,
                    )
                    updated_contacts.append({"id": ex["id"], "name": ex.get("name") or full_name, "email": addr, "role": new_role, "updated_fields": changed_fields})
                else:
                    skipped_existing_contacts.append({"id": ex["id"], "name": ex.get("name") or full_name, "email": addr})
                continue

            # Read pre-verified QEV result (verified before opening DB write tx)
            qev_passed = False
            qev_summary = ""
            qev_invalid = False
            vrow = qev_results_by_email.get(addr)
            if isinstance(vrow, dict) and not vrow.get("error"):
                verdict = str(vrow.get("verdict") or "")
                accept_all = vrow.get("accept_all")
                disposable = vrow.get("disposable")
                safe_to_send = vrow.get("safe_to_send")
                qev_summary = f"qev(verdict={verdict},accept_all={accept_all},safe={safe_to_send})"
                if verdict == "invalid" or disposable == 1:
                    qev_invalid = True
                elif verdict == "valid" and accept_all == 0 and disposable == 0 and safe_to_send == 1:
                    qev_passed = True
            elif isinstance(vrow, dict) and vrow.get("error"):
                qev_summary = str(vrow["error"])
            if qev_invalid:
                rejected_invalid_contacts.append({"email": addr, "reason": qev_summary})
                continue

            # Case 2: Same person exists without email -> enrich existing contact row
            nk = _norm_person_key(full_name)
            if nk and nk in by_name and not QEV.normalize(by_name[nk].get("email")):
                ex = by_name[nk]
                old_notes = str(ex.get("notes") or "")
                li_line = f"\nLinkedIn：{li_url}" if li_url and li_url.lower() not in old_notes.lower() else ""
                note_line = f"[Hunter Domain Search {stamp[:10]}] 补全邮箱 {addr} (conf={confidence}, hunter={hunter_ver or 'ok'}{', ' + qev_summary if qev_summary else ''}).{li_line}"
                new_notes = (old_notes.rstrip() + "\n" + note_line).strip()
                new_role = ex.get("role") or role_text
                new_rc = PQ._inferred_role_class(new_role, ex.get("role_class"))
                new_phone = ex.get("phone") or phone
                email_status = "valid" if (qev_passed or hunter_ver == "valid") else "unknown"
                verify_note = f"Hunter Domain Search(conf={confidence}) + {PQ.AUTO_UPGRADED_LABEL}" if qev_passed else f"Hunter Domain Search(conf={confidence}, status={hunter_ver or 'ok'})"
                conn.execute(
                    """UPDATE contacts
                          SET email = ?, email_type = ?, email_mx = 1, email_status = ?,
                              verify_result = ?, verify_note = ?, verified_at = ?,
                              role = ?, role_class = ?, phone = ?, notes = ?
                        WHERE id = ?""",
                    (
                        addr,
                        "generic" if is_generic else "personal",
                        email_status,
                        "通过" if qev_passed else (hunter_ver or "hunter_found"),
                        verify_note,
                        stamp,
                        new_role,
                        new_rc,
                        new_phone,
                        new_notes,
                        ex["id"],
                    ),
                )
                promoted = False
                if qev_passed and not is_generic:
                    rr = PQ._role_rank({"role": new_role, "role_class": new_rc})
                    promoted = PQ.promote_verified_contact(
                        conn, cid, ex["id"],
                        role=new_role, role_class=new_rc,
                        role_rank=rr if rr is not None else 4,
                        stamp=stamp, actor=DOMAIN_SEARCH_ACTOR,
                    )
                SV.log_change(conn, "contacts", ex["id"], "email", "", addr, reason=f"Hunter Domain Search 补全已有联系人邮箱 (promoted={promoted})", actor=DOMAIN_SEARCH_ACTOR)
                by_email[addr] = {**ex, "email": addr}
                updated_contacts.append({"id": ex["id"], "name": ex.get("name") or full_name, "email": addr, "role": new_role, "role_class": new_rc, "qev_passed": qev_passed, "promoted": promoted, "updated_fields": ["email"]})
                continue

            # Case 3: Brand-new contact -> insert cleanly
            if len(added_contacts) >= max_new_adds:
                continue
            new_cid = con_idgen.next()
            display_name = full_name or local.replace(".", " ").replace("_", " ").title()
            li_line = f"\nLinkedIn：{li_url}" if li_url else ""
            note_text = f"[Hunter Domain Search {stamp[:10]}] 来源域名 {clean_dom} (conf={confidence}, hunter={hunter_ver or 'ok'}{', ' + qev_summary if qev_summary else ''}).{li_line}"
            email_status = "valid" if (qev_passed or hunter_ver == "valid") else "unknown"
            verify_note = f"Hunter Domain Search(conf={confidence}) + {PQ.AUTO_UPGRADED_LABEL}" if qev_passed else f"Hunter Domain Search(conf={confidence}, status={hunter_ver or 'ok'})"
            conn.execute(
                """INSERT INTO contacts (
                       id, customer_id, name, role, role_class, email, email_type,
                       phone, email_status, is_primary, is_fallback, is_do_not_send,
                       source, verified_at, email_mx, verify_result, verify_note, notes
                   ) VALUES (?,?,?,?,?,?,?,?,?,0,0,0,?,?,1,?,?,?)""",
                (
                    new_cid,
                    cid,
                    display_name[:120],
                    role_text[:120] or None,
                    role_class,
                    addr,
                    "generic" if is_generic else "personal",
                    phone[:60] or None,
                    email_status,
                    DOMAIN_SEARCH_ACTOR,
                    stamp,
                    "通过" if qev_passed else (hunter_ver or "hunter_found"),
                    verify_note,
                    note_text,
                ),
            )
            promoted = False
            if qev_passed and not is_generic:
                rr = PQ._role_rank({"role": role_text, "role_class": role_class})
                promoted = PQ.promote_verified_contact(
                    conn, cid, new_cid,
                    role=role_text, role_class=role_class,
                    role_rank=rr if rr is not None else 4,
                    stamp=stamp, actor=DOMAIN_SEARCH_ACTOR,
                )
            SV.log_change(conn, "contacts", new_cid, "email", "", addr, reason=f"Hunter Domain Search 新增联系人 ({display_name}, {role_class}, promoted={promoted})", actor=DOMAIN_SEARCH_ACTOR)
            by_email[addr] = {"id": new_cid, "name": display_name, "email": addr}
            added_contacts.append({
                "id": new_cid,
                "name": display_name,
                "email": addr,
                "role": role_text,
                "role_class": role_class,
                "linkedin_url": li_url,
                "qev_passed": qev_passed,
                "promoted": promoted,
            })

    if target_cand is not None:
        pid = target_cand["id"]
        cand_contacts: list[dict[str, Any]] = []
        best_email = QEV.normalize(target_cand.get("email"))
        best_phone = str(target_cand.get("phone") or "").strip()
        best_li = str(target_cand.get("linkedin_url") or "").strip()
        for item in sorted_emails[:8]:
            addr = QEV.normalize(item.get("value"))
            if not addr or "@" not in addr:
                continue
            local, dom_part = addr.split("@", 1)
            if dom_part != clean_dom:
                continue
            ver_obj = item.get("verification") if isinstance(item.get("verification"), dict) else {}
            hunter_ver = str(ver_obj.get("status") or "").lower()
            confidence = int(item.get("confidence") or 0)
            if hunter_ver == "invalid" or confidence < 50:
                rejected_invalid_contacts.append({"email": addr, "reason": f"hunter({hunter_ver or 'low_conf'},{confidence})"})
                continue
            is_generic = str(item.get("type") or "").lower() != "personal" or PQ._is_generic_local_part(local)
            full_name = " ".join(x for x in (str(item.get("first_name") or "").strip(), str(item.get("last_name") or "").strip()) if x).strip()
            role_text = str(item.get("position") or item.get("department") or "").strip()
            role_class = PQ._inferred_role_class(role_text, None)
            phone = str(item.get("phone_number") or "").strip()
            li_url = LH.extract_linkedin_profile_url(item.get("linkedin"))
            cand_contacts.append({
                "name": full_name or local,
                "email": addr,
                "role": role_text,
                "role_class": role_class,
                "phone": phone,
                "linkedin_url": li_url,
                "type": "generic" if is_generic else "personal",
                "confidence": confidence,
                "verification": hunter_ver or "ok",
            })
            if not best_email or (not is_generic and PQ._is_generic_local_part(best_email.split("@", 1)[0])):
                best_email = addr
            if not best_phone and phone:
                best_phone = phone
            if not best_li and (li_url or hunter_company_li):
                best_li = li_url or hunter_company_li

        new_country = str(target_cand.get("country") or "").strip() or hunter_country
        if not str(target_cand.get("country") or "").strip() and hunter_country:
            company_backfilled.append(f"country={hunter_country}")
        lines = [
            f"- {c['name']} ({c['role'] or c['role_class']}) <{c['email']}>" + (f" · {c['linkedin_url']}" if c['linkedin_url'] else "")
            for c in cand_contacts
        ]
        summary_block = f"【Hunter Domain Search 拉取联系人 {stamp[:10]}（共 {len(cand_contacts)} 位）】\n" + "\n".join(lines) if lines else ""
        old_desc = str(target_cand.get("description") or "").rstrip()
        new_desc = (old_desc + "\n" + summary_block).strip() if summary_block and summary_block not in old_desc else old_desc
        new_prio = max(int(target_cand.get("review_priority") or 0), 80 if any(c["type"] == "personal" for c in cand_contacts) else 60)
        new_score = max(int(target_cand.get("total_score") or 0), 65 if any(c["type"] == "personal" for c in cand_contacts) else 50)
        conn.execute(
            """UPDATE prospect_candidates
                  SET country = ?, email = ?, phone = ?, linkedin_url = ?,
                      description = ?, review_priority = ?, review_tier = 'high',
                      total_score = ?, updated_at = ?
                WHERE id = ?""",
            (
                new_country or None,
                best_email or None,
                best_phone or None,
                best_li or None,
                new_desc,
                new_prio,
                new_score,
                stamp,
                pid,
            ),
        )
        ev_id = IdGen(conn, "prospect_evidence", "PEV").next()
        conn.execute(
            """INSERT INTO prospect_evidence (
                   id, candidate_id, product_code, evidence_type, source_url,
                   source_title, raw_text, confidence, metadata_json,
                   provenance, observed_at, created_at
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                ev_id,
                pid,
                None,
                "hunter_domain_search",
                f"https://{clean_dom}",
                f"Hunter Domain Search: {org_name or clean_dom}",
                summary_block or f"Hunter Domain Search 返回 0 个有效联系人 ({clean_dom})",
                0.85 if cand_contacts else 0.5,
                json.dumps({
                    "domain": clean_dom,
                    "country": hunter_country,
                    "industry": hunter_industry,
                    "pattern": hunter_pattern,
                    "contacts": cand_contacts,
                }, ensure_ascii=False),
                DOMAIN_SEARCH_ACTOR,
                stamp,
                stamp,
            ),
        )
        SV.log_change(conn, "prospect_candidates", pid, "email", str(target_cand.get("email") or ""), best_email or "", reason=f"Hunter Domain Search 拉取 {len(cand_contacts)} 位联系人写入潜客档案", actor=DOMAIN_SEARCH_ACTOR)
        if target_cust is None:
            added_contacts = cand_contacts

    conn.commit()
    _ACCOUNT_CACHE["fetched_at"] = 0.0
    snap_after = quota_snapshot(conn, force_refresh=True, account_transport=account_transport)
    return {
        "ok": True,
        "domain": clean_dom,
        "target_type": "customer" if target_cust is not None else "candidate",
        "customer_id": target_cust["id"] if target_cust is not None else None,
        "candidate_id": target_cand["id"] if target_cand is not None else None,
        "company_name": (target_cust["name"] if target_cust else target_cand["company_name"]) or org_name,
        "returned_emails": len(raw_emails),
        "added_contacts": added_contacts,
        "updated_contacts": updated_contacts,
        "skipped_existing_contacts": skipped_existing_contacts,
        "rejected_invalid_contacts": rejected_invalid_contacts,
        "company_backfilled": company_backfilled,
        "quota": snap_after,
        "sent": False,
    }
