"""Fixed database statements for existing QEV cache and audit operations."""

QUERIES={
    'verification':('SELECT * FROM crm_qev_verifications WHERE email=?', "SELECT * FROM crm_qev_verifications WHERE translate(email,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz')=translate(%s,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz')"),
    'attempts':('SELECT a.result,a.reason,a.requested_at,a.status_code,\n        e.provider_verdict,e.technical_error,e.completed_at FROM crm_qev_api_audit a\n        LEFT JOIN crm_qev_api_evidence e ON e.audit_id=a.id WHERE a.email=? ORDER BY a.id', 'SELECT a.result,a.reason,a.requested_at,a.status_code,\n        e.provider_verdict,e.technical_error,e.completed_at FROM crm_qev_api_audit a\n        LEFT JOIN crm_qev_api_evidence e ON e.audit_id=a.id WHERE a.email=%s ORDER BY a.id'),
    'pause':("SELECT a.requested_at,e.completed_at FROM crm_qev_api_audit a\n            LEFT JOIN crm_qev_api_evidence e ON e.audit_id=a.id\n            WHERE a.result='retry' AND a.reason=? ORDER BY a.id DESC LIMIT 1", "SELECT a.requested_at,e.completed_at FROM crm_qev_api_audit a\n            LEFT JOIN crm_qev_api_evidence e ON e.audit_id=a.id\n            WHERE a.result='retry' AND a.reason=%s ORDER BY a.id DESC LIMIT 1"),
    'tables':("SELECT name FROM sqlite_master WHERE type='table'", "SELECT c.relname FROM pg_catalog.pg_class c WHERE c.relkind='r' AND pg_catalog.pg_table_is_visible(c.oid)"),
    'active_contact':("SELECT 1 FROM contacts co JOIN customers c ON c.id=co.customer_id\n        WHERE lower(trim(co.email))=? AND COALESCE(co.is_do_not_send,0)=0\n        AND COALESCE(co.verify_result,'') NOT IN ('退信','封禁','无MX','语法非法') AND COALESCE(c.merged_into,'')=''\n        AND COALESCE(c.excluded,0)=0 LIMIT 1", "SELECT 1 FROM contacts co JOIN customers c ON c.id=co.customer_id\n        WHERE lower(trim(co.email))=%s AND COALESCE(co.is_do_not_send,0)=0\n        AND COALESCE(co.verify_result,'') NOT IN ('退信','封禁','无MX','语法非法') AND COALESCE(c.merged_into,'')=''\n        AND COALESCE(c.excluded,0)=0 LIMIT 1"),
    'intake_contact':("SELECT 1 FROM crm_intake_trial_jobs j JOIN contacts co ON co.id=j.contact_id\n            JOIN customers c ON c.id=j.customer_id AND c.id=co.customer_id\n            WHERE lower(trim(co.email))=? AND COALESCE(co.is_do_not_send,0)=0\n            AND COALESCE(co.verify_result,'') NOT IN ('退信','封禁','无MX','语法非法')\n            AND c.exclude_reason=? AND COALESCE(c.merged_into,'')='' AND j.outbox_id IS NULL\n            AND (j.stage IN ('qev_wait','qev_evidence_review') OR (j.stage IN ('needs_human','retry') AND j.last_error LIKE 'copy_generation:qev_%')) LIMIT 1", "SELECT 1 FROM crm_intake_trial_jobs j JOIN contacts co ON co.id=j.contact_id\n            JOIN customers c ON c.id=j.customer_id AND c.id=co.customer_id\n            WHERE lower(trim(co.email))=%s AND COALESCE(co.is_do_not_send,0)=0\n            AND COALESCE(co.verify_result,'') NOT IN ('退信','封禁','无MX','语法非法')\n            AND c.exclude_reason=%s AND COALESCE(c.merged_into,'')='' AND j.outbox_id IS NULL\n            AND (j.stage IN ('qev_wait','qev_evidence_review') OR (j.stage IN ('needs_human','retry') AND j.last_error LIKE 'copy_generation:qev_%%')) LIMIT 1"),
    'mx_cache':('SELECT mx_status,record_count FROM crm_qev_mx_domains\n           WHERE domain=? AND valid_until>?', "SELECT mx_status,record_count FROM crm_qev_mx_domains\n           WHERE translate(domain,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz')=translate(%s,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz') AND valid_until>%s"),
    'mx_save':('INSERT INTO crm_qev_mx_domains\n            (domain,mx_status,record_count,checked_at,valid_until)\n            VALUES(?,?,?,?,?)\n            ON CONFLICT(domain) DO UPDATE SET\n              mx_status=excluded.mx_status,\n              record_count=excluded.record_count,\n              checked_at=excluded.checked_at,\n              valid_until=excluded.valid_until', 'INSERT INTO crm_qev_mx_domains\n            (domain,mx_status,record_count,checked_at,valid_until)\n            VALUES(%s,%s,%s,%s,%s)\n            ON CONFLICT((translate(domain,\'ABCDEFGHIJKLMNOPQRSTUVWXYZ\',\'abcdefghijklmnopqrstuvwxyz\'))) DO UPDATE SET\n              mx_status=excluded.mx_status,\n              record_count=excluded.record_count,\n              checked_at=excluded.checked_at,\n              valid_until=excluded.valid_until\n            WHERE crm_qev_mx_domains.checked_at<=excluded.checked_at'),
    'mx_audit':('INSERT INTO crm_qev_mx_audit\n        (email,domain,checked_at,mx_status,source,provider_skipped)\n        VALUES(?,?,?,?,?,?)', 'INSERT INTO crm_qev_mx_audit\n        (email,domain,checked_at,mx_status,source,provider_skipped)\n        VALUES(%s,%s,%s,%s,%s,%s)'),
    'attempt_evidence':('SELECT provider_verdict,safe_to_send,accept_all,\n            role_email,disposable,provider_reason,technical_error,completed_at\n            FROM crm_qev_api_evidence WHERE audit_id=?', 'SELECT provider_verdict,safe_to_send,accept_all,\n            role_email,disposable,provider_reason,technical_error,completed_at\n            FROM crm_qev_api_evidence WHERE audit_id=%s'),
}

QUERIES.update({
    'due':("SELECT * FROM crm_qev_verifications\n                   WHERE ((status IN ('queued','retry','mx_retry')\n                             AND (next_due_at IS NULL OR next_due_at<=?))\n                          OR (status='mx_checking' AND updated_at<=?))\n                   AND (verdict IS NULL OR verdict NOT IN ('valid','invalid','unknown'))\n                    ORDER BY updated_at,email", 'SELECT * FROM crm_qev_verifications\n                   WHERE ((status IN (\'queued\',\'retry\',\'mx_retry\')\n                             AND (next_due_at IS NULL OR next_due_at<=%s))\n                          OR (status=\'mx_checking\' AND updated_at<=%s))\n                   AND (verdict IS NULL OR verdict NOT IN (\'valid\',\'invalid\',\'unknown\'))\n                    ORDER BY updated_at NULLS FIRST,translate(email,\'ABCDEFGHIJKLMNOPQRSTUVWXYZ\',\'abcdefghijklmnopqrstuvwxyz\') COLLATE "C"'),
    'due_target':("SELECT * FROM crm_qev_verifications\n                   WHERE ((status IN ('queued','retry','mx_retry')\n                             AND (next_due_at IS NULL OR next_due_at<=?))\n                          OR (status='mx_checking' AND updated_at<=?))\n                   AND (verdict IS NULL OR verdict NOT IN ('valid','invalid','unknown'))\n                    AND email=? ORDER BY updated_at,email", 'SELECT * FROM crm_qev_verifications\n                   WHERE ((status IN (\'queued\',\'retry\',\'mx_retry\')\n                             AND (next_due_at IS NULL OR next_due_at<=%s))\n                          OR (status=\'mx_checking\' AND updated_at<=%s))\n                   AND (verdict IS NULL OR verdict NOT IN (\'valid\',\'invalid\',\'unknown\'))\n                    AND translate(email,\'ABCDEFGHIJKLMNOPQRSTUVWXYZ\',\'abcdefghijklmnopqrstuvwxyz\')=translate(%s,\'ABCDEFGHIJKLMNOPQRSTUVWXYZ\',\'abcdefghijklmnopqrstuvwxyz\') ORDER BY updated_at NULLS FIRST,translate(email,\'ABCDEFGHIJKLMNOPQRSTUVWXYZ\',\'abcdefghijklmnopqrstuvwxyz\') COLLATE "C"'),
    'mx_claim':("UPDATE crm_qev_verifications SET status='mx_checking',updated_at=? WHERE email=?", "UPDATE crm_qev_verifications SET status='mx_checking',updated_at=%s WHERE translate(email,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz')=translate(%s,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz')"),
    'mx_result':("UPDATE crm_qev_verifications\n                    SET status=?,verdict=NULL,reason=?,safe_to_send=NULL,\n                        accept_all=NULL,role_email=NULL,disposable=NULL,\n                        suggestion=NULL,checked_at=?,valid_until=?,\n                        next_due_at=?,last_error=NULL,updated_at=?\n                    WHERE email=? AND status='mx_checking'", "UPDATE crm_qev_verifications\n                    SET status=%s,verdict=NULL,reason=%s,safe_to_send=NULL,\n                        accept_all=NULL,role_email=NULL,disposable=NULL,\n                        suggestion=NULL,checked_at=%s,valid_until=%s,\n                        next_due_at=%s,last_error=NULL,updated_at=%s\n                    WHERE translate(email,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz')=translate(%s,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz') AND status='mx_checking'"),
    'pause_queue':("UPDATE crm_qev_verifications SET status='queued',next_due_at=?,updated_at=? WHERE email=?", "UPDATE crm_qev_verifications SET status='queued',next_due_at=%s,updated_at=%s WHERE translate(email,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz')=translate(%s,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz')"),
    'daily_used':('SELECT count(*) FROM crm_qev_api_audit WHERE requested_at>=?', 'SELECT count(*) FROM crm_qev_api_audit WHERE requested_at>=%s'),
    'budget_queue':("UPDATE crm_qev_verifications\n                    SET status='queued',next_due_at=?,updated_at=?\n                    WHERE email=? AND status='mx_checking'", "UPDATE crm_qev_verifications\n                    SET status='queued',next_due_at=%s,updated_at=%s\n                    WHERE translate(email,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz')=translate(%s,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz') AND status='mx_checking'"),
    'api_claim':("UPDATE crm_qev_verifications SET status='verifying',attempts=attempts+1,updated_at=? WHERE email=? AND status='mx_checking'", "UPDATE crm_qev_verifications SET status='verifying',attempts=attempts+1,updated_at=%s WHERE translate(email,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz')=translate(%s,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz') AND status='mx_checking'"),
    'api_reserve':("INSERT INTO crm_qev_api_audit\n                (email,requested_at,result) VALUES (?,?,'in_flight')", "INSERT INTO crm_qev_api_audit\n                (email,requested_at,result) VALUES (%s,%s,'in_flight') RETURNING id"),
    'last_id':('SELECT last_insert_rowid()', 'SELECT NULL WHERE false'),
    'api_result':("UPDATE crm_qev_verifications\n                SET status=?,verdict=?,reason=?,safe_to_send=?,accept_all=?,\n                    role_email=?,disposable=?,suggestion=?,checked_at=?,\n                    valid_until=?,next_due_at=?,last_error=?,updated_at=?\n                WHERE email=? AND status='verifying'", "UPDATE crm_qev_verifications\n                SET status=%s,verdict=%s,reason=%s,safe_to_send=%s,accept_all=%s,\n                    role_email=%s,disposable=%s,suggestion=%s,checked_at=%s,\n                    valid_until=%s,next_due_at=%s,last_error=%s,updated_at=%s\n                WHERE translate(email,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz')=translate(%s,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz') AND status='verifying'"),
    'audit_result':('UPDATE crm_qev_api_audit SET result=?,reason=?,status_code=? WHERE id=?', 'UPDATE crm_qev_api_audit SET result=%s,reason=%s,status_code=%s WHERE id=%s'),
    'api_evidence':('INSERT INTO crm_qev_api_evidence\n                (audit_id,provider_verdict,safe_to_send,accept_all,role_email,disposable,\n                 provider_reason,technical_error,completed_at) VALUES (?,?,?,?,?,?,?,?,?)', 'INSERT INTO crm_qev_api_evidence\n                (audit_id,provider_verdict,safe_to_send,accept_all,role_email,disposable,\n                 provider_reason,technical_error,completed_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)'),
})

QUERIES.update({
    'stats_counts':('SELECT status,count(*) AS n FROM crm_qev_verifications GROUP BY status', 'SELECT status,count(*) AS n FROM crm_qev_verifications GROUP BY status'),
    'stats_calls':('SELECT count(*) FROM crm_qev_api_audit WHERE requested_at>=? AND requested_at<?', 'SELECT count(*) FROM crm_qev_api_audit WHERE requested_at>=%s AND requested_at<%s'),
    'stats_mx':('SELECT count(*) FROM crm_qev_mx_audit\n        WHERE checked_at>=? AND provider_skipped=1', 'SELECT count(*) FROM crm_qev_mx_audit\n        WHERE checked_at>=%s AND provider_skipped=1'),
    'stats_results':('SELECT a.*,e.provider_verdict,e.safe_to_send AS raw_safe,\n        e.accept_all AS raw_catchall,e.disposable AS raw_disposable,e.technical_error,\n        e.audit_id AS evidence_id,v.verdict AS cached_verdict,v.safe_to_send AS cached_safe,\n        v.accept_all AS cached_catchall,v.disposable AS cached_disposable,v.status AS cached_status,\n        (SELECT count(*) FROM crm_qev_api_audit b WHERE b.email=a.email) AS attempts\n        FROM crm_qev_api_audit a LEFT JOIN crm_qev_api_evidence e ON e.audit_id=a.id\n        LEFT JOIN crm_qev_verifications v ON v.email=a.email\n        WHERE a.requested_at>=? AND a.requested_at<?', "SELECT a.*,e.provider_verdict,e.safe_to_send AS raw_safe,\n        e.accept_all AS raw_catchall,e.disposable AS raw_disposable,e.technical_error,\n        e.audit_id AS evidence_id,v.verdict AS cached_verdict,v.safe_to_send AS cached_safe,\n        v.accept_all AS cached_catchall,v.disposable AS cached_disposable,v.status AS cached_status,\n        (SELECT count(*) FROM crm_qev_api_audit b WHERE b.email=a.email) AS attempts\n        FROM crm_qev_api_audit a LEFT JOIN crm_qev_api_evidence e ON e.audit_id=a.id\n        LEFT JOIN crm_qev_verifications v ON translate(v.email,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz')=translate(a.email,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz')\n        WHERE a.requested_at>=%s AND a.requested_at<%s"),
    'badge_tables':("SELECT name FROM sqlite_master WHERE type='table'\n           AND name IN ('crm_qev_verifications','crm_qev_api_audit',\n                        'crm_qev_mx_audit')", "SELECT c.relname FROM pg_catalog.pg_class c WHERE c.relkind='r' AND pg_catalog.pg_table_is_visible(c.oid) AND c.relname IN ('crm_qev_verifications','crm_qev_api_audit','crm_qev_mx_audit')"),
    'badge_row':('SELECT status,verdict,reason,safe_to_send,accept_all,\n                          role_email,disposable,suggestion,checked_at,\n                          valid_until,next_due_at,attempts,last_error,\n                          updated_at\n                   FROM crm_qev_verifications WHERE email=?', "SELECT status,verdict,reason,safe_to_send,accept_all,\n                          role_email,disposable,suggestion,checked_at,\n                          valid_until,next_due_at,attempts,last_error,\n                          updated_at\n                   FROM crm_qev_verifications WHERE translate(email,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz')=translate(%s,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz')"),
    'badge_api':('SELECT id,requested_at,result,reason,status_code,\n                                  charged_candidate\n                           FROM crm_qev_api_audit\n                           WHERE email=?\n                           ORDER BY id DESC LIMIT ?', 'SELECT id,requested_at,result,reason,status_code,\n                                  charged_candidate\n                           FROM crm_qev_api_audit\n                           WHERE email=%s\n                           ORDER BY id DESC LIMIT %s'),
    'badge_mx':('SELECT checked_at,mx_status,source,provider_skipped\n                           FROM crm_qev_mx_audit\n                           WHERE email=? ORDER BY id DESC LIMIT ?', 'SELECT checked_at,mx_status,source,provider_skipped\n                           FROM crm_qev_mx_audit\n                           WHERE email=%s ORDER BY id DESC LIMIT %s'),
    'seed_tables':("SELECT name FROM sqlite_master WHERE type='table' AND name IN ('customers','email_outbox')", "SELECT c.relname FROM pg_catalog.pg_class c WHERE c.relkind='r' AND pg_catalog.pg_table_is_visible(c.oid) AND c.relname IN ('customers','email_outbox')"),
    'seed_addresses':("SELECT DISTINCT lower(trim(e.to_addr)) AS recipient\n           FROM email_outbox e\n           JOIN customers c ON c.id=e.customer_id\n           WHERE e.status IN ('draft','awaiting_approval','approved','scheduled')\n             AND e.sent_at IS NULL\n             AND e.review_held_at IS NULL\n             AND c.excluded=0 AND c.merged_into IS NULL\n             AND e.to_addr IS NOT NULL\n             AND NOT EXISTS (SELECT 1 FROM crm_qev_api_audit a WHERE a.email=lower(trim(e.to_addr)))\n             AND NOT EXISTS (SELECT 1 FROM crm_qev_verifications v WHERE v.email=lower(trim(e.to_addr)))\n           ORDER BY CASE WHEN e.status='scheduled' THEN 0 ELSE 1 END,e.send_at_beijing,e.updated_at DESC LIMIT ?", 'SELECT recipient FROM (SELECT DISTINCT ON (recipient) * FROM (SELECT translate(trim(e.to_addr),\'ABCDEFGHIJKLMNOPQRSTUVWXYZ\',\'abcdefghijklmnopqrstuvwxyz\') AS recipient, CASE WHEN e.status=\'scheduled\' THEN 0 ELSE 1 END AS priority,e.send_at_beijing,e.updated_at,e.id\n           FROM email_outbox e\n           JOIN customers c ON c.id=e.customer_id\n           WHERE e.status IN (\'draft\',\'awaiting_approval\',\'approved\',\'scheduled\')\n             AND e.sent_at IS NULL\n             AND e.review_held_at IS NULL\n             AND c.excluded=0 AND c.merged_into IS NULL\n             AND e.to_addr IS NOT NULL\n             AND NOT EXISTS (SELECT 1 FROM crm_qev_api_audit a WHERE a.email=translate(trim(e.to_addr),\'ABCDEFGHIJKLMNOPQRSTUVWXYZ\',\'abcdefghijklmnopqrstuvwxyz\'))\n             AND NOT EXISTS (SELECT 1 FROM crm_qev_verifications v WHERE translate(v.email,\'ABCDEFGHIJKLMNOPQRSTUVWXYZ\',\'abcdefghijklmnopqrstuvwxyz\')=translate(trim(e.to_addr),\'ABCDEFGHIJKLMNOPQRSTUVWXYZ\',\'abcdefghijklmnopqrstuvwxyz\'))\n           ) eligible ORDER BY recipient,priority,send_at_beijing NULLS FIRST,updated_at DESC NULLS LAST,id COLLATE "C") dedup ORDER BY priority,send_at_beijing NULLS FIRST,updated_at DESC NULLS LAST,id COLLATE "C" LIMIT %s'),
    'seed_before':('SELECT status FROM crm_qev_verifications WHERE email=?', "SELECT status FROM crm_qev_verifications WHERE translate(email,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz')=translate(%s,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz')"),
})

QUERIES.update({
    'delivery_outcomes':('SELECT e.id,e.to_addr,e.sent_at,e.delivery_status,e.last_bounce_at,\n        CASE WHEN p.audit_id IS NOT NULL THEN p.provider_verdict\n             WHEN (SELECT count(*) FROM crm_qev_api_audit a WHERE a.email=v.email)=1\n                  AND v.checked_at<=e.sent_at AND a.result=v.status THEN v.verdict\n             ELSE NULL END verdict\n        FROM email_outbox e JOIN crm_qev_verifications v ON lower(trim(e.to_addr))=v.email\n        JOIN crm_qev_api_audit a ON a.id=(SELECT b.id FROM crm_qev_api_audit b\n            LEFT JOIN crm_qev_api_evidence p2 ON p2.audit_id=b.id\n            WHERE b.email=v.email AND b.requested_at<=e.sent_at\n              AND (p2.completed_at IS NULL OR p2.completed_at<=e.sent_at)\n            ORDER BY b.requested_at DESC,b.id DESC LIMIT 1)\n        LEFT JOIN crm_qev_api_evidence p ON p.audit_id=a.id\n        WHERE e.sent_at IS NOT NULL', "SELECT e.id,e.to_addr,e.sent_at,e.delivery_status,e.last_bounce_at,\n        CASE WHEN p.audit_id IS NOT NULL THEN p.provider_verdict\n             WHEN (SELECT count(*) FROM crm_qev_api_audit a WHERE a.email=v.email)=1\n                  AND v.checked_at<=e.sent_at AND a.result=v.status THEN v.verdict\n             ELSE NULL END verdict\n        FROM email_outbox e JOIN crm_qev_verifications v ON translate(trim(e.to_addr),'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz')=translate(v.email,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz')\n        JOIN crm_qev_api_audit a ON a.id=(SELECT b.id FROM crm_qev_api_audit b\n            LEFT JOIN crm_qev_api_evidence p2 ON p2.audit_id=b.id\n            WHERE b.email=v.email AND b.requested_at<=e.sent_at\n              AND (p2.completed_at IS NULL OR p2.completed_at<=e.sent_at)\n            ORDER BY b.requested_at DESC NULLS LAST,b.id DESC LIMIT 1)\n        LEFT JOIN crm_qev_api_evidence p ON p.audit_id=a.id\n        WHERE e.sent_at IS NOT NULL"),
    'delivery_temporary':('SELECT status_code FROM email_temporary_delivery_failures WHERE outbox_id=? AND recipient=lower(trim(?)) ORDER BY occurred_at DESC LIMIT 1', 'SELECT status_code FROM email_temporary_delivery_failures WHERE outbox_id=%s AND recipient=lower(trim(%s)) ORDER BY occurred_at DESC NULLS LAST LIMIT 1'),
    'delivery_permanent':("SELECT status_code,diagnostic,action FROM email_bounces WHERE outbox_id=? AND lower(trim(recipient))=lower(trim(?)) AND match_status='applied' ORDER BY bounced_at DESC LIMIT 1", "SELECT status_code,diagnostic,action FROM email_bounces WHERE outbox_id=%s AND lower(trim(recipient))=lower(trim(%s)) AND match_status='applied' ORDER BY bounced_at DESC NULLS LAST LIMIT 1"),
})

QUERIES.update({
    'notice_get':('SELECT * FROM crm_notifications WHERE dedupe_key=?', 'SELECT * FROM crm_notifications WHERE dedupe_key=%s'),
    'notice_suppress':('UPDATE crm_notifications\n                   SET is_resolved=1,resolved_at=?,updated_at=?\n                   WHERE dedupe_key=?', 'UPDATE crm_notifications\n                   SET is_resolved=1,resolved_at=%s,updated_at=%s\n                   WHERE dedupe_key=%s'),
    'notice_update':('UPDATE crm_notifications\n               SET kind=?, severity=?, title=?, body=?,\n                   customer_id=COALESCE(?, customer_id),\n                   outbox_id=COALESCE(?, outbox_id),\n                   bounce_id=COALESCE(?, bounce_id),\n                   is_read=0, read_at=NULL,\n                   is_resolved=0, resolved_at=NULL,\n                   occurrence_count=occurrence_count+1,\n                   last_occurred_at=?, updated_at=?\n               WHERE dedupe_key=?', 'UPDATE crm_notifications\n               SET kind=%s, severity=%s, title=%s, body=%s,\n                   customer_id=COALESCE(%s, customer_id),\n                   outbox_id=COALESCE(%s, outbox_id),\n                   bounce_id=COALESCE(%s, bounce_id),\n                   is_read=0, read_at=NULL,\n                   is_resolved=0, resolved_at=NULL,\n                   occurrence_count=occurrence_count+1,\n                   last_occurred_at=%s, updated_at=%s\n               WHERE dedupe_key=%s'),
    'notice_insert':('INSERT INTO crm_notifications\n               (id,kind,severity,title,body,customer_id,outbox_id,bounce_id,dedupe_key,\n                is_read,read_at,is_resolved,resolved_at,occurrence_count,\n                last_occurred_at,created_at,updated_at)\n               VALUES (?,?,?,?,?,?,?,?,?,0,NULL,0,NULL,1,?,?,?)', 'INSERT INTO crm_notifications\n               (id,kind,severity,title,body,customer_id,outbox_id,bounce_id,dedupe_key,\n                is_read,read_at,is_resolved,resolved_at,occurrence_count,\n                last_occurred_at,created_at,updated_at)\n               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,0,NULL,0,NULL,1,%s,%s,%s)'),
    'notice_resolve':('UPDATE crm_notifications\n           SET is_resolved=1, resolved_at=?, updated_at=?\n           WHERE dedupe_key=? AND is_resolved=0', 'UPDATE crm_notifications\n           SET is_resolved=1, resolved_at=%s, updated_at=%s\n           WHERE dedupe_key=%s AND is_resolved=0'),
    'recovery_event':("INSERT INTO crm_contact_recovery_events\n           (recovery_id,happened_at,old_state,new_state,reason,\n            selected_contact_id,new_email_id,actor)\n           VALUES(?,?,?,?,?,?,?,'qev_contact_recovery_worker')", "INSERT INTO crm_contact_recovery_events\n           (recovery_id,happened_at,old_state,new_state,reason,\n            selected_contact_id,new_email_id,actor)\n           VALUES(%s,%s,%s,%s,%s,%s,%s,'qev_contact_recovery_worker')"),
    'recovery_matches':("SELECT v.email,v.checked_at,v.reason,c.id contact_id,\n                  c.customer_id,cu.owner_user_id,cu.excluded,\n                  cu.merged_into\n           FROM crm_qev_verifications v\n           JOIN contacts c ON lower(trim(c.email))=v.email\n           JOIN customers cu ON cu.id=c.customer_id\n           WHERE v.status='blocked' AND v.verdict='invalid'\n             AND cu.owner_user_id IS NOT NULL\n           ORDER BY v.checked_at DESC,c.id LIMIT ?", 'SELECT v.email,v.checked_at,v.reason,c.id contact_id,\n                  c.customer_id,cu.owner_user_id,cu.excluded,\n                  cu.merged_into\n           FROM crm_qev_verifications v\n           JOIN contacts c ON translate(trim(c.email),\'ABCDEFGHIJKLMNOPQRSTUVWXYZ\',\'abcdefghijklmnopqrstuvwxyz\')=translate(v.email,\'ABCDEFGHIJKLMNOPQRSTUVWXYZ\',\'abcdefghijklmnopqrstuvwxyz\')\n           JOIN customers cu ON cu.id=c.customer_id\n           WHERE v.status=\'blocked\' AND v.verdict=\'invalid\'\n             AND cu.owner_user_id IS NOT NULL\n           ORDER BY v.checked_at DESC NULLS LAST,c.id COLLATE "C" LIMIT %s'),
    'recovery_existing':('SELECT id FROM crm_contact_recovery_jobs\n               WHERE customer_id=? AND failed_email=?', "SELECT id FROM crm_contact_recovery_jobs\n               WHERE customer_id=%s AND translate(failed_email,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz')=translate(%s,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz')"),
    'recovery_insert':('INSERT OR IGNORE INTO crm_contact_recovery_jobs(\n                customer_id,owner_user_id,failed_contact_id,failed_email,\n                verification_at,verification_reason,state,last_reason,\n                next_worker_at,created_at,updated_at)\n               VALUES(?,?,?,?,?,?,?,?,?,?,?)', 'INSERT INTO crm_contact_recovery_jobs(\n                customer_id,owner_user_id,failed_contact_id,failed_email,\n                verification_at,verification_reason,state,last_reason,\n                next_worker_at,created_at,updated_at)\n               VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(customer_id,(translate(failed_email,\'ABCDEFGHIJKLMNOPQRSTUVWXYZ\',\'abcdefghijklmnopqrstuvwxyz\'))) DO NOTHING RETURNING id'),
    'recovery_last_id':('SELECT last_insert_rowid()', 'SELECT NULL WHERE false'),
    'recovery_hard_bounce':("SELECT 1 FROM email_bounces\n           WHERE lower(trim(recipient))=? AND\n              (status_code='5.1.1' OR\n               lower(coalesce(diagnostic,'')) LIKE '%user unknown%' OR\n               lower(coalesce(diagnostic,'')) LIKE '%does not exist%')\n           LIMIT 1", "SELECT 1 FROM email_bounces\n           WHERE lower(trim(recipient))=%s AND\n              (status_code='5.1.1' OR\n               lower(coalesce(diagnostic,'')) LIKE '%%user unknown%%' OR\n               lower(coalesce(diagnostic,'')) LIKE '%%does not exist%%')\n           LIMIT 1"),
    'recovery_research_state':('SELECT status,attempt_count,next_due_at,updated_at\n           FROM crm_procurement_research WHERE customer_id=?', 'SELECT status,attempt_count,next_due_at,updated_at\n           FROM crm_procurement_research WHERE customer_id=%s'),
    'recovery_table':("SELECT 1 FROM sqlite_master\n             WHERE type='table' AND name='crm_contact_recovery_jobs'", "SELECT 1 FROM pg_catalog.pg_class WHERE oid=pg_catalog.to_regclass('crm_contact_recovery_jobs') AND relkind='r'"),
    'recovery_snapshot':('SELECT id,customer_id,owner_user_id,failed_contact_id,\n                      failed_email,verification_at,verification_reason,state,\n                      selected_contact_id,new_email_id,research_calls,\n                      candidates_checked,draft_attempts,last_draft_date,\n                      next_worker_at,last_reason,\n                      created_at,updated_at\n               FROM crm_contact_recovery_jobs WHERE customer_id=?\n               ORDER BY id DESC LIMIT 10', 'SELECT id,customer_id,owner_user_id,failed_contact_id,\n                      failed_email,verification_at,verification_reason,state,\n                      selected_contact_id,new_email_id,research_calls,\n                      candidates_checked,draft_attempts,last_draft_date,\n                      next_worker_at,last_reason,\n                      created_at,updated_at\n               FROM crm_contact_recovery_jobs WHERE customer_id=%s\n               ORDER BY id DESC LIMIT 10'),
    'recovery_history':('SELECT happened_at,old_state,new_state,reason,\n                      selected_contact_id,new_email_id,actor\n               FROM crm_contact_recovery_events WHERE recovery_id=?\n               ORDER BY id DESC LIMIT ?', 'SELECT happened_at,old_state,new_state,reason,\n                      selected_contact_id,new_email_id,actor\n               FROM crm_contact_recovery_events WHERE recovery_id=%s\n               ORDER BY id DESC LIMIT %s'),
})


QUERIES.update({
    "recovery_candidates":(
        """SELECT * FROM contacts WHERE customer_id=? AND
               coalesce(is_do_not_send,0)=0 AND email IS NOT NULL
               AND trim(email)<>''""",
        """SELECT id,customer_id,name,role,role_class,email,email_type,is_do_not_send,source,verified_at,email_mx,verify_result,verify_note,notes FROM contacts WHERE customer_id=%s AND
               coalesce(is_do_not_send,0)=0 AND email IS NOT NULL
               AND trim(email)<>''"""),
    "recovery_existing_thread":(
        """SELECT 1 FROM email_outbox
               WHERE customer_id=? AND lower(trim(to_addr))=?
                 AND status IN ('draft','awaiting_approval','approved',
                                'scheduled','sending','sent',
                                'sent_archive_failed','delivery_unconfirmed')
               LIMIT 1""",
        """SELECT 1 FROM email_outbox
               WHERE customer_id=%s AND lower(trim(to_addr))=%s
                 AND status IN ('draft','awaiting_approval','approved',
                                'scheduled','sending','sent',
                                'sent_archive_failed','delivery_unconfirmed')
               LIMIT 1"""),
    "recovery_candidate_verdict":(
        "SELECT status,verdict FROM crm_qev_verifications WHERE email=?",
        "SELECT status,verdict FROM crm_qev_verifications WHERE translate(email,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz')=translate(%s,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz')"),
})


QUERIES.update({
    "recovery_queue_baseline":(
        "UPDATE crm_contact_recovery_jobs SET research_attempts_at_start=? WHERE id=?",
        "UPDATE crm_contact_recovery_jobs SET research_attempts_at_start=%s WHERE id=%s"),
    "recovery_queue_customer":(
        "SELECT domain,excluded,merged_into FROM customers WHERE id=?",
        "SELECT domain,excluded,merged_into FROM customers WHERE id=%s"),
    "recovery_queue_new":(
        """INSERT INTO crm_procurement_research(customer_id,version,status,attempt_count,next_due_at,created_at,updated_at)
           VALUES(?,?,'deferred',0,?,?,?)""",
        """INSERT INTO crm_procurement_research(customer_id,version,status,attempt_count,next_due_at,created_at,updated_at)
           VALUES(%s,%s,'deferred',0,%s,%s,%s)"""),
    "recovery_queue_existing":(
        """UPDATE crm_procurement_research SET version=?,status='deferred',next_due_at=?,updated_at=? WHERE customer_id=?""",
        """UPDATE crm_procurement_research SET version=%s,status='deferred',next_due_at=%s,updated_at=%s WHERE customer_id=%s"""),
    "recovery_recent_mails":(
        """SELECT id,status,approval_status,approved_at,scheduled_at,sent_at,review_held_at,email_mcp_msgid,smtp_message_id,
                  content_hash,contact_id,to_addr FROM email_outbox WHERE customer_id=? ORDER BY created_at DESC LIMIT 15""",
        """SELECT id,status,approval_status,approved_at,scheduled_at,sent_at,review_held_at,email_mcp_msgid,smtp_message_id,
                  content_hash,contact_id,to_addr FROM email_outbox WHERE customer_id=%s ORDER BY created_at DESC NULLS LAST LIMIT 15"""),
    "recovery_inbound_reply":(
        "SELECT 1 FROM email_inbound WHERE customer_id=? AND match_status='applied' AND kind='reply' LIMIT 1",
        "SELECT 1 FROM email_inbound WHERE customer_id=%s AND match_status='applied' AND kind='reply' LIMIT 1"),
    "recovery_inbound_event":(
        "SELECT 1 FROM events WHERE customer_id=? AND direction='in' AND event_type='客户回复' LIMIT 1",
        "SELECT 1 FROM events WHERE customer_id=%s AND direction='in' AND event_type='客户回复' LIMIT 1"),
})


QUERIES.update({
    "recovery_pause":("SELECT 1 FROM tasks WHERE customer_id=? AND status='open' AND note LIKE ? LIMIT 1","SELECT 1 FROM tasks WHERE customer_id=%s AND status='open' AND note LIKE %s LIMIT 1"),
    "recovery_current":("SELECT * FROM crm_contact_recovery_jobs WHERE id=?","SELECT * FROM crm_contact_recovery_jobs WHERE id=%s"),
    "recovery_customer":("SELECT * FROM customers WHERE id=?","SELECT id,owner_user_id,excluded,merged_into FROM customers WHERE id=%s"),
    "recovery_original":(
        "SELECT status,verdict,safe_to_send,accept_all,disposable,valid_until FROM crm_qev_verifications WHERE email=?",
        "SELECT status,verdict,safe_to_send,accept_all,disposable,valid_until FROM crm_qev_verifications WHERE translate(email,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz')=translate(%s,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz')"),
    "recovery_checked":("UPDATE crm_contact_recovery_jobs SET candidates_checked=? WHERE id=?","UPDATE crm_contact_recovery_jobs SET candidates_checked=%s WHERE id=%s"),
    "recovery_retry_wait":(
        "UPDATE crm_contact_recovery_jobs SET state='retry_wait',last_reason=?,next_worker_at=?,updated_at=? WHERE id=?",
        "UPDATE crm_contact_recovery_jobs SET state='retry_wait',last_reason=%s,next_worker_at=%s,updated_at=%s WHERE id=%s"),
})


QUERIES.update({
    "mark_historical":(
        """INSERT INTO crm_qev_verifications(email,status,reason,checked_at,updated_at)
        VALUES(?,'historical_reachable',?,?,?)
        ON CONFLICT(email) DO UPDATE SET status='historical_reachable',
        reason=excluded.reason,checked_at=excluded.checked_at,next_due_at=NULL,updated_at=excluded.updated_at
        WHERE crm_qev_verifications.verdict IS NULL AND crm_qev_verifications.status<>'verifying'
        AND NOT EXISTS(SELECT 1 FROM crm_qev_api_audit WHERE email=excluded.email)
        AND (crm_qev_verifications.status<>'historical_reachable' OR COALESCE(crm_qev_verifications.reason,'')<>excluded.reason)""",
        """INSERT INTO crm_qev_verifications(email,status,reason,checked_at,updated_at)
        VALUES(%s,'historical_reachable',%s,%s,%s)
        ON CONFLICT((translate(email,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'))) DO UPDATE SET status='historical_reachable',
        reason=excluded.reason,checked_at=excluded.checked_at,next_due_at=NULL,updated_at=excluded.updated_at
        WHERE crm_qev_verifications.verdict IS NULL AND crm_qev_verifications.status<>'verifying'
        AND NOT EXISTS(SELECT 1 FROM crm_qev_api_audit WHERE email=excluded.email)
        AND (crm_qev_verifications.status<>'historical_reachable' OR COALESCE(crm_qev_verifications.reason,'')<>excluded.reason)"""),
    "gate_queue_new":(
        "INSERT INTO crm_qev_verifications(email,status,next_due_at,updated_at) VALUES(?,'queued',?,?)",
        "INSERT INTO crm_qev_verifications(email,status,next_due_at,updated_at) VALUES(%s,'queued',%s,%s)"),
    "gate_queue_existing":(
        "UPDATE crm_qev_verifications SET status='queued',next_due_at=?,updated_at=? WHERE email=?",
        "UPDATE crm_qev_verifications SET status='queued',next_due_at=%s,updated_at=%s WHERE translate(email,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz')=translate(%s,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz')"),
})


QUERIES.update({
    "intent_contacts_table":(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='contacts'",
        "SELECT 1 FROM pg_catalog.pg_class WHERE oid=pg_catalog.to_regclass('contacts') AND relkind='r'"),
    "intent_contact":(
        """SELECT co.email,co.is_do_not_send,co.verify_result,c.excluded,c.merged_into,c.source_primary,c.status,c.exclude_reason
        FROM contacts co JOIN customers c ON c.id=co.customer_id WHERE co.id=? AND co.customer_id=?""",
        """SELECT co.email,co.is_do_not_send,co.verify_result,c.excluded,c.merged_into,c.source_primary,c.status,c.exclude_reason
        FROM contacts co JOIN customers c ON c.id=co.customer_id WHERE co.id=%s AND co.customer_id=%s"""),
    "intent_intake_hold":(
        """SELECT 1 FROM crm_intake_trial_jobs WHERE customer_id=? AND contact_id=?
        AND outbox_id IS NULL AND (stage='qev_wait' OR (stage='needs_human' AND last_error LIKE 'copy_generation:qev_%'))""",
        """SELECT 1 FROM crm_intake_trial_jobs WHERE customer_id=%s AND contact_id=%s
        AND outbox_id IS NULL AND (stage='qev_wait' OR (stage='needs_human' AND last_error LIKE 'copy_generation:qev_%%'))"""),
})


QEV_ADMISSION_LOCK=76431007


class QEVRepository:
    def __init__(self,conn,*,dialect=None):
        from database_access import db_dialect
        dialect=dialect or db_dialect(conn)
        if dialect not in ("sqlite","postgresql"):raise ValueError("Unsupported database dialect")
        self.conn=conn
        self.index=int(dialect=="postgresql")
        if self.index and not hasattr(conn,"begin_write"):
            from postgres_rehearsal_adapter import require_transaction
            require_transaction(conn)

    def query(self,key,*args):
        return self.conn.execute(QUERIES[key][self.index],args)

    def admission_lock(self):
        """Original SQLite writer serialization, scoped to a PG transaction.

        Caller owns the transaction; no network call inside the lock.
        """
        if not self.index:
            self.conn.execute("BEGIN IMMEDIATE")
            return
        if hasattr(self.conn,"begin_write"):
            self.conn.begin_write()
        else:
            from postgres_rehearsal_adapter import require_transaction
            require_transaction(self.conn)
        if tuple(self.conn.execute("SELECT current_setting('transaction_isolation'),current_setting('transaction_read_only')").fetchone())!=("read committed","off"):
            raise RuntimeError("QEV admission requires a read-write READ COMMITTED transaction")
        self.conn.execute("SELECT pg_catalog.pg_advisory_xact_lock(%s)",(QEV_ADMISSION_LOCK,))

    def current_mx_claim(self,email,stamp):
        """Fence an observation to its original DNS claim, under admission lock."""
        row=self.query("verification",email).fetchone()
        return bool(row and row["status"]=="mx_checking" and row["updated_at"]==stamp)

    def latest_api_claim(self,email):
        if not self.index:raise ValueError("PG claim fence only")
        return self.conn.execute("""SELECT a.id,a.requested_at,a.result
            FROM crm_qev_api_audit a
            WHERE a.email=%s ORDER BY a.id DESC LIMIT 1""",(email,)).fetchone()

    def current_api_claim(self,email,attempt_id):
        row=self.query("verification",email).fetchone()
        claim=self.latest_api_claim(email)
        return bool(row and claim and claim[0]==attempt_id and claim[2]=="in_flight"
            and row["status"]=="verifying" and row["updated_at"]==claim[1])

    def recovery_due(self,now,limit,customer_ids=None,*,exclude_reasons=(),only_reason=None):
        if customer_ids is not None and not customer_ids:return []
        marker="%s" if self.index else "?"
        sql="""SELECT * FROM crm_contact_recovery_jobs
           WHERE state NOT IN ('completed','needs_human','closed','awaiting_approval')
             AND (next_worker_at IS NULL OR next_worker_at<="""+marker+")"
        args=[now]
        if only_reason is not None:
            sql+=" AND verification_reason="+marker
            args.append(only_reason)
        if exclude_reasons:
            sql+=" AND verification_reason NOT IN ("+",".join(marker for _ in exclude_reasons)+")"
            args.extend(exclude_reasons)
        if customer_ids is not None:
            sql+=" AND customer_id IN ("+",".join(marker for _ in customer_ids)+")"
            args.extend(customer_ids)
        sql+=(" ORDER BY created_at NULLS FIRST,id LIMIT " if self.index else " ORDER BY created_at,id LIMIT ")+marker
        return self.conn.execute(sql,(*args,limit)).fetchall()

    def has_table(self,name):
        if name!="crm_qev_api_evidence":raise ValueError("Unsupported QEV relation")
        return name in {r[0] for r in self.query("tables")}

    def recovery_transition(self,updates,job_id,old):
        allowed={"state","last_reason","next_worker_at","updated_at","selected_contact_id","new_email_id","candidates_checked","research_calls"}
        if not updates or not set(updates)<=allowed:raise ValueError("Unknown recovery column")
        marker="%s" if self.index else "?"
        sql="UPDATE crm_contact_recovery_jobs SET "+", ".join(k+"="+marker for k in updates)+" WHERE id="+marker+" AND state="+marker
        return self.conn.execute(sql,(*updates.values(),job_id,old))
