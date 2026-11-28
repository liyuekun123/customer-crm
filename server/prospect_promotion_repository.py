"""Fixed SQL contracts for the existing promotion preflight."""
from prospect_score_repository import ProspectScoreRepository

QUERIES={
    "crm_domain":("SELECT id FROM customers WHERE domain=?","SELECT id FROM customers WHERE domain=%s"),
    "crm_domain_stem":("SELECT id,norm_name,aliases FROM customers WHERE lower(coalesce(domain,'')) LIKE ?",
        "SELECT id,norm_name,aliases FROM customers WHERE lower(coalesce(domain,'')) LIKE %s"),
    "crm_contact_stem":("SELECT c.customer_id,u.norm_name,u.aliases FROM contacts c JOIN customers u ON u.id=c.customer_id WHERE lower(coalesce(c.email,'')) LIKE ?",
        "SELECT c.customer_id,u.norm_name,u.aliases FROM contacts c JOIN customers u ON u.id=c.customer_id WHERE lower(coalesce(c.email,'')) LIKE %s"),
    "crm_email_domain":("SELECT customer_id FROM contacts WHERE email LIKE ? LIMIT 1",
        "SELECT customer_id FROM contacts WHERE email ILIKE %s LIMIT 1"),
    "crm_name":("SELECT id FROM customers WHERE norm_name=? LIMIT 1","SELECT id FROM customers WHERE norm_name=%s LIMIT 1"),
    "crm_aliases":("SELECT id,aliases FROM customers WHERE aliases IS NOT NULL AND aliases<>''",
        "SELECT id,aliases FROM customers WHERE aliases IS NOT NULL AND aliases<>''"),
    "crm_phone":("SELECT customer_id FROM contacts WHERE phone=? OR whatsapp=? LIMIT 1",
        "SELECT customer_id FROM contacts WHERE phone=%s OR whatsapp=%s LIMIT 1"),
    "bundle_evidence":("SELECT * FROM prospect_evidence WHERE candidate_id=? ORDER BY created_at,id",
        'SELECT * FROM prospect_evidence WHERE candidate_id=%s ORDER BY created_at NULLS FIRST,id COLLATE "C"'),
    "bundle_matches":("SELECT * FROM prospect_product_matches WHERE candidate_id=? ORDER BY match_score DESC,product_code",
        'SELECT * FROM prospect_product_matches WHERE candidate_id=%s ORDER BY match_score DESC NULLS LAST,product_code COLLATE "C"'),
    "review_threshold":("SELECT settings_snapshot_json FROM discovery_runs WHERE id=?","SELECT settings_snapshot_json FROM discovery_runs WHERE id=%s"),
    "product":("SELECT * FROM discovery_products WHERE product_code=?","SELECT * FROM discovery_products WHERE product_code=%s"),
    "accepted_ordered":("SELECT * FROM prospect_contacts WHERE candidate_id=? AND verification_status='accepted' ORDER BY is_primary DESC,confidence DESC,created_at,id",
        'SELECT * FROM prospect_contacts WHERE candidate_id=%s AND verification_status=\'accepted\' ORDER BY is_primary DESC NULLS LAST,confidence DESC NULLS LAST,created_at NULLS FIRST,id COLLATE "C"'),
    "category_pages":("SELECT id,source_url,raw_text,created_at,provenance FROM prospect_evidence WHERE candidate_id=? AND evidence_type='website_page' ORDER BY created_at DESC,id DESC",
        'SELECT id,source_url,raw_text,created_at,provenance FROM prospect_evidence WHERE candidate_id=%s AND evidence_type=\'website_page\' ORDER BY created_at DESC NULLS LAST,id COLLATE "C" DESC'),
    "shadow_table":("SELECT 1 FROM sqlite_master WHERE type='table' AND name='prospect_category_fit_shadow'",
        "SELECT 1 FROM information_schema.tables WHERE table_schema=current_schema() AND table_name='prospect_category_fit_shadow' AND table_type='BASE TABLE'"),
    "shadow":("SELECT * FROM prospect_category_fit_shadow WHERE candidate_id=?","SELECT * FROM prospect_category_fit_shadow WHERE candidate_id=%s"),
    "accepted":("SELECT * FROM prospect_contacts WHERE candidate_id=? AND verification_status='accepted'",
        "SELECT * FROM prospect_contacts WHERE candidate_id=%s AND verification_status='accepted'"),
    "accepted_id":("SELECT * FROM prospect_contacts WHERE candidate_id=? AND verification_status='accepted' ORDER BY id",
        'SELECT * FROM prospect_contacts WHERE candidate_id=%s AND verification_status=\'accepted\' ORDER BY id COLLATE "C"'),
    "shadow_date":("SELECT reviewed_at FROM prospect_category_fit_shadow WHERE candidate_id=?","SELECT reviewed_at FROM prospect_category_fit_shadow WHERE candidate_id=%s"),
    "quality_grade":("SELECT grade FROM prospect_quality_scores WHERE candidate_id=?","SELECT grade FROM prospect_quality_scores WHERE candidate_id=%s"),
    "research_contacts":("SELECT * FROM prospect_contacts WHERE candidate_id=? ORDER BY is_primary DESC,confidence DESC,created_at,id",
        'SELECT * FROM prospect_contacts WHERE candidate_id=%s ORDER BY is_primary DESC NULLS LAST,confidence DESC NULLS LAST,created_at NULLS FIRST,id COLLATE "C"'),
    "timing":("SELECT * FROM prospect_timing_signals WHERE candidate_id=? ORDER BY created_at,id",
        'SELECT * FROM prospect_timing_signals WHERE candidate_id=%s ORDER BY created_at NULLS FIRST,id COLLATE "C"'),
    "snapshot_insert":(
        "INSERT INTO crm_prospect_research_snapshots(customer_id,candidate_id,version,snapshot_json,snapshot_hash,evidence_count,captured_at) VALUES(?,?,?,?,?,?,?) ON CONFLICT(customer_id) DO NOTHING",
        "INSERT INTO crm_prospect_research_snapshots(customer_id,candidate_id,version,snapshot_json,snapshot_hash,evidence_count,captured_at) VALUES(%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(customer_id) DO NOTHING"),
    "snapshot":("SELECT candidate_id,snapshot_hash FROM crm_prospect_research_snapshots WHERE customer_id=?",
        "SELECT candidate_id,snapshot_hash FROM crm_prospect_research_snapshots WHERE customer_id=%s"),
}


class PromotionRepository(ProspectScoreRepository):
    def _lookup(self,key,*args):
        return self.conn.execute(QUERIES[key][self.index],args)

    def _query(self,key,*args):
        if key in QUERIES:return self._lookup(key,*args)
        return super()._query(key,*args)
