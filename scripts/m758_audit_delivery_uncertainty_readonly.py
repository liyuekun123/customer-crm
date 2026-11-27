"""M758: aggregate-only, read-only delivery uncertainty evidence audit."""
from pathlib import Path
import json
from m756_audit_production_mapping_readonly import ROOT,connect_readonly

CRM=ROOT/"server/data/lanjing_crm.db"
ALEX=ROOT.parent/"luoke-email-mcp/lanjing_outbox.db"
IRIS=ROOT/"runtime/iris_email_outbox.db"
def audit(crm=CRM,alex=ALEX,iris=IRIS):
    with connect_readonly(crm) as c,connect_readonly(alex) as a,connect_readonly(iris) as i:
        uncertain=c.execute("""SELECT email_mcp_msgid,smtp_message_id,smtp_status,
            delivery_status,approval_status,sales_owner_user_id,mailbox_account_id,
            sent_at FROM email_outbox WHERE status='delivery_unconfirmed'""").fetchall()
        failed=a.execute("""SELECT msgid,external_id,smtp_message_id,smtp_status,
            last_attempt_at,sent_at,error FROM outbox WHERE status='failed'""").fetchall()
        alex_by_job={r[0]:r for r in a.execute(
            "SELECT msgid,status,smtp_message_id,smtp_status,sent_at FROM outbox")}
        alex_by_smtp={r[2]:r for r in alex_by_job.values() if r[2]}
        rows=[]
        for job,mid,smtp,delivery,approval,owner,mailbox,sent in uncertain:
            linked=alex_by_job.get(job)
            smtp_link=alex_by_smtp.get(mid)
            rows.append({"remote_job_match":bool(linked),
                         "remote_job_status":linked[1] if linked else None,
                         "smtp_id_match":bool(smtp_link),
                         "smtp_status":smtp,"delivery_status":delivery,
                         "approval_status":approval,
                         "owner_field_present":owner is not None,
                         "mailbox_field_present":mailbox is not None,
                         "crm_sent_at_present":sent is not None,
                         "legacy_sent_at_present":bool(linked and linked[4]),
                         "evidence_is_independent_smtp_receipt":False})
        iris_n=i.execute("SELECT count(*) FROM outbox").fetchone()[0]
    return {"crm_delivery_unconfirmed":len(rows),"uncertain_evidence":rows,
        "alex_failed_count":len(failed),
        "alex_failed_with_smtp_message_id":sum(bool(r[2]) for r in failed),
        "alex_failed_with_last_attempt":sum(bool(r[4]) for r in failed),
        "alex_failed_with_error":sum(bool(r[6]) for r in failed),
        "alex_failed_with_sent_at":sum(bool(r[5]) for r in failed),
        "iris_approved_send_history_user_confirmed":False,
        "iris_queue_rows":iris_n,
        "iris_queue_zero_expected":iris_n==0,
        "production_switch_ready":False,"can_send":False,"can_stop_4192":False,
        "blockers":["delivery_unconfirmed_requires_external_evidence",
                    "failed_smtp_status_not_delivery_proof",
                    "historical_sender_account_missing",
                    "runtime_writer_exclusion_unproven"]}
if __name__=="__main__":print(json.dumps(audit(),ensure_ascii=False,sort_keys=True))
