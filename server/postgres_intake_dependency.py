"""Original Intake QEV dependency reconciliation on a private PG fixture.

No draft creation, customer release, DNS, QEV transport or provider calls.
"""
import os
from postgres_qev_gate import IntakeDependencyEvidence, READS, _replay_gate
from postgres_recipient_purpose_worker import PurposeWorkerPort
from postgres_recovery_draft_preflight import GRANTS as PROJECTIONS
from postgres_worker_paths import private_directory
from prospect_promotion_repository import PromotionRepository, QUERIES
from qev_repository import QEVRepository
import lanjing_intake_dependency_recovery as D
import customer_intake as INTAKE

ROLE=IntakeDependencyEvidence.role
CUSTOMER=PROJECTIONS["customers"]
CONTACT=PROJECTIONS["contacts"]
GRANTS={t:{"SELECT":cols} for t,cols in READS.items()}
GRANTS.update({
    "customers":{"SELECT":CUSTOMER},
    "contacts":{"SELECT":CONTACT},
    "events":{"SELECT":"bounce_addr"},
    "crm_intake_trial_jobs":{"SELECT":None,"UPDATE":"stage,last_error,contact_id,next_attempt_at,updated_at"},
    "crm_intake_research_jobs":{"SELECT":"id,customer_id,created_at,status","UPDATE":"status,due_at,last_error,updated_at"},
    "crm_qev_verifications":{"SELECT":None,"INSERT":"email,status,next_due_at,updated_at,reason,checked_at","UPDATE":"status,next_due_at,updated_at,reason,checked_at"},
    "crm_qev_api_audit":{"SELECT":"id,email,requested_at,result,reason,status_code"},
    "crm_qev_api_evidence":{"SELECT":"audit_id,provider_verdict,technical_error,completed_at"},
})
GRANTS["change_log"]["SELECT"]+=",old_value"
GRANTS["change_log"]["INSERT"]="entity,entity_id,field,old_value,new_value,actor,reason,worker_run_id,evidence_json,changed_at"


class IntakePort(PromotionRepository):
    def __init__(self,conn,root,only_customer=None):
        super().__init__(conn,dialect="postgresql")
        self.identity=IntakeDependencyEvidence(conn)
        self.qev_repo=QEVRepository(conn,dialect="postgresql")
        self.root=root
        self.only_customer=only_customer

    def _read(self,sql,*args):
        self.identity._check()
        return self.conn.execute(sql,args)

    def _query(self,key,*args):
        if key not in ("original_material_rows","original_card_email_rows"):
            raise PermissionError("Unexpected Intake dependency query")
        return self._read(QUERIES[key][1],*args)

    def available(self,table):return self.identity.available(table)
    def card_rows(self,cid):return self.identity.card_rows(cid)
    def card_receipt(self,*args):return self.identity.card_receipt(*args)
    operator_rows=PurposeWorkerPort.operator_rows
    operator_repair=PurposeWorkerPort.operator_repair

    def due_qev(self):
        sql="""SELECT j.* FROM crm_intake_trial_jobs j JOIN customers c ON c.id=j.customer_id
            WHERE c.source_primary='Customer Intake' AND c.excluded=1 AND c.status='待背调'
            AND c.exclude_reason=%s AND COALESCE(c.merged_into,'')='' AND j.outbox_id IS NULL
            AND (j.stage IN (%s,%s) OR (j.stage IN ('needs_human','retry') AND j.last_error LIKE %s))"""
        args=(INTAKE.HOLD,D.WAIT,D.REVIEW,"copy_generation:qev_%")
        if self.only_customer is not None:sql+=" AND j.customer_id=%s";args+=(self.only_customer,)
        return self._read(sql+' ORDER BY j.updated_at NULLS FIRST,j.customer_id COLLATE "C"',*args).fetchall()

    def entry(self,cid):
        row=self._read("SELECT "+",".join("c."+x for x in CUSTOMER.split(","))+""",i.created_at AS intake_created_at
            FROM customers c JOIN crm_customer_intake i ON i.customer_id=c.id AND i.status='created_hold'
            WHERE c.id=%s AND c.excluded=1 AND c.status='待背调' AND c.exclude_reason=%s
            AND c.source_primary='Customer Intake' AND COALESCE(c.merged_into,'')=''
            ORDER BY i.created_at NULLS FIRST LIMIT 1""",cid,INTAKE.HOLD).fetchone()
        return dict(row) if row else None

    def has_outbox(self,cid):
        return self._read("SELECT 1 FROM email_outbox WHERE customer_id=%s LIMIT 1",cid).fetchone()

    def contact(self,cid,ct):
        return self._read("SELECT "+CONTACT+" FROM contacts WHERE customer_id=%s AND id=%s",cid,ct).fetchone()

    def candidate_contacts(self,cid):
        return self._read("SELECT "+CONTACT+' FROM contacts WHERE customer_id=%s AND email IS NOT NULL ORDER BY id COLLATE "C"',cid).fetchall()

    def mx_blocked(self,addr):
        return self._read("SELECT 1 FROM crm_qev_verifications WHERE email=%s AND status='mx_blocked'",addr).fetchone()

    def bounced(self,addr):
        return self._read("SELECT 1 FROM events WHERE lower(trim(COALESCE(bounce_addr,'')))=%s LIMIT 1",str(addr).lower().strip()).fetchone()

    def related_domains(self,cid):
        return self._read("""SELECT source,email FROM contacts WHERE customer_id=%s AND source LIKE %s
            AND email IS NOT NULL AND verify_result NOT IN ('退信','无MX','语法非法','封禁')""",cid,"Agent官网研究:%").fetchall()

    def research_job(self,cid):
        return self._read("SELECT id FROM crm_intake_research_jobs WHERE customer_id=%s ORDER BY created_at DESC NULLS LAST LIMIT 1",cid).fetchone()

    def research_seen(self,rid,ref):
        return self._read("""SELECT 1 FROM change_log WHERE entity='crm_intake_research_jobs'
            AND entity_id=%s AND field='qev_invalid_replacement' AND new_value=%s""",rid,ref).fetchone()

    def retry_research(self,rid,stamp):
        return self._read("""UPDATE crm_intake_research_jobs SET status='retry',due_at=%s,
            last_error='qev_invalid_alternative_source_research',updated_at=%s
            WHERE id=%s AND status IN ('done','needs_human','auto_deferred','evidence_exhausted')""",stamp,stamp,rid).rowcount

    def move(self,j,stage,reason,ct,due,stamp):
        return self._read("""UPDATE crm_intake_trial_jobs SET stage=%s,last_error=%s,contact_id=COALESCE(%s,contact_id),
            next_attempt_at=%s,updated_at=%s WHERE customer_id=%s AND stage=%s
            AND COALESCE(last_error,'')=%s AND outbox_id IS NULL""",stage,reason,ct,due,stamp,j["customer_id"],j["stage"],j["last_error"] or "").rowcount

    def audit_row(self,record):
        if record["actor"]!=D.ACTOR or (record["entity"],record["field"]) not in (
                ("crm_intake_trial_jobs","dependency_state"),("crm_intake_research_jobs","qev_invalid_replacement")):
            raise ValueError("Unexpected Intake dependency audit")
        super().audit_row(record)

    def admit(self,addr,cid,ct):
        return _replay_gate(self.conn,addr,cid,ct,repo=self.qev_repo,evidence=self.identity,root=self.root)


def reconcile_isolated(pool,*,configured_path,limit=200,only_customer=None):
    if os.environ.get("CRM_TEST_MODE")!="1" or pool.role!=ROLE:raise PermissionError("Private Intake dependency role required")
    from postgres_worker_preflight import missing_prerequisites
    from postgres_writer_consistency import acquire
    root=private_directory(configured_path,allow_missing_leaf=True)
    with pool.transaction(read_only=True) as c:
        IntakeDependencyEvidence(c)
        if missing_prerequisites(c,"intake_dependency"):raise PermissionError("Missing Intake dependency privileges")
        if not c.execute("SELECT has_function_privilege(current_user,'p3_prospect.lock_recovery_writer_facts()','EXECUTE')").fetchone()[0]:
            raise PermissionError("Missing Intake fact fence")
    with pool.transaction() as c:
        port=IntakePort(c,root,only_customer)
        port.qev_repo.admission_lock()
        acquire(c)
        return D.reconcile_qev(c,limit=max(1,min(int(limit),200)),repository=port)
