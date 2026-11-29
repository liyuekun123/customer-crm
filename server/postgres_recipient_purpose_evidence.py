"""Read-only source revalidation for already-recorded purpose recovery.

No new recovery seeding, contact MX write, draft replacement or remote receipt.
Reuse original source/eligible/current decisions and canonical content hash.
"""
from postgres_qev_gate import RecoveryEvidence, PurposeRecoveryEvidence, PurposeSeedEvidence, RecoveryDraftEvidence, GenericPrewriteEvidence, RecoveryClaimEvidence, RecoverySwapEvidence
from qev_repository import QEVRepository
import approval_evidence_repository as E
from database_access import Statement

MAIL="id,customer_id,contact_id,task_id,to_addr,cc,subject,body_text,body_html,attachments_json,send_at_beijing,reply_to_inbound_id,in_reply_to,references_json,status,approval_status,content_hash,approved_content_hash,email_mcp_msgid,smtp_message_id,crm_event_id,approved_at,scheduled_at,sent_at,ai_metadata_json,review_held_at,sales_owner_user_id,mailbox_account_id,sender_identity_hash,signature_snapshot_hash"
CONTACT="id,customer_id,email,name,role,role_class,email_type,notes"
READS={
    "email_outbox":MAIL,
    "contacts":CONTACT,
    "customers":"id,status,excluded,merged_into,owner_user_id,domain",
    "tasks":"id,customer_id,status,task_type,is_send,claimed_by,lease_until",
    "personal_email_handoff_intents":"email_id,state,remote_msgid,sales_owner_user_id,mailbox_account_id",
    "whatsapp_outbox":"customer_id,status,sent_event_id,extension_status",
    "crm_intake_trial_jobs":"customer_id,stage,outbox_id,contact_id",
    "events":"customer_id,direction,event_type",
    "email_inbound":"customer_id,kind,match_status",
}
# Optional legacy immediate-intent relation: only email_id is required when
# present. The original SQLite check also tolerates an absent table.
RECIPIENT=Statement("SELECT "+CONTACT+" FROM contacts WHERE customer_id=:cid AND lower(trim(email))=:addr",
    "SELECT "+CONTACT+" FROM contacts WHERE customer_id=%(cid)s AND lower(trim(email))=%(addr)s",("cid","addr"))


class PurposeEvidence:
    def __init__(self,conn,*,identity=None):
        self.conn=conn
        self.identity=identity if identity is not None else RecoveryEvidence(conn)
        if type(self.identity) not in (RecoveryEvidence,PurposeRecoveryEvidence,PurposeSeedEvidence,RecoveryDraftEvidence,GenericPrewriteEvidence,RecoveryClaimEvidence,RecoverySwapEvidence) or self.identity.conn is not conn:
            raise PermissionError("Purpose source identity mismatch")
        self.qev_repo=QEVRepository(conn,dialect="postgresql")
        for table in READS:self._relation(table)

    def _relation(self,table,optional=False):
        self.identity._check()
        row=self.conn.execute("""SELECT n.nspname,c.relkind FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
            WHERE c.oid=pg_catalog.to_regclass(%s)""",(table,)).fetchone()
        if row is None and optional:return False
        if row is None or tuple(row)!=("p3_prospect","r"):
            raise PermissionError("Unexpected purpose evidence relation")
        return True

    def _read(self,sql,*args):
        self.identity._check()
        return self.conn.execute(sql,args)

    def parent(self,eid):return self._read("SELECT "+MAIL+" FROM email_outbox WHERE id=%s",eid).fetchone()
    def handoff(self,eid):return self._read("SELECT state,remote_msgid,sales_owner_user_id,mailbox_account_id FROM personal_email_handoff_intents WHERE email_id=%s",eid).fetchone()
    def has_handoff(self,eid):
        if self.handoff(eid):return True
        return self._relation("personal_email_immediate_intents",optional=True) and bool(self._read("SELECT 1 FROM personal_email_immediate_intents WHERE email_id=%s",eid).fetchone())
    def customer(self,cid):return self._read("SELECT "+READS["customers"]+" FROM customers WHERE id=%s",cid).fetchone()
    def task(self,tid,cid):return self._read("SELECT "+READS["tasks"]+" FROM tasks WHERE id=%s AND customer_id=%s",tid,cid).fetchone()
    def other_send_task(self,cid,tid):return self._read("SELECT 1 FROM tasks WHERE customer_id=%s AND id<>%s AND status='open' AND is_send=1 LIMIT 1",cid,tid).fetchone()
    def other_whatsapp(self,cid):return self._read("SELECT 1 FROM whatsapp_outbox WHERE customer_id=%s AND status NOT IN ('cancelled','failed') LIMIT 1",cid).fetchone()
    def other_email(self,cid,eid):return self._read("SELECT 1 FROM email_outbox WHERE customer_id=%s AND id<>%s AND status NOT IN ('cancelled','failed') LIMIT 1",cid,eid).fetchone()
    def trial(self,cid):return self._read("SELECT "+READS["crm_intake_trial_jobs"]+" FROM crm_intake_trial_jobs WHERE customer_id=%s",cid).fetchone()
    def contact(self,ct,cid):return self._read("SELECT "+CONTACT+" FROM contacts WHERE id=%s AND customer_id=%s",ct,cid).fetchone()
    def current(self,job):return self._read("SELECT "+MAIL+" FROM email_outbox WHERE customer_id=%s AND contact_id=%s AND status='awaiting_approval' AND lower(trim(to_addr))=%s",job["customer_id"],job["failed_contact_id"],job["failed_email"])
    def recipient_contacts(self,cid,addr):
        sql,args=RECIPIENT.bind({"cid":cid,"addr":addr},dialect="postgresql")
        self.identity._check()
        return self.conn.execute(sql,args).fetchall()
    def has_touch(self,cid):
        self.identity._check()
        for stmt in E.TOUCH:
            sql,args=stmt.bind({"cid":cid},dialect="postgresql")
            if self.conn.execute(sql,args).fetchone():return True
        return False
