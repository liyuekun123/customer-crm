"""Original history admission on scoped PG operational data.

The immutable shared-knowledge index is a separate, explicit read-only
source, not an operational SQLite fallback. No legacy CRM writes.
"""
import hashlib
import json
import os
from pathlib import Path
import customer_knowledge_service as KNOWLEDGE
import lanjing_initial_outreach_service as FIRST
import lanjing_historical_referral_intelligence as REFERRAL

CUSTOMER="id,name,domain,country,excluded,exclude_reason,merged_into,status,lifecycle_source,owner_user_id"
CONTACT="id,email,name,role,role_class,source,verify_result,verified_at,email_mx,is_do_not_send,is_primary,email_status,customer_id"
RELATION="customer_id,shared_identity_id,legacy_customer_id,luoke_status,luoke_last_touch_at,lanjing_status,lanjing_last_sent_at,lanjing_last_reply_at,local_contact_count,snapshot_revision,contact_digest,synced_at"
RECORD="customer_id,email,person_identity_id,email_aliases_json,name,role,role_score,contact_kind,provenance_json,current_contact_id,luoke_contact_ids_json,explicit_referral_refs_json,historical_blocked,current_do_not_send,effective_do_not_send,current_verified,current_mx_verified,eligible_for_lanjing,updated_at"
READS={"customers":CUSTOMER,"contacts":CONTACT,"lanjing_company_configuration":"company_id,sender_email",
       "lanjing_history_links":"lanjing_customer_id,legacy_customer_id",
       "lanjing_country_release_audit":"customer_id,release_policy",
       "unified_customer_relationships":RELATION,"unified_contact_records":RECORD}

class IsolatedKnowledge:
    def __init__(self,path,*,root):
        if os.environ.get("CRM_TEST_MODE")!="1":raise PermissionError("Isolated archive only")
        self.path=Path(path).resolve()
        if self.path.parent!=Path(root).resolve() or self.path.name!="fixture_knowledge.sqlite":
            raise PermissionError("Explicit private synthetic knowledge index required")
    def search_companies(self,query):return KNOWLEDGE.search_companies(query,database=self.path)
    def history(self,identity,**kwargs):return KNOWLEDGE.history(identity,database=self.path,**kwargs)

class HistoryPort:
    dialect="postgresql"
    def __init__(self,base):
        from postgres_recovery_draft_preflight import RecoveryDraftPort,RecoverySwapPort,RecoveryClaimPort
        from postgres_intake_dependency import IntakePort
        if type(base) not in (RecoveryDraftPort,RecoverySwapPort,RecoveryClaimPort,IntakePort):raise PermissionError("History role required")
        self.base=base;self.conn=base.conn
        for t in READS:base._relation(t)
    def company_sender(self):return self.base._read("SELECT sender_email FROM lanjing_company_configuration WHERE company_id='LANJING'").fetchone()
    def history_customer(self,cid):return self.base._read("SELECT "+CUSTOMER+" FROM customers WHERE id=%s",cid).fetchone()
    def history_link(self,cid):return self.base._read("SELECT legacy_customer_id FROM lanjing_history_links WHERE lanjing_customer_id=%s",cid).fetchone()
    def country_release(self,cid,version):return self.base._read("SELECT 1 FROM lanjing_country_release_audit WHERE customer_id=%s AND release_policy=%s LIMIT 1",cid,version).fetchone()
    def directory_relation(self,cid):return self.base._read("SELECT "+RELATION+" FROM unified_customer_relationships WHERE customer_id=%s",cid).fetchone()
    def directory_contacts(self,cid):return [dict(r) for r in self.base._read("SELECT "+CONTACT+' FROM contacts WHERE customer_id=%s ORDER BY id COLLATE "C"',cid)]
    def directory_recipient(self,cid,addr):return self.base._read("SELECT "+CONTACT+' FROM contacts WHERE customer_id=%s AND lower(trim(email))=%s ORDER BY id COLLATE "C" LIMIT 1',cid,addr).fetchone()
    def directory_records(self,cid):return [dict(r) for r in self.base._read("SELECT "+RECORD+' FROM unified_contact_records WHERE customer_id=%s ORDER BY role_score DESC,eligible_for_lanjing DESC,email COLLATE "C"',cid)]

def prepare(conn,cid,recipient,*,repository=None,knowledge=None):
    if repository is not None and (repository.conn is not conn or type(knowledge) is not IsolatedKnowledge):
        raise PermissionError("Explicit scoped archive required")
    customer,history=FIRST._facts(conn,cid,recipient,require_link=False,repository=repository,knowledge=knowledge)
    errors=FIRST._restriction_errors(customer,history,recipient)
    if errors:raise FIRST.WorkspaceError("historical_restriction: "+ "; ".join(errors))
    if REFERRAL.recipient_block(history,company_domain=customer.get("domain") or "",to_addr=recipient) or REFERRAL.relationship_first_touch_block(conn,customer,history,recipient,repository=repository):
        raise FIRST.WorkspaceError("historical_referral_already_completed")
    pack=REFERRAL.provider_history_pack(history,company_domain=customer.get("domain") or "")
    routes=REFERRAL.relationship_routes(conn,customer,history,repository=repository)
    digest=hashlib.sha256(json.dumps({"history":pack,"routes":routes,"country_release":customer["owner_country_release_approved"]},sort_keys=True,ensure_ascii=False,default=str).encode()).hexdigest()
    return {"full_historical_relationship":pack,"history_digest":digest}
