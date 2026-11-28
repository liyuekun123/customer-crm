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
    "application_products":("SELECT product_code,category,application_keywords_json,buyer_type_keywords_json FROM discovery_products WHERE is_active=1 ORDER BY category,product_code",
        'SELECT product_code,category,application_keywords_json,buyer_type_keywords_json FROM discovery_products WHERE is_active=1 ORDER BY category COLLATE "C",product_code COLLATE "C"'),
    "official_pages":("SELECT source_url,source_title,raw_text,confidence,observed_at,created_at FROM prospect_evidence WHERE candidate_id=? AND evidence_type='website_page' ORDER BY created_at,id",
        """SELECT source_url,source_title,raw_text,confidence,observed_at,created_at FROM prospect_evidence WHERE candidate_id=%s AND evidence_type='website_page' ORDER BY created_at NULLS FIRST,id COLLATE "C" """),
    "purchase_trade":("SELECT evidence_type,source_url,source_title,raw_text,confidence,metadata_json,observed_at,created_at FROM prospect_evidence WHERE candidate_id=? AND evidence_type IN ('importyeti_trade','manual_trade_public') ORDER BY created_at,id",
        """SELECT evidence_type,source_url,source_title,raw_text,confidence,metadata_json,observed_at,created_at FROM prospect_evidence WHERE candidate_id=%s AND evidence_type IN ('importyeti_trade','manual_trade_public') ORDER BY created_at NULLS FIRST,id COLLATE "C" """),
    "profiles":("SELECT evidence_type,metadata_json,observed_at,created_at FROM prospect_evidence WHERE candidate_id=? AND evidence_type IN ('application_signal','purchase_signal') AND provenance IN ('hq03:application:v1','hq03:purchase:v1') ORDER BY created_at DESC,id DESC",
        """SELECT evidence_type,metadata_json,observed_at,created_at FROM prospect_evidence WHERE candidate_id=%s AND evidence_type IN ('application_signal','purchase_signal') AND provenance IN ('hq03:application:v1','hq03:purchase:v1') ORDER BY created_at DESC NULLS LAST,id COLLATE "C" DESC"""),
    "exhibition":("SELECT raw_text FROM prospect_evidence WHERE candidate_id=? AND evidence_type='exhibition_directory'",
        "SELECT raw_text FROM prospect_evidence WHERE candidate_id=%s AND evidence_type='exhibition_directory'"),
    "quality_score":("SELECT * FROM prospect_quality_scores WHERE candidate_id=?",
        "SELECT * FROM prospect_quality_scores WHERE candidate_id=%s"),
    "original_pages":("SELECT id,source_url,evidence_type,source_title,raw_text,confidence,provenance,created_at FROM prospect_evidence WHERE candidate_id=? AND evidence_type IN ('website_page','official_product','company_homepage','company_product_page') ORDER BY created_at DESC,id DESC",
        """SELECT id,source_url,evidence_type,source_title,raw_text,confidence,provenance,created_at FROM prospect_evidence WHERE candidate_id=%s AND evidence_type IN ('website_page','official_product','company_homepage','company_product_page') ORDER BY created_at DESC NULLS LAST,id COLLATE "C" DESC"""),
    "active_code":("SELECT * FROM discovery_products WHERE upper(product_code)=? AND is_active=1",
        "SELECT * FROM discovery_products WHERE upper(product_code)=%s AND is_active=1"),
    "semantic_verdict":("SELECT id,raw_text,metadata_json FROM prospect_evidence WHERE candidate_id=? AND evidence_type='provider_triage' AND provenance='agent_provider_triage_v1' ORDER BY created_at DESC,id DESC LIMIT 1",
        """SELECT id,raw_text,metadata_json FROM prospect_evidence WHERE candidate_id=%s AND evidence_type='provider_triage' AND provenance='agent_provider_triage_v1' ORDER BY created_at DESC NULLS LAST,id COLLATE "C" DESC LIMIT 1"""),
    "clear_profiles":("DELETE FROM prospect_evidence WHERE candidate_id=? AND provenance IN ('hq03:application:v1','hq03:purchase:v1')",
        "DELETE FROM prospect_evidence WHERE candidate_id=%s AND provenance IN ('hq03:application:v1','hq03:purchase:v1')"),
    "clear_purchase":("DELETE FROM prospect_evidence WHERE candidate_id=? AND provenance='hq03:purchase:v1'",
        "DELETE FROM prospect_evidence WHERE candidate_id=%s AND provenance='hq03:purchase:v1'"),
}
FIELDS=("candidate_id","trade_score","product_score","industry_score","contact_score","china_source_score",
        "freshness_score","total_score","grade","score_reason_json","score_signals_json","calculated_at","score_version")
INSERT="INSERT INTO prospect_scores("+",".join(FIELDS)+") VALUES"
UPDATE=" ON CONFLICT(candidate_id) DO UPDATE SET "+",".join(f"{x}=excluded.{x}" for x in FIELDS[1:])
UPSERT=(INSERT+"(?,?,?,?,?,?,?,?,?,?,?,?,?)"+UPDATE,INSERT+"(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"+UPDATE)
V3_FIELDS=("candidate_id","score_version","icp_score","purchase_score","product_application_score",
    "contactability_score","company_quality_score","timing_score","total_score","grade","hard_cap",
    "reason_json","signal_json","calculated_at")
V3_INSERT="INSERT INTO prospect_quality_scores("+",".join(V3_FIELDS)+") VALUES"
V3_UPDATE=" ON CONFLICT(candidate_id) DO UPDATE SET "+",".join(f"{x}=excluded.{x}" for x in V3_FIELDS[1:])
V3_UPSERT=(V3_INSERT+"("+",".join(["?"]*14)+")"+V3_UPDATE,V3_INSERT+"("+",".join(["%s"]*14)+")"+V3_UPDATE)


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

    def rows(self,key,*args):return self._query(key,*args).fetchall()
    def row(self,key,*args):return self._query(key,*args).fetchone()

    def clear_profile(self,cid,*,purchase_only=False):
        self._query("clear_purchase" if purchase_only else "clear_profiles",cid)

    def insert_signal(self,values):
        from prospect_discovery_repository import DiscoveryRepository
        DiscoveryRepository(self.conn,dialect="postgresql" if self.index else "sqlite").insert("prospect_evidence",values)

    def save_v3(self,score):
        values={**score,"reason_json":json.dumps(score["reason"],ensure_ascii=False),
                "signal_json":json.dumps(score["signals"],ensure_ascii=False)}
        self.conn.execute(V3_UPSERT[self.index],tuple(values[k] for k in V3_FIELDS))

    def save(self,score):
        values={**score,"score_reason_json":json.dumps(score["score_reason"],ensure_ascii=False),
                "score_signals_json":json.dumps(score["score_signals"],ensure_ascii=False)}
        self.conn.execute(UPSERT[self.index],tuple(values[k] for k in FIELDS))
