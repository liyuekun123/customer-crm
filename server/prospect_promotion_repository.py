"""Fixed SQL contracts for the existing promotion preflight."""
from prospect_score_repository import ProspectScoreRepository

QUERIES={
    "schedule_parallel":(
        """SELECT r.customer_id,r.requested_at,2 AS call_limit
          FROM lanjing_manual_info_followup_requests r JOIN customers c ON c.id=r.customer_id
          WHERE r.mode IN ('parallel','pause') AND r.state IN ('research','verifying','drafted_partial')
          AND r.deadline_date>=substr(?,1,10) AND c.owner_user_id=r.requested_by
          AND coalesce(c.excluded,0)=0 AND coalesce(c.merged_into,'')='' AND coalesce(c.domain,'')<>''""",
        """SELECT r.customer_id,r.requested_at,2 AS call_limit
          FROM lanjing_manual_info_followup_requests r JOIN customers c ON c.id=r.customer_id
          WHERE r.mode IN ('parallel','pause') AND r.state IN ('research','verifying','drafted_partial')
          AND r.deadline_date>=substr(%s,1,10) AND c.owner_user_id=r.requested_by
          AND coalesce(c.excluded,0)=0 AND coalesce(c.merged_into,'')='' AND coalesce(c.domain,'')<>''"""),
    "schedule_manual":(
        """SELECT m.customer_id,m.last_requested_at AS requested_at,
          m.research_call_limit AS call_limit FROM crm_manual_buyer_research m JOIN customers c ON c.id=m.customer_id
          JOIN crm_procurement_research r ON r.customer_id=c.id
          WHERE m.state='research' AND c.owner_user_id=m.requested_by
          AND coalesce(c.excluded,0)=0 AND coalesce(c.merged_into,'')='' AND coalesce(c.domain,'')<>''
          AND NOT (r.status IN ('done','done_no_buyer','superseded') AND r.attempt_count>m.previous_research_attempts)""",
        """SELECT m.customer_id,m.last_requested_at AS requested_at,
          m.research_call_limit AS call_limit FROM crm_manual_buyer_research m JOIN customers c ON c.id=m.customer_id
          JOIN crm_procurement_research r ON r.customer_id=c.id
          WHERE m.state='research' AND c.owner_user_id=m.requested_by
          AND coalesce(c.excluded,0)=0 AND coalesce(c.merged_into,'')='' AND coalesce(c.domain,'')<>''
          AND NOT (r.status IN ('done','done_no_buyer','superseded') AND r.attempt_count>m.previous_research_attempts)"""),
    "schedule_paused":("SELECT 1 FROM tasks WHERE customer_id=? AND status='open' AND note LIKE ? LIMIT 1",
        "SELECT 1 FROM tasks WHERE customer_id=%s AND status='open' AND note LIKE %s LIMIT 1"),
    "schedule_next_manual":(
        """SELECT c.* FROM customers c JOIN crm_procurement_research r ON r.customer_id=c.id
          WHERE c.id=? AND r.status IN ('deferred','retry','done_no_buyer','identity_hold','done')
          AND (r.next_due_at IS NULL OR r.next_due_at<=?)
          AND (SELECT count(*) FROM provider_call_audit a WHERE a.customer_id=c.id
             AND a.task_name='discover_procurement_contacts_v1' AND substr(a.started_at,1,10)=substr(?,1,10))<2""",
        """SELECT c.* FROM customers c JOIN crm_procurement_research r ON r.customer_id=c.id
          WHERE c.id=%s AND r.status IN ('deferred','retry','done_no_buyer','identity_hold','done')
          AND (r.next_due_at IS NULL OR r.next_due_at<=%s)
          AND (SELECT count(*) FROM provider_call_audit a WHERE a.customer_id=c.id
             AND a.task_name='discover_procurement_contacts_v1' AND substr(a.started_at,1,10)=substr(%s,1,10))<2"""),
    "schedule_defer":(
        """INSERT INTO crm_procurement_research(customer_id,version,status,attempt_count,next_due_at,last_error,created_at,updated_at)
          VALUES(?,?,'deferred',0,?,?,?,?) ON CONFLICT(customer_id) DO UPDATE SET
          version=excluded.version,status='deferred',next_due_at=excluded.next_due_at,last_error=excluded.last_error,updated_at=excluded.updated_at""",
        """INSERT INTO crm_procurement_research(customer_id,version,status,attempt_count,next_due_at,last_error,created_at,updated_at)
          VALUES(%s,%s,'deferred',0,%s,%s,%s,%s) ON CONFLICT(customer_id) DO UPDATE SET
          version=excluded.version,status='deferred',next_due_at=excluded.next_due_at,last_error=excluded.last_error,updated_at=excluded.updated_at"""),
    "provider_audit_fields":("PRAGMA table_info(provider_call_audit)",
        """SELECT attnum,attname FROM pg_catalog.pg_attribute
          WHERE attrelid=pg_catalog.to_regclass('provider_call_audit') AND attnum>0 AND NOT attisdropped"""),
    "schedule_interrupted":(
        "SELECT r.*,c.owner_user_id FROM crm_procurement_research r JOIN customers c ON c.id=r.customer_id WHERE r.status='running'",
        "SELECT r.*,c.owner_user_id FROM crm_procurement_research r JOIN customers c ON c.id=r.customer_id WHERE r.status='running' FOR UPDATE OF r"),
    "schedule_review_receipt":(
        """UPDATE crm_procurement_research SET status='result_review',next_due_at=NULL,
            last_error=?,updated_at=? WHERE customer_id=? AND status='running'""",
        """UPDATE crm_procurement_research SET status='result_review',next_due_at=NULL,
            last_error=%s,updated_at=%s WHERE customer_id=%s AND status='running'"""),
    "schedule_old_reservations":(
        """SELECT r.customer_id,c.owner_user_id FROM crm_procurement_research r JOIN customers c ON c.id=r.customer_id
        WHERE r.status='deferred' AND r.last_error='manual_budget_reserved' AND r.next_due_at>? AND substr(r.updated_at,1,10)=substr(?,1,10)""",
        """SELECT r.customer_id,c.owner_user_id FROM crm_procurement_research r JOIN customers c ON c.id=r.customer_id
        WHERE r.status='deferred' AND r.last_error='manual_budget_reserved' AND r.next_due_at>%s AND substr(r.updated_at,1,10)=substr(%s,1,10) FOR UPDATE OF r"""),
    "schedule_release_old_reservation":(
        """UPDATE crm_procurement_research SET next_due_at=?,last_error='manual_reservation_removed',updated_at=?
            WHERE customer_id=? AND status='deferred' AND last_error='manual_budget_reserved'""",
        """UPDATE crm_procurement_research SET next_due_at=%s,last_error='manual_reservation_removed',updated_at=%s
            WHERE customer_id=%s AND status='deferred' AND last_error='manual_budget_reserved'"""),
    "research_parallel_active":(
        """SELECT 1 FROM lanjing_manual_info_followup_requests WHERE customer_id=? AND mode='parallel'
          AND state IN ('research','verifying','drafted_partial') AND deadline_date>=substr(?,1,10) LIMIT 1""",
        """SELECT 1 FROM lanjing_manual_info_followup_requests WHERE customer_id=%s AND mode='parallel'
          AND state IN ('research','verifying','drafted_partial') AND deadline_date>=substr(%s,1,10) LIMIT 1"""),
    "research_finish":(
        """UPDATE crm_procurement_research SET status=?,next_due_at=?,queries_json=?,findings_json=?,
          covered_sources_json=?,last_error=?,updated_at=?,
          attempt_count=CASE WHEN ? THEN MAX(0,attempt_count-1) ELSE attempt_count END
          WHERE customer_id=? AND version=? AND status='running'""",
        """UPDATE crm_procurement_research SET status=%s,next_due_at=%s,queries_json=%s,findings_json=%s,
          covered_sources_json=%s,last_error=%s,updated_at=%s,
          attempt_count=CASE WHEN %s<>0 THEN GREATEST(0,attempt_count-1) ELSE attempt_count END
          WHERE customer_id=%s AND version=%s AND status='running'"""),
    "research_result_identity":(
        "SELECT name,domain,merged_into,owner_user_id,excluded FROM customers WHERE id=?",
        "SELECT name,domain,merged_into,owner_user_id,excluded FROM customers WHERE id=%s FOR UPDATE"),
    "research_superseded":(
        """UPDATE crm_procurement_research SET status='superseded',last_error='company_identity_changed',updated_at=? WHERE customer_id=?""",
        """UPDATE crm_procurement_research SET status='superseded',last_error='company_identity_changed',updated_at=%s WHERE customer_id=%s"""),
    'research_recovery_active': ("SELECT 1 FROM crm_contact_recovery_jobs WHERE customer_id=? AND state='researching'", "SELECT 1 FROM crm_contact_recovery_jobs WHERE customer_id=%s AND state='researching'"),
    'research_reuse_buyer': ("INSERT INTO crm_procurement_research(customer_id,version,status,attempt_count,next_due_at,last_error,created_at,updated_at)\n               VALUES(?,?,'done',0,?,'reused_verified_buyer_route',?,?)\n               ON CONFLICT(customer_id) DO UPDATE SET version=excluded.version,status='done',next_due_at=excluded.next_due_at,last_error=excluded.last_error,updated_at=excluded.updated_at", "INSERT INTO crm_procurement_research(customer_id,version,status,attempt_count,next_due_at,last_error,created_at,updated_at)\n               VALUES(%s,%s,'done',0,%s,'reused_verified_buyer_route',%s,%s)\n               ON CONFLICT(customer_id) DO UPDATE SET version=excluded.version,status='done',next_due_at=excluded.next_due_at,last_error=excluded.last_error,updated_at=excluded.updated_at"),
    'research_intake_wait': ("UPDATE crm_intake_trial_jobs SET stage='category_evidence_waiting',\n                last_error='insufficient_verified_business_category',updated_at=?\n                WHERE customer_id=? AND outbox_id IS NULL AND stage IN ('pending','retry','contact_research_pending')", "UPDATE crm_intake_trial_jobs SET stage='category_evidence_waiting',\n                last_error='insufficient_verified_business_category',updated_at=%s\n                WHERE customer_id=%s AND outbox_id IS NULL AND stage IN ('pending','retry','contact_research_pending')"),
    'research_identity_hold': ("INSERT INTO crm_procurement_research\n                   (customer_id,version,status,attempt_count,next_due_at,\n                    last_error,created_at,updated_at)\n                   VALUES (?,?,'identity_hold',?,?,?, ?,?)\n                   ON CONFLICT(customer_id) DO UPDATE SET\n                     version=excluded.version,status='identity_hold',\n                     next_due_at=excluded.next_due_at,\n                     last_error=excluded.last_error,updated_at=excluded.updated_at", "INSERT INTO crm_procurement_research\n                   (customer_id,version,status,attempt_count,next_due_at,\n                    last_error,created_at,updated_at)\n                   VALUES (%s,%s,'identity_hold',%s,%s,%s, %s,%s)\n                   ON CONFLICT(customer_id) DO UPDATE SET\n                     version=excluded.version,status='identity_hold',\n                     next_due_at=excluded.next_due_at,\n                     last_error=excluded.last_error,updated_at=excluded.updated_at"),
    "research_attempt_count":(
        "SELECT attempt_count FROM crm_procurement_research WHERE customer_id=?",
        "SELECT attempt_count FROM crm_procurement_research WHERE customer_id=%s FOR UPDATE"),
    "research_start_existing":(
        "UPDATE crm_procurement_research SET version=?,status='running',attempt_count=?,updated_at=? WHERE customer_id=?",
        "UPDATE crm_procurement_research SET version=%s,status='running',attempt_count=%s,updated_at=%s WHERE customer_id=%s"),
    "research_start_new":(
        """INSERT INTO crm_procurement_research(customer_id,version,status,attempt_count,created_at,updated_at)
           VALUES(?,?,'running',1,?,?)""",
        """INSERT INTO crm_procurement_research(customer_id,version,status,attempt_count,created_at,updated_at)
           VALUES(%s,%s,'running',1,%s,%s)"""),
    "research_duplicate_email":("SELECT id,customer_id FROM contacts WHERE lower(email)=?",
        "SELECT id,customer_id FROM contacts WHERE lower(email)=%s"),
    "research_duplicate_name":("SELECT id,customer_id FROM contacts WHERE customer_id=? AND lower(trim(name))=lower(trim(?))",
        "SELECT id,customer_id FROM contacts WHERE customer_id=%s AND lower(trim(name))=lower(trim(%s))"),
    "research_existing_contact":("SELECT * FROM contacts WHERE id=? AND customer_id=?",
        "SELECT * FROM contacts WHERE id=%s AND customer_id=%s"),
    "research_enrich_contact":(
        """UPDATE contacts SET name=?,role=?,role_class=?,notes=? WHERE id=? AND customer_id=?
           AND is_do_not_send=0 AND (name IS NULL OR trim(name)='' OR lower(name)=lower(?))""",
        """UPDATE contacts SET name=%s,role=%s,role_class=%s,notes=%s WHERE id=%s AND customer_id=%s
           AND is_do_not_send=0 AND (name IS NULL OR trim(name)='' OR lower(name)=lower(%s))"""),
    "research_insert_contact":(
        """INSERT INTO contacts(id,customer_id,name,role,role_class,email,email_type,is_primary,is_fallback,
           is_do_not_send,source,verify_result,verify_note,verified_at,email_mx,notes)
           VALUES(?,?,?,?,?,?,?,0,0,0,?,'待核验',?,NULL,NULL,?)""",
        """INSERT INTO contacts(id,customer_id,name,role,role_class,email,email_type,is_primary,is_fallback,
           is_do_not_send,source,verify_result,verify_note,verified_at,email_mx,notes)
           VALUES(%s,%s,%s,%s,%s,%s,%s,0,0,0,%s,'待核验',%s,NULL,NULL,%s)"""),
    "research_context_contacts":(
        """SELECT id,name,role,role_class,email,source,verify_result,email_mx,verified_at,verify_note,notes,is_do_not_send,email_type
           FROM contacts WHERE customer_id=? ORDER BY id""",
        """SELECT id,name,role,role_class,email,source,verify_result,email_mx,verified_at,verify_note,notes,is_do_not_send,email_type
           FROM contacts WHERE customer_id=%s ORDER BY id COLLATE "C" """),
    "research_audit":("SELECT queries_json FROM crm_procurement_research WHERE customer_id=?",
        "SELECT queries_json FROM crm_procurement_research WHERE customer_id=%s"),
    "research_source_urls":(
        "SELECT source_url,source_title FROM prospect_evidence WHERE candidate_id=? AND evidence_type='website_page' ORDER BY id LIMIT 20",
        """SELECT source_url,source_title FROM prospect_evidence WHERE candidate_id=%s AND evidence_type='website_page' ORDER BY id COLLATE "C" LIMIT 20"""),
    "research_contact_hints":(
        """SELECT name,job_title,department,email,source_url,source_text,verification_status
           FROM prospect_contacts WHERE candidate_id=? AND verification_status<>'rejected' ORDER BY confidence DESC,id LIMIT 12""",
        """SELECT name,job_title,department,email,source_url,source_text,verification_status
           FROM prospect_contacts WHERE candidate_id=%s AND verification_status<>'rejected'
           ORDER BY confidence DESC NULLS LAST,id COLLATE "C" LIMIT 12"""),
    "original_material_rows":(
        """SELECT id,notes FROM crm_customer_intake WHERE customer_id=? AND status='created_hold'
           AND source IN ('manual','manual_quick','business_card','card_import','crm_api','external_agent') ORDER BY created_at,id""",
        """SELECT id,notes FROM crm_customer_intake WHERE customer_id=%s AND status='created_hold'
           AND source IN ('manual','manual_quick','business_card','card_import','crm_api','external_agent')
           ORDER BY created_at NULLS FIRST,id COLLATE "C" """),
    "original_card_email_rows":(
        """SELECT id,notes FROM crm_customer_intake WHERE customer_id=? AND status='created_hold'
           AND source IN ('external_agent','manual_quick','manual','business_card','crm_api','card_import')""",
        """SELECT id,notes FROM crm_customer_intake WHERE customer_id=%s AND status='created_hold'
           AND source IN ('external_agent','manual_quick','manual','business_card','crm_api','card_import')"""),
    "official_named_pages":(
        """SELECT id,raw_text FROM prospect_evidence WHERE candidate_id=? AND evidence_type='website_page'
             AND source_url=? AND created_at>=? AND created_at<=? ORDER BY created_at DESC,id DESC LIMIT 8""",
        """SELECT id,raw_text FROM prospect_evidence WHERE candidate_id=%s AND evidence_type='website_page'
             AND source_url=%s AND created_at>=%s AND created_at<=%s ORDER BY created_at DESC NULLS LAST,id COLLATE "C" DESC LIMIT 8"""),
    "official_accepted_contact":(
        """SELECT * FROM prospect_contacts WHERE candidate_id=? AND verification_status='accepted' AND lower(trim(email))=?""",
        """SELECT * FROM prospect_contacts WHERE candidate_id=%s AND verification_status='accepted' AND lower(trim(email))=%s"""),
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
        "SELECT 1 FROM pg_catalog.pg_class WHERE oid=pg_catalog.to_regclass('prospect_category_fit_shadow') AND relkind='r'"),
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
    'task_with_opp':("SELECT id FROM tasks\n               WHERE customer_id=? AND action=? AND COALESCE(due_date,'')=COALESCE(?,'')\n                 AND opportunity_id=?", "SELECT id FROM tasks\n               WHERE customer_id=%s AND action=%s AND COALESCE(due_date,'')=COALESCE(%s,'')\n                 AND opportunity_id=%s"),
    'task_without_opp':("SELECT id FROM tasks\n               WHERE customer_id=? AND action=? AND COALESCE(due_date,'')=COALESCE(?,'')\n                 AND opportunity_id IS NULL", "SELECT id FROM tasks\n               WHERE customer_id=%s AND action=%s AND COALESCE(due_date,'')=COALESCE(%s,'')\n                 AND opportunity_id IS NULL"),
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


QUERIES.update({
    'post_link_table':("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", "SELECT 1 FROM pg_catalog.pg_class WHERE oid=pg_catalog.to_regclass(%s) AND relkind='r'"),
    'post_link':("SELECT p.id,p.company_name,p.domain,p.website,p.country\n      FROM prospect_candidates p JOIN customers c ON c.id=p.crm_customer_id\n      WHERE c.id=? AND c.source_primary IN ('Prospect Discovery','Hunter Discover AI')\n      AND c.source_ref=p.id AND p.discovery_status='promoted_to_crm'", "SELECT p.id,p.company_name,p.domain,p.website,p.country\n      FROM prospect_candidates p JOIN customers c ON c.id=p.crm_customer_id\n      WHERE c.id=%s AND c.source_primary IN ('Prospect Discovery','Hunter Discover AI')\n      AND c.source_ref=p.id AND p.discovery_status='promoted_to_crm'"),
    'procurement_customer_source':('SELECT source_primary FROM customers WHERE id=?', 'SELECT source_primary FROM customers WHERE id=%s'),
    'procurement_row':('SELECT * FROM crm_procurement_research WHERE customer_id=?', 'SELECT * FROM crm_procurement_research WHERE customer_id=%s'),
    'procurement_contacts':('SELECT * FROM contacts WHERE customer_id=?', 'SELECT * FROM contacts WHERE customer_id=%s'),
    'procurement_held_tasks':("SELECT note FROM tasks WHERE customer_id=? AND status='open' AND task_type='first_touch' AND is_send=0", "SELECT note FROM tasks WHERE customer_id=%s AND status='open' AND task_type='first_touch' AND is_send=0"),
    'procurement_business_block':("SELECT 1 FROM tasks WHERE customer_id=? AND task_type=? AND status='open' AND processing_state IN (?,?,?) LIMIT 1","SELECT 1 FROM tasks WHERE customer_id=%s AND task_type=%s AND status='open' AND processing_state IN (%s,%s,%s) LIMIT 1"),
    'procurement_post':("SELECT processing_state,next_worker_at,note FROM tasks WHERE task_type=? AND customer_id=? AND status='open' ORDER BY created_at LIMIT 1", "SELECT processing_state,next_worker_at,note FROM tasks WHERE task_type=%s AND customer_id=%s AND status='open' ORDER BY created_at NULLS FIRST LIMIT 1"),
    'post_inbound':("SELECT 1 FROM email_inbound WHERE customer_id=?\n        AND kind='reply' AND match_status IN ('matched','applied') LIMIT 1", "SELECT 1 FROM email_inbound WHERE customer_id=%s\n        AND kind='reply' AND match_status IN ('matched','applied') LIMIT 1"),
    'post_inbound_events':("SELECT 1 FROM events WHERE customer_id=? AND direction IN ('in','inbound')\n        AND event_type IN ('客户回复','reply','inbound_reply','email_reply','whatsapp_reply') LIMIT 1", "SELECT 1 FROM events WHERE customer_id=%s AND direction IN ('in','inbound')\n        AND event_type IN ('客户回复','reply','inbound_reply','email_reply','whatsapp_reply') LIMIT 1"),
    'post_communication':("SELECT 1 FROM events WHERE customer_id=?\n        AND direction IN ('out','outbound','in','inbound') AND channel IN ('email','whatsapp','linkedin','phone')\n        AND COALESCE(event_type,'')<>'准备' LIMIT 1", "SELECT 1 FROM events WHERE customer_id=%s\n        AND direction IN ('out','outbound','in','inbound') AND channel IN ('email','whatsapp','linkedin','phone')\n        AND COALESCE(event_type,'')<>'准备' LIMIT 1"),
    'post_existing_tasks':("SELECT * FROM tasks WHERE customer_id=?\n        AND (COALESCE(task_type,inferred_task_type)='first_touch'\n          OR note LIKE 'agent_source=prospect:%:initial' || char(10) || '%')\n        ORDER BY id", 'SELECT * FROM tasks WHERE customer_id=%s\n        AND (COALESCE(task_type,inferred_task_type)=\'first_touch\'\n          OR note LIKE (\'agent_source=prospect:%%:initial\' || chr(10) || \'%%\'))\n        ORDER BY id COLLATE "C"'),
    'post_routes':("SELECT * FROM contacts WHERE customer_id=?\n        AND COALESCE(TRIM(email),'')<>''", "SELECT * FROM contacts WHERE customer_id=%s\n        AND COALESCE(TRIM(email),'')<>''"),
    'shared_source_table':("SELECT 1 FROM sqlite_master WHERE type='table' AND name='discovery_source_registry'", "SELECT 1 FROM pg_catalog.pg_class WHERE oid=pg_catalog.to_regclass('discovery_source_registry') AND relkind='r'"),
    'shared_source_rows':('SELECT id,source_type,source_name,entry_url,country,provider_type\n        FROM discovery_source_registry WHERE is_enabled=1 AND is_public=1 AND source_only=1\n        ORDER BY priority,id', 'SELECT id,source_type,source_name,entry_url,country,provider_type\n        FROM discovery_source_registry WHERE is_enabled=1 AND is_public=1 AND source_only=1\n        ORDER BY priority NULLS FIRST,id COLLATE "C"'),
    'shared_stored':("SELECT evidence_json FROM change_log WHERE entity='customers' AND entity_id=? AND actor=? AND field=?\n        ORDER BY id DESC LIMIT 1", "SELECT evidence_json FROM change_log WHERE entity='customers' AND entity_id=%s AND actor=%s AND field=%s\n        ORDER BY id DESC LIMIT 1"),
    'post_candidate':('SELECT * FROM prospect_candidates WHERE id=?', 'SELECT * FROM prospect_candidates WHERE id=%s'),
    'post_customer':('SELECT * FROM customers WHERE id=?', 'SELECT * FROM customers WHERE id=%s'),
    'post_close':("UPDATE tasks SET status='closed',processing_state='done',is_send=0,\n          next_worker_at=NULL,done_at=?,updated_at=?,note=COALESCE(note,'')||char(10)||?\n          WHERE id=? AND status='open'", "UPDATE tasks SET status='closed',processing_state='done',is_send=0,\n          next_worker_at=NULL,done_at=%s,updated_at=%s,note=COALESCE(note,'')||chr(10)||%s\n          WHERE id=%s AND status='open'"),
    'post_transition':("UPDATE tasks SET task_type=?,processing_state=?,is_send=0,requires_approval=0,\n          next_worker_at=?,updated_at=?,action=?,note=COALESCE(note,'')||char(10)||?\n          WHERE id=? AND status='open'", "UPDATE tasks SET task_type=%s,processing_state=%s,is_send=0,requires_approval=0,\n          next_worker_at=%s,updated_at=%s,action=%s,note=COALESCE(note,'')||chr(10)||%s\n          WHERE id=%s AND status='open'"),
    'inventory_rows':('SELECT pc.*,dr.created_by AS origin\n      FROM prospect_candidates pc LEFT JOIN discovery_runs dr ON dr.id=pc.discovery_run_id ORDER BY pc.id', 'SELECT pc.*,dr.created_by AS origin\n      FROM prospect_candidates pc LEFT JOIN discovery_runs dr ON dr.id=pc.discovery_run_id ORDER BY pc.id COLLATE "C"'),
    'post_email_outbox':('SELECT * FROM email_outbox WHERE customer_id=? ORDER BY id', 'SELECT * FROM email_outbox WHERE customer_id=%s ORDER BY id COLLATE "C"'),
    'post_whatsapp_outbox':('SELECT * FROM whatsapp_outbox WHERE customer_id=? ORDER BY id', 'SELECT * FROM whatsapp_outbox WHERE customer_id=%s ORDER BY id COLLATE "C"'),
})


QUERIES.update({
    "intake_progress_customer":("SELECT * FROM customers WHERE id=?","SELECT * FROM customers WHERE id=%s"),
    "intake_progress_link":(
        "SELECT * FROM crm_customer_intake WHERE customer_id=? AND status='created_hold' ORDER BY created_at DESC,id DESC LIMIT 1",
        "SELECT * FROM crm_customer_intake WHERE customer_id=%s AND status='created_hold' ORDER BY created_at DESC NULLS LAST,id COLLATE \"C\" DESC LIMIT 1"),
    "intake_progress_job":(
        "SELECT * FROM crm_intake_research_jobs WHERE customer_id=? ORDER BY created_at DESC LIMIT 1",
        "SELECT * FROM crm_intake_research_jobs WHERE customer_id=%s ORDER BY created_at DESC NULLS LAST LIMIT 1"),
    "intake_progress_trial":("SELECT * FROM crm_intake_trial_jobs WHERE customer_id=?","SELECT * FROM crm_intake_trial_jobs WHERE customer_id=%s"),
    "intake_progress_www":(
        "SELECT 1 FROM change_log WHERE entity='crm_intake_research_jobs' AND entity_id=? AND field='official_www_403_recovery' LIMIT 1",
        "SELECT 1 FROM change_log WHERE entity='crm_intake_research_jobs' AND entity_id=%s AND field='official_www_403_recovery' LIMIT 1"),
    "intake_progress_sitemap":(
        "SELECT 1 FROM change_log WHERE entity='crm_intake_research_jobs' AND entity_id=? AND field='official_sitemap_403_recovery' LIMIT 1",
        "SELECT 1 FROM change_log WHERE entity='crm_intake_research_jobs' AND entity_id=%s AND field='official_sitemap_403_recovery' LIMIT 1"),
    "intake_progress_procurement":(
        "SELECT status,attempt_count,next_due_at,last_error FROM crm_procurement_research WHERE customer_id=?",
        "SELECT status,attempt_count,next_due_at,last_error FROM crm_procurement_research WHERE customer_id=%s"),
    "intake_progress_catalog":("SELECT code FROM products WHERE code='AO-264'","SELECT code FROM products WHERE code='AO-264'"),
    "intake_progress_discovery":("SELECT is_active FROM discovery_products WHERE product_code='AO-264'","SELECT is_active FROM discovery_products WHERE product_code='AO-264'"),
    "intake_progress_wechat":(
        "SELECT id,name,wechat,phone FROM contacts WHERE customer_id=? AND wechat IS NOT NULL AND trim(wechat)<>'' AND name IS NOT NULL AND trim(name)<>'' AND is_do_not_send=0 ORDER BY is_primary DESC,id",
        "SELECT id,name,wechat,phone FROM contacts WHERE customer_id=%s AND wechat IS NOT NULL AND trim(wechat)<>'' AND name IS NOT NULL AND trim(name)<>'' AND is_do_not_send=0 ORDER BY is_primary DESC NULLS LAST,id COLLATE \"C\""),
    "intake_progress_contacts":(
        "SELECT name,role,role_class,email,phone,wechat,source,verify_result,email_mx,verified_at,is_do_not_send FROM contacts WHERE customer_id=? ORDER BY id",
        "SELECT name,role,role_class,email,phone,wechat,source,verify_result,email_mx,verified_at,is_do_not_send FROM contacts WHERE customer_id=%s ORDER BY id COLLATE \"C\""),
    "intake_progress_card":(
        "SELECT * FROM crm_card_application_evidence WHERE customer_id=? AND source_kind=? AND source_status='owner_confirmed_card_notes' ORDER BY confirmed_at DESC",
        "SELECT * FROM crm_card_application_evidence WHERE customer_id=%s AND source_kind=%s AND source_status='owner_confirmed_card_notes' ORDER BY confirmed_at DESC NULLS LAST"),
    "intake_progress_provider_error":(
        "SELECT error FROM provider_call_audit WHERE customer_id=? AND task_name='generate_initial_outreach_v1' ORDER BY started_at DESC LIMIT 1",
        "SELECT error FROM provider_call_audit WHERE customer_id=%s AND task_name='generate_initial_outreach_v1' ORDER BY started_at DESC NULLS LAST LIMIT 1"),
    "intake_progress_receipt":(
        "SELECT receipt_id FROM provider_call_audit WHERE customer_id=? AND task_name='generate_initial_outreach_v1' AND receipt_source='deduplicated_no_call' ORDER BY started_at DESC LIMIT 1",
        "SELECT receipt_id FROM provider_call_audit WHERE customer_id=%s AND task_name='generate_initial_outreach_v1' AND receipt_source='deduplicated_no_call' ORDER BY started_at DESC NULLS LAST LIMIT 1"),
})


class _MemCursor:
    def __init__(self, rows):
        self._rows = list(rows)
    def fetchone(self):
        return self._rows[0] if self._rows else None
    def fetchall(self):
        return list(self._rows)
    def __iter__(self):
        return iter(self._rows)


class PromotionRepository(ProspectScoreRepository):
    def __init__(self,conn,*,dialect=None,id_allocator=None):
        from database_access import db_dialect
        actual=db_dialect(conn)
        if dialect is None or (dialect=="sqlite" and actual=="postgresql"):
            dialect=actual
        super().__init__(conn,dialect=dialect)
        self.id_allocator=id_allocator
        self._shadow_table_exists=None
        self._preloaded_shadows=None
        self._preloaded_accepted_id=None
        self._crm_lookup_cache=None

    def preload_promotion_candidates(
        self,
        candidate_ids,
        *,
        include_scores=False,
        include_profiles=False,
        include_shadows=True,
        include_accepted_contacts=True,
    ):
        """Batch-preload read-only promotion/category evaluation tables in O(1) SQL."""
        cids = list(dict.fromkeys(str(c) for c in (candidate_ids or []) if c))
        self.preload_candidates(
            cids,
            include_candidates=True,
            include_scores=include_scores,
            include_quality_scores=True,
            include_profiles=include_profiles,
            include_semantic_verdict=True,
        )
        ph = "%s" if self.index else "?"
        chunk_size = 400
        if include_shadows:
            has_shadow = self.conn.execute(QUERIES["shadow_table"][self.index]).fetchone() is not None
            self._shadow_table_exists = has_shadow
            self._preloaded_shadows = {c: None for c in cids}
            if has_shadow and cids:
                for i in range(0, len(cids), chunk_size):
                    chunk = cids[i : i + chunk_size]
                    marks = ",".join([ph] * len(chunk))
                    for r in self.conn.execute(
                        f"SELECT * FROM prospect_category_fit_shadow WHERE candidate_id IN ({marks})",
                        tuple(chunk),
                    ).fetchall():
                        d = dict(r)
                        self._preloaded_shadows[str(d["candidate_id"])] = d
        if include_accepted_contacts:
            self._preloaded_accepted_id = {c: [] for c in cids}
            if cids:
                order_sql = 'ORDER BY id COLLATE "C"' if self.index else "ORDER BY id"
                for i in range(0, len(cids), chunk_size):
                    chunk = cids[i : i + chunk_size]
                    marks = ",".join([ph] * len(chunk))
                    for r in self.conn.execute(
                        "SELECT * FROM prospect_contacts "
                        f"WHERE candidate_id IN ({marks}) AND verification_status='accepted' "
                        + order_sql,
                        tuple(chunk),
                    ).fetchall():
                        d = dict(r)
                        self._preloaded_accepted_id.setdefault(str(d["candidate_id"]), []).append(d)
        return self

    def preload_crm_lookup(self):
        """Opt-in in-memory index for read-only batch duplicate checks (no write-path use)."""
        if self._crm_lookup_cache is not None:
            return self
        by_domain = {}
        by_norm_name = {}
        domain_rows = []
        alias_rows = []
        for r in self.conn.execute(
            "SELECT id,domain,norm_name,aliases FROM customers"
        ).fetchall():
            d = dict(r)
            cid = d["id"]
            dom = d.get("domain")
            if dom:
                by_domain.setdefault(dom, {"id": cid})
                dom_l = str(dom).lower()
                domain_rows.append((dom_l, {"id": cid, "norm_name": d.get("norm_name"), "aliases": d.get("aliases")}))
            nn = d.get("norm_name")
            if nn:
                by_norm_name.setdefault(nn, {"id": cid})
            al = d.get("aliases")
            if al:
                alias_rows.append({"id": cid, "aliases": al})
        contact_email_rows = []
        by_phone = {}
        for r in self.conn.execute(
            "SELECT c.customer_id,lower(COALESCE(c.email,'')) AS email_l,"
            "COALESCE(c.phone,'') AS phone,COALESCE(c.whatsapp,'') AS whatsapp,"
            "u.norm_name,u.aliases "
            "FROM contacts c JOIN customers u ON u.id=c.customer_id "
            "WHERE (c.email IS NOT NULL AND c.email<>'') "
            "   OR (c.phone IS NOT NULL AND c.phone<>'') "
            "   OR (c.whatsapp IS NOT NULL AND c.whatsapp<>'')"
        ).fetchall():
            d = dict(r)
            if d.get("email_l"):
                contact_email_rows.append((
                    str(d["email_l"]),
                    {"customer_id": d["customer_id"], "norm_name": d.get("norm_name"), "aliases": d.get("aliases")},
                ))
            for ph_val in (d.get("phone"), d.get("whatsapp")):
                if ph_val:
                    by_phone.setdefault(str(ph_val), {"customer_id": d["customer_id"]})
        self._crm_lookup_cache = {
            "by_domain": by_domain,
            "by_norm_name": by_norm_name,
            "domain_rows": domain_rows,
            "alias_rows": alias_rows,
            "contact_email_rows": contact_email_rows,
            "by_phone": by_phone,
        }
        return self

    def idgen(self,table,prefix):
        from db import IdGen
        if not self.index or hasattr(self.conn,"begin_write"):return IdGen(self.conn,table,prefix)
        if self.id_allocator is None:raise ValueError("PostgreSQL ID allocator required")
        return _AllocatedId(self.id_allocator,table,prefix)

    def _lookup(self,key,*args):
        cache = self._crm_lookup_cache
        if cache is not None:
            if key == "crm_domain" and len(args) == 1:
                hit = cache["by_domain"].get(args[0])
                return _MemCursor([hit] if hit else [])
            if key == "crm_name" and len(args) == 1:
                hit = cache["by_norm_name"].get(args[0])
                return _MemCursor([hit] if hit else [])
            if key == "crm_aliases" and not args:
                return _MemCursor(cache["alias_rows"])
            if key == "crm_domain_stem" and len(args) == 1:
                pat = str(args[0] or "").lower()
                if pat.endswith("%"):
                    prefix = pat[:-1]
                    return _MemCursor([row for dom_l, row in cache["domain_rows"] if dom_l.startswith(prefix)])
            if key == "crm_contact_stem" and len(args) == 1:
                pat = str(args[0] or "").lower()
                if pat.startswith("%") and pat.endswith("%"):
                    needle = pat[1:-1]
                    return _MemCursor([row for email_l, row in cache["contact_email_rows"] if needle in email_l])
            if key == "crm_email_domain" and len(args) == 1:
                pat = str(args[0] or "").lower()
                if pat.startswith("%"):
                    suffix = pat[1:]
                    for email_l, row in cache["contact_email_rows"]:
                        if email_l.endswith(suffix):
                            return _MemCursor([{"customer_id": row["customer_id"]}])
                    return _MemCursor([])
            if key == "crm_phone" and len(args) == 2:
                hit = cache["by_phone"].get(str(args[0] or "")) or cache["by_phone"].get(str(args[1] or ""))
                return _MemCursor([hit] if hit else [])
        return self.conn.execute(QUERIES[key][self.index],args)

    def _query(self,key,*args):
        if key in QUERIES:return self._lookup(key,*args)
        return super()._query(key,*args)

    def rows(self,key,*args):
        if key == "category_pages" and len(args) == 1 and self._preloaded_original_pages is not None:
            cid = str(args[0])
            if cid in self._preloaded_original_pages:
                return [
                    r for r in self._preloaded_original_pages[cid]
                    if r.get("evidence_type") == "website_page"
                ]
        if key == "accepted_id" and len(args) == 1 and self._preloaded_accepted_id is not None:
            cid = str(args[0])
            if cid in self._preloaded_accepted_id:
                return list(self._preloaded_accepted_id[cid])
        return super().rows(key,*args)

    def row(self,key,*args):
        if key == "shadow_table" and not args and self._shadow_table_exists is not None:
            return {"1": 1} if self._shadow_table_exists else None
        if key == "shadow" and len(args) == 1 and self._preloaded_shadows is not None:
            cid = str(args[0])
            if cid in self._preloaded_shadows:
                return self._preloaded_shadows[cid]
        if key == "quality_grade" and len(args) == 1 and self._preloaded_quality_scores is not None:
            cid = str(args[0])
            if cid in self._preloaded_quality_scores:
                q = self._preloaded_quality_scores[cid]
                return {"grade": q.get("grade")} if q else None
        return super().row(key,*args)

    def provider_audit_rows(self,since,task_name=None):
        fields={r[1] for r in self.rows("provider_audit_fields")}
        if not fields:return []
        # Fixed projection, supports original historical rows without receipt columns.
        columns=("id","customer_id","task_name","status","provider_mode","model",
                 "started_at","finished_at","error","receipt_source","receipt_id")
        projection=",".join(c if c in fields else "NULL AS "+c for c in columns)
        marker="%s" if self.index else "?"
        sql="SELECT "+projection+" FROM provider_call_audit WHERE started_at>="+marker
        args=[since]
        if task_name:
            sql+=" AND task_name="+marker
            args.append(task_name)
        sql+=(' ORDER BY started_at DESC NULLS LAST,id COLLATE "C" DESC' if self.index
              else " ORDER BY started_at DESC,id DESC")
        return [dict(zip(columns,r)) for r in self.conn.execute(sql,args)]

    def available(self,table):
        if table!="crm_customer_intake":raise ValueError("Unknown contact source table")
        return self.row("post_link_table",table) is not None

    def card_rows(self,cid):
        from approval_evidence_repository import CARD_ROWS
        sql,args=CARD_ROWS.bind({"cid":cid},dialect="postgresql" if self.index else "sqlite")
        return self.conn.execute(sql,args).fetchall()

    def card_receipt(self,cid,actor,reason,source):
        from approval_evidence_repository import CARD_RECEIPT
        sql,args=CARD_RECEIPT.bind(dict(cid=cid,actor=actor,reason=reason,source=source),dialect="postgresql" if self.index else "sqlite")
        return self.conn.execute(sql,args).fetchone()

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
        import database_access as DB_ACCESS
        if not DB_ACCESS.table_exists(self.conn,"events_fts"):
            return len(ids)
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
