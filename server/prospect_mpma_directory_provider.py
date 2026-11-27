"""DS-09-03 MPMA bounded source adapter."""
from __future__ import annotations
import prospect_source_lifecycle_v3 as LIFE
import re
import prospect_public_source_crawler as C
import prospect_source_identity_resolver as R
import prospect_discovery_service as DS
import prospect_website_research as PWR

MAX_SCAN=30
PILOT_RESOLUTION_LIMIT=5
HIGH_VALUE_URLS=("https://www.plasticsdirectory.org.my/members-by-business-line",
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
        except Exception:
            pass
    eligible=[]
    for x in identities:
        if any(h in x["company_name"].casefold() for h in NONBUYER_HINTS): continue
        try:
            profile_html=fetch(x["profile_url"])
            x["profile_buyer_score"]=profile_buyer_score(profile_html)
            x["buyer_role"]=profile_buyer_role(profile_html)
        except Exception: x["profile_buyer_score"]=0
        if x["profile_buyer_score"]>0 and x.get("buyer_role",{}).get("fit")!="supplier_peer": eligible.append(x)
    role_rank={"target_buyer":3,"distributor_buyer":2,"mixed_peer_buyer":1,"unknown":0}
    eligible.sort(key=lambda x:(role_rank.get(x.get("buyer_role",{}).get("fit"),0),x["profile_buyer_score"]),reverse=True)
    selected,next_cursor=LIFE.scan_window(eligible,max(1,min(identity_limit,PILOT_RESOLUTION_LIMIT)),scan_cursor)
    resolutions=[R.resolve_official_site(x,country="Malaysia",search_fn=search_fn,
        research_fn=research_fn,profile_fetcher=fetch) for x in selected]
    verified=[x for x in resolutions if x.get("status")=="verified"]
    buyer_ready=[]
    for row in verified:
        try:
            row["site_buyer_role"]=verified_site_buyer_role(row,research_fn)
        except Exception:
            row["site_buyer_role"]={"fit":"unknown","reason":"website buyer research failed","signals":[]}
        if row["site_buyer_role"]["fit"] in {"target_buyer","distributor_buyer","mixed_peer_buyer"}:
            buyer_ready.append(row)
    return {"scan_cursor":next_cursor,"status":"recovery_compatible" if len(verified)>=2 else ("identity_extracted_but_unresolved" if identities else fetch_status),
            "fetch_status":fetch_status,"scanned_count":len(identities),"eligible_count":len(eligible),
            "selected_count":len(selected),"verified_count":len(verified),"buyer_ready_count":len(buyer_ready),
            "pilot_ready":len(verified)>=2 and len(buyer_ready)>=1,
            "identities":selected,"resolutions":resolutions,"filter":"mpma_profile_evidence_rank"}
