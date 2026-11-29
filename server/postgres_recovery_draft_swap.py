"""Private synthetic purpose-recovery atomic swap; NOT canonical AI creation."""
import json
from copy import deepcopy
from postgres_recovery_draft_claim import GRANTS as CLAIM_GRANTS, read_admission, _stable
from postgres_recovery_draft_preflight import RecoverySwapPort, inspect_port
from postgres_qev_gate import RecoverySwapEvidence
from postgres_worker_preflight import missing_prerequisites
from approval_repository import PostgresApprovalRepository
from postgres_recipient_purpose_worker import AUDIT_COLUMNS
from approval_draft_persistence import _insert_statement
import lanjing_qev_contact_recovery as R
import lanjing_recipient_purpose_recovery as P
import lanjing_initial_outreach_service as FIRST
import email_outbox_service as EOS
import multi_sales_email_policy as SENDER
import multi_sales_mailbox as MAIL
import services as AUDIT

FIELDS=tuple("""id customer_id contact_id task_id to_addr cc subject body_text body_html
 attachments_json references_json status approval_status content_hash created_at updated_at
 sales_owner_user_id mailbox_account_id sender_identity_hash signature_snapshot_hash ai_metadata_json""".split())
INSERT=_insert_statement("email_outbox",FIELDS)
GRANTS=deepcopy(CLAIM_GRANTS)
GRANTS["recovery_draft_claims"].pop("INSERT")
GRANTS["recovery_draft_claims"]["DELETE"]=None
GRANTS["email_outbox"]["UPDATE"]="status,approval_status,approved_content_hash,approved_at,approved_by,updated_at"
GRANTS["email_outbox"]["INSERT"]=",".join(FIELDS)
GRANTS["tasks"]["UPDATE"]="processing_state,kind,is_send,requires_approval,next_worker_at,updated_at"
GRANTS["crm_intake_trial_jobs"]["UPDATE"]="contact_id,outbox_id,last_error,updated_at"
GRANTS["crm_contact_recovery_jobs"]["UPDATE"]="state,last_reason,next_worker_at,updated_at,selected_contact_id,new_email_id"
GRANTS["crm_contact_recovery_events"]={"INSERT":"recovery_id,happened_at,old_state,new_state,reason,selected_contact_id,new_email_id,actor"}
GRANTS["change_log"]["INSERT"]=",".join(AUDIT_COLUMNS)

def swap_fixture(reader,writer,job_id,*,token,new_id,transport,key):
    # Fixed synthetic content, no caller-supplied AI evidence or arbitrary
    # creator. The canonical writer remains a separate integration blocker.
    if not isinstance(new_id,str) or not new_id.startswith("EML-fixture-swap-"):
        raise PermissionError("Synthetic draft ID required")
    before,receipts=read_admission(reader,job_id,transport=transport,key=key)
    if before["verification_reason"]!=P.REASON or not before["old_email_id"]:
        raise NotImplementedError("Only existing purpose draft swap fixture")
    with writer.transaction(read_only=True) as c:
        RecoverySwapEvidence(c)
        if missing_prerequisites(c,"qev_draft_swap"):raise PermissionError("Missing recovery swap privileges")
    with writer.transaction() as c:
        port=RecoverySwapPort(c)
        approval=PostgresApprovalRepository(c)
        approval.lock()
        port.qev_repo.admission_lock()
        claim=c.execute("SELECT claim_token,snapshot FROM recovery_draft_claims WHERE job_id=%s",(job_id,)).fetchone()
        if not claim or claim[0]!=token:raise RuntimeError("recovery_generation_claim_mismatch")
        after=inspect_port(port,job_id,admission=True,approval=approval,receipt_fn=lambda conn,uid,eid:receipts[(uid,eid)])
        if _stable(before)!=_stable(after) or claim[1]!=_stable(after):
            raise RuntimeError("recovery_generation_snapshot_changed")
        old=dict(port.parent(after["old_email_id"]))
        job=dict(port.job(job_id))
        person=R._revalidated_writing_contact(c,job,repository=port)
        stamp=R.nowstr()
        n=c.execute("""UPDATE email_outbox SET status='cancelled',approval_status='revoked',
            approved_content_hash=NULL,approved_at=NULL,approved_by=NULL,updated_at=%s
            WHERE id=%s AND status=%s AND content_hash=%s AND updated_at=%s
            AND approved_at IS NULL AND scheduled_at IS NULL AND sent_at IS NULL
            AND smtp_message_id IS NULL AND email_mcp_msgid IS NULL""",
            (stamp,old["id"],old["status"],old["content_hash"],old["updated_at"])).rowcount
        if n!=1:raise RuntimeError("recovery_original_cas_failed")
        sender=SENDER.ai_sender_context(c,job["customer_id"],repository=port.identity_store)
        subject="Synthetic recovery fixture"
        body="Synthetic test only; never send."
        if FIRST.copy_errors(subject,body):raise RuntimeError("fixture_copy_invalid")
        row=dict(id=new_id,customer_id=job["customer_id"],contact_id=person["id"],task_id=old["task_id"],
            to_addr=person["email"],cc="",subject=subject,body_text=body,body_html="<p>"+body+"</p>",
            attachments_json="[]",references_json="[]",status="awaiting_approval",approval_status="awaiting_approval",
            created_at=stamp,updated_at=stamp,sales_owner_user_id=sender["user_id"],mailbox_account_id=sender["mailbox_account_id"],
            sender_identity_hash=MAIL.sender_snapshot_hash({"id":sender["mailbox_account_id"],"address_normalized":sender["sender_email"]}),
            signature_snapshot_hash=sender["signature_hash"],ai_metadata_json=json.dumps({"synthetic_fixture":True,"job_id":job_id,"old_email_id":old["id"]}))
        row["content_hash"]=EOS.compute_content_hash(row)
        sql,args=INSERT.bind(row,dialect="postgresql")
        c.execute(sql,args)
        mail=dict(port.parent(new_id))
        if (mail["customer_id"]!=job["customer_id"] or mail["contact_id"]!=person["id"]
            or R.QEV.normalize(mail["to_addr"])!=R.QEV.normalize(person["email"])
            or mail["status"]!="awaiting_approval" or mail["approval_status"]!="awaiting_approval"
            or any(mail.get(k) for k in ("approved_at","scheduled_at","sent_at","in_reply_to","reply_to_inbound_id","smtp_message_id","email_mcp_msgid"))
            or mail["references_json"] not in (None,"","[]") or EOS.compute_content_hash(mail)!=mail["content_hash"]):
            raise RuntimeError("recovery_new_draft_integrity_failed")
        def audit(entity,eid,field,oldvalue,newvalue,reason,actor):
            def write(record):
                c.execute("INSERT INTO change_log ("+",".join(AUDIT_COLUMNS)+") VALUES ("+",".join(["%s"]*len(AUDIT_COLUMNS))+")",tuple(record[k] for k in AUDIT_COLUMNS))
            AUDIT.log_change(c,entity,eid,field,oldvalue,newvalue,reason=reason,actor=actor,write_row=write)
        trial=port.trial(job["customer_id"])
        if trial:
            n=c.execute("""UPDATE crm_intake_trial_jobs SET contact_id=%s,outbox_id=%s,last_error='',updated_at=%s
                WHERE customer_id=%s AND stage='awaiting_approval' AND outbox_id=%s""",
                (person["id"],new_id,stamp,job["customer_id"],old["id"])).rowcount
            if n!=1:raise RuntimeError("recipient_purpose_intake_pointer_changed")
            audit("crm_intake_trial_jobs",job["customer_id"],"recipient_purpose_replacement",old["id"],new_id,P.REASON,P.ACTOR)
        n=c.execute("""UPDATE tasks SET processing_state='awaiting_email_approval',kind='waiting',
            is_send=0,requires_approval=1,next_worker_at=NULL,updated_at=%s
            WHERE id=%s AND customer_id=%s AND status='open' AND is_send=0""",(stamp,old["task_id"],job["customer_id"])).rowcount
        if n!=1:raise RuntimeError("recipient_purpose_task_changed")
        R._transition(c,job,"awaiting_approval","new_independent_verified_contact_awaits_human",
                      contact=person["id"],email_id=new_id,repository=port.qev_repo)
        audit("email_outbox",old["id"],"status",old["status"],"cancelled","synthetic atomic replacement","qev_contact_recovery_worker")
        audit("email_outbox",new_id,"created",None,"awaiting_approval","synthetic atomic replacement","qev_contact_recovery_worker")
        if c.execute("DELETE FROM recovery_draft_claims WHERE job_id=%s AND claim_token=%s",(job_id,token)).rowcount!=1:
            raise RuntimeError("recovery_generation_claim_mismatch")
    return {"created":True,"new_email_id":new_id,"old_email_id":old["id"],"synthetic_fixture":True,
            "approved":False,"scheduled":False,"sent":False}
