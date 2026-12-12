"""DS-09-07 NRK Netherlands public members-directory adapter."""
from __future__ import annotations
import prospect_source_lifecycle_v3 as LIFE

import html
import re

import requests

import prospect_discovery_service as DS
import prospect_purchase_application_evidence as HQ
import prospect_source_identity_resolver as R
import prospect_website_research as PWR

ENTRY = "https://www.nrk.nl/over-de-federatie-nrk/onze-leden"
MAX_PAGES = 8
RESOLUTION_LIMIT = 15
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/130 Safari/537.36"

BUYER_HINTS = (
    "kunststof", "plastic", "plastics", "pack", "verpakking", "verpakkingen",
    "injection", "mould", "molding", "folie", "film", "recycling", "rubber",
    "bottle", "flessen", "thermo", "extrus", "compound",
)
PEER_HINTS = (
    "arkema", "azelis", "biesterfeld", "borealis", "albis", "bostik",
    "3m nederland", "brangs + heinrich", "distributor", "distribution",
)
MACHINERY_HINTS = (
    "arburg", "machine", "machines", "machinery", "moulds", "molds", "tooling", "axxicon",
)


def _fetch(url: str, fetcher=None) -> str:
    if fetcher:
        raw = fetcher(url)
        if hasattr(raw, "read"):
            raw = raw.read()
        return raw.decode("utf-8","ignore") if isinstance(raw,(bytes,bytearray)) else str(raw)
    r=requests.get(url,headers={"User-Agent":UA},timeout=25)
    r.raise_for_status()
    return r.text


def _clean(value: str) -> str:
    return re.sub(r"\s+"," ",html.unescape(re.sub(r"<[^>]+>"," ",str(value or "")))).strip()


def _fix_url(url: str) -> str:
    raw=html.unescape(str(url or "")).strip()
    raw=re.sub(r"^https?://https?://","https://",raw,flags=re.I)
    if raw.startswith("www."):
        raw="https://"+raw
    return raw


def extract_page(page: str) -> list[dict]:
    out=[]
    for href,label in re.findall(r'<a[^>]+href="([^"]+)"[^>]*>([\s\S]*?)</a>',str(page or ""),re.I):
        name=_clean(label)
        url=_fix_url(href)
        if not name or not url.startswith("http"):
            continue
        if "nrk.nl" in url.lower():
            continue
        if len(name)>140:
            continue
        if not re.search(r"[A-Za-z]",name):
            continue
        out.append({
            "company_name":name,
            "website":url,
            "source_url":ENTRY,
            "source_type":"association",
            "source_context_text":name,
        })
    # preserve order but dedupe
    seen=set(); dedup=[]
    for row in out:
        key=(row["company_name"].casefold(),row["website"].casefold())
        if key in seen: continue
        seen.add(key); dedup.append(row)
    return dedup


def collect_members(fetcher=None) -> list[dict]:
    out=[]
    for idx in range(MAX_PAGES):
        url=ENTRY if idx==0 else f"{ENTRY}?pageindex={idx}"
        out.extend(extract_page(_fetch(url,fetcher)))
    seen=set(); dedup=[]
    for row in out:
        key=row["company_name"].casefold()
        if key in seen: continue
        seen.add(key); dedup.append(row)
    return dedup



def collect_member_page(scan_cursor,fetcher=None):
    page=max(0,min(MAX_PAGES-1,int((scan_cursor or {}).get("page") or 0)))
    url=ENTRY if page==0 else f"{ENTRY}?pageindex={page}"
    return extract_page(_fetch(url,fetcher)),page


def buyer_score(row: dict) -> int:
    name=str(row.get("company_name") or "").casefold()
    if any(x in name for x in MACHINERY_HINTS):
        return -20
    if any(x in name for x in PEER_HINTS):
        return -10
    score=1
    if any(x in name for x in BUYER_HINTS):
        score+=5
    if row.get("website"):
        score+=2
    return score


def verified_site_buyer_role(resolution: dict, research_fn=None) -> dict:
    if resolution.get("status")!="verified":
        return {"fit":"unknown","reason":"official site unresolved","signals":[]}
    website=(resolution.get("resolution") or {}).get("website")
    if not website:
        return {"fit":"unknown","reason":"official site missing","signals":[]}
    research=(research_fn or PWR.research_website)(website,[],max_pages=3)
    text=research.get("combined_text") or ""
    lower=text.casefold()
    machinery=(
        "injection molding machines","injection moulding machines","machinebouw",
        "machines for plastics","kunststofmachines","mould manufacturer","mold manufacturer",
    )
    if any(x in lower for x in machinery):
        return {
            "fit":"unknown","reason":"verified official site primarily describes plastics machinery/tooling",
            "signals":["official_site_machinery_nonbuyer"],"negative_nonbuyer":True,
        }
    role=DS.classify_buyer_fit(text,research.get("company_type"),[])
    if role.get("fit") in {"target_buyer","distributor_buyer","mixed_peer_buyer","supplier_peer"}:
        return role
    app=HQ.classify_application_text(text)
    if app.get("strength")=="strong":
        return {
            "fit":"target_buyer",
            "reason":"verified official site has strong downstream polymer application evidence; purchase remains unverified",
            "signals":["hq03_application_ready"]+list(app.get("resins") or [])+list(app.get("applications") or []),
        }
    downstream=(
        "injection moulding","injection molding","spuitgieten","extrusion","extrusie",
        "plastic packaging","kunststof verpakkingen","verpakkingsindustrie","plastic products",
        "kunststofproducten","plastic bottles","kunststofflessen","thermoforming","thermovormen",
        "plastic recycling","kunststof recycling","kunststofrecycling",
    )
    if any(x in lower for x in downstream):
        return {
            "fit":"target_buyer",
            "reason":"verified official site shows downstream plastics processing/application activity; purchase remains unverified",
            "signals":["nrk_verified_downstream_processor"],
        }
    return role


def recover_source(item: dict, identity_limit: int=RESOLUTION_LIMIT, fetcher=None,
                   search_fn=None, research_fn=None, scan_cursor=None) -> dict:
    try:
        if scan_cursor is None:
            members=collect_members(fetcher)
            page=MAX_PAGES-1
        else:
            members,page=collect_member_page(scan_cursor,fetcher)
    except Exception as exc:
        return {
            "status":"fetch_failed","fetch_status":"fetch_failed","error":f"{type(exc).__name__}: {exc}",
            "scanned_count":0,"eligible_count":0,"selected_count":0,"verified_count":0,
            "buyer_ready_count":0,"pilot_ready":False,"identities":[],"resolutions":[],
            "filter":"nrk_name_hint_plus_verified_site_gate",
        }
    ranked=[x for x in members if buyer_score(x)>0]
    ranked.sort(key=lambda x:(buyer_score(x),x["company_name"]),reverse=True)
    selected,next_cursor=LIFE.scan_window(ranked,max(1,min(int(identity_limit or 1),RESOLUTION_LIMIT)),scan_cursor)
    if scan_cursor is not None:
        page_done=next_cursor["cycle_complete"]
        next_cursor.update({"page":page if not page_done else (page+1)%MAX_PAGES,
                            "cycle_complete":page_done and page==MAX_PAGES-1})
    resolutions=[]
    for identity in selected:
        direct=dict(identity)
        direct["profile_url"]=identity["website"]
        resolutions.append(R.resolve_official_site(
            direct,country="Netherlands",search_fn=search_fn,research_fn=research_fn
        ))
    verified=[x for x in resolutions if x.get("status")=="verified"]
    buyer_ready=[]
    for row in verified:
        try:
            role=verified_site_buyer_role(row,research_fn)
        except Exception:
            role={"fit":"unknown","reason":"website buyer research failed","signals":[]}
        row["site_buyer_role"]=role
        if role.get("fit") in {"target_buyer","distributor_buyer","mixed_peer_buyer"}:
            buyer_ready.append(row)
    return {
        "status":"recovery_compatible" if len(verified)>=2 else (
            "identity_extracted_but_unresolved" if members else "direct_static_html"
        ),
        "fetch_status":"direct_static_html",
        "scanned_count":len(members),
        "eligible_count":len(ranked),
        "selected_count":len(selected),
        "verified_count":len(verified),
        "buyer_ready_count":len(buyer_ready),
        "pilot_ready":len(verified)>=2 and len(buyer_ready)>=1,
        "scan_cursor":next_cursor,
        "identities":selected,
        "resolutions":resolutions,
        "filter":"nrk_name_hint_plus_verified_site_gate",
    }
