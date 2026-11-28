"""Fixed database statements for existing QEV cache and audit operations."""

QUERIES={
    'verification':('SELECT * FROM crm_qev_verifications WHERE email=?', 'SELECT * FROM crm_qev_verifications WHERE lower(email)=lower(%s)'),
    'attempts':('SELECT a.result,a.reason,a.requested_at,a.status_code,\n        e.provider_verdict,e.technical_error,e.completed_at FROM crm_qev_api_audit a\n        LEFT JOIN crm_qev_api_evidence e ON e.audit_id=a.id WHERE a.email=? ORDER BY a.id', 'SELECT a.result,a.reason,a.requested_at,a.status_code,\n        e.provider_verdict,e.technical_error,e.completed_at FROM crm_qev_api_audit a\n        LEFT JOIN crm_qev_api_evidence e ON e.audit_id=a.id WHERE a.email=%s ORDER BY a.id'),
    'pause':("SELECT a.requested_at,e.completed_at FROM crm_qev_api_audit a\n            LEFT JOIN crm_qev_api_evidence e ON e.audit_id=a.id\n            WHERE a.result='retry' AND a.reason=? ORDER BY a.id DESC LIMIT 1", "SELECT a.requested_at,e.completed_at FROM crm_qev_api_audit a\n            LEFT JOIN crm_qev_api_evidence e ON e.audit_id=a.id\n            WHERE a.result='retry' AND a.reason=%s ORDER BY a.id DESC LIMIT 1"),
    'tables':("SELECT name FROM sqlite_master WHERE type='table'", "SELECT c.relname FROM pg_catalog.pg_class c WHERE c.relkind='r' AND pg_catalog.pg_table_is_visible(c.oid)"),
    'active_contact':("SELECT 1 FROM contacts co JOIN customers c ON c.id=co.customer_id\n        WHERE lower(trim(co.email))=? AND COALESCE(co.is_do_not_send,0)=0\n        AND COALESCE(co.verify_result,'') NOT IN ('退信','封禁','无MX','语法非法') AND COALESCE(c.merged_into,'')=''\n        AND COALESCE(c.excluded,0)=0 LIMIT 1", "SELECT 1 FROM contacts co JOIN customers c ON c.id=co.customer_id\n        WHERE lower(trim(co.email))=%s AND COALESCE(co.is_do_not_send,0)=0\n        AND COALESCE(co.verify_result,'') NOT IN ('退信','封禁','无MX','语法非法') AND COALESCE(c.merged_into,'')=''\n        AND COALESCE(c.excluded,0)=0 LIMIT 1"),
    'intake_contact':("SELECT 1 FROM crm_intake_trial_jobs j JOIN contacts co ON co.id=j.contact_id\n            JOIN customers c ON c.id=j.customer_id AND c.id=co.customer_id\n            WHERE lower(trim(co.email))=? AND COALESCE(co.is_do_not_send,0)=0\n            AND COALESCE(co.verify_result,'') NOT IN ('退信','封禁','无MX','语法非法')\n            AND c.exclude_reason=? AND COALESCE(c.merged_into,'')='' AND j.outbox_id IS NULL\n            AND (j.stage IN ('qev_wait','qev_evidence_review') OR (j.stage IN ('needs_human','retry') AND j.last_error LIKE 'copy_generation:qev_%')) LIMIT 1", "SELECT 1 FROM crm_intake_trial_jobs j JOIN contacts co ON co.id=j.contact_id\n            JOIN customers c ON c.id=j.customer_id AND c.id=co.customer_id\n            WHERE lower(trim(co.email))=%s AND COALESCE(co.is_do_not_send,0)=0\n            AND COALESCE(co.verify_result,'') NOT IN ('退信','封禁','无MX','语法非法')\n            AND c.exclude_reason=%s AND COALESCE(c.merged_into,'')='' AND j.outbox_id IS NULL\n            AND (j.stage IN ('qev_wait','qev_evidence_review') OR (j.stage IN ('needs_human','retry') AND j.last_error LIKE 'copy_generation:qev_%%')) LIMIT 1"),
    'mx_cache':('SELECT mx_status,record_count FROM crm_qev_mx_domains\n           WHERE domain=? AND valid_until>?', 'SELECT mx_status,record_count FROM crm_qev_mx_domains\n           WHERE lower(domain)=lower(%s) AND valid_until>%s'),
    'mx_save':('INSERT INTO crm_qev_mx_domains\n            (domain,mx_status,record_count,checked_at,valid_until)\n            VALUES(?,?,?,?,?)\n            ON CONFLICT(domain) DO UPDATE SET\n              mx_status=excluded.mx_status,\n              record_count=excluded.record_count,\n              checked_at=excluded.checked_at,\n              valid_until=excluded.valid_until', 'INSERT INTO crm_qev_mx_domains\n            (domain,mx_status,record_count,checked_at,valid_until)\n            VALUES(%s,%s,%s,%s,%s)\n            ON CONFLICT(domain) DO UPDATE SET\n              mx_status=excluded.mx_status,\n              record_count=excluded.record_count,\n              checked_at=excluded.checked_at,\n              valid_until=excluded.valid_until'),
    'mx_audit':('INSERT INTO crm_qev_mx_audit\n        (email,domain,checked_at,mx_status,source,provider_skipped)\n        VALUES(?,?,?,?,?,?)', 'INSERT INTO crm_qev_mx_audit\n        (email,domain,checked_at,mx_status,source,provider_skipped)\n        VALUES(%s,%s,%s,%s,%s,%s)'),
    'attempt_evidence':('SELECT provider_verdict,safe_to_send,accept_all,\n            role_email,disposable,provider_reason,technical_error,completed_at\n            FROM crm_qev_api_evidence WHERE audit_id=?', 'SELECT provider_verdict,safe_to_send,accept_all,\n            role_email,disposable,provider_reason,technical_error,completed_at\n            FROM crm_qev_api_evidence WHERE audit_id=%s'),
}


class QEVRepository:
    def __init__(self,conn,*,dialect="sqlite"):
        if dialect not in ("sqlite","postgresql"):raise ValueError("Unsupported database dialect")
        self.conn=conn
        self.index=int(dialect=="postgresql")
        if self.index:
            from postgres_rehearsal_adapter import require_transaction
            require_transaction(conn)

    def query(self,key,*args):
        return self.conn.execute(QUERIES[key][self.index],args)

    def has_table(self,name):
        if name!="crm_qev_api_evidence":raise ValueError("Unsupported QEV relation")
        return name in {r[0] for r in self.query("tables")}
