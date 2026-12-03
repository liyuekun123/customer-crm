"""First-party, evidence-only category/product research for retained accounts."""
from __future__ import annotations
import hashlib
import json
import re
from urllib.parse import urlparse
from db import now_str

VERSION="retained-product-evidence-v1"
MAX_PAGES=8
MAX_RESULTS=24

def _host(value):
    raw=str(value or "").strip()
    if not raw:return ""
    try:
        return (urlparse(raw if "://" in raw else "https://"+raw).hostname or "").lower().removeprefix("www.")
    except ValueError:return ""

def _official(url,domain):
    host=_host(url); main=_host(domain)
    third_party=("indiamart.com","tradeindia.com","alibaba.com","linkedin.com",
                 "facebook.com","kompass.com","made-in-china.com")
    return bool(host and main and (host==main or host.endswith("."+main))
                and not any(host==x or host.endswith("."+x) for x in third_party))

def _json_terms(raw):
    try:
        items=json.loads(raw or "[]")
        return [str(x).strip().casefold() for x in items
                if isinstance(x,str) and len(x.strip())>=3][:18] if isinstance(items,list) else []
    except (ValueError,TypeError):
        return []

def _present(text,term):
    return bool(re.search(r"(?<![a-z0-9])"+re.escape(term)+r"(?![a-z0-9])",text,re.I))

def _excerpt(text,term):
    m=re.search(re.escape(term),text,re.I)
    return (text[max(0,m.start()-115):min(len(text),m.end()+200)].strip()[:330]
            if m else text[:330])

def _grade_mention_grounded(raw, code, term):
    """Avoid matching beverage seeds or mobile apps as chemical grades.

    Short dictionary-grade names are ambiguous English words. Require a
    nearby unambiguous polymer/chemical application cue. These are still
    mentions, NOT evidence of purchasing.
    """
    canonical=str(code or "").upper()
    if canonical not in {"APP","SEED","OB-1"}:
        return _present(raw,term)
    cues={
        "APP":("ammonium polyphosphate","flame retardant","intumescent",
               "polyphosphate","fire retardant"),
        "SEED":("uv absorber","light stabilizer","polymer stabilizer",
                "hindered amine","hals"),
        "OB-1":("optical brightener","fluorescent brightener",
                "fluorescent whitening","plastic brightener"),
    }[canonical]
    for match in re.finditer(
          r"(?<![a-z0-9])"+re.escape(term)+r"(?![a-z0-9])",raw,re.I):
        near=raw[max(0,match.start()-110):match.end()+110].casefold()
        if any(cue in near for cue in cues):
            return True
    return False


def evaluate(conn,customer,official_evidence):
    """No purchasing claim, no inferred grade from general masterbatch terms."""
    categories={}
    products=[]
    for row in conn.execute(
        """SELECT product_code,category,exact_keywords_json,generic_keywords_json,
                  application_keywords_json,negative_keywords_json
           FROM discovery_products WHERE is_active=1 ORDER BY product_code"""
    ):
        x=dict(row)
        for attr,col in (("exact","exact_keywords_json"),("generic","generic_keywords_json"),
                         ("apps","application_keywords_json"),("negative","negative_keywords_json")):
            x[attr]=_json_terms(x.get(col))
        products.append(x);categories.setdefault(x["category"],[]).append(x)
    evidence=[];visited=set()
    for page in (official_evidence or [])[:MAX_PAGES]:
        url=str(page.get("source_url") or page.get("url") or "")
        if not _official(url,customer.get("domain")) or url in visited:continue
        visited.add(url)
        raw=" ".join(str(page.get("excerpt") or page.get("text") or "").split())[:2400]
        txt=raw.casefold()
        if len(txt)<18:continue
        for product in products:
            if any(_present(txt,n) for n in product["negative"]):continue
            grade=next((x for x in product["exact"] if _grade_mention_grounded(raw,product["product_code"],x)),None)
            if grade:
                evidence.append({"category":product["category"],
                    "product_code":product["product_code"],"match_type":"explicit_grade_mentioned",
                    "confidence":"direct_mention_not_purchase",
                    "source_url":url,"excerpt":_excerpt(raw,grade)})
        for category,group in categories.items():
            generic={x for p in group for x in p["generic"] if x}
            apps={x for p in group for x in p["apps"] if x}
            negative={x for p in group for x in p["negative"] if x}
            if any(_present(txt,n) for n in negative):continue
            term=next((x for x in sorted(generic,key=len,reverse=True) if _present(txt,x)),None)
            app=next((x for x in sorted(apps,key=len,reverse=True) if _present(txt,x)),None)
            if term and app:
                evidence.append({"category":category,"product_code":None,
                    "match_type":"category_application_overlap",
                    "confidence":"category_fit_for_review_only",
                    "source_url":url,"excerpt":_excerpt(raw,term)})
    unique={}
    for item in evidence:
        key=(item["source_url"],item["match_type"],item.get("product_code") or item["category"])
        unique.setdefault(key,item)
    return list(unique.values())[:MAX_RESULTS]

def repair_misattributed_task_evidence(conn,*,apply=False):
    """Audit/reconcile TSK-keyed rows without turning false grades into leads.

    Original row data are snapshotted in an audit table before deleting any
    obsolete active evidence. This routine never creates or approves mail.
    """
    import database_access as DB_ACCESS
    active=DB_ACCESS.table_exists(conn,"lanjing_retained_product_evidence")
    if not active:
        return {"reviewed":0,"migratable":0,"false_match":0,
                "unresolved":0,"applied":False}
    candidates=[dict(x) for x in conn.execute(
        """SELECT e.*,t.customer_id resolved_customer_id,
                  c.domain resolved_domain
           FROM lanjing_retained_product_evidence e
           LEFT JOIN tasks t ON t.id=e.customer_id
           LEFT JOIN customers c ON c.id=t.customer_id
           WHERE e.customer_id LIKE 'TSK-%' ORDER BY e.evidence_id""")]
    decisions=[]
    for item in candidates:
        resolved=str(item.get("resolved_customer_id") or "")
        same_site=_official(item.get("source_url"),item.get("resolved_domain"))
        code=str(item.get("product_code") or "")
        excerpt=str(item.get("excerpt") or "")
        if not resolved.startswith("CUS-") or not same_site:
            decision="unresolved_identity_or_domain"
        elif code and not _grade_mention_grounded(excerpt,code,code):
            # Explicit grade matches must survive a second chemical context
            # check; short English words such as SEED and APP do not.
            decision="false_short_grade_match"
        else:
            decision="migrate_customer_attribution"
        decisions.append({**item,"decision":decision})
    summary={"reviewed":len(decisions),
             "migratable":sum(x["decision"]=="migrate_customer_attribution" for x in decisions),
             "false_match":sum(x["decision"]=="false_short_grade_match" for x in decisions),
             "unresolved":sum(x["decision"]=="unresolved_identity_or_domain" for x in decisions),
             "applied":bool(apply)}
    if not apply:
        return summary
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("""CREATE TABLE IF NOT EXISTS
            lanjing_retained_product_evidence_repair_audit(
               original_evidence_id TEXT PRIMARY KEY,task_id TEXT NOT NULL,
               resolved_customer_id TEXT,decision TEXT NOT NULL,
               source_snapshot_json TEXT NOT NULL,recorded_at TEXT NOT NULL)""")
        for item in decisions:
            if item["decision"]=="unresolved_identity_or_domain":
                continue
            cid=item["resolved_customer_id"]
            if item["decision"]=="migrate_customer_attribution":
                token="|".join((cid,item["source_url"],
                                str(item.get("product_code") or ""),
                                item["match_type"]))
                eid=hashlib.sha256(token.encode()).hexdigest()[:24]
                conn.execute(
                    """INSERT INTO lanjing_retained_product_evidence(
                        evidence_id,customer_id,source_url,category,product_code,
                        match_type,confidence,excerpt,observed_at,version)
                       VALUES(?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT DO NOTHING""",
                    (eid,cid,item["source_url"],item["category"],
                     item["product_code"],item["match_type"],item["confidence"],
                     item["excerpt"],item["observed_at"],VERSION))
            snapshot={k:item[k] for k in
                      ("evidence_id","customer_id","source_url","category",
                       "product_code","match_type","confidence","excerpt",
                       "observed_at","version")}
            conn.execute("""INSERT INTO
                lanjing_retained_product_evidence_repair_audit(
                    original_evidence_id,task_id,resolved_customer_id,
                    decision,source_snapshot_json,recorded_at)
                VALUES(?,?,?,?,?,?)
                ON CONFLICT(original_evidence_id) DO NOTHING""",
                (item["evidence_id"],item["customer_id"],cid,item["decision"],
                 json.dumps(snapshot,ensure_ascii=False),now_str()))
            conn.execute("DELETE FROM lanjing_retained_product_evidence "
                         "WHERE evidence_id=? AND customer_id LIKE 'TSK-%'",
                         (item["evidence_id"],))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return summary


def persist(conn,customer,rows):
    """Only a CRM worker may persist read-model evidence, never an outbox."""
    conn.execute("""CREATE TABLE IF NOT EXISTS lanjing_retained_product_evidence(
      evidence_id TEXT PRIMARY KEY,customer_id TEXT NOT NULL,
      source_url TEXT NOT NULL,category TEXT NOT NULL,product_code TEXT,
      match_type TEXT NOT NULL,confidence TEXT NOT NULL,
      excerpt TEXT NOT NULL,observed_at TEXT NOT NULL,version TEXT NOT NULL)""")
    # Worker task dictionaries have id=TSK-* and customer_id=CUS-*.
    # Never project product evidence to a task ID.
    customer_id=str(customer.get("customer_id") or customer.get("id") or "")
    if not customer_id.startswith("CUS-"):
        raise ValueError("Product evidence must be attributed to a real customer ID")
    saved_customer=conn.execute("SELECT domain FROM customers WHERE id=?",
                                (customer_id,)).fetchone()
    if not saved_customer:
        raise ValueError("Unknown customer for product evidence")
    # A mutable task projection cannot assert the authority of a source URL.
    official_domain=saved_customer["domain"]
    new=0;updated=0;accepted=0
    for row in (rows or [])[:MAX_RESULTS]:
        if not _official(row.get("source_url"),official_domain):continue
        grade=str(row.get("product_code") or "").upper()
        if (row.get("match_type")=="explicit_grade_mentioned"
            and grade in {"APP","SEED","OB-1"}
            and not _grade_mention_grounded(
                str(row.get("excerpt") or ""),grade,grade)):
            continue
        accepted+=1
        marker="|".join((customer_id,row["source_url"],
                         str(row.get("product_code") or ""),row["match_type"]))
        eid=hashlib.sha256(marker.encode()).hexdigest()[:24]
        previous=conn.execute(
            "SELECT 1 FROM lanjing_retained_product_evidence WHERE evidence_id=?",
            (eid,)).fetchone()
        cur=conn.execute("""INSERT INTO lanjing_retained_product_evidence
           (evidence_id,customer_id,source_url,category,product_code,
            match_type,confidence,excerpt,observed_at,version)
           VALUES(?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(evidence_id) DO UPDATE SET
              category=excluded.category,confidence=excluded.confidence,
              excerpt=excluded.excerpt,observed_at=excluded.observed_at,
              version=excluded.version
           WHERE category<>excluded.category OR confidence<>excluded.confidence
              OR excerpt<>excluded.excerpt""",
           (eid,customer_id,row["source_url"],row["category"],
            row.get("product_code"),row["match_type"],row["confidence"],
            row["excerpt"],now_str(),VERSION))
        if cur.rowcount:
            if previous:updated+=1
            else:new+=1
    return {"new":new,"updated":updated,"review_signals":accepted,"sent":False}
