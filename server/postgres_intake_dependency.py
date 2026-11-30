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
CUSTOMER=",".join(dict.fromkeys((PROJECTIONS["customers"]+",profile_md,updated_at,norm_name").split(",")))
CONTACT=",".join(dict.fromkeys((PROJECTIONS["contacts"]+",phone,wechat,is_primary").split(",")))
PROGRESS_FIELDS={"intake_progress_customer":CUSTOMER,"intake_progress_link":"created_at,source,official_contact_email,official_contact_url","intake_progress_job":"id,status,attempts,due_at,last_error,result_json,updated_at"}
PROGRESS_KEYS=frozenset(k for k in QUERIES if k.startswith("intake_progress_"))
SHARED_KEYS=frozenset(("shared_stored","shared_source_rows","shared_source_table"))
GRANTS={t:{"SELECT":cols} for t,cols in READS.items()}
GRANTS.update({
    "customers":{"SELECT":CUSTOMER},
    "contacts":{"SELECT":CONTACT},
    "events":{"SELECT":"bounce_addr"},
    "crm_intake_trial_jobs":{"SELECT":None,"UPDATE":"stage,last_error,contact_id,next_attempt_at,updated_at,outbox_id,attempts","INSERT":"customer_id,stage,next_attempt_at,updated_at"},
    "crm_intake_research_jobs":{"SELECT":"id,customer_id,created_at,status,attempts,due_at,last_error,result_json,updated_at","UPDATE":"status,due_at,last_error,updated_at"},
    "crm_qev_verifications":{"SELECT":None,"INSERT":"email,status,next_due_at,updated_at,reason,checked_at","UPDATE":"status,next_due_at,updated_at,reason,checked_at"},
    "crm_qev_api_audit":{"SELECT":"id,email,requested_at,result,reason,status_code"},
    "crm_qev_api_evidence":{"SELECT":"audit_id,provider_verdict,technical_error,completed_at"},
})
GRANTS["crm_customer_intake"]["SELECT"]+=",official_contact_email,official_contact_url"
GRANTS["crm_procurement_research"]={"SELECT":"customer_id,status,attempt_count,next_due_at,last_error,updated_at","UPDATE":"next_due_at,last_error,updated_at"}
GRANTS["crm_card_application_evidence"]={"SELECT":None}
GRANTS["discovery_source_registry"]={"SELECT":PROJECTIONS["discovery_source_registry"]}
GRANTS["products"]={"SELECT":"code"}
GRANTS["discovery_products"]={"SELECT":"product_code,is_active"}
GRANTS["provider_call_audit"]={"SELECT":"customer_id,task_name,started_at,error,receipt_source,receipt_id"}
GRANTS["approval_runtime_config"]={"SELECT":"id,configured,payload"}
GRANTS["crm_users"]={"SELECT":"id,display_name,role,status"}
for _table,_cols in (("email_outbox","customer_id,approval_status,status,sales_owner_user_id,review_held_at"),
                     ("whatsapp_outbox","customer_id,approval_status,status")):
    GRANTS[_table]={"SELECT":",".join(dict.fromkeys((GRANTS.get(_table,{}).get("SELECT","")+","+_cols).strip(",").split(",")))}
from postgres_recovery_history import READS as HISTORY_READS
for _table,_cols in HISTORY_READS.items():
    GRANTS[_table]={"SELECT":",".join(dict.fromkeys((GRANTS.get(_table,{}).get("SELECT","")+","+_cols).strip(",").split(",")))}
for _table,_cols in (("events","customer_id,direction,event_type"),("email_outbox","created_at"),
                     ("whatsapp_outbox","sent_event_id,extension_status")):
    GRANTS[_table]["SELECT"]=",".join(dict.fromkeys((GRANTS[_table]["SELECT"]+","+_cols).split(",")))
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

    def _lookup(self,key,*args):
        if key not in PROGRESS_KEYS|SHARED_KEYS|{"original_material_rows","original_card_email_rows"}:
            raise PermissionError("Unexpected Intake dependency query")
        sql=QUERIES[key][1]
        if key in PROGRESS_FIELDS:sql=sql.replace("SELECT *","SELECT "+PROGRESS_FIELDS[key],1)
        return self._read(sql,*args)

    def _query(self,key,*args):return self._lookup(key,*args)

    def approval_store(self):
        from approval_repository import PostgresApprovalRepository
        return PostgresApprovalRepository(self.conn)

    def prepare_trial_jobs(self,stamp,hold,revision):
        self._read("""INSERT INTO crm_intake_trial_jobs(customer_id,stage,next_attempt_at,updated_at)
            SELECT i.customer_id,'pending',%s,%s FROM crm_customer_intake i JOIN customers c ON c.id=i.customer_id
            WHERE i.status='created_hold' AND c.excluded=1 AND c.status='待背调' AND c.exclude_reason=%s
            AND c.source_primary='Customer Intake' ON CONFLICT(customer_id) DO NOTHING""",stamp,stamp,hold)
        self._read("""UPDATE crm_intake_trial_jobs SET stage='pending',next_attempt_at=%s,last_error=%s,updated_at=%s
            WHERE stage='needs_human' AND attempts<3 AND last_error IN
                ('copy_generation:provider_copy_rejected','copy_generation:provider_copy_rejected_cached')""",stamp,revision,stamp)

    def normalize_trial_deadline(self,stamp):
        self._read("""WITH deadlines AS (
            SELECT customer_id,min(CASE WHEN pg_input_is_valid(created_at,'timestamp')
                THEN to_char(created_at::timestamp+interval '30 minutes','YYYY-MM-DD HH24:MI:SS') END) AS deadline
            FROM crm_customer_intake WHERE status='created_hold' GROUP BY customer_id)
            UPDATE crm_intake_trial_jobs j SET next_attempt_at=greatest(d.deadline,%s),updated_at=%s
            FROM deadlines d WHERE j.customer_id=d.customer_id AND j.stage='retry'
                AND j.next_attempt_at>%s AND j.next_attempt_at>d.deadline""",stamp,stamp,stamp)

    def trial_rows(self,stamp,target):
        return self._read("""SELECT t.* FROM crm_intake_trial_jobs t
            WHERE t.stage IN ('pending','retry','manual_first_touch_authorized','preflight_redraft',
                'grade_redraft','inplace_grade_redraft','inplace_natural_redraft','named_priority_redraft','card_first_touch_pending')
            AND (t.next_attempt_at<=%s OR t.stage IN ('manual_first_touch_authorized','preflight_redraft',
                'grade_redraft','inplace_grade_redraft','inplace_natural_redraft','card_first_touch_pending'))
            AND (%s::text IS NULL OR t.customer_id=%s)
            ORDER BY CASE WHEN t.stage='named_priority_redraft' THEN -7
                WHEN t.stage='card_first_touch_pending' THEN -6 WHEN t.stage='inplace_natural_redraft' THEN -4
                WHEN t.stage='inplace_grade_redraft' THEN -3 WHEN t.stage='grade_redraft' THEN -2
                WHEN t.stage='preflight_redraft' THEN -1
                WHEN t.last_error IN ('employee_sender_binding_policy_recovered','owner_approval_capacity_recovered',
                    'personal_signature_db_check_recovered','sender_aware_copy_policy_recovered') THEN 0 ELSE 1 END,
                t.next_attempt_at NULLS FIRST,t.customer_id COLLATE "C" """,stamp,target,target).fetchall()

    def mark_trial(self,cid,stage,error,ct,outbox,due,stamp):
        return self._read("""UPDATE crm_intake_trial_jobs SET stage=%s,last_error=%s,
            contact_id=COALESCE(%s,contact_id),outbox_id=COALESCE(%s,outbox_id),
            next_attempt_at=%s,updated_at=%s WHERE customer_id=%s""",stage,error,ct,outbox,due,stamp,cid).rowcount

    def category_rows(self,owner,*,due_only,limit,stamp):
        sql="""SELECT j.customer_id,c.owner_user_id,c.country,c.domain,r.id research_id,
            r.status research_status,r.attempts,r.last_error research_error
            FROM crm_intake_trial_jobs j JOIN customers c ON c.id=j.customer_id
            LEFT JOIN crm_intake_research_jobs r ON r.customer_id=c.id
            WHERE j.stage='category_evidence_waiting' AND j.outbox_id IS NULL
            AND c.source_primary='Customer Intake' AND c.excluded=1 AND c.status='待背调'
            AND c.exclude_reason=%s AND COALESCE(c.merged_into,'')=''"""
        args=(INTAKE.HOLD,)
        if owner is not None:sql+=" AND c.owner_user_id=%s";args+=(owner,)
        if self.only_customer is not None:sql+=" AND j.customer_id=%s";args+=(self.only_customer,)
        if due_only:
            sql+=" AND (j.next_attempt_at<=%s OR c.updated_at>j.updated_at OR r.updated_at>j.updated_at)"
            args+=(stamp,)
        sql+=' ORDER BY j.next_attempt_at NULLS FIRST,j.customer_id COLLATE "C"'
        if limit is not None:sql+=" LIMIT %s";args+=(limit,)
        return self._read(sql,*args).fetchall()

    def trial_job(self,cid):return self._read("SELECT * FROM crm_intake_trial_jobs WHERE customer_id=%s",cid).fetchone()

    def wake_procurement(self,cid,stamp):
        return self._read("""UPDATE crm_procurement_research SET next_due_at=%s,last_error='intake_business_evidence_ready',updated_at=%s
            WHERE customer_id=%s AND status='deferred' AND last_error LIKE %s""",stamp,stamp,cid,"intake_business_%_missing").rowcount

    def category_seen(self,rid,kind):
        fields={"country":["v3_intake_country_recheck"],"industry":["v3_intake_category_refresh","official_sector_catalogue_recovery"],
                "any":["v3_intake_country_recheck","v3_intake_category_refresh","official_sector_catalogue_recovery"]}[kind]
        return self._read("SELECT 1 FROM change_log WHERE entity='crm_intake_research_jobs' AND entity_id=%s AND field=ANY(%s)",rid,fields).fetchone()

    def category_retry(self,rid,stamp,kind):
        reason={"country":"v3_intake_country_recheck","industry":"official_sector_catalogue_retry"}[kind]
        return self._read("""UPDATE crm_intake_research_jobs SET status='retry',due_at=%s,updated_at=%s,last_error=%s
            WHERE id=%s AND status='done'""",stamp,stamp,reason,rid).rowcount

    def category_checkpoint(self,cid,next_at,stamp):
        return self._read("""UPDATE crm_intake_trial_jobs SET next_attempt_at=%s,updated_at=%s
            WHERE customer_id=%s AND stage='category_evidence_waiting'""",next_at,stamp,cid).rowcount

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

    def entry(self,cid,*,manually_authorized=False):
        if manually_authorized:
            row=self._read("SELECT "+",".join("c."+x for x in CUSTOMER.split(","))+""",i.created_at AS intake_created_at
                FROM customers c JOIN crm_customer_intake i ON i.customer_id=c.id AND i.status='created_hold'
                WHERE c.id=%s AND c.excluded=0 AND c.status='待开发' AND COALESCE(c.exclude_reason,'')=''
                AND c.source_primary='Customer Intake' AND COALESCE(c.merged_into,'')=''
                ORDER BY i.created_at NULLS FIRST LIMIT 1""",cid).fetchone()
            return dict(row) if row else None
        row=self._read("SELECT "+",".join("c."+x for x in CUSTOMER.split(","))+""",i.created_at AS intake_created_at
            FROM customers c JOIN crm_customer_intake i ON i.customer_id=c.id AND i.status='created_hold'
            WHERE c.id=%s AND c.excluded=1 AND c.status='待背调' AND c.exclude_reason=%s
            AND c.source_primary='Customer Intake' AND COALESCE(c.merged_into,'')=''
            ORDER BY i.created_at NULLS FIRST LIMIT 1""",cid,INTAKE.HOLD).fetchone()
        return dict(row) if row else None

    def _relation(self,table):
        if table not in HISTORY_READS:raise ValueError("Unexpected Intake history relation")
        row=self._read("""SELECT n.nspname,c.relkind FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
            WHERE c.oid=pg_catalog.to_regclass(%s)""",table).fetchone()
        if not row or tuple(row)!=("p3_prospect","r"):raise PermissionError("Missing Intake history relation")

    def history_store(self):
        from postgres_recovery_history import HistoryPort
        return HistoryPort(self)

    def trial_history(self,cid,recipient,*,knowledge):
        from postgres_recovery_history import IsolatedKnowledge
        import lanjing_initial_outreach_service as FIRST
        if type(knowledge) is not IsolatedKnowledge or knowledge.path.parent!=self.root.parent.resolve():
            raise PermissionError("Explicit same-cluster historical archive required")
        return FIRST._facts(self.conn,cid,recipient,require_link=False,
                            repository=self.history_store(),knowledge=knowledge)

    def card_business_notes(self,cid):
        return self._read("""SELECT notes FROM crm_customer_intake WHERE customer_id=%s AND status='created_hold'
            ORDER BY created_at DESC NULLS LAST LIMIT 5""",cid).fetchall()

    def trial_duplicate(self,customer):
        return self._read("""SELECT id FROM customers WHERE id<>%s AND COALESCE(merged_into,'')=''
            AND (lower(trim(coalesce(domain,'')))=lower(trim(%s))
            OR (COALESCE(norm_name,'')<>'' AND norm_name=%s)) LIMIT 2""",
            customer["id"],customer.get("domain"),customer.get("norm_name") or "").fetchall()

    def trial_shared_recipient(self,cid,email):
        return self._read("""SELECT 1 FROM contacts ct JOIN customers cu ON cu.id=ct.customer_id
            WHERE ct.customer_id<>%s AND lower(trim(ct.email))=lower(trim(%s))
            AND COALESCE(cu.merged_into,'')='' LIMIT 1""",cid,email).fetchone()

    def has_touch(self,cid):
        from approval_evidence_repository import TOUCH
        for stmt in TOUCH:
            sql,args=stmt.bind({"cid":cid},dialect="postgresql")
            self.identity._check()
            if self.conn.execute(sql,args).fetchone():return True
        return False

    def trial_active_draft(self,cid):
        r=self._read("""SELECT id,status FROM email_outbox WHERE customer_id=%s AND status NOT IN
            ('sent','sent_archive_failed','cancelled') AND NOT (status='failed' AND smtp_status='preflight_refused'
              AND delivery_status='blocked_before_smtp' AND sent_at IS NULL AND smtp_message_id IS NULL)
            ORDER BY created_at DESC NULLS LAST LIMIT 1""",cid).fetchone()
        return dict(r) if r else None

    def trial_other_draft(self,cid,eid):
        return self._read("""SELECT 1 FROM email_outbox WHERE customer_id=%s AND id<>%s AND status NOT IN
            ('sent','sent_archive_failed','cancelled') AND NOT (status='failed' AND smtp_status='preflight_refused'
              AND delivery_status='blocked_before_smtp' AND sent_at IS NULL AND smtp_message_id IS NULL) LIMIT 1""",cid,eid).fetchone()

    def trial_pending_whatsapp(self,cid):
        return bool(self._read("SELECT 1 FROM whatsapp_outbox WHERE customer_id=%s AND status NOT IN ('sent','cancelled') LIMIT 1",cid).fetchone())

    def original_contact(self,cid,email):
        return self._read("SELECT "+CONTACT+" FROM contacts WHERE customer_id=%s AND lower(trim(email))=%s",cid,email).fetchone()

    def allocate_original_contact(self):
        from postgres_display_ids import next_display_id
        return next_display_id(self.conn,"contacts")

    def insert_original_contact(self,ct,cid,lead,note):
        self._read("SELECT insert_intake_original_contact(%s,%s,%s,%s,%s,%s,%s)",ct,cid,lead["name"],lead["role"],lead["email"],lead["source"],note)

    def update_original_contact(self,old,cid,source,note,*,verified):
        return self._read("SELECT update_intake_original_contact(%s,%s,%s,%s,%s,%s)",old["id"],cid,old.get("source") or "",source,note,verified).fetchone()[0]

    def original_contact_audit(self,record):
        if (record["entity"],record["field"],record["actor"])!=("contacts","source","lanjing_intake_trial_worker"):
            raise ValueError("Unexpected original-contact audit")
        return super().audit_row(record)

    def trial_mx_pass(self,contact,cid,pending,note,stamp):
        from lanjing_intake_trial_service import CARD_IMPORT_AUDITS,IMPORT_DNC_REPAIR_REASON,SOURCE_CLEAR_ACTOR,SOURCE_CLEAR_REASON
        return self._read("SELECT verify_intake_trial_mx(%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            contact["id"],cid,pending,note,stamp,int(bool(contact.get("_original_first"))),
            list(CARD_IMPORT_AUDITS),IMPORT_DNC_REPAIR_REASON,[SOURCE_CLEAR_ACTOR,SOURCE_CLEAR_REASON]).fetchone()[0]

    def trial_mx_invalid(self,cid,ct,outcome):
        return self._read("SELECT invalidate_intake_trial_mx(%s,%s,%s)",cid,ct,outcome).fetchone()[0]

    def trial_mx_attempt(self,cid):
        return self._read("UPDATE crm_intake_trial_jobs SET attempts=attempts+1 WHERE customer_id=%s",cid).rowcount

    def trial_audit(self,record):
        if (record["entity"],record["field"])!=("contacts","verify_result") or record["actor"] not in ("lanjing_parallel_person_verifier","lanjing_research_verifier"):
            raise ValueError("Unexpected Intake trial audit")
        return super().audit_row(record)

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
                ("crm_intake_trial_jobs","dependency_state"),("crm_intake_research_jobs","qev_invalid_replacement"),
                ("crm_intake_research_jobs","v3_intake_country_recheck"),("crm_intake_research_jobs","v3_intake_category_refresh")):
            raise ValueError("Unexpected Intake dependency audit")
        super().audit_row(record)

    def admit(self,addr,cid,ct):
        return _replay_gate(self.conn,addr,cid,ct,repo=self.qev_repo,evidence=self.identity,root=self.root)


def reconcile_isolated(pool,*,configured_path,limit=200,only_customer=None,business=False,receipt_root=None):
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
        if business:return D.reconcile_business(c,limit=max(1,min(int(limit),3)),repository=port,receipt_root=receipt_root)
        return D.reconcile_qev(c,limit=max(1,min(int(limit),200)),repository=port)
