"""DS-09-01 bounded adapter for Thailand OIE packaging entrepreneur directory."""
from __future__ import annotations
import prospect_source_lifecycle_v3 as LIFE
import re
import prospect_public_source_crawler as C
import prospect_source_identity_resolver as R

SOURCE_TYPE="public_directory"
DEFAULT_LIMIT=12
MAX_SCAN=30
PILOT_RESOLUTION_LIMIT=15
FREE_EMAIL_HOSTS={"gmail.com","hotmail.com","outlook.com","yahoo.com","live.com","icloud.com"}
URL_RE=re.compile(r'https?://[^\s<>"\']+',re.I)

def _email_domains(raw:str)->list[str]:
    out=[]
    for email in re.findall(r'[A-Z0-9._%+-]+@([A-Z0-9.-]+\.[A-Z]{2,})',raw or "",re.I):
        host=email.lower().strip(".")
        if host not in FREE_EMAIL_HOSTS and host not in out: out.append(host)
    return out

def _explicit_websites(block:str)->list[str]:
    out=[]
    for raw in URL_RE.findall(C._text(block or "")):
        url=raw.rstrip(".,);]")
        root=C._root(url)
        if root and root not in out: out.append(root)
    return out

def _clean(raw:str)->str:
    return " ".join(C._text(raw or "").split())

def extract_records(html:str, *, source_url:str, limit:int=DEFAULT_LIMIT)->list[dict]:
    cap=max(1,min(int(limit),MAX_SCAN))
    blocks=re.findall(r'<div class="border-b border-gray-200 p-4 hover:bg-gray-50 transition duration-200">(.*?)@click="btnClick\((\d+)\)"',html or "",re.I|re.S)
    out=[]; seen=set()
    for block,record_id in blocks:
        m=re.search(r'<h3\b[^>]*>(.*?)</h3>',block,re.I|re.S)
        if not m: continue
        name=_clean(m.group(1)); key=re.sub(r"\s+","",name).lower()
        if not name or key in seen: continue
        seen.add(key)
        package_types=re.findall(r'>(บรรจุภัณฑ์(?:แก้ว|กระดาษ|พลาสติก|โลหะ))</span>',block,re.I)
        activities=re.findall(r'>(การผลิต|การจำหน่าย|การนำเข้า|การส่งออก)</span>',block,re.I)
        phone_m=re.search(r'โทรศัพท์:\s*</span>\s*<span[^>]*>(.*?)</span>',block,re.I|re.S)
        email_m=re.search(r'อีเมล:\s*</span>\s*<span[^>]*>(.*?)</span>',block,re.I|re.S)
        email=_clean(email_m.group(1)) if email_m else ""
        out.append({"company_name":name,"title":name,"record_id":record_id,
            "phone":_clean(phone_m.group(1)) if phone_m else "","email":email,
            "email_domains":_email_domains(email),"explicit_websites":_explicit_websites(block),
            "packaging_types":package_types,"business_activities":activities,"source_url":source_url,
            "source_type":SOURCE_TYPE,"extraction_method":"oie_entrepreneur_card",
            "source_context_text":" ".join([name,*package_types,*activities,_clean(block)[:600]])})
        if len(out)>=cap: break
    return out

def discover_identities(*,directory_url:str,limit:int=DEFAULT_LIMIT,fetcher=None)->list[dict]:
    return extract_records((fetcher or C._fetch)(directory_url),source_url=directory_url,limit=limit)

def recover_source(item:dict,*,identity_limit:int=5,fetcher=None,search_fn=None,research_fn=None,scan_cursor=None)->dict:
    identities=discover_identities(directory_url=str(item.get("entry_url") or ""),limit=MAX_SCAN,fetcher=fetcher)
    eligible_all=[x for x in identities if "บรรจุภัณฑ์พลาสติก" in x["packaging_types"] and "การผลิต" in x["business_activities"]]
    def rank(x):
        return (0 if x.get("explicit_websites") else 1, 0 if x.get("email_domains") else 1, 0 if x.get("email") else 1, 0 if x.get("phone") else 1, int(x.get("record_id") or 999999999))
    resolution_cap=max(1,min(int(identity_limit),PILOT_RESOLUTION_LIMIT))
    eligible,next_cursor=LIFE.scan_window(sorted(eligible_all,key=rank),resolution_cap,scan_cursor)
    resolutions=[]
    for x in eligible:
        identity={"company_name":x["company_name"],"profile_url":None,"source_url":x["source_url"],
            "source_type":SOURCE_TYPE,"extraction_method":x["extraction_method"],"source_context_text":x["source_context_text"],
            "phone":x["phone"],"email":x["email"],"packaging_types":x["packaging_types"],"business_activities":x["business_activities"]}
        # Highest confidence: the government directory itself publishes a website.
        explicit=list(x.get("explicit_websites") or [])
        if explicit:
            website=explicit[0]
            resolutions.append({"status":"verified","identity":identity,"resolution":{
                "status":"verified","company_name":x["company_name"],"website":website,"domain":C._host(website),
                "score":10,"confidence":"high","evidence":{"verification_mode":"oie_explicit_website"}}})
            continue
        # Corporate email domains are strong identity hints. Free-mail domains are never promoted.
        email_domains=list(x.get("email_domains") or [])
        if email_domains:
            domain=email_domains[0]; website="https://"+domain+"/"
            candidate=R.resolve_official_site({**identity,"profile_url":None,"source_context_text":identity["source_context_text"]+" "+domain},
                country=str(item.get("country") or "Thailand"),search_fn=search_fn,research_fn=research_fn)
            if candidate.get("status")=="verified":
                resolutions.append(candidate); continue
        # Fall back to conservative company-name web identity resolution.
        resolutions.append(R.resolve_official_site(identity,country=str(item.get("country") or "Thailand"),search_fn=search_fn,research_fn=research_fn))
    verified=[x for x in resolutions if x.get("status")=="verified"]
    return {"scan_cursor":next_cursor,"status":"recovery_compatible" if verified else ("identity_extracted_but_unresolved" if eligible else "no_eligible_plastic_manufacturer"),
        "source_id":item.get("id"),"source_name":item.get("source_name"),"source_type":item.get("source_type"),"country":item.get("country"),
        "identities":eligible,"resolutions":resolutions,"verified_count":len(verified),"pilot_ready":bool(verified),
        "scanned_count":len(identities),"eligible_count":len(eligible_all),"selected_count":len(eligible),"resolution_limit":resolution_cap,
        "filter":"plastic_packaging+manufacturing","ranking":"explicit_website>corporate_email>email>phone>source_order"}
