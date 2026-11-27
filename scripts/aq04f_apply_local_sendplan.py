"""AQ-04F: attach DST-safe local working-hour plans to existing pilot drafts.

No Email MCP dispatch. Changing the approved schedule changes the content hash,
so any existing approval is invalidated and an explicit re-approval is needed.
Dry-run by default; only fixed QA clone or the active Lanjing DB may be used.
"""
from __future__ import annotations
import argparse,datetime as dt,json,sqlite3,sys
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT=Path(__file__).resolve().parent.parent
sys.path.insert(0,str(ROOT/"server"))
import aq04e_local_send_plan as PLAN
import email_outbox_service as EOS
import company_runtime_scope as CRS
import luoke_business_context as LBC
import services as SV
from db import now_str

LIVE=(ROOT/"server/data/lanjing_crm.db").resolve()
QA=(ROOT/"backups/aq04f_local_send_20261023_101602/lanjing_qa.db").resolve()
FIXED={
    "EML-0027":("PRO-0008","CUS-0289","CON-0082","泰国"),
    "EML-0028":("PRO-0020","CUS-0290","CON-0083","越南"),
    "EML-0029":("PRO-0026","CUS-0291","CON-0084","荷兰"),
}


def update(db_path,apply=False,ref=None):
    path=Path(db_path).resolve()
    if path not in (LIVE,QA) or CRS.active_company()!="LANJING" or LBC.PUBLIC_BRAND!="lanjing":
        raise ValueError("AQ04F refuses any non-Lanjing active database")
    conn=sqlite3.connect(str(path))
    conn.row_factory=sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        rows={}
        for mid,(cid,cust,contact,country) in FIXED.items():
            row=conn.execute("SELECT * FROM email_outbox WHERE id=?",(mid,)).fetchone()
            customer=conn.execute("SELECT id,country,tz FROM customers WHERE id=?",(cust,)).fetchone()
            candidate=conn.execute("SELECT id,discovery_status,crm_customer_id FROM prospect_candidates WHERE id=?",(cid,)).fetchone()
            if not row or not customer or not candidate:
                raise ValueError("missing AQ04F frozen candidate/customer/draft "+mid)
            row=dict(row)
            if (row["customer_id"]!=cust or row["contact_id"]!=contact
                or candidate["crm_customer_id"]!=cust or candidate["discovery_status"]!="promoted_to_crm"
                or customer["country"]!=country):
                raise ValueError("linked customer/identity drift "+mid)
            meta=json.loads(row.get("ai_metadata_json") or "{}")
            if meta.get("aq04d_candidate_id")!=cid or meta.get("company_id")!="LANJING":
                raise ValueError("not a frozen AQ04D draft "+mid)
            if row.get("status") not in ("approved","awaiting_approval","draft"):
                raise ValueError("outbox progressed beyond editable stage "+mid)
            if (row.get("sent_at") or row.get("scheduled_at") or row.get("smtp_message_id")
                 or row.get("email_mcp_msgid") or row.get("send_at_utc")
                 or row.get("crm_event_id")):
                raise ValueError("this draft already has sending/durable evidence "+mid)
            if row.get("send_at_beijing"):
                if (meta.get("local_send_policy")=="aq04f-client-business-hours-v1"
                    and meta.get("planned_client_local")
                    and meta.get("local_timezone")==SV.tz_for(country,customer["tz"])
                    and row.get("content_hash")==EOS.compute_content_hash(row)):
                    rows[mid]={"customer":cust,"candidate":cid,
                               "planned_local":meta["planned_client_local"],
                               "tz":meta["local_timezone"],
                               "send_at_beijing":row["send_at_beijing"],
                               "old_status":row["status"],"new_status":row["status"],
                               "already_planned":True,"approval_invalidated":False}
                    continue
                raise ValueError("a different plan already exists; refuse rewriting "+mid)
            if row.get("content_hash") != EOS.compute_content_hash(row):
                raise ValueError("outbox content hash drift "+mid)
            if row["status"]=="approved" and not EOS.approval_valid(row):
                raise ValueError("approved version is not valid "+mid)
            send=PLAN.proposed(country,customer["tz"],ref=ref)
            new=dict(row,send_at_beijing=send["send_at_beijing"])
            digest=EOS.compute_content_hash(new)
            was_approved=row["status"]=="approved"
            rows[mid]={"customer":cust,"candidate":cid,"planned_local":send["send_local"],
                       "tz":send["tz"],"send_at_beijing":send["send_at_beijing"],
                       "old_status":row["status"],"new_status":"awaiting_approval",
                       "approval_invalidated":was_approved}
            if not apply:continue
            conn.execute("UPDATE customers SET tz=COALESCE(tz,?) WHERE id=?",(send["tz"],cust))
            old_meta=meta.copy()
            meta.update({"local_send_policy":"aq04f-client-business-hours-v1",
                         "local_timezone":send["tz"],"planned_client_local":send["send_local"],
                         "requires_human_reapproval_due_to_time_change":was_approved,
                         "dispatch_authorized":False})
            conn.execute(
                """UPDATE email_outbox
                   SET send_at_beijing=?,content_hash=?,status='awaiting_approval',
                       approval_status='awaiting_approval',approved_content_hash=NULL,
                       approved_at=NULL,approved_by=NULL,
                       ai_metadata_json=?,updated_at=?
                   WHERE id=? AND status=? AND content_hash=? AND send_at_beijing IS NULL""",
                (send["send_at_beijing"],digest,json.dumps(meta,ensure_ascii=False),now_str(),
                 mid,row["status"],row["content_hash"]),
            )
            if conn.execute("SELECT changes()").fetchone()[0] != 1:
                raise ValueError("concurrent edit of "+mid)
            SV.log_change(conn,"email_outbox",mid,"send_at_beijing",
                          None,send["send_at_beijing"],
                          reason="首次开发按客户当地15:30工作日定时；没有排程或发送",actor="agent")
            if was_approved:
                SV.log_change(conn,"email_outbox",mid,"approval_status",
                              "approved","awaiting_approval",
                              reason="发送时间属于已批准内容版本；旧批准时间 "+str(row.get("approved_at"))+
                              " 已作废，需人工审核新时间后重新批准",actor="system")
            if not customer["tz"]:
                SV.log_change(conn,"customers",cust,"tz",None,send["tz"],
                              reason="根据已核实国家补客户 IANA 时区（夏令时由ZoneInfo计算）",
                              actor="agent")
        if apply:conn.commit()
        else:conn.rollback()
        return {"mode":"applied" if apply else "dry-run","items":rows,
                "scheduled_with_email_mcp":False,"sent":False,
                "automatic_approval":False}
    except Exception:
        conn.rollback()
        raise
    finally:conn.close()


if __name__=="__main__":
    a=argparse.ArgumentParser()
    a.add_argument("--database",default=str(LIVE))
    a.add_argument("--apply",action="store_true")
    options=a.parse_args()
    print(json.dumps(update(options.database,apply=options.apply),ensure_ascii=False,indent=2))
