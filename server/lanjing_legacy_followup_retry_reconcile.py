"""Recover provably misclassified 4192 Alex follow-up retries inside CRM worker.

No engineering-chat execution. Bounded historical orchestrator evidence,
verified sender proof, and exact retry-state match are mandatory. A recovered
Task is eligible only for the ordinary approval-gated Draft worker; no sending.
"""
from __future__ import annotations

import datetime as dt
import orchestrator_log_codec as LOG_CODEC

RESET_MARKER="【4192线程误报重试归零】"
FALSE_RETRY_REASON="personal_draft_foreign_thread_requires_handoff"
ORCHESTRATOR_LOOKBACK=72
MAX_RECOVER=24


def reconcile(conn, *, now=None, limit=12, dry_run=False):
    import email_followup_service as EFS
    import multi_sales_email_policy as POLICY
    import services as SV
    from db import now_str

    now=now or dt.datetime.now()
    when=now.strftime("%Y-%m-%d %H:%M:%S")
    earliest=(now-dt.timedelta(hours=ORCHESTRATOR_LOOKBACK)
              ).strftime("%Y-%m-%d %H:%M:%S")
    report={"ok":True,"recovered":[],"skipped":0,
            "dry_run":bool(dry_run),
            "sent":False,"approved":False,"scheduled":False}
    # Trust only autonomous orchestrator evidence. Log wording alone is
    # insufficient because genuine transient Provider failures use the same
    # legacy retry marker.
    evidence={}
    runs=conn.execute(
        """SELECT id,started_at,result_json FROM worker_orchestrator_runs
           WHERE requested_by='orchestrator_background'
             AND status='completed' AND started_at>=?
           ORDER BY started_at DESC LIMIT 64""",(earliest,),
    ).fetchall()
    for run in runs:
        try:
            result=LOG_CODEC.decode(conn,run["id"],run["result_json"])
        except (ValueError,TypeError):
            continue
        for step in result.get("steps") or []:
            if step.get("name")!="general_task_worker":
                continue
            base=(step.get("result") or {}).get("draft_result") or {}
            for item in base.get("items") or []:
                detail=item.get("draft_mode") or {}
                task_id=str(item.get("id") or "")
                if (task_id and task_id not in evidence
                        and detail.get("action")=="provider_retry_scheduled"
                        and detail.get("failure_kind")=="provider_error"
                        and detail.get("reason")==FALSE_RETRY_REASON):
                    evidence[task_id]=detail
    if not evidence:
        return report
    recovery_budget=max(1,min(int(limit),MAX_RECOVER))
    for task_id,detail in evidence.items():
        if len(report["recovered"])>=recovery_budget:
            break
        task_row=conn.execute("SELECT * FROM tasks WHERE id=?",(task_id,)).fetchone()
        if not task_row:
            continue
        task=dict(task_row)
        note=str(task.get("note") or "")
        if (task.get("status")!="open"
                or task.get("task_type")!="no_reply_followup"
                or task.get("kind")!="follow_up" or not task.get("is_send")
                or task.get("processing_state")!="idle"
                or task.get("claimed_by") or task.get("lease_until")
                or not task.get("next_worker_at")
                or task["next_worker_at"]<=when
                or task["next_worker_at"]!=detail.get("next_worker_at")
                or RESET_MARKER in note
                or "【跟进Provider自动重试】" not in note
                or str(task.get("due_date") or "9999")>when):
            report["skipped"]+=1
            continue
        # The old 4192 sender must be proven by its archived SMTP receipt and
        # currently verified Alex mailbox. A different employee or an unknown
        # delivery is never silently reclassified.
        try:
            sender=POLICY.ai_sender_context(conn,task["customer_id"])
        except Exception:
            sender=None
        if (not sender or sender.get("user_id")!="usr_alex"
                or task.get("assigned_user_id") not in (None,"usr_alex")
                or not EFS.native_sender_history_safe(
                    conn,task["customer_id"],sender)):
            report["skipped"]+=1
            continue
        legacy=conn.execute(
            """SELECT 1 FROM email_outbox WHERE customer_id=?
               AND status IN ('sent','sent_archive_failed')
               AND mailbox_account_id IS NULL AND sent_at IS NOT NULL
               LIMIT 1""",(task["customer_id"],),
        ).fetchone()
        if not legacy:
            report["skipped"]+=1
            continue
        # No second or superseding outbound commitment may be active.
        active=conn.execute(
            """SELECT 1 FROM email_outbox WHERE customer_id=?
               AND status IN ('draft','awaiting_approval','approved',
                              'scheduled','sending','delivery_unconfirmed')
               LIMIT 1""",(task["customer_id"],),
        ).fetchone()
        if active:
            report["skipped"]+=1
            continue
        if dry_run:
            report["recovered"].append(task_id)
            continue
        recovery_note=(note.rstrip()+"\n"+RESET_MARKER+
                       "原 Provider 失败由已核验的 4192 Alex 历史发件识别错误引起；"
                       "废弃旧冷却时间，重新交给正常跟进门禁起草，"
                       "必须人工审批，不排程、不发送。")
        cur=conn.execute(
            """UPDATE tasks SET next_worker_at=?,attempt_index=0,note=?,
                      updated_at=?
               WHERE id=? AND status='open' AND processing_state='idle'
                 AND claimed_by IS NULL AND next_worker_at=? AND note=?""",
            (when,recovery_note,now_str(),task_id,
             task["next_worker_at"],note),
        )
        if cur.rowcount!=1:
            raise RuntimeError("legacy_identity_retry_recovery_race:"+task_id)
        SV.log_change(
            conn,"tasks",task_id,"next_worker_at",task["next_worker_at"],when,
            reason=("旧 4192 已核实 Alex 真实发送线程误判为其他邮箱；"
                    "撤销虚假 Provider 退避，仅恢复正常审批前门禁"),
            actor="task_worker_4192_retry_recovery",
        )
        report["recovered"].append(task_id)
    return report
