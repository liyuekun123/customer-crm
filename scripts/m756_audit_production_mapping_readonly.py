"""M756 aggregate-only production read-only schema/record mapping audit."""
import json
from pathlib import Path
import sqlite3

ROOT=Path(__file__).resolve().parents[1]
CRM=ROOT/"server/data/lanjing_crm.db"
LEGACY=ROOT.parent/"luoke-email-mcp/lanjing_outbox.db"
REQUIRED_CRM=("id","mailbox_account_id","smtp_message_id","email_mcp_msgid",
              "status","approval_status","approved_content_hash","in_reply_to",
              "references_json","smtp_status")
REQUIRED_LEGACY=("msgid","external_id","smtp_message_id","sent_at","status",
                 "smtp_status","in_reply_to","references_json","request_hash")

def connect_readonly(path):
    p=Path(path).resolve(strict=True)
    c=sqlite3.connect(p.as_uri()+"?mode=ro",uri=True)
    c.execute("PRAGMA query_only=ON")
    return c

def cols(c,table):
    return {r[1] for r in c.execute('PRAGMA table_info("'+table+'")')}

def count(c,sql):
    return c.execute(sql).fetchone()[0]

def audit(crm=CRM,legacy=LEGACY):
    with connect_readonly(crm) as a,connect_readonly(legacy) as b:
        ca=cols(a,"email_outbox");cb=cols(b,"outbox")
        missing_crm=sorted(set(REQUIRED_CRM)-ca)
        missing_legacy=sorted(set(REQUIRED_LEGACY)-cb)
        result={"crm_columns_missing":missing_crm,"legacy_columns_missing":missing_legacy,
                "crm_rows":count(a,"SELECT count(*) FROM email_outbox"),
                "legacy_rows":count(b,"SELECT count(*) FROM outbox"),
                "production_switch_ready":False,"can_send":False,"can_stop_4192":False,
                "crm_writes":0,"queue_writes":0,"smtp_messages_sent":0}
        if missing_crm or missing_legacy:
            result["blockers"]=["schema_mapping_incomplete"]
            return result
        result.update({
          "crm_missing_mailbox":count(a,"SELECT count(*) FROM email_outbox WHERE mailbox_account_id IS NULL"),
          "crm_missing_approval_hash":count(a,"SELECT count(*) FROM email_outbox WHERE approved_content_hash IS NULL"),
          "crm_missing_smtp_message_id":count(a,"SELECT count(*) FROM email_outbox WHERE smtp_message_id IS NULL"),
          "legacy_missing_smtp_message_id":count(b,"SELECT count(*) FROM outbox WHERE smtp_message_id IS NULL"),
          "legacy_missing_sent_at":count(b,"SELECT count(*) FROM outbox WHERE sent_at IS NULL"),
          "legacy_ambiguous_sending":count(b,"SELECT count(*) FROM outbox WHERE status IN ('sending','delivery_unknown')"),
          "legacy_duplicate_smtp_message_id":count(b,"SELECT count(*) FROM (SELECT smtp_message_id FROM outbox WHERE smtp_message_id IS NOT NULL GROUP BY smtp_message_id HAVING count(*)>1)"),
          "legacy_orphan_external_id":count(b,"SELECT count(*) FROM outbox WHERE external_id IS NULL"),
        })
        # Aggregate only; no raw email addresses, subjects, content, IDs.
        result["blockers"]=["mailbox_binding_not_independently_proven",
                            "approval_snapshot_not_cross_verified",
                            "smtp_acceptance_not_independently_proven",
                            "iris_physical_queue_not_independently_audited",
                            "cross_database_atomicity_unproven",
                            "legacy_unresolved_delivery_requires_reconciliation"]
        return result
if __name__=="__main__":
    print(json.dumps(audit(),ensure_ascii=False,sort_keys=True))
