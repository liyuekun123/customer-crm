"""V3-09: source lineage and authorized historical shipment evidence.
No I/O, network, customer creation, paid search or outbound in this module.
"""
from __future__ import annotations
import datetime as dt
import hashlib
import json
import re
import unicodedata
from urllib.parse import urlsplit
import prospect_discovery_service as D

VERSION="prospect-multisource-v3"
DIRECTORIES={"exhibition_directory","association_directory","public_directory","trade_directory","trade_council_directory"}
CHINA={"china","cn","prc","p.r. china","people's republic of china","中国","中华人民共和国"}
# Explicit Chinese loading ports only. Do not infer Chinese origin from
# an exporter address or an HS code; Hong Kong is not silently included.
PORTS={"qingdao","shanghai","ningbo","ningbo zhoushan","shenzhen","yantian","shekou","tianjin","xingang","dalian","xiamen","guangzhou","nansha","lianyungang","taicang","nantong","zhangjiagang","青岛","上海","宁波","深圳","盐田","蛇口","天津","大连","厦门","广州","南沙","连云港"}
BUYER={"buyer","importer","consignee","buyer_importer"}
def norm(v):
    return " ".join(unicodedata.normalize("NFKC",str(v or "")).casefold().split())
def name(v):
    return D.normalize_candidate_identity(str(v or ""),None)["normalized_name"]
def host(v):
    try:
        s=str(v or "").strip()
        return (urlsplit(s if "://" in s else "https://"+s).hostname or "").casefold().removeprefix("www.")
    except ValueError:return ""
def url_ok(v):
    try:
        p=urlsplit(str(v or ""))
        return p.scheme in {"http","https"} and bool(p.hostname) and not p.username and not p.password
    except ValueError:return False
def digest(v):
    return hashlib.sha256(json.dumps(v,ensure_ascii=False,sort_keys=True,separators=(",",":")).encode()).hexdigest()
def obj(v):
    try:
        r=json.loads(v or "{}")
        return r if isinstance(r,dict) else {}
    except (TypeError,ValueError):return {}

def validate_record(meta, *, candidate=None, source_url=None, raw_text=None, today=None):
    """An operator-attested source record, not independent live verification.
    The exact buyer, actual row, date, product and access basis must be present.
    Missing evidence stays a clue; source country != loading country.
    """
    today=today or dt.date.today()
    m=dict(meta or {});reasons=[]
    access=norm(m.get("access_basis"))
    if access not in {"public_original","licensed_authorized"} or m.get("access_authorized") is not True:
        reasons.append("access_not_attested")
    if not url_ok(source_url) or not str(m.get("record_ref") or "").strip():
        reasons.append("missing_original_record_reference")
    subject=name(m.get("buyer_name"));candidate_name=name((candidate or {}).get("company_name"))
    if not subject or not candidate_name or subject!=candidate_name:
        reasons.append("buyer_identity_not_bound")
    buyer_domain=host(m.get("buyer_domain"));target_domain=host((candidate or {}).get("domain") or (candidate or {}).get("website"))
    if not buyer_domain:reasons.append("buyer_domain_not_corroborated")
    elif buyer_domain!=target_domain:reasons.append("buyer_domain_conflict")
    destination=norm(m.get("destination_country"))
    target_country=norm((candidate or {}).get("country") or (candidate or {}).get("target_country"))
    if destination and target_country and destination!=target_country:reasons.append("destination_country_conflict")
    if not candidate or not target_domain:reasons.append("candidate_domain_missing")
    if candidate and candidate.get("discovery_status")=="rejected":reasons.append("rejected_candidate_requires_review")
    if norm(m.get("relation")) not in BUYER or norm(m.get("direction")) not in {"import","inbound_import"}:
        reasons.append("not_import_buyer")
    raw=norm(raw_text)
    description=norm(m.get("product_description"))
    # Exact recorded description and named buyer must occur in the source excerpt.
    if not raw or not description or description not in raw or norm(m.get("buyer_name")) not in raw:
        reasons.append("original_row_excerpt_missing")
    try:
        date=dt.date.fromisoformat(str(m.get("shipment_date") or ""))
        if date>today:raise ValueError()
    except ValueError:
        date=None;reasons.append("invalid_or_future_shipment_date")
    port=norm(m.get("loading_port"))
    loading=norm(m.get("loading_country"))
    china=loading in CHINA or (not loading and port in PORTS)
    # Explicit non-China loading country takes precedence over a port-name collision.
    identity=[subject, target_domain,norm(m.get("counterparty")),str(date or ""),description,port,("china" if china else loading),
              norm(m.get("quantity")),norm(m.get("quantity_unit")),norm(m.get("destination_country"))]
    return {"version":VERSION,"record_eligible":not reasons,"reasons":reasons,
            "china_loading":china,"shipment_date":str(date) if date else None,
            "record_fingerprint":digest(identity),"source_record_fingerprint":digest([source_url,str(m.get("record_ref") or "")]),
            "current_purchase_proven":False,"verification":"operator_attested_record_not_independent_research"}

def product_specificity(conn, description):
    return product_specificity_from_rows(description,lambda:conn.execute(
        "SELECT * FROM discovery_products WHERE is_active=1 ORDER BY product_code"))

def product_specificity_from_rows(description,load_products):
    # HS-only and generic resin/fabric/finished goods never imply additive purchase.
    text=norm(description)
    if not text or re.fullmatch(r"[\d\s.\-]+",text):return "none",None,None
    exact=[];category=[]
    for row in load_products():
        p=dict(row);hit=D.match_product(p,text)
        if hit and hit.match_type=="negative":continue
        code=str(p["product_code"])
        if (hit and hit.match_type=="strong") or (D._term_in_text(code,text) and D._exact_term_context_ok(p,code,text)):
            exact.append(p)
        elif hit and hit.match_type=="medium" and hit.match_score==25:category.append(p)
    if len(exact)==1:return "exact",exact[0]["product_code"],exact[0]["category"]
    if exact or category:
        cats={p["category"] for p in exact+category}
        return "category",None,next(iter(cats)) if len(cats)==1 else None
    if any(x in text for x in ("polymer additive","plastic additive","flame retardant","antioxidant","uv absorber","light stabilizer")):
        return "generic_additives",None,None
    return "other_product",None,None

def validated_trade(conn,candidate,ev,*,today=None):
    return validated_trade_from_products(candidate,ev,lambda:conn.execute(
        "SELECT * FROM discovery_products WHERE is_active=1 ORDER BY product_code"),today=today)

def validated_trade_from_products(candidate,ev,load_products,*,today=None):
    m=ev.get("metadata") or obj(ev.get("metadata_json"))
    check=validate_record(m,candidate=candidate,source_url=ev.get("source_url"),raw_text=ev.get("raw_text"),today=today)
    specificity,code,category=product_specificity_from_rows(m.get("product_description"),load_products)
    relevant=specificity in {"exact","category","generic_additives"}
    return {**check,"relevant_product":relevant,"specificity":specificity,"product_code":code,"category":category,
            "purchase_evidence_eligible":check["record_eligible"] and relevant}

def duplicate_trade(conn,candidate_id,check,source_url,record_ref):
    # Source aliases may describe one shipment; retain genuinely different
    # source references as corroboration, not as an additional unique shipment.
    for r in conn.execute("""SELECT id,source_url,metadata_json FROM prospect_evidence
        WHERE candidate_id=? AND evidence_type IN ('importyeti_trade','manual_trade_public')""",(candidate_id,)):
        m=obj(r["metadata_json"]);old=m.get("v3_record") or {}
        if old.get("source_record_fingerprint")==check["source_record_fingerprint"]:
            return {"id":r["id"],"conflict":old.get("record_fingerprint")!=check["record_fingerprint"]}
    return None

def directory_type(source_type):
    return {"exhibition":"exhibition_directory","association":"association_directory","public_directory":"public_directory","trade":"trade_council_directory"}.get(source_type)

def source_touch(conn,result,*,country,run_id,query):
    sid=str(result.get("source_id") or "")
    if not sid:return None
    row=conn.execute("SELECT * FROM discovery_source_registry WHERE id=? AND is_enabled=1 AND source_only=1 AND is_public=1",(sid,)).fetchone()
    if not row or norm(row["country"])!=norm(country):return None
    et=directory_type(row["source_type"])
    source_url=str(result.get("source_url") or "")
    if not et or not url_ok(source_url) or host(source_url)!=host(row["entry_url"]):return None
    domain=host(result.get("url"));company=str(result.get("source_company_name") or result.get("title") or "")
    if not domain or domain==host(source_url) or not name(company):return None
    return {"version":VERSION,"source_id":sid,"source_name":row["source_name"],"source_type":et,
            "provider_id":sid,"source_url":source_url,"company_url":result.get("url"),"source_company_name":company,
            "country":country,"run_id":run_id,"query":query,"context":str(result.get("source_context_text") or "")[:2000],
            "claim_scope":"directory_identity_clue_not_trade_or_purchase","purchase_proof":False,"attribution_role":"assisted",
            "touch_fingerprint":digest([sid,source_url,domain,name(company)])}

def preserve_touch(conn,result,*,country,run_id,query,evidence_gen,candidate_id=None):
    """Only same-domain, exact normalized company identity; no name-only merge."""
    touch=source_touch(conn,result,country=country,run_id=run_id,query=query)
    if not touch:return False
    domain=host(touch["company_url"])
    rows=list(conn.execute("SELECT * FROM prospect_candidates WHERE domain=?",(domain,)))
    if len(rows)!=1:return False
    p=dict(rows[0])
    if candidate_id and p["id"]!=candidate_id:return False
    if p.get("discovery_status")=="rejected":return False
    if norm(p.get("country") or p.get("target_country")) not in {"",norm(country)}:return False
    if name(p.get("company_name"))!=name(touch["source_company_name"]):return False
    # Old records may already represent the same source; do not create another touch.
    for r in conn.execute("SELECT source_url,raw_text,metadata_json FROM prospect_evidence WHERE candidate_id=? AND source_url=?",(p["id"],touch["source_url"])):
        raw=obj(r["raw_text"]);meta=obj(r["metadata_json"])
        if meta.get("touch_fingerprint")==touch["touch_fingerprint"] or raw.get("source_id")==touch["source_id"]:return False
    from db import now_str
    conn.execute("""INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,source_title,raw_text,
       confidence,metadata_json,provenance,observed_at,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        (evidence_gen.next(),p["id"],touch["source_type"],touch["source_url"],touch["source_name"],json.dumps(touch,ensure_ascii=False),
         .45,json.dumps(touch,ensure_ascii=False),VERSION,now_str(),now_str()))
    return True

def plan_records(conn,rows,*,today=None,limit=1000):
    """Bounded read-only intake assessment, no automatic candidate creation.
    Exact existing company/domain only; unmatched buyers are research leads.
    """
    output=[];seen=set()
    for row in list(rows)[:max(0,min(int(limit),1000))]:
        m=dict(row);dom=host(m.get("buyer_domain"))
        found=[dict(x) for x in conn.execute("SELECT * FROM prospect_candidates WHERE domain=?",(dom,))] if dom else []
        p=found[0] if len(found)==1 else None
        ev={"metadata":m,"source_url":m.get("source_url"),"raw_text":m.get("raw_text")}
        v=validated_trade(conn,p,ev,today=today)
        key=v["record_fingerprint"]
        status="duplicate_shipment" if key in seen and v["purchase_evidence_eligible"] else "eligible_historical_evidence" if v["purchase_evidence_eligible"] else "needs_identity_or_evidence_review"
        if v["purchase_evidence_eligible"]:seen.add(key)
        if not p and dom:
            existing=conn.execute("SELECT id FROM customers WHERE domain=? ORDER BY id LIMIT 2",(dom,)).fetchall()
            if existing:status="existing_crm_identity_review"
        output.append({"record_ref":m.get("record_ref"),"candidate_id":p["id"] if p else None,
                       "buyer_name":m.get("buyer_name"),"buyer_domain":dom or None,"status":status,**v})
    return {"version":VERSION,"rows":output,"unique_eligible_shipments":len(seen),"writes":0,"auto_acquisition":False}


def note_dedup(bucket,result,*,disposition,candidate_id=None,customer_id=None):
    """Bounded run trace when no candidate evidence can safely be attached."""
    if bucket is None:return
    observations=bucket.setdefault("v3_dedup_observations",[])
    item={"company_domain":host(result.get("url")),"source_id":result.get("source_id"),
        "source_url":result.get("source_url"),"disposition":disposition,
        "candidate_id":candidate_id,"customer_id":customer_id}
    if item not in observations and len(observations)<100:observations.append(item)


def fair_source_rows(rows,cap):
    """Round-robin source buckets inside the existing aggregate cap."""
    from collections import deque
    groups={}
    for row in rows:
        key=str(row.get("source_id") or row.get("provider_id") or row.get("source_type") or "unknown")
        groups.setdefault(key,deque()).append(row)
    out=[]
    cap=max(0,int(cap))
    while len(out)<cap and groups:
        for key in list(groups):
            if len(out)>=cap:break
            queue=groups[key];out.append(queue.popleft())
            if not queue:del groups[key]
    return out
