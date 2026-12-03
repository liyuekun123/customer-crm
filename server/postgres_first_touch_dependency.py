"""Isolated original first-touch dependency reconciliation, no drafting/sending."""
import json
import os
from postgres_qev_gate import DependencyEvidence, _replay_gate, READS
from postgres_recovery_draft_preflight import GRANTS as PROJECTIONS, ProcurementReadPort
from postgres_recovery_lifecycle import LifecycleReadPort
from postgres_recipient_purpose_worker import AUDIT_COLUMNS
from qev_repository import QEVRepository
from postgres_worker_paths import private_directory
import prospect_first_touch_qev as D

ROLE=DependencyEvidence.role
TABLES=("customers","contacts","tasks","email_outbox","whatsapp_outbox","email_inbound",
    "email_bounces","email_temporary_delivery_failures","crm_customer_intake","crm_intake_trial_jobs",
    "events","change_log","sales_opportunities","task_gates","prospect_candidates","prospect_contacts",
    "prospect_evidence","crm_procurement_research","provider_call_audit","discovery_source_registry")
GRANTS={t:{"SELECT":PROJECTIONS[t]} for t in TABLES}
GRANTS["crm_qev_verifications"]={"SELECT":None,"INSERT":"email,status,next_due_at,updated_at,reason,checked_at",
    "UPDATE":"status,next_due_at,updated_at,reason,checked_at"}
GRANTS["crm_qev_api_audit"]={"SELECT":"id,email,requested_at,result,reason,status_code"}
GRANTS["crm_qev_api_evidence"]={"SELECT":"audit_id,provider_verdict,technical_error,completed_at"}
GRANTS["tasks"]["UPDATE"]="processing_state,kind,is_send,requires_approval,worker_state,next_worker_at,due_date,note,updated_at,status,done_at"
GRANTS["crm_procurement_research"].update({"INSERT":"customer_id,version,status,next_due_at,created_at,updated_at",
    "UPDATE":"status,next_due_at,updated_at"})
GRANTS["change_log"]["INSERT"]=",".join(AUDIT_COLUMNS)

class ReadPort(ProcurementReadPort):
    def _lookup(self,key,*args):
        if key=="schedule_paused":
            from prospect_promotion_repository import QUERIES
            return self.port._read(QUERIES[key][1],*args)
        return super()._lookup(key,*args)

class DependencyPort:
    def __init__(self,conn,root,only_customer=None):
        self.conn=conn
        self.identity=DependencyEvidence(conn)
        self.qev_repo=QEVRepository(conn,dialect="postgresql")
        self.procurement=ReadPort(self)
        self.lifecycle=LifecycleReadPort(self)
        self.root=root
        self.only_customer=only_customer

    def _read(self,sql,*args):
        self.identity._check()
        return self.conn.execute(sql,args)

    def _relation(self,table):
        if table not in GRANTS:raise PermissionError("Unknown dependency relation")
        row=self._read("""SELECT n.nspname,c.relkind FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace WHERE c.oid=pg_catalog.to_regclass(%s)""",table).fetchone()
        if not row or tuple(row)!=("p3_prospect","r"):raise PermissionError("Unexpected dependency relation")
        return True

    def customer(self,cid):
        return self._read("SELECT "+PROJECTIONS["customers"]+" FROM customers WHERE id=%s",cid).fetchone()
    def contact(self,ct,cid):
        return self._read("SELECT "+PROJECTIONS["contacts"]+" FROM contacts WHERE id=%s AND customer_id=%s",ct,cid).fetchone()
    def task(self,tid):
        return self._read("SELECT "+PROJECTIONS["tasks"]+" FROM tasks WHERE id=%s",tid).fetchone()
    def due(self,*,legacy=False):
        sql='SELECT '+PROJECTIONS["tasks"]+""" FROM tasks WHERE status='open' AND task_type='first_touch'
            AND (note LIKE %s OR note LIKE %s)"""
        args=("%v3_qev_dependency=%","%v3_first_touch_result=pre_provider_admission%")
        if legacy:
            sql+=" AND is_send=0 AND processing_state='needs_human' AND note LIKE %s"
            args+=("%v3_first_touch_result=pre_provider_admission",)
        if self.only_customer is not None:
            sql+=" AND customer_id=%s"
            args+= (self.only_customer,)
        return self._read(sql+' ORDER BY updated_at NULLS FIRST,id COLLATE "C"',*args).fetchall()
    def open_task_gate(self,tid):
        return bool(self._read("SELECT 1 FROM task_gates WHERE task_id=%s AND status='open' LIMIT 1",tid).fetchone())
    def humans(self,cid,note,*,pattern=False):
        return self._read("SELECT "+PROJECTIONS["tasks"]+" FROM tasks WHERE customer_id=%s AND status='open' AND task_type='human_review' AND note "+("LIKE" if pattern else "=")+" %s",cid,note).fetchall()
    def provider_called(self,cid,stamp):
        return self._read("SELECT 1 FROM provider_call_audit WHERE customer_id=%s AND task_name='generate_initial_outreach_v1' AND started_at>=%s LIMIT 1",cid,stamp).fetchone()
    def verification_contacts(self,cid):
        return self._read("SELECT "+",".join("ct."+x for x in PROJECTIONS["contacts"].split(","))+" FROM contacts ct JOIN crm_qev_verifications q ON lower(trim(ct.email))=q.email WHERE ct.customer_id=%s",cid).fetchall()
    def admit(self,addr,cid,ct):
        return _replay_gate(self.conn,addr,cid,ct,repo=self.qev_repo,evidence=self.identity,root=self.root)
    def request_research(self,cid,version,stamp):
        self._read("""INSERT INTO crm_procurement_research(customer_id,version,status,next_due_at,created_at,updated_at)
            VALUES(%s,%s,'deferred',%s,%s,%s) ON CONFLICT(customer_id) DO NOTHING""",cid,version,stamp,stamp,stamp)
        self._read("""UPDATE crm_procurement_research SET status='deferred',next_due_at=%s,updated_at=%s
            WHERE customer_id=%s AND status IN ('done','done_no_buyer')""",stamp,stamp,cid)
    def close_human(self,h,note):
        n=D.now_str()
        if self._read("""UPDATE tasks SET status='closed',processing_state='done',done_at=%s,updated_at=%s,note=note||chr(10)||%s
            WHERE id=%s AND status='open' AND task_type='human_review' AND note=%s""",n,n,note,h["id"],h["note"]).rowcount!=1:
            raise RuntimeError("Dependency human task changed")
    def record(self,t,payload,stamp):
        if payload["state"]=="resumed":
            sql="processing_state='idle',kind='action',is_send=1,requires_approval=1,worker_state='pending',next_worker_at=%s,due_date=%s"
            args=(stamp,stamp)
        elif payload["state"] in ("waiting","review","alternative"):
            sql="processing_state=%s,kind='waiting',is_send=0,requires_approval=1,worker_state='pending',next_worker_at=NULL"
            args=("needs_human" if payload["state"]=="review" else "deferred",)
        else:raise ValueError("Unknown dependency transition")
        return self._read("UPDATE tasks SET "+sql+""",note=COALESCE(note,'')||chr(10)||%s,updated_at=%s
            WHERE id=%s AND status='open' AND task_type='first_touch' AND note=%s AND processing_state=%s AND is_send=%s""",
            *args,D.PREFIX+json.dumps(payload,ensure_ascii=False,sort_keys=True),stamp,t["id"],t["note"],t["processing_state"],t["is_send"]).rowcount
    def audit(self,record):
        if record["entity"]!="tasks" or record["field"]!="qev_dependency" or record["actor"]!=D.ACTOR:
            raise ValueError("Unexpected dependency audit")
        self._read("INSERT INTO change_log ("+",".join(AUDIT_COLUMNS)+") VALUES ("+",".join(["%s"]*len(AUDIT_COLUMNS))+")",*(record[k] for k in AUDIT_COLUMNS))

def reconcile_isolated(pool,*,configured_path,limit=30,only_customer=None,legacy=False):
    if os.environ.get("CRM_TEST_MODE")!="1" or pool.role!=ROLE:raise PermissionError("Isolated dependency role required")
    from postgres_worker_preflight import missing_prerequisites
    from postgres_writer_consistency import acquire
    root=private_directory(configured_path,allow_missing_leaf=True)
    with pool.transaction(read_only=True) as c:
        DependencyEvidence(c)
        if missing_prerequisites(c,"first_touch_dependency"):raise PermissionError("Missing dependency privileges")
        if not c.execute("SELECT has_function_privilege(current_user,'p3_prospect.lock_recovery_writer_facts()','EXECUTE')").fetchone()[0]:
            raise PermissionError("Missing dependency fact fence")
    with pool.transaction() as c:
        port=DependencyPort(c,root,only_customer)
        port.qev_repo.admission_lock()
        acquire(c)
        run=D.reconcile_legacy_contact_review if legacy else D.reconcile
        return run(c,limit=max(1,min(int(limit),20 if legacy else 30)),repository=port)
