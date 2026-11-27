"""Repair one approved, unqueued Lanjing development mail missing its local plan.

Dry-run default, fixed QA/production DB allowlist. This never calls Email MCP
or SMTP. A separately verified not_found job result is required before --apply.
Changing send_at alters the approval hash, thus the old approval is revoked.
"""
from __future__ import annotations
import argparse,json,sqlite3,sys
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))
import email_local_hours_policy as H
import email_outbox_service as EOS
import company_runtime_scope as CRS
import luoke_business_context as LBC
import services as SV
from db import now_str

LIVE=(ROOT/"server/data/lanjing_crm.db").resolve()
QA=(ROOT/"backups/global_local_hours_20261023_220704/lanjing_qa.db").resolve()
ID,CUS,CONTACT="EML-0096","CUS-0035","CON-0091"

def fix(path,apply=False,external_status="not_found",ref=None):
    path=Path(path).resolve()
    if (path not in (LIVE,QA) or CRS.active_company()!="LANJING"
            or LBC.PUBLIC_BRAND!="lanjing"):
        raise ValueError("not Lanjing isolated or production workspace")
    if external_status!="not_found":
        raise ValueError("Email MCP job must be confirmed absent")
    c=sqlite3.connect(str(path),timeout=20)
    c.row_factory=sqlite3.Row
    try:
        c.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        row=c.execute("SELECT * FROM email_outbox WHERE id=?",(ID,)).fetchone()
        cust=c.execute("SELECT * FROM customers WHERE id=?",(CUS,)).fetchone()
        if not row or not cust:raise ValueError("approved mail or customer missing")
        m=dict(row);customer=dict(cust)
        if (m["customer_id"]!=CUS or m["contact_id"]!=CONTACT
            or m["to_addr"]!="sales@bulbul.in"
            or m["reply_to_inbound_id"] or m["in_reply_to"]
            or customer["country"]!="印度"
            or m["status"] not in ("approved","awaiting_approval")
            or m.get("sent_at") or m.get("scheduled_at") or m.get("crm_event_id")
            or m.get("email_mcp_msgid") or m.get("smtp_message_id")
            or m.get("send_at_utc")):
            raise ValueError("mail scope changed or outbound evidence present")
        if EOS.compute_content_hash(m)!=m["content_hash"]:
            raise ValueError("content hash is stale")
        if m["status"]=="approved" and not EOS.approval_valid(m):
            raise ValueError("approved hash is not valid")
        meta=json.loads(m.get("ai_metadata_json") or "{}")
        if meta.get("workflow")!="bounce_replacement_contact":
            raise ValueError("not bounce-replacement first-touch")
        if m["send_at_beijing"]:
            if meta.get("local_send_policy")==H.POLICY:
                result={"already_planned":True,"send_at_beijing":m["send_at_beijing"],
                        "status":m["status"]}
                c.rollback()
                return result
            raise ValueError("existing different planned time; don't overwrite")
        plan=H.next_plan(customer,ref=ref)
        new=dict(m,send_at_beijing=plan["send_at_beijing"])
        digest=EOS.compute_content_hash(new)
        if apply:
            meta.update({"local_send_policy":H.POLICY,
                         "planned_client_local":plan["send_local"],
                         "local_timezone":plan["tz"],
                         "dispatch_authorized":False,
                         "requires_human_reapproval_due_to_time_change":m["status"]=="approved"})
            change=c.execute(
                """UPDATE email_outbox
                    SET send_at_beijing=?, content_hash=?, ai_metadata_json=?,
                        status='awaiting_approval', approval_status='awaiting_approval',
                        approved_at=NULL, approved_by=NULL, approved_content_hash=NULL,
                        updated_at=?
                    WHERE id=? AND status=? AND content_hash=? AND send_at_beijing IS NULL""",
                (plan["send_at_beijing"],digest,json.dumps(meta,ensure_ascii=False),
                 now_str(),ID,m["status"],m["content_hash"]))
            if change.rowcount!=1:raise ValueError("concurrent edit detected")
            SV.log_change(c,"email_outbox",ID,"send_at_beijing",None,plan["send_at_beijing"],
                actor="agent",reason="恢复澜晶全部开发邮件当地工作时间策略：退信后换联系人新草稿原缺计划；不触发实际发送")
            if m["status"]=="approved":
                SV.log_change(c,"email_outbox",ID,"approval_status","approved","awaiting_approval",
                    actor="system",reason="发送时间变更使原批准内容哈希失效，需要人工复核新的计划后再批准")
            newer=dict(c.execute("SELECT * FROM email_outbox WHERE id=?",(ID,)).fetchone())
            if (EOS.compute_content_hash(newer)!=newer["content_hash"]
                 or newer["send_at_beijing"]!=plan["send_at_beijing"]
                 or newer["status"]!="awaiting_approval"
                 or newer.get("sent_at") or newer.get("scheduled_at")):
                raise ValueError("post-edit invariants failed")
            c.commit()
        else:c.rollback()
        return {"mode":"applied" if apply else "dry_run","email":ID,
                "customer":CUS,"country":customer["country"],
                "new_local_time":plan["send_local"],"new_timezone":plan["tz"],
                "new_send_at_beijing":plan["send_at_beijing"],
                "old_status":m["status"],"new_status":"awaiting_approval",
                "old_approval_revoked":m["status"]=="approved",
                "created_new_email":False,"scheduled":False,"sent":False}
    except Exception:
        c.rollback()
        raise
    finally:c.close()

if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--database",default=str(LIVE))
    parser.add_argument("--apply",action="store_true")
    a=parser.parse_args()
    print(json.dumps(fix(a.database,a.apply),ensure_ascii=False,indent=2))
