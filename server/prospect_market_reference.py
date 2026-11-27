"""Country/product market references for human market selection.

These records are macro market context only. They are deliberately isolated
from company-level prospect scoring and never create candidates.
"""
from __future__ import annotations
import hashlib
from urllib.parse import urlparse

KNOWN_SOURCES={
    "trade_map": ("trademap.org", "Trade Map"),
    "un_comtrade": ("comtradeplus.un.org", "UN Comtrade"),
}


def source_kind(source_name: str | None, source_url: str | None) -> tuple[str,str,list[str]]:
    raw=" ".join(str(source_name or "").split()).strip(); host=(urlparse(str(source_url or "")).hostname or "").lower().removeprefix("www.")
    low=raw.lower(); warnings=[]
    if "trade map" in low or host.endswith("trademap.org"):
        if not host.endswith("trademap.org"): warnings.append("source name says Trade Map but URL is another public source")
        return "trade_map", raw or "Trade Map", warnings
    if "comtrade" in low or host.endswith("comtradeplus.un.org") or host.endswith("comtradeapi.un.org"):
        if not (host.endswith("un.org")): warnings.append("source name says Comtrade but URL is another public source")
        return "un_comtrade", raw or "UN Comtrade", warnings
    return "public_official_trade", raw or host or "Public trade source", warnings


def identity_key(data: dict) -> str:
    parts=[data.get(k) for k in ("country","product_code","category","source_kind","period","metric","hs_code","reporter","partner")]
    raw="|".join(" ".join(str(x or "").lower().split()) for x in parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def normalize(data: dict) -> tuple[dict,list[str]]:
    url=str(data.get("source_url") or "").strip(); p=urlparse(url)
    if p.scheme not in {"http","https"} or not p.netloc: raise ValueError("source_url must be a public http/https URL")
    country=" ".join(str(data.get("country") or "").split())
    if not country: raise ValueError("country is required")
    if not (data.get("product_code") or data.get("category")): raise ValueError("product_code or category is required")
    kind,name,warnings=source_kind(data.get("source_name"),url)
    out={
      "country":country,"product_code":data.get("product_code") or None,"category":data.get("category") or None,
      "source_kind":kind,"source_name":name,"source_url":url,"period":str(data.get("period") or "").strip() or None,
      "metric":str(data.get("metric") or "").strip() or None,"value":str(data.get("value") or "").strip() or None,
      "unit":str(data.get("unit") or "").strip() or None,"hs_code":str(data.get("hs_code") or "").strip() or None,
      "commodity_description":str(data.get("commodity_description") or "").strip() or None,
      "reporter":str(data.get("reporter") or "").strip() or None,"partner":str(data.get("partner") or "").strip() or None,
      "notes":str(data.get("notes") or "").strip() or None,"provenance":str(data.get("provenance") or "manual:web").strip() or "manual:web",
    }
    out["identity_key"]=identity_key(out); return out,warnings


def comtrade_public_adapter(*, params: dict, fetcher, limit: int=100) -> list[dict]:
    """Testable contract for a public Comtrade adapter; caller supplies bounded fetcher.

    No credential, browser, scraping or retry behavior lives here. A live adapter can
    be enabled later without changing market-reference semantics.
    """
    safe_limit=max(1,min(int(limit),100)); payload=fetcher(dict(params),safe_limit)
    if not isinstance(payload,list): return []
    return [dict(x) for x in payload[:safe_limit] if isinstance(x,dict)]
