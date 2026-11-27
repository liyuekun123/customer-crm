"""AQ-02B category evidence, advisory ONLY. No customer/offer/outbox changes."""
import hashlib
import json
import re
from urllib.parse import urlparse

VERSION = "aq02b-category-fit-shadow-v1"
PATTERNS = {
    "Antioxidant": r"THMP-AOX|antioxidants?|process stabiliz",
    "UV Stabilization": r"THMP-UV|UV\s+(?:masterbatch|stabiliz|stabilizing)",
    "UV Absorber": r"UV\s+(?:absorber|absorption)|Absorvedor\s+UV",
    "HALS": r"\bHALS\b|hindered amine light stabiliz",
    "Flame Retardant": r"flame\s+(?:retardant|retradant)|THMP-FR|Retardante\s+(?:PE|PP|de llama)",
}
VERDICTS = {"can_develop", "needs_evidence", "not_target"}
DDL = """CREATE TABLE IF NOT EXISTS prospect_category_fit_shadow(
 candidate_id TEXT PRIMARY KEY,audit_version TEXT NOT NULL,verdict TEXT NOT NULL,
 identity_state TEXT NOT NULL,canonical_name TEXT NOT NULL,category_json TEXT NOT NULL,
 evidence_json TEXT NOT NULL,gaps_json TEXT NOT NULL,rationale TEXT NOT NULL,
 review_hash TEXT NOT NULL,purchase_proof INTEGER NOT NULL DEFAULT 0 CHECK(purchase_proof=0),
 advisory_only INTEGER NOT NULL DEFAULT 1 CHECK(advisory_only=1),reviewed_at TEXT NOT NULL)"""


def host(url):
    raw = str(url or "")
    if "://" not in raw:
        raw = "https://" + raw
    return (urlparse(raw).hostname or "").lower().removeprefix("www.").strip(".")


def assess(candidate, review):
    if candidate["id"] != review["id"] or host(candidate["domain"]) != host(review["domain"]):
        raise ValueError("AQ-02 candidate/domain mismatch")
    if review["verdict"] not in VERDICTS or not review.get("reason"):
        raise ValueError("invalid business verdict")
    categories, evidence = [], []
    for item in review["evidence"]:
        url, phrase, category = item["url"], item["snippet"], item["category"]
        domain, source = host(review["domain"]), host(url)
        if (not url.startswith("https://") or
            not (source == domain or source.endswith("." + domain))):
            raise ValueError("not an official source")
        if not phrase or len(phrase)>240:
            raise ValueError("invalid evidence excerpt")
        if category is not None:
            if category not in PATTERNS or not re.search(PATTERNS[category],phrase,re.I):
                raise ValueError("category unsupported by quoted official fact")
            if category not in categories:
                categories.append(category)
        evidence.append({"source_url":url,"excerpt":phrase,"category":category,
                         "purchase_proof":False,"sku_proof":False,
                         "type":"official_category_offering_or_application"})
    if not evidence:
        raise ValueError("no evidence")
    gaps=list(review["gaps"])
    identity=review["identity"]
    if identity!="verified_official":
        gaps.insert(0,"独立法律主体/目标采购主体尚未核实")
    if not categories:
        gaps.append("未获得明确的目标助剂类别证据")
    return {"candidate_id":candidate["id"],"version":VERSION,
            "verdict":review["verdict"],"canonical_name":review["canonical_name"],
            "identity_state":identity,"business_role":review["buyer_role"],
            "categories":categories,"evidence":evidence,"gaps":gaps,
            "rationale":review["reason"],"purchase_proof":False,
            "sku_proof":False,"automatic_promotion":False,
            "approval_granted":False,"outbound_authorized":False,
            "category_route":"human_review_advisory" if review["verdict"]=="can_develop"
               and identity=="verified_official" and categories else "blocked_pending_evidence"}


def read_shadow(conn,candidate_id):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='prospect_category_fit_shadow'").fetchone():
        return None
    row=conn.execute("SELECT * FROM prospect_category_fit_shadow WHERE candidate_id=?",(candidate_id,)).fetchone()
    if not row:
        return None
    r=dict(row)
    return {"version":r["audit_version"],"verdict":r["verdict"],
            "identity_state":r["identity_state"],"canonical_name":r["canonical_name"],
            "categories":json.loads(r["category_json"]),"evidence":json.loads(r["evidence_json"]),
            "gaps":json.loads(r["gaps_json"]),"rationale":r["rationale"],
            "review_hash":r["review_hash"],"advisory_only":True,
            "purchase_proof":False,"automatically_promotable":False}


def persist_cohort(conn,frozen,reviews,reviewed_at):
    f={x["id"]:x for x in frozen}
    a={x["id"]:x for x in reviews}
    if len(f)!=10 or len(a)!=10 or set(f)!=set(a):
        raise ValueError("only the ten fixed AQ-02 candidates may be audited")
    items=[]
    for cid in sorted(f):
        r=conn.execute("SELECT id,domain,website,crm_customer_id FROM prospect_candidates WHERE id=?",(cid,)).fetchone()
        if not r or r["crm_customer_id"] or host(f[cid]["domain"])!=host(r["domain"]):
            raise ValueError("snapshot drift or already promoted: "+cid)
        items.append(assess(dict(r),a[cid]))
    conn.execute(DDL)
    for x in items:
        h=hashlib.sha256(json.dumps(x,ensure_ascii=False,sort_keys=True).encode()).hexdigest()
        conn.execute("""INSERT INTO prospect_category_fit_shadow
        (candidate_id,audit_version,verdict,identity_state,canonical_name,category_json,
         evidence_json,gaps_json,rationale,review_hash,reviewed_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(candidate_id) DO UPDATE SET audit_version=excluded.audit_version,
         verdict=excluded.verdict,identity_state=excluded.identity_state,
         canonical_name=excluded.canonical_name,category_json=excluded.category_json,
         evidence_json=excluded.evidence_json,gaps_json=excluded.gaps_json,
         rationale=excluded.rationale,review_hash=excluded.review_hash,
         reviewed_at=excluded.reviewed_at
        WHERE prospect_category_fit_shadow.review_hash<>excluded.review_hash""",
        (x["candidate_id"],VERSION,x["verdict"],x["identity_state"],x["canonical_name"],
         json.dumps(x["categories"],ensure_ascii=False),json.dumps(x["evidence"],ensure_ascii=False),
         json.dumps(x["gaps"],ensure_ascii=False),x["rationale"],h,reviewed_at))
    return items
