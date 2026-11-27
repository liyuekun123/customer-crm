from __future__ import annotations
import prospect_source_lifecycle_v3 as LIFE
import html,json,re,urllib.parse,urllib.request
import prospect_source_identity_resolver as R
import prospect_discovery_service as DS
import prospect_website_research as PWR
import prospect_purchase_application_evidence as HQ

ENTRY="https://plexconcil.org/member/directory/1000"
API="https://plexconcil.org/member/getDirectories"
MAX_PAGES=5
MAX_SCAN=50
PILOT_RESOLUTION_LIMIT=5
BUYER_PANELS=("films","sheets","packaging","pipes","fittings","woven","fibc","medical","consumer","floor","laminates")
PEER_PANELS=("plastic raw materials","polymers","masterbatch","machinery","mould","dies")
MISSING_WEBSITES={"","*","not available","n/a","na","nil","none"}

def _clean(v):
    return re.sub(r"\s+"," ",html.unescape(re.sub(r"<[^>]+>"," ",str(v or "")))).strip()

def fetch_page(page=1,fetcher=None):
    data=urllib.parse.urlencode({"product":"","cname":"","city":"","region":"","sort":"","page":str(page)}).encode()
    req=urllib.request.Request(API,data=data,headers={"User-Agent":"Mozilla/5.0","X-Requested-With":"XMLHttpRequest"})
    raw=(fetcher(req) if fetcher else urllib.request.urlopen(req,timeout=20).read())
    if hasattr(raw,"read"): raw=raw.read()
    return json.loads(raw.decode("utf-8","ignore") if isinstance(raw,(bytes,bytearray)) else raw)

def extract_members(fragment):
    out=[]
    cards=re.findall(r'<div class="col-md-6 mb-4">(.*?)(?=<div class="col-md-6 mb-4">|$)',str(fragment or ""),re.S|re.I)
    for card in cards:
        m=re.search(r'<h5[^>]*>(.*?)</h5>',card,re.S|re.I)
        if not m: continue
        fields={}
        for label,val in re.findall(r'<tr><td>(.*?)</td><td[^>]*>:</td><td[^>]*>(.*?)</td></tr>',card,re.S|re.I):
            fields[_clean(label).casefold()]=_clean(val)
        em=re.search(r'data-email="([^"]*)"',card,re.I)
        name=_clean(m.group(1)); panel=fields.get("panel",""); category=fields.get("category","")
        out.append({"company_name":name,"city":fields.get("city"),"website":fields.get("website") or None,
          "email":html.unescape(em.group(1)).strip() if em else None,"panel":panel,"category":category,
          "source_url":ENTRY,"source_context_text":" ".join(x for x in (panel,category) if x)})
    return out

def buyer_score(row):
    panel=str(row.get("panel") or "").casefold()
    score=sum(3 for x in BUYER_PANELS if x in panel)
    if any(x in panel for x in PEER_PANELS): score-=4
    if "manufacturer" in str(row.get("category") or "").casefold(): score+=1
    return score

def _usable_website(value):
    v=str(value or "").strip()
    return "" if v.casefold() in MISSING_WEBSITES else v

def directory_buyer_role(identity):
    panel=str(identity.get("panel") or "").casefold()
    if any(x in panel for x in PEER_PANELS):
        return {"fit":"supplier_peer","reason":"PLEXCONCIL panel is upstream/raw-material/masterbatch/machinery",
                "signals":["plexconcil_upstream_panel"]}
    return DS.classify_buyer_fit(str(identity.get("source_context_text") or ""),None,[])

def verified_site_buyer_role(resolution,research_fn=None):
    if resolution.get("status")!="verified":
        return {"fit":"unknown","reason":"official site unresolved","signals":[]}
    site=resolution.get("resolution") or {}; website=site.get("website")
    if not website: return {"fit":"unknown","reason":"official site missing","signals":[]}
    research=(research_fn or PWR.research_website)(website,[],max_pages=3)
    text=research.get("combined_text") or ""
    role=DS.classify_buyer_fit(text,research.get("company_type"),[])
    if role.get("fit") in {"target_buyer","distributor_buyer","mixed_peer_buyer","supplier_peer"}:
        return role
    app=HQ.classify_application_text(text)
    if app.get("strength")=="strong":
        return {"fit":"target_buyer",
                "reason":"PLEXCONCIL verified official site shows strong downstream polymer application evidence; purchase remains unverified",
                "signals":["hq03_application_ready"]+list(app.get("resins") or [])+list(app.get("applications") or []),
                "application_profile":app}
    return role

def recover_source(source,identity_limit=PILOT_RESOLUTION_LIMIT,fetcher=None,resolver=None,research_fn=None,scan_cursor=None):
    identities=[]
    for page in range(1,MAX_PAGES+1):
        payload=fetch_page(page,fetcher)
        if payload.get("status")!="success": break
        identities.extend(extract_members(payload.get("data")))
        if len(identities)>=MAX_SCAN: break
    identities=identities[:MAX_SCAN]
    ranked=sorted((x for x in identities if buyer_score(x)>0),key=lambda x:(-buyer_score(x),0 if x.get("website") else 1,x["company_name"]))
    selected,next_cursor=LIFE.scan_window(ranked,identity_limit,scan_cursor); resolutions=[]; resolver=resolver or R.resolve_official_site
    for x in selected:
        website=_usable_website(x.get("website"))
        if not website:
            resolutions.append({"status":"source_identity_only","identity":x,
              "diagnostics":{"reason":"plexconcil_website_missing_no_search_guess"}})
            continue
        direct=dict(x); direct["profile_url"]="https://"+website.removeprefix("https://").removeprefix("http://")
        try: row=resolver(direct,country="India",research_fn=research_fn)
        except TypeError: row=resolver(direct)
        resolutions.append(row)
    verified=[x for x in resolutions if x.get("status")=="verified"]; buyer_ready=[]
    for row in verified:
        role=directory_buyer_role(row.get("identity") or {})
        if role["fit"]!="supplier_peer":
            try: role=verified_site_buyer_role(row,research_fn)
            except Exception: role={"fit":"unknown","reason":"website buyer research failed","signals":[]}
        row["site_buyer_role"]=role
        if role["fit"] in {"target_buyer","distributor_buyer","mixed_peer_buyer"}: buyer_ready.append(row)
    return {"scan_cursor":next_cursor,"status":"recovery_compatible" if len(verified)>=2 else ("identity_extracted_but_unresolved" if selected else "no_buyer_prefilter_matches"),
      "fetch_status":"direct_json_api","scanned_count":len(identities),"eligible_count":len(ranked),
      "selected_count":len(selected),"verified_count":len(verified),"buyer_ready_count":len(buyer_ready),
      "pilot_ready":len(verified)>=2 and len(buyer_ready)>=1,"identities":selected,"resolutions":resolutions,
      "trade_signal_status":"separate_not_promoted","filter":"plexconcil_panel_buyer_prefilter"}
