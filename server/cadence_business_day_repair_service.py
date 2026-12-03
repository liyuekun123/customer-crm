"""Idempotent migration of legacy calendar-day cadence to real business days.

Only unapproved/unexecuted cadence records can be moved. Every user-approved
or durable schedule is left untouched and surfaced for human review instead.
No external network, approval, retry or send operations.
"""
from __future__ import annotations
import datetime
import re

import customer_cadence_service as CCS
import email_outbox_service as EOS
import lanjing_development_followup_service as LJ
import services as SV
from db import now_str

_CADENCE_MARKER = "【系统节奏任务 customer-cadence-v2】"


def _expected(conn, task, customer):
    note = str(task.get("note") or "")
    if task.get("task_type") in ("no_reply_followup", "low_frequency_review") and note.startswith(_CADENCE_MARKER):
        history = CCS._outbound_history(conn, task["customer_id"])
        if not history:
            return None
        # Don't rebase against a different outbound: human work or a new send
        # after task creation needs separate review.
        for field, actual in (("首次触达", history["first_at"]), ("最近外发", history["last_at"])):
            match = re.search(re.escape(field) + r"：([^；\n]+)", note)
            if not match or match.group(1).strip() != str(actual):
                return None
        v3_policy = CCS.CV3.from_note(note)
        v3_step = CCS.CV3.step_from_note(note)
        if v3_policy and v3_step:
            return CCS._due_for(customer, history, CCS.stage_with_policy(v3_step, v3_policy))
        stage = next((x for x in CCS.STAGES if x['label'] in note), None)
        if stage is None and '第3-5天' in note:
            stage = CCS.STAGES[0]
        if stage is None and '第7-10天' in note:
            stage = CCS.STAGES[1]
        if stage is None and '第14-21天' in note:
            stage = CCS.STAGES[2]
        if not stage:
            return None
        return CCS._due_for(customer, history, stage)
    if task.get("task_type") == LJ.TYPE:
        matched = re.search(r"\[first_touch=([^;\]]+);step=(\d)\]",note)
        if not matched:
            return None
        initial = conn.execute(
            "SELECT id,status,sent_at FROM email_outbox WHERE id=? AND customer_id=?",
            (matched.group(1),task["customer_id"])).fetchone()
        if not initial or initial["status"] != "sent" or not initial["sent_at"]:
            return None
        step = int(matched.group(2))
        if step not in (2,3,4):
            return None
        policy = CCS.CV3.policy_for_task(note, customer)
        first = CCS._bj_workday_target(customer, initial["sent_at"], policy["offsets"][step-2])
        if step > 2:
            prev = f"[first_touch={initial['id']};step={step-1}]"
            last = conn.execute(
                """SELECT e.sent_at FROM tasks t JOIN email_outbox e ON e.task_id=t.id
                   WHERE t.customer_id=? AND t.task_type=? AND t.note LIKE ?
                     AND e.status='sent' AND e.sent_at IS NOT NULL
                   ORDER BY e.sent_at DESC LIMIT 1""",
                (task["customer_id"],LJ.TYPE,"%"+prev+"%")).fetchone()
            if not last:
                return None
            first = max(first, CCS._bj_workday_target(customer,last["sent_at"],policy["gaps"][step-2]))
        return first.strftime("%Y-%m-%d %H:%M")
    return None


def reconcile(conn, *, dry_run: bool = True, actor: str = "cadence_workday_repair"):
    """Safely project or move calendar-day due dates; no outbound operations."""
    rows = conn.execute(
        """SELECT t.*,c.country,c.tz FROM tasks t
           JOIN customers c ON c.id=t.customer_id
           WHERE t.status='open'
             AND t.task_type IN ('no_reply_followup','low_frequency_review',
                                 'lanjing_development_followup')
           ORDER BY t.id"""
    ).fetchall()
    report = {"checked":0,"moved":[],"approval_drafts_adjusted":[],
              "protected_scheduled":[],"skipped":[],"dry_run":bool(dry_run)}
    for raw in rows:
        task = dict(raw)
        report["checked"] += 1
        expected = _expected(conn,task,task)
        old = str(task.get("due_date") or "")[:16]
        if not expected or not old or expected[:16] <= old:
            continue
        if task.get("processing_state") in ("claimed","running","sending") or task.get("claimed_by"):
            report["skipped"].append({"task_id":task["id"],"reason":"worker_running"})
            continue
        # Do not override deliberate manual adjustments.
        human_due = conn.execute(
            """SELECT 1 FROM change_log WHERE entity='tasks' AND entity_id=?
               AND field='due_date' AND actor IN ('web','user') LIMIT 1""",
            (task["id"],)).fetchone()
        if human_due:
            report["skipped"].append({"task_id":task["id"],"reason":"manual_due_override"})
            continue
        mails = [dict(r) for r in conn.execute(
            "SELECT * FROM email_outbox WHERE task_id=? ORDER BY created_at DESC,id DESC",
            (task["id"],)).fetchall()]
        if any(m.get('approved_at') or m.get('scheduled_at') or m.get('sent_at') or
               m.get('approval_status') == 'approved' or m['status'] not in
               ('draft','awaiting_approval','cancelled','failed') for m in mails):
            report["protected_scheduled"].append(
                {"task_id":task["id"],"outbox_ids":[m["id"] for m in mails],
                 "due_old":old,"due_new":expected})
            continue
        active = [m for m in mails if m["status"] in ("draft","awaiting_approval")]
        if len(active)>1 or any(m.get("approval_status")=="approved" or m.get("approved_at") for m in active):
            report["skipped"].append({"task_id":task["id"],"reason":"approval_or_duplicate"})
            continue
        if active and conn.execute(
            """SELECT 1 FROM change_log WHERE entity='email_outbox' AND entity_id=?
               AND field='send_at_beijing' AND actor IN ('web','user') LIMIT 1""",
            (active[0]["id"],)).fetchone():
            report["skipped"].append({"task_id":task["id"],"reason":"manual_send_time_override"})
            continue
        report["moved"].append({"task_id":task["id"],"due_old":old,"due_new":expected})
        if dry_run:
            if active and str(active[0].get("send_at_beijing") or "")[:16] < expected[:16]:
                report["approval_drafts_adjusted"].append(active[0]["id"])
            continue
        timestamp = now_str()
        conn.execute(
            """UPDATE tasks SET due_date=?,
               trigger_at=CASE WHEN substr(COALESCE(trigger_at,''),1,16)=?
                    THEN ? ELSE trigger_at END,
               next_worker_at=CASE WHEN substr(COALESCE(next_worker_at,''),1,16)=?
                    THEN ? ELSE next_worker_at END,updated_at=?
               WHERE id=? AND status='open' AND due_date=?""",
            (expected,old,expected,old,expected,timestamp,task["id"],task["due_date"]))
        SV.log_change(conn,"tasks",task["id"],"due_date",task["due_date"],expected,
                      reason="统一 D7/D15/D30 跟进节奏；按客户当地工作日及实际发送锚点顺延；不自动发信",actor=actor)
        if active:
            mail=active[0]
            if str(mail.get("send_at_beijing") or "")[:16] < expected[:16]:
                corrected=dict(mail,send_at_beijing=expected)
                current_hash=EOS.compute_content_hash(corrected)
                conn.execute(
                    """UPDATE email_outbox
                       SET send_at_beijing=?, content_hash=?,updated_at=?
                       WHERE id=? AND status IN ('draft','awaiting_approval')
                         AND approval_status='awaiting_approval'""",
                    (expected,current_hash,timestamp,mail["id"]))
                SV.log_change(
                    conn,"email_outbox",mail["id"],"send_at_beijing",
                    mail.get("send_at_beijing"),expected,
                    reason="关联未批准草稿统一 D7/D15/D30 节奏；不改变人工审批状态、不自动发送",actor=actor)
                report["approval_drafts_adjusted"].append(mail["id"])
    return report
