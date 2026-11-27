"""QG10: bounded verification of QG09 leads against original third-party pages.

No auto-upgrading to customs proof, exact-grade purchase, contacts, CRM or mail.
Fetch only an explicit allowlist of established third-party profile hosts.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import httpx
from db import get_conn, now_str
from prospect_website_research import _parse_html
import prospect_identity_risk as IDENTITY_RISK

VERSION="qg10-external-page-verification-v2"
TZ=ZoneInfo("Asia/Shanghai")
PER_CYCLE_CAP=2
DAILY_CAP=6
COOLDOWN_DAYS=14
MAX_PAGE_BYTES=180_000
ALLOWED_HOSTS={
    "tradeindata.com","tendata.com","topease.net",
    "rocketreach.co","en.nbd.ltd",
}
DDL="""CREATE TABLE IF NOT EXISTS qg10_source_checks (
 evidence_id TEXT PRIMARY KEY,
 candidate_id TEXT NOT NULL,
 checked_url TEXT NOT NULL,
 status TEXT NOT NULL,
 evidence_level TEXT NOT NULL,
 source_excerpt TEXT,
 source_digest TEXT,
 network_status INTEGER,
 error TEXT,
 checked_at TEXT NOT NULL
)"""


def _host(url):
    try:
        u=urlparse(str(url or ""))
        if u.scheme!="https" or not u.hostname or u.username or u.password:
            return ""
        if u.port not in (None,443):
            return ""
        return u.hostname.lower().removeprefix("www.")
    except ValueError:
        return ""


def _allowed(url):
    return _host(url) in ALLOWED_HOSTS


def _fetch(url):
    if not _allowed(url):raise ValueError("host_not_allowlisted")
    headers={"User-Agent":"LanjingCRM/1.0 (+bounded public-source verification)","Accept":"text/html"}
    with httpx.Client(
        timeout=httpx.Timeout(connect=6.0,read=8.0,write=5.0,pool=5.0),
        follow_redirects=False,trust_env=True,headers=headers,
    ) as client:
        with client.stream("GET",url) as resp:
            status=resp.status_code
            if status!=200:
                return {"status":status,"content_type":resp.headers.get("content-type",""),
                        "text":"","final_url":url}
            content_type=resp.headers.get("content-type","").lower()
            if "text/html" not in content_type:
                return {"status":status,"content_type":content_type,
                        "text":"","final_url":url}
            if int(resp.headers.get("content-length") or 0)>MAX_PAGE_BYTES:
                return {"status":status,"content_type":content_type,
                        "text":"","final_url":url,"oversize":True}
            raw=bytearray()
            for chunk in resp.iter_bytes():
                raw.extend(chunk)
                if len(raw)>MAX_PAGE_BYTES:
                    return {"status":status,"content_type":content_type,
                            "text":"","final_url":url,"oversize":True}
            encoding=resp.encoding or "utf-8"
            html=raw.decode(encoding,errors="replace")
            clean,_=_parse_html(html)
            return {"status":status,"content_type":content_type,
                    "text":" ".join(clean.split())[:18000],"final_url":url}


def _identity_tokens(company):
    import re
    parts=re.findall(r"[\w-]+",str(company or "").casefold())
    remove={"company","co","limited","ltd","gmbh","inc","group","plastic","plastics"}
    return [p for p in parts if len(p)>3 and p not in remove]


def classify(row,page):
    """A reachable third-party directory page never proves a customs shipment."""
    status=int(page.get("status") or 0)
    url=str(row["source_url"] or "")
    if not _allowed(url):
        return "blocked_url","unverified_search_result",None,None,status
    if page.get("final_url")!=url:
        return "unexpected_redirect","unverified_search_result",None,None,status
    if status!=200 or page.get("oversize") or "html" not in str(page.get("content_type","")).lower():
        return "unavailable_page","unverified_search_result",None,None,status
    body=" ".join(str(page.get("text") or "").split())
    if len(body)<100:
        return "insufficient_page_text","unverified_search_result",None,None,status
    low=body.casefold()
    if any(marker in low[:900] for marker in
           ("enable javascript to continue","access denied","captcha challenge",
            "verify you are human","blocked due to unusual traffic")):
        return "access_challenge","unverified_search_result",None,None,status
    tokens=_identity_tokens(row["company_name"])
    if not tokens or not all(t in low for t in tokens[:2]):
        return "company_mismatch","unverified_search_result",None,None,status
    # Store a bounded supporting excerpt anchored on company name, rather
    # than the original search result or a model-synthesized quotation.
    pos=max(0,low.find(tokens[0])-65)
    excerpt=body[pos:pos+500]
    page_digest=hashlib.sha256(body.encode()).hexdigest()
    if _host(url) in {"tradeindata.com","tendata.com","topease.net","en.nbd.ltd"}:
        level="trade_portal_company_page_only"
    else:
        level="third_party_company_profile_only"
    return "company_page_matched",level,excerpt,page_digest,status


def _exists(conn):
    return bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='qg10_source_checks'"
    ).fetchone())


def queue(conn,*,as_of=None):
    as_of=as_of or dt.datetime.now(TZ)
    start=(as_of-dt.timedelta(days=COOLDOWN_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    checked="" if not _exists(conn) else (
        "AND e.id NOT IN (SELECT evidence_id FROM qg10_source_checks WHERE checked_at>=?)"
    )
    args=[start] if checked else []
    return [dict(x) for x in conn.execute(
        """SELECT e.id evidence_id,e.candidate_id,p.company_name,p.domain,p.website,
                  e.source_url,e.source_title
           FROM prospect_evidence e
           JOIN prospect_candidates p ON p.id=e.candidate_id
           WHERE e.evidence_type='third_party_research_hint'
             AND p.discovery_status IN ('discovered','qualified')
             AND p.crm_customer_id IS NULL
             """+checked+"""
           ORDER BY e.created_at,e.id LIMIT 80""",
        args,
    ) if _allowed(x["source_url"])
        and not IDENTITY_RISK.needs_repair(
            x["company_name"],x["domain"] or x["website"]
        )]


def report(conn,*,as_of=None):
    as_of=as_of or dt.datetime.now(TZ)
    today=as_of.strftime("%Y-%m-%d")
    rows=[dict(r) for r in conn.execute(
        "SELECT * FROM qg10_source_checks ORDER BY checked_at DESC,evidence_id"
    )] if _exists(conn) else []
    today_used=sum(x["checked_at"][:10]==today for x in rows)
    verified=[x for x in rows if x["status"]=="company_page_matched"]
    from collections import Counter
    statuses=Counter(x["status"] for x in rows)
    leads={x["id"]:dict(x) for x in conn.execute(
        "SELECT id,source_title FROM prospect_evidence WHERE evidence_type='third_party_research_hint'"
    )}
    return {
        "ok":True,"version":VERSION,
        "today_checks":today_used,"daily_cap":DAILY_CAP,
        "today_remaining":max(0,DAILY_CAP-today_used),
        "total_checked":len(rows),"company_pages_matched":len(verified),
        "trade_portal_pages_matched":sum(x["evidence_level"]=="trade_portal_company_page_only"
                                         for x in rows),
        "confirmed_customs_shipments":0,
        "unverified_or_inaccessible":len(rows)-len(verified),
        "eligible_now":len(queue(conn,as_of=as_of)),
        "status_counts":dict(statuses),
        "recent":[{
            "company_id":x["candidate_id"],"source_title":leads.get(x["evidence_id"],{}).get("source_title"),
            "url":x["checked_url"],"status":x["status"],
            "level":x["evidence_level"],"excerpt":x["source_excerpt"],
            "checked_at":x["checked_at"],"error":x["error"],
        } for x in rows[:12]],
        "provenance":"QG09 URLs -> bounded original public HTML page checks",
        "provider_tokens_spent":0,
        "cost_usd":None,
        "safety":{"no_trade_claim_without_transaction_document":True,
                  "no_grade_purchase_assertion":True,
                  "no_contact_creation":True,"no_official_research_reset":True,
                  "no_customer_promotion":True,"no_outbound":True},
    }


def run_once(*,limit=PER_CYCLE_CAP,fetcher=None):
    fetcher=fetcher or _fetch
    conn=get_conn()
    completed=[]
    try:
        for r in queue(conn):
            if len(completed)>=max(0,min(int(limit),PER_CYCLE_CAP)):break
            if report(conn)["today_remaining"]<=0:break
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(DDL)
                # Enforce the daily limit inside the reservation lock as well;
                # concurrent workers cannot both spend the final slot.
                if report(conn)["today_remaining"]<=0:
                    conn.rollback()
                    break
                if not any(x["evidence_id"]==r["evidence_id"] for x in queue(conn)):
                    conn.rollback();continue
                # Durable attempt reservation before external fetch, protecting
                # against concurrent scheduler cycles and retry storms.
                conn.execute(
                    """INSERT INTO qg10_source_checks(
                         evidence_id,candidate_id,checked_url,status,evidence_level,checked_at)
                       VALUES(?,?,?,'checking','unverified_search_result',?)
                       ON CONFLICT(evidence_id) DO UPDATE SET
                         status='checking',evidence_level='unverified_search_result',
                         source_excerpt=NULL,source_digest=NULL,network_status=NULL,
                         error=NULL,checked_at=excluded.checked_at""",
                    (r["evidence_id"],r["candidate_id"],r["source_url"],now_str()),
                )
                conn.commit()
            except Exception:
                conn.rollback();raise
            error=None
            try:
                page=fetcher(r["source_url"])
                result=classify(r,page)
            except Exception as exc:
                error=(type(exc).__name__+": "+str(exc))[:240]
                result=("fetch_failed","unverified_search_result",None,None,None)
            conn.execute(
                """UPDATE qg10_source_checks
                   SET status=?,evidence_level=?,source_excerpt=?,source_digest=?,
                       network_status=?,error=?,checked_at=?
                   WHERE evidence_id=? AND status='checking'""",
                (*result,error,now_str(),r["evidence_id"]),
            )
            conn.commit()
            completed.append({"evidence_id":r["evidence_id"],
                              "company":r["company_name"],
                              "status":result[0],"evidence_level":result[1]})
        return {"ok":True,"version":VERSION,"completed":len(completed),
                "results":completed,"no_provider_calls":True,
                "no_customer_or_outbound":True}
    finally:conn.close()
