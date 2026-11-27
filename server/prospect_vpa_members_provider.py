"""DS-09-02 bounded adapter for Vietnam Plastics Association member directory."""
from __future__ import annotations
import prospect_source_lifecycle_v3 as LIFE
import re
import prospect_public_source_crawler as C
import prospect_source_identity_resolver as R
import prospect_web_search as WS

MAX_SCAN=30
PILOT_RESOLUTION_LIMIT=5
SOURCE_TYPE="association"
NONBUYER_HINTS=("MÁY MÓC","THIẾT BỊ","UNIVERSITY","TRƯỜNG ĐH","VIỆN ","INSTITUTE","NGÂN HÀNG")
INDEX_QUERIES=(
    'site:vpas.vn/en/members/ "CÔNG TY"',
    'site:vpas.vn/en/members/ "Hồ sơ doanh nghiệp"',
    "site:vpas.vn/en/members Vietnam Plastics Association member",
)
NAV_OR_ASSOCIATION=("members","member","hiệp hội nhựa việt nam","vietnam plastics association","về chúng tôi","about us","trang chủ","home")
COMPANY_HINTS=("công ty","company","co.","corporation","corp","jsc","joint stock","plastic","plastics","polymer","resin","packaging","masterbatch","compound")

def _valid_index_identity(name:str,url:str,blob:str)->bool:
    n=_clean(name).strip(" -|")
    low=n.casefold()
    if len(n)<6 or low in NAV_OR_ASSOCIATION: return False
    if "vpas.vn" not in url.lower(): return False
    # Indexed recovery is identity-only. A detail page is ideal, but the
    # official VPA member-list result also exposes real member names in its
    # indexed snippet when the live page is unreachable from the CRM host.
    u=url.lower().rstrip("/")
    if "/members" not in u and "/member" not in u: return False
    if not any(h in low for h in COMPANY_HINTS): return False
    if "vietnam plastics association" in low or "hiệp hội nhựa việt nam" in low: return False
    return True

def _clean(raw:str)->str:
    return " ".join(C._text(raw or "").split())

def extract_member_names(html:str, *, source_url:str, limit:int=MAX_SCAN)->list[dict]:
    text=_clean(html)
    names=re.findall(r'(?:CÔNG TY|TỔNG CÔNG TY|VPĐD|CHI NHÁNH|DNTN|HỢP TÁC XÃ)[^<>]{4,140}',text,re.I)
    out=[]; seen=set()
    for raw in names:
        name=_clean(raw).strip(" -|")
        key=re.sub(r"\s+"," ",name).casefold()
        if not name or key in seen: continue
        seen.add(key)
        out.append({"company_name":name,"source_url":source_url,"source_type":SOURCE_TYPE,
            "extraction_method":"vpa_members_page","source_context_text":name})
        if len(out)>=max(1,min(int(limit),MAX_SCAN)): break
    return out

def indexed_member_identities(*,source_url:str,limit:int=MAX_SCAN,search_fn=None)->list[dict]:
    search=search_fn or WS.search
    out=[]; seen=set()
    for query in INDEX_QUERIES:
        try: rows=list(search(query,limit=min(20,limit)) or [])
        except Exception: continue
        for row in rows:
            url=str(row.get("url") or "")
            title=_clean(str(row.get("title") or ""))
            blob=_clean(" ".join([title,str(row.get("description") or "")]))
            if "vpas.vn" not in url.lower() and "vietnam plastics association" not in blob.lower(): continue
            candidates=re.findall(r'(?:CÔNG TY|TỔNG CÔNG TY|VPĐD|CHI NHÁNH|DNTN|HỢP TÁC XÃ)[^|–—]{4,140}',title,re.I)
            if not candidates and "vpas.vn/en/members" in url.lower():
                candidates=re.findall(r'(?:CÔNG TY|TỔNG CÔNG TY|VPĐD|CHI NHÁNH|DNTN|HỢP TÁC XÃ)[^|.;]{4,180}',str(row.get("description") or ""),re.I)
            if not candidates:
                title=re.sub(r'\s*[-|–—]\s*(?:VPA|Vietnam Plastics Association).*$','',title,flags=re.I)
                candidates=[title] if len(title)>=4 else []
            for raw in candidates:
                name=_clean(raw).strip(" -|")
                name=re.sub(r'\s*-\s*VPA\s*$','',name,flags=re.I).strip()
                # Search snippets can append VPA navigation/body text after the
                # company name. Keep only the company-name prefix when present.
                name=re.split(r'\s+(?:Website|Liên hệ|Trang chủ|Hội viên|Hồ sơ doanh nghiệp)\b',name,maxsplit=1,flags=re.I)[0].strip()
                key=name.casefold()
                if not _valid_index_identity(name,url,blob) or key in seen: continue
                seen.add(key)
                out.append({"company_name":name,"source_url":source_url,"profile_url":url,
                    "source_type":SOURCE_TYPE,"extraction_method":"vpa_search_index",
                    "source_context_text":blob[:600]})
                if len(out)>=limit: return out
    return out

def recover_source(item:dict,*,identity_limit:int=5,fetcher=None,search_fn=None,research_fn=None,scan_cursor=None)->dict:
    url=str(item.get("entry_url") or "")
    try:
        identities=extract_member_names((fetcher or C._fetch)(url),source_url=url,limit=MAX_SCAN)
        fetch_status="direct"
    except Exception as exc:
        identities=indexed_member_identities(source_url=url,limit=MAX_SCAN,search_fn=search_fn)
        fetch_status="indexed_recovery_after_"+type(exc).__name__
    eligible=[x for x in identities if not any(h.casefold() in x["company_name"].casefold() for h in NONBUYER_HINTS)]
    cap=max(1,min(int(identity_limit),PILOT_RESOLUTION_LIMIT))
    selected,next_cursor=LIFE.scan_window(eligible,cap,scan_cursor)
    resolutions=[R.resolve_official_site(x,country=str(item.get("country") or "Vietnam"),search_fn=search_fn,research_fn=research_fn) for x in selected]
    verified=[x for x in resolutions if x.get("status")=="verified" and (x.get("resolution") or {}).get("website")]
    return {"scan_cursor":next_cursor,"status":"recovery_compatible" if verified else ("identity_extracted_but_unresolved" if selected else fetch_status),
        "source_id":item.get("id"),"source_name":item.get("source_name"),"source_type":item.get("source_type"),"country":item.get("country"),
        "identities":selected,"resolutions":resolutions,"verified_count":len(verified),"pilot_ready":bool(verified),
        "scanned_count":len(identities),"eligible_count":len(eligible),"selected_count":len(selected),"resolution_limit":cap,
        "fetch_status":fetch_status,"filter":"exclude_obvious_nonbuyer_members"}
