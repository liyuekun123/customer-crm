"""Explicit SQL contracts for existing V2.1 operational prospect scores."""
import json

QUERIES={
    "candidate":("SELECT * FROM prospect_candidates WHERE id=?",
                 "SELECT * FROM prospect_candidates WHERE id=%s"),
    "matches":("SELECT * FROM prospect_product_matches WHERE candidate_id=?",
               "SELECT * FROM prospect_product_matches WHERE candidate_id=%s"),
    "trade":("SELECT evidence_type,metadata_json,observed_at,source_url,raw_text FROM prospect_evidence WHERE candidate_id=? AND evidence_type IN ('importyeti_trade','manual_trade_public') ORDER BY id",
             'SELECT evidence_type,metadata_json,observed_at,source_url,raw_text FROM prospect_evidence WHERE candidate_id=%s AND evidence_type IN (\'importyeti_trade\',\'manual_trade_public\') ORDER BY id COLLATE "C"'),
    "contacts":("SELECT * FROM prospect_contacts WHERE candidate_id=? AND verification_status IN ('accepted','verified')",
                "SELECT * FROM prospect_contacts WHERE candidate_id=%s AND verification_status IN ('accepted','verified')"),
    "products":("SELECT * FROM discovery_products WHERE is_active=1 ORDER BY product_code",
                'SELECT * FROM discovery_products WHERE is_active=1 ORDER BY product_code COLLATE "C"'),
    "score":("SELECT * FROM prospect_scores WHERE candidate_id=?",
             "SELECT * FROM prospect_scores WHERE candidate_id=%s"),
}
FIELDS=("candidate_id","trade_score","product_score","industry_score","contact_score","china_source_score",
        "freshness_score","total_score","grade","score_reason_json","score_signals_json","calculated_at","score_version")
INSERT="INSERT INTO prospect_scores("+",".join(FIELDS)+") VALUES"
UPDATE=" ON CONFLICT(candidate_id) DO UPDATE SET "+",".join(f"{x}=excluded.{x}" for x in FIELDS[1:])
UPSERT=(INSERT+"(?,?,?,?,?,?,?,?,?,?,?,?,?)"+UPDATE,INSERT+"(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"+UPDATE)


class ProspectScoreRepository:
    def __init__(self,conn,*,dialect):
        if dialect not in ("sqlite","postgresql"):raise ValueError("Invalid prospect score dialect")
        self.conn=conn
        self.index=int(dialect=="postgresql")

    def _query(self,key,*args):
        return self.conn.execute(QUERIES[key][self.index],args)

    def candidate(self,cid):return self._query("candidate",cid).fetchone()
    def matches(self,cid):return [dict(r) for r in self._query("matches",cid)]
    def trade(self,cid):return self._query("trade",cid).fetchall()
    def contacts(self,cid):return [dict(r) for r in self._query("contacts",cid)]
    def active_products(self):return self._query("products").fetchall()
    def score(self,cid):return self._query("score",cid).fetchone()

    def save(self,score):
        values={**score,"score_reason_json":json.dumps(score["score_reason"],ensure_ascii=False),
                "score_signals_json":json.dumps(score["score_signals"],ensure_ascii=False)}
        self.conn.execute(UPSERT[self.index],tuple(values[k] for k in FIELDS))
