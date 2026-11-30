"""Isolated known-domain Intake official research result settlement.

Replays explicit synthetic crawler responses through the original contact
parser and original report builder. No live crawler, DNS, MX, Provider,
historical MX verification or production runtime authority.
"""
from copy import deepcopy
import os
from postgres_intake_research_claim import ClaimPort,CUSTOMER as CLAIM_CUSTOMER
from postgres_display_ids import next_display_id
from postgres_recovery_draft_preflight import GRANTS as P
import lanjing_intake_research_service as R
import crm_contact_research_service as C
import customer_intake as INTAKE

ROLE="p3_intake_research_result"
CUSTOMER=CLAIM_CUSTOMER+",profile_md"
CONTACT=",".join(dict.fromkeys((P["contacts"]+",phone,whatsapp,level,email_status").split(",")))
INSERT="id,customer_id,name,role,role_class,level,email,email_type,phone,whatsapp,email_status,is_primary,is_fallback,is_do_not_send,source,verified_at,email_mx,verify_result,verify_note,notes"
GRANTS={
    "customers":{"SELECT":CUSTOMER,"UPDATE":"profile_md,updated_at"},
    "contacts":{"SELECT":CONTACT,"INSERT":INSERT,"UPDATE":"name,role,role_class,email_type,notes"},
    "crm_customer_intake":{"SELECT":"id,customer_id,status,created_at,official_contact_url,evidence_json"},
    "crm_intake_research_jobs":{"SELECT":None,"UPDATE":"status,due_at,last_error,updated_at,result_json"},
    "crm_intake_trial_jobs":{"SELECT":"customer_id,stage,next_attempt_at","UPDATE":"next_attempt_at"},
    "change_log":{"SELECT":"entity,entity_id,field,actor","INSERT":"entity,entity_id,field,old_value,new_value,actor,reason,worker_run_id,evidence_json,changed_at"},
    "discovery_products":{"SELECT":P["discovery_products"]},
    "lanjing_history_links":{"SELECT":"lanjing_customer_id,legacy_customer_id"},
    "lanjing_country_release_audit":{"SELECT":"customer_id,release_policy"},
}

class PendingMigration(RuntimeError):
    pass

class ResultPort(ClaimPort):
    role=ROLE
    grants=GRANTS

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

    def __init__(self,conn,*,knowledge=None):
        super().__init__(conn)
        self.knowledge=knowledge

    def history_link(self,cid):
        return self._query("SELECT legacy_customer_id FROM lanjing_history_links WHERE lanjing_customer_id=%s",cid).fetchone()

    def country_release(self,cid,version):
        return self._query("SELECT 1 FROM lanjing_country_release_audit WHERE customer_id=%s AND release_policy=%s LIMIT 1",cid,version).fetchone()

    def history(self,legacy_id,email):
        if self.knowledge is None:raise PendingMigration("Explicit isolated historical evidence required")
        return self.knowledge.history(legacy_id,contact_email=email)

    def historical_verification_required(self):
        raise PendingMigration("Historical MX verification dependencies not migrated")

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
        if record["entity"]!="contacts" or (record["actor"],record["field"]) not in {
            ("lanjing_research_verifier","source"),*(("crm_contact_research",k) for k in ("name","role","role_class","email_type","notes"))}:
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


def settle_official_isolated(pool,job,*,fixture_pages,current,knowledge=None):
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
        for signature in ("lock_recovery_writer_facts()","allocate_display_id(text)","restore_intake_contact_source(text,text,text,text,text,text,text)"):
            if not c.execute("SELECT has_function_privilege(current_user,%s,'EXECUTE')",("p3_prospect."+signature,)).fetchone()[0]:
                raise PermissionError("Missing Intake result function")
    expected_customer=job["customer_snapshot"]
    fixtures=deepcopy(fixture_pages)
    missing=[]
    def replay(site,catalogue):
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
        port=ResultPort(c,knowledge=knowledge)
        stored=port.running(job)
        customer=port.customer(job["customer_id"])
        if not customer or not (customer["excluded"]==1 and customer["status"]=="待背调" and customer["source_primary"]=="Customer Intake" and customer["exclude_reason"]==INTAKE.HOLD):
            port.cancel_changed(job,R.now_str())
            return {"action":"cancelled","sent":False,"outbound_created":False}
        customer=dict(customer)
        fields=("id","name","domain","country","tz","owner_user_id","source_primary","excluded","status","exclude_reason","merged_into")
        if any(customer[k]!=expected_customer[k] for k in fields):raise PendingMigration("Intake identity changed before result")
        if not customer["domain"] or stored["last_error"] not in (None,"","worker_interrupted","official_sector_catalogue_retry"):
            raise PendingMigration("Original special research branch not migrated")
        result=C.research_customer_contacts(c,job["customer_id"],research_fn=replay,
            allow_official_referral=True,allow_intake_hold=True,repository=port)
        if missing:raise PendingMigration("Incomplete or invalid synthetic crawl")
        if not result.get("ok") or not result.get("official_evidence"):
            reason=R._official_failure_reason(result)
            if stored["last_error"]=="official_sector_catalogue_retry":
                import json
                try:prior=json.loads(stored["result_json"] or "{}")
                except (ValueError,TypeError):prior={}
                if prior.get("official_evidence") and prior.get("official_findings"):
                    port._selected_update({**job,"status":"running"},"status='done',last_error=%s,updated_at=%s","category_supplement_failed:"+reason[:300],R.now_str())
                    return {"action":"category_evidence_wait","sent":False,"outbound_created":False}
            state=R._mark_failure(c,job,reason,current=current,repository=port)
            return {"action":state,"sent":False,"outbound_created":False}
        summary=R._persist_official_result(c,job,customer,result,[],current=current,repository=port)
        return {"action":"researched","created_contacts":summary["created_contacts"],"official_evidence":summary["official_evidence"],"sent":False,"outbound_created":False}
