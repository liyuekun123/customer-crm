"""TH MasterPlast: enrich auto-matched bounce from user-provided SMTP DSN screenshot.

Safe and idempotent: never re-send. Closes an invalid no-reply email task and
creates one manual contact-research task with a first-party phone reference.
Existing raw DSN status 5.0.0 is retained in email_bounces.status_code.
"""
from __future__ import annotations
import argparse,json,sqlite3,sys
from pathlib import Path
ROOT=Path(__file__).resolve().parent.parent
sys.path.insert(0,str(ROOT/"server"))
import company_runtime_scope as CRS
import luoke_business_context as LBC
import services as SV
from db import IdGen,now_str

LIVE=(ROOT/"server/data/lanjing_crm.db").resolve()
QA=(ROOT/"backups/thmasterplast_bounce_552_20261023_113351/lanjing_qa.db").resolve()
CUSTOMER="CUS-0289"
CONTACT="CON-0082"
EMAIL="EML-0027"
BOUNCE="BNC-683145aedfe1e6444624"
EVENT="EVT-0023"
FOLLOWUP="TSK-0325"
ADDRESS="sales@thmasterplast.com"
REASON="552 5.2.2 | LMTP RCPT TO | Quota exceeded (mailbox for user is full)"
AUDIT="用户提供的2026-10-23退信截图，核对收件人 sales@thmasterplast.com 和邮件EML-0027"
MANUAL_ACTION="人工核查 TH MasterPlast 替代采购/研发联系人（禁用已满的 sales 邮箱）"
MANUAL_NOTE=(
    "【退信恢复/人工联系研究】EML-0027 退信：552 5.2.2 邮箱配额超限，"
    "sales@thmasterplast.com 已禁发。\n"
    "官方公司页面 https://thmasterplast.com/ 和 https://thmasterplast.com/company-profile/ "
    "公开电话 +66 2 337 2777；仅供人工核实采购或配方负责人。"
    "没有证据确认其它有效邮箱，禁止猜测邮箱、自动邮件、自动WhatsApp或重发原信。"
)

def _row(conn,sql,args=()):
    r=conn.execute(sql,args).fetchone()
    return dict(r) if r else None

def run(path,apply=False):
    db=Path(path).resolve()
    if db not in {LIVE,QA} or CRS.active_company()!="LANJING" or LBC.PUBLIC_BRAND!="lanjing":
        raise ValueError("only independent Lanjing CRM or fixed QA allowed")
    c=sqlite3.connect(str(db),timeout=20)
    c.row_factory=sqlite3.Row
    try:
        c.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        mail=_row(c,"SELECT * FROM email_outbox WHERE id=?",(EMAIL,))
        contact=_row(c,"SELECT * FROM contacts WHERE id=?",(CONTACT,))
        bounce=_row(c,"SELECT * FROM email_bounces WHERE id=?",(BOUNCE,))
        event=_row(c,"SELECT * FROM events WHERE id=?",(EVENT,))
        oldtask=_row(c,"SELECT * FROM tasks WHERE id=?",(FOLLOWUP,))
        if not all((mail,contact,bounce,event,oldtask)):raise ValueError("required evidence missing")
        if any([
            mail["customer_id"]!=CUSTOMER,mail["contact_id"]!=CONTACT,
            mail["to_addr"].lower()!=ADDRESS,
            mail["status"]!="sent", mail["delivery_status"]!="bounced",
            mail["sent_at"] is None,not mail["smtp_message_id"],
            contact["customer_id"]!=CUSTOMER,contact["email"].lower()!=ADDRESS,
            int(contact["is_do_not_send"])!=1,contact["email_status"]!="bounce",
            bounce["outbox_id"]!=EMAIL,bounce["contact_id"]!=CONTACT,
            bounce["recipient"]!=ADDRESS,bounce["event_id"]!=EVENT,
            bounce["original_message_id"]!=mail["smtp_message_id"],
            event["customer_id"]!=CUSTOMER,event["bounce_addr"]!=ADDRESS,
            oldtask["customer_id"]!=CUSTOMER]):
            raise ValueError("identity, bounce or SMTP invariant mismatch")
        if bounce["diagnostic"] not in (None,REASON):
            raise ValueError("there is another diagnostic, don't overwrite")
        before={t:c.execute("select count(*) from "+t).fetchone()[0]
                for t in ("customers","contacts","tasks","email_outbox","whatsapp_outbox","email_bounces","events")}
        existing=_row(c,"SELECT id,is_send,status FROM tasks WHERE customer_id=? AND action=?",(CUSTOMER,MANUAL_ACTION))
        if existing and int(existing["is_send"])!=0:raise ValueError("manual task unexpectedly allows sending")
        planned={"mail":EMAIL,"customer":CUSTOMER,"contact":CONTACT,
                 "bounce":BOUNCE,"reason":REASON,"original_smtp_sent_preserved":True,
                 "disabled_address":ADDRESS,"old_followup":FOLLOWUP,
                 "old_followup_status":oldtask["status"],"manual_task":existing["id"] if existing else None}
        if apply:
            if bounce["diagnostic"] is None:
                c.execute("UPDATE email_bounces SET diagnostic=?,updated_at=? WHERE id=?",(REASON,now_str(),BOUNCE))
                SV.log_change(c,"email_bounces",BOUNCE,"diagnostic",None,REASON,
                    actor="agent",reason=AUDIT+"；保留原DSN状态5.0.0")
            if mail["last_bounce_reason"]!=REASON:
                c.execute("UPDATE email_outbox SET last_bounce_reason=?,updated_at=? WHERE id=?",
                          (REASON,now_str(),EMAIL))
                SV.log_change(c,"email_outbox",EMAIL,"last_bounce_reason",mail["last_bounce_reason"],REASON,actor="agent",reason=AUDIT)
            if event["bounce_reason"]!=REASON:
                text=str(event["body"] or "")
                if "原因：5.0.0" not in text and "原因："+REASON not in text:
                    raise ValueError("cannot safely append evidence to existing event")
                new=text.replace("原因：5.0.0","原因："+REASON)
                c.execute("UPDATE events SET bounce_reason=?,body=? WHERE id=?",(REASON,new,EVENT))
                SV.log_change(c,"events",EVENT,"bounce_reason",event["bounce_reason"],REASON,actor="agent",reason=AUDIT)
            note=str(contact["verify_note"] or "")
            if REASON not in note:
                c.execute("UPDATE contacts SET verify_note=? WHERE id=?",(note+"\n"+REASON,CONTACT))
                SV.log_change(c,"contacts",CONTACT,"verify_note",note,note+"\n"+REASON,actor="agent",reason=AUDIT)
            ntf=_row(c,"SELECT id,body FROM crm_notifications WHERE bounce_id=?",(BOUNCE,))
            if ntf and REASON not in str(ntf["body"]):
                new=str(ntf["body"]).replace("原因：5.0.0","原因："+REASON)
                c.execute("UPDATE crm_notifications SET body=?,updated_at=? WHERE id=?",(new,now_str(),ntf["id"]))
            if oldtask["status"]=="open":
                c.execute("""UPDATE tasks SET status='done',done_at=?,updated_at=?,
                        processing_state='done',worker_state='done',next_worker_at=NULL,
                        note=note||? WHERE id=? AND status='open'""",
                          (now_str(),now_str(),"\n【2026-10-23永久退信】原邮箱已满并禁发，原无回复邮件跟进任务无效，改用人工寻找替代联系人。",FOLLOWUP))
                SV.log_change(c,"tasks",FOLLOWUP,"status","open","done",actor="agent",
                             reason="自动跟进作废（客户收件邮箱满）；保留原任务，转人工寻找替代联系人")
            elif oldtask["status"]!="done":
                raise ValueError("old task unexpected state")
            if not existing:
                tid=IdGen(c,"tasks","TSK").next()
                c.execute("""INSERT INTO tasks(
                  id,customer_id,action,due_date,kind,priority,note,status,
                  created_at,updated_at,is_send,requires_approval,auto_policy,
                  task_type,processing_state,worker_state,next_worker_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (tid,CUSTOMER,MANUAL_ACTION,"2026-10-26 10:00","waiting","B",
                 MANUAL_NOTE,"open",now_str(),now_str(),0,1,"manual_only",
                 "contact_research","idle","idle",None))
                SV.log_change(c,"tasks",tid,"status",None,"open",actor="agent",
                              reason="邮箱满退信：仅创建人工替代联系人核查任务；不允许自动联系或发送")
                planned["manual_task"]=tid
        after={t:c.execute("select count(*) from "+t).fetchone()[0] for t in before}
        for t in before:
            allowed=1 if t=="tasks" and apply and not existing else 0
            if after[t]-before[t]!=allowed:raise ValueError("unexpected row count in "+t)
        if c.execute("PRAGMA integrity_check").fetchone()[0]!="ok":raise ValueError("integrity failure")
        if apply:c.commit()
        else:c.rollback()
        return {"mode":"applied" if apply else "dry_run","resolution":planned,
                "before":before,"after":after,"external_messages_created":False}
    except Exception:
        c.rollback();raise
    finally:c.close()

if __name__=="__main__":
    ap=argparse.ArgumentParser()
    ap.add_argument("--database",default=str(LIVE))
    ap.add_argument("--apply",action="store_true")
    args=ap.parse_args()
    print(json.dumps(run(args.database,args.apply),ensure_ascii=False,indent=2))
