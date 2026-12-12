"""DS-09-07 Italy Unionplast/Federazione Gomma Plastica adapter."""
from __future__ import annotations
import prospect_source_lifecycle_v3 as LIFE

import html
import re
import urllib.parse

import requests

import prospect_discovery_service as DS
import prospect_purchase_application_evidence as HQ
import prospect_source_identity_resolver as R
import prospect_website_research as PWR

ENTRY = "https://www.federazionegommaplastica.it/aziende-associate/"
RESOLUTION_LIMIT = 15
PROFILE_SAMPLE_LIMIT = 12
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/130 Safari/537.36"

DOWNSTREAM_HINTS = (
    "film", "imball", "confezion", "pack", "tubi", "tubo", "profil", "lastr",
    "stamp", "iniez", "estrus", "termoform", "contenitori", "articoli plast",
    "component", "laminati plast", "materie plastiche", "plastica",
)
MACHINERY_HINTS = (
    "macchine", "macchinari", "impianti", "stampi", "mould", "mold", "tooling",
)


def _fetch(url: str, *, params=None, fetcher=None) -> str:
    if fetcher:
        raw = fetcher(url if not params else url + "?" + urllib.parse.urlencode(params, doseq=True))
        if hasattr(raw, "read"):
            raw = raw.read()
        return raw.decode("utf-8","ignore") if isinstance(raw,(bytes,bytearray)) else str(raw)
    r=requests.get(url,params=params,headers={"User-Agent":UA},timeout=30)
    r.raise_for_status()
    return r.text


def _clean(value: str) -> str:
    return re.sub(r"\s+"," ",html.unescape(re.sub(r"<[^>]+>"," ",str(value or "")))).strip()


def _normalise_website(raw: str | None) -> str | None:
    value=html.unescape(str(raw or "")).strip()
    if not value:
        return None
    value=re.sub(r"^//https?://","https://",value,flags=re.I)
    if value.startswith("//"):
        value="https:"+value
    if value.startswith("www."):
        value="https://"+value
    if not re.match(r"^https?://",value,re.I):
        value="https://"+value.lstrip("/")
    return value


def extract_cards(page: str) -> list[dict]:
    chunks=re.split(r'(?=<div class="br-element hubspot-post company-post)',str(page or ""))
    out=[]
    for chunk in chunks:
        name=re.search(r'hubspot-post-title[\s\S]*?<span>(.*?)<small',chunk,re.S|re.I)
        link=re.search(r'href="([^"]+)" title="Vai alla scheda"',chunk,re.I)
        if not (name and link):
            continue
        tags=[
            _clean(x) for x in re.findall(
                r'tag-label[^>]*>[\s\S]*?</i>\s*([^<]+)</span>',chunk,re.I
            )
        ]
        tags=list(dict.fromkeys(x for x in tags if x))
        out.append({
            "company_name":_clean(name.group(1)),
            "profile_url":html.unescape(link.group(1)),
            "association":"Unionplast" if "Unionplast" in tags else (tags[0] if tags else ""),
            "category":next((x for x in tags if x != "Unionplast"),""),
            "source_url":ENTRY,
            "source_type":"association",
        })
    return out


def _page_count(page: str) -> int:
    values=[int(x) for x in re.findall(r'/page/(\d+)/',str(page or ""))]
    return max(values) if values else 1


def collect_transformers(fetcher=None) -> list[dict]:
    params=[("company_association[]","platica"),("company_products[]","trasformatore")]
    first=_fetch(ENTRY,params=params,fetcher=fetcher)
    pages=min(_page_count(first),35)
    out=extract_cards(first)
    for idx in range(2,pages+1):
        url=f"{ENTRY}page/{idx}/"
        out.extend(extract_cards(_fetch(url,params=params,fetcher=fetcher)))
    seen=set(); dedup=[]
    for row in out:
        key=row["company_name"].casefold()
        if key in seen: continue
        seen.add(key); dedup.append(row)
    return dedup



def collect_transformer_page(scan_cursor, fetcher=None):
    """One directory page per autonomous scan, resume its identity window."""
    cursor=scan_cursor or {}
    page=max(1,min(35,int(cursor.get("page") or 1)))
    params=[("company_association[]","platica"),("company_products[]","trasformatore")]
    html=_fetch(ENTRY if page==1 else f"{ENTRY}page/{page}/",params=params,fetcher=fetcher)
    maximum=min(35,_page_count(html)) if page==1 else max(page,min(35,int(cursor.get("page_count") or page)))
    return extract_cards(html),page,maximum


def parse_profile(page: str) -> dict:
    raw=str(page or "")
    def attr(itemprop, attr_name, prefix=""):
        m=re.search(
            rf'<a[^>]+itemprop="{re.escape(itemprop)}"[^>]+{re.escape(attr_name)}="([^"]+)"',
            raw,re.I,
        )
        return (prefix+html.unescape(m.group(1)).strip()) if m else None
    website=None
    m=re.search(r'<a[^>]+itemprop="url"[^>]+href="([^"]+)"',raw,re.I)
    if m: website=_normalise_website(m.group(1))
    email=attr("email","href")
    if email and email.lower().startswith("mailto:"): email=email[7:]
    phone=attr("telephone","href")
    if phone and phone.lower().startswith("tel:"): phone=phone[4:]
    activity=""
    m=re.search(r'<p class="company-activity[^"]*">([\s\S]*?)</p>',raw,re.I)
    if m: activity=_clean(m.group(1))
    region=""
    m=re.search(r'<span itemprop="addressRegion">([^<]+)</span>',raw,re.I)
    if m: region=_clean(m.group(1))
    return {"website":website,"email":email,"phone":phone,"activity":activity,"region":region}


def profile_score(identity: dict) -> int:
    category=str(identity.get("category") or "").casefold()
    activity=str(identity.get("activity") or "").casefold()
    if category!="trasformatore":
        return -10
    if any(x in activity for x in MACHINERY_HINTS) and not any(x in activity for x in DOWNSTREAM_HINTS):
        return -20
    score=6
    if any(x in activity for x in DOWNSTREAM_HINTS): score+=4
    if identity.get("website"): score+=2
    if identity.get("email"): score+=1
    if identity.get("phone"): score+=1
    return score


def directory_buyer_role(identity: dict) -> dict:
    if profile_score(identity)<6:
        return {"fit":"unknown","reason":"Unionplast profile below transformer Buyer ICP gate","signals":[]}
    return {
        "fit":"target_buyer",
        "reason":"Unionplast explicitly classifies the company as Trasformatore and provides downstream activity evidence; purchase remains unverified",
        "signals":["unionplast_trasformatore"] + (
            ["unionplast_downstream_activity"] if identity.get("activity") else []
        ),
    }


def verified_site_buyer_role(resolution: dict, research_fn=None) -> dict:
    if resolution.get("status")!="verified":
        return {"fit":"unknown","reason":"official site unresolved","signals":[]}
    website=(resolution.get("resolution") or {}).get("website")
    if not website:
        return {"fit":"unknown","reason":"official site missing","signals":[]}
    research=(research_fn or PWR.research_website)(website,[],max_pages=3)
    text=research.get("combined_text") or ""
    lower=text.casefold()
    machinery=("macchine per plastica","macchinari per plastica","plastic machinery","mould manufacturer","mold manufacturer")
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
        "stampaggio plastica","stampaggio materie plastiche","iniezione plastica","estrusione",
        "film plastici","film barriera","imballaggi plastici","packaging plastico",
        "tubi in plastica","profili in plastica","articoli in plastica","materie plastiche",
    )
    if any(x in lower for x in downstream):
        return {
            "fit":"target_buyer",
            "reason":"verified official site shows downstream plastics processing/application activity; purchase remains unverified",
            "signals":["unionplast_verified_downstream_processor"],
        }
    return role


def recover_source(item: dict, identity_limit: int=RESOLUTION_LIMIT, fetcher=None,
                   search_fn=None, research_fn=None, scan_cursor=None) -> dict:
    try:
        if scan_cursor is None:
            cards=collect_transformers(fetcher)
            page=maximum=1
        else:
            cards,page,maximum=collect_transformer_page(scan_cursor,fetcher)
    except Exception as exc:
        return {
            "status":"fetch_failed","fetch_status":"fetch_failed","error":f"{type(exc).__name__}: {exc}",
            "scanned_count":0,"eligible_count":0,"selected_count":0,"verified_count":0,
            "buyer_ready_count":0,"pilot_ready":False,"identities":[],"resolutions":[],
            "filter":"unionplast_trasformatore_profile_activity_gate",
        }
    if scan_cursor is None:
        window=cards[:PROFILE_SAMPLE_LIMIT]
        next_cursor={"offset":0,"cycle_complete":True}
    else:
        cards=sorted(cards,key=lambda x:str(x.get("profile_url") or x.get("company_name") or ""))
        window,next_cursor=LIFE.scan_window(cards,min(PROFILE_SAMPLE_LIMIT,max(1,min(int(identity_limit or 1),RESOLUTION_LIMIT))),scan_cursor)
        page_done=next_cursor["cycle_complete"]
        next_cursor.update({"page":page if not page_done else (page+1 if page<maximum else 1),
                            "page_count":maximum,"cycle_complete":page_done and page>=maximum})
        if page_done: next_cursor["offset"]=0
    sampled=[]
    profile_errors=[]
    for row in window:
        identity=dict(row)
        try:
            identity.update(parse_profile(_fetch(row["profile_url"],fetcher=fetcher)))
        except Exception as exc:
            profile_errors.append(type(exc).__name__)
            identity.update({"website":None,"email":None,"phone":None,"activity":"","region":""})
        identity["source_context_text"]=" ".join(
            x for x in (identity.get("category"),identity.get("activity"),identity.get("region")) if x
        )[:5000]
        sampled.append(identity)
    eligible=[x for x in sampled if profile_score(x)>0]
    eligible.sort(key=lambda x:(profile_score(x),x["company_name"]),reverse=True)
    selected=eligible[:max(1,min(int(identity_limit or 1),RESOLUTION_LIMIT))]
    resolutions=[]
    for identity in selected:
        if not identity.get("website"):
            resolutions.append({
                "status":"source_identity_only","identity":identity,
                "diagnostics":{"reason":"unionplast_profile_website_missing_no_search_guess"},
            })
            continue
        # Keep the Federazione company profile as profile_url. The shared
        # resolver has a stronger source_profile_website_field path that
        # extracts the official website directly from this authoritative page
        # before considering generic search results.
        resolutions.append(R.resolve_official_site(
            dict(identity),country="Italy",search_fn=search_fn,research_fn=research_fn
        ))
    verified=[x for x in resolutions if x.get("status")=="verified"]
    buyer_ready=[]
    for row in verified:
        directory_role=directory_buyer_role(row.get("identity") or {})
        try:
            site_role=verified_site_buyer_role(row,research_fn)
        except Exception:
            site_role={"fit":"unknown","reason":"website buyer research failed","signals":[]}
        role=site_role
        if site_role.get("fit")=="unknown" and not site_role.get("negative_nonbuyer"):
            role=directory_role
        row["site_buyer_role"]=role
        if role.get("fit") in {"target_buyer","distributor_buyer","mixed_peer_buyer"}:
            buyer_ready.append(row)
    return {
        "status":"recovery_compatible" if len(verified)>=2 else (
            "identity_extracted_but_unresolved" if sampled else "direct_static_html"
        ),
        "fetch_status":"direct_static_html",
        "scanned_count":len(cards),
        "eligible_count":len(eligible),
        "selected_count":len(selected),
        "verified_count":len(verified),
        "buyer_ready_count":len(buyer_ready),
        "pilot_ready":len(verified)>=2 and len(buyer_ready)>=1,
        "scan_cursor":next_cursor if not profile_errors else (scan_cursor or {}),
        "scan_failed":bool(profile_errors),
        "profile_errors":profile_errors,
        "identities":selected,
        "resolutions":resolutions,
        "filter":"unionplast_trasformatore_profile_activity_gate",
    }
