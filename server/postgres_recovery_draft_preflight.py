"""Read-only recovery draft prerequisites, including real signed mock receipt.

Not an AI generation permit, a draft writer or an approval/dispatch entry.
The later write transaction must revalidate; snapshots do not reserve work.
"""
import os
import httpx
from postgres_qev_gate import RecoveryDraftEvidence,GenericPrewriteEvidence,RecoveryClaimEvidence,RecoverySwapEvidence
from postgres_recipient_purpose_evidence import PurposeEvidence, READS, MAIL
from postgres_qev_recovery import GRANTS as RECOVERY_GRANTS
from mailbox_identity_repository import IdentityRepository
from postgres_worker_preflight import missing_prerequisites
import lanjing_qev_contact_recovery as R
import lanjing_recipient_purpose_recovery as P
import multi_sales_step4_transport as STEP4
from prospect_promotion_repository import PromotionRepository, QUERIES
from approval_repository import PostgresApprovalRepository
import approval_budget_service as BUDGET
import multi_sales_email_policy as SENDER
import lanjing_generic_recipient_review as GENERIC
import prospect_first_touch_v3 as PFT
import prospect_first_touch_qev as QDEP
import prospect_procurement_first_v3 as PROC
from postgres_recovery_lifecycle import LifecycleReadPort

MAIL_FIELDS=MAIL+",created_at,updated_at"
GRANTS={t:ops["SELECT"] for t,ops in RECOVERY_GRANTS.items() if "SELECT" in ops}
for t,cols in READS.items():
    if t not in GRANTS:GRANTS[t]=cols
    elif GRANTS[t] is not None:GRANTS[t]=",".join(dict.fromkeys((GRANTS[t]+","+cols).split(",")))
GRANTS["email_outbox"]=",".join(dict.fromkeys((GRANTS["email_outbox"]+","+MAIL_FIELDS).split(",")))
GRANTS["email_outbox"]+=",smtp_status,delivery_status"
GRANTS["customers"]+=",tz,country,source_ref,exclude_reason,stop_reason,stop_note,notes,last_touch_at"
GRANTS["contacts"]+=",email_status"
GRANTS["tasks"]+=",processing_state,next_worker_at,note,created_at,inferred_task_type,trigger_at,updated_at,due_date"
GRANTS["whatsapp_outbox"]+=",id,approval_status,updated_at"
GRANTS["events"]+=",id,occurred_at_bj,channel"
GRANTS["change_log"]+=",changed_at,new_value"
GRANTS["sales_opportunities"]="id,customer_id,stage,updated_at"
GRANTS["task_gates"]="task_id,status"
GRANTS["approval_runtime_config"]="id,configured,payload"
GRANTS["crm_user_preferences"]="user_id,default_email_account_id"
GRANTS["email_account_signatures"]="account_id,signature_text,signature_html,version,show_logo"
GRANTS["prospect_candidates"]="id,company_name,domain,website,country,crm_customer_id,discovery_status"
GRANTS["prospect_contacts"]="id,candidate_id,email,name,job_title,department,source_type,source_url,source_text,role_type,verification_status,linkedin,is_gateway,gateway_reason,role_reason"
GRANTS["prospect_evidence"]="id,candidate_id,evidence_type,source_url,created_at,raw_text"
GRANTS["crm_procurement_research"]="customer_id,status,attempt_count,next_due_at,last_error,queries_json"
GRANTS["crm_users"]="id,username,role,status,display_name"
GRANTS["lanjing_generic_prewrite_reviews"]="customer_id,recipient,started_at,deadline_date,base_research_attempts,state,updated_at"
GRANTS["provider_call_audit"]="customer_id,task_name,started_at,status,receipt_source,receipt_id"
GRANTS["provider_copy_yield"]="customer_id,task_name,evidence_hash,last_outcome,reason,rejected_count,last_attempt_at,next_retry_at"
# Original V3 first-touch readiness needs these fixed source projections.
GRANTS["tasks"]+=",action,opportunity_id"
GRANTS["customers"]+=",name"
GRANTS["prospect_candidates"]+=",buyer_fit,country_validation_status"
GRANTS["prospect_evidence"]+=",source_title,confidence,provenance,metadata_json"
GRANTS["crm_prospect_research_snapshots"]="customer_id,snapshot_json"
GRANTS["prospect_product_matches"]="id,candidate_id,product_code,match_type,match_score,reason,evidence_count,created_at,updated_at"
GRANTS["discovery_products"]="product_code,category,exact_keywords_json,generic_keywords_json,application_keywords_json,buyer_type_keywords_json,negative_keywords_json,is_active,created_at,updated_at"
GRANTS["discovery_source_registry"]="id,source_type,source_name,entry_url,country,provider_type,is_enabled,is_public,source_only,priority"
PREWRITE_WRITES={"INSERT":GRANTS["lanjing_generic_prewrite_reviews"],"UPDATE":"state,updated_at"}
GRANTS["channel_accounts"]="id,company_id,channel,address_normalized,enabled,verification_status"
GRANTS["user_channel_bindings"]="user_id,account_id,permission,active"
GRANTS["mailbox_transport_profiles"]="mailbox_account_id,transport_key,status"
# Not needed for the local preflight: no notification/event writes,
# provider secrets or full account credentials.
for t in ("crm_notifications","crm_contact_recovery_events","crm_qev_api_evidence","crm_qev_api_audit"):
    GRANTS.pop(t,None)
GRANTS={t:(",".join(dict.fromkeys(cols.split(","))) if cols else cols) for t,cols in GRANTS.items()}


class ReceiptIdentityStore(IdentityRepository):
    full_registry=True
    def __init__(self,port):
        super().__init__(port.conn,dialect="postgresql")
        self.port=port
    def execute(self,statement,**values):
        self.port.identity._check()
        return super().execute(statement,**values)
    def account(self,uid,account):
        return self.port._read("""SELECT c.id,c.company_id,c.channel,c.address_normalized,c.enabled,c.verification_status,
          b.permission,b.active binding_active,u.status user_status,p.transport_key endpoint,p.status transport_status
          FROM channel_accounts c JOIN user_channel_bindings b ON b.account_id=c.id AND b.user_id=%s
          JOIN crm_users u ON u.id=b.user_id LEFT JOIN mailbox_transport_profiles p ON p.mailbox_account_id=c.id
          WHERE c.id=COALESCE(CAST(%s AS text),(SELECT default_email_account_id FROM crm_user_preferences WHERE user_id=%s)) AND c.company_id='LANJING' AND c.channel='email'""",uid,account,uid).fetchone()


    def sender_user(self,uid):
        return self.port._read("SELECT display_name,status FROM crm_users WHERE id=%s",uid).fetchone()
    def signature(self,account):
        return self.port._read("SELECT "+GRANTS["email_account_signatures"]+" FROM email_account_signatures WHERE account_id=%s",account).fetchone()


class ProcurementReadPort(PromotionRepository):
    """Fixed original procurement queries; no arbitrary writes or allocation."""
    def __init__(self,port):
        super().__init__(port.conn,dialect="postgresql")
        self.port=port
    def _lookup(self,key,*args):
        self.port.identity._check()
        projections={"procurement_row":"crm_procurement_research","procurement_contacts":"contacts",
                     "official_accepted_contact":"prospect_contacts","post_existing_tasks":"tasks","post_email_outbox":"email_outbox","post_whatsapp_outbox":"whatsapp_outbox","post_candidate":"prospect_candidates","post_customer":"customers"}
        allowed={"post_link_table","post_link","procurement_customer_source","procurement_held_tasks",
                 "procurement_post","procurement_business_block","official_named_pages","post_inbound","post_inbound_events","post_communication","category_pages","shared_source_table","shared_source_rows","shared_stored",*projections}
        if key not in allowed:raise PermissionError("Procurement read-only query required")
        if key=="post_link_table":
            if args[0] not in ("prospect_candidates","crm_procurement_research","crm_qev_verifications"):
                raise PermissionError("Unknown procurement relation")
            self.port._relation(args[0])
        sql=QUERIES[key][1]
        if key in projections:sql=sql.replace("SELECT *","SELECT "+GRANTS[projections[key]],1)
        return self.port._read(sql,*args)
    def _query(self,key,*args):
        from prospect_score_repository import QUERIES as SCORE
        projections={"candidate":"prospect_candidates","matches":"prospect_product_matches","active_code":"discovery_products"}
        if key in (*projections,"original_pages","semantic_verdict"):
            self.port.identity._check()
            sql=SCORE[key][1]
            if key in projections:sql=sql.replace("SELECT *","SELECT "+GRANTS[projections[key]],1)
            return self.port._read(sql,*args)
        return self._lookup(key,*args)


class GenericPrewriteRequired(NotImplementedError):
    """A read snapshot cannot start or advance the generic mailbox ledger."""


class RecoveryDraftPort(PurposeEvidence):
    evidence_type=RecoveryDraftEvidence
    read_only="on"
    def __init__(self,conn):
        super().__init__(conn,identity=self.evidence_type(conn))
        if conn.execute("SHOW transaction_read_only").fetchone()[0]!=self.read_only:
            raise PermissionError("Read-only recovery draft snapshot required")
        for table in GRANTS:self._relation(table)
        # The mapped schema has no legacy message_id column. If a future
        # schema adds it, never silently omit that original immutable guard.
        if conn.execute("""SELECT 1 FROM pg_catalog.pg_attribute
            WHERE attrelid=pg_catalog.to_regclass('email_outbox')
              AND attname='message_id' AND attnum>0 AND NOT attisdropped""").fetchone():
            raise RuntimeError("Recovery draft projection requires message_id migration")
        self.identity_store=ReceiptIdentityStore(self)
        self.procurement=ProcurementReadPort(self)
        self.lifecycle=LifecycleReadPort(self)

    def _prewrite_row(self,cid,addr):
        return self._read("SELECT "+GRANTS["lanjing_generic_prewrite_reviews"]+" FROM lanjing_generic_prewrite_reviews WHERE customer_id=%s AND recipient=%s",cid,addr).fetchone()
    def prewrite_review(self,cid,addr,start,deadline,stamp):
        row=self._prewrite_row(cid,addr)
        if row is None:raise GenericPrewriteRequired("generic_prewrite_ledger_write_not_integrated")
        return row
    def completed_research(self,cid,start):
        row=self._read("""SELECT COUNT(DISTINCT receipt_id) FROM provider_call_audit
            WHERE customer_id=%s AND task_name='discover_procurement_contacts_v1'
              AND started_at>=%s AND status='completed' AND receipt_source IN ('new_codex_execution','new_http_execution','new_antigravity_execution')
              AND COALESCE(receipt_id,'')<>''""",cid,str(start or "")[:10]).fetchone()
        return min(GENERIC.RESEARCH_ATTEMPT_LIMIT,max(0,int(row[0] or 0)))
    def prewrite_ready(self,cid,addr,stamp):
        raise GenericPrewriteRequired("generic_prewrite_ledger_write_not_integrated")
    def recipient(self,cid,email):
        return self._read("SELECT "+GRANTS["contacts"]+" FROM contacts WHERE customer_id=%s AND lower(trim(email))=%s ORDER BY id COLLATE \"C\" LIMIT 1",cid,str(email or "").strip().lower()).fetchone()
    def eligible_contacts(self,cid):
        return self._read("SELECT "+GRANTS["contacts"]+" FROM contacts WHERE customer_id=%s AND is_do_not_send=0",cid)
    def recipient_used(self,cid,email):
        return self._read("""SELECT 1 FROM email_outbox WHERE customer_id=%s AND lower(trim(to_addr))=%s
          AND status IN ('draft','awaiting_approval','approved','scheduled','sending','sent','sent_archive_failed') LIMIT 1""",cid,str(email).strip().lower()).fetchone()
    def open_task_gate(self,tid):
        return bool(self._read("SELECT 1 FROM task_gates WHERE task_id=%s AND status='open' LIMIT 1",tid).fetchone())
    def first_touch_dependency(self,job,customer,person):
        cid=job["customer_id"]
        if PFT.outboxes(self.conn,cid,repository=self.procurement):return None
        previous=PFT.tasks(self.conn,cid,repository=self.procurement)
        if not previous:return None
        if len(previous)!=1 or not QDEP.active(previous[0]) or not QDEP._safe(self.conn,previous[0],customer,repository=self):
            raise RuntimeError("original_first_touch_dependency_not_ready")
        dep=QDEP.active(previous[0])
        if dep["email"]!=job["failed_email"] or dep["owner"]!=job["owner_user_id"]:
            raise RuntimeError("original_first_touch_dependency_mismatch")
        if not PROC.admission(self.conn,cid,person,repository=self.procurement,evidence=self.identity)["allowed"]:
            raise RuntimeError("alternative_procurement_route_not_ready")
        return previous[0]
    def provider_owner_store(self):
        from provider_audit_repository import ProviderAuditRepository
        return ProviderAuditRepository(self.conn,dialect="postgresql")
    def approval_store(self):
        if not hasattr(self,"_approval_store"):self._approval_store=PostgresApprovalRepository(self.conn)
        return self._approval_store
    def first_touch_customer(self,cid):
        return self._read("SELECT "+GRANTS["customers"]+" FROM customers WHERE id=%s",cid).fetchone()
    def product_research_snapshot(self,cid):
        return self._read("SELECT snapshot_json FROM crm_prospect_research_snapshots WHERE customer_id=%s",cid).fetchone()
    def active_first_touch_draft(self,cid):
        return self._read("""SELECT id,status FROM email_outbox WHERE customer_id=%s
          AND status NOT IN ('sent','sent_archive_failed','cancelled') AND NOT (
          status='failed' AND smtp_status='preflight_refused'
          AND delivery_status='blocked_before_smtp' AND sent_at IS NULL AND smtp_message_id IS NULL)
          ORDER BY created_at DESC NULLS LAST LIMIT 1""",cid).fetchone()
    def first_touch_qev_snapshot(self,cid,person):
        from temporary_delivery_policy import cooldown
        QEV=R.QEV
        addr=QEV.normalize(person.get("email"))
        if not addr:return {"allowed":False,"reason":"qev_email_syntax_invalid"}
        stamp=QEV._now().strftime("%Y-%m-%d %H:%M:%S")
        wait=cooldown(self.conn,addr,stamp,repository=self.identity)
        if wait:return {"allowed":False,**wait}
        row=self.qev_repo.query("verification",addr).fetchone()
        result,history_to_store=QEV._gate_existing_decision(self.conn,addr,row,customer_id=cid,
            contact_id=person["id"],now=stamp,repository=self.identity)
        # A snapshot cannot materialize an intent or queue a new address.
        # Do not grant generation on evidence requiring a durable write.
        if history_to_store or result is None:
            return {"allowed":False,"reason":"qev_verification_pending","requires_qev_worker":True}
        return result
    def job(self,jid):return self._read("SELECT * FROM crm_contact_recovery_jobs WHERE id=%s",jid).fetchone()
    def writing_contact(self,job):
        return self._read("SELECT "+GRANTS["contacts"]+" FROM contacts WHERE id=%s AND customer_id=%s",job["selected_contact_id"],job["customer_id"]).fetchone()
    def recent_mail(self,cid):
        return self._read("SELECT "+MAIL_FIELDS+" FROM email_outbox WHERE customer_id=%s ORDER BY created_at DESC NULLS LAST,id COLLATE \"C\" DESC LIMIT 30",cid)
    def parent(self,eid):return self._read("SELECT "+MAIL_FIELDS+" FROM email_outbox WHERE id=%s",eid).fetchone()
    def hold_audit(self,eid):
        return self._read("SELECT actor,reason FROM change_log WHERE entity='email_outbox' AND entity_id=%s AND field='review_held_at' ORDER BY id DESC LIMIT 1",eid).fetchone()
    def binding(self,uid,account):
        return self._read("SELECT permission,active FROM user_channel_bindings WHERE user_id=%s AND account_id=%s",uid,account).fetchone()
    def transport_profile(self,uid,eid):
        return self._read("""SELECT e.mailbox_account_id,p.transport_key FROM email_outbox e JOIN mailbox_transport_profiles p
          ON p.mailbox_account_id=e.mailbox_account_id WHERE e.id=%s AND e.sales_owner_user_id=%s""",eid,uid).fetchone()
    def owned_mail(self,uid,eid):
        return self._read("SELECT "+MAIL_FIELDS+" FROM email_outbox WHERE id=%s AND sales_owner_user_id=%s",eid,uid).fetchone()
    def owned_customer(self,uid,cid):
        return self._read("SELECT "+GRANTS["customers"]+" FROM customers WHERE id=%s AND owner_user_id=%s AND merged_into IS NULL",cid,uid).fetchone()
    def receipt_identity(self,eid,uid,account):
        return self._read("""SELECT e.id,u.username,u.role,u.status AS user_status,
          c.address_normalized,c.enabled,c.verification_status,c.company_id,c.channel,
          b.permission,b.active AS binding_active,p.status AS transport_status,p.transport_key
          FROM email_outbox e JOIN crm_users u ON u.id=e.sales_owner_user_id
          JOIN channel_accounts c ON c.id=e.mailbox_account_id
          JOIN user_channel_bindings b ON b.account_id=c.id AND b.user_id=u.id
          LEFT JOIN mailbox_transport_profiles p ON p.mailbox_account_id=c.id
          WHERE e.id=%s AND e.sales_owner_user_id=%s AND e.mailbox_account_id=%s
          AND b.permission='owner' AND b.active=1 LIMIT 2""",eid,uid,account).fetchall()


class GenericPrewritePort(RecoveryDraftPort):
    """Only the original durable generic-recipient ledger is writable."""
    evidence_type=GenericPrewriteEvidence
    read_only="off"
    def prewrite_review(self,cid,addr,start,deadline,stamp):
        row=self._read("SELECT attempt_count FROM crm_procurement_research WHERE customer_id=%s",cid).fetchone()
        self._read("""INSERT INTO lanjing_generic_prewrite_reviews
            (customer_id,recipient,started_at,deadline_date,base_research_attempts,state,updated_at)
            VALUES(%s,%s,%s,%s,%s,'research',%s) ON CONFLICT(customer_id,recipient) DO NOTHING""",
            cid,addr,start,deadline,max(0,int(row[0] or 0)) if row else 0,stamp)
        return self._prewrite_row(cid,addr)
    def prewrite_ready(self,cid,addr,stamp):
        self._read("""UPDATE lanjing_generic_prewrite_reviews SET state='fallback_ready',updated_at=%s
            WHERE customer_id=%s AND recipient=%s AND state='research'""",stamp,cid,addr)


class RecoveryClaimPort(RecoveryDraftPort):
    evidence_type=RecoveryClaimEvidence
    read_only="off"
    def claim_first_touch(self,cid,tid,token,stamp,snapshot):
        self.identity._check()
        from psycopg.types.json import Jsonb
        return self.conn.execute("SELECT claim_ordinary_first_touch(%s,%s,%s,%s,%s)",(cid,tid,token,stamp,Jsonb(snapshot))).fetchone()[0]



class RecoverySwapPort(RecoveryClaimPort):
    evidence_type=RecoverySwapEvidence
    customer_fields=GRANTS["customers"]

    # Private original ordinary Intake constructor, sharing existing writer
    # identity, budget and generic recipient evidence reads.
    def check_trial_draft(self,customer,contact,task_id,draft):
        if os.environ.get("CRM_TEST_MODE")!="1" or not customer["id"].startswith("trial-draft-fixture-"):
            raise PermissionError("Explicit isolated Intake draft required")
        self.identity._check()
        meta=draft.get("metadata") or {}
        if meta.get("synthetic_fixture") is not True or any(meta.get(k) for k in (
                "owner_requested_preflight_recovery_source","owner_requested_deleted_first_touch_source",
                "owner_requested_grade_fit_recovery_source","inplace_quality_policy","replaces_unapproved_general_review")):
            raise PermissionError("Original ordinary Intake fixture required")
        row=self._read("SELECT customer_id,task_type,status,is_send,requires_approval FROM tasks WHERE id=%s",task_id).fetchone()
        if not row or tuple(row)!=(customer["id"],"first_touch","open",0,1):
            raise PermissionError("Intake draft task mismatch")
        fresh=self._read("SELECT customer_id,email FROM contacts WHERE id=%s",contact["id"]).fetchone()
        if not fresh or tuple(fresh)!=(customer["id"],contact["email"]):
            raise PermissionError("Intake draft contact mismatch")

    def existing_task_draft(self,tid):
        return self._read("SELECT id FROM email_outbox WHERE task_id=%s AND status NOT IN ('sent','cancelled') ORDER BY updated_at DESC NULLS LAST LIMIT 1",tid).fetchone()

    def customer_sent(self,cid):
        return self._read("SELECT 1 FROM email_outbox WHERE customer_id=%s AND status IN ('sent','sent_archive_failed') LIMIT 1",cid).fetchone()

    def manual_trial(self,cid):
        return self._read("SELECT 1 FROM crm_intake_trial_jobs WHERE customer_id=%s AND stage='manual_first_touch_authorized'",cid).fetchone()

    def allocate_trial_email(self):
        from postgres_display_ids import next_display_id
        return next_display_id(self.conn,"email_outbox")

    def insert_trial_email(self,eid,customer,contact,tid,draft,provider,ai,metadata,now):
        import json
        from postgres_recovery_draft_swap import INSERT
        row=dict(draft,id=eid,customer_id=customer["id"],contact_id=contact["id"],task_id=tid,
            references_json="[]",status="awaiting_approval",approval_status="awaiting_approval",
            created_at=now,updated_at=now,sales_owner_user_id=None,mailbox_account_id=None,
            sender_identity_hash=None,signature_snapshot_hash=None,
            ai_provider=provider.get("mode"),ai_model=provider.get("effective_model") or provider.get("model"),
            ai_prompt_version=ai.get("prompt_version") or provider.get("initial_outreach_prompt_version"),
            ai_context_hash=ai.get("context_hash"),ai_metadata_json=json.dumps(metadata,ensure_ascii=False))
        sql,args=INSERT.bind(row,dialect="postgresql")
        self.conn.execute(sql,args)

    def trial_parent(self,eid):
        return self._read("SELECT "+MAIL_FIELDS+",ai_provider FROM email_outbox WHERE id=%s",eid).fetchone()

    def freeze_copy(self,eid,text,html):
        self._read("SELECT freeze_trial_fixture(%s,'copy',%s,%s,NULL,NULL,NULL)",eid,text,html)

    def freeze_owner(self,eid,uid):
        self._read("SELECT freeze_trial_fixture(%s,'owner',%s,NULL,NULL,NULL,NULL)",eid,uid)

    def freeze_identity(self,eid,uid,account,sender_hash,sig_hash,content_hash):
        self._read("SELECT freeze_trial_fixture(%s,'identity',%s,%s,%s,%s,%s)",eid,uid,account,sender_hash,sig_hash,content_hash)

    def entry(self,cid,*,manually_authorized=False):
        from postgres_intake_dependency import IntakePort
        return IntakePort.entry(self,cid,manually_authorized=manually_authorized)

    def trial_duplicate(self,customer):
        from postgres_intake_dependency import IntakePort
        return IntakePort.trial_duplicate(self,customer)

    def trial_shared_recipient(self,cid,email):
        from postgres_intake_dependency import IntakePort
        return IntakePort.trial_shared_recipient(self,cid,email)

    def trial_active_draft(self,cid):
        from postgres_intake_dependency import IntakePort
        return IntakePort.trial_active_draft(self,cid)

    def trial_pending_whatsapp(self,cid):
        from postgres_intake_dependency import IntakePort
        return IntakePort.trial_pending_whatsapp(self,cid)

    def history_store(self):
        from postgres_recovery_history import HistoryPort
        return HistoryPort(self)

    def release_trial_hold(self,cid,stamp,hold):
        return self._read("SELECT release_trial_fixture(%s,%s,%s)",cid,stamp,hold).fetchone()[0]

    def allocate_trial_task(self):
        from postgres_display_ids import next_display_id
        return next_display_id(self.conn,"tasks")

    def insert_trial_task(self,tid,cid,stamp,note):
        self._read("""INSERT INTO tasks(id,customer_id,action,due_date,kind,priority,status,is_send,
            task_type,processing_state,requires_approval,note,created_at,updated_at)
            VALUES(%s,%s,'审核澜晶新接入客户试探性首封邮件',%s,'waiting','B','open',0,
            'first_touch','awaiting_email_approval',1,%s,%s,%s)""",tid,cid,stamp,note,stamp,stamp)

    def mark_trial(self,cid,stage,error,ct,outbox,due,stamp):
        return self._read("SELECT finish_trial_fixture(%s,%s,%s,%s,%s,%s,%s)",cid,stage,error,ct,outbox,due,stamp).fetchone()[0]

    def trial_draft_audit(self,record):
        if record["actor"]!="lanjing_intake_trial_worker" or (record["entity"],record["field"]) not in (("email_outbox","created"),("customers","excluded"),("customers","status")):
            raise PermissionError("Unexpected trial draft audit")
        from postgres_recipient_purpose_worker import AUDIT_COLUMNS
        self.conn.execute("INSERT INTO change_log ("+",".join(AUDIT_COLUMNS)+") VALUES ("+",".join(["%s"]*len(AUDIT_COLUMNS))+")",tuple(record[k] for k in AUDIT_COLUMNS))


def settle_trial_draft_isolated(pool,cid,ct,*,draft,knowledge):
    """Original ordinary trial write transaction, explicit synthetic proposal only.

    Not the production Worker or the Provider entry. On rejection, roll back
    the original draft transaction; existing failure-stage logic remains in
    the original Worker until its full database integration.
    """
    import lanjing_intake_trial_service as TRIAL
    import lanjing_initial_outreach_service as FIRST
    import agent_work_service as AWS
    import email_outbox_service as EOS
    from postgres_recovery_history import IsolatedKnowledge
    from postgres_writer_consistency import acquire
    import postgres_recovery_final_review as FINAL
    if os.environ.get("CRM_TEST_MODE")!="1" or type(knowledge) is not IsolatedKnowledge or not cid.startswith("trial-draft-fixture-"):
        raise PermissionError("Explicit isolated trial settlement required")
    with pool.transaction() as c:
        port=RecoverySwapPort(c)
        port.approval_store().lock();port.qev_repo.admission_lock();acquire(c)
        job=port._read("SELECT stage,outbox_id FROM crm_intake_trial_jobs WHERE customer_id=%s",cid).fetchone()
        if not job or job[0] not in ("pending","retry") or job[1]:
            raise RuntimeError("Original ordinary trial stage required")
        fresh=TRIAL._entry(c,cid,repository=port)
        row=port.writing_contact({"customer_id":cid,"selected_contact_id":ct})
        current=dict(row) if row else None
        if not fresh or not current or str(current.get("source") or "").startswith(("Customer Intake business card:","External Agent API:")):
            raise RuntimeError("Original ordinary official contact path required")
        _,history=FIRST._facts(c,cid,current["email"],require_link=False,repository=port.history_store(),knowledge=knowledge)
        errors=TRIAL._hard_errors(c,fresh,current,history,repository=port)
        if errors:raise FINAL.Rejected(errors)
        stamp=TRIAL.now_str()
        if TRIAL._release_trial_hold(c,cid,stamp,repository=port)!=1:raise RuntimeError("intake_hold_changed")
        TRIAL._audit_trial_release(c,cid,False,repository=port)
        tid=TRIAL._insert_trial_task(c,cid,current,stamp,False,repository=port)
        result=AWS._create_email_draft(c,{**fresh,"excluded":0,"status":"待开发"},current,tid,ct,"not_contacted",draft,actor="lanjing_intake_trial_worker",repository=port)
        if not result.get("created"):raise FINAL.Rejected([str(result.get("blocked") or "canonical_draft_guard")])
        mail=dict(port.trial_parent(result["outbox_id"]))
        FINAL.review(port,mail,knowledge=knowledge)
        if EOS.compute_content_hash(mail)!=mail["content_hash"]:raise FINAL.Rejected(["draft_content_hash_mismatch"])
        TRIAL._complete_trial_draft(c,cid,ct,result["outbox_id"],False,repository=port)
        return {"ok":True,"action":"draft_waiting_approval","customer_id":cid,"outbox_id":result["outbox_id"],"sent":False,"approved":False}


def prepare_generic_isolated(pool,job_id,*,today=None):
    """Commit the original prewrite ledger only; no draft or external call."""
    if os.environ.get("CRM_TEST_MODE")!="1":raise PermissionError("Isolated generic prewrite only")
    with pool.transaction(read_only=True) as c:
        GenericPrewriteEvidence(c)
        if missing_prerequisites(c,"qev_prewrite"):raise PermissionError("Missing generic prewrite privileges")
    with pool.transaction() as c:
        port=GenericPrewritePort(c)
        port.qev_repo.admission_lock()
        row=port.job(job_id)
        if not row or row["verification_reason"]!=P.REASON or row["state"] not in ("ready_for_draft","existing_email_protected") or row["new_email_id"]:
            raise RuntimeError("recovery_not_ready")
        job=dict(row)
        customer=port.customer(job["customer_id"])
        if not customer or customer["owner_user_id"]!=job["owner_user_id"] or customer["excluded"] or customer["merged_into"] or not P.current(c,job,repository=port):
            raise RuntimeError("recipient_purpose_source_or_customer_changed")
        from temporary_delivery_policy import PAUSE_MARKER
        if port.qev_repo.query("recovery_pause",job["customer_id"],PAUSE_MARKER+"%").fetchone():
            raise RuntimeError("mailbox_full_research_review_required")
        if job["last_draft_date"]==R.nowstr()[:10] and int(job["draft_attempts"] or 0)>=1:
            raise RuntimeError("one_generation_attempt_per_day")
        person=R._revalidated_writing_contact(c,job,repository=port)
        gate=GENERIC.before_new_cold_draft(c,job["customer_id"],person["email"],today=today,repository=port)
        return {**gate,"ai_authorized":False,"created":False,"sent":False}


def inspect_isolated(pool,job_id,*,transport,key):
    return _inspect(pool,job_id,transport=transport,key=key,admission=False)


def inspect_admission_isolated(pool,job_id,*,transport,key):
    """Original prewrite admission on a snapshot; no AI, reservation or writes."""
    return _inspect(pool,job_id,transport=transport,key=key,admission=True)


def _inspect(pool,job_id,*,transport,key,admission):
    if os.environ.get("CRM_TEST_MODE")!="1" or type(transport) is not httpx.MockTransport or not isinstance(key,bytes) or len(key)<32:
        raise PermissionError("Synthetic signed receipt only")
    with pool.transaction(read_only=True) as c:
        port=RecoveryDraftPort(c)
        if missing_prerequisites(c,"qev_draft_reader"):raise PermissionError("Missing recovery draft read privileges")
        return inspect_port(port,job_id,admission=admission,
            receipt_fn=lambda conn,uid,eid:STEP4.receipt(conn,uid,eid,transport=transport,key=key,repository=port))


def inspect_port(port,job_id,*,admission,receipt_fn,approval=None):
    c=port.conn
    row=port.job(job_id)
    if not row or row["state"] not in ("ready_for_draft","existing_email_protected") or row["new_email_id"]:
        raise RuntimeError("recovery_not_ready")
    job=dict(row)
    from temporary_delivery_policy import RECOVERY_REASON, PAUSE_MARKER
    if job["verification_reason"]==RECOVERY_REASON or port.qev_repo.query("recovery_pause",job["customer_id"],PAUSE_MARKER+"%").fetchone():
        raise RuntimeError("mailbox_full_research_review_required")
    if job["last_draft_date"]==R.nowstr()[:10] and int(job["draft_attempts"] or 0)>=1:
        raise RuntimeError("one_generation_attempt_per_day")
    customer=port.customer(job["customer_id"])
    if not customer or customer["owner_user_id"]!=job["owner_user_id"] or customer["excluded"] or customer["merged_into"]:
        raise RuntimeError("recovery_customer_no_longer_eligible")
    if job["verification_reason"]==P.REASON and not P.current(c,job,repository=port):
        raise RuntimeError("recipient_purpose_source_or_customer_changed")
    person=R._revalidated_writing_contact(c,job,repository=port)
    if admission and job["verification_reason"]==P.REASON:
        gate=GENERIC.before_new_cold_draft(c,job["customer_id"],person["email"],repository=port)
        if not gate["allowed"]:raise RuntimeError("recipient_prewrite_research_pending")
    old=R._old_draft_for_atomic_replacement(c,job,repository=port,
        receipt_fn=receipt_fn)
    extra={}
    if admission:
        prior_task=port.first_touch_dependency(job,customer,person) if not old else None
        budget=BUDGET.check(c,"email",customer_id=job["customer_id"],repository=approval or PostgresApprovalRepository(c))
        if not budget["allowed"]:raise RuntimeError("approval_cap_reached")
        sender=SENDER.ai_sender_context(c,job["customer_id"],repository=port.identity_store)
        if not sender or sender["user_id"]!=job["owner_user_id"] or (job["verification_reason"]==P.REASON and old and sender["mailbox_account_id"]!=old["mailbox_account_id"]):
            raise RuntimeError("recovery_frozen_sender_unavailable")
        extra={"admission_snapshot_passed":True,"sender_binding":{k:sender[k] for k in ("user_id","mailbox_account_id","signature_hash")},
               "approval_remaining":budget["remaining"]["email"],
               "sender_email":sender["sender_email"],"sender_display_name":sender["sender_display_name"],
               "original_task_id":prior_task["id"] if prior_task else None,
               "original_task_note":prior_task["note"] if prior_task else None}
    return {**extra,"local_checks_passed":True,"job_id":job_id,"selected_contact_id":person["id"],
        "old_email_id":old["id"] if old else None,"old_content_hash":old["content_hash"] if old else None,
        "old_updated_at":old["updated_at"] if old else None,
        "old_status":old["status"] if old else None,"old_task_id":old["task_id"] if old else None,
        "old_review_held_at":old["review_held_at"] if old else None,
        "selected_email":R.QEV.normalize(person["email"]),"owner_user_id":job["owner_user_id"],
        "customer_id":job["customer_id"],"job_state":job["state"],
        "failed_email":job["failed_email"],"failed_contact_id":job["failed_contact_id"],
        "verification_reason":job["verification_reason"],"verification_at":job["verification_at"],
        "job_updated_at":job["updated_at"],"draft_attempts":job["draft_attempts"],"last_draft_date":job["last_draft_date"],"signed_mock_not_found":bool(old),
        "ai_authorized":False,"created":False,"approved":False,"sent":False}
