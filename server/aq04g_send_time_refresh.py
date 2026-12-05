"""Recompute a stale AQ-04 first-touch schedule with one explicit user click.

Only adjusts not-yet-dispatched Lanjing drafts. The existing approved hash
cannot be retained after a time change; the user must approve again.
"""
from __future__ import annotations
import datetime as dt
import json
from zoneinfo import ZoneInfo
import aq04e_local_send_plan as PLAN
import email_local_hours_policy as LOCAL_HOURS
import company_runtime_scope as CRS
import luoke_business_context as LBC
import email_outbox_service as EOS
import services as SV
from db import now_str

ZONE_BJ=ZoneInfo("Asia/Shanghai")


def refresh(conn,email_id,expected_hash,durable_status,ref=None):
    if CRS.active_company()!="LANJING" or LBC.PUBLIC_BRAND!="lanjing":
        raise ValueError("仅澜晶工作区可重新计算首次开发邮件时间")
    r=conn.execute("SELECT * FROM email_outbox WHERE id=?",(email_id,)).fetchone()
    if not r:raise ValueError("邮件不存在")
    row=dict(r)
    meta=json.loads(row.get("ai_metadata_json") or "{}")
    if not LOCAL_HOURS.is_development(row):
        raise ValueError("真实客户回复不属于首次开发定时规则；本入口仅调整新线程开发邮件")
    if row["status"] not in ("draft","awaiting_approval","approved"):
        raise ValueError("邮件已进入外发流程，不能刷新发送计划")
    if any(row.get(x) for x in ("sent_at","scheduled_at","email_mcp_msgid","smtp_message_id","crm_event_id")):
        raise ValueError("已有调度/发送记录，拒绝重新排期")
    if durable_status!="not_found":
        raise ValueError("Email MCP 可能存在持久任务，不能在 CRM 静默改变计划")
    digest=EOS.compute_content_hash(row)
    if expected_hash !=digest or row.get("content_hash")!=digest:
        raise ValueError("邮件内容或审核版本已改变，请刷新页面")
    when=row.get("send_at_beijing")
    now=ref or dt.datetime.now(ZONE_BJ)
    if now.tzinfo is None:now=now.replace(tzinfo=ZONE_BJ)
    if when:
        planned=dt.datetime.fromisoformat(str(when).replace("T"," ")).replace(tzinfo=ZONE_BJ)
        if planned>now:
            # A valid future business-hours plan should remain unchanged.
            policy_errors=LOCAL_HOURS.plan_errors(conn,row,"approve",ref=now)
            if not policy_errors:
                raise ValueError("当前计划仍处于有效的客户工作时间，无需重新计算")
    customer=conn.execute("SELECT id,country,tz,owner_user_id FROM customers WHERE id=?",(row["customer_id"],)).fetchone()
    if not customer:raise ValueError("缺少客户所在地")
    SV.lock_mailbox_schedule(
        conn,
        mailbox_account_id=row.get("mailbox_account_id"),
        owner_user_id=row.get("sales_owner_user_id") or customer["owner_user_id"],
    )
    plan=LOCAL_HOURS.next_plan(
        dict(customer), ref=now, conn=conn, to_addr=row.get("to_addr"),
        mailbox_account_id=row.get("mailbox_account_id"),
        owner_user_id=row.get("sales_owner_user_id") or customer["owner_user_id"],
        exclude_email_id=email_id,
        defer_on_collision_error=False,
    )
    new_time=plan["send_at_beijing"]
    if new_time==when:
        raise ValueError("新时间与旧时间相同，未修改")
    revised=dict(row,send_at_beijing=new_time)
    new_hash=EOS.compute_content_hash(revised)
    meta.update({"local_send_policy":LOCAL_HOURS.POLICY,
                 "planned_client_local":plan["send_local"],
                 "local_timezone":plan["tz"],
                 "local_send_reason":plan["reason"],
                 "dispatch_authorized":False,
                 "requires_human_reapproval_due_to_time_change":row["status"]=="approved"})
    meta.pop("owner_manual_send_time",None)
    result=conn.execute(
        """UPDATE email_outbox SET send_at_beijing=?,content_hash=?,ai_metadata_json=?,
               status='awaiting_approval',approval_status='awaiting_approval',
               approved_content_hash=NULL,approved_at=NULL,approved_by=NULL,updated_at=?
           WHERE id=? AND status=? AND content_hash=? AND COALESCE(send_at_beijing,'')=?""",
        (new_time,new_hash,json.dumps(meta,ensure_ascii=False),now_str(),
         email_id,row["status"],row["content_hash"],when or ""))
    if result.rowcount!=1:raise ValueError("邮件被并发修改，请刷新")
    SV.log_change(conn,"email_outbox",email_id,"send_at_beijing",when,new_time,
                  reason="用户点击更新最早当地工作时间；仅重置草稿待批准，不提交发信排期",actor="web")
    if row["status"]=="approved":
        SV.log_change(conn,"email_outbox",email_id,"approval_status","approved","awaiting_approval",
                      reason="发送时间改变，旧批准版本失效",actor="system")
    return {"updated":True,"id":email_id,"send_at_beijing":new_time,
            "send_local":plan["send_local"],"tz":plan["tz"],
            "status":"awaiting_approval","sent":False,"scheduled":False,
            "requires_reapproval":True}
