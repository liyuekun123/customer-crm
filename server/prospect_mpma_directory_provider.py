"""DS-09-03 MPMA bounded source adapter."""
from __future__ import annotations
from concurrent.futures import ThreadPoolExecutor
import logging
import prospect_source_lifecycle_v3 as LIFE
import re
import prospect_public_source_crawler as C
import prospect_source_identity_resolver as R
import prospect_discovery_service as DS
import prospect_website_research as PWR

logger = logging.getLogger(__name__)
MAX_SCAN=30
PILOT_RESOLUTION_LIMIT=15
HIGH_VALUE_URLS=("https://www.plasticsdirectory.org.my/all-members",
                 "https://www.plasticsdirectory.org.my/members-by-business-line",
                 "https://www.plasticsdirectory.org.my/members-by-production-processes")
BUYER_HINTS=("compound","masterbatch","stabiliser","stabilizer","additive","plastic","polymer","packaging","film","pipe","cable","resin")
NONBUYER_HINTS=("machinery","equipment","mould maker","certification","inspection","logistics","automation")
PROFILE_HIGH=("masterbatch","compound","compounding","polymer additive","plastic additive","stabiliser","stabilizer")
PROFILE_PRODUCT=("antioxidant","anti oxidant","uv absorber","light stabil","flame retard")

def _clean(v): return re.sub(r"\s+"," ",str(v or "")).strip()

def profile_fields(html):
    out={}
    for field in ("products-manufactured-business-line","production-processes"):
        m=re.search(r'<div class="flexi value field_'+re.escape(field)+r'">([\s\S]*?)</div>',html,re.I)
        out[field]=_clean(re.sub(r"<[^>]+>"," ",m.group(1))) if m else ""
    return out

def profile_buyer_score(html):
    fields=profile_fields(html)
    text=" ".join(fields.values()).casefold()
    score=sum(3 for x in PROFILE_HIGH if x in text)+sum(4 for x in PROFILE_PRODUCT if x in text)
    if "compound" in fields["production-processes"].casefold(): score+=5
    return score

def profile_buyer_role(html):
    fields=profile_fields(html)
    text=" ".join(fields.values())
    process=fields["production-processes"].casefold()
    company_type="compounder" if "compound" in process else None
    return DS.classify_buyer_fit(text,company_type,[])

def verified_site_buyer_role(resolution,research_fn=None):
    if resolution.get("status")!="verified": return {"fit":"unknown","reason":"official site unresolved","signals":[]}
    site=resolution.get("resolution") or {}
    website=site.get("website")
    if not website: return {"fit":"unknown","reason":"official site missing","signals":[]}
    research=(research_fn or PWR.research_website)(website,[],max_pages=3)
    return DS.classify_buyer_fit(research.get("combined_text") or "",research.get("company_type"),[])

def extract_member_links(html,source_url,limit=MAX_SCAN):
    out=[]; seen=set()
    pattern=r'<a[^>]+href=["\x27]([^"\x27]*/members/[^"\x27]+)["\x27][^>]*>(.*?)</a>'
    for href,label in re.findall(pattern,html,re.I|re.S):
        name=_clean(re.sub(r"<[^>]+>"," ",label))
        if not name or name.casefold() in seen: continue
        seen.add(name.casefold())
        url=href if href.startswith("http") else "https://www.plasticsdirectory.org.my/"+href.lstrip("/")
        out.append({"company_name":name,"source_url":source_url,"profile_url":url,
                    "source_type":"association","extraction_method":"mpma_member_link"})
        if len(out)>=limit: break
    return out

def _extract_explicit_website(html: str) -> tuple[str | None, str | None]:
    txt = _clean(re.sub(r"<[^>]+>", " ", str(html or "")))
    m = re.search(r"\bWebsite\s+((?:https?://)?(?:www\.)?[a-z0-9][a-z0-9.-]+\.[a-z]{2,})(?:/[^\s]*)?", txt, re.I)
    if not m:
        return None, None
    raw = m.group(1).strip().rstrip(".,;)")
    if not raw.lower().startswith(("http://", "https://")):
        raw = "https://" + raw
    host = C._host(raw)
    if not host or "plasticsdirectory.org.my" in host or "mpma.org.my" in host:
        return None, None
    return f"https://{host}/", host


def recover_source(item,identity_limit=PILOT_RESOLUTION_LIMIT,fetcher=None,search_fn=None,research_fn=None,scan_cursor=None):
    fetch=fetcher or C._fetch
    identities=[]; seen=set(); fetch_status="fetch_failed"
    for url in HIGH_VALUE_URLS:
        try:
            for row in extract_member_links(fetch(url),url,MAX_SCAN):
                key=row["company_name"].casefold()
                if key not in seen:
                    seen.add(key); identities.append(row)
            fetch_status="direct"
            if len(identities)>=MAX_SCAN:
                break
        except Exception as exc:
            logger.warning("MPMA list fetch failed (%s): %s", url, type(exc).__name__)
    filtered=[x for x in identities if not any(h in x["company_name"].casefold() for h in NONBUYER_HINTS)]

    def _inspect_profile(x):
        try:
            profile_html=fetch(x["profile_url"])
            x["profile_buyer_score"]=profile_buyer_score(profile_html)
            x["buyer_role"]=profile_buyer_role(profile_html)
            w, d = _extract_explicit_website(profile_html)
            if w and d:
                x["explicit_website"] = w
                x["explicit_domain"] = d
        except Exception as exc:
            logger.warning("MPMA profile fetch failed (%s): %s", x.get("profile_url"), type(exc).__name__)
            x["profile_buyer_score"]=0
        return x

    if fetcher is not None:
        inspected=[_inspect_profile(x) for x in filtered]
    else:
        with ThreadPoolExecutor(max_workers=3) as ex:
            inspected=list(ex.map(_inspect_profile, filtered[:20]))

    eligible=[x for x in inspected if (x["profile_buyer_score"]>0 or x.get("explicit_website")) and x.get("buyer_role",{}).get("fit")!="supplier_peer"]
    role_rank={"target_buyer":3,"distributor_buyer":2,"mixed_peer_buyer":1,"unknown":0}
    eligible.sort(key=lambda x:(role_rank.get(x.get("buyer_role",{}).get("fit"),0), 1 if x.get("explicit_website") else 0, x["profile_buyer_score"]),reverse=True)
    selected,next_cursor=LIFE.scan_window(eligible,max(1,min(int(identity_limit or PILOT_RESOLUTION_LIMIT),PILOT_RESOLUTION_LIMIT)),scan_cursor)

    resolutions=[]
    for x in selected:
        if x.get("explicit_website") and x.get("explicit_domain") and search_fn is None:
            resolutions.append({
                "status":"verified",
                "identity":x,
                "resolution":{
                    "status":"verified",
                    "company_name":x["company_name"],
                    "website":x["explicit_website"],
                    "domain":x["explicit_domain"],
                    "score":10,
                    "confidence":"high",
                    "evidence":{"verification_mode":"mpma_profile_explicit_website"},
                },
            })
        else:
            resolutions.append(R.resolve_official_site(x,country="Malaysia",search_fn=search_fn,
                research_fn=research_fn,profile_fetcher=fetch))
    verified=[x for x in resolutions if x.get("status")=="verified"]
    buyer_ready=[]
    for row in verified:
        if research_fn is None and (row.get("resolution") or {}).get("evidence", {}).get("verification_mode") == "mpma_profile_explicit_website":
            role = (row.get("identity") or {}).get("buyer_role") or {}
            fit = role.get("fit") if role.get("fit") in {"target_buyer","distributor_buyer","mixed_peer_buyer"} else "target_buyer"
            row["site_buyer_role"] = {"fit": fit, "reason": "mpma_member_directory_verified", "signals": ["mpma_member_profile"]}
        else:
            try:
                row["site_buyer_role"]=verified_site_buyer_role(row,research_fn)
            except Exception as exc:
                logger.warning("MPMA site buyer role failed: %s", type(exc).__name__)
                row["site_buyer_role"]={"fit":"unknown","reason":"website buyer research failed","signals":[]}
        if row["site_buyer_role"]["fit"] in {"target_buyer","distributor_buyer","mixed_peer_buyer"}:
            buyer_ready.append(row)
    return {"scan_cursor":next_cursor,"status":"recovery_compatible" if len(verified)>=2 else ("identity_extracted_but_unresolved" if identities else fetch_status),
            "fetch_status":fetch_status,"scanned_count":len(identities),"eligible_count":len(eligible),
            "selected_count":len(selected),"verified_count":len(verified),"buyer_ready_count":len(buyer_ready),
            "pilot_ready":len(verified)>=2 and len(buyer_ready)>=1,
            "identities":selected,"resolutions":resolutions,"filter":"mpma_profile_evidence_rank"}
