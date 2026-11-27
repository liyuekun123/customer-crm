"""Small, gap-directed search for NEW official product pages, not a retry of
general contact research or a shortcut around a prospect's on-hold policy.

Only substantive text from an exact-domain HTTPS product page can become
first-party category evidence. Search snippets are never saved as proof.
At most two new URLs checked/company every 30 days, and three companies/day,
no AI tokens; store at most one verified official page per candidate.
Nothing here updates identity, country, fit, contacts, hold, CRM or outbox.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import ipaddress
import json
import re
import uuid
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import httpx
import prospect_web_search as SEARCH
import prospect_website_research as WEBPAGE
import prospect_category_production as CATEGORY
import prospect_product_readiness_v3 as PRODUCT
import prospect_identity_risk as IDENTITY
import qg03_development_readiness as READY
from db import IdGen,get_conn,now_str

VERSION="official-category-evidence-supply-v1"
TZ=ZoneInfo("Asia/Shanghai")
PER_CYCLE_CAP=1
DAILY_CAP=3
RECHECK_DAYS=30
SEARCH_CAP=1
SEARCH_RESULT_CAP=6
MAX_NEW_PAGES=1
MAX_INSPECTED_PAGES=2
# Product pages built with Wix may exceed 800 KiB before text extraction.
# Strict streaming cap remains in place; 1.25 MiB covers the site observed
# during production validation without downloading unbounded media.
MAX_HTML_BYTES=1250000
TABLE="""CREATE TABLE IF NOT EXISTS prospect_category_enrichment_runs(
 id TEXT PRIMARY KEY,candidate_id TEXT NOT NULL,domain TEXT NOT NULL,
 status TEXT NOT NULL,query_text TEXT,search_results INTEGER DEFAULT 0,
 inspected_urls INTEGER DEFAULT 0,official_new_pages INTEGER DEFAULT 0,
 resulting_categories TEXT,error TEXT,created_at TEXT NOT NULL,finished_at TEXT
)"""
REPAIR_TABLE="""CREATE TABLE IF NOT EXISTS prospect_category_source_repairs(
 candidate_id TEXT PRIMARY KEY,source_run_id TEXT NOT NULL,
 status TEXT NOT NULL,inspected_urls INTEGER NOT NULL DEFAULT 0,
 new_official_pages INTEGER NOT NULL DEFAULT 0,
 source_url TEXT,error TEXT,created_at TEXT NOT NULL,finished_at TEXT
)"""
RELEVANT_HOLDS={"relevant_gateway_guard_blocked"}
DENY_PATH={"contact","contacts","about","careers","career","jobs","news",
           "press","sitemap","terms","privacy","newsletter","login",
           "catalogsearch","search","result","index"}
BLOCKED_EXT={".pdf",".doc",".docx",".zip",".jpg",".jpeg",".png",".svg",".webp"}


def _domain(s):
    value=str(s or "")
    try:
        parsed=urlparse(value if "://" in value else "https://"+value)
        h=(parsed.hostname or "").casefold().removeprefix("www.")
        if (not h or not h.endswith((".com",".net",".org",".eu",".it",".fr",
                    ".nl",".co.th",".com.vn",".com.ar",".co.id",".co.uk",
                    ".de",".tr",".com.tr",".com.my",".co.in"))
            or h in {"localhost","example.com"} or not "." in h):
            return ""
        try:ipaddress.ip_address(h);return ""
        except ValueError:pass
        if re.search(r"[^a-z0-9.\-]",h) or ".." in h:return ""
        return h
    except ValueError:return ""


def _safe_url(url,domain):
    try:
        u=urlparse(str(url or ""))
        if (u.scheme!="https" or u.username or u.password
                or u.port not in (None,443) or u.query or u.fragment
                or u.hostname is None):return False
        if u.hostname.casefold().removeprefix("www.")!=domain:return False
        path=u.path.casefold()
        if set(path.split("/")) & DENY_PATH:return False
        if any(path.endswith(ext) for ext in BLOCKED_EXT):return False
        if path in {"","/"}:return False
        return True
    except ValueError:return False


_PRODUCT_PAGE_PATH=re.compile(
    r"(?:product|produit|prodott|produkte|producto|additiv|"
    r"stabili|antioxid|antiossid|flame|retard|uv[-/]|"
    r"masterbatch|application|applicaz|formulation|"
    r"polymer[-/]compound|san-pham|ung-dung)",
    re.I,
)


def _cached_official_product_urls(conn,candidate):
    """Previously saved CRM URLs are fetch hints, never category proof.

    The new page still requires a fresh validated official-domain fetch.
    This helper performs no network lookup, promotion, or contact action.
    """
    domain=candidate["company_domain"]
    rows=conn.execute(
        """SELECT source_url,source_title,evidence_type FROM prospect_evidence
           WHERE candidate_id=? AND evidence_type IN
             ('web_search_result','category_opportunity','candidate_signal',
              'website_product_match','third_party_research_hint')
           ORDER BY created_at DESC,id DESC LIMIT 80""",
        (candidate["id"],),
    )
    found=[]
    seen=set()
    for item in rows:
        url=str(item["source_url"] or "").strip()
        if url in seen or not _safe_url(url,domain):continue
        if not _PRODUCT_PAGE_PATH.search(urlparse(url).path):continue
        if conn.execute(
            """SELECT 1 FROM prospect_evidence
               WHERE candidate_id=? AND source_url=?
                 AND evidence_type IN ('website_page','official_product')
               LIMIT 1""",(candidate["id"],url),
        ).fetchone():continue
        seen.add(url)
        found.append({
            "url":url,
            "title":str(item["source_title"] or "")[:200],
            "crm_saved_url_only":True,
        })
        if len(found)>=SEARCH_RESULT_CAP:break
    return found


def _bounded_product_url_order(conn,candidate,search_hits):
    """Deduplicate CRM-saved official URL hints and current search hits."""
    cached=_cached_official_product_urls(conn,candidate)
    searched=sorted(search_hits[:SEARCH_RESULT_CAP],key=lambda x:(
        0 if _PRODUCT_PAGE_PATH.search(str(x.get("url") or "")) else 1
    ))
    seen=set()
    ranked=[]
    for item in cached+searched:
        url=str(item.get("url") or "").strip()
        if url and url not in seen:
            seen.add(url)
            ranked.append(item)
    return ranked


def _table_exists(conn):
    return bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='prospect_category_enrichment_runs'"
    ).fetchone())


def _repair_exists(conn):
    return bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='prospect_category_source_repairs'"
    ).fetchone())


def _recent_budget(conn,candidate_id,recent):
    """Shared 30-day URL inspection ledger for primary AND repair paths.

    A source-parser repair can consume the two allowed official URLs even
    when its primary discovery search inspected zero. Read-only: no table
    creation, no repair runs and no change to contact research attempts.
    """
    attempts=list(conn.execute(
        """SELECT status,query_text,inspected_urls,created_at FROM prospect_category_enrichment_runs
           WHERE candidate_id=? AND created_at>=?
           ORDER BY created_at DESC,id DESC""",(candidate_id,recent),
    )) if _table_exists(conn) else []
    repairs=list(conn.execute(
        """SELECT status,inspected_urls,created_at FROM prospect_category_source_repairs
           WHERE candidate_id=? AND created_at>=?""",(candidate_id,recent),
    )) if _repair_exists(conn) else []
    used=sum(max(0,int(x["inspected_urls"] or 0)) for x in attempts+repairs)
    return attempts,repairs,used


def _balance_daily_work(conn,candidates,*,day=None):
    """Reserve one of three existing daily slots for eligible *approved* holds.

    Active discoveries retain the first slot. An allowable product-guard
    hold gets the next slot when none was checked today. This never widens
    on_hold eligibility or changes the 3/company-day spend policy.
    """
    if not candidates:return []
    day=day or dt.datetime.now(TZ).strftime("%Y-%m-%d")
    if not _table_exists(conn):return candidates
    recent=list(conn.execute(
        """SELECT r.candidate_id,p.discovery_status
           FROM prospect_category_enrichment_runs r
           LEFT JOIN prospect_candidates p ON p.id=r.candidate_id
           WHERE r.created_at>=?""",(day,),
    ))
    if len(recent)<1:return candidates
    if any(x["discovery_status"]=="on_hold" for x in recent):
        return candidates
    held=next((x for x in candidates if x["discovery_status"]=="on_hold"),None)
    return [held]+[x for x in candidates if x["id"]!=held["id"]] if held else candidates


def _prefer_existing_official_url_hints(conn,candidates):
    """Prioritize saved exact-domain product URLs inside existing status bands.

    URL hints never count as category proof or change hold eligibility.
    Preserve existing review-priority order for equal evidence readiness.
    """
    order={"discovered":0,"qualified":1,"on_hold":2}
    ranked=[]
    for index,candidate in enumerate(candidates):
        has_url=bool(_cached_official_product_urls(conn,candidate))
        ranked.append((order.get(candidate["discovery_status"],3),
                       0 if has_url else 1,index,candidate))
    return [item[3] for item in sorted(ranked,key=lambda item:item[:3])]


def _eligible(conn,*,as_of=None):
    as_of=as_of or dt.datetime.now(TZ)
    recent=(as_of.replace(tzinfo=None)-dt.timedelta(days=RECHECK_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    rows=[dict(r) for r in conn.execute(
        """SELECT * FROM prospect_candidates
           WHERE crm_customer_id IS NULL
             AND discovery_status IN ('discovered','qualified','on_hold')
             AND NOT EXISTS(SELECT 1 FROM discovery_runs dr WHERE dr.id=prospect_candidates.discovery_run_id AND dr.created_by='lookalike_pilot')
             AND buyer_fit IN ('target_buyer','distributor_buyer')
             AND country_validation_status='confirmed'
             AND review_priority>=45
           ORDER BY CASE discovery_status WHEN 'discovered' THEN 0
                       WHEN 'qualified' THEN 1 ELSE 2 END,
                    review_priority DESC,id LIMIT 100"""
    )]
    import prospect_inventory_v3 as INV
    _,duplicates=INV.canonical(conn)
    out=[]
    for p in rows:
        if p["id"] in duplicates:continue
        cid=p["id"]
        if p["discovery_status"]=="on_hold" and not (
            PRODUCT.is_category_only_hold(p)
        ):
            continue
        domain=_domain(p.get("domain") or p.get("website"))
        if not domain or IDENTITY.needs_repair(p["company_name"],domain):continue
        gates=READY.candidate(conn,p)
        if not (gates["identity_verified"] and gates["country_confirmed"]
                and gates["buyer_fit_evidence"] and gates["official_contacts"]):
            continue
        category,_=CATEGORY._evidence(conn,cid,domain)
        if PRODUCT.semantic_category_evidence(conn,p):continue
        if category:continue
        # Skip SEO/product-word mentions already shown only in the navigation;
        # targeted search still has to discover a NEW, substantive product URL.
        if _table_exists(conn) or _repair_exists(conn):
            history,repairs,inspected=_recent_budget(conn,cid,recent)
            if repairs or inspected>=MAX_INSPECTED_PAGES:
                continue
            if history:
                # One corrective probe is useful ONLY when CRM's own
                # evidence has changed the exact-domain query direction.
                # Repeating an identical no-URL query minutes later wastes
                # the scarce daily company quota. The separate parser repair
                # already covers malformed provider URL parsing.
                retry_search_only=(
                    len(history)==1
                    and history[0]["status"]=="no_qualifying_official_product_page"
                    and int(history[0]["inspected_urls"] or 0)==0
                    and str(history[0]["query_text"] or "").strip()
                        !=_query({**p,"company_domain":domain},conn)
                )
                if not retry_search_only:continue
        out.append({**p,"company_domain":domain})
    return _prefer_existing_official_url_hints(conn,out)


def _fetch(url):
    # Never follow redirects to unrelated IPs/domains. Bound response bytes
    # to avoid arbitrary HTML or huge files from a search result.
    with httpx.Client(
        timeout=httpx.Timeout(connect=6,read=9,write=5,pool=5),
        follow_redirects=False,trust_env=True,
        headers={"User-Agent":"LanjingCRM/1.0 (bounded official category evidence)",
                 "Accept":"text/html"},
    ) as client:
        with client.stream("GET",url) as resp:
            if resp.status_code!=200:return {"status":resp.status_code,"text":""}
            if "text/html" not in resp.headers.get("content-type","").lower():
                return {"status":200,"text":""}
            if int(resp.headers.get("content-length") or "0")>MAX_HTML_BYTES:
                return {"status":200,"text":""}
            raw=bytearray()
            for chunk in resp.iter_bytes():
                raw.extend(chunk)
                if len(raw)>MAX_HTML_BYTES:return {"status":200,"text":""}
            text,_=WEBPAGE._parse_html(raw.decode(resp.encoding or "utf-8",errors="replace"))
            return {"status":200,"text":" ".join(text.split())[:24000]}


_SEARCH_CATEGORY_TERMS={
    "Antioxidant":{
        "default":"antioxidant polymer products",
        "it":"antiossidanti plastica prodotti",
        "fr":"antioxydants plastique produits",
    },
    "UV Stabilization":{
        "default":"UV stabilizer plastic products",
        "it":"stabilizzanti UV plastica prodotti",
        "fr":"stabilisants UV plastique produits",
    },
    "Flame Retardant":{
        "default":"flame retardant plastic products",
        "it":"ritardanti fiamma plastica prodotti",
        "fr":"retardateurs flamme plastique produits",
    },
}


def _existing_category_hint(conn,p):
    """Choose a bounded SEARCH HINT, never substitute match data for proof.

    Stored product matches may include search snippets or broad category
    associations. They can direct the next official-page search, but only
    _validate_copy + production first-party preflight can establish a
    company's actual product offering.
    """
    if conn is None:return None
    rows=conn.execute(
        """SELECT dp.category,pm.match_type,pm.match_score
           FROM prospect_product_matches pm
           JOIN discovery_products dp ON dp.product_code=pm.product_code
           WHERE pm.candidate_id=? AND dp.is_active=1
             AND pm.match_type IN ('strong','medium')""",
        (p["id"],),
    ).fetchall()
    scores={}
    for row in rows:
        category=str(row["category"] or "")
        mapped=(
            "UV Stabilization" if category in {"UV Absorber","HALS"} else
            category if category in _SEARCH_CATEGORY_TERMS else None
        )
        if not mapped:continue
        weight=3 if row["match_type"]=="strong" else 1
        # Prevent large numbers of weak generic SKU hits from swamping a
        # specifically supported different category.
        scores[mapped]=max(scores.get(mapped,0),weight)
    if not scores:return None
    return sorted(scores,key=lambda x:(-scores[x],x))[0]


def _query(p,conn=None):
    domain=p["company_domain"]
    # One exact-domain query, not a broad OR list and never an extra call.
    # Without a credible stored hint use a neutral plastics-additive term
    # instead of hard-coding the same Flame Retardant query for *all* buyers.
    category=_existing_category_hint(conn,p)
    language=("it" if domain.endswith(".it") else
              "fr" if domain.endswith(".fr") else "default")
    terms=_SEARCH_CATEGORY_TERMS.get(category,{}).get(language)
    if not terms:
        terms=(
            "additivi plastica prodotti" if language=="it" else
            "additifs plastique produits" if language=="fr" else
            "plastic additives products"
        )
    return f"site:{domain} {terms}"


def _validate_copy(conn,p,url,body):
    """Use exactly the production category gate on one transient page."""
    clean=" ".join(str(body or "").split())[:24000]
    if len(clean)<200:return []
    low=clean.casefold()
    nav_noise=sum(low.count(x) for x in (
        "home about products contact","toggle nav search news careers",
        "skip to content home about",
    ))
    if nav_noise>=2:return []
    if any(x in low[:700] for x in (
        "verify you are human","enable javascript to continue","access denied",
        "captcha challenge","unusual traffic",
    )):return []
    # Evidence has to be actually about a company offering; a generic menu
    # on the home page is insufficient.
    if not CATEGORY.ASSERTED_OFFERING.search(clean):return []
    eid="TEMP-PRODUCT-"+uuid.uuid4().hex
    conn.execute("SAVEPOINT category_evidence_preview")
    try:
        conn.execute(
            """INSERT INTO prospect_evidence(
                 id,candidate_id,evidence_type,source_url,raw_text,
                 provenance,created_at)
               VALUES(?,?,'website_page',?,?,'temporary_preview',?)""",
            (eid,p["id"],url,clean,now_str()),
        )
        evidence,_=CATEGORY._evidence(conn,p["id"],p["company_domain"])
        return [x for x in evidence if x["source_url"]==url]
    finally:
        conn.execute("ROLLBACK TO category_evidence_preview")
        conn.execute("RELEASE category_evidence_preview")


def run_once(*,limit=PER_CYCLE_CAP,searcher=None,fetcher=None):
    searcher=searcher or SEARCH.search
    fetcher=fetcher or _fetch
    conn=get_conn()
    results=[]
    try:
        for candidate in _balance_daily_work(conn,_eligible(conn)):
            if len(results)>=max(0,min(int(limit),PER_CYCLE_CAP)):break
            cid=candidate["id"]
            stamp=now_str()
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(TABLE)
                used=conn.execute(
                    "SELECT COUNT(*) FROM prospect_category_enrichment_runs WHERE created_at>=?",
                    (stamp[:10],),
                ).fetchone()[0]
                if used>=DAILY_CAP:
                    conn.rollback();break
                if not any(x["id"]==cid for x in _eligible(conn)):
                    conn.rollback();continue
                run_id="CAE-"+uuid.uuid4().hex
                query=_query(candidate,conn)
                conn.execute(
                    """INSERT INTO prospect_category_enrichment_runs(
                     id,candidate_id,domain,status,query_text,created_at)
                     VALUES(?,?,?,'running',?,?)""",
                    (run_id,cid,candidate["company_domain"],query,stamp),
                )
                conn.commit()
            except Exception:
                conn.rollback();raise
            hits=[]
            errors=[]
            checked=0
            new_page=0
            validated=[]
            searched=0
            def page_hints():
                nonlocal hits,searched
                # Previously discovered company URLs are FREE hints. Inspect
                # them first and avoid another search entirely on success.
                yield from _cached_official_product_urls(conn,candidate)
                if new_page or checked>=MAX_INSPECTED_PAGES:return
                searched=1
                try:
                    hits=searcher(query,limit=SEARCH_RESULT_CAP) or []
                except Exception as ex:errors.append("search:"+type(ex).__name__)
                # One bounded fallback search, with URL deduplication below.
                yield from _bounded_product_url_order(conn,candidate,hits)
            ordered=page_hints()
            inspected_urls=set()
            for item in ordered:
                url=str(item.get("url") or "")
                if not _safe_url(url,candidate["company_domain"]):continue
                if url in inspected_urls:continue
                if conn.execute(
                    """SELECT 1 FROM prospect_evidence
                       WHERE candidate_id=? AND source_url=?
                         AND evidence_type IN ('website_page','official_product')
                       LIMIT 1""",
                    (cid,url),
                ).fetchone():continue
                if checked>=MAX_INSPECTED_PAGES or new_page>=MAX_NEW_PAGES:break
                inspected_urls.add(url)
                checked+=1
                try:
                    fetched=fetcher(url)
                    if fetched.get("status")!=200:continue
                    text=str(fetched.get("text") or "")
                    valid=_validate_copy(conn,candidate,url,text)
                    if not valid:continue
                    conn.execute(
                        """INSERT INTO prospect_evidence(
                          id,candidate_id,evidence_type,source_url,source_title,raw_text,
                          confidence,metadata_json,provenance,observed_at,created_at)
                          VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                        (IdGen(conn,"prospect_evidence","PEV").next(),cid,
                         "website_page",url,(item.get("title") or "")[:200],
                         " ".join(text.split())[:24000],0.8,
                         json.dumps({"category_level_only":True,
                                     "sku_purchase_proven":False,
                                     "source":(
                                         "crm_saved_discovery_url_checked"
                                         if item.get("crm_saved_url_only") else
                                         "targeted_new_official_product_page"
                                     ),
                                     "page_digest":hashlib.sha256(text.encode()).hexdigest()},
                                    ensure_ascii=False),
                         "official_category_enrichment",now_str(),now_str()),
                    )
                    new_page=1
                    validated=[x["category"] for x in valid]
                except Exception as ex:
                    errors.append("fetch_or_validate:"+type(ex).__name__)
                if new_page:break
            status=("new_official_category_evidence" if new_page else
                    "source_unavailable" if errors and not hits else
                    "no_qualifying_official_product_page")
            conn.execute(
                """UPDATE prospect_category_enrichment_runs SET status=?,
                   search_results=?,inspected_urls=?,official_new_pages=?,
                   resulting_categories=?,error=?,finished_at=? WHERE id=?""",
                (status,len(hits),checked,new_page,
                 json.dumps(validated,ensure_ascii=False),
                 ";".join(errors)[:400] or None,now_str(),run_id),
            )
            conn.commit()
            results.append({"candidate_id":cid,"name":candidate["company_name"],
                            "status":status,"search_results":len(hits),
                            "page_inspected":checked,"web_search_calls":searched,
                            "new_official_page":new_page,
                            "categories_for_human_review":validated})
        return {"ok":True,"version":VERSION,"processed":len(results),
                "new_official_category_pages":sum(x["new_official_page"] for x in results),
                "web_search_calls":sum(x["web_search_calls"] for x in results),
                "results":results,"provider_calls":0,"research_attempts_reset":0,
                "no_automatic_promotion":True,"no_outbound":True}
    finally:conn.close()


def report(conn):
    runs=list(conn.execute(
        """SELECT status,official_new_pages,created_at FROM prospect_category_enrichment_runs"""
    )) if _table_exists(conn) else []
    day=dt.datetime.now(TZ).strftime("%Y-%m-%d")
    repairs=list(conn.execute(
        "SELECT status,new_official_pages,created_at FROM prospect_category_source_repairs"
    )) if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='prospect_category_source_repairs'"
    ).fetchone() else []
    eligible=_eligible(conn)
    return {
        "today_attempts":sum(str(x["created_at"]).startswith(day) for x in runs),
        "daily_cap":DAILY_CAP,
        "attempted_total":len(runs),
        "verified_new_official_pages":(
            sum(int(x["official_new_pages"] or 0) for x in runs)
            +sum(int(x["new_official_pages"] or 0) for x in repairs)
        ),
        "parser_recovery_attempts":len(repairs),
        "eligible_for_targeted_enrichment":len(eligible),
        "eligible_with_saved_official_product_url_hint":sum(
            bool(_cached_official_product_urls(conn,p)) for p in eligible
        ),
        "failed_to_find_source":sum(x["status"]=="source_unavailable" for x in runs),
        "no_automatic_promotion":True,
    }


def recover_zero_fetch_parser_failures(*,limit=1,searcher=None,fetcher=None):
    """Use the *unused page-inspection budget* of a failed malformed-URL run.

    This is for the Oct 26 discovered Bing citation-space defect: attempts
    were counted, but NONE reached a company page. One repair/company, only
    same-day first-party candidates, max two repairs/day. Original run logs
    remain immutable and the repair is separately auditable.
    """
    searcher=searcher or SEARCH.search
    fetcher=fetcher or _fetch
    conn=get_conn()
    results=[]
    try:
        if not _table_exists(conn):
            return {"ok":True,"processed":0,"new_official_category_pages":0,
                    "no_outbound":True}
        day=dt.datetime.now(TZ).strftime("%Y-%m-%d")
        originals=[dict(x) for x in conn.execute(
            """SELECT r.id source_run_id,r.candidate_id,r.created_at,
                     r.inspected_urls,r.status
               FROM prospect_category_enrichment_runs r
               WHERE r.created_at>=? AND r.status='no_qualifying_official_product_page'
                 AND r.inspected_urls=0 AND r.official_new_pages=0
               ORDER BY r.created_at ASC,r.id ASC LIMIT 20""",
            (day,),
        )]
        for original in originals:
            if len(results)>=max(0,min(int(limit),1)):break
            cid=original["candidate_id"]
            window=(dt.datetime.now(TZ).replace(tzinfo=None)-
                    dt.timedelta(days=RECHECK_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
            attempts,repairs,used_urls=_recent_budget(conn,cid,window)
            if repairs or used_urls>=MAX_INSPECTED_PAGES:continue
            row=conn.execute("SELECT * FROM prospect_candidates WHERE id=?",(cid,)).fetchone()
            if not row:continue
            candidate=dict(row)
            domain=_domain(candidate.get("domain") or candidate.get("website"))
            if not domain or IDENTITY.needs_repair(candidate.get("company_name"),domain):continue
            if candidate["discovery_status"]=="on_hold" and not (
                candidate.get("contact_research_outcome")=="relevant_gateway_guard_blocked"
                and PRODUCT.is_category_only_hold(candidate)
            ):continue
            if candidate["discovery_status"] not in {"discovered","qualified","on_hold"}:continue
            gates=READY.candidate(conn,candidate)
            if not all((gates["identity_verified"],gates["country_confirmed"],
                        gates["buyer_fit_evidence"],bool(gates["official_contacts"]))):continue
            if CATEGORY._evidence(conn,cid,domain)[0]:continue
            candidate["company_domain"]=domain
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(REPAIR_TABLE)
                used=conn.execute(
                    "SELECT COUNT(*) FROM prospect_category_source_repairs WHERE created_at>=?",
                    (day,),
                ).fetchone()[0]
                already=conn.execute(
                    "SELECT 1 FROM prospect_category_source_repairs WHERE candidate_id=?",
                    (cid,),
                ).fetchone()
                if used>=2 or already:
                    conn.rollback()
                    if used>=2:break
                    continue
                conn.execute(
                    """INSERT INTO prospect_category_source_repairs(
                      candidate_id,source_run_id,status,created_at)
                      VALUES(?,?,'running',?)""",
                    (cid,original["source_run_id"],now_str()),
                )
                conn.commit()
            except Exception:
                conn.rollback();raise
            inspected=0
            saved=0
            source_url=None
            errors=[]
            try:hits=searcher(_query(candidate,conn),limit=SEARCH_RESULT_CAP) or []
            except Exception as exc:
                errors.append(type(exc).__name__)
                hits=[]
            ordered=_bounded_product_url_order(conn,candidate,hits)
            for row in ordered:
                url=str(row.get("url") or "")
                if not _safe_url(url,domain):continue
                if conn.execute(
                    """SELECT 1 FROM prospect_evidence
                       WHERE candidate_id=? AND source_url=?
                         AND evidence_type IN ('website_page','official_product')
                       LIMIT 1""",
                    (cid,url),
                ).fetchone():continue
                if inspected>=max(0,MAX_INSPECTED_PAGES-used_urls):break
                inspected+=1
                try:
                    fetched=fetcher(url)
                    if fetched.get("status")!=200:continue
                    body=str(fetched.get("text") or "")
                    evidence=_validate_copy(conn,candidate,url,body)
                    if not evidence:continue
                    conn.execute(
                        """INSERT INTO prospect_evidence(
                          id,candidate_id,evidence_type,source_url,source_title,raw_text,
                          confidence,metadata_json,provenance,observed_at,created_at)
                          VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                        (IdGen(conn,"prospect_evidence","PEV").next(),cid,
                         "website_page",url,str(row.get("title") or "")[:200],
                         " ".join(body.split())[:24000],0.8,
                         json.dumps({"category_level_only":True,"sku_purchase_proven":False,
                             "source":"recovered_exact_domain_bing_citation",
                             "source_run_id":original["source_run_id"],
                             "page_digest":hashlib.sha256(body.encode()).hexdigest()}),
                         "official_category_enrichment",now_str(),now_str()),
                    )
                    saved=1
                    source_url=url
                    break
                except Exception as exc:
                    errors.append(type(exc).__name__)
            conn.execute(
                """UPDATE prospect_category_source_repairs SET
                   status=?,inspected_urls=?,new_official_pages=?,source_url=?,
                   error=?,finished_at=? WHERE candidate_id=?""",
                ("new_official_category_evidence" if saved else "no_verified_page",
                 inspected,saved,source_url,";".join(errors)[:300] or None,now_str(),cid),
            )
            conn.commit()
            results.append({"candidate_id":cid,"name":candidate["company_name"],
                            "inspected_urls":inspected,
                            "new_official_page":saved,"source_url":source_url})
        return {"ok":True,"processed":len(results),
                "new_official_category_pages":sum(x["new_official_page"] for x in results),
                "results":results,"provider_calls":0,"no_outbound":True,
                "no_research_attempt_resets":True}
    finally:conn.close()
