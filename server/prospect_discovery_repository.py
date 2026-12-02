"""Explicit discovery identity and evidence persistence statements."""
import json
from db import now_str
from importers.common import find_customer,norm_name


QUERIES={
    "prospect_domain":("SELECT id FROM prospect_candidates WHERE domain=? ORDER BY id LIMIT 1",
        'SELECT id FROM prospect_candidates WHERE domain=%s ORDER BY id COLLATE "C" LIMIT 1'),
    "prospect_name":("SELECT id FROM prospect_candidates WHERE normalized_name=? ORDER BY id LIMIT 1",
        'SELECT id FROM prospect_candidates WHERE normalized_name=%s ORDER BY id COLLATE "C" LIMIT 1'),
    "prospect_name_domainless":("SELECT id FROM prospect_candidates WHERE normalized_name=? AND (domain IS NULL OR trim(domain)='') ORDER BY id LIMIT 1",
        'SELECT id FROM prospect_candidates WHERE normalized_name=%s AND (domain IS NULL OR trim(domain)=\'\') ORDER BY id COLLATE "C" LIMIT 1'),
    "customer_domain":("SELECT id FROM customers WHERE domain=? ORDER BY id LIMIT 1",
        'SELECT id FROM customers WHERE domain=%s ORDER BY id COLLATE "C" LIMIT 1'),
    "category_evidence":("SELECT id FROM prospect_evidence WHERE candidate_id=? AND product_code IS NULL AND evidence_type=? AND source_url=? AND source_title IS ? LIMIT 1",
        "SELECT id FROM prospect_evidence WHERE candidate_id=%s AND product_code IS NULL AND evidence_type=%s AND source_url=%s AND source_title IS NOT DISTINCT FROM %s LIMIT 1"),
    "evidence":("SELECT id FROM prospect_evidence WHERE candidate_id=? AND product_code IS ? AND evidence_type=? AND source_url=? LIMIT 1",
        "SELECT id FROM prospect_evidence WHERE candidate_id=%s AND product_code IS NOT DISTINCT FROM %s AND evidence_type=%s AND source_url=%s LIMIT 1"),
    "match":("SELECT * FROM prospect_product_matches WHERE candidate_id=? AND product_code=?",
        "SELECT * FROM prospect_product_matches WHERE candidate_id=%s AND product_code=%s"),
    "update_match":("UPDATE prospect_product_matches SET match_type=?,match_score=?,reason=?,evidence_count=?,updated_at=? WHERE id=?",
        "UPDATE prospect_product_matches SET match_type=%s,match_score=%s,reason=%s,evidence_count=%s,updated_at=%s WHERE id=%s"),
}
INSERT_FIELDS={
    "prospect_evidence":("id","candidate_id","product_code","evidence_type","source_url","source_title","raw_text",
        "confidence","metadata_json","provenance","observed_at","created_at"),
    "prospect_product_matches":("id","candidate_id","product_code","match_type","match_score","reason","evidence_count","created_at","updated_at"),
    "prospect_candidates":("id","discovery_run_id","company_name","normalized_name","country","target_country",
        "country_validation_status","country_validation_reason","country_validation_signals_json",
        "website","domain","company_type","buyer_fit","buyer_fit_reason","buyer_fit_signals_json",
        "review_priority","review_tier","review_priority_reason","description","email","phone","linkedin_url",
        "discovery_status","total_score","created_at","updated_at"),
}


class DiscoveryRepository:
    def __init__(self,conn,*,dialect=None):
        from database_access import db_dialect
        actual=db_dialect(conn)
        if dialect is None or (dialect=="sqlite" and actual=="postgresql"):
            dialect=actual
        if dialect not in ("sqlite","postgresql"):raise ValueError("Invalid discovery dialect")
        self.conn=conn
        self.pg=dialect=="postgresql"

    def query(self,key,*args):
        return self.conn.execute(QUERIES[key][int(self.pg)],args)

    def prospect_domain(self,domain):return self.query("prospect_domain",domain).fetchone()
    def prospect_name(self,name,*,without_domain):
        return self.query("prospect_name_domainless" if without_domain else "prospect_name",name).fetchone()
    def customer_domain(self,domain):return self.query("customer_domain",domain).fetchone()
    def customer_name(self,name):
        if not self.pg:return find_customer(self.conn,name=name)
        nn=norm_name(name)
        if not nn:return None
        row=self.conn.execute('SELECT id FROM customers WHERE norm_name=%s ORDER BY id COLLATE "C" LIMIT 1',(nn,)).fetchone()
        if row:return row["id"]
        for row in self.conn.execute('SELECT id,aliases FROM customers WHERE aliases IS NOT NULL AND aliases<>\'\' ORDER BY id COLLATE "C"'):
            try:aliases=json.loads(row["aliases"] or "[]")
            except (ValueError,TypeError):aliases=[]
            if isinstance(aliases,list) and any(norm_name(x)==nn for x in aliases):return row["id"]
        return None

    def insert(self,table,values):
        fields=INSERT_FIELDS[table]
        if len(values)!=len(fields):raise ValueError("Invalid discovery record")
        marker="%s" if self.pg else "?"
        self.conn.execute("INSERT INTO "+table+"("+",".join(fields)+") VALUES("+",".join([marker]*len(fields))+")",tuple(values))

    def evidence_once(self,next_id,*,candidate_id,product_code,evidence_type,source_url,source_title,raw_text,confidence,metadata=None,provenance=None):
        if not source_url:return False
        if evidence_type=="category_opportunity":
            row=self.query("category_evidence",candidate_id,evidence_type,source_url,source_title).fetchone()
        else:
            row=self.query("evidence",candidate_id,product_code,evidence_type,source_url).fetchone()
        if row:return False
        now=now_str()
        self.insert("prospect_evidence",(next_id(),candidate_id,product_code,evidence_type,source_url,source_title,raw_text,
            confidence,json.dumps(metadata or {},ensure_ascii=False),provenance,now,now))
        return True

    def upsert_match(self,next_id,cid,match):
        code=str(match.get("product_code") or "").strip()
        if not code:return False
        typ=str(match.get("match_type") or "weak")
        score=int(match.get("match_score") or 0)
        count=int(match.get("evidence_count") or 0)
        row=self.query("match",cid,code).fetchone()
        now=now_str()
        if not row:
            self.insert("prospect_product_matches",(next_id(),cid,code,typ,score,match.get("reason") or "",count,now,now))
            return True
        current=dict(row)
        ranks={"negative":0,"weak":1,"medium":2,"strong":3}
        stronger=(ranks.get(typ,1),score)>(ranks.get(str(current.get("match_type") or "weak"),1),int(current.get("match_score") or 0))
        old_count=int(current.get("evidence_count") or 0)
        if not stronger and count<=old_count:return False
        self.query("update_match",typ if stronger else current.get("match_type"),score if stronger else int(current.get("match_score") or 0),
            (match.get("reason") or current.get("reason") or "") if stronger else current.get("reason"),
            max(count,old_count),now,current["id"])
        return True
