"""M6-90 signed employee AI-draft readiness and truthful, read-only funnel.

This read model never runs a worker, provisions a mailbox, approves/sends,
or infers a sendable mailbox from the customer owner. Only owned records.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

import multi_sales_mailbox as MAIL
import multi_sales_private_channels as PRIVATE
from fastapi import HTTPException

DRAFT_TYPES=("no_reply_followup","referral_followup","first_touch",
             "opportunity_follow_quote_sample","bounce_recovery")
OPEN_OUTBOX=("draft","awaiting_approval","approved","scheduled","sending",
             "failed","delivery_unconfirmed")


def inspect(conn:sqlite3.Connection,uid:str,*,as_of:str|None=None)->dict:
    actor=conn.execute(
        "SELECT id,display_name,status,role FROM crm_users WHERE id=?",(uid,)
    ).fetchone()
    if not actor or actor["status"]!="active" or actor["role"]!="sales":
        raise HTTPException(403,"当前账号不是在职员工")
    accounts=conn.execute("""SELECT a.id,a.address_normalized,a.verification_status,
        a.enabled,b.permission,b.is_default,b.active,
        COALESCE(p.status,'unconfigured') AS transport_status
        FROM channel_accounts a JOIN user_channel_bindings b
          ON b.account_id=a.id
        LEFT JOIN mailbox_transport_profiles p ON p.mailbox_account_id=a.id
        WHERE b.user_id=? AND a.company_id='LANJING' AND a.channel='email'
        AND b.active=1 AND b.permission='owner'
        ORDER BY b.is_default DESC,a.id""",(uid,)).fetchall()
    mine=PRIVATE.account_ids(conn,uid)
    selected=next((r for r in accounts if r["is_default"]),None)
    if not selected and len(accounts)==1:
        selected=accounts[0]
    mailbox=dict(selected) if selected else None
    signature=False
    version=0
    if mailbox:
        try:
            sig=MAIL.signature_snapshot(conn,mailbox["id"])
            signature=bool(sig["signature_text"].strip() and sig["signature_html"].strip())
            version=int(sig["version"])
        except MAIL.MailboxIdentityError:
            pass

    cust=conn.execute("""SELECT COUNT(*) FROM customers
         WHERE owner_user_id=? AND COALESCE(excluded,0)=0
           AND COALESCE(merged_into,'')=''""",(uid,)).fetchone()[0]
    open_tasks=conn.execute("""SELECT count(*) FROM tasks t
         JOIN customers c ON c.id=t.customer_id
         WHERE c.owner_user_id=? AND t.status='open'
           AND (t.assigned_user_id IS NULL OR t.assigned_user_id=?)
           AND c.excluded=0 AND COALESCE(c.merged_into,'')=''""",(uid,uid)).fetchone()[0]
    now=as_of or datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S")
    due=conn.execute("""SELECT count(*) FROM tasks t
         JOIN customers c ON c.id=t.customer_id
         WHERE c.owner_user_id=? AND t.status='open'
           AND (t.assigned_user_id IS NULL OR t.assigned_user_id=?)
           AND t.task_type IN (?,?,?,?,?)
           AND (t.next_worker_at IS NULL OR t.next_worker_at<=?)
           AND COALESCE(t.due_date,'')<>'' AND t.due_date<=?
           AND c.excluded=0 AND COALESCE(c.merged_into,'')=''
           AND NOT EXISTS (SELECT 1 FROM email_outbox eo
                WHERE eo.task_id=t.id AND eo.status IN
                    ('draft','awaiting_approval','approved','scheduled','sending',
                     'delivery_unconfirmed'))""",(uid,uid,*DRAFT_TYPES,now,now)).fetchone()[0]
    # Counter is a possible queue, not a promise of AI eligibility: the
    # original worker still checks contact, evidence, quiet hours and budget.
    where,args=PRIVATE.email_row(conn,uid,"e","email_outbox")
    pending=conn.execute("""SELECT e.status,count(*) AS n FROM email_outbox e
        WHERE """+where+""" AND e.status IN
         ('draft','awaiting_approval','approved','scheduled','sending',
          'failed','delivery_unconfirmed') GROUP BY e.status""",args).fetchall()
    counts={r["status"]:r["n"] for r in pending}
    ready_mail=bool(mailbox and len(accounts)==1 and len(mine)==1
        and mailbox["verification_status"]=="verified" and mailbox["active"]==1
        and mailbox["permission"]=="owner")
    technical_ready=ready_mail and signature
    steps=[
        {"code":"mailbox","label":"本人独立邮箱归属与身份核验",
         "done":bool(ready_mail),"action":"employee_mailbox",
         "detail":(mailbox["address_normalized"] if ready_mail else
                    "请核实唯一默认邮箱及员工账号归属")},
        {"code":"signature","label":"保存本人的邮件签名",
         "done":signature,"action":"edit_signature",
         "detail":("已保存版本 "+str(version) if signature else
                   "必须先保存个人签名，AI 才能生成本人草稿")},
        {"code":"customers","label":"分配或添加本人负责的客户",
         "done":cust>0,"action":"my_customers",
         "detail":("本人负责 "+str(cust)+" 家" if cust else
                   "目前没有本人负责的客户，AI 无法为你准备开发信")},
        {"code":"tasks","label":"由 CRM 自主核验并准备开发任务",
         "done":due>0 or counts.get("awaiting_approval",0)>0,
         "action":"my_tasks",
         "detail":("候选到期待办 "+str(due)+" 项（仍须通过业务核验）")},
    ]
    return {"ok":True,"scope":"authenticated_employee_own_ai_drafts",
        "employee":{"id":uid,"display_name":actor["display_name"]},
        "mailbox":{"address":mailbox["address_normalized"] if mailbox else None,
                   "verified":ready_mail,"signature_configured":signature,
                   "signature_version":version,
                   "transport_status":mailbox["transport_status"] if mailbox else None,
                   "outbound_enabled":bool(mailbox and mailbox["enabled"]
                                           and mailbox["transport_status"]=="ready")},
        "customers_assigned":cust,"open_tasks":open_tasks,
        "potential_due_ai_tasks":due,
        "my_outbox":counts,
        "ai_draft_prerequisites_ready":bool(technical_ready),
        "has_owned_work":bool(cust),
        "steps":steps,
        "approval_release_enabled":False,"send_enabled":False,
        "approved_sending_enabled":False,"worker_triggered":False,
        "read_only":True}
