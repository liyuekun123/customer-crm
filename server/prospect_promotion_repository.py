"""Fixed SQL contracts for the existing promotion preflight."""
from prospect_score_repository import ProspectScoreRepository

QUERIES={
    "procurement_seed":(
        "INSERT OR IGNORE INTO crm_procurement_research(customer_id,version,status,next_due_at,created_at,updated_at) VALUES(?,?,'deferred',?,?,?)",
        "INSERT INTO crm_procurement_research(customer_id,version,status,next_due_at,created_at,updated_at) VALUES(%s,%s,'deferred',%s,%s,%s) ON CONFLICT(customer_id) DO NOTHING"),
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


QUERIES.update({
    'customer_row':('SELECT * FROM customers WHERE id=?', 'SELECT * FROM customers WHERE id=%s'),
    'customer_insert':('INSERT INTO customers\n           (id,name,norm_name,domain,aliases,country,region,customer_type,size_match,\n            priority,score,status,source_primary,sources,excluded,exclude_reason,\n            notes,profile_md,created_at,updated_at)\n           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', 'INSERT INTO customers\n           (id,name,norm_name,domain,aliases,country,region,customer_type,size_match,\n            priority,score,status,source_primary,sources,excluded,exclude_reason,\n            notes,profile_md,created_at,updated_at)\n           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)'),
    'contact_email':('SELECT * FROM contacts WHERE customer_id=? AND email=?', 'SELECT * FROM contacts WHERE customer_id=%s AND email=%s'),
    'contact_wa':('SELECT * FROM contacts WHERE customer_id=? AND whatsapp=?', 'SELECT * FROM contacts WHERE customer_id=%s AND whatsapp=%s'),
    'contact_name_role':('SELECT * FROM contacts WHERE customer_id=? AND name=? AND role=?', 'SELECT * FROM contacts WHERE customer_id=%s AND name=%s AND role=%s'),
    'contact_insert':('INSERT INTO contacts\n           (id,customer_id,name,role,role_class,level,email,email_type,phone,whatsapp,\n            email_status,is_primary,is_fallback,is_do_not_send,source,notes)\n           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', 'INSERT INTO contacts\n           (id,customer_id,name,role,role_class,level,email,email_type,phone,whatsapp,\n            email_status,is_primary,is_fallback,is_do_not_send,source,notes)\n           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)'),
    'event_recipient':('SELECT email,whatsapp,phone FROM contacts WHERE id=?', 'SELECT email,whatsapp,phone FROM contacts WHERE id=%s'),
    'event_insert':('INSERT OR IGNORE INTO events\n           (id,customer_id,contact_id,channel,direction,event_type,occurred_at_bj,\n            occurred_at_local,tz,subject,body,summary,attachments,related_products,\n            outcome,message_id,source,source_hash,created_at)\n           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', 'INSERT INTO events\n           (id,customer_id,contact_id,channel,direction,event_type,occurred_at_bj,\n            occurred_at_local,tz,subject,body,summary,attachments,related_products,\n            outcome,message_id,source,source_hash,created_at)\n           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING'),
    'task_with_opp':("SELECT id FROM tasks\n               WHERE customer_id=? AND action=? AND IFNULL(due_date,'')=IFNULL(?,'')\n                 AND opportunity_id=?", "SELECT id FROM tasks\n               WHERE customer_id=%s AND action=%s AND COALESCE(due_date,'')=COALESCE(%s,'')\n                 AND opportunity_id=%s"),
    'task_without_opp':("SELECT id FROM tasks\n               WHERE customer_id=? AND action=? AND IFNULL(due_date,'')=IFNULL(?,'')\n                 AND opportunity_id IS NULL", "SELECT id FROM tasks\n               WHERE customer_id=%s AND action=%s AND COALESCE(due_date,'')=COALESCE(%s,'')\n                 AND opportunity_id IS NULL"),
    'task_insert':("INSERT INTO tasks\n           (id,customer_id,event_id,opportunity_id,action,due_date,status,created_at)\n           VALUES (?,?,?,?,?,?,'open',?)", "INSERT INTO tasks\n           (id,customer_id,event_id,opportunity_id,action,due_date,status,created_at)\n           VALUES (%s,%s,%s,%s,%s,%s,'open',%s)"),
})


QUERIES.update({
    'owner_status':('SELECT status FROM crm_users WHERE id=?', 'SELECT status FROM crm_users WHERE id=%s'),
    'customer_owner':('SELECT owner_user_id FROM customers WHERE id=?', 'SELECT owner_user_id FROM customers WHERE id=%s'),
    'assign_owner':('UPDATE customers SET owner_user_id=?,assignment_source=?,assigned_by_user_id=?,\n           assigned_at=?,owner=(SELECT display_name FROM crm_users WHERE id=?)\n           WHERE id=? AND owner_user_id IS NULL', 'UPDATE customers SET owner_user_id=%s,assignment_source=%s,assigned_by_user_id=%s,\n           assigned_at=%s,owner=(SELECT display_name FROM crm_users WHERE id=%s)\n           WHERE id=%s AND owner_user_id IS NULL'),
    'assignment_history':('INSERT INTO customer_assignment_history(customer_id,old_user_id,new_user_id,\n           assignment_source,performed_by_user_id,reason)\n           VALUES(?,NULL,?,?,?,?)', 'INSERT INTO customer_assignment_history(customer_id,old_user_id,new_user_id,\n           assignment_source,performed_by_user_id,reason)\n           VALUES(%s,NULL,%s,%s,%s,%s)'),
})


QUERIES.update({
    'promotion_existing':('SELECT 1 FROM customers WHERE id=?', 'SELECT 1 FROM customers WHERE id=%s'),
    'promotion_origin':('SELECT created_by FROM discovery_runs WHERE id=?', 'SELECT created_by FROM discovery_runs WHERE id=%s'),
    'promotion_source_ref':('UPDATE customers SET source_ref=? WHERE id=?', 'UPDATE customers SET source_ref=%s WHERE id=%s'),
    'promotion_research_task':("UPDATE tasks SET task_type='prospect_business_research_v2',\n               processing_state='research_due',is_send=0,requires_approval=0\n               WHERE id=?", "UPDATE tasks SET task_type='prospect_business_research_v2',\n               processing_state='research_due',is_send=0,requires_approval=0\n               WHERE id=%s"),
    'promotion_candidate_update':("UPDATE prospect_candidates\n               SET discovery_status='promoted_to_crm',crm_customer_id=?,updated_at=?\n               WHERE id=?", "UPDATE prospect_candidates\n               SET discovery_status='promoted_to_crm',crm_customer_id=%s,updated_at=%s\n               WHERE id=%s"),
    'promotion_task_row':('SELECT * FROM tasks WHERE id=?', 'SELECT * FROM tasks WHERE id=%s'),
})


class PromotionRepository(ProspectScoreRepository):
    def __init__(self,conn,*,dialect,id_allocator=None):
        super().__init__(conn,dialect=dialect)
        self.id_allocator=id_allocator

    def idgen(self,table,prefix):
        from db import IdGen
        if not self.index:return IdGen(self.conn,table,prefix)
        if self.id_allocator is None:raise ValueError("PostgreSQL ID allocator required")
        return _AllocatedId(self.id_allocator,table,prefix)

    def _lookup(self,key,*args):
        return self.conn.execute(QUERIES[key][self.index],args)

    def _query(self,key,*args):
        if key in QUERIES:return self._lookup(key,*args)
        return super()._query(key,*args)

    def audit_row(self,record):
        fields=("entity","entity_id","field","old_value","new_value","actor","reason","worker_run_id","evidence_json","changed_at")
        marker="%s" if self.index else "?"
        self.conn.execute("INSERT INTO change_log("+",".join(fields)+") VALUES("+",".join([marker]*len(fields))+")",tuple(record[k] for k in fields))

    def index_events(self,event_ids,transform):
        if not self.index:
            from sqlite_search_repository import index_events
            return index_events(self.conn,event_ids,transform)
        ids=[x for x in event_ids if x]
        if not ids:return 0
        self.conn.execute("DELETE FROM events_fts WHERE event_id=ANY(%s)",(ids,))
        rows=self.conn.execute("""SELECT e.id,e.customer_id,c.name,e.subject,e.body,e.outcome,e.related_products
            FROM events e JOIN customers c ON c.id=e.customer_id WHERE e.id=ANY(%s)""",(ids,)).fetchall()
        for r in rows:
            self.conn.execute("""INSERT INTO events_fts(event_id,customer_id,customer_name,subject,body,outcome,products)
                VALUES(%s,%s,%s,%s,%s,%s,%s)""",transform(r))
        return len(rows)

    def update_import(self,table,sets,values):
        # Only the original importer field assignments are accepted. No
        # runtime SQL translation of arbitrary statements or identifiers.
        allowed={
            "customers":frozenset("country region customer_type size_match priority score status source_primary notes profile_md domain norm_name sources aliases exclude_reason updated_at".split()),
            "contacts":frozenset("role role_class level email email_type phone whatsapp email_status is_do_not_send notes".split()),
        }[table]
        constants={"customers":{"excluded=1"},"contacts":{"is_primary=1","is_fallback=1"}}[table]
        marker="%s" if self.index else "?"
        parts=[]
        for part in sets:
            if part in constants:parts.append(part)
            elif part.endswith("=?") and part[:-2] in allowed:parts.append(part[:-2]+"="+marker)
            else:raise ValueError("Unexpected importer assignment")
        return self.conn.execute("UPDATE "+table+" SET "+", ".join(parts)+" WHERE id="+marker,values)


class _AllocatedId:
    def __init__(self,allocate,table,prefix):
        self.allocate,self.table,self.prefix=allocate,table,prefix
    def next(self):
        return f"{self.prefix}-{self.allocate(self.table):04d}"
