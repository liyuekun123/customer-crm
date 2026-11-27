"""CRM-owned evidence-first recovery for mislabelled Provider retries.

No AI calls, contact creation, promotion, email, or hold release. A bounded
first-party HTTPS homepage probe can add *original company site context*
only; it never constitutes purchase evidence or contact authorization.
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

import company_runtime_scope as SCOPE
import prospect_identity_risk as IDENTITY
from db import IdGen, get_conn, now_str
from prospect_website_research import _parse_html

VERSION="provider-evidence-first-recovery-v1"
TZ=ZoneInfo("Asia/Shanghai")
OUTCOME="official_evidence_missing"
REPAIR_CAP=8
PROBE_CYCLE_CAP=1
PROBE_DAILY_CAP=2
PROBE_COOLDOWN_DAYS=30
PROBE_MAX_FAILED_PER_ORIGIN=2
PAGE_MAX_BYTES=650000
MIN_PAGE_TEXT=180
REPAIR_DDL="""CREATE TABLE IF NOT EXISTS prospect_provider_gap_repairs(
 candidate_id TEXT PRIMARY KEY,old_outcome TEXT NOT NULL,new_outcome TEXT NOT NULL,
 reason TEXT NOT NULL,created_at TEXT NOT NULL
)"""
PROBE_DDL="""CREATE TABLE IF NOT EXISTS prospect_provider_page_probes(
 id TEXT PRIMARY KEY,candidate_id TEXT NOT NULL,source_url TEXT NOT NULL,
 status TEXT NOT NULL,new_official_page INTEGER NOT NULL DEFAULT 0,
 error TEXT,created_at TEXT NOT NULL,finished_at TEXT
)"""


def _exists(conn,name):
    return bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone())


def _host(value):
    try:
        raw=str(value or "").strip()
        url=urlparse(raw if "://" in raw else "https://"+raw)
        host=str(url.hostname or "").lower().removeprefix("www.")
        if (not host or "." not in host or ".." in host or
                not re.fullmatch(r"[a-z0-9.-]+",host) or
                host.endswith((".local",".internal",".test",".example",".localhost")) or
                host in {"localhost","example.com","example.net","example.org"}):
            return ""
        try:
            ipaddress.ip_address(host)
            return ""
        except ValueError:
            return host
    except ValueError:
        return ""


def _homepage(candidate):
    """Only fixed first-party HTTPS origin; never follow user-supplied paths."""
    domain=_host(candidate.get("domain") or candidate.get("website"))
    raw=str(candidate.get("website") or "").strip()
    try:
        u=urlparse(raw if "://" in raw else "https://"+raw)
        if (not domain or u.scheme!="https" or not u.hostname or
                u.username or u.password or u.port not in (None,443) or
                _host(raw)!=domain):
            return ""
        return "https://"+u.hostname.lower()+"/"
    except ValueError:
        return ""


def _page_valid(candidate,raw,*,source_url):
    domain=_host(candidate.get("domain") or candidate.get("website"))
    body=" ".join(str(raw or "").split())
    low=body.casefold()
    name=str(candidate.get("company_name") or "").casefold()
    identity=[part for part in re.findall(r"[a-z0-9]+",name)
              if len(part)>=5 and part not in {
                  "company","limited","group","international","corporation",
                  "plastic","plastics","polymer","polymers","chemical",
                  "chemicals","industry","industries","manufacturing",
              }]
    identity_found=bool(identity and any(
        re.search(r"(?<![a-z0-9])"+re.escape(part)+r"(?![a-z0-9])",low)
        for part in identity[:5]))
    challenge=any(marker in low[:700] for marker in (
        "captcha challenge","verify you are human","access denied",
        "enable javascript to continue","blocked due to unusual traffic",
    ))
    return bool(
        domain and _host(source_url)==domain and
        len(body)>=MIN_PAGE_TEXT and identity_found and not challenge and
        not body.lstrip().startswith(("{","["))
    )


def _has_original(conn,candidate):
    domain=_host(candidate.get("domain") or candidate.get("website"))
    if not domain:return False
    rows=conn.execute(
        """SELECT source_url,raw_text FROM prospect_evidence
           WHERE candidate_id=? AND evidence_type IN
             ('website_page','official_product','company_homepage','company_product_page')
           ORDER BY created_at DESC,id DESC LIMIT 80""",
        (candidate["id"],),
    )
    return any(_page_valid(candidate,r["raw_text"],source_url=r["source_url"])
               for r in rows)


def _eligible_repair(conn,*,limit=REPAIR_CAP):
    if SCOPE.active_company()!="LANJING":return []
    return [dict(p) for p in conn.execute(
        """SELECT * FROM prospect_candidates
           WHERE discovery_status='on_hold' AND crm_customer_id IS NULL
             AND contact_research_outcome='provider_retry'
             AND hold_reason LIKE '%no_official_evidence%'
           ORDER BY next_contact_review_at,id LIMIT ?""",
        (max(1,min(int(limit),100)),),
    ) if not _has_original(conn,dict(p))]


def reconcile(*,limit=REPAIR_CAP):
    """Legacy wrong-error repair, transactional; never reset a review clock."""
    conn=get_conn()
    results=[]
    try:
        if SCOPE.active_company()!="LANJING":
            return {"ok":True,"processed":0,"no_outbound":True}
        for row in _eligible_repair(conn,limit=limit):
            conn.execute("BEGIN IMMEDIATE")
            try:
                fresh=conn.execute(
                    "SELECT * FROM prospect_candidates WHERE id=?",(row["id"],)
                ).fetchone()
                if (not fresh or fresh["discovery_status"]!="on_hold" or
                        fresh["crm_customer_id"] or
                        fresh["contact_research_outcome"]!="provider_retry" or
                        "no_official_evidence" not in str(fresh["hold_reason"] or "") or
                        _has_original(conn,dict(fresh))):
                    conn.rollback()
                    continue
                conn.execute(REPAIR_DDL)
                if conn.execute(
                    "SELECT 1 FROM prospect_provider_gap_repairs WHERE candidate_id=?",
                    (row["id"],),
                ).fetchone():
                    conn.rollback()
                    continue
                stamp=now_str()
                conn.execute(
                    """INSERT INTO prospect_provider_gap_repairs(
                       candidate_id,old_outcome,new_outcome,reason,created_at)
                       VALUES(?,'provider_retry',?,'missing_first_party_original_not_provider_outage',?)""",
                    (row["id"],OUTCOME,stamp),
                )
                conn.execute(
                    """UPDATE prospect_candidates
                       SET contact_research_outcome=?,hold_reason=?,updated_at=?
                       WHERE id=? AND discovery_status='on_hold'
                         AND contact_research_outcome='provider_retry'
                         AND crm_customer_id IS NULL""",
                    (OUTCOME,
                     "尚无可核验的官网原始页面；等待 CRM 有界官方来源补证，不重试 Provider",
                     stamp,row["id"]),
                )
                # No change to next_contact_review_at, research attempts,
                # buyer-fit, contacts, CRM customer, or outbound records.
                conn.commit()
                results.append(row["id"])
            except Exception:
                conn.rollback()
                raise
        return {"ok":True,"version":VERSION,"processed":len(results),
                "candidate_ids":results,"provider_calls":0,
                "research_attempts_reset":0,"no_hold_release":True,
                "no_promotion":True,"no_outbound":True}
    finally:
        conn.close()


def _candidates(conn,*,as_of=None):
    if SCOPE.active_company()!="LANJING":return []
    now=as_of or dt.datetime.now(TZ).replace(tzinfo=None)
    threshold=(now-dt.timedelta(days=PROBE_COOLDOWN_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    rows=[dict(p) for p in conn.execute(
        """SELECT * FROM prospect_candidates
           WHERE discovery_status='on_hold' AND crm_customer_id IS NULL
             AND contact_research_outcome=?
             AND buyer_fit IN ('target_buyer','distributor_buyer')
           ORDER BY review_priority DESC,id LIMIT 80""",(OUTCOME,),
    )]
    import prospect_inventory_v3 as INV
    _,duplicates=INV.canonical(conn)
    choices=[]
    for p in rows:
        if p["id"] in duplicates:continue
        if (IDENTITY.needs_repair(p.get("company_name"),p.get("domain")) or
                not _homepage(p) or _has_original(conn,p)):
            continue
        url=_homepage(p)
        if _exists(conn,"prospect_provider_page_probes"):
            # A fixed URL which failed twice must not be retried forever
            # every 30 days. A newly verified company origin is a new case;
            # counting only this exact safe homepage keeps history intact.
            history=conn.execute(
                """SELECT created_at,status FROM prospect_provider_page_probes
                   WHERE candidate_id=? AND source_url=? ORDER BY created_at DESC,id DESC""",
                (p["id"],url),
            ).fetchall()
            if any(str(r["created_at"] or "")>=threshold for r in history):
                continue
            failures=sum(str(r["status"] or "")!="new_official_page" for r in history)
            if failures>=PROBE_MAX_FAILED_PER_ORIGIN:
                continue
        choices.append(p)
    # Confirmed-country buyers can turn a new first-party copy into a
    # commercial action sooner. Preserve priority ordering within each band.
    return sorted(choices,key=lambda p:(
        0 if p.get("country_validation_status")=="confirmed" else 1,
        -int(p.get("review_priority") or 0),str(p["id"])
    ))


def _fetch(url):
    """Bounded HTML only. No redirects or chained browsing."""
    with httpx.Client(
        timeout=httpx.Timeout(connect=8,read=12,write=5,pool=5),
        follow_redirects=False,trust_env=True,
        headers={"User-Agent":"LanjingCRM/1.0 (bounded first-party evidence recovery)",
                 "Accept":"text/html"},
    ) as client:
        with client.stream("GET",url) as resp:
            if resp.status_code!=200:
                return {"status":resp.status_code,"text":"","error":"non_200"}
            if "text/html" not in str(resp.headers.get("content-type") or "").lower():
                return {"status":200,"text":"","error":"non_html"}
            content=bytearray()
            for part in resp.iter_bytes():
                content.extend(part)
                if len(content)>PAGE_MAX_BYTES:
                    return {"status":200,"text":"","error":"oversize"}
            clean,_=_parse_html(content.decode(resp.encoding or "utf-8",errors="replace"))
            return {"status":200,"text":clean}


def probe(*,limit=PROBE_CYCLE_CAP,fetcher=None):
    """A normal CRM scheduler may make a single HTTPS GET, never an AI call."""
    fetcher=fetcher or _fetch
    conn=get_conn()
    results=[]
    try:
        if SCOPE.active_company()!="LANJING":
            return {"ok":True,"processed":0,"no_outbound":True}
        for p in _candidates(conn):
            if len(results)>=max(0,min(int(limit),PROBE_CYCLE_CAP)):break
            url=_homepage(p)
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(PROBE_DDL)
                stamp=now_str()
                today=conn.execute(
                    "SELECT COUNT(*) FROM prospect_provider_page_probes WHERE created_at>=?",
                    (stamp[:10],),
                ).fetchone()[0]
                if today>=PROBE_DAILY_CAP:
                    conn.rollback()
                    break
                if not any(x["id"]==p["id"] for x in _candidates(conn)):
                    conn.rollback()
                    continue
                run_id="PGP-"+uuid.uuid4().hex
                conn.execute(
                    """INSERT INTO prospect_provider_page_probes(
                       id,candidate_id,source_url,status,created_at)
                       VALUES(?,?,?,'running',?)""",
                    (run_id,p["id"],url,stamp),
                )
                conn.commit()  # reserve before the network call
            except Exception:
                conn.rollback()
                raise
            error=""
            text=""
            try:
                response=fetcher(url)
                if int(response.get("status") or 0)==200:
                    text=" ".join(str(response.get("text") or "").split())[:30000]
                error=str(response.get("error") or "")[:120]
            except Exception as exc:
                error=type(exc).__name__[:70]
            valid=_page_valid(p,text,source_url=url)
            new=0
            try:
                conn.execute("BEGIN IMMEDIATE")
                fresh=conn.execute(
                    "SELECT * FROM prospect_candidates WHERE id=?",(p["id"],)
                ).fetchone()
                if (valid and fresh and fresh["discovery_status"]=="on_hold"
                        and not fresh["crm_customer_id"]
                        and fresh["contact_research_outcome"]==OUTCOME
                        and _homepage(dict(fresh))==url
                        and not _has_original(conn,dict(fresh))):
                    stamp=now_str()
                    conn.execute(
                        """INSERT INTO prospect_evidence(
                           id,candidate_id,evidence_type,source_url,source_title,
                           raw_text,confidence,metadata_json,provenance,
                           observed_at,created_at)
                           VALUES(?,?,'website_page',?,'Original official homepage',
                             ?,0.7,?,'provider_gap_homepage_recovery',?,?)""",
                        (IdGen(conn,"prospect_evidence","PEV").next(),p["id"],url,
                         text,json.dumps({
                             "source":"direct_https_original_homepage",
                             "sha256":hashlib.sha256(text.encode()).hexdigest(),
                             "purchase_proven":False,"contact_verified":False,
                         },ensure_ascii=False),stamp,stamp),
                    )
                    new=1
                status="new_official_page" if new else (
                    "insufficient_original" if not valid else "unchanged_state")
                conn.execute(
                    """UPDATE prospect_provider_page_probes
                       SET status=?,new_official_page=?,error=?,finished_at=?
                       WHERE id=?""",
                    (status,new,error or None,now_str(),run_id),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            results.append({"candidate_id":p["id"],"status":status,
                            "new_official_page":new})
        return {"ok":True,"version":VERSION,"processed":len(results),
                "results":results,"new_official_pages":sum(x["new_official_page"] for x in results),
                "provider_calls":0,"web_requests":len(results),
                "research_attempts_reset":0,"no_hold_release":True,
                "no_promotion":True,"no_outbound":True}
    finally:
        conn.close()


def _new_original_after_hold(conn,p,*,as_of=None):
    """Newly saved first-party copy after an official-evidence-only hold."""
    if (p.get("discovery_status")!="on_hold" or p.get("crm_customer_id")
            or p.get("contact_research_outcome")!=OUTCOME
            or p.get("buyer_fit") not in ("target_buyer","distributor_buyer")
            or p.get("country_validation_status")!="confirmed"):
        return None
    last=str(p.get("last_contact_research_at") or "")
    if not last or not _homepage(p) or IDENTITY.needs_repair(p.get("company_name"),p.get("domain")):
        return None
    now=as_of or dt.datetime.now(TZ).replace(tzinfo=None)
    oldest=(now-dt.timedelta(days=90)).strftime("%Y-%m-%d %H:%M:%S")
    newest=(now+dt.timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    for page in conn.execute(
        """SELECT id,source_url,raw_text FROM prospect_evidence
           WHERE candidate_id=? AND evidence_type='website_page'
             AND created_at>? AND created_at BETWEEN ? AND ?
           ORDER BY created_at DESC,id DESC LIMIT 20""",
        (p["id"],last,oldest,newest),
    ):
        if (_homepage(p).rstrip("/") == str(page["source_url"] or "").rstrip("/")
                and _page_valid(p,page["raw_text"],source_url=page["source_url"])):
            return page["id"]
    return None


def _original_ready(conn,*,as_of=None):
    if SCOPE.active_company()!="LANJING":return []
    return [(dict(p),page) for p in conn.execute(
        """SELECT * FROM prospect_candidates
           WHERE discovery_status='on_hold' AND crm_customer_id IS NULL
             AND contact_research_outcome=? AND country_validation_status='confirmed'
             AND buyer_fit IN ('target_buyer','distributor_buyer')
           ORDER BY review_priority DESC,id LIMIT 100""",(OUTCOME,),
    ) if (page:=_new_original_after_hold(conn,dict(p),as_of=as_of))]


def reassess_new_original(*,limit=1):
    """Existing first-party evidence ends only a now-obsolete missing-page hold.

    Does not reset contact attempts, create emails, approve/promote or perform
    another fetch. Background worker may separately review the saved evidence.
    """
    import services as SV
    actor="held_original_page_reassessment"
    conn=get_conn()
    events=[]
    try:
        if SCOPE.active_company()!="LANJING":
            return {"ok":True,"processed":0,"no_outbound":True}
        for old,_ in _original_ready(conn):
            if len(events)>=max(0,min(int(limit),2)):
                break
            conn.execute("BEGIN IMMEDIATE")
            try:
                stamp=now_str()
                used=conn.execute(
                    "SELECT COUNT(DISTINCT entity_id) FROM change_log "
                    "WHERE actor=? AND changed_at>=?",
                    (actor,stamp[:10]+" 00:00:00"),
                ).fetchone()[0]
                if used>=2:
                    conn.rollback()
                    break
                fresh=conn.execute(
                    "SELECT * FROM prospect_candidates WHERE id=?",(old["id"],)
                ).fetchone()
                before=dict(fresh) if fresh else None
                proof=_new_original_after_hold(conn,before) if before else None
                if not proof:
                    conn.rollback()
                    continue
                update=conn.execute(
                    """UPDATE prospect_candidates
                       SET discovery_status='discovered',hold_reason=NULL,
                           next_contact_review_at=NULL,
                           contact_research_outcome='official_original_evidence_reassessment',
                           updated_at=?
                       WHERE id=? AND discovery_status='on_hold'
                         AND contact_research_outcome=? AND crm_customer_id IS NULL""",
                    (stamp,old["id"],OUTCOME),
                )
                if update.rowcount!=1:
                    conn.rollback()
                    continue
                after=dict(conn.execute(
                    "SELECT * FROM prospect_candidates WHERE id=?",(old["id"],)
                ).fetchone())
                SV.log_changes(conn,"prospect_candidates",old["id"],before,after,
                    reason=("A later original company homepage resolved the missing-"
                            "evidence hold; research attempts preserved, no buyer/grade/"
                            "contact permission granted."),actor=actor)
                conn.commit()
                events.append({"candidate_id":old["id"],"evidence_id":proof})
            except Exception:
                conn.rollback()
                raise
        return {"ok":True,"version":VERSION,"processed":len(events),"items":events,
                "website_requests":0,"provider_calls":0,
                "research_attempts_reset":0,"no_promotion":True,
                "no_outbound":True}
    finally:
        conn.close()


def report(conn):
    # Explicitly read-only: never create a table or launch a probe.
    repair_count=conn.execute(
        "SELECT COUNT(*) FROM prospect_provider_gap_repairs"
    ).fetchone()[0] if _exists(conn,"prospect_provider_gap_repairs") else 0
    probes=conn.execute(
        "SELECT COUNT(*),COALESCE(SUM(new_official_page),0) FROM prospect_provider_page_probes"
    ).fetchone() if _exists(conn,"prospect_provider_page_probes") else (0,0)
    legacy=conn.execute(
        """SELECT COUNT(*) FROM prospect_candidates
           WHERE discovery_status='on_hold' AND crm_customer_id IS NULL
             AND contact_research_outcome='provider_retry'
             AND hold_reason LIKE '%no_official_evidence%'"""
    ).fetchone()[0]
    gap=conn.execute(
        """SELECT COUNT(*) FROM prospect_candidates
           WHERE discovery_status='on_hold' AND contact_research_outcome=?""",
        (OUTCOME,),
    ).fetchone()[0]
    return {"version":VERSION,"legacy_misclassified_remaining":legacy,
            "missing_official_evidence_holds":gap,
            "legacy_reclassified":repair_count,
            "official_page_probes":probes[0],"new_official_pages":probes[1],
            "eligible_for_bounded_homepage_probe":len(_candidates(conn)),
            "daily_probe_cap":PROBE_DAILY_CAP,
            "provider_calls":0,"no_hold_release":True,"no_outbound":True}
