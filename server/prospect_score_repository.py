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
    "research_products":("SELECT * FROM discovery_products WHERE is_active=1",
        "SELECT * FROM discovery_products WHERE is_active=1"),
    "research_state":("SELECT discovery_status,total_score,crm_customer_id FROM prospect_candidates WHERE id=?",
        "SELECT discovery_status,total_score,crm_customer_id FROM prospect_candidates WHERE id=%s"),
    "latest_signals":(
        """SELECT candidate_id,evidence_type,metadata_json,created_at,observed_at FROM prospect_evidence
           WHERE (evidence_type='application_signal' AND provenance='hq03:application:v1')
              OR (evidence_type='purchase_signal' AND provenance='hq03:purchase:v1') ORDER BY created_at,id""",
        """SELECT candidate_id,evidence_type,metadata_json,created_at,observed_at FROM prospect_evidence
           WHERE (evidence_type='application_signal' AND provenance='hq03:application:v1')
              OR (evidence_type='purchase_signal' AND provenance='hq03:purchase:v1') ORDER BY created_at NULLS FIRST,id COLLATE "C" """),
    "verified_contacts":(
        """SELECT DISTINCT candidate_id FROM prospect_contacts WHERE verification_status IN ('accepted','verified')
           AND (IFNULL(email,'')<>'' OR IFNULL(phone,'')<>'' OR IFNULL(whatsapp,'')<>'' OR IFNULL(linkedin,'')<>'' OR COALESCE(is_gateway,0)=1)""",
        """SELECT DISTINCT candidate_id FROM prospect_contacts WHERE verification_status IN ('accepted','verified')
           AND (COALESCE(email,'')<>'' OR COALESCE(phone,'')<>'' OR COALESCE(whatsapp,'')<>'' OR COALESCE(linkedin,'')<>'' OR COALESCE(is_gateway,0)=1)"""),
    "specific_products":("SELECT DISTINCT candidate_id FROM prospect_product_matches WHERE COALESCE(match_score,0)>0",
        "SELECT DISTINCT candidate_id FROM prospect_product_matches WHERE COALESCE(match_score,0)>0"),
    "all_candidates":("SELECT * FROM prospect_candidates","SELECT * FROM prospect_candidates"),
    "transition_table":("SELECT 1 FROM sqlite_master WHERE type='table' AND name='prospect_quality_transitions'",
        "SELECT 1 FROM information_schema.tables WHERE table_schema=current_schema() AND table_name='prospect_quality_transitions' AND table_type='BASE TABLE'"),
    "transition_exists":("SELECT 1 FROM prospect_quality_transitions WHERE candidate_id=? AND stage=?",
        "SELECT 1 FROM prospect_quality_transitions WHERE candidate_id=%s AND stage=%s"),
    "transition_insert":(
        "INSERT OR IGNORE INTO prospect_quality_transitions(id,candidate_id,stage,event_kind,source,observed_at,metadata_json,created_at) VALUES(?,?,?,?,?,?,?,?)",
        "INSERT INTO prospect_quality_transitions(id,candidate_id,stage,event_kind,source,observed_at,metadata_json,created_at) VALUES(%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING"),
    "transition_counts":(
        "SELECT stage,COUNT(DISTINCT candidate_id) n FROM prospect_quality_transitions WHERE event_kind='entered' AND observed_at>=? AND observed_at<? GROUP BY stage",
        "SELECT stage,COUNT(DISTINCT candidate_id) n FROM prospect_quality_transitions WHERE event_kind='entered' AND observed_at>=%s AND observed_at<%s GROUP BY stage"),
    "research_binding":(
        """SELECT p.id FROM prospect_candidates p JOIN customers c ON c.id=p.crm_customer_id WHERE c.id=?
           AND c.source_primary='Prospect Discovery' AND IFNULL(c.merged_into,'')='' AND c.excluded=0 ORDER BY p.id LIMIT 2""",
        """SELECT p.id FROM prospect_candidates p JOIN customers c ON c.id=p.crm_customer_id WHERE c.id=%s
           AND c.source_primary='Prospect Discovery' AND COALESCE(c.merged_into,'')='' AND c.excluded=0 ORDER BY p.id COLLATE "C" LIMIT 2"""),
    "verified_ledger":(
        "SELECT source_url,raw_text,metadata_json,observed_at,id FROM prospect_evidence WHERE candidate_id=? AND evidence_type=? AND provenance=? ORDER BY observed_at DESC,id DESC LIMIT ?",
        'SELECT source_url,raw_text,metadata_json,observed_at,id FROM prospect_evidence WHERE candidate_id=%s AND evidence_type=%s AND provenance=%s ORDER BY observed_at DESC NULLS LAST,id COLLATE "C" DESC LIMIT %s'),
    "secondary_ledger":(
        "SELECT source_url,raw_text,metadata_json FROM prospect_evidence WHERE candidate_id=? AND evidence_type=? AND provenance=? ORDER BY observed_at DESC,id DESC LIMIT ?",
        'SELECT source_url,raw_text,metadata_json FROM prospect_evidence WHERE candidate_id=%s AND evidence_type=%s AND provenance=%s ORDER BY observed_at DESC NULLS LAST,id COLLATE "C" DESC LIMIT %s'),
    "ledger_duplicate":(
        "SELECT 1 FROM prospect_evidence WHERE candidate_id=? AND evidence_type=? AND provenance=? AND raw_text=? AND source_url=? AND json_extract(metadata_json,'$.dimension')=? LIMIT 1",
        "SELECT 1 FROM prospect_evidence WHERE candidate_id=%s AND evidence_type=%s AND provenance=%s AND raw_text=%s AND source_url=%s AND metadata_json::jsonb->>'dimension'=%s LIMIT 1"),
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
    def __init__(self,conn,*,dialect=None):
        from database_access import db_dialect
        actual=db_dialect(conn)
        if dialect is None or (dialect=="sqlite" and actual=="postgresql"):
            dialect=actual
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

    def insert_transition(self,*args):
        return self._query("transition_insert",*args).rowcount==1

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
