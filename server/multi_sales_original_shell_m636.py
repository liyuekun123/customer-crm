"""Original Alex web/app.js shell endpoints for the signed employee.

Company records remain shared; messaging, bounces, approvals, notifications
and operational attention are derived only from the employee's own mailbox.
Unavailable agent/WA controls fail closed, never forward to Alex 4180.
"""
from __future__ import annotations

import os
from datetime import datetime,timedelta
from zoneinfo import ZoneInfo

import multi_sales_original_views_m631 as VIEWS
import multi_sales_private_channels as PRIVATE
import multi_sales_personal_release_m672 as PERSONAL_RELEASE


def _shared_worker_state(conn,uid):
    """Shared Orchestrator health is company infrastructure, NOT Iris actions."""
    enabled=(os.environ.get("CRM_ACTIVE_COMPANY")=="LANJING"
             and os.environ.get("CRM_ORCHESTRATOR_ENABLED")=="1")
    row=conn.execute("""SELECT status,finished_at,started_at
        FROM worker_orchestrator_runs
        WHERE requested_by='orchestrator_background'
        ORDER BY started_at DESC,id DESC LIMIT 1""").fetchone()
    recent=False
    if row:
        try:
            raw=str(row["finished_at"] or row["started_at"] or "").replace("T"," ")
            stamp=datetime.fromisoformat(raw)
            if stamp.tzinfo is None:
                stamp=stamp.replace(tzinfo=ZoneInfo("Asia/Shanghai"))
            recent=(row["status"] in ("running","completed")
                    and datetime.now(ZoneInfo("Asia/Shanghai"))-stamp
                        <=timedelta(minutes=20))
        except (TypeError,ValueError,OverflowError):
            recent=False
    jobs=conn.execute("""SELECT COUNT(*) FROM crm_intake_research_jobs j
         JOIN crm_customer_intake i ON i.id=j.intake_id
         JOIN customers c ON c.id=j.customer_id
         WHERE i.owner_user_id=? AND c.owner_user_id=?
         AND i.status='created_hold'""",(uid,uid)).fetchone()[0]
    return {"enabled":enabled,"recent":bool(enabled and recent),
            "owner_research_jobs":jobs,
            "last_status":row["status"] if row else None}


def runtime(conn,uid):
    VIEWS._verified(conn,uid)
    worker=_shared_worker_state(conn,uid)
    # Only the user's OWN bound mailbox can unlock channel capabilities.
    # Never infer send readiness from the global Alex SMTP bridge.
    account=conn.execute("""SELECT a.id FROM channel_accounts a
        JOIN user_channel_bindings b ON b.account_id=a.id
        WHERE b.user_id=? AND b.active=1 AND b.permission='owner'
          AND a.company_id='LANJING' AND a.channel='email'
        ORDER BY a.id LIMIT 2""",(uid,)).fetchall()
    mail=PERSONAL_RELEASE.inspect(conn,uid,account[0]["id"]) if len(account)==1 else {}
    return {"automation_enabled":worker["enabled"],
            "workspace":{"active_company":"LANJING","safe_mode":True},
            "archive":{"frozen":True},
            "proactive_workers":{"running":worker["recent"],
                "shared_background":True},
            "employee_worker_activated":bool(worker["enabled"]
                and worker["owner_research_jobs"]),
            "email_send_enabled":bool(mail.get("schedule_available")),
            "whatsapp_send_enabled":False,
            "can_toggle_runtime":False,
            "employee_scope":"own_customers_shared_background"}


def attention(conn,uid,limit=200):
    VIEWS._verified(conn,uid)
    cap=max(1,min(int(limit),500))
    pred,args=PRIVATE.email_row(conn,uid,"e","email_outbox")
    rows=[dict(r) for r in conn.execute("""SELECT e.id,e.customer_id,
      c.name AS customer_name,e.status,e.delivery_status,e.subject,
      e.updated_at,e.needs_attention FROM email_outbox e
      LEFT JOIN customers c ON c.id=e.customer_id WHERE """+pred+"""
      AND (e.needs_attention=1 OR e.status='delivery_unconfirmed'
           OR e.status='failed') ORDER BY e.updated_at DESC LIMIT ?""",
      (*args,cap))]
    results=[]
    for r in rows:
        results.append({"kind":"email","priority_group":"本人邮箱异常",
            "severity":"warning","priority":1,"ref_id":r["id"],
            "customer_id":r["customer_id"],"customer_name":r["customer_name"],
            "title":"本人邮件投递需要核验",
            "detail":r["subject"] or r["status"],"status":r["status"],
            "updated_at":r["updated_at"],
            "why_open":"本人的邮件投递状态未形成可确认的结果",
            "next_step":"仅由本人核对原邮箱的真实发送证据，不得盲目重发",
            "resolves_when":"经本人邮箱确认发送、取消或异常已经完成审核",
            "can_acknowledge":False})
    return {"ok":True,"items":results,"counts":{"total":len(results)},
            "scope":"employee_mailbox_only","whatsapp_connected":False}


def pulse(conn,uid):
    VIEWS._verified(conn,uid)
    pred,args=PRIVATE.email_row(conn,uid,"e","email_outbox")
    row=conn.execute("""SELECT COUNT(*),COALESCE(MAX(e.updated_at),'')
        FROM email_outbox e WHERE """+pred+
        " AND e.status='awaiting_approval' AND e.review_held_at IS NULL",args).fetchone()
    notices=VIEWS.notifications(conn,uid,limit=1)
    return {"approvals":{"count":row[0],"version":str(row[1])+":"+str(row[0])},
            "badge_count":row[0]+notices["counts"]["unread"],
            "notifications_unread":notices["counts"]["unread"],
            "wa_unmatched_count":0,"ai_reply_pending_count":0,
            "email_transport":{"version":"employee_personal_mail_bound_v1"},
            "scope":"signed_employee_personal_channels"}


def whatsapp_inbound(conn,uid):
    VIEWS._verified(conn,uid)
    # No independently verified Iris WA provenance yet. Claiming a global
    # WhatsApp inbound as Iris would expose other salespeople's messages.
    return {"items":[],"total":0,"channel_ready":False,
            "scope":"independent_whatsapp_unconnected"}


def agent_activity(conn,uid):
    VIEWS._verified(conn,uid)
    today=datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
    rows=conn.execute("""SELECT j.customer_id,j.status,j.updated_at,
            c.name AS customer_name
        FROM crm_intake_research_jobs j
        JOIN crm_customer_intake i ON i.id=j.intake_id
        JOIN customers c ON c.id=j.customer_id
        WHERE i.owner_user_id=? AND c.owner_user_id=?
          AND i.status='created_hold'
          AND substr(j.updated_at,1,10)=?
        ORDER BY j.updated_at DESC,j.id DESC LIMIT 50""",(uid,uid,today)).fetchall()
    progress=VIEWS._intake_progress(conn,uid)
    results=[]
    for r in rows:
        status=r["status"]
        if status=="done":
            summary="已完成该客户官网研究；不代表已满足全部发信条件"
        elif status=="needs_human":
            summary="缺少可验证官网/企业身份依据；已安全暂挂"
        elif status in ("pending","retry","running"):
            summary="本人的客户仍在 CRM 研究队列"
        else:
            continue
        results.append({"entity":"crm_intake_research_jobs",
            "customer_id":r["customer_id"],
            "customer_name":r["customer_name"],"changed_at":r["updated_at"],
            "summary":summary,"entity_subtitle":"本人客户 AI 背调"})
    # The actual Orchestrator is ONE shared company background service. The
    # previous empty recent_runs falsely claimed no company runs for Iris,
    # masking even an active system-wide inbound_sync failure. Expose only
    # run IDs, status/timing and a fixed step name; no cross-owner customer
    # names, CRM effects, exception text or private message contents.
    step_names={
        "inbound_sync","bounce_sync","whatsapp_inbound_sync",
        "commercial_progress_projector","resolve_stale_drafts",
        "intake_research","general_task_worker","prospect_worker",
        "gate_recovery","daily_acquisition","notification_cleanup",
        "recalculate_today",
    }
    history=conn.execute("""SELECT id,status,started_at,finished_at,
             completed_steps,stopped_after
        FROM worker_orchestrator_runs
        WHERE requested_by='orchestrator_background'
          AND substr(started_at,1,10)=?
        ORDER BY started_at DESC,id DESC LIMIT 8""",(today,)).fetchall()
    recent_runs=[]
    for r in history:
        step=str(r["stopped_after"] or "")
        recent_runs.append({
            "id":r["id"],
            "status":r["status"] if r["status"] in (
                "completed","failed","running") else "stopped",
            "started_at":r["started_at"],
            "finished_at":r["finished_at"],
            "completed_steps":int(r["completed_steps"] or 0),
            "stopped_after":step if step in step_names else "系统步骤",
            "error":("公司后台步骤异常，请管理员检查运行日志"
                     if r["status"]=="failed" else None),
            "effective_actions":0, # company changes are NOT Iris changes
            "scope":"company_background_health_only",
        })
    count=conn.execute("""SELECT
           SUM(CASE WHEN status='completed' THEN 1 ELSE 0 END),
           SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END)
        FROM worker_orchestrator_runs
        WHERE requested_by='orchestrator_background'
          AND substr(started_at,1,10)=?""",(today,)).fetchone()
    changed=[r for r in rows if r["status"] in ("done","needs_human")]
    return {"recent_runs":recent_runs,"items":results,
            "counts":{
                "completed_runs":int(count[0] or 0),
                "failed_runs":int(count[1] or 0),
                "actions":len(changed),
                "affected_entities":len({r["customer_id"] for r in changed}),
                "runs_with_changes":0,
                "research_completed":progress["done_today"],
                "held_for_evidence":sum(r["status"]=="needs_human" for r in rows),
                "queued":progress["queued"]},
            "agent_worker_enabled":bool(_shared_worker_state(conn,uid)["enabled"]),
            "scope":"employee_changes_and_shared_company_orchestrator"}
