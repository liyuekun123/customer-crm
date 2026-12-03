"""Retained-customer FIRST AI relevance lane, backed by independent evidence.

Never sends mail, verifies addresses, invents buyer proof, or overrides a
historical prohibition. The later first-touch path still rechecks all gates.
"""
from __future__ import annotations
import datetime as dt
import hashlib
import json
import re
import sqlite3
from collections import Counter
from db import get_conn,now_str
import company_runtime_scope as SCOPE
import email_ai_provider as AIP
import luoke_business_context as LBC
import lanjing_retained_product_evidence as EV
import lanjing_initial_outreach_service as FIRST
import lanjing_pool_research_service as POOL

VERSION="lanjing-retained-ai-fit-v1"
MAX_PER_CYCLE=4
TABLE="""CREATE TABLE IF NOT EXISTS lanjing_retained_ai_fit_audit(
    customer_id TEXT PRIMARY KEY,
    evidence_hash TEXT NOT NULL,
    decision TEXT NOT NULL,
    model_confidence REAL NOT NULL DEFAULT 0,
    business_role TEXT,
    evidence_refs_json TEXT NOT NULL DEFAULT '[]',
    provider_status TEXT NOT NULL,
    error_kind TEXT,
    analyzed_at TEXT NOT NULL,
    version TEXT NOT NULL
)"""


def _official_pages(conn, customer):
    import database_access as DB_ACCESS
    has_product=DB_ACCESS.table_exists(conn,"lanjing_retained_product_evidence")
    pages=[]
    product_rows=(conn.execute(
        """SELECT source_url,excerpt,category,match_type FROM
           lanjing_retained_product_evidence WHERE customer_id=?
           ORDER BY observed_at DESC,evidence_id LIMIT 10""",
        (customer["id"],)).fetchall() if has_product else [])
    for r in product_rows:
        d=dict(r)
        if not EV._official(d["source_url"],customer.get("domain")):
            continue
        quote=str(d["excerpt"] or "").strip()
        if len(quote)>=35:
            pages.append({"source_url":d["source_url"],
                          "excerpt":quote[:600],
                          "evidence_type":"official_product",
                          "category_hint":d["category"],
                          "match_type":d["match_type"]})
    has_profile=DB_ACCESS.table_exists(conn,"lanjing_retained_company_page_evidence")
    if has_profile:
        for p in conn.execute(
            """SELECT source_url,excerpt,page_type FROM
               lanjing_retained_company_page_evidence
               WHERE customer_id=? ORDER BY observed_at DESC LIMIT 5""",
            (customer["id"],)):
            if not EV._official(p["source_url"],customer.get("domain")):
                continue
            quote=str(p["excerpt"] or "").strip()
            # Product evidence and company context may share a URL but have
            # distinct excerpts. Retain both for buyer/seller classification.
            if len(quote)>=140 and not any(
                x["source_url"]==p["source_url"] and
                x["excerpt"]==quote[:1000] for x in pages):
                pages.append({"source_url":p["source_url"],
                              "excerpt":quote[:1000],
                              "evidence_type":"official_company_profile",
                              "page_type":p["page_type"]})
    # Product listings alone cannot establish that a firm is the BUYER.
    # Reserve context for company pages even when it lists many grades.
    profiles=[p for p in pages if p["evidence_type"]=="official_company_profile"]
    products=[p for p in pages if p["evidence_type"]=="official_product"]
    return (profiles[:2]+products[:3]) if profiles else products[:5]


def _recover_official_profile(conn,customer,*,researcher=None):
    """Worker-owned first-party website collection; never a contact discovery.

    A per-customer retry window avoids hammering the same site when nothing
    changed. There is no daily global Provider quota or daily customer cap.
    """
    import datetime as dt
    from zoneinfo import ZoneInfo
    import prospect_website_research as WEBSITE
    conn.execute("""CREATE TABLE IF NOT EXISTS
        lanjing_retained_ai_fit_research_attempts(
            customer_id TEXT PRIMARY KEY,attempted_at TEXT NOT NULL,
            retry_after TEXT NOT NULL,status TEXT NOT NULL,error_kind TEXT)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS
        lanjing_retained_company_page_evidence(
            customer_id TEXT NOT NULL,source_url TEXT NOT NULL,
            excerpt TEXT NOT NULL,page_type TEXT NOT NULL,
            observed_at TEXT NOT NULL,PRIMARY KEY(customer_id,source_url))""")
    conn.commit()
    now=dt.datetime.now(ZoneInfo("Asia/Shanghai"))
    mark=now.strftime("%Y-%m-%d %H:%M:%S")
    row=conn.execute("SELECT * FROM lanjing_retained_ai_fit_research_attempts "
                     "WHERE customer_id=?",(customer["id"],)).fetchone()
    if row and row["retry_after"]>mark:
        return {"status":"cooldown","pages_saved":0}
    domain=str(customer.get("domain") or "").strip()
    if not domain or EV._host(domain) in ("", "google.com"):
        return {"status":"no_official_domain","pages_saved":0}
    err=None
    pages=[]
    try:
        raw=(researcher or WEBSITE.research_website)(
            domain,[],max_pages=2).get("pages") or []
        for p in raw:
            url=str(p.get("url") or "").strip()
            text=" ".join(str(p.get("text") or "").split())[:1250]
            if EV._official(url,domain) and len(text)>=140:
                pages.append((customer["id"],url,text,
                              str(p.get("page_type") or "")[:45],mark))
    except Exception as exc:
        err=type(exc).__name__
    delay=dt.timedelta(hours=6 if err or not pages else 12)
    retry=(now+delay).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute("BEGIN IMMEDIATE")
    for record in pages:
        conn.execute("""INSERT INTO lanjing_retained_company_page_evidence(
            customer_id,source_url,excerpt,page_type,observed_at)
            VALUES(?,?,?,?,?)
            ON CONFLICT(customer_id,source_url) DO UPDATE SET
             excerpt=excluded.excerpt,page_type=excluded.page_type,
             observed_at=excluded.observed_at""",record)
    conn.execute("""INSERT INTO lanjing_retained_ai_fit_research_attempts(
        customer_id,attempted_at,retry_after,status,error_kind)
        VALUES(?,?,?,?,?)
        ON CONFLICT(customer_id) DO UPDATE SET
         attempted_at=excluded.attempted_at,
         retry_after=excluded.retry_after,
         status=excluded.status,error_kind=excluded.error_kind""",
        (customer["id"],mark,retry,
         "official_profile_saved" if pages else "no_official_profile",err))
    conn.commit()
    return {"status":"official_profile_saved" if pages else
                      "no_official_profile",
            "pages_saved":len(pages),"error_kind":err}


def _evidence_hash(customer,pages):
    val=json.dumps({"customer_id":customer["id"],
                    "domain":customer.get("domain"),
                    "customer_type":customer.get("customer_type"),
                    "pages":pages},sort_keys=True,ensure_ascii=False)
    return hashlib.sha256(val.encode()).hexdigest()


def _safe_contact(conn,customer_id):
    r=conn.execute(
        """SELECT * FROM contacts WHERE customer_id=? AND
           is_do_not_send=0 AND verify_result='通过' AND email_mx=1 AND
           verified_at IS NOT NULL ORDER BY
           CASE WHEN role_class='采购' THEN 0
                WHEN role_class='R&D' THEN 1 ELSE 2 END,
           is_primary DESC,id LIMIT 1""",(customer_id,)).fetchone()
    return dict(r) if r else None


def _eligible(conn,customer,contact):
    if (customer.get("excluded") or customer.get("merged_into")
            or customer.get("status")!="待开发"
            or not contact or not customer.get("country")):
        return False
    if conn.execute("SELECT 1 FROM email_outbox WHERE customer_id=? LIMIT 1",
                    (customer["id"],)).fetchone():
        return False
    if conn.execute("SELECT 1 FROM whatsapp_outbox WHERE customer_id=? LIMIT 1",
                    (customer["id"],)).fetchone():
        return False
    # Do not research/spend on a contact which the real first-touch Worker
    # will later reject for an unauthenticated or cross-domain source.
    from lanjing_verified_research_outreach_service import _source_valid
    if not _source_valid(contact,customer):
        return False
    if conn.execute(
        "SELECT 1 FROM tasks WHERE customer_id=? AND status='open' "
        "AND task_type='first_touch' LIMIT 1",
        (customer["id"],)).fetchone():
        return False
    # Never replace independent restrictions with a model decision.
    row=conn.execute("SELECT legacy_customer_id FROM lanjing_history_links "
                     "WHERE lanjing_customer_id=?",(customer["id"],)).fetchone()
    if not row or not POOL._historical_research_allowed(
            row["legacy_customer_id"],conn=conn):
        return False
    try:
        checked,history=FIRST._facts(conn,customer["id"],contact["email"])
        return not bool(FIRST._restriction_errors(
            checked,history,contact["email"]))
    except Exception:
        return False


def positive_review(conn,customer_id):
    """Only auditable grounded positives on current CRM source evidence count."""
    import database_access as DB_ACCESS
    if not DB_ACCESS.table_exists(conn,"lanjing_retained_ai_fit_audit"):
        return False
    row=conn.execute("SELECT * FROM lanjing_retained_ai_fit_audit "
                     "WHERE customer_id=?",(customer_id,)).fetchone()
    if not row:return False
    row=dict(row)
    if row["decision"]!="relevant_buyer" or row["provider_status"]!="grounded":
        return False
    # A model's self-rated confidence is a review signal, not a threshold
    # that forbids a grounded supplier introduction. The model must still
    # decide relevant_buyer and cite current first-party evidence; recipient
    # policy and formal human approval remain independent mandatory gates.
    company=conn.execute("SELECT * FROM customers WHERE id=?",(customer_id,)).fetchone()
    if not company:return False
    company=dict(company)
    pages=_official_pages(conn,company)
    return bool(pages and _evidence_hash(company,pages)==row["evidence_hash"])


def grounded_evidence(conn,customer_id):
    if not positive_review(conn,customer_id):return []
    raw=conn.execute(
        "SELECT evidence_refs_json FROM lanjing_retained_ai_fit_audit "
        "WHERE customer_id=?",(customer_id,)).fetchone()[0]
    try:return json.loads(raw or "[]")[:5]
    except (ValueError,TypeError):return []


def _source_matches(pages,result):
    refs=[]
    for ref in result.get("evidence_refs") or []:
        url=str(ref.get("source_url") or "").strip().rstrip("/")
        snippet=" ".join(str(ref.get("excerpt") or "").split())
        if len(snippet)<8:continue
        parts=[p.strip() for p in re.split(r"\s*(?:\.{3,}|…|\n+|;)\s*", snippet) if len(p.strip())>=4]
        matched=False
        for p in pages:
            p_url=str(p.get("source_url") or "").strip().rstrip("/")
            if url!=p_url:continue
            hay=" ".join(str(p.get("excerpt") or "").split()).casefold()
            if snippet.casefold() in hay or (len(parts)>=2 and all(pt.casefold() in hay for pt in parts)):
                matched=True
                break
        if matched:
            refs.append({"type":"verified_official_quote",
                         "source_url":str(ref.get("source_url") or ""),"excerpt":snippet[:400]})
    return refs[:5]


def _review_due(existing, digest, stamp):
    """Evidence changes invalidate verdicts; ungrounded retries after 24h cooldown."""
    if not existing or existing["evidence_hash"]!=digest:
        return True
    status=str(existing["provider_status"] or "")
    if status not in ("failed", "ungrounded"):
        return False
    try:
        prior=dt.datetime.fromisoformat(existing["analyzed_at"])
        now=dt.datetime.fromisoformat(stamp)
    except (ValueError,TypeError):
        return True
    delay=dt.timedelta(hours=24 if status=="ungrounded" else 6)
    return now-prior>=delay


def run_batch(*,limit=MAX_PER_CYCLE):
    if SCOPE.active_company()!="LANJING":
        return {"ok":True,"processed":0,"reason":"inactive_company"}
    conn=get_conn()
    results=[]
    research_log=[]
    attempts=0
    newly_saved_pages=0
    provider_calls=0
    skipped=Counter()
    try:
        conn.execute(TABLE)
        conn.commit()
        for row in conn.execute(
            """SELECT c.* FROM customers c
               LEFT JOIN lanjing_retained_ai_fit_audit fit
                 ON fit.customer_id=c.id
               WHERE c.excluded=0 AND COALESCE(c.merged_into,'')=''
                 AND c.status='待开发'
                 AND EXISTS(SELECT 1 FROM contacts ct
                            WHERE ct.customer_id=c.id AND ct.is_do_not_send=0
                              AND ct.verify_result='通过' AND ct.email_mx=1
                              AND ct.verified_at IS NOT NULL)
                 AND NOT EXISTS(SELECT 1 FROM email_outbox e
                                WHERE e.customer_id=c.id)
               ORDER BY CASE WHEN fit.customer_id IS NULL THEN 0
                      WHEN fit.provider_status IN ('failed','ungrounded')
                           THEN 1
                      WHEN fit.provider_status='grounded'
                           AND fit.decision='relevant_buyer' THEN 2
                      ELSE 3 END, c.id LIMIT 150"""
        ).fetchall():
            if attempts>=max(0,min(int(limit),MAX_PER_CYCLE)):break
            import release_drain as DRAIN
            if DRAIN.holding("crm"):break
            customer=dict(row)
            contact=_safe_contact(conn,customer["id"])
            if not _eligible(conn,customer,contact):
                skipped["not_eligible_for_owning_outreach_worker"]+=1
                continue
            pages=_official_pages(conn,customer)
            prior=conn.execute(
                "SELECT evidence_hash,decision,provider_status,analyzed_at "
                "FROM lanjing_retained_ai_fit_audit WHERE customer_id=?",
                (customer["id"],)).fetchone()
            # A grounded unchanged 'nonbuyer' or 'uncertain' verdict is a
            # legitimate closed outcome. Do not revisit its website on every
            # loop merely to fill worker capacity or spend AI credits.
            if (prior and prior["provider_status"]=="grounded"
                    and prior["decision"] in ("nonbuyer","uncertain")
                    and prior["evidence_hash"]==_evidence_hash(customer,pages)):
                skipped["unchanged_grounded_nonbuyer_or_uncertain"]+=1
                continue
            did_research=False
            if not any(p["evidence_type"]=="official_company_profile"
                       for p in pages):
                fetched=_recover_official_profile(conn,customer)
                if fetched["status"]=="cooldown":
                    skipped["official_profile_fetch_cooldown"]+=1
                if fetched["status"]=="no_official_domain":
                    skipped["no_valid_official_domain"]+=1
                if fetched["status"] not in ("cooldown","no_official_domain"):
                    did_research=True
                    attempts+=1
                    newly_saved_pages+=int(fetched.get("pages_saved") or 0)
                    research_log.append({"customer_id":customer["id"],
                                         "status":fetched["status"],
                                         "pages_saved":fetched.get("pages_saved",0)})
                pages=_official_pages(conn,customer)
            if not pages:
                skipped["no_first_party_evidence"]+=1
                continue
            digest=_evidence_hash(customer,pages)
            if not _review_due(prior,digest,now_str()):
                skipped["unchanged_fit_or_evidence"]+=1
                continue
            if not did_research:
                attempts+=1
            state=AIP.provider_status()
            if not state.get("callable") or state.get("mode")=="fake":
                skipped["provider_not_available"]+=1
                break
            context={
                "company_id":"LANJING",
                "customer_id":customer["id"],
                "luoke_business_context":LBC.provider_context(conn,technical=False),
                "prospect":{"company_name":customer["name"],
                            "country":customer.get("country"),
                            "domain":customer.get("domain"),
                            "company_type":customer.get("customer_type")},
                "contact":{"name":contact.get("name"),
                           "role_class":contact.get("role_class"),
                           "verified_email":contact.get("email")},
                "task":{"objective":"Review retained customer buying relevance "
                            "before routing a human-approval first-contact email",
                        "action":"Determine whether official product evidence "
                            "indicates a genuine potential industrial BUYER, "
                            "not just a seller, software company or food supplier"},
                "official_evidence":pages,
                "research_sources":pages,
                "constraints":[
                    "Only cite exact quote spans in supplied official pages",
                    "A product grade on an offer page is evidence of selling "
                    "the grade, not proof that it buys the grade",
                    "Never infer actual additive purchasing or import quantities",
                    "Do not invent contacts, prices, certificates or orders",
                    "This is advisory, with no contact/approve/send authority",
                ],
            }
            status="failed";decision="uncertain";confidence=0.0
            role="";refs=[];error=None
            try:
                provider_calls+=1
                model=AIP.classify_prospect(context)
                refs=_source_matches(pages,model)
                decision=str(model.get("decision") or "uncertain")
                confidence=float(model.get("confidence") or 0)
                role=str(model.get("business_role") or "")[:170]
                status="grounded" if refs else "ungrounded"
            except AIP.ProviderQuotaError:
                provider_calls-=1
                results.append({"customer_id":customer["id"],"status":"provider_quota_wait"})
                break
            except Exception as exc:
                error=type(exc).__name__
            # Recheck the source snapshot after slow Provider inference.
            fresh=dict(conn.execute("SELECT * FROM customers WHERE id=?",
                                    (customer["id"],)).fetchone())
            if _evidence_hash(fresh,_official_pages(conn,fresh))!=digest:
                results.append({"customer_id":customer["id"],
                                "status":"evidence_changed_retry"})
                continue
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("""INSERT INTO lanjing_retained_ai_fit_audit
                (customer_id,evidence_hash,decision,model_confidence,
                 business_role,evidence_refs_json,provider_status,
                 error_kind,analyzed_at,version)
                VALUES(?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(customer_id) DO UPDATE SET
                    evidence_hash=excluded.evidence_hash,
                    decision=excluded.decision,
                    model_confidence=excluded.model_confidence,
                    business_role=excluded.business_role,
                    evidence_refs_json=excluded.evidence_refs_json,
                    provider_status=excluded.provider_status,
                    error_kind=excluded.error_kind,
                    analyzed_at=excluded.analyzed_at,version=excluded.version""",
                (customer["id"],digest,decision,confidence,role,
                 json.dumps(refs,ensure_ascii=False),status,error,
                 now_str(),VERSION))
            conn.commit()
            results.append({"customer_id":customer["id"],"status":status,
                            "decision":decision,"confidence":confidence,
                            "grounded_refs":len(refs),"no_send":True})
        return {"ok":True,"processed":len(results),"items":results,
                "work_attempts":attempts,
                "official_research_attempts":len(research_log),
                "official_pages_saved":newly_saved_pages,
                "research_items":research_log,
                "provider_calls":provider_calls,
                "no_progress_reasons":dict(skipped),
                "no_auto_email":True,"no_auto_send":True}
    finally:
        conn.close()
