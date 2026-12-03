"""Isolated original Intake research scheduling/claim/failure persistence.

No research transport, contact writes or send authority.
Only original worker-owned domain invalidation writes customer identity.
The historical recovery-strategy sweep and actual research execution are
separate dependencies, not implied by this claim interface.
"""
import os
from postgres_rehearsal_adapter import require_transaction
import lanjing_intake_research_service as R
import customer_intake as INTAKE

ROLE="p3_intake_research_claim"
CUSTOMER="id,name,domain,country,tz,owner_user_id,source_primary,excluded,status,exclude_reason,merged_into,updated_at"
GRANTS={
    "customers":{"SELECT":CUSTOMER+",profile_md,notes,stop_reason,stop_note","UPDATE":"domain,profile_md,updated_at"},
    "crm_customer_intake":{"SELECT":"id,customer_id,status,created_at,notes,source,evidence_json"},
    "crm_intake_research_jobs":{"SELECT":None,"INSERT":"id,intake_id,customer_id,status,due_at,created_at,updated_at",
        "UPDATE":"status,due_at,last_error,updated_at,attempts"},
    "email_outbox":{"SELECT":"customer_id,status,approved_at,sent_at,scheduled_at,smtp_message_id"},
    "change_log":{"SELECT":"id,entity,entity_id,field,actor,reason,changed_at,new_value,old_value","INSERT":"entity,entity_id,field,old_value,new_value,actor,reason,worker_run_id,evidence_json,changed_at"},
    "contacts":{"SELECT":"id,customer_id,email,source,notes,verify_note,verify_result,is_do_not_send,email_mx"},
    "crm_intake_trial_jobs":{"SELECT":"customer_id,stage,last_error,outbox_id,next_attempt_at,updated_at","UPDATE":"stage,last_error,next_attempt_at,updated_at"},
}

class ClaimPort:
    role=ROLE
    grants=GRANTS
    def __init__(self,conn):
        self.conn=conn
        self._check()
        for name in self.grants:
            row=conn.execute("""SELECT n.nspname,c.relkind FROM pg_catalog.pg_class c
                JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
                WHERE c.oid=pg_catalog.to_regclass(%s)""",(name,)).fetchone()
            if not row or tuple(row)!=("p3_prospect","r"):raise PermissionError("Intake research relation missing")

    def _check(self):
        require_transaction(self.conn)
        identity=self.conn.execute("""SELECT session_user::text,current_user::text,
            current_setting('transaction_isolation'),current_setting('transaction_read_only')""").fetchone()
        if tuple(identity[:2])!=(self.role,self.role) or tuple(identity[2:]) not in (("read committed","off"),("repeatable read","on")):
            raise PermissionError("Private Intake research claim role required")

    def _query(self,sql,*args):
        self._check()
        return self.conn.execute(sql,args)

    def recovery_query(self,key,args):
        from postgres_intake_recovery_queries import QUERIES
        return self._query(QUERIES[key],*args)

    def recovery_audit(self,record):
        from postgres_intake_recovery_queries import AUDIT_FIELDS
        allowed=(record["entity"]=="crm_intake_research_jobs" and record["actor"]=="lanjing_intake_research_worker" and record["field"] in AUDIT_FIELDS)
        allowed=allowed or (record["entity"]=="customers" and record["actor"]=="lanjing_intake_research_worker" and record["field"]=="domain" and str(record["reason"]).startswith("country_identity_conflict_autorepair:"))
        allowed=allowed or (record["entity"]=="crm_intake_research_jobs" and record["actor"]=="shared_business_evidence_v1" and record["field"]=="shared_business_recovery_queued")
        if not allowed:
            raise PermissionError("Unexpected Intake recovery audit")
        cols=GRANTS["change_log"]["INSERT"].split(",")
        self._query("INSERT INTO change_log ("+",".join(cols)+") VALUES ("+",".join(["%s"]*len(cols))+")",*(record[k] for k in cols))

    def entry(self,cid):
        row=self._query("""SELECT c.id,c.notes,c.stop_reason,c.stop_note,i.created_at AS intake_created_at
            FROM customers c JOIN crm_customer_intake i ON i.customer_id=c.id AND i.status='created_hold'
            WHERE c.id=%s AND c.excluded=1 AND c.status='待背调' AND c.exclude_reason=%s
            AND c.source_primary='Customer Intake' AND COALESCE(c.merged_into,'')=''
            ORDER BY i.created_at NULLS FIRST LIMIT 1""",cid,INTAKE.HOLD).fetchone()
        return dict(row) if row else None

    def shared_waiting(self,marker):
        return self._query("SELECT count(*) FROM crm_intake_research_jobs WHERE status IN ('retry','running') AND last_error=%s",marker).fetchone()[0]

    def shared_queue_rows(self,hold,actor,limit):
        return self._query("""SELECT r.id,r.customer_id,r.last_error,r.status,c.domain,c.country
            FROM crm_intake_research_jobs r JOIN customers c ON c.id=r.customer_id
            JOIN crm_intake_trial_jobs j ON j.customer_id=c.id
            WHERE c.source_primary='Customer Intake' AND c.excluded=1 AND c.status='待背调'
              AND c.exclude_reason=%s AND COALESCE(c.merged_into,'')='' AND j.outbox_id IS NULL
              AND j.stage='category_evidence_waiting' AND trim(COALESCE(c.country,''))<>''
              AND r.status IN ('needs_human','auto_deferred','evidence_exhausted')
              AND NOT EXISTS(SELECT 1 FROM change_log l WHERE l.entity='crm_intake_research_jobs'
                  AND l.entity_id=r.id AND l.field='shared_business_recovery_queued' AND l.actor=%s)
            ORDER BY CASE WHEN lower(COALESCE(r.last_error,'')) LIKE '%%ssl%%' OR lower(COALESCE(r.last_error,'')) LIKE '%%tls%%' OR lower(COALESCE(r.last_error,'')) LIKE '%%certificate%%' THEN 0 ELSE 1 END,r.updated_at NULLS FIRST,r.id COLLATE "C" LIMIT %s""",hold,actor,limit).fetchall()

    def shared_queue_row(self,row,stamp,marker):
        return self._query("""UPDATE crm_intake_research_jobs SET status='retry',due_at=%s,last_error=%s,updated_at=%s
            WHERE id=%s AND status=%s""",stamp,marker,stamp,row["id"],row["status"]).rowcount

    def domain_history(self,cid):
        return self._query("SELECT result_json FROM crm_intake_research_jobs WHERE customer_id=%s",cid).fetchone()

    def imported_rows(self,cid):
        return self._query("""SELECT id,email FROM contacts WHERE customer_id=%s AND email IS NOT NULL
            AND source ILIKE %s AND verify_result='待核验' AND is_do_not_send IN (0,1)
            AND verify_note='external_agent_unverified_needs_research'
            ORDER BY CASE WHEN lower(email) LIKE %s THEN 0 ELSE 1 END,id COLLATE "C" LIMIT 12""",cid,"External Agent API:%","info@%").fetchall()

    def operator_restricted(self,ct):
        return self._query("""SELECT 1 FROM change_log WHERE entity='contacts' AND entity_id=%s
            AND field IN ('is_do_not_send','verify_result','email')
            AND actor NOT IN ('system','agent','lanjing_research_verifier','lanjing_contact_dnd_reclass_v1') LIMIT 1""",ct).fetchone()

    def card_rows(self,cid,limit):
        return self._query("""SELECT id,email,source,notes FROM contacts WHERE customer_id=%s
            AND trim(COALESCE(email,''))<>'' ORDER BY id COLLATE "C" LIMIT %s""",cid,limit).fetchall()

    def card_import_audit(self,ct):
        return self._query("""SELECT 1 FROM change_log WHERE entity='contacts' AND entity_id=%s
            AND field='email' AND actor='web' AND reason LIKE %s LIMIT 1""",ct,"历史展会名片联系人逐条导入%").fetchone()

    def valid_customer(self,cid):
        row=self._query("SELECT "+CUSTOMER+""" FROM customers c
            WHERE c.id=%s AND c.source_primary='Customer Intake' AND COALESCE(c.merged_into,'')=''
            AND ((c.excluded=1 AND c.status='待背调' AND c.exclude_reason=%s)
            OR (c.excluded=0 AND c.status='待开发' AND EXISTS(
                SELECT 1 FROM change_log l WHERE l.entity='crm_intake_trial_jobs'
                AND l.entity_id=c.id AND l.field='card_independent_website_recovery')))""",cid,INTAKE.HOLD).fetchone()
        return dict(row) if row else None

    def enqueue_rows(self,limit):
        return self._query("""SELECT i.id intake_id,i.customer_id FROM crm_customer_intake i
            JOIN customers c ON c.id=i.customer_id WHERE i.status='created_hold' AND c.excluded=1
            AND c.status='待背调' AND c.source_primary='Customer Intake' AND c.exclude_reason=%s
            AND COALESCE(c.merged_into,'')='' AND NOT EXISTS(SELECT 1 FROM crm_intake_research_jobs j
            WHERE j.customer_id=c.id) ORDER BY i.created_at NULLS FIRST,i.id COLLATE "C" LIMIT %s""",INTAKE.HOLD,limit).fetchall()

    def enqueue_row(self,row,due,stamp):
        return self._query("""INSERT INTO crm_intake_research_jobs(id,intake_id,customer_id,status,due_at,created_at,updated_at)
            VALUES(%s,%s,%s,'pending',%s,%s,%s) ON CONFLICT DO NOTHING""",
            "IRJ-"+row["intake_id"],row["intake_id"],row["customer_id"],due,stamp,stamp).rowcount

    def recover_stale(self,max_attempts,stamp,stale):
        # Original abandoned-claim rule. This port has no paid transport;
        # real external-result reconciliation must precede production use.
        return self._query("""UPDATE crm_intake_research_jobs SET status=CASE WHEN attempts>=%s
            THEN 'needs_human' ELSE 'retry' END,due_at=%s,last_error='worker_interrupted',updated_at=%s
            WHERE status='running' AND updated_at<%s""",max_attempts,stamp,stamp,stale).rowcount

    def normalize_due(self,stamp,updated):
        return self._query("""UPDATE crm_intake_research_jobs j SET due_at=%s,updated_at=%s
            WHERE j.status='retry' AND j.due_at>%s AND EXISTS (
                SELECT 1 FROM crm_customer_intake i WHERE i.id=j.intake_id
                AND j.due_at>CASE WHEN pg_input_is_valid(i.created_at,'timestamp') THEN to_char(i.created_at::timestamp+interval '30 minutes','YYYY-MM-DD HH24:MI:SS') END
                AND CASE WHEN pg_input_is_valid(i.created_at,'timestamp') THEN to_char(i.created_at::timestamp+interval '30 minutes','YYYY-MM-DD HH24:MI:SS') END<=%s)""",stamp,updated,stamp,stamp).rowcount

    def select_due(self,cutoff):
        return self._query("""SELECT j.* FROM crm_intake_research_jobs j
            WHERE j.status IN ('pending','retry') AND j.due_at<=%s ORDER BY CASE
            WHEN EXISTS(SELECT 1 FROM email_outbox e JOIN customers c ON c.id=e.customer_id
                WHERE e.customer_id=j.customer_id AND e.status IN ('draft','awaiting_approval')
                AND e.approved_at IS NULL AND e.sent_at IS NULL
                AND (trim(COALESCE(c.country,''))='' OR trim(COALESCE(c.tz,''))='')) THEN 0
            WHEN j.status='pending' THEN 1
            WHEN j.last_error='shared_business_recovery_v1' THEN 2 ELSE 3 END,
            j.due_at,j.created_at,j.id COLLATE "C" LIMIT 1""",cutoff).fetchone()

    def _selected_update(self,job,sql,*args):
        changed=self._query("UPDATE crm_intake_research_jobs SET "+sql+"""
            WHERE id=%s AND customer_id=%s AND status=%s AND attempts=%s AND updated_at=%s""",
            *args,job["id"],job["customer_id"],job["status"],job["attempts"],job["updated_at"]).rowcount
        if changed!=1:raise RuntimeError("Intake research selection superseded")

    def cancel_claim(self,job,stamp):
        self._selected_update(job,"status='cancelled',last_error='hold_or_identity_changed',updated_at=%s",stamp)

    def claim(self,job,stamp):
        self._selected_update(job,"status='running',attempts=attempts+1,updated_at=%s",stamp)

    def periodic_count(self,rid):
        return self._query("""SELECT count(*) FROM change_log WHERE entity='crm_intake_research_jobs'
            AND entity_id=%s AND field='periodic_official_domain_refresh'""",rid).fetchone()[0]

    def fail(self,job,state,due,reason,stamp):
        current={**job,"status":"running"}
        self._selected_update(current,"status=%s,due_at=%s,last_error=%s,updated_at=%s",state,due,reason,stamp)


def _preflight(pool):
    if os.environ.get("CRM_TEST_MODE")!="1" or pool.role!=ROLE:raise PermissionError("Private Intake research claim required")
    from postgres_worker_preflight import missing_prerequisites
    with pool.transaction(read_only=True) as c:
        ClaimPort(c)
        if missing_prerequisites(c,"intake_research_claim"):raise PermissionError("Missing Intake research claim privileges")
        if not c.execute("SELECT has_function_privilege(current_user,'p3_prospect.lock_recovery_writer_facts()','EXECUTE')").fetchone()[0]:
            raise PermissionError("Missing Intake research fact fence")

def claim_isolated(pool,*,current):
    """Run only original seed/startup/select/claim, not the full Worker."""
    _preflight(pool)
    if R.SCOPE.active_company()!="LANJING":return {"action":"wrong_company","enqueued":0}
    from postgres_writer_consistency import acquire
    with pool.transaction() as c:
        acquire(c)
        port=ClaimPort(c)
        stamp,created=R._prepare_due(c,current,repository=port)
        found=R._select_due(c,stamp,repository=port)
        if not found:return {"action":"idle","enqueued":created}
        job=R._claim_due(c,found,repository=port)
        return {"action":"claimed" if job else "cancelled","enqueued":created,"job":job}

def settle_failure_isolated(pool,job,reason,*,current):
    """Exercise original failure settlement of a synthetic claim only."""
    _preflight(pool)
    if R.SCOPE.active_company()!="LANJING":raise PermissionError("Wrong company")
    from postgres_writer_consistency import acquire
    with pool.transaction() as c:
        acquire(c)
        port=ClaimPort(c)
        return R._mark_failure(c,job,reason,current=current,repository=port)

def recover_strategies_isolated(pool,*,current):
    """Original historical strategy sweep, without actual research execution."""
    _preflight(pool)
    if R.SCOPE.active_company()!="LANJING":raise PermissionError("Wrong company")
    from postgres_writer_consistency import acquire
    from postgres_intake_recovery_queries import STRATEGIES
    with pool.transaction() as c:
        acquire(c)
        port=ClaimPort(c)
        return {name:getattr(R,name)(c,repository=port,**({"current":current} if name in ("requeue_periodic_domain_refresh","requeue_automatic_contact_refresh") else {})) for name in STRATEGIES}


def startup_and_claim_isolated(pool,*,current):
    """Original startup scan + shared queue, commit, then claim; no transport."""
    _preflight(pool)
    if R.SCOPE.active_company()!="LANJING":return {"action":"wrong_company","enqueued":0}
    from postgres_writer_consistency import acquire
    from postgres_intake_recovery_queries import STRATEGIES
    import shared_business_evidence as SHARED
    with pool.transaction() as c:
        acquire(c)
        port=ClaimPort(c)
        stamp,created=R._prepare_due(c,current,repository=port)
        recovered={name:getattr(R,name)(c,repository=port,**({"current":current} if name in ("requeue_periodic_domain_refresh","requeue_automatic_contact_refresh") else {})) for name in STRATEGIES}
        shared=SHARED.queue_intake(c,limit=3,now=stamp,repository=port)
    with pool.transaction() as c:
        acquire(c)
        port=ClaimPort(c)
        found=R._select_due(c,stamp,repository=port)
        job=R._claim_due(c,found,repository=port) if found else None
        return {"action":"claimed" if job else "cancelled" if found else "idle","enqueued":created,"recovered":recovered,"shared":shared,"job":job}
