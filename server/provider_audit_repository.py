"""Explicit dialect operations for the existing provider metadata ledger."""
from prospect_promotion_repository import PromotionRepository

AUDIT_FIELDS=("id","task_name","prompt_version","provider_mode","model","status",
    "customer_id","crm_task_id","event_id","inbound_id","skill_routing_version",
    "skill_routing_json","skills_loaded_json","skill_manifests_json","jev_policy_json",
    "error","started_at","finished_at","created_at","receipt_source","receipt_id",
    "prospect_candidate_id")

class ProviderAuditRepository(PromotionRepository):
    def __init__(self,conn,*,dialect="sqlite"):
        super().__init__(conn,dialect=dialect)
        if self.index:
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
