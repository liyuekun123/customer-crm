"""Isolated known-domain Intake official research result settlement.

Replays explicit synthetic crawler responses through the original contact
parser and original report builder. No live crawler, DNS, MX, Provider,
historical MX verification or production runtime authority.
"""
from copy import deepcopy
from postgres_intake_research_transport import Transport,is_transport
import os
from postgres_intake_research_claim import ClaimPort,CUSTOMER as CLAIM_CUSTOMER
from postgres_display_ids import next_display_id
from postgres_recovery_draft_preflight import GRANTS as P
import lanjing_intake_research_service as R
import crm_contact_research_service as C
import customer_intake as INTAKE

ROLE="p3_intake_research_result"
CUSTOMER=CLAIM_CUSTOMER+",profile_md,norm_name,notes,stop_reason,stop_note"
CONTACT=",".join(dict.fromkeys((P["contacts"]+",phone,whatsapp,level,email_status,wechat,is_primary").split(",")))
INSERT="id,customer_id,name,role,role_class,level,email,email_type,phone,whatsapp,email_status,is_primary,is_fallback,is_do_not_send,source,verified_at,email_mx,verify_result,verify_note,notes"
GRANTS={
    "customers":{"SELECT":CUSTOMER,"UPDATE":"profile_md,updated_at,domain,country,tz"},
    "contacts":{"SELECT":CONTACT,"INSERT":INSERT,"UPDATE":"name,role,role_class,email_type,notes"},
    "crm_customer_intake":{"SELECT":"id,customer_id,status,created_at,official_contact_url,evidence_json,source,notes"},
    "crm_intake_research_jobs":{"SELECT":None,"UPDATE":"status,due_at,last_error,updated_at,result_json"},
    "crm_intake_trial_jobs":{"SELECT":None,"UPDATE":"next_attempt_at"},
    "change_log":{"SELECT":"id,entity,entity_id,field,actor,reason,old_value,new_value,evidence_json,changed_at","INSERT":"entity,entity_id,field,old_value,new_value,actor,reason,worker_run_id,evidence_json,changed_at"},
    "discovery_products":{"SELECT":P["discovery_products"]},
    "discovery_source_registry":{"SELECT":P["discovery_source_registry"]},
    "crm_procurement_research":{"SELECT":"customer_id,status,attempt_count,next_due_at,last_error"},
    "products":{"SELECT":"code"},
    "crm_card_application_evidence":{"SELECT":None},
    "provider_call_audit":{"SELECT":"customer_id,task_name,started_at,error,receipt_source,receipt_id"},
    "lanjing_history_links":{"SELECT":"lanjing_customer_id,legacy_customer_id"},
    "lanjing_country_release_audit":{"SELECT":"customer_id,release_policy"},
}

class PendingMigration(RuntimeError):
    pass

class ResultPort(ClaimPort):
    role=ROLE
    grants=GRANTS
    index=1

    def _lookup(self,key,*args):
        from prospect_promotion_repository import QUERIES
        from postgres_intake_dependency import PROGRESS_KEYS,SHARED_KEYS
        if key not in PROGRESS_KEYS|SHARED_KEYS:raise PermissionError("Unexpected Intake shared projection")
        projection={"intake_progress_customer":CUSTOMER,
                    "intake_progress_link":"created_at,source,official_contact_url",
                    "intake_progress_job":"id,status,attempts,due_at,last_error,result_json,updated_at"}
        sql=QUERIES[key][1]
        if key in projection:sql=sql.replace("SELECT *","SELECT "+projection[key],1)
        return self._query(sql,*args)

    def row(self,key,*args):return self._lookup(key,*args).fetchone()
    def rows(self,key,*args):return self._lookup(key,*args).fetchall()

    def shared_hints(self,cid):
        return self._query("SELECT evidence_json FROM crm_customer_intake WHERE customer_id=%s ORDER BY created_at DESC NULLS LAST LIMIT 6",cid).fetchall()

    def shared_collision(self,cid,domain):
        return self._query("""SELECT 1 FROM customers WHERE id<>%s AND COALESCE(merged_into,'')=''
            AND (lower(trim(domain))=%s OR (COALESCE(norm_name,'')<>'' AND norm_name=(SELECT norm_name FROM customers WHERE id=%s))) LIMIT 1""",cid,domain,cid).fetchone()

    def adopt_shared_domain(self,customer,domain,stamp):
        return self._query("""UPDATE customers SET domain=%s,updated_at=%s WHERE id=%s AND trim(COALESCE(domain,''))=''
            AND country=%s AND name=%s AND source_primary='Customer Intake' AND excluded=1 AND status='待背调'
            AND exclude_reason=%s AND COALESCE(merged_into,'')=''""",domain,stamp,customer["id"],customer["country"],customer["name"],INTAKE.HOLD).rowcount

    def settle_shared(self,job,state,reason,stamp):
        self._selected_update({**job,"status":"running"},"status=%s,last_error=%s,updated_at=%s",state,reason,stamp)

    def receipt_context(self,cid):
        # Capture original source inputs and their edits, not a timestamp
        # comparison alone (multiple inputs can arrive in the same second).
        intake=self._query("""SELECT id,source,status,created_at,evidence_json,official_contact_url,notes
            FROM crm_customer_intake WHERE customer_id=%s ORDER BY id COLLATE "C" """,cid).fetchall()
        edits=self._query("""SELECT l.id,l.entity_id,l.field,l.new_value,l.changed_at
            FROM change_log l JOIN crm_customer_intake i ON i.id=l.entity_id
            WHERE l.entity='crm_customer_intake' AND i.customer_id=%s
            ORDER BY l.id""",cid).fetchall()
        contacts=self._query("SELECT "+CONTACT+' FROM contacts WHERE customer_id=%s ORDER BY id COLLATE "C"',cid).fetchall()
        return {"intake":[dict(r) for r in intake],"edits":[dict(r) for r in edits],
                "contacts":[dict(r) for r in contacts],"products":[dict(r) for r in self.products()]}

    def receipt_checkpoint(self,jid,key):
        return self._query("""SELECT evidence_json FROM change_log WHERE entity='crm_intake_research_jobs'
            AND entity_id=%s AND actor='p3_intake_research_receipt' AND field='isolated_phase_receipt'
            AND new_value=%s ORDER BY id DESC LIMIT 1""",jid,key).fetchone()

    def job_completed_at(self,jid):
        return self._query("SELECT updated_at FROM crm_intake_research_jobs WHERE id=%s AND status='done'",jid).fetchone()[0]

    def shared_finished(self,jid):
        return self._query("""SELECT 1 FROM change_log WHERE entity='crm_intake_research_jobs' AND entity_id=%s
            AND actor='shared_business_evidence_v1' AND field='shared_business_recovery_finished' LIMIT 1""",jid).fetchone()

    def customer(self,cid):
        return self._query("SELECT "+CUSTOMER+" FROM customers WHERE id=%s AND COALESCE(merged_into,'')=''",cid).fetchone()

    def intake_exists(self,cid):
        return self._query("SELECT 1 FROM crm_customer_intake WHERE customer_id=%s AND status='created_hold' LIMIT 1",cid).fetchone() is not None

    def intake_hint(self,cid):
        return self._query("""SELECT official_contact_url,evidence_json FROM crm_customer_intake
            WHERE customer_id=%s AND status='created_hold' ORDER BY created_at DESC NULLS LAST LIMIT 1""",cid).fetchone()

    def intake_newer(self,cid):
        return self._query("""SELECT evidence_json FROM crm_customer_intake WHERE customer_id=%s
            AND status IN ('research_appended','contact_added') ORDER BY created_at DESC NULLS LAST,id COLLATE "C" DESC LIMIT 20""",cid).fetchall()

    def products(self):
        return self._query("SELECT "+P["discovery_products"]+' FROM discovery_products WHERE is_active=1 ORDER BY product_code COLLATE "C"').fetchall()

    def imported_rows(self,cid):
        return self._query("SELECT "+CONTACT+""" FROM contacts WHERE customer_id=%s AND email IS NOT NULL
            AND source LIKE %s AND verify_result='待核验' AND is_do_not_send IN (0,1)
            AND verify_note='external_agent_unverified_needs_research'
            ORDER BY CASE WHEN lower(email) LIKE %s THEN 0 ELSE 1 END,id COLLATE "C" LIMIT 12""",cid,"External Agent API:%","info@%").fetchall()

    def operator_restricted(self,ct):
        return self._query("""SELECT 1 FROM change_log WHERE entity='contacts' AND entity_id=%s
            AND field IN ('is_do_not_send','verify_result','email')
            AND actor NOT IN ('system','agent','lanjing_research_verifier','lanjing_contact_dnd_reclass_v1') LIMIT 1""",ct).fetchone()

    def named_contact(self,cid,name,role):
        return self._query("""SELECT id FROM contacts WHERE customer_id=%s AND lower(trim(name))=lower(%s)
            AND lower(trim(COALESCE(role,'')))=lower(%s) ORDER BY id COLLATE "C" LIMIT 1""",cid,name,role).fetchone()

    def channel_matches(self,email,phone,whatsapp):
        fields=",".join("c."+k for k in CONTACT.split(","))
        rows=self._query("SELECT "+fields+""",cu.name customer_name FROM contacts c
            JOIN customers cu ON cu.id=c.customer_id WHERE COALESCE(cu.merged_into,'')=''""").fetchall()
        return [dict(row) for row in rows if C._same_channel(dict(row),email=email,phone=phone,whatsapp=whatsapp)]

    def __init__(self,conn,*,knowledge=None,fixture_mx=None):
        super().__init__(conn)
        self.knowledge=knowledge
        self.fixture_mx=deepcopy(fixture_mx)

    def card_rows(self,cid,limit):
        return self._query("""SELECT id,email,source,notes FROM contacts WHERE customer_id=%s
            AND trim(COALESCE(email,''))<>'' ORDER BY id COLLATE "C" LIMIT %s""",cid,limit).fetchall()

    def card_import_audit(self,ct):
        return self._query("""SELECT 1 FROM change_log WHERE entity='contacts' AND entity_id=%s
            AND field='email' AND actor='web' AND reason LIKE %s LIMIT 1""",ct,"历史展会名片联系人逐条导入%").fetchone()

    def domain_history(self,cid):
        return self._query("SELECT result_json FROM crm_intake_research_jobs WHERE customer_id=%s",cid).fetchone()

    def blocked_hosts(self,cid):
        return self._query("""SELECT old_value FROM change_log WHERE entity='customers' AND entity_id=%s
            AND field='domain' AND actor='lanjing_intake_research_worker' AND reason LIKE %s ORDER BY id DESC LIMIT 8""",
            cid,"country_identity_conflict_autorepair:%").fetchall()

    def identity_evidence(self,cid,*,linked):
        if linked:
            return self._query("""SELECT i.evidence_json FROM crm_intake_research_jobs j JOIN crm_customer_intake i
                ON i.id=j.intake_id WHERE j.customer_id=%s AND i.status='created_hold' LIMIT 1""",cid).fetchone()
        return self._query("""SELECT evidence_json FROM crm_customer_intake WHERE customer_id=%s
            AND status='created_hold' ORDER BY created_at NULLS FIRST,id COLLATE "C" LIMIT 1""",cid).fetchone()

    def identity_incoming(self,cid):
        return self._query("""SELECT evidence_json FROM crm_customer_intake WHERE customer_id=%s
            AND source='external_agent_enrichment' AND status IN ('research_appended','contact_added')
            ORDER BY created_at DESC NULLS LAST,id COLLATE "C" DESC LIMIT 12""",cid).fetchall()

    def domain_collision(self,cid,domain):
        return self._query("""SELECT id FROM customers WHERE id<>%s AND lower(trim(COALESCE(domain,'')))=lower(trim(%s))
            AND COALESCE(merged_into,'')='' LIMIT 1""",cid,domain).fetchone()

    def save_domain(self,customer,domain,country,tz,stamp):
        return self._query("""UPDATE customers SET domain=%s,
            country=CASE WHEN %s<>'' AND trim(COALESCE(country,''))='' THEN %s ELSE country END,
            tz=CASE WHEN %s<>'' AND trim(COALESCE(tz,''))='' THEN %s ELSE tz END,updated_at=%s
            WHERE id=%s AND trim(COALESCE(domain,''))='' AND source_primary='Customer Intake'
            AND COALESCE(merged_into,'')='' AND trim(COALESCE(country,''))=%s AND trim(COALESCE(tz,''))=%s
            AND ((excluded=1 AND status='待背调' AND exclude_reason=%s)
                OR (excluded=0 AND status='待开发' AND EXISTS(
                    SELECT 1 FROM change_log l WHERE l.entity='crm_intake_trial_jobs'
                    AND l.entity_id=customers.id AND l.field='card_independent_website_recovery')))""",
            domain,country,country,tz,tz,stamp,customer["id"],str(customer.get("country") or "").strip(),
            str(customer.get("tz") or "").strip(),INTAKE.HOLD).rowcount

    def save_country(self,customer,country,tz,stamp):
        return self._query("""UPDATE customers SET country=%s,tz=CASE WHEN trim(COALESCE(tz,''))='' THEN %s ELSE tz END,
            updated_at=%s WHERE id=%s AND domain=%s AND trim(COALESCE(country,''))='' AND source_primary='Customer Intake'
            AND excluded=1 AND status='待背调' AND exclude_reason=%s AND COALESCE(merged_into,'')=''""",
            country,tz,stamp,customer["id"],customer["domain"],INTAKE.HOLD).rowcount

    def job_payload(self,jid):
        return self._query("SELECT result_json FROM crm_intake_research_jobs WHERE id=%s",jid).fetchone()

    def save_domain_history(self,jid,payload):
        n=self._query("UPDATE crm_intake_research_jobs SET result_json=%s WHERE id=%s AND status='running'",payload,jid).rowcount
        if n!=1:raise RuntimeError("Intake identity job superseded")

    def history_link(self,cid):
        return self._query("SELECT legacy_customer_id FROM lanjing_history_links WHERE lanjing_customer_id=%s",cid).fetchone()

    def country_release(self,cid,version):
        return self._query("SELECT 1 FROM lanjing_country_release_audit WHERE customer_id=%s AND release_policy=%s LIMIT 1",cid,version).fetchone()

    def history(self,legacy_id,email):
        if self.knowledge is None:raise PendingMigration("Explicit isolated historical evidence required")
        return self.knowledge.history(legacy_id,contact_email=email)

    def historical_operator_restricted(self,ct):
        return self._query("""SELECT 1 FROM change_log WHERE entity='contacts' AND entity_id=%s
            AND field IN ('is_do_not_send','verify_result','email')
            AND actor NOT IN ('lanjing_legacy_card_sync','lanjing_contact_dnd_reclass_v1','system','agent')
            LIMIT 1""",ct).fetchone()

    def historical_mx(self,email):
        if type(self.fixture_mx) is not dict or type(self.fixture_mx.get(email)) is not dict:
            raise PendingMigration("Explicit synthetic historical MX response required")
        return deepcopy(self.fixture_mx[email])

    def verify_historical(self,old,cid,email,note,stamp):
        return self._query("SELECT verify_intake_historical_contact(%s,%s,%s,%s,%s,%s)",
            old["id"],cid,email,old["source"],note,stamp).fetchone()[0]

    def update_identity(self,old,changes):
        if not changes or not set(changes)<=set(("name","role","role_class","email_type","notes")):
            raise ValueError("Unexpected contact identity fields")
        changed=self._query("UPDATE contacts SET "+",".join(k+"=%s" for k in changes)+
            " WHERE id=%s AND customer_id=%s AND email IS NOT DISTINCT FROM %s",
            *changes.values(),old["id"],old["customer_id"],old.get("email")).rowcount
        if changed!=1:raise RuntimeError("Intake contact changed")

    def restore_source(self,old,cid,email,source,note,append):
        return self._query("SELECT restore_intake_contact_source(%s,%s,%s,%s,%s,%s,%s)",
            old["id"],cid,email,old["source"],source,note,append).fetchone()[0]

    def audit_row(self,record):
        allowed_contact=record["entity"]=="contacts" and (record["actor"],record["field"]) in {
            ("lanjing_research_verifier","source"),("lanjing_research_verifier","is_do_not_send"),*(("crm_contact_research",k) for k in ("name","role","role_class","email_type","notes"))}
        allowed_identity=(record["entity"]=="customers" and record["field"] in ("domain","country","tz") and record["actor"] in ("lanjing_intake_research_worker","lanjing_intake_dependency_recovery")) or (record["entity"]=="crm_intake_research_jobs" and record["field"] in ("domain_resolution_started","v3_intake_country_result") and record["actor"]=="lanjing_intake_research_worker")
        allowed_shared=record["actor"]=="shared_business_evidence_v1" and (
            (record["entity"]=="customers" and record["field"] in ("domain","shared_business_evidence_result")) or
            (record["entity"]=="crm_intake_research_jobs" and record["field"]=="shared_business_recovery_finished"))
        allowed_receipt=(record["entity"]=="crm_intake_research_jobs" and record["actor"]=="p3_intake_research_receipt" and record["field"]=="isolated_phase_receipt")
        if not (allowed_contact or allowed_identity or allowed_shared or allowed_receipt):
            raise PermissionError("Unexpected Intake contact audit")
        cols=GRANTS["change_log"]["INSERT"].split(",")
        self._query("INSERT INTO change_log ("+",".join(cols)+") VALUES ("+",".join(["%s"]*len(cols))+")",*(record[k] for k in cols))

    def allocate_contact(self):
        return next_display_id(self.conn,"contacts")

    def insert_pending(self,ct,cid,name,role,role_class,email,email_type,phone,whatsapp,source,verify_note,note):
        self._query("INSERT INTO contacts("+INSERT+""")
            VALUES(%s,%s,%s,%s,%s,NULL,%s,%s,%s,%s,NULL,0,0,0,%s,NULL,NULL,'待核验',%s,%s)""",
            ct,cid,name,role,role_class,email,email_type,phone,whatsapp,source,verify_note,note)

    def contact(self,ct,cid):
        return self._query("SELECT "+CONTACT+" FROM contacts WHERE id=%s AND customer_id=%s",ct,cid).fetchone()

    def buyer(self,ct):
        return self._query("SELECT 1 FROM contacts WHERE id=%s AND role_class IN ('采购','R&D','老板')",ct).fetchone()

    def verified(self,ct):
        return self._query("""SELECT 1 FROM contacts WHERE id=%s AND verify_result='通过'
            AND email_mx=1 AND is_do_not_send=0 AND verified_at IS NOT NULL LIMIT 1""",ct).fetchone()

    def running(self,job):
        row=self._query("SELECT * FROM crm_intake_research_jobs WHERE id=%s AND customer_id=%s",job["id"],job["customer_id"]).fetchone()
        if not row or row["status"]!="running" or row["attempts"]!=job["attempts"] or row["updated_at"]!=job["updated_at"] or row["last_error"]!=job["last_error"]:
            raise RuntimeError("Intake research selection superseded")
        return dict(row)

    def save_profile(self,job,customer,profile,stamp):
        # Original SQLite report UPDATE is restricted to the technical hold.
        # A released card still completes its research job, but not this report.
        if customer["excluded"]==0 and self.valid_customer(job["customer_id"]):return
        changed=self._query("""UPDATE customers SET profile_md=%s,updated_at=%s
            WHERE id=%s AND excluded=1 AND status='待背调' AND exclude_reason=%s
            AND profile_md IS NOT DISTINCT FROM %s""",profile,stamp,job["customer_id"],INTAKE.HOLD,customer.get("profile_md")).rowcount
        if changed!=1:raise RuntimeError("Intake customer profile changed")

    def complete(self,job,payload,stamp):
        self._selected_update({**job,"status":"running"},"status='done',last_error=NULL,result_json=%s,updated_at=%s",payload,stamp)

    def wake_trial(self,cid,stamp):
        self._query("UPDATE crm_intake_trial_jobs SET next_attempt_at=%s WHERE customer_id=%s AND stage='category_evidence_waiting'",stamp,cid)

    def cancel_changed(self,job,stamp):
        self._selected_update({**job,"status":"running"},"status='cancelled',last_error='hold_changed_during_research',updated_at=%s",stamp)


def settle_official_isolated(pool,job,*,fixture_pages,current,knowledge=None,shared_fixture=False,receipt=None,fixture_mx=None):
    """Only exact private synthetic crawler response replay, not a live Worker.

    Expected customer snapshot must come from the original claim. Never call a
    caller-provided network function inside the transaction.
    """
    if os.environ.get("CRM_TEST_MODE")!="1" or pool.role!=ROLE or R.SCOPE.active_company()!="LANJING":
        raise PermissionError("Private Intake research result required")
    if type(fixture_pages) is not dict or not fixture_pages:
        raise ValueError("Explicit synthetic crawler responses required")
    from postgres_recovery_history import IsolatedKnowledge
    if knowledge is not None and (type(knowledge) is not IsolatedKnowledge or knowledge.path.parent!=pool.root.resolve()):
        raise PermissionError("Same private cluster archive required")
    from postgres_worker_preflight import missing_prerequisites
    from postgres_writer_consistency import acquire
    with pool.transaction(read_only=True) as c:
        ResultPort(c)
        if missing_prerequisites(c,"intake_research_result"):raise PermissionError("Missing Intake result privileges")
        for signature in ("lock_recovery_writer_facts()","allocate_display_id(text)","restore_intake_contact_source(text,text,text,text,text,text,text)","verify_intake_historical_contact(text,text,text,text,text,text)"):
            if not c.execute("SELECT has_function_privilege(current_user,%s,'EXECUTE')",("p3_prospect."+signature,)).fetchone()[0]:
                raise PermissionError("Missing Intake result function")
    expected_customer=job["customer_snapshot"]
    fixtures=deepcopy(fixture_pages)
    transport=Transport(fixtures) if is_transport(fixtures) else None
    missing=[]
    def replay(site,catalogue):
        if transport is not None:return transport.official(site,catalogue,shared=shared)
        if site not in fixtures:
            missing.append(site)
            raise ValueError("Unprovided synthetic crawl")
        data=deepcopy(fixtures[site])
        # A fixture represents already-retrieved first-party pages; refuse
        # off-domain content instead of counting it as successful evidence.
        if any(not C._official_source_for_domain(p.get("url"),expected_customer["domain"]) for p in data.get("pages",[])):
            missing.append(site)
            raise ValueError("Off-domain synthetic page")
        return data
    with pool.transaction() as c:
        acquire(c)
        port=ResultPort(c,knowledge=knowledge,fixture_mx=fixture_mx)
        if receipt:receipt.guard(port,job)
        stored=port.running(job)
        customer=port.customer(job["customer_id"])
        if not customer or not port.valid_customer(job["customer_id"]):
            port.cancel_changed(job,R.now_str())
            return receipt.complete(port,{"action":"cancelled","sent":False,"outbound_created":False}) if receipt else {"action":"cancelled","sent":False,"outbound_created":False}
        customer=dict(customer)
        fields=("id","name","domain","country","tz","owner_user_id","source_primary","excluded","status","exclude_reason","merged_into")
        if any(customer[k]!=expected_customer[k] for k in fields):raise PendingMigration("Intake identity changed before result")
        import shared_business_evidence as SHARED
        shared=shared_fixture and SHARED.enabled() and stored["last_error"]==SHARED.QUEUED
        if not customer["domain"] or stored["last_error"]=="v3_intake_country_recheck" or (stored["last_error"]==SHARED.QUEUED and not shared):
            raise PendingMigration("Original special research branch not migrated")
        result=C.research_customer_contacts(c,job["customer_id"],research_fn=replay,
            allow_official_referral=True,allow_intake_hold=True,repository=port,shared_transport_recovery=shared,
            **R.original_official_options(stored["last_error"]),isolated_transport=transport)
        if transport is not None:transport.require_complete()
        if missing:raise PendingMigration("Incomplete or invalid synthetic crawl")
        if not result.get("ok") or not result.get("official_evidence"):
            reason=R._official_failure_reason(result)
            if shared:
                pending={"action":"shared_pending","reason":reason,"sent":False}
                return receipt.complete(port,pending) if receipt else pending
            if stored["last_error"]=="official_sector_catalogue_retry":
                import json
                try:prior=json.loads(stored["result_json"] or "{}")
                except (ValueError,TypeError):prior={}
                if prior.get("official_evidence") and prior.get("official_findings"):
                    port._selected_update({**job,"status":"running"},"status='done',last_error=%s,updated_at=%s","category_supplement_failed:"+reason[:300],R.now_str())
                    return receipt.complete(port,{"action":"category_evidence_wait","sent":False,"outbound_created":False}) if receipt else {"action":"category_evidence_wait","sent":False,"outbound_created":False}
            state=R._mark_failure(c,job,reason,current=current,repository=port)
            return receipt.complete(port,{"action":state,"sent":False,"outbound_created":False}) if receipt else {"action":state,"sent":False,"outbound_created":False}
        history=job.get("domain_resolution_history",[])
        if history:
            import json
            if json.loads(stored["result_json"] or "{}").get("domain_resolution_attempts")!=history:
                raise PendingMigration("Domain resolution checkpoint changed")
        summary=R._persist_official_result(c,job,customer,result,history,current=current,repository=port)
        return receipt.complete(port,{"action":"researched","created_contacts":summary["created_contacts"],"official_evidence":summary["official_evidence"],"sent":False,"outbound_created":False,**({"shared_completed_at":port.job_completed_at(job["id"])} if shared else {})}) if receipt else {"action":"researched","created_contacts":summary["created_contacts"],"official_evidence":summary["official_evidence"],"sent":False,"outbound_created":False,**({"shared_completed_at":port.job_completed_at(job["id"])} if shared else {})}

def settle_identity_isolated(pool,job,*,fixture_resolution,current,shared_fixture=False,receipt=None):
    """Replay a supplied synthetic resolver result through original identity rules.

    Same claimed job; successful domain stage commits before official crawl.
    No live search, DNS, or operator release. Special shared-recovery branch
    remains unimplemented.
    """
    if os.environ.get("CRM_TEST_MODE")!="1" or pool.role!=ROLE or R.SCOPE.active_company()!="LANJING":
        raise PermissionError("Private Intake identity result required")
    if type(fixture_resolution) is not dict:raise ValueError("Synthetic resolver result required")
    from postgres_worker_preflight import missing_prerequisites
    from postgres_writer_consistency import acquire
    import lanjing_intake_dependency_recovery as D
    import services as SV
    with pool.transaction(read_only=True) as c:
        ResultPort(c)
        if missing_prerequisites(c,"intake_research_result"):raise PermissionError("Missing Intake identity privileges")
    with pool.transaction() as c:
        acquire(c)
        port=ResultPort(c)
        if receipt:receipt.guard(port,job)
        stored=port.running(job)
        customer=port.customer(job["customer_id"])
        if not customer or not port.valid_customer(job["customer_id"]):
            port.cancel_changed(job,R.now_str())
            return receipt.complete(port,{"action":"cancelled","sent":False}) if receipt else {"action":"cancelled","sent":False}
        customer=dict(customer)
        fields=("id","name","domain","country","tz","owner_user_id","source_primary","excluded","status","exclude_reason","merged_into")
        if any(customer[k]!=job["customer_snapshot"][k] for k in fields):raise PendingMigration("Intake identity changed before result")
        transport=Transport(fixture_resolution) if is_transport(fixture_resolution) else None
        resolver=transport.resolve if transport is not None else lambda *a,**kw:deepcopy(fixture_resolution)
        if stored["last_error"]=="v3_intake_country_recheck":
            geo=D.recover_known_domain_country(c,customer,resolver=resolver,repository=port)
            if transport is not None:transport.require_complete()
            port._selected_update({**job,"status":"running"},"status='done',last_error=%s,updated_at=%s",None if geo["ok"] else geo["reason"],R.now_str())
            SV.log_change(c,"crm_intake_research_jobs",job["id"],"v3_intake_country_result","running",geo["reason"],
                reason="country-only research; existing original evidence retained",actor="lanjing_intake_research_worker",write_row=port.audit_row)
            if geo["ok"]:port.wake_trial(job["customer_id"],R.now_str())
            return receipt.complete(port,{"action":"country_verified" if geo["ok"] else "country_evidence_wait","reason":geo["reason"],"sent":False}) if receipt else {"action":"country_verified" if geo["ok"] else "country_evidence_wait","reason":geo["reason"],"sent":False}
        import shared_business_evidence as SHARED
        shared=shared_fixture and SHARED.enabled() and stored["last_error"]==SHARED.QUEUED
        if customer["domain"] or (stored["last_error"]==SHARED.QUEUED and not shared):
            raise PendingMigration("Original domain strategy not migrated")
        if receipt is None:SV.log_change(c,"crm_intake_research_jobs",job["id"],"domain_resolution_started",None,R.now_str(),
            reason="记录本轮官网核验开始时间，用于识别研究执行期间到达的新来源证据",actor="lanjing_intake_research_worker",write_row=port.audit_row)
        resolution=R.resolve_missing_domain(c,customer,resolver=resolver,repository=port,strategy=R.original_domain_strategy(stored["last_error"]))
        if transport is not None:transport.require_complete()
        history=R._persist_domain_resolution(c,job["id"],resolution,repository=port)
        if not resolution.get("ok"):
            if shared:
                pending={"action":"shared_pending","reason":"domain_unverified","sent":False}
                return receipt.complete(port,pending) if receipt else pending
            state=R._mark_failure(c,job,str(resolution.get("reason") or "domain_unverified"),current=current,repository=port)
            return receipt.complete(port,{"action":state,"reason":resolution.get("reason"),"domain_resolution":history[-1],"sent":False}) if receipt else {"action":state,"reason":resolution.get("reason"),"domain_resolution":history[-1],"sent":False}
        return receipt.complete(port,{"action":"domain_verified","domain":resolution["domain"],"job":{**job,"customer_snapshot":dict(port.customer(job["customer_id"])),"domain_resolution_history":history},"sent":False}) if receipt else {"action":"domain_verified","domain":resolution["domain"],"job":{**job,"customer_snapshot":dict(port.customer(job["customer_id"])),"domain_resolution_history":history},"sent":False}


def run_shared_isolated(pool,job,*,current,fixture_profiles,fixture_resolution=None,fixture_official=None,created=0,knowledge=None):
    """Original shared recovery through synthetic resolver/crawler/profile inputs.

    No real transport. Stage commits follow the original worker; an interruption
    between stages is not a durable receipt and must not be replayed in production.
    """
    import shared_business_evidence as SHARED
    from lanjing_intake_dependency_recovery import business_evidence
    from postgres_worker_preflight import missing_prerequisites
    from postgres_writer_consistency import acquire
    if os.environ.get("CRM_TEST_MODE")!="1" or pool.role!=ROLE or R.SCOPE.active_company()!="LANJING" or not SHARED.enabled():
        raise PermissionError("Private enabled shared Intake recovery required")
    if job.get("last_error")!=SHARED.QUEUED or type(fixture_profiles) is not dict:
        raise ValueError("Original shared claim and explicit synthetic profiles required")
    profiles=deepcopy(fixture_profiles)
    if any(not isinstance(url,str) or (html is not None and not isinstance(html,str)) for url,html in profiles.items()):
        raise ValueError("Invalid synthetic profile")
    with pool.transaction(read_only=True) as c:
        port=ResultPort(c)
        if missing_prerequisites(c,"intake_research_result"):raise PermissionError("Missing shared result privileges")
        port.running(job)
    adopt=False
    if not job["customer_snapshot"]["domain"]:
        if type(fixture_resolution) is not dict:raise ValueError("Explicit synthetic resolver required")
        phase=settle_identity_isolated(pool,job,current=current,fixture_resolution=fixture_resolution,shared_fixture=True)
        if phase["action"]=="domain_verified":job=phase["job"]
        elif phase["action"]=="shared_pending":adopt=True
        else:return phase
    if not adopt:
        if type(fixture_official) is not dict or not fixture_official:raise ValueError("Explicit synthetic official crawler required")
        phase=settle_official_isolated(pool,job,current=current,fixture_pages=fixture_official,knowledge=knowledge,shared_fixture=True)
        if phase["action"] not in ("shared_pending","researched"):return phase
    return settle_shared_phase_isolated(pool,job,phase=phase,adopt=adopt,fixture_profiles=profiles,created=created)


def settle_shared_phase_isolated(pool,job,*,phase,adopt,fixture_profiles,created=0,receipt=None):
    import shared_business_evidence as SHARED
    from lanjing_intake_dependency_recovery import business_evidence
    from postgres_writer_consistency import acquire
    if os.environ.get("CRM_TEST_MODE")!="1" or pool.role!=ROLE or R.SCOPE.active_company()!="LANJING" or not SHARED.enabled():
        raise PermissionError("Private enabled shared Intake recovery required")
    profiles=deepcopy(fixture_profiles)
    transport=Transport(profiles) if is_transport(profiles) else None
    successful=phase["action"]=="researched"
    missing=[]
    def searcher(*args,**kwargs):
        return [{"url":url,"title":"synthetic navigation hint"} for url in profiles]
    def fetcher(url):
        if url not in profiles:
            missing.append(url)
            raise ValueError("Missing explicit synthetic profile")
        if profiles[url] is None:raise ValueError("synthetic unavailable original")
        return profiles[url]
    with pool.transaction() as c:
        acquire(c)
        port=ResultPort(c)
        if receipt:receipt.guard(port,job)
        if successful:
            row=port._query("SELECT status,attempts,updated_at,last_error FROM crm_intake_research_jobs WHERE id=%s AND customer_id=%s",job["id"],job["customer_id"]).fetchone()
            if not row or tuple(row)!=("done",job["attempts"],phase["shared_completed_at"],None) or port.shared_finished(job["id"]):
                raise RuntimeError("Shared official completion superseded")
        else:port.running(job)
        customer=port.customer(job["customer_id"])
        if not customer or not port.valid_customer(job["customer_id"]):
            if not successful:port.cancel_changed(job,R.now_str())
            cancelled={"action":"cancelled","sent":False,"outbound_created":False}
            return receipt.complete(port,cancelled) if receipt else cancelled
        customer=dict(customer)
        fields=("id","name","domain","country","tz","owner_user_id","source_primary","excluded","status","exclude_reason","merged_into")
        if any(customer[k]!=job["customer_snapshot"][k] for k in fields):raise PendingMigration("Intake identity changed before shared result")
        ready=successful and business_evidence(c,customer["id"],repository=port)["ready"]
        if not ready:
            result=SHARED.collect(c,customer,searcher=transport.search if transport else searcher,fetcher=transport.html if transport else fetcher,
                extra_urls=R._shared_source_hints(c,job["id"],customer["id"],repository=port),repository=port)
            if transport is not None:transport.require_complete()
            if missing:raise PendingMigration("Incomplete synthetic shared originals")
            if not successful:
                outcome=R._save_shared_fallback(c,job,customer,result,phase["reason"],created,repository=port,adopt=adopt)
                return receipt.complete(port,outcome) if receipt else outcome
            SHARED.record(c,customer,result,repository=port)
            ready=business_evidence(c,customer["id"],repository=port)["ready"]
        SHARED.finish(c,job,customer,ready=ready,reason="official_or_independent_ready" if ready else "business_category_evidence_incomplete",official=True,repository=port)
        outcome={k:v for k,v in phase.items() if k!="shared_completed_at"}
        return receipt.complete(port,outcome) if receipt else outcome
