"""DS-09-04 AIPMA public members-directory compatibility adapter."""
from __future__ import annotations
import prospect_source_lifecycle_v3 as LIFE
import re
import prospect_public_source_crawler as C
import prospect_source_identity_resolver as R
import prospect_discovery_service as DS
import prospect_website_research as PWR

MAX_SCAN=40
RESOLUTION_LIMIT=5
PAGES=(1,2,3,4,5)
BUYER_TERMS=("compound","masterbatch","plastic","polymer","film","pipe","cable","packaging","mould","extrusion","sheet","recycler")
PEER_TERMS=("additive","antioxidant","stabilizer","stabiliser","flame retardant")
NONBUYER_TERMS=("machinery","equipment","moulds & dies","service","consultant")

def _clean(v): return re.sub(r"\s+"," ",re.sub(r"<[^>]+>"," ",str(v or ""))).strip()

def extract_members(html,source_url):
    chunks=re.split(r'(?=<div[^>]+data-name=["\x27])',str(html or ""),flags=re.I)
    out=[]
    for chunk in chunks:
        m=re.search(r'data-name=["\x27]([^"\x27]+)',chunk,re.I)
        if not m: continue
        name=_clean(m.group(1))
        def pfield(label):
            x=re.search(rf"<strong>\s*{re.escape(label)}\s*:\s*</strong>\s*([^<]*)",chunk,re.I)
            return _clean(x.group(1)) if x else ""
        category=pfield("CATEGORY")
        website=pfield("WEBSITE")
        email=pfield("EMAIL")
        products=""
        pm=re.search(r"<strong>\s*PRODUCTS\s*:\s*</strong>[\s\S]*?<table[^>]*>([\s\S]*?)</table>",chunk,re.I)
        if pm:
            cells=re.findall(r"<td[^>]*>([\s\S]*?)</td>",pm.group(1),re.I)
            products="; ".join(_clean(x) for i,x in enumerate(cells) if i%2==0 and _clean(x))
        out.append({"company_name":name,"source_url":source_url,"source_type":"association",
                    "category":category,"website":website,"email":email,"products":products,
                    "source_context_text":" ".join((category,products))})
    return out

def buyer_score(row):
    text=(str(row.get("category") or "")+" "+str(row.get("products") or "")).casefold()
    if any(x in text for x in NONBUYER_TERMS): return -10
    score=sum(2 for x in BUYER_TERMS if x in text)
    if any(x in text for x in PEER_TERMS): score-=2
    if str(row.get("category") or "").casefold()=="trader": score+=2
    return score

def verified_site_buyer_role(resolution,research_fn=None):
    if resolution.get("status")!="verified":
        return {"fit":"unknown","reason":"official site unresolved","signals":[]}
    site=resolution.get("resolution") or {}
    website=site.get("website")
    if not website:
        return {"fit":"unknown","reason":"official site missing","signals":[]}
    research=(research_fn or PWR.research_website)(website,[],max_pages=3)
    return DS.classify_buyer_fit(research.get("combined_text") or "",research.get("company_type"),[])

def directory_buyer_role(identity):
    category=str(identity.get("category") or "").casefold()
    text=str(identity.get("source_context_text") or "")
    if category=="trader":
        return {"fit":"distributor_buyer","reason":"AIPMA directory explicitly classifies company as TRADER","signals":["aipma_trader"]}
    return DS.classify_buyer_fit(text,None,[])

def recover_source(item,identity_limit=RESOLUTION_LIMIT,fetcher=None,search_fn=None,research_fn=None,scan_cursor=None):
    fetch=fetcher or C._fetch
    base=str(item.get("entry_url") or "https://www.aipma.net/members-directory/")
    identities=[]; seen=set(); fetch_status="fetch_failed"
    for p in PAGES:
        url=base if p==1 else base.rstrip("/")+"/index.php?pageno="+str(p)
        try:
            for row in extract_members(fetch(url),url):
                key=row["company_name"].casefold()
                if key not in seen:
                    seen.add(key); identities.append(row)
            fetch_status="direct"
        except Exception: pass
        if len(identities)>=MAX_SCAN: break
    ranked=[x for x in identities if buyer_score(x)>0]
    ranked.sort(key=buyer_score,reverse=True)
    selected,next_cursor=LIFE.scan_window(ranked,max(1,min(identity_limit,RESOLUTION_LIMIT)),scan_cursor)
    resolutions=[]
    for x in selected:
        # AIPMA's own website field is authoritative identity evidence. If it is
        # absent, do not guess a domain from generic web search at this gate.
        if not str(x.get("website") or "").strip():
            resolutions.append({"status":"source_identity_only","identity":x,
                                "diagnostics":{"reason":"aipma_website_missing_no_search_guess"}})
            continue
        direct=dict(x)
        direct["profile_url"]="https://"+str(x["website"]).strip().removeprefix("https://").removeprefix("http://")
        resolutions.append(R.resolve_official_site(direct,country="India",search_fn=search_fn,
                           research_fn=research_fn,profile_fetcher=fetch))
    verified=[x for x in resolutions if x.get("status")=="verified"]
    buyer_ready=[]
    for row in verified:
        try:
            directory_role=directory_buyer_role(row.get("identity") or {})
            row["site_buyer_role"]=directory_role if directory_role["fit"]=="distributor_buyer" else verified_site_buyer_role(row,research_fn)
        except Exception:
            row["site_buyer_role"]={"fit":"unknown","reason":"website buyer research failed","signals":[]}
        if row["site_buyer_role"]["fit"] in {"target_buyer","distributor_buyer","mixed_peer_buyer"}:
            buyer_ready.append(row)
    return {"scan_cursor":next_cursor,"status":"recovery_compatible" if len(verified)>=2 else ("identity_extracted_but_unresolved" if identities else fetch_status),
            "fetch_status":fetch_status,"scanned_count":len(identities),"eligible_count":len(ranked),
            "selected_count":len(selected),"verified_count":len(verified),"buyer_ready_count":len(buyer_ready),
            "pilot_ready":len(verified)>=2 and len(buyer_ready)>=1,
            "identities":selected,"resolutions":resolutions,"filter":"aipma_category_product_prefilter"}
