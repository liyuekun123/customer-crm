"""Read-only recovery draft prerequisites, including real signed mock receipt.

Not an AI generation permit, a draft writer or an approval/dispatch entry.
The later write transaction must revalidate; snapshots do not reserve work.
"""
import os
import httpx
from postgres_qev_gate import RecoveryDraftEvidence
from postgres_recipient_purpose_evidence import PurposeEvidence, READS, MAIL
from postgres_qev_recovery import GRANTS as RECOVERY_GRANTS
from mailbox_identity_repository import IdentityRepository
from postgres_worker_preflight import missing_prerequisites
import lanjing_qev_contact_recovery as R
import lanjing_recipient_purpose_recovery as P
import multi_sales_step4_transport as STEP4

MAIL_FIELDS=MAIL+",created_at,updated_at"
GRANTS={t:ops["SELECT"] for t,ops in RECOVERY_GRANTS.items() if "SELECT" in ops}
for t,cols in READS.items():
    if t not in GRANTS:GRANTS[t]=cols
    elif GRANTS[t] is not None:GRANTS[t]=",".join(dict.fromkeys((GRANTS[t]+","+cols).split(",")))
GRANTS["email_outbox"]=",".join(dict.fromkeys((GRANTS["email_outbox"]+","+MAIL_FIELDS).split(",")))
GRANTS["customers"]+=",country"
GRANTS["crm_users"]="id,username,role,status"
GRANTS["channel_accounts"]="id,company_id,channel,address_normalized,enabled,verification_status"
GRANTS["user_channel_bindings"]="user_id,account_id,permission,active"
GRANTS["mailbox_transport_profiles"]="mailbox_account_id,transport_key,status"
# Not needed for the local preflight: no procurement/notification/event writes,
# provider secrets, signatures or full account credentials.
for t in ("crm_notifications","crm_procurement_research","crm_contact_recovery_events","crm_qev_api_evidence","crm_qev_api_audit"):
    GRANTS.pop(t,None)


class ReceiptIdentityStore(IdentityRepository):
    full_registry=True
    def __init__(self,port):
        super().__init__(port.conn,dialect="postgresql")
        self.port=port
    def execute(self,statement,**values):
        self.port.identity._check()
        return super().execute(statement,**values)
    def account(self,uid,account):
        if not account:raise ValueError("Frozen account required")
        return self.port._read("""SELECT c.id,c.company_id,c.channel,c.address_normalized,c.enabled,c.verification_status,
          b.permission,b.active binding_active,u.status user_status,p.transport_key endpoint,p.status transport_status
          FROM channel_accounts c JOIN user_channel_bindings b ON b.account_id=c.id AND b.user_id=%s
          JOIN crm_users u ON u.id=b.user_id LEFT JOIN mailbox_transport_profiles p ON p.mailbox_account_id=c.id
          WHERE c.id=%s AND c.company_id='LANJING' AND c.channel='email'""",uid,account).fetchone()


class RecoveryDraftPort(PurposeEvidence):
    def __init__(self,conn):
        super().__init__(conn,identity=RecoveryDraftEvidence(conn))
        if conn.execute("SHOW transaction_read_only").fetchone()[0]!="on":
            raise PermissionError("Read-only recovery draft snapshot required")
        for table in GRANTS:self._relation(table)
        # The mapped schema has no legacy message_id column. If a future
        # schema adds it, never silently omit that original immutable guard.
        if conn.execute("""SELECT 1 FROM pg_catalog.pg_attribute
            WHERE attrelid=pg_catalog.to_regclass('email_outbox')
              AND attname='message_id' AND attnum>0 AND NOT attisdropped""").fetchone():
            raise RuntimeError("Recovery draft projection requires message_id migration")
        self.identity_store=ReceiptIdentityStore(self)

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


def inspect_isolated(pool,job_id,*,transport,key):
    if os.environ.get("CRM_TEST_MODE")!="1" or type(transport) is not httpx.MockTransport or not isinstance(key,bytes) or len(key)<32:
        raise PermissionError("Synthetic signed receipt only")
    with pool.transaction(read_only=True) as c:
        port=RecoveryDraftPort(c)
        if missing_prerequisites(c,"qev_draft_reader"):raise PermissionError("Missing recovery draft read privileges")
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
        old=R._old_draft_for_atomic_replacement(c,job,repository=port,
            receipt_fn=lambda conn,uid,eid:STEP4.receipt(conn,uid,eid,transport=transport,key=key,repository=port))
        return {"local_checks_passed":True,"job_id":job_id,"selected_contact_id":person["id"],
            "old_email_id":old["id"] if old else None,"old_content_hash":old["content_hash"] if old else None,
            "old_updated_at":old["updated_at"] if old else None,"signed_mock_not_found":bool(old),
            "ai_authorized":False,"created":False,"approved":False,"sent":False}
