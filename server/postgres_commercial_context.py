"""Isolated original Layer-1 context port; no generic SQL translation or writes."""
import os
from postgres_recovery_draft_preflight import RecoveryDraftPort,RecoverySwapPort,RecoveryClaimPort
from prospect_score_repository import ProspectScoreRepository
import ai_commercial_context_service as CONTEXT
import ai_sales_draft_service as SALES
import ai_draft_integrity_service as REVIEW
import ai_writing_first_touch_adapter as ADAPTER
import email_engagement_service as ENG
import sales_recipient_policy as ROUTE
import postgres_recovery_history as HISTORY

CUSTOMER="id,name,domain,aliases,country,customer_type,status,owner_user_id,updated_at,notes,profile_md,excluded,exclude_reason,stop_reason,source_primary,source_ref"
CONTACT="id,customer_id,name,role,role_class,email,email_type,whatsapp,wechat,verify_result,verified_at,is_do_not_send,is_primary"
INTAKE="id,customer_id,name,domain,source,status,products_json,evidence_json,notes,created_at"
CARD="id,customer_id,owner_user_id,source_kind,source_status,confirmed_at,card_excerpt,separate_need"
SENT="id,customer_id,contact_id,to_addr,subject,body_text,sent_at,smtp_message_id,in_reply_to,references_json,mailbox_account_id,sales_owner_user_id,status,smtp_status,delivery_status,archive_status,email_mcp_msgid,crm_event_id"
INBOUND="id,imap_folder,imap_uidvalidity,imap_uid,message_id,message_id_norm,in_reply_to,references_json,from_name,from_addr,to_json,cc_json,subject,body_text,body_html,body_truncated,attachments_json,received_at_bj,kind,match_status,match_method,customer_id,contact_id,outbox_id,outbound_event_id,task_id,event_id,ai_ignored_at,ai_ignored_reason,ai_ignored_by,created_at,updated_at,mailbox_account_id"
PRODUCT="code,name,cas,category,applications,aliases,source"
DISCOVERY="product_code,category,exact_keywords_json,generic_keywords_json,application_keywords_json,buyer_type_keywords_json,negative_keywords_json,is_active,created_at,updated_at"
OPP="id,stage,application,product_codes_json,demand_summary,commercial_context,updated_at"
QUOTE="id,product_code,qty,price,currency,term,incoterm,valid_until,created_at"
CANDIDATE="id,crm_customer_id,domain,website,buyer_fit,company_name,country,normalized_name,description,company_type"
READS={"email_engagement_observations":"event_id,email_id,contact_id,kind,observed_at_utc,bot_suspected,confidence,customer_id,link_id",
       "email_engagement_manifests":"email_id,sender_user_id",
       "email_engagement_links":"link_id,product_category,grade_hint,destination_url",
       "customers":CUSTOMER,"contacts":CONTACT,"crm_customer_intake":INTAKE,
       "crm_card_application_evidence":CARD,"email_outbox":SENT,"email_inbound":INBOUND,
       "products":PRODUCT,"discovery_products":DISCOVERY,"sales_opportunities":OPP+",customer_id",
       "quotes":QUOTE+",customer_id,event_id","crm_intake_research_jobs":"id,customer_id,result_json,status,updated_at",
       "prospect_product_matches":"id,candidate_id,product_code,match_type,match_score,reason,evidence_count,created_at,updated_at","prospect_candidates":CANDIDATE,"prospect_evidence":"id,candidate_id,source_url,evidence_type,source_title,raw_text,confidence,provenance,created_at,metadata_json,observed_at"}

COPY_READS={"discovery_source_registry":"id,source_type,source_name,entry_url,country,provider_type,is_enabled,is_public,source_only,priority",
    "change_log":"entity,entity_id,actor,field,evidence_json,id",
    "crm_customer_intake":"customer_id,source,status,products_json,created_at",
    "contacts":"source,email_mx","prospect_candidates":"id,crm_customer_id"}
for table,cols in list(HISTORY.READS.items())+list(COPY_READS.items()):
    READS[table]=",".join(dict.fromkeys((READS.get(table,"")+","+cols).strip(",").split(",")))

# Original trial-only reads, with no extra write privilege.
TRIAL_READS={"crm_intake_trial_jobs":"customer_id,stage,attempts,next_attempt_at,last_error,contact_id,outbox_id,updated_at",
    "crm_intake_research_jobs":"created_at,attempts,due_at,last_error",
    "crm_customer_intake":"official_contact_email,official_contact_url",
    "customers":"tz,merged_into,stop_note","contacts":"phone,source,email_mx",
    "crm_card_application_evidence":"product_code",
    "provider_call_audit":"error",
    "crm_procurement_research":"status,attempt_count,next_due_at,last_error"}
for table,cols in TRIAL_READS.items():
    READS[table]=",".join(dict.fromkeys((READS.get(table,"")+","+cols).strip(",").split(",")))

from prospect_promotion_repository import PromotionRepository,QUERIES as PROMOTION_QUERIES
class TrialProgressPort(PromotionRepository):
    def __init__(self,base):
        super().__init__(base.conn,dialect="postgresql")
        self.base=base
    def _lookup(self,key,*args):
        if not (key.startswith("intake_progress_") or key in ("shared_stored","shared_source_rows","shared_source_table")):
            raise PermissionError("Unexpected trial progress query")
        sql=PROMOTION_QUERIES[key][1]
        projection={"intake_progress_customer":"customers","intake_progress_link":"crm_customer_intake",
                    "intake_progress_job":"crm_intake_research_jobs","intake_progress_trial":"crm_intake_trial_jobs",
                    "intake_progress_card":"crm_card_application_evidence"}
        if key in projection:sql=sql.replace("SELECT *","SELECT "+READS[projection[key]],1)
        return self.base._read(sql,*args)

def norm(sql):return " ".join(sql.split())

# Each supported original query has an explicit fixed PG statement.
QUERIES={
 "SELECT profile_md FROM customers WHERE id=?":"SELECT profile_md FROM customers WHERE id=%s",
 "SELECT product_code,category FROM discovery_products WHERE is_active=1":"SELECT product_code,category FROM discovery_products WHERE is_active=1",
 "SELECT * FROM customers WHERE id=?":"SELECT "+CUSTOMER+" FROM customers WHERE id=%s",
 "SELECT * FROM contacts WHERE customer_id=? ORDER BY id LIMIT 30":"SELECT "+CONTACT+' FROM contacts WHERE customer_id=%s ORDER BY id COLLATE "C" LIMIT 30',
 "SELECT * FROM crm_customer_intake WHERE customer_id=? ORDER BY created_at DESC LIMIT 20":"SELECT "+INTAKE+" FROM crm_customer_intake WHERE customer_id=%s ORDER BY created_at DESC NULLS LAST LIMIT 20",
 "SELECT * FROM crm_card_application_evidence WHERE customer_id=? ORDER BY confirmed_at DESC LIMIT 25":"SELECT "+CARD+" FROM crm_card_application_evidence WHERE customer_id=%s ORDER BY confirmed_at DESC NULLS LAST LIMIT 25",
 "SELECT "+OPP+" FROM sales_opportunities WHERE customer_id=? ORDER BY updated_at DESC LIMIT 6":"SELECT "+OPP+" FROM sales_opportunities WHERE customer_id=%s ORDER BY updated_at DESC NULLS LAST LIMIT 6",
 "SELECT "+QUOTE+" FROM quotes WHERE customer_id=? ORDER BY created_at DESC LIMIT 8":"SELECT "+QUOTE+" FROM quotes WHERE customer_id=%s ORDER BY created_at DESC NULLS LAST LIMIT 8",
 "SELECT id,result_json,updated_at FROM crm_intake_research_jobs WHERE customer_id=? AND status='done' ORDER BY updated_at DESC LIMIT 2":"SELECT id,result_json,updated_at FROM crm_intake_research_jobs WHERE customer_id=%s AND status='done' ORDER BY updated_at DESC NULLS LAST LIMIT 2",
 "SELECT * FROM prospect_candidates WHERE id=? AND crm_customer_id=?":"SELECT "+CANDIDATE+" FROM prospect_candidates WHERE id=%s AND crm_customer_id=%s",
 "SELECT name,customer_type,notes,profile_md FROM customers WHERE id=?":"SELECT name,customer_type,notes,profile_md FROM customers WHERE id=%s",
 "SELECT products_json FROM crm_customer_intake WHERE customer_id=? ORDER BY created_at DESC LIMIT 8":"SELECT products_json FROM crm_customer_intake WHERE customer_id=%s ORDER BY created_at DESC NULLS LAST LIMIT 8",
 "SELECT result_json FROM crm_intake_research_jobs WHERE customer_id=? AND status='done' ORDER BY updated_at DESC LIMIT 2":"SELECT result_json FROM crm_intake_research_jobs WHERE customer_id=%s AND status='done' ORDER BY updated_at DESC NULLS LAST LIMIT 2",
 "SELECT result_json FROM crm_intake_research_jobs WHERE customer_id=? AND status='done' ORDER BY updated_at DESC,id DESC LIMIT 1":'SELECT result_json FROM crm_intake_research_jobs WHERE customer_id=%s AND status=\'done\' ORDER BY updated_at DESC NULLS LAST,id COLLATE "C" DESC LIMIT 1',
 "SELECT product_code,category,application_keywords_json,buyer_type_keywords_json,negative_keywords_json FROM discovery_products WHERE is_active=1":"SELECT product_code,category,application_keywords_json,buyer_type_keywords_json,negative_keywords_json FROM discovery_products WHERE is_active=1",
}

class ContextPort:
    def __init__(self,conn,*,base=None):
        if base is not None and (type(base) not in (RecoverySwapPort,RecoveryClaimPort) or base.conn is not conn):raise PermissionError("Invalid writer context transaction")
        self.base=base or RecoveryDraftPort(conn)
        self.conn=conn
        self.identity_store=self.base.identity_store
        self.score=ProspectScoreRepository(conn,dialect="postgresql")
        for t in READS:self.base._relation(t)
    @property
    def shared(self):
        from prospect_promotion_repository import PromotionRepository
        return PromotionRepository(self.conn,dialect="postgresql")
    @property
    def trial_progress(self):return TrialProgressPort(self.base)
    def card_business_notes(self,cid):
        return self.base._read("""SELECT notes FROM crm_customer_intake WHERE customer_id=%s AND status='created_hold'
            ORDER BY created_at DESC NULLS LAST LIMIT 5""",cid).fetchall()
    def intake_offer_rows(self,cid):
        return self.base._read("""SELECT products_json FROM crm_customer_intake
            WHERE customer_id=%s AND source IN ('external_agent','manual_quick')
            AND status IN ('created_hold','existing') ORDER BY created_at DESC NULLS LAST LIMIT 5""",cid).fetchall()
    def prior_company_outbound(self,cid,addr):
        return self.base._read("""SELECT to_addr,subject,sent_at FROM email_outbox
            WHERE customer_id=%s AND status IN ('sent','sent_archive_failed')
            AND sent_at IS NOT NULL AND lower(trim(to_addr))<>%s
            ORDER BY sent_at DESC NULLS LAST LIMIT 5""",cid,addr).fetchall()
    def trade_evidence(self,customer):
        ids=[r[0] for r in self.base._read("SELECT id FROM prospect_candidates WHERE crm_customer_id=%s OR id=%s LIMIT 5",customer.get("id"),customer.get("source_ref"))]
        if not ids:return []
        return self.base._read("""SELECT evidence_type,source_url,raw_text,metadata_json,observed_at
            FROM prospect_evidence WHERE candidate_id=ANY(%s) AND evidence_type IN
            ('manual_trade_public','importyeti_trade','purchase_signal')
            ORDER BY created_at DESC NULLS LAST LIMIT 50""",ids).fetchall()
    def cursor(self,sql,args=()):
        if norm(sql) not in QUERIES:raise PermissionError("Unknown commercial context statement")
        return self.base._read(QUERIES[norm(sql)],*args)
    def rows(self,sql,args=()):return [dict(r) for r in self.cursor(sql,args)]
    def engagement_signals(self,cid,owner,limit):
        if not owner:raise PermissionError("Engagement requires an owner")
        return [dict(r) for r in self.base._read("""SELECT o.event_id,o.email_id,o.contact_id,o.kind,o.observed_at_utc,
             o.bot_suspected,o.confidence,l.product_category,l.grade_hint,l.destination_url
             FROM email_engagement_observations o JOIN email_engagement_manifests m ON m.email_id=o.email_id
             LEFT JOIN email_engagement_links l ON l.link_id=o.link_id
             WHERE o.customer_id=%s AND m.sender_user_id=%s
             ORDER BY o.observed_at_utc DESC NULLS LAST,o.event_id COLLATE "C" DESC LIMIT %s""",cid,owner,limit)]
    def owner(self,cid):return self.base._read("SELECT owner_user_id FROM customers WHERE id=%s",cid).fetchone()
    def sent(self,cid):return self.base._read("SELECT "+SENT+" FROM email_outbox WHERE customer_id=%s AND status IN ('sent','sent_archive_failed') AND sent_at IS NOT NULL ORDER BY sent_at DESC NULLS LAST,id COLLATE \"C\" DESC",cid)
    def inbound(self,cid):return self.base._read("SELECT "+INBOUND+" FROM email_inbound WHERE customer_id=%s AND match_status IN ('applied','matched') ORDER BY received_at_bj DESC NULLS LAST,id COLLATE \"C\" DESC",cid)
    def alex_account(self,account):return self.base._read("SELECT address_normalized,company_id,channel,verification_status,enabled FROM channel_accounts WHERE id=%s",account).fetchone()
    def message_ids(self,mid):return self.base._read("SELECT id FROM email_outbox WHERE smtp_message_id=%s",mid).fetchall()
    def quote_ids(self,cid,events):return {r[0] for r in self.base._read("SELECT id FROM quotes WHERE customer_id=%s AND event_id=ANY(%s)",cid,events)}
    def product_rows(self):return self.base._read("SELECT "+PRODUCT+' FROM products ORDER BY category COLLATE "C" NULLS FIRST,code COLLATE "C"').fetchall()
    def master_products(self,limit):return [dict(r) for r in self.base._read("SELECT "+PRODUCT+' FROM products ORDER BY code COLLATE "C" LIMIT %s',limit)]
    def discovery_products(self):return [dict(r) for r in self.base._read("SELECT "+DISCOVERY+" FROM discovery_products")]

def context_isolated(pool,cid,*,owner,contact,as_of):
    if os.environ.get("CRM_TEST_MODE")!="1":raise PermissionError("Isolated writer context only")
    with pool.transaction(read_only=True) as c:
        from postgres_worker_preflight import missing_prerequisites
        if missing_prerequisites(c,"qev_writer_context"):raise PermissionError("Missing writer context privileges")
        return CONTEXT.build(c,cid,owner_user_id=owner,contact_id=contact,as_of=as_of,repository=ContextPort(c))

def exercise_writer_fixture(context,*,result):
    """Run original Layer 2 and 3 with a fixed in-memory synthetic response."""
    if os.environ.get("CRM_TEST_MODE")!="1":raise PermissionError("Isolated writer fixture only")
    proposal=SALES.write(context,provider=lambda payload:result)
    return proposal,REVIEW.review(context,proposal)

def prepare_first_touch(conn,port,cid,*,owner,contact,as_of):
    """Prepare the original active Writer inputs inside a scoped snapshot."""
    context=CONTEXT.build(conn,cid,owner_user_id=owner,contact_id=contact,as_of=as_of,repository=port)
    if ROUTE.sales_address(conn,cid,context.recipient.get("email"),context.recipient,repository=port.base):
        raise SALES.WriterError(ROUTE.REASON)
    signals=ENG.ai_context(conn,cid,actor=owner,repository=port)
    return context,signals

def prepare_first_touch_isolated(pool,cid,*,owner,contact,as_of):
    if os.environ.get("CRM_TEST_MODE")!="1":raise PermissionError("Isolated writer only")
    with pool.transaction(read_only=True) as c:
        from postgres_worker_preflight import missing_prerequisites
        if missing_prerequisites(c,"qev_writer_context"):raise PermissionError("Missing writer context privileges")
        return prepare_first_touch(c,ContextPort(c),cid,owner=owner,contact=contact,as_of=as_of)

def prepare_recovery_writer(conn,port,cid,*,owner,contact,as_of,knowledge):
    context,signals=prepare_first_touch(conn,port,cid,owner=owner,contact=contact,as_of=as_of)
    history=HISTORY.prepare(conn,cid,context.recipient["email"],repository=HISTORY.HistoryPort(port.base),knowledge=knowledge)
    import multi_sales_email_policy as SENDER
    sender=SENDER.ai_sender_context(conn,cid,repository=port.identity_store)
    if not sender or sender["user_id"]!=owner:raise PermissionError("Writer sender changed")
    return context,signals,{**history,**SENDER.writer_identity(sender)}

def prepare_recovery_writer_isolated(pool,cid,*,owner,contact,as_of,knowledge):
    if os.environ.get("CRM_TEST_MODE")!="1":raise PermissionError("Isolated writer only")
    with pool.transaction(read_only=True) as c:
        from postgres_worker_preflight import missing_prerequisites
        if missing_prerequisites(c,"qev_writer_context"):raise PermissionError("Missing writer context privileges")
        return prepare_recovery_writer(c,ContextPort(c),cid,owner=owner,contact=contact,as_of=as_of,knowledge=knowledge)


_CURRENT_MODEL=object()

def prepare_copy_writer(conn,port,cid,*,owner,contact,as_of,knowledge,model=_CURRENT_MODEL,parallel_recipient=True):
    """The same original non-trial COPY preparation and central fingerprint."""
    import lanjing_verified_research_outreach_service as COPY
    raw=port.cursor("SELECT * FROM customers WHERE id=?",(cid,)).fetchone()
    if not raw or raw["owner_user_id"]!=owner:raise PermissionError("Writer owner mismatch")
    customer=dict(raw)
    raw_person=port.base.writing_contact({"customer_id":cid,"selected_contact_id":contact})
    if not raw_person:raise RuntimeError("pre_provider_contact_changed_or_missing")
    person=dict(raw_person)
    import email_generation_preflight as PRE
    admission=PRE.new_first_touch(conn,customer,person,parallel=parallel_recipient,
        check_generic=not parallel_recipient,check_capacity=not parallel_recipient,
        check_lifecycle=not parallel_recipient,explicit_parallel_owner_action=parallel_recipient,
        repository=port.base)
    if not admission["allowed"]:raise RuntimeError(admission["blocked"])
    context,signals,history=prepare_recovery_writer(conn,port,cid,owner=owner,contact=contact,as_of=as_of,knowledge=knowledge)
    historical=history["full_historical_relationship"]
    prepared=COPY.prepare_copy_context(conn,customer,person,historical=historical,
        warm_context={},parallel_recipient=parallel_recipient,repository=port)
    if prepared is None or not prepared[1] or prepared[1]["user_id"]!=owner:
        raise PermissionError("Original COPY sender not ready")
    if model is _CURRENT_MODEL:model=COPY.AIP.current_model()
    digest=COPY.copy_context_digest(conn,customer,person,historical,prepared,repository=port,model=model)
    return context,signals,history,prepared[0],digest,prepared,customer,person,model

def prepare_copy_writer_isolated(pool,cid,*,owner,contact,as_of,knowledge,parallel_recipient=True):
    if os.environ.get("CRM_TEST_MODE")!="1":raise PermissionError("Isolated writer only")
    with pool.transaction(read_only=True) as c:
        from postgres_worker_preflight import missing_prerequisites
        if missing_prerequisites(c,"qev_writer_context"):raise PermissionError("Missing writer context privileges")
        return prepare_copy_writer(c,ContextPort(c),cid,owner=owner,contact=contact,as_of=as_of,knowledge=knowledge,parallel_recipient=parallel_recipient)


def prepare_new_first_touch_isolated(pool,cid,*,owner,contact,as_of,knowledge):
    """Ordinary new-customer Writer admission, not the replacement lane.

    Reuse the original objective preflight, COPY strategy and central yield
    ledger without granting a Provider reservation. No recovery job needed.
    The eventual writer must repeat these checks under its final write lock.
    """
    from postgres_writer_source_versions import SourceBundle
    from provider_audit_repository import ProviderAuditRepository
    import provider_efficiency_guard as EFF
    if os.environ.get("CRM_TEST_MODE")!="1":raise PermissionError("Isolated writer only")
    bundle=SourceBundle(knowledge)
    with bundle.pin(),bundle.verify_current(),pool.transaction(read_only=True) as c:
        from postgres_worker_preflight import missing_prerequisites
        if missing_prerequisites(c,"qev_writer_context"):raise PermissionError("Missing writer context privileges")
        port=ContextPort(c)
        result=prepare_copy_writer(c,port,cid,owner=owner,contact=contact,as_of=as_of,knowledge=knowledge,parallel_recipient=False)
        digest=result[4]
        if not EFF.can_attempt(c,cid,digest,task_name="generate_initial_outreach_v1:central_copy_gate",
                               repository=ProviderAuditRepository(c,dialect="postgresql")):
            raise RuntimeError("provider_copy_rejected_cached")
        bundle.check()
        return {"customer_id":cid,"contact_id":contact,"owner_user_id":owner,
                "context_hash":result[0].context_hash,"copy_context_digest":digest,
                "source_revision":bundle.revision,"admission_snapshot_passed":True,
                "ai_authorized":False,"created":False,"sent":False}
