"""M757 status-stratified privacy-safe read-only queue reconciliation."""
from collections import Counter
from pathlib import Path
import json
from m756_audit_production_mapping_readonly import ROOT,connect_readonly

CRM=ROOT/"server/data/lanjing_crm.db"
ALEX=ROOT.parent/"luoke-email-mcp/lanjing_outbox.db"
IRIS=ROOT/"runtime/iris_email_outbox.db"
def summary(rows,fields):
    out={}
    for field in fields:
        out[field]={str(k) if k is not None else "<NULL>":v
                    for k,v in sorted(Counter(row[field] for row in rows).items(),
                                      key=lambda kv:str(kv[0]))}
    return out
def audit(crm=CRM,alex=ALEX,iris=IRIS):
    with connect_readonly(crm) as c,connect_readonly(alex) as a,connect_readonly(iris) as i:
        crm_rows=[dict(zip(("status","approval_status","smtp_status","email_mcp_msgid",
            "smtp_message_id","approved_content_hash","mailbox_account_id","delivery_status"),
            row)) for row in c.execute("""SELECT status,approval_status,smtp_status,
            email_mcp_msgid,smtp_message_id,approved_content_hash,mailbox_account_id,
            delivery_status FROM email_outbox""")]
        alex_rows=[dict(zip(("status","smtp_status","msgid","external_id","smtp_message_id","sent_at"),
            row)) for row in a.execute("""SELECT status,smtp_status,msgid,external_id,
            smtp_message_id,sent_at FROM outbox""")]
        iris_rows=[dict(zip(("status","smtp_status","msgid","external_id","smtp_message_id","sent_at"),
            row)) for row in i.execute("""SELECT status,smtp_status,msgid,external_id,
            smtp_message_id,sent_at FROM outbox""")]
    def grouped(rows,source):
        out={}
        for status in sorted({r["status"] for r in rows},key=str):
            subset=[r for r in rows if r["status"]==status]
            entry={"count":len(subset),
                   "missing_smtp_message_id":sum(not r["smtp_message_id"] for r in subset)}
            if source=="crm":
                entry.update(missing_mailbox=sum(not r["mailbox_account_id"] for r in subset),
                    missing_approval_hash=sum(not r["approved_content_hash"] for r in subset),
                    missing_remote_job_id=sum(not r["email_mcp_msgid"] for r in subset))
            else:
                entry.update(missing_sent_at=sum(not r["sent_at"] for r in subset),
                             missing_external_id=sum(not r["external_id"] for r in subset))
            out[str(status)]=entry
        return out
    alex_msgids={r["msgid"] for r in alex_rows if r["msgid"]}
    alex_smtp={r["smtp_message_id"] for r in alex_rows if r["smtp_message_id"]}
    iris_msgids={r["msgid"] for r in iris_rows if r["msgid"]}
    iris_smtp={r["smtp_message_id"] for r in iris_rows if r["smtp_message_id"]}
    return {"crm_by_status":grouped(crm_rows,"crm"),
            "alex_by_status":grouped(alex_rows,"legacy"),
            "iris_by_status":grouped(iris_rows,"legacy"),
            "iris_queue_path_configured":"runtime/iris_email_outbox.db",
            "iris_queue_exists":Path(iris).exists(),
            "crm_remote_job_id_match_alex":sum(bool(r["email_mcp_msgid"]) and r["email_mcp_msgid"] in alex_msgids for r in crm_rows),
            "crm_remote_job_id_match_iris":sum(bool(r["email_mcp_msgid"]) and r["email_mcp_msgid"] in iris_msgids for r in crm_rows),
            "crm_smtp_id_match_alex":sum(bool(r["smtp_message_id"]) and r["smtp_message_id"] in alex_smtp for r in crm_rows),
            "crm_smtp_id_match_iris":sum(bool(r["smtp_message_id"]) and r["smtp_message_id"] in iris_smtp for r in crm_rows),
            "crm_statuses":summary(crm_rows,("status","approval_status","smtp_status")),
            "production_switch_ready":False,"can_send":False,"can_stop_4192":False,
            "blockers":["runtime_iris_queue_binding_not_attested",
                        "cross_database_identity_mapping_not_proven",
                        "historical_smtp_acceptance_not_independently_proven",
                        "old_writer_exclusivity_not_proven"]}
if __name__=="__main__":print(json.dumps(audit(),ensure_ascii=False,sort_keys=True))
