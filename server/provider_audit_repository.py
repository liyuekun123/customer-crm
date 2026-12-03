"""Explicit dialect operations for the existing provider metadata ledger."""
from prospect_promotion_repository import PromotionRepository

AUDIT_FIELDS=("id","task_name","prompt_version","provider_mode","model","status",
    "customer_id","crm_task_id","event_id","inbound_id","skill_routing_version",
    "skill_routing_json","skills_loaded_json","skill_manifests_json","jev_policy_json",
    "error","started_at","finished_at","created_at","receipt_source","receipt_id",
    "prospect_candidate_id")

class ProviderAuditRepository(PromotionRepository):
    def __init__(self,conn,*,dialect=None):
        from database_access import db_dialect
        dialect=dialect or db_dialect(conn)
        super().__init__(conn,dialect=dialect)
        if self.index and not hasattr(conn,"begin_write"):
            from postgres_rehearsal_adapter import require_transaction
            require_transaction(conn)

    def available(self,table):
        if table not in {"provider_call_audit","provider_prompt_context_audit"}:
            raise ValueError("Unsupported audit relation")
        return self.row("post_link_table",table) is not None

    def audit_columns(self):
        fields={r[1] for r in self.rows("provider_audit_fields")}
        for col in ("receipt_source","receipt_id"):
            if col not in fields:
                if self.index:raise RuntimeError("Provider receipt schema migration required")
                self.conn.execute("ALTER TABLE provider_call_audit ADD COLUMN "+col+" TEXT")
                fields.add(col)
        return fields

    def save_audit(self,columns,values):
        if tuple(columns) not in (AUDIT_FIELDS,AUDIT_FIELDS[:-1]):
            raise ValueError("Unexpected audit field projection")
        marker="%s" if self.index else "?"
        sql=("INSERT INTO " if self.index else "INSERT OR REPLACE INTO ")+"provider_call_audit("+",".join(columns)+") VALUES("+",".join(marker for _ in columns)+")"
        if self.index:
            sql+=" ON CONFLICT(id) DO UPDATE SET "+",".join(c+"=excluded."+c for c in columns if c!="id")
        self.conn.execute(sql,values)

    def ensure_metrics(self):
        if self.index:
            if not self.available("provider_prompt_context_audit"):
                raise RuntimeError("Provider context audit schema migration required")
        else:
            self.conn.execute("""CREATE TABLE IF NOT EXISTS provider_prompt_context_audit(
                    audit_id TEXT PRIMARY KEY,input_bytes INTEGER NOT NULL,
                    skill_bytes INTEGER NOT NULL,context_bytes INTEGER NOT NULL,
                    context_metrics_json TEXT NOT NULL)""")

    def save_metrics(self,*values):
        sql=("INSERT INTO provider_prompt_context_audit(audit_id,input_bytes,skill_bytes,context_bytes,context_metrics_json) VALUES(%s,%s,%s,%s,%s) ON CONFLICT(audit_id) DO UPDATE SET input_bytes=excluded.input_bytes,skill_bytes=excluded.skill_bytes,context_bytes=excluded.context_bytes,context_metrics_json=excluded.context_metrics_json" if self.index else
             "INSERT OR REPLACE INTO provider_prompt_context_audit(audit_id,input_bytes,skill_bytes,context_bytes,context_metrics_json) VALUES(?,?,?,?,?)")
        self.conn.execute(sql,values)

    def recent(self,limit):
        sql=('SELECT * FROM provider_call_audit ORDER BY created_at DESC NULLS LAST,id COLLATE "C" DESC LIMIT %s' if self.index else
             "SELECT * FROM provider_call_audit ORDER BY created_at DESC,id DESC LIMIT ?")
        return self.conn.execute(sql,(limit,)).fetchall()

    def context_rows(self,since):
        sql=("SELECT p.id,p.task_name,p.started_at,p.status,m.input_bytes,m.skill_bytes,m.context_bytes,m.context_metrics_json FROM provider_call_audit p JOIN provider_prompt_context_audit m ON m.audit_id=p.id WHERE p.started_at>=%s ORDER BY p.started_at DESC NULLS LAST LIMIT 1200" if self.index else
             "SELECT p.id,p.task_name,p.started_at,p.status,m.input_bytes,m.skill_bytes,m.context_bytes,m.context_metrics_json FROM provider_call_audit p JOIN provider_prompt_context_audit m ON m.audit_id=p.id WHERE p.started_at>=? ORDER BY p.started_at DESC LIMIT 1200")
        return self.conn.execute(sql,(since,))

    def outcome_tables(self):
        names=("provider_call_audit","prospect_evidence","qg07_ai_reviews")
        return {name for name in names if self.row("post_link_table",name)}

    def classification_rows(self,since,task):
        fields={r[1] for r in self.rows("provider_audit_fields")}
        extra="".join(","+c for c in ("prospect_candidate_id","error","receipt_source") if c in fields)
        marker="%s" if self.index else "?"
        order='started_at DESC NULLS LAST,id COLLATE "C" DESC' if self.index else "started_at DESC,id DESC"
        sql="SELECT id,status,started_at,task_name,customer_id,crm_task_id"+extra+" FROM provider_call_audit WHERE started_at>="+marker+" AND task_name="+marker+" ORDER BY "+order+" LIMIT 2000"
        return self.conn.execute(sql,(since,task))

    def triage_rows(self,since):
        sql=("SELECT candidate_id,metadata_json,raw_text,created_at FROM prospect_evidence WHERE evidence_type='provider_triage' AND created_at>=%s" if self.index else
             "SELECT candidate_id,metadata_json,raw_text,created_at FROM prospect_evidence WHERE evidence_type='provider_triage' AND created_at>=?")
        return self.conn.execute(sql,(since,))

    def advisory_count(self,today):
        sql=("SELECT COUNT(*) FROM qg07_ai_reviews WHERE started_at>=%s AND status='completed' AND decision='category_worth_researching'" if self.index else
             "SELECT COUNT(*) FROM qg07_ai_reviews WHERE started_at>=? AND status='completed' AND decision='category_worth_researching'")
        return self.conn.execute(sql,(today,)).fetchone()[0]

    def procurement_owner_rows(self,day):
        sql=("SELECT a.id,a.skill_routing_json,c.owner_user_id FROM provider_call_audit a LEFT JOIN customers c ON c.id=a.customer_id WHERE a.task_name='discover_procurement_contacts_v1' AND a.started_at>=%s" if self.index else
             "SELECT a.id,a.skill_routing_json,c.owner_user_id FROM provider_call_audit a LEFT JOIN customers c ON c.id=a.customer_id WHERE a.task_name='discover_procurement_contacts_v1' AND a.started_at>=?")
        return self.conn.execute(sql,(day,))

    def active_accounts(self):
        sql=("SELECT id,display_name,role,status FROM crm_users WHERE status='active' ORDER BY role COLLATE \"C\",display_name COLLATE \"C\",id COLLATE \"C\"" if self.index else
             "SELECT id,display_name,role,status FROM crm_users WHERE status='active' ORDER BY role,display_name,id")
        return self.conn.execute(sql)

    def active_owner(self,owner):
        sql=("SELECT 1 FROM crm_users WHERE id=%s AND status='active'" if self.index else
             "SELECT 1 FROM crm_users WHERE id=? AND status='active'")
        return self.conn.execute(sql,(owner,)).fetchone()

    def owner_for_customer(self,cid):
        sql=("SELECT owner_user_id FROM customers WHERE id=%s" if self.index else
             "SELECT owner_user_id FROM customers WHERE id=?")
        return self.conn.execute(sql,(cid,)).fetchone()

    def copy_yield_exists(self):
        return self.row("post_link_table","provider_copy_yield") is not None

    def copy_attempt(self,cid,task):
        sql=("SELECT evidence_hash,last_outcome,reason,rejected_count,last_attempt_at,next_retry_at FROM provider_copy_yield WHERE customer_id=%s AND task_name=%s" if self.index else
             "SELECT evidence_hash,last_outcome,reason,rejected_count,last_attempt_at,next_retry_at FROM provider_copy_yield WHERE customer_id=? AND task_name=?")
        return self.conn.execute(sql,(cid,task)).fetchone()

    def copy_counters(self,cid,task):
        if self.index:
            # Serialize the read/modify/write even when the original row
            # does not yet exist. Caller owns a READ COMMITTED transaction.
            if self.conn.execute("SHOW transaction_isolation").fetchone()[0]!="read committed":
                raise RuntimeError("Provider yield writes require READ COMMITTED")
            self.conn.execute("SELECT pg_advisory_xact_lock(76431005)")
        sql=("SELECT evidence_hash,rejected_count,attempt_count,accepted_count,drafted_count FROM provider_copy_yield WHERE customer_id=%s AND task_name=%s FOR UPDATE" if self.index else
             "SELECT evidence_hash,rejected_count,attempt_count,accepted_count,drafted_count FROM provider_copy_yield WHERE customer_id=? AND task_name=?")
        return self.conn.execute(sql,(cid,task)).fetchone()

    def save_copy_yield(self,*values):
        columns=("customer_id","task_name","evidence_hash","guard_version","last_outcome","reason",
                 "rejected_count","attempt_count","accepted_count","drafted_count","last_attempt_at","next_retry_at")
        marker="%s" if self.index else "?"
        sql="INSERT INTO provider_copy_yield("+",".join(columns)+") VALUES("+",".join(marker for _ in columns)+") ON CONFLICT(customer_id,task_name) DO UPDATE SET "+",".join(c+"=excluded."+c for c in columns[2:])
        self.conn.execute(sql,values)

    def recent_copy_yield(self,limit):
        sql=("SELECT * FROM provider_copy_yield ORDER BY last_attempt_at DESC NULLS LAST LIMIT %s" if self.index else
             "SELECT * FROM provider_copy_yield ORDER BY last_attempt_at DESC LIMIT ?")
        return self.conn.execute(sql,(limit,))

    def copy_draft_counts(self,cid,since):
        sql=("SELECT SUM(CASE WHEN ai_provider IN ('codex','http','antigravity') THEN 1 ELSE 0 END),SUM(CASE WHEN status='awaiting_approval' THEN 1 ELSE 0 END) FROM email_outbox WHERE customer_id=%s AND created_at>=%s" if self.index else
             "SELECT SUM(CASE WHEN ai_provider IN ('codex','http','antigravity') THEN 1 ELSE 0 END),SUM(CASE WHEN status='awaiting_approval' THEN 1 ELSE 0 END) FROM email_outbox WHERE customer_id=? AND created_at>=?")
        return self.conn.execute(sql,(cid,since)).fetchone()

    def prospect_budget_owners(self):
        return self.conn.execute("SELECT p.id,c.owner_user_id FROM prospect_candidates p JOIN customers c ON c.id=p.crm_customer_id")

    def prospect_budget_runs(self,start,end):
        sqlite="""SELECT id,started_at,status,actor,result_json FROM agent_work_runs
           WHERE started_at>=? AND started_at<?
             AND (actor='daily_acquisition' OR (json_valid(result_json) AND json_extract(result_json,'$.prospect_budget_ledger')=1))
             AND (status IN ('running','completed','completed_with_errors') OR (json_valid(result_json) AND json_extract(result_json,'$.prospect_budget_ledger')=1))
           ORDER BY started_at,id"""
        postgres="""SELECT id,started_at,status,actor,result_json FROM agent_work_runs
           WHERE started_at>=%s AND started_at<%s
             AND (actor='daily_acquisition' OR CASE WHEN pg_input_is_valid(result_json,'jsonb')
               THEN (result_json::jsonb->'prospect_budget_ledger') IN ('1'::jsonb,'true'::jsonb) ELSE false END)
             AND (status IN ('running','completed','completed_with_errors') OR CASE WHEN pg_input_is_valid(result_json,'jsonb')
               THEN (result_json::jsonb->'prospect_budget_ledger') IN ('1'::jsonb,'true'::jsonb) ELSE false END)
           ORDER BY started_at,id COLLATE "C" """
        return self.conn.execute(postgres if self.index else sqlite,(start,end))

    def prospect_budget_owner(self,cid):
        sql=("SELECT p.crm_customer_id,c.owner_user_id FROM prospect_candidates p LEFT JOIN customers c ON c.id=p.crm_customer_id WHERE p.id=%s" if self.index else
             "SELECT p.crm_customer_id,c.owner_user_id FROM prospect_candidates p LEFT JOIN customers c ON c.id=p.crm_customer_id WHERE p.id=?")
        return self.conn.execute(sql,(cid,)).fetchone()

    def prospect_reservation_payload(self,run_id):
        sql=("SELECT result_json FROM agent_work_runs WHERE id=%s AND status='running' FOR UPDATE" if self.index else
             "SELECT result_json FROM agent_work_runs WHERE id=? AND status='running'")
        return self.conn.execute(sql,(run_id,)).fetchone()

    def save_prospect_reservation(self,run_id,payload):
        sql=("UPDATE agent_work_runs SET result_json=%s WHERE id=%s" if self.index else
             "UPDATE agent_work_runs SET result_json=? WHERE id=?")
        return self.conn.execute(sql,(payload,run_id))
