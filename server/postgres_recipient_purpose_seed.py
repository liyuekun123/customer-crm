"""Isolated original purpose seeding, separate from technical MX writer."""
import os
from postgres_qev_gate import PurposeSeedEvidence
from postgres_recipient_purpose_evidence import PurposeEvidence, READS, MAIL
from postgres_recipient_purpose_worker import AUDIT_COLUMNS
from postgres_worker_preflight import missing_prerequisites
import lanjing_recipient_purpose_recovery as P

GRANTS={t:{"SELECT":cols} for t,cols in READS.items()}
GRANTS["email_outbox"]["SELECT"]+=",created_at,updated_at"
GRANTS["email_outbox"]["UPDATE"]="review_held_at,updated_at"
TASK_FIELDS="processing_state,kind,next_worker_at,note,updated_at"
GRANTS["tasks"]["SELECT"]+=","+TASK_FIELDS
GRANTS["tasks"]["UPDATE"]=TASK_FIELDS
GRANTS["crm_contact_recovery_jobs"]={"SELECT":"id,customer_id,failed_email,state","INSERT":"customer_id,owner_user_id,failed_contact_id,failed_email,verification_at,verification_reason,state,last_reason,next_worker_at,created_at,updated_at"}
GRANTS["crm_contact_recovery_events"]={"INSERT":"recovery_id,happened_at,old_state,new_state,reason,selected_contact_id,new_email_id,actor"}
GRANTS["change_log"]={"INSERT":",".join(AUDIT_COLUMNS)}


class PurposeSeedPort(PurposeEvidence):
    def __init__(self,conn):
        super().__init__(conn,identity=PurposeSeedEvidence(conn))
        for table in ("crm_contact_recovery_jobs","crm_contact_recovery_events","change_log"):
            self._relation(table)

    def seed_rows(self):
        return self._read("SELECT "+MAIL+" FROM email_outbox WHERE status='awaiting_approval' AND ai_metadata_json LIKE '%%restored_personal_cancelled_schedule%%' ORDER BY created_at NULLS FIRST,id COLLATE \"C\"").fetchall()

    def lock_candidate(self,m):
        # Lock both mutable rows before repeating the original eligibility
        # checks. The QEV advisory lock serializes competing recovery seeds.
        task=self._read("SELECT id FROM tasks WHERE id=%s AND customer_id=%s FOR UPDATE",m["task_id"],m["customer_id"]).fetchone()
        if not task:return None
        return self._read("SELECT "+MAIL+" FROM email_outbox WHERE id=%s AND customer_id=%s AND task_id=%s FOR UPDATE",m["id"],m["customer_id"],m["task_id"]).fetchone()

    def existing(self,cid,addr):
        return self._read("SELECT 1 FROM crm_contact_recovery_jobs WHERE customer_id=%s AND failed_email=%s",cid,addr).fetchone()

    def active(self,cid):
        return self._read("SELECT 1 FROM crm_contact_recovery_jobs WHERE customer_id=%s AND state NOT IN ('completed','closed','needs_human','awaiting_approval')",cid).fetchone()

    def hold(self,m,stamp):
        return self._read("""UPDATE email_outbox SET review_held_at=%s,updated_at=%s
            WHERE id=%s AND status='awaiting_approval' AND approval_status='awaiting_approval'
            AND content_hash=%s AND review_held_at IS NULL""",stamp,stamp,m["id"],m["content_hash"]).rowcount

    def insert_job(self,m,addr,stamp,reason):
        return self._read("""INSERT INTO crm_contact_recovery_jobs
            (customer_id,owner_user_id,failed_contact_id,failed_email,verification_at,
             verification_reason,state,last_reason,next_worker_at,created_at,updated_at)
            VALUES(%s,%s,%s,%s,%s,%s,'pending',%s,%s,%s,%s) RETURNING id""",
            m["customer_id"],m["sales_owner_user_id"],m["contact_id"],addr,stamp,reason,reason,stamp,stamp,stamp).fetchone()[0]

    def seed_task(self,tid):
        return self._read("SELECT "+TASK_FIELDS+" FROM tasks WHERE id=%s",tid).fetchone()

    def update_seed_task(self,m,changes):
        return self._read("""UPDATE tasks SET processing_state=%s,kind=%s,next_worker_at=%s,note=%s,updated_at=%s
            WHERE id=%s AND customer_id=%s AND status='open' AND task_type='first_touch'
            AND is_send=0 AND coalesce(claimed_by,'')='' AND coalesce(lease_until,'')=''""",
            *(changes[k] for k in TASK_FIELDS.split(",")),m["task_id"],m["customer_id"]).rowcount

    def seed_audit(self,record):
        if set(record)!=set(AUDIT_COLUMNS) or record["actor"]!=P.ACTOR or not (
            (record["entity"]=="email_outbox" and record["field"]=="review_held_at") or
            (record["entity"]=="tasks" and record["field"] in TASK_FIELDS.split(","))):
            raise ValueError("Unexpected purpose seed audit")
        self._read("INSERT INTO change_log ("+",".join(AUDIT_COLUMNS)+") VALUES ("+",".join(["%s"]*len(AUDIT_COLUMNS))+")",
            *(record[k] for k in AUDIT_COLUMNS))


def seed_isolated(pool,*,limit=100,customer_ids=None):
    if os.environ.get("CRM_TEST_MODE")!="1":raise PermissionError("Isolated purpose seed only")
    with pool.transaction(read_only=True) as c:
        PurposeSeedPort(c)
        if missing_prerequisites(c,"qev_purpose_seed"):
            raise PermissionError("Missing isolated purpose seed privileges")
    with pool.transaction() as c:
        port=PurposeSeedPort(c)
        port.qev_repo.admission_lock()
        return P.seed(c,limit=max(1,min(int(limit),100)),customer_ids=customer_ids,repository=port)
